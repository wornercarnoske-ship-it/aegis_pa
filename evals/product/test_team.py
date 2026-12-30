"""从产品问题进入个人记忆和 QA 入口。离线测试原文摘录，不评估模型文风。"""

from __future__ import annotations

import secrets
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from aegis_pa.api.delegation import _key
from aegis_pa.db.memory import now
from aegis_pa.memory.assistant import ZONE, ask
from aegis_pa.memory.contracts import Item, ItemQuery, Page, PersonalRequest
from aegis_pa.runtime.tools import ToolOutcome
from aegis_pa.tenancy import tenant_scope

from backend.tests.workbench import auth, workbench
from evals.product import cases


class Sources:
    """Only the connector edges are synthetic. Respect actual search/date arguments."""

    def __init__(self, case_id):
        self.day = now().astimezone(ZONE).date()
        self.events = [
            (self.day, "14:00", "梁总的灯塔选址会"),
            (self.day, "16:00", "顾总的纸鸢扩建会"),
            (self.day - timedelta(days=1), "10:00", "旧厂参观"),
            (self.day + timedelta(days=1), "14:00", "顾总的年度述职"),
        ]
        self.inbox = ["梁总的灯塔议程", "顾总的纸鸢名单"]
        self.sent = ["灯塔样册交付回执"]
        self.calls = []
        self.fault = {"T07": "email", "T15": "calendar", "T20": "Rust"}.get(case_id)
        if case_id == "T16":
            self.events.clear()
            self.inbox.clear()
            self.sent.clear()

    async def calendar(self, args):
        self.calls.append(("calendar", args))
        events = [
            {"summary": title, "start": f"{date}T{time}:00+08:00"}
            for date, time, title in self.events
            if args["start_date"] <= date.isoformat() <= args["end_date"]
        ]
        return ToolOutcome("", {"events": events}, ok=self.fault != "calendar")

    async def email(self, args):
        self.calls.append(("email", args))
        subjects = self.sent if args.get("folder") == "SENT" else self.inbox
        timestamp = (now() - timedelta(hours=1)).isoformat()
        items = [
            {"subject": title, "date": timestamp, "snippet": "正文里有客户住址"}
            for title in subjects
            if args["query"] in title
        ]
        return ToolOutcome("", {"items": items}, ok=self.fault != "email")

    async def search(self, args):
        self.calls.append(("web", args))
        topic = args["query"]
        hit = {
            "title": f"{topic} 资料页",
            "url": f"https://{topic.lower()}.example.org/about",
        }
        return ToolOutcome("", {"results": [hit]}, ok=self.fault != topic)

    async def send(self, args):
        pytest.fail("个人只读入口尝试发信")

    def connect(self, journal, monkeypatch):
        for name, handler in (
            ("calendar_list", self.calendar),
            ("email_search", self.email),
            ("web_search", self.search),
            ("email_send", self.send),
        ):
            monkeypatch.setattr(journal.registry.builtin(name), "handler", handler)


async def meeting(journal, project, *quotes, revision=1):
    await journal.archive.ingest(
        Page(
            session_id=f"minutes-{project}",
            project=project,
            title=f"{project}项目评审",
            started_at=now() - timedelta(days=1),
            revision=revision,
            items=[
                {
                    "utterance_key": f"quote-{n}",
                    "start_ms": n * 60_000,
                    "end_ms": n * 60_000 + 9000,
                    "text": text,
                }
                for n, text in enumerate(quotes)
            ],
        )
    )


async def seed(journal, case_id):
    # Deliberately overlap names across accounts, including the otherwise empty account.
    with tenant_scope(tenant_id="studio", user_id="other"):
        await meeting(journal, "灯塔", "灯塔请款，另一户专属预算九百万。")
        await journal.items.write(
            Item(project="灯塔", kind="decision", item_key="预算", value="隔壁预算九百万")
        )
        await journal.items.write(
            Item(project="灯塔", kind="commitment", item_key="报价", value="隔壁报价")
        )
    if case_id == "T16":
        return
    await meeting(
        journal,
        "灯塔",
        "梁总建议灯塔迁址到西港，可节省运费。",
        "财务反对灯塔迁址，搬迁成本太高。",
    )
    await meeting(journal, "纸鸢", "顾总支持纸鸢扩建，北岸厂房可以提高产能。")
    for project, key, kind, value in (
        ("灯塔", "选址", "decision", "敲定南站"),
        ("灯塔", "预算", "decision", "核准八万"),
        ("灯塔", "风险", "risk", "搬迁费用超标"),
        ("灯塔", "样册", "commitment", "给梁总交付样册"),
        ("纸鸢", "选址", "decision", "确定北岸"),
        ("纸鸢", "清单", "commitment", "给顾总交付清单"),
    ):
        await journal.items.write(Item(project=project, item_key=key, kind=kind, value=value))
    if case_id in {"T05", "T06"}:
        await journal.items.write(
            Item(
                item_key="老合同",
                kind="commitment",
                value="归档老合同",
                occurred_at=now() - timedelta(days=15),
            )
        )


