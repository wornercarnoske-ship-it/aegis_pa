from __future__ import annotations

import asyncio
import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from workbench import auth, workbench

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import Segment
from aegis_pa.memory.common import Conflict
from aegis_pa.memory.contracts import Filter, Page, Query
from aegis_pa.memory.journal import Journal
from aegis_pa.tenancy import tenant_scope


def source_page(**updates):
    return dict(
        {
            "category": "meeting_copilot",
            "session_id": "aegis-design",
            "revision": 1,
            "title": "个人助理评审",
            "started_at": "2026-12-17T09:00:00+08:00",
            "items": [
                {
                    "utterance_key": "a",
                    "speaker": "Self",
                    "start_ms": 0,
                    "end_ms": 3200,
                    "text": "我不建议用图，涉及到关系这块很难维护。",
                },
                {
                    "utterance_key": "b",
                    "speaker": "Self",
                    "start_ms": 92500,
                    "end_ms": 98000,
                    "text": "历史 ASR 的识别记录可以查询 timeline 表。",
                },
            ],
        },
        **updates,
    )


async def test_archive_api_isolation_revisions_and_forgetting(tmp_path: Path):
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/memory/",
            headers=auth(app, "alpha"),
        ) as c,
    ):
        raw = source_page()
        page = await c.post("sources/pages", json=raw)
        assert page.status_code == 200, page.text
        assert (await c.post("sources/pages", json=raw)).json()["replay"]
        assert (await c.post("sources/pages", json=source_page(title="改名"))).status_code == 409
        found = (await c.post("segments/search", json={"query": "识别记录"})).json()
        sid = found["hits"][0]["id"]
        evidence = (await c.get("evidence/" + sid)).json()
        assert evidence["items"][0]["text"] == raw["items"][1]["text"]
        other = auth(app, "beta")
        assert (await c.get("evidence/" + sid, headers=other)).status_code == 404
        assert not (
            await c.post("segments/search", headers=other, json={"query": "识别记录"})
        ).json()["hits"]
        assert (await c.delete("sources/" + page.json()["id"], headers=other)).status_code == 404
        assert (await c.post("sources/pages", json=source_page(revision=2))).status_code == 200
        assert (await c.get("evidence/" + sid)).status_code == 404
        assert (await c.delete("sources/" + page.json()["id"])).status_code == 200
        assert (await c.post("sources/pages", json=source_page(revision=3))).status_code == 409
        assert not (await c.post("segments/search", json={"query": "识别记录"})).json()["hits"]


async def test_profile_activation_scope_and_expiry(tmp_path):
    app = workbench(tmp_path,AEGIS_PERSONAL_MEMORY_MODE="legacy")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/memory/",
            headers=auth(app, "travel"),
        ) as c,
    ):
        p = {"fact_key": "travel.hotel_budget", "value": "700"}
        await c.post("preferences", json=p)
        later = await c.post("preferences?candidate=true", json={**p, "value": "800"})
        assert (await c.get("preferences")).json()[0]["value"] == "700"
        assert (await c.post("preferences/" + later.json()["id"] + "/confirm")).is_success
        assert (await c.get("preferences")).json()[0]["value"] == "800"
        assert (
            await c.post("preferences", json={**p, "context": "session:one", "value": "900"})
        ).is_success
        assert (await c.get("preferences?context=session:one")).json()[0]["value"] == "900"
        assert (await c.get("preferences?context=session:two")).json()[0]["value"] == "800"
        assert (
            await c.post(
                "preferences",
                json={**p, "valid_to": (datetime.now(UTC) - timedelta(days=1)).isoformat()},
            )
        ).status_code == 422
        assert not (await c.get("preferences", headers=auth(app, "other"))).json()
        await c.delete("preferences/" + later.json()["id"])
        assert not (await c.get("preferences")).json()


