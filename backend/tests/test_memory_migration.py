"""旧版画像与 SQLite 虚表迁移的隔离回归。"""

import pytest
from sqlalchemy import select, text

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import Profile, owner
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.memory.dreaming import DreamingEngine
from aegis_pa.memory.maintenance import preview_terms, review_profiles, switch_terms
from aegis_pa.memory.markdown_memory import USER
from aegis_pa.memory.store import MemoryStore
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.tenancy import tenant_scope


@pytest.fixture
async def memory(tmp_path):
    db = DatabaseManager("sqlite+aiosqlite:///:memory:",personal_memory_mode="legacy")
    encoder = LocalEmbeddingService(enable_onnx=False)
    try:
        await db.init_schema()
        yield MemoryStore(db=db, workspace_dir=tmp_path, embeddings=encoder)
    finally:
        encoder.close()
        await db.close()


async def test_M08_review_does_not_revive_old_l1(memory, tmp_path):
    key = "travel.room_pref"
    engine = DreamingEngine(
        db=memory.db,
        workspace_dir=tmp_path,
        projector=ContextProjector(workspace_dir=tmp_path),
        memory_store=memory,
    )
    for account in ("a", "b"):
        with tenant_scope(user_id=account):
            await memory.write_memory(
                content="客户喜欢双床房" if account == "a" else "本人喜欢双床房",
                layer="L1_PROFILE",
                category="preference",
                fact_key=key,
            )
    with tenant_scope(user_id="a"):
        async with memory.db.session() as db:
            db.add(
                Profile(
                    id="old",
                    **owner(),
                    fact_key=key,
                    value="喜欢双床房",
                    status="active",
                    origin="dreaming",
                    context="default",
                )
            )
        await memory.artifacts.put_text(USER, f"手写内容\n- `{key}` 客户喜欢双床房\n")
        assert not await memory.profile_service.effective()
        assert "双床房" not in await engine.projector.preload_profile("old")
        preview = await review_profiles(memory.db, apply=True)
        assert preview["revisions"][0]["action"] == "blocked"
        assert await memory.artifacts.get_text(USER) == "手写内容\n"
        await memory.write_memory(content="普通资料", layer="L2_DAILY")
        for _ in range(2):
            assert not await memory.profile_service.effective()
            assert not any(
                "双床房" in item["content"] for item in await memory.hybrid_search("双床房")
            )
            assert not any(item["fact_key"] == key for item in await memory.list_memories())
            assert (await engine.run_consolidation())["status"] == "ok"
            assert await memory.artifacts.get_text(USER) == "手写内容\n"
    with tenant_scope(user_id="b"):
        assert (await memory.profile_service.effective())[0]["value"] == "本人喜欢双床房"
        assert (await memory.hybrid_search("双床房"))[0]["content"] == "本人喜欢双床房"


@pytest.mark.parametrize("prior", ["原有 词项", "", None])
async def test_L07_sqlite_restores_actual_legacy_fts_rows(memory, prior):
    async with memory.db.session() as db:
        db.add(
            MemoryItemRecord(
                id="legacy", **owner(), content="テスト", content_hash="sample", fact_key="example"
            )
        )
        if prior is not None:
            await db.execute(
                text("INSERT INTO memory_items_fts(memory_id,tokens) VALUES('legacy',:tokens)"),
                {"tokens": prior},
            )

    async def snapshot():
        async with memory.db.session() as db:
            col = await db.scalar(select(MemoryItemRecord.search_terms))
            fts = list(
                await db.scalars(
                    text("SELECT tokens FROM memory_items_fts WHERE memory_id='legacy'")
                )
            )
            return col, fts

    before = await snapshot()
    assert before == (None, [prior] if prior is not None else [])
    shadow = await preview_terms(memory.db)
    assert (await switch_terms(memory.db, shadow))["changed"] == 1
    column, rows = await snapshot()
    assert column and rows == [column]
    assert (await switch_terms(memory.db, shadow, rollback=True))["changed"] == 1
    assert await snapshot() == before
    assert not (await switch_terms(memory.db, shadow, rollback=True))["changed"]


async def test_M08_old_l1_stays_hidden_until_review_confirmed(memory, tmp_path):
    from aegis_pa.runtime.session_tree import SessionTreeStore

    tree = SessionTreeStore(db=memory.db, workspace_dir=tmp_path)
    key = "user.city"
    await memory.write_memory(content="旧城市上海", layer="L1_PROFILE", fact_key=key)
    sid = (await tree.create_session())["id"]
    node = await tree.append_node(
        session_id=sid,
        parent_id=None,
        role="user",
        node_type="user",
        content="我常驻南京",
        provenance="owner_direct",
    )
    async with memory.db.session() as db:
        db.add(
            Profile(
                id="old",
                **owner(),
                fact_key=key,
                value="我常驻南京",
                status="active",
                origin="dreaming",
                context="default",
                source_node=node["id"],
            )
        )
    report = await review_profiles(memory.db, apply=True)
    assert report["revisions"][0]["action"] == "candidate"
    assert not await memory.profile_service.effective()
    assert not await memory.hybrid_search("上海")
    await memory.profile_service.confirm("old")
    (current,) = await memory.profile_service.effective()
    assert current["value"] == "我常驻南京"


async def test_L07_failed_switch_keeps_original_index(memory, monkeypatch):
    from aegis_pa.memory.common import Conflict
    from aegis_pa.memory.markdown_memory import MarkdownMemory

    async with memory.db.session() as db:
        db.add(
            MemoryItemRecord(
                id="before", **owner(), content="テスト", content_hash="sample", fact_key="example"
            )
        )
        await db.execute(
            text("INSERT INTO memory_items_fts(memory_id,tokens) VALUES('before','original')")
        )

    async def conflict(self, change):
        raise Conflict("测试并发冲突")

    monkeypatch.setattr(MarkdownMemory, "update_state", conflict)
    shadow = await preview_terms(memory.db)
    with pytest.raises(Conflict):
        await switch_terms(memory.db, shadow)
    async with memory.db.session() as db:
        assert await db.scalar(select(MemoryItemRecord.search_terms)) is None
        assert (
            await db.scalar(text("SELECT tokens FROM memory_items_fts WHERE memory_id='before'"))
            == "original"
        )
