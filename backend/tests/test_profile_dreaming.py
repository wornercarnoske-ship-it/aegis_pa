"""运行 evals/profile_dreaming.jsonl 的原句，验证持久状态、确认和遗忘。"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from pa_model_fixture import BUDGET, proposals, script, write
from sqlalchemy import update
from workbench import auth, workbench

from aegis_pa.db.models import SessionNodeRecord
from aegis_pa.memory import dreaming, preference_dream
from aegis_pa.memory.markdown_memory import USER
from aegis_pa.tenancy import tenant_scope

CASES = [
    json.loads(line)
    for line in (Path(__file__).parents[2] / "evals/profile_dreaming.jsonl")
    .read_text()
    .splitlines()
]


@pytest.fixture
async def client(tmp_path):
    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="direct")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/",
            headers=auth(app, "profile"),
        ) as c,
    ):
        with tenant_scope(tenant_id="profile", user_id="owner"):
            yield app, c


async def add_dialog(h, text, **options):
    role = options.get("role", "user")
    sid = (await h.tree_store.create_session(session_kind=options.get("session_kind", "chat")))[
        "id"
    ]
    node = await h.tree_store.append_node(
        session_id=sid,
        parent_id=None,
        role=role,
        node_type=role,
        content=text,
        tainted=options.get("tainted", False),
        provenance=options.get("provenance", "owner_direct"),
    )
    if options.get("late_taint"):
        await h.tree_store.append_node(
            session_id=sid,
            parent_id=node["id"],
            role="tool",
            node_type="tool_result",
            content="外部数据",
            provenance="untrusted_email",
            tainted=True,
        )
    return sid


async def run(c, session_id=None):
    response = await c.post("memory/dream", json={"session_id": session_id} if session_id else {})
    assert response.is_success, response.text
    report = response.json()["summary"]
    assert report["status"] == "ok"
    return report


async def values(c, *, history=False):
    response = await c.get("memory/preferences", params={"history": history})
    assert response.is_success, response.text
    return response.json()


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
async def test_profile_dreaming_case(client, case):
    app, c = client
    h = app.state
    text = case["text"]
    expected = case["expected"]
    delayed = case["entry"] == "dialog"
    # Fixture values represent the model's proposed operations, not correct intent assessment.
    if delayed:
        script(h, *proposals(*expected.items()))
    else:
        script(h, *(BUDGET if case.get("needs_unit") else write(*next(iter(expected.items())))))
    with respx.mock(assert_all_mocked=True) as network:
        if delayed:
            sid = await add_dialog(h, **case)
            assert not await values(c, history=True)
            report = await run(c, sid)
            assert report["candidate_count"] == len(expected)
        else:
            payload = {"message_id": case["id"], "content": text}
            answer = await c.post("main/message", json=payload)
            assert answer.is_success and answer.json()["status"] == "completed", answer.text
            assert (await c.post("main/message", json=payload)).json()["idempotent_replay"]
            assert not (await run(c))["candidate_count"]
        records = await values(c, history=True)
        assert len(records) == len(expected)
        assert {x["fact_key"]: x["value"] for x in records} == expected
        for item in records:
            if delayed or case.get("needs_unit"):
                assert item["status"] == "candidate"
                assert item["source_quote"] == text
                assert item["value"] not in (await h.artifact_store.get_text(USER) or "")
                path = f"memory/preferences/{item['id']}/confirm"
                if case.get("needs_unit"):
                    assert item["requires_unit"]
                    assert (await c.post(path)).status_code == 422
                    path += "?unit=night"
                assert (await c.post(path)).is_success
            else:
                assert item["status"] == "active"
        current = await values(c)
        if case.get("needs_unit"):
            assert current[0]["value"] == "每晚700元"
        else:
            assert {x["fact_key"]: x["value"] for x in current} == expected
        profile = await h.artifact_store.get_text(USER)
        for value in current:
            assert value["value"] in profile
        assert not (await run(c))["candidate_count"]
        assert not await h.artifact_store.get_text("MEMORY.md")
        assert not await h.artifact_store.list_keys("topics/")
        assert not await h.artifact_store.list_keys("sessions/")
        assert not network.calls


async def test_manual_scope_duplicates_dismiss_and_forget(client):
    app, c = client
    h = app.state
    script(
        h,
        *proposals(("user.city", "杭州")),
        *proposals(("travel.transport", "高铁")),
        *proposals(("travel.transport", "高铁")),
    )
    one = await add_dialog(h, "我常住杭州。")
    await add_dialog(h, "我出差一般坐高铁。")
    await add_dialog(h, "我出差一般坐高铁。")
    assert (await run(c, one))["candidate_count"] == 1
    (first,) = await values(c, history=True)
    assert first["fact_key"] == "user.city"
    assert (await c.delete("memory/preferences/" + first["id"])).is_success
    assert (await run(c, one))["scanned_nodes"] == 0
    assert (await run(c))["candidate_count"] == 1
    (second,) = await values(c, history=True)
    assert second["fact_key"] == "travel.transport"
    assert (await c.post(f"memory/preferences/{second['id']}/confirm")).is_success
    assert "高铁" in await h.projector.preload_profile(one)
    # 还没有整理的对话也不能在遗忘后重新生成候选。
    await add_dialog(h, "我一般出差都坐高铁。")
    assert (await c.delete("memory/preferences/" + second["id"])).is_success
    assert "高铁" not in await h.projector.preload_profile(one)
    for _ in range(2):
        assert (await run(c))["candidate_count"] == 0
        assert not await values(c, history=True)
    assert "高铁" not in (await c.get("memory/dreams")).json()["dreams_md"]


async def test_dreaming_schedule_timezone_idle_and_consent(client, monkeypatch):
    app, c = client
    h = app.state
    script(h, *proposals(("user.city", "深圳")), *proposals(("user.city", "北京")))
    path = "memory/dream/settings"
    assert (await c.get(path)).json()["enabled"]
    assert (await c.put(path, json={"enabled": False, "timezone": "Asia/Shanghai"})).is_success
    assert (await c.put(path, json={"enabled": True, "timezone": "not/real"})).status_code == 422
    await add_dialog(h, "我住在北京。")
    engine = h.dreaming
    assert (await engine.run_consolidation(interval=60))["status"] == "not_due"
    base = datetime(2032, 5, 31, 18, 0, tzinfo=UTC)
    monkeypatch.setattr(preference_dream, "now", lambda: base)
    opt = {"enabled": True, "timezone": "Asia/Shanghai"}
    assert (await c.put(path, json=opt)).json() == opt
    assert (await c.get(path, headers=auth(app, "other"))).json()["enabled"]
    sid = await add_dialog(h, "我常住深圳。")
    async with h.db.session() as db:
        await db.execute(
            update(SessionNodeRecord)
            .where(SessionNodeRecord.session_id == sid)
            .values(created_at=base + timedelta(minutes=55))
        )
    # 当地 02:59 尚未到点，03:00 距离发言仅过了五分钟。
    for minute in (59, 60):
        stamp = base + timedelta(minutes=minute)
        monkeypatch.setattr(dreaming, "now", lambda t=stamp: t)
        assert (await engine.run_consolidation(interval=60))["status"] == "not_due"
    monkeypatch.setattr(dreaming, "now", lambda: base + timedelta(minutes=71))
    await engine.run_due(300)
    (pending,) = await values(c, history=True)
    assert pending["value"] == "深圳"
    assert not await values(c)
    assert (await engine.run_consolidation(interval=60))["status"] == "not_due"
    assert (await c.put(path, json={**opt, "enabled": False})).is_success
    assert (await engine.run_consolidation(interval=60))["status"] == "not_due"
    # 手动授权历史只补扫启用前的那条对话，无需重读自动整理过的发言。
    assert (await run(c, sid))["scanned_nodes"] == 0
    assert (await run(c))["scanned_nodes"] == 1
    assert (await run(c))["scanned_nodes"] == 0


async def test_direct_profile_cas_and_keep_handwritten(client):
    app, c = client
    h = app.state
    script(h, *proposals(("user.city", "杭州")))
    await h.artifact_store.put_text(USER, "# 手写说明\n")
    await h.artifact_store.put_text("MEMORY.md", "旧版目录\n")
    old = await c.post("memory/preferences", json={"fact_key": "user.city", "value": "上海"})
    assert old.is_success
    assert "上海" in await h.projector.preload_profile("main")
    assert "旧版目录" not in await h.projector.preload_profile("main")
    sid = await add_dialog(h, "我常住杭州。")
    await run(c, sid)
    pending, _ = await values(c, history=True)
    assert pending["status"] == "candidate"
    assert "杭州" not in await h.projector.preload_profile("main")
    latest = await c.post("memory/preferences", json={"fact_key": "user.city", "value": "南京"})
    assert latest.is_success
    assert (await c.post(f"memory/preferences/{pending['id']}/confirm")).status_code == 409
    assert (await h.artifact_store.get_text(USER)).splitlines() == [
        "# 手写说明",
        "- `user.city` 南京",
    ]
    assert (await h.artifact_store.get_text("memory_meta/previous_index.md")) == "旧版目录\n"
    assert not (await c.get("memory/preferences", headers=auth(app, "other"))).json()
    assert (
        await c.post(f"memory/preferences/{pending['id']}/confirm", headers=auth(app, "other"))
    ).status_code == 404


async def message(c, number, content):
    payload = {"content": content, "message_id": f"event-{number}"}
    response = await c.post("main/message", json=payload)
    assert response.is_success and response.json()["status"] == "completed", response.text


async def test_forget_field_before_dreaming_and_with_stale_candidates(client):
    app, c = client
    h = app.state
    with respx.mock(assert_all_mocked=True) as network:
        key = "user.city"
        script(
            h,
            "memory",
            dict(op="forget", key=key),
            *proposals((key, "上海")),
            *write(key, "北京"),
            *proposals((key, "南京")),
            *write(key, "北京"),
            *proposals((key, "杭州")),
            "memory",
            dict(op="forget", target="p1"),
            *write(key, "天津"),
        )
        await add_dialog(h, "我常住上海。")
        await message(c, 1, "请忘掉我的常住城市。")
        assert (await run(c))["candidate_count"] == 0
        await add_dialog(h, "我常住南京。")
        await message(c, 2, "记住，我住在北京。")
        # 旧发言不得覆盖用户刚指定的新值。
        assert (await run(c))["candidate_count"] == 0
        await message(c, 3, "记住，我住在北京。")
        assert len(await values(c, history=True)) == 1
        await add_dialog(h, "我常住杭州。")
        assert (await run(c))["candidate_count"] == 1
        records = await values(c, history=True)
        assert {x["status"] for x in records} == {"active", "candidate"}
        ids = {item["source_node"] for item in records}
        assert not await h.journal.profiles.forgotten_sources(ids)
        await message(c, 4, "忘掉我的常住城市。")
        assert not await values(c, history=True)
        assert await h.journal.profiles.forgotten_sources(ids) == ids
        assert "常住城市" not in await h.projector.preload_profile("main")
        assert "北京" not in await h.projector.preload_profile("main")
        await message(c, 5, "记住，我住在天津。")
        (fresh,) = await values(c, history=True)
        assert fresh["value"] == "天津"
        assert not network.calls


async def test_budget_ask_followup_and_trip_unit(client):
    app, c = client
    with respx.mock(assert_all_mocked=True) as network:
        script(app.state, *BUDGET, "memory", dict(op="confirm", unit="trip"))
        await message(c, 1, "记住我以后出差酒店预算控制在 700 元以内。")
        (pending,) = await values(c, history=True)
        assert pending["requires_unit"] and not await values(c)
        await message(c, 2, "按整次住宿算。")
        (saved,) = await values(c)
        assert saved["id"] == pending["id"] and saved["value"] == "整次住宿700元"
        assert "整次住宿700元" in await app.state.projector.preload_profile("main")
        assert not network.calls


async def test_edit_user_document_keeps_managed_rows_and_increments_revision(client):
    app, c = client
    h = app.state
    path = "workspace/user-profile"
    entry = await c.post("memory/preferences", json={"fact_key": "user.city", "value": "北京"})
    assert entry.is_success
    snapshot = (await c.get(path)).json()["user_md"]
    revision = await h.projector.memory_revision()
    for invalid in ("", snapshot.replace("北京", "上海"), snapshot * 2):
        response = await c.put(path, json={"content": invalid})
        assert response.status_code == 422 and "逐条" in response.json()["detail"]
    assert await h.projector.memory_revision() == revision
    new = "偏好先给结论。\n" + snapshot
    assert (await c.put(path, json={"content": new})).is_success
    assert (await c.get(path)).json()["user_md"] == new
    assert await h.projector.memory_revision() == revision + 1
    assert (await c.delete("memory/preferences/" + entry.json()["id"])).is_success
    # 旧编辑器快照也不能恢复已经删除的偏好。
    assert (await c.put(path, json={"content": new})).status_code == 422
    assert (await c.get(path)).json()["user_md"] == "偏好先给结论。\n"