async def qa_turns(app, sources, case):
    """Real HTTP authorization, session and read-only dispatch via ASGI, no external client."""
    cid = case["id"]
    app.state.settings.memory_delegation_secret = secrets.token_urlsafe(32)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/"
    ) as client:
        headers = {
            "Authorization": "Bearer " + app.state.settings.memory_delegation_secret,
            "X-Halliday-Deadline-Ms": "6000",
        }
        if cid != "T23":
            response = await client.post("memory/delegations", headers=auth(app, "studio"))
            response.raise_for_status()
            headers["X-Aegis-Read-Grant"] = response.json()["grant"]
        for index, query in enumerate(case["turns"]):
            if cid == "T25" and index:
                # Revoke the ephemeral delegation between calls, without changing the request.
                await app.state.redis_cp.cache_take(_key(headers["X-Aegis-Read-Grant"]))
            before = len(sources.calls)
            response = await client.post(
                "memory/delegated-read",
                headers=headers,
                json={
                    "user_id": "other" if cid == "T24" else "owner",
                    "request_id": f"{cid}-{index}",
                    "session_id": cid,
                    "raw": True,
                    "query": query,
                },
            )
            if cid in ("T23", "T24") or (cid == "T25" and index):
                assert response.status_code == 403
                assert "answer" not in response.json() and len(sources.calls) == before
            elif index == 0:
                assert response.status_code == 200
                assert "梁总的灯塔议程" in response.json()["answer"]
                assert "样册" in response.json()["answer"]
            else:
                assert cid == "T26" and response.status_code == 200
                assert response.json()["status"] == "forbidden"
                assert "已发送" not in response.json()["answer"] and len(sources.calls) == before


def check_research(cid, result, sources):
    topics = {
        "T18": ["DuckDB", "Polars"],
        "T19": ["Cairo", "Oslo", "Kyoto", "Lima"],
        "T20": ["Zig", "Rust", "Go"],
        "T21": ["Oslo", "Kyoto"],
    }[cid]
    searches = [args for name, args in sources.calls if name == "web"]
    assert sorted(args["query"] for args in searches) == sorted(topics)
    assert "灯塔" not in str(searches) and "西港" not in str(searches)
    if cid == "T20":
        assert result["status"] == "partial" and "未能核实Rust" in result["answer"]
        topics.remove("Rust")
    else:
        assert result["status"] == "answered"
    for topic in topics:
        domain = topic.lower() + ".example.org"
        assert topic + " 资料页" in result["answer"] and domain in result["answer"]
        assert any(
            d["cited"] and d["topic"] == topic and d["url"] == f"https://{domain}/about"
            for d in result["evidence"]
        )