@pytest.mark.parametrize("postgres", [False, True])
async def test_index_separate_worker_replay_and_bounded_pages(tmp_path, postgres):
    url = (
        os.getenv("AEGIS_TEST_DATABASE_URL")
        if postgres
        else f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"
    )
    if not url:
        pytest.skip("Requires AEGIS_TEST_DATABASE_URL")
    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="legacy")
    db = DatabaseManager(url, personal_memory_mode="legacy")
    await db.init_schema()
    try:
        async with app.router.lifespan_context(app):
            h = app.state
            j = Journal(
                db, h.journal.archive.vault, h.embeddings, h.settings, h.llm_router, h.tool_registry
            )
            tenant = "tenant" + secrets.token_hex(4)
            with tenant_scope(tenant_id=tenant, user_id="one"):
                a = j.archive
                catalog = Page(**source_page(items=[], final=False))
                key = (await a.ingest(catalog))["id"]
                assert (await a.coverage(Filter()))["lexical_ready"] == 0
                with pytest.raises(Conflict):
                    await a.ingest(Page(**source_page(page=3)))
                await a.ingest(Page(**source_page(page=1)))
                jobs = await asyncio.gather(j.process_one(), j.process_one())
                assert sum(bool(row) for row in jobs) == 1
                assert (await a.coverage(Filter()))["vector_ready"] == 1
                result = await j.retrieval.search(Query(query="识别记录"))
                assert result["lexical"] and result["semantic"]
                hit = result["hits"][0]
                assert hit["start_ms"] == 92500
                async with db.session() as sess:
                    seg = await sess.get(Segment, hit["id"])
                    assert "识别记录" not in seg.sealed
                with tenant_scope(tenant_id=tenant, user_id="two"):
                    assert not (await j.retrieval.search(Query(query="识别记录")))["hits"]
                await a.revoke(key)
                assert not await j.jobs()
    finally:
        await db.close()


async def test_temporal_decision_proposal_and_deletion(tmp_path):
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/memory/",
            headers=auth(app, "review"),
        ) as c,
    ):
        page = (await c.post("sources/pages", json=source_page())).json()
        hit = (await c.post("segments/search", json={"query": "关系"})).json()["hits"][0]

        async def decide(kind, day, value, extra=None):
            v = {
                "item_key": "release",
                "project": "pa",
                "kind": kind,
                "value": value,
                "occurred_at": f"2026-12-{day:02}T09:00:00+08:00",
                **(extra or {}),
            }
            r = await c.post("events", json=v)
            assert r.status_code == 200, r.text
            return r.json()

        await decide("decision", 2, "20日")
        await decide("decision", 11, "24日", {"evidence_id": hit["id"]})
        await decide("proposal", 8, "建议改期")

        async def day_of(day):
            r = await c.post(
                "events/list",
                json={"as_of": f"2026-12-{day:02}T18:00:00+08:00", "mode": "decisions"},
            )
            return r.json()["items"]

        assert (await day_of(8))[0]["value"] == "20日"
        assert (await day_of(14))[0]["value"] == "24日"
        assert (
            await c.post("events/list", headers=auth(app, "alien"), json={"mode": "history"})
        ).json()["total"] == 0
        await c.delete("sources/" + page["id"])
        history = (await c.post("events/list", json={"mode": "history"})).json()
        assert not any(i["evidence_id"] == hit["id"] for i in history["items"])
        assert not await day_of(14)


async def test_complete_list_uses_state_not_top_k(tmp_path):
    from aegis_pa.memory.contracts import Item, ItemQuery

    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        for i in range(14):
            await j.items.write(Item(item_key=f"t{i}", kind="commitment", value=f"复查第{i + 1}项"))
        await j.items.write(Item(item_key="t1", kind="completed", value="完成复查"))
        await j.items.write(Item(item_key="t2", kind="cancelled", value="不再复查"))
        unresolved = await j.items.write(
            Item(item_key="quote", kind="commitment", actor="unknown", value="发送报价"),
            candidate=True,
        )
        page = await j.items.query(ItemQuery(mode="open", mine=True, limit=7))
        assert page["total"] == 12 and page["next_offset"] == 7
        more = await j.items.query(ItemQuery(mode="open", mine=True, offset=7))
        assert len({i["id"] for i in page["items"] + more["items"]}) == 12
        await j.items.confirm(unresolved["id"], actor="self")
        assert (await j.items.query(ItemQuery(mode="open", mine=True)))["total"] == 13


