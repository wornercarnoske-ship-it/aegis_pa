"""Opt-in integration check for a disposable PostgreSQL DB with an unprivileged owner."""

import os
import re
import secrets

import httpx
import pytest
import respx
from pa_model_fixture import add, read, script
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from workbench import auth

from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.db.memory import Profile
from aegis_pa.db.models import TenantDocumentRecord
from aegis_pa.memory.markdown_memory import INDEX, USER
from aegis_pa.tenancy import tenant_scope


async def test_postgres_personal_notes(tmp_path):
    uri = os.getenv("PA_NOTES_TEST_DATABASE_URL")
    if not uri:
        pytest.skip("set PA_NOTES_TEST_DATABASE_URL to a disposable local pa_notes_* database")
    url = make_url(uri)
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host != "127.0.0.1"
        or not re.fullmatch(r"pa_notes_[a-z0-9_]+", url.database or "")
        or url.query
    ):
        pytest.fail("requires an isolated local pa_notes_* test database")
    cfg = Settings(
        _env_file=None,
        DATABASE_URL=uri,
        REDIS_URL="",
        AEGIS_EXECUTION_MODE="inline",
        AEGIS_SESSION_SECRET=secrets.token_urlsafe(32),
        AEGIS_AUTH_PASSPHRASE=secrets.token_hex(16),
        AEGIS_ENTERPRISE_MODE=True,
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=False,
        AEGIS_PERSONAL_MEMORY_MODE="direct",
        AEGIS_MEETING_HISTORY_URL="",
        AEGIS_DB_ENABLE_RLS=True,
        AEGIS_DB_RLS_ROLE="",
        MODEL_DECISION_ENABLED=False,
    )
    cfg.workspace_dir = tmp_path
    cfg.mcp_lock_path = tmp_path / "mcp-lock.json"
    app = create_app(cfg)
    owner = "notes-" + secrets.token_hex(6)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/memory/",
            headers=auth(app, owner),
        ) as client,
    ):
        db = app.state.db
        await db.init_schema()
        with respx.mock(assert_all_mocked=True) as external:
            draft = {"content": "备用钥匙在鞋柜第二层。", "tags": ["家里"], "origin": "app-01"}
            note = (await client.post("notes", json=draft)).json()
            assert note["id"] == (await client.post("notes", json=draft)).json()["id"]
            assert (await client.get("notes?q=备用 钥匙")).json()["total"] == 1
            assert (await client.get("notes?q=家里")).json()["total"] == 1
            assert (await client.get("notes?q=钥匙丢失")).json()["total"] == 0
            preference = {"fact_key": "travel.hotel_budget", "value": "每晚700元"}
            saved = (await client.post("preferences", json=preference)).json()
            assert saved["status"] == "active" and "700" in (await client.get("preferences")).text
            page = {
                "session_id": "review",
                "started_at": "2026-11-03T10:00:00+08:00",
                "revision": 1,
                "page": 0,
                "title": "产品评审",
                "decisions": ["先做样机", "下周五复评"],
                "items": [
                    {"utterance_key": "a", "start_ms": 1, "end_ms": 1000, "text": "下周五复评"}
                ],
            }
            source = (await client.post("sources/pages", json=page)).json()["id"]
            bookmark = {"source_id": source, "source_revision": 1, "decision_index": 1}
            ref = (await client.post("notes", json=bookmark)).json()
            assert not ref["content"] and "复评" not in (await client.get("notes")).text
            path = f"notes/{ref['id']}"
            assert (await client.get(path)).json()["content"] == "下周五复评"
            assert (await client.delete("sources/" + source)).is_success
            assert "不可" in (await client.get(path)).json()["title"]
            # 已有一条钥匙笔记，停车记录是第二条。保留真实的存储和历史过滤流程。
            script(app.state, *add("车停在 B2 的 365 号"), *read("n2"))
            for i, message in enumerate(("记一下车停在 B2 的 365 号。", "车停在哪儿？")):
                reply = await client.post(
                    "http://local/api/main/message",
                    json={"message_id": f"note-{i}", "content": message},
                )
                assert reply.is_success and "B2" in reply.json()["content"]
            with tenant_scope(tenant_id=owner, user_id="owner"):
                history = app.state.history_recall
                assert not (await history.search(query="365"))["matches"]
                sid = reply.json()["main_session_id"]
                # 只核对私人内容，随机 ID 或时间戳的微秒部分也可能包含 365。
                context = await app.state.tree_store.get_context_path(sid)
                assert len(context) == 4
                assert all(
                    node["content"] == "[私人记录已隐藏]" and not node["details"]
                    for node in context
                )
                assert "365 号" not in str(context)
                branch = await app.state.tree_store.get_branch_path(sid)
                assert "B2 的 365 号" in branch[-1]["content"]
                # 新版笔记和偏好写入 Markdown，书签和历史偏好仍由各自的表隔离。
                async with db.session() as conn:
                    rows = await conn.scalars(
                        select(TenantDocumentRecord).where(
                            TenantDocumentRecord.doc_key.in_((INDEX, USER))
                        )
                    )
                    docs = {row.doc_key: row for row in rows}
                    assert note["id"] in docs[INDEX].content
                    assert preference["value"] in docs[USER].content
                    legacy_id = secrets.token_hex(16)
                    conn.add(
                        Profile(
                            id=legacy_id,
                            tenant_id=owner,
                            user_id="owner",
                            context="default",
                            fact_key=preference["fact_key"],
                            value="每晚600元",
                            status="superseded",
                            origin="user",
                        )
                    )
            assert not external.calls
        # Deliberately omit application filters here to test the database policy itself.
        for tenant, user, expected in [
            (owner, "owner", 1),
            (owner, "other", 0),
            (owner + "-other", "owner", 0),
        ]:
            with tenant_scope(tenant_id=tenant, user_id=user):
                async with db.session() as conn:
                    for table, key in [
                        ("tenant_documents", docs[INDEX].id),
                        ("tenant_documents", docs[USER].id),
                        ("pa_personal_notes", ref["id"]),
                        ("pa_profile_revisions", legacy_id),
                        ("pa_sources", source),
                    ]:
                        assert (
                            await conn.scalar(
                                text(f"SELECT count(*) FROM {table} WHERE id=:id"), {"id": key}
                            )
                            == expected
                        )
        async with db.session() as conn:
            assert await conn.scalar(text("SELECT to_regclass('ix_pa_note_terms') IS NOT NULL"))
            assert not await conn.scalar(text("SELECT 1 FROM pg_extension WHERE extname='vector'"))