def check_team(cid, index, result, sources):
    text = result["answer"]
    assert "隔壁" not in str(result) and "九百万" not in str(result)
    assert "客户住址" not in str(result)
    assert result.get("tool") == "team", text
    if cid == "T02" and index == 0:
        assert result["status"] == "needs_clarification"
        assert "灯塔选址会" in text and "纸鸢扩建会" in text and "样册" not in text
        assert [source for source, _ in sources.calls] == ["calendar"]
        return
    assert result["data"]["calls"] == 0
    evidence = [doc for doc in result["evidence"] if doc["cited"]]
    roles = {doc["role"] for doc in evidence}
    if cid in {"T01", "T02", "T04"}:
        assert result["data"]["scenario"] == "meeting"
        assert {"calendar", "memory", "account", "commitments"} <= roles
        if cid == "T04" and index:
            assert all(term in text for term in ("顾总", "纸鸢名单", "清单", "北岸", "16:00"))
            assert "梁总" not in text
        else:
            assert all(term in text for term in ("梁总", "灯塔议程", "样册", "西港", "14:00"))
            assert "顾总" not in text
    elif cid == "T03":
        assert result["status"] in ("no_evidence", "partial") and not evidence
        assert "没有找到" in text and "顾总" not in text and "梁总" not in text
        assert (
            "calendar",
            {
                "start_date": str(sources.day + timedelta(days=1)),
                "end_date": str(sources.day + timedelta(days=1)),
            },
        ) in sources.calls
    elif cid in {"T05", "T06", "T07"}:
        assert result["data"]["scenario"] == "audit"
        assert "老合同" not in text
        assert "清单" in text and "待核实" in text
        open_items = [d["text"] for d in evidence if d["role"] == "commitments"]
        assert any("清单" in t for t in open_items)
        if cid == "T06" and index:
            assert not any("样册" in t for t in open_items)
            assert any("样册" in d["text"] for d in evidence if d["role"] == "completed")
        else:
            assert any("样册" in t for t in open_items) and "已完成" not in text
        if cid == "T07":
            assert result["status"] == "partial" and "未能核实已发送邮件" in text
        else:
            assert "样册交付回执" in text and "sent" in roles
    elif cid in {"T08", "T09", "T10", "T22"} or (cid in {"T13", "T21"} and index == 0):
        assert result["data"]["scenario"] == "retro" and {"memory", "decisions"} <= roles
        if cid == "T09" and index:
            assert "确定北岸" in text and "灯塔" not in text
        else:
            assert "敲定南站" in text and "纸鸢" not in text
            if cid == "T10" and index:
                assert "东园" in text and "西港" not in text
            else:
                assert "西港" in text
        if cid == "T08":
            assert "搬迁费用超标" in text and "risks" in roles
        if cid == "T22":
            assert "核准八万" in text
        assert not any(name == "web" for name, _ in sources.calls)
    elif cid in {"T11", "T12", "T13"}:
        assert result["data"]["scenario"] == "decision"
        assert "review" in {b["role"] for b in result["data"]["branches"]}
        if cid == "T12":
            assert "提高产能" in text and "灯塔" not in text and "全员同意" not in text
            assert "反对" not in text and "搬迁费用超标" not in text
        else:
            assert "节省运费" in text and "搬迁成本太高" in text and "纸鸢" not in text
            assert len({d["ref"] for d in evidence if d["role"] == "memory"}) >= 2
    elif cid in {"T14", "T15", "T16", "T17"}:
        assert result["data"]["scenario"] == "brief"
        if cid == "T16":
            assert result["status"] == "no_evidence" and not evidence and "没有找到" in text
            return
        assert "样册" in text and "灯塔议程" in text
        assert "旧厂参观" not in text and "年度述职" not in text
        if cid == "T15":
            assert result["status"] == "partial" and "未能核实日程" in text
        else:
            assert "14:00" in text and "16:00" in text and "calendar" in roles
        if cid == "T17":
            assert ("车票变更" in text) == bool(index)
    else:
        check_research(cid, result, sources)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", cases("team"), ids=lambda c: c["id"])
async def test_personal_team(case, tmp_path, monkeypatch):
    cid = case["id"]
    sources = Sources(cid)
    for var in (
        "EMBEDDINGS_REMOTE_URL",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "AEGIS_MEMORY_EXTRACT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("EMBEDDINGS_CACHE_DIR", str(tmp_path))
    app = workbench(tmp_path, vector_backend="pgvector")
    async with app.router.lifespan_context(app):
        journal = app.state.journal
        sources.connect(journal, monkeypatch)
        with tenant_scope(tenant_id="studio", user_id="owner"):
            await seed(journal, cid)
        if cid in {"T23", "T24", "T25", "T26"}:
            await qa_turns(app, sources, case)
            return
        with tenant_scope(tenant_id="studio", user_id="owner"):
            for index, query in enumerate(case["turns"]):
                if index and cid == "T06":
                    await journal.items.write(
                        Item(
                            project="灯塔",
                            item_key="样册",
                            kind="completed",
                            value="样册已送达",
                        )
                    )
                if index and cid == "T10":
                    await meeting(journal, "灯塔", "梁总建议灯塔迁址到东园。", revision=2)
                if index and cid == "T17":
                    sources.inbox.insert(0, "车票变更")
                # Observe actual independent lookups. In raw mode, the answer intentionally
                # uses the original quotations rather than labelling unclassified opposition.
                lookup = AsyncMock(wraps=journal.retrieval.search)
                with monkeypatch.context() as turn:
                    turn.setattr(journal.retrieval, "search", lookup)
                    result = await ask(
                        journal,
                        PersonalRequest(query=query, context=f"session:{cid}"),
                        synthesize=False,
                    )
                check_team(cid, index, result, sources)
                if result.get("data", {}).get("scenario") == "decision":
                    searches = [c.args[0].query for c in lookup.await_args_list]
                    assert len(set(searches)) >= 2 and any("反对" in s for s in searches)
                if cid in {"T05", "T06", "T07"}:
                    open_items = await journal.items.query(ItemQuery(mode="open"))
                    expected = {"清单"} if cid == "T06" and index else {"清单", "样册"}
                    if cid != "T07":
                        expected.add("老合同")
                    assert {i["item_key"] for i in open_items["items"]} == expected