async def test_rrf_exact_and_bounded_evidence(tmp_path):
    from aegis_pa.memory.retrieval import fuse

    assert fuse(["one", "both"], ["two", "both"])[0] == "both"
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        j = app.state.journal
        page = Page(
            **source_page(
                items=[
                    dict(
                        utterance_key=str(i), text="航班 MU5101 查询会议", start_ms=i, end_ms=i + 1
                    )
                    for i in range(125)
                ]
            )
        )
        await j.archive.ingest(page)
        await j.process_one()
        found = await j.retrieval.search(Query(query="MU5101"))
        assert len(found["hits"]) == 6 and found["semantic"] == 0
        for h in found["hits"]:
            assert len((await j.archive.evidence(h["id"]))["items"]) <= 8
        assert not (await j.retrieval.search(Query(query="MU5101", project="不相关项目")))["hits"]


async def test_skills_require_publication_and_explicit_schedule(tmp_path):
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/memory/",
            headers=auth(app, "tasks"),
        ) as c,
    ):
        spec = dict(name="my-review", description="我的工作清单", steps=["meetings", "commitments"])
        assert (await c.post("skills", json={**spec, "steps": ["email_send"]})).status_code == 422
        v1 = (await c.post("skills", json=spec)).json()
        path = "skills/" + v1["id"]
        assert (await c.post(path + "/run", json={})).status_code == 409
        await c.post(path + "/publish")
        assert (await c.post(path + "/run", json={})).json()["version"] == 1
        assert (
            await c.post(path + "/run", json={}, headers=auth(app, "elsewhere"))
        ).status_code == 404
        v2 = (await c.post("skills", json=spec)).json()
        await c.post("skills/" + v2["id"] + "/publish")
        assert (await c.post(path + "/run", json={})).status_code == 409
        assert (await c.post(path + "/publish")).is_success
        due = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        assert (
            await c.post(path + "/schedule", json={"next_at": due, "interval_minutes": 10})
        ).is_success
        await c.post(
            "events",
            json={"kind": "commitment", "item_key": "draft", "value": "发设计稿", "due_at": due},
        )
        await asyncio.gather(*(app.state.journal.skills.tick(admin=True) for _ in range(3)))
        inbox = (await c.get("notices")).json()
        assert sorted(i["kind"] for i in inbox) == ["due", "scheduled"]
        result = next(i for i in inbox if i["kind"] == "scheduled")
        assert result["state"] == "ready" and result["result"]["version"] == 1
        assert (await c.post("notices/" + result["id"] + "/ack")).is_success
        await c.post("events", json={"kind": "completed", "item_key": "draft", "value": "已完成"})
        assert not (await c.get("notices")).json()
        assert (await c.post(path + "/disable")).json()["next_at"] is None


async def test_skill_suggestion_is_draft_and_deduplicated(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        s = app.state.journal.skills
        for key in ("1", "1", "2"):
            await s.record("follow-up", key)
        assert not await s.versions()
        for key in ("3", "4"):
            await s.record("follow-up", key)
        (draft,) = await s.versions()
        assert draft["state"] == "draft" and draft["executions"] == 0
        (notice,) = await s.inbox()
        assert notice["kind"] == "suggestion"


async def test_user_grant_read_only_rejects_replay_across_users_and_extra_fields(tmp_path):
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local/api/"
        ) as c,
    ):
        cfg = app.state.settings
        assert (await c.post("memory/delegations", headers=auth(app, "travel"))).status_code == 404
        cfg.memory_delegation_secret = secrets.token_urlsafe(36)
        grant = (await c.post("memory/delegations", headers=auth(app, "travel"))).json()["grant"]
        await c.post(
            "memory/preferences",
            headers=auth(app, "travel"),
            json={"fact_key": "travel.hotel_budget", "value": "700元"},
        )
        headers = {
            "Authorization": "Bearer " + cfg.memory_delegation_secret,
            "X-Aegis-Read-Grant": grant,
            "X-Halliday-Deadline-Ms": "5000",
        }
        payload = {"user_id": "owner", "query": "我的酒店预算", "request_id": "req"}

        async def read(**updates):
            return await c.post("memory/delegated-read", headers=headers, json={**payload, **updates})

        from pa_model_fixture import script
        script(app.state,dict(mode="preferences"),dict(op="read",targets=["p1"]),dict(mode="skill"))
        assert "700" in (await read()).json()["answer"]
        assert (await read(user_id="other")).status_code == 403
        assert (await read(tool="email_send")).status_code == 422
        assert (await read(query="帮我发给张总")).json()["status"] == "forbidden"
        assert (await read(query="运行技能")).json()["status"] == "forbidden"
        headers["X-Halliday-Deadline-Ms"] = "0"
        assert (await read()).status_code == 504
        headers.pop("X-Aegis-Read-Grant")
        assert (await read()).status_code == 403
        headers.pop("Authorization")
        assert (await read()).status_code == 401


