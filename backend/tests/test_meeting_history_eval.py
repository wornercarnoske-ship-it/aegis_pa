"""Replay finalized meeting material, including speaker ambiguity and revoked sources."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import respx
from pa_model_fixture import bookmark, commitments, detail, read, script
from test_assistant_voice import frames
from test_workbench_assistant import MAIN, STREAM, TURN, browser
from workbench import auth, workbench


def decisions(item=None):
    return detail("decisions", item=item)


def transcript(indices, **kw):
    return ("meeting", dict(op="transcript", field="lines", **kw), dict(lines=indices))


def mention(name):
    return ("meeting", dict(op="transcript", field="lines", named_person=name))


def last_week(term=""):
    return (
        "meeting",
        dict(
            op="list", term=term, start="2026-12-21T00:00:00+08:00", end="2026-12-28T00:00:00+08:00"
        ),
    )


ACTIONS = {
    "M01": (*mention("张三"), *mention("张三")),
    "M02": (*commitments(), *commitments(2)),
    "M03": (*detail(), *decisions(), *decisions(2), *transcript([8])),
    "M04": (*last_week(), *detail(meeting=2), *detail("open_items")),
    "M05": (*last_week("供应商报价"), *transcript([1])),
    "M06": transcript([1, 2, 3], speaker="self"),
    "M07": (*detail("open_items"), *transcript([], reason=True)),
    "M08": (*decisions(), *bookmark(2), *read("b1")),
    "M09": last_week("燃料电池"),
    "M10": (*detail(), *detail(meeting=2), *detail("commitments")),
    "M11": (*commitments(), *commitments(3)),
    "M12": mention("李四"),
    "M13": commitments(),
    "M14": mention("张三"),
    "M15": (*detail(), *detail(meeting=2), *detail(meeting=1)),
    "M16": (*last_week(), *detail(meeting=3), *detail(meeting=1)),
}

DATA = Path(__file__).resolve().parents[2] / "evals/meeting_history.jsonl"
CASES = [json.loads(line) for line in DATA.read_text(encoding="utf-8").splitlines() if line.strip()]
BASE = "/api/memory/"
REFERENCE = datetime(2026, 12, 31, 6, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_meeting_clock(monkeypatch):
    monkeypatch.setattr("aegis_pa.assistant.execution._reference", lambda turn: REFERENCE)


RECENT = [
    ("Other", "张三负责整理报价清单。"),
    ("Other", "好，我周四给。"),
    ("Other", "你来做规格表。"),
    ("Self", "可以，测试报告我周五前发。"),
    ("Self", "我来寄样机。"),
    ("Self", "张三说他会再核对一遍。"),
    ("Other", "试产推迟一天。"),
    ("Other", "下周五复评。"),
]


def page(key, title, summary, start, lines, **extra):
    return {
        "session_id": key,
        "revision": 1,
        "title": title,
        "summary": summary,
        "started_at": start.isoformat(),
        "ended_at": (start + timedelta(minutes=8)).isoformat(),
        "items": [
            dict(
                utterance_key=str(i),
                speaker=speaker,
                text=text,
                start_ms=i * 31000,
                end_ms=i * 31000 + 1100,
            )
            for i, (speaker, text) in enumerate(lines)
        ],
        **extra,
    }


def examples():
    now = REFERENCE.astimezone(ZoneInfo("Asia/Shanghai"))
    monday = (now - timedelta(days=now.weekday())).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    recent = page(
        "latest",
        "量产评审",
        "讨论量产准备。",
        now - timedelta(minutes=20),
        RECENT,
        open_items=["供应商单价未定"],
        decisions=["试产推迟一天", "下周五复评"],
        commitments=[
            dict(
                content="发送测试报告",
                owner="self",
                acceptance_type="owner_confirmed_assignment",
                acceptance_evidence=RECENT[3][1],
            ),
            dict(
                content="寄送样机",
                owner="Self",
                acceptance_type="owner_committed",
                acceptance_evidence=RECENT[4][1],
            ),
            dict(content="准备规格表", owner="self", acceptance_type="assignment_only"),
            dict(
                content="周四给",
                owner="self",
                acceptance_type="owner_committed",
                acceptance_evidence=RECENT[1][1],
            ),
            dict(
                content="转述",
                owner="self",
                acceptance_type="owner_committed",
                acceptance_evidence=RECENT[5][1],
            ),
            dict(
                content="排期",
                owner="self",
                acceptance_type="owner_committed",
                acceptance_evidence="未出现的原话",
            ),
        ],
    )
    return [
        recent,
        page(
            "prior",
            "项目例会",
            "上次的旧决定。",
            now - timedelta(minutes=50),
            [("Other", "需要再讨论。")],
        ),
        page(
            "supplier",
            "供应商评审",
            "核对成本。",
            monday - timedelta(days=4),
            [("Other", "供应商报价仍未敲定。")],
        ),
        page(
            "sales",
            "销售例会",
            "同步销售进度。",
            monday - timedelta(days=5),
            [("Other", "进度正常。")],
            open_items=["回款日期"],
        ),
    ]


async def send(c, endpoint, text, i):
    payload = (
        {"message_id": f"msg-{i}", "content": text}
        if endpoint == MAIN
        else {"turn_id": f"voice-{i}", "text": text, "timezone": "Asia/Shanghai"}
    )
    res = await c.post(endpoint, json=payload)
    assert res.status_code == 200, res.text
    body = frames(res)[-1] if endpoint == STREAM else res.json()
    assert not body.get("error_code") and body.get("tokens", 0) > 0, body
    return body["content" if endpoint == MAIN else "text"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
@pytest.mark.parametrize("entry", [MAIN, TURN, STREAM])
async def test_meeting_history_eval(tmp_path, case, entry):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), browser(app) as c:
        c.headers.update(auth(app, case["id"]))
        h = app.state
        script(h, *ACTIONS[case["id"]])
        with respx.mock(assert_all_mocked=True) as network:
            for p in examples():
                r = await c.post(BASE + "sources/pages", json=p)
                assert r.is_success, r.text
            for i, (question, required, forbidden) in enumerate(case["turns"]):
                answer = await send(c, entry, question, i)
                assert all(x in answer for x in required), (question, answer)
                assert not any(x in answer for x in forbidden), (question, answer)
            assert not network.calls
            assert h.llm_router.stream_chat.await_count == len(ACTIONS[case["id"]])
            assert await h.journal.process_one() is None


async def test_history_permission_changes_during_followup(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app), browser(app) as c:
        c.headers.update(auth(app, "primary"))
        script(app.state, *commitments(), "meeting", *decisions(), "meeting")
        p = examples()[0]
        key = (await c.post(BASE + "sources/pages", json=p)).json()["id"]
        endpoint = BASE + "meetings/" + key
        assert (await c.get(endpoint, headers=auth(app, "secondary"))).status_code == 404
        assert (await c.get(BASE + "meetings", headers=auth(app, "secondary"))).json()["total"] == 0
        assert (await c.get(BASE + "meetings", params={"q": "%"})).json()["total"] == 0
        data = (await c.get(endpoint, params={"speaker": "self", "limit": 1, "offset": 1})).json()
        assert data["total_lines"] == 3 and data["lines"][0]["text"] == RECENT[4][1]
        assert "测试报告" in await send(c, TURN, "刚才我答应了什么？", 0)
        assert (
            await c.post(BASE + "sources/pages", json={**p, "revision": 2, "commitments": []})
        ).is_success
        assert (await c.get(endpoint, params={"revision": 1})).status_code == 404
        assert "重新选择" in await send(c, MAIN, "当时怎么说的？", 1)
        assert "推迟一天" in await send(c, MAIN, "刚才会议有哪些决定？", 2)
        assert (await c.delete(BASE + "sources/" + key)).is_success
        assert "重新选择" in await send(c, TURN, "第二条", 3)
        assert (await c.get(endpoint)).status_code == 404