async def test_memory_answer_quotes_no_scope_leak_and_time_boundaries(tmp_path):
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/memory/",
            headers=auth(app, "travel"),
        ) as c,
    ):
        assert (
            await c.post("sources/pages", json=source_page(ended_at="2026-12-17T11:30:00+08:00"))
        ).is_success
        from pa_model_fixture import script
        script(app.state,dict(mode="history"),dict(op="transcript",field="lines"),dict(lines=[2]),dict(mode="history"))
        data = (await c.post("ask", json={"query": "查询历史 ASR 的识别记录原话"})).json()
        assert data["evidence"][0]["start_ms"] == 92500
        actual = await c.post(
            "ask",
            json={
                "mode": "statistics",
                "query": "会议时长",
                "start": "2026-12-17T10:00:00+08:00",
                "end": "2026-12-17T11:00:00+08:00",
            },
        )
        assert actual.json()["data"]["minutes"] == 60
        assert (
            await c.post(
                "ask", headers=auth(app, "elsewhere"), json={"query": "查询历史 ASR 的识别记录原话"}
            )
        ).json()["status"] == "no_evidence"


async def test_owner_import_and_context_revision(tmp_path):
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/memory/",
            headers=auth(app, "review"),
        ) as c,
    ):
        data = source_page()
        assert (
            await c.post("sources/import", json={"owner": "someone", "page": data})
        ).status_code == 403
        assert (await c.post("sources/import", json={"owner": "owner", "page": data})).is_success
        q = {"query": "会议记录中识别记录的原话", "mode": "history", "context": "session:abc"}
        from pa_model_fixture import script
        follow_op=dict(op="transcript",field="lines",followup=True)
        script(app.state,dict(op="transcript",field="lines"),dict(lines=[2]),follow_op,dict(lines=[1]),follow_op)
        response = (await c.post("ask", json=q)).json()
        assert response["status"] == "answered"
        followup = {**q, "query": "刚才那场会议提到关系的原话"}
        assert (await c.post("ask", json=followup)).json()["status"] == "answered"
        assert (await c.post("ask", json={**followup, "context": "session:other"})).json()[
            "status"
        ] == "needs_clarification"
        assert (
            await c.post("sources/import", json={"owner": "owner", "page": dict(data, revision=2)})
        ).is_success
        assert (await c.post("ask", json=followup)).json()["status"] == "no_evidence"
        assert (
            await c.post("sources/pages", json=dict(data, items=data["items"] * 65))
        ).status_code == 422


async def test_catalog_only_and_explicit_memory_tool(tmp_path):
    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="legacy")
    async with app.router.lifespan_context(app):
        from aegis_pa.memory.assistant import ask
        from aegis_pa.memory.contracts import PersonalRequest, Preference

        j = app.state.journal
        await j.archive.ingest(
            Page(**source_page(items=[], final=False, summary="按会议片段检索个人记忆"))
        )
        result = await ask(j, PersonalRequest(query="个人记忆会议片段", mode="history"))
        assert result["status"] == "partial" and "摘要" in result["answer"]
        await j.profiles.write(Preference(fact_key="travel.hotel_budget", value="700"))
        spec = app.state.tool_registry.get_spec("memory_search")
        assert "700" in (await spec.handler({"query": "travel.hotel_budget"})).content
        assert (await j.archive.coverage(Filter()))["lexical_ready"] == 0
