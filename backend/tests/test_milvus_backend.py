from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import select

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import Segment, Source, now
from aegis_pa.llm.embeddings import EMBEDDING_DIM, LocalEmbeddingService
from aegis_pa.memory.knowledge_base import KnowledgeBaseIndex
from aegis_pa.memory.milvus_backend import (
    MilvusVectorBackend,
    _eq_expr,
    _escape_milvus_str,
    _in_expr,
)
from aegis_pa.memory.vector_backend import (
    PgVectorBackend,
    VectorIndexBackend,
    WritableVectorIndexBackend,
    create_vector_backend,
)
from aegis_pa.tenancy import tenant_scope


def test_milvus_filter_escaping_and_protocol() -> None:
    assert _escape_milvus_str('a"b\\c') == 'a\\"b\\\\c'
    assert _eq_expr("tenant_id", 'evil" || true') == 'tenant_id == "evil\\" || true"'
    assert _in_expr("acl_role", {"public", 'a"b'}) == 'acl_role in ["a\\"b", "public"]'
    backend = MilvusVectorBackend(uri="http://127.0.0.1:19530")
    assert isinstance(backend, VectorIndexBackend)
    assert isinstance(backend, WritableVectorIndexBackend)


def test_create_vector_backend_switches_cleanly() -> None:
    db = DatabaseManager("sqlite+aiosqlite:///:memory:")
    pg = create_vector_backend(Settings(AEGIS_VECTOR_BACKEND="pgvector"), db)
    assert isinstance(pg, PgVectorBackend)
    mv = create_vector_backend(
        Settings(AEGIS_VECTOR_BACKEND="milvus", MILVUS_URI="http://127.0.0.1:19530"), db
    )
    assert isinstance(mv, MilvusVectorBackend)
    with pytest.raises(ValueError, match="Unsupported AEGIS_VECTOR_BACKEND"):
        create_vector_backend(Settings(AEGIS_VECTOR_BACKEND="unknown"), db)


def _unit_vec(primary_idx: int) -> list[float]:
    vec = [0.0] * EMBEDDING_DIM
    vec[primary_idx] = 1.0
    return vec


@pytest.mark.skipif(
    not os.environ.get("AEGIS_TEST_MILVUS_URI"),
    reason="AEGIS_TEST_MILVUS_URI is not set",
)
async def test_milvus_real_isolation_delete_and_kb_search(tmp_path) -> None:
    uri = os.environ["AEGIS_TEST_MILVUS_URI"]
    suffix = uuid.uuid4().hex[:8]
    backend = MilvusVectorBackend(
        uri=uri,
        memory_collection=f"test_mem_{suffix}",
        kb_collection=f"test_kb_{suffix}",
    )
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'mem.db'}", enable_rls=False)
    await db.init_schema()
    embeddings = LocalEmbeddingService(cache_dir=tmp_path / "models", enable_onnx=False)
    try:
        await backend.ensure_ready()
        async with db.session() as sess:
            for tid, uid, sid, seg_id in (
                ("t1", "u1", "src1", "seg1"),
                ("t2", "u2", "src2", "seg2"),
            ):
                sess.add(
                    Source(
                        id=sid,
                        tenant_id=tid,
                        user_id=uid,
                        category="meeting",
                        external_id=sid,
                        revision=1,
                        title=sid,
                        project="p",
                        language="zh",
                        started_at=now(),
                        summary="s",
                        status="ready",
                    )
                )
                sess.add(
                    Segment(
                        id=seg_id,
                        tenant_id=tid,
                        user_id=uid,
                        source_id=sid,
                        revision=1,
                        page=0,
                        ordinal=0,
                        start_ms=0,
                        end_ms=1000,
                        content_hash="h",
                        sealed="s",
                        excerpt="e",
                        terms="e",
                        space="test:v1",
                    )
                )

        vec = _unit_vec(7)
        await backend.upsert_segments(
            [
                {
                    "id": "seg1",
                    "tenant_id": "t1",
                    "user_id": "u1",
                    "source_id": "src1",
                    "revision": 1,
                    "space": "test:v1",
                    "embedding": vec,
                },
                {
                    "id": "seg2",
                    "tenant_id": "t2",
                    "user_id": "u2",
                    "source_id": "src2",
                    "revision": 1,
                    "space": "test:v1",
                    "embedding": vec,
                },
            ]
        )
        with tenant_scope(tenant_id="t1", user_id="u1"):
            base = (
                select(Segment.id)
                .join(Source, Source.id == Segment.source_id)
                .where(*Segment.scope(), Segment.revision == Source.revision)
            )
            async with db.session() as sess:
                hits = await backend.search(
                    db=sess, base=base, space="test:v1", vector=vec, limit=10
                )
            assert hits == ["seg1"]

        await backend.delete_by_source(tenant_id="t1", user_id="u1", source_id="src1")
        with tenant_scope(tenant_id="t1", user_id="u1"):
            base = (
                select(Segment.id)
                .join(Source, Source.id == Segment.source_id)
                .where(*Segment.scope(), Segment.revision == Source.revision)
            )
            async with db.session() as sess:
                assert await backend.search(db=sess, base=base, space="test:v1", vector=vec) == []

        kb = KnowledgeBaseIndex(embeddings, Settings(), vector_backend=backend)
        pub = await kb.search("保修", acl_role="public", mode="vector", limit=5)
        sup = await kb.search("保修", acl_role="internal_support", mode="vector", limit=5)
        assert len(pub["hits"]) > 0
        assert all(doc["acl_role"] == "public" for doc in pub["hits"])
        assert len(sup["hits"]) > 0
        assert sup["embedding_space"] == pub["embedding_space"]
    finally:
        client = backend._get_client()
        for col in (backend.memory_collection, backend.kb_collection):
            if client.has_collection(col):
                client.drop_collection(col)
        backend.close()
        embeddings.close()
        await db.close()


@pytest.mark.skipif(
    not os.getenv("AEGIS_TEST_MILVUS_URI") or not os.getenv("AEGIS_TEST_DATABASE_URL"),
    reason="Requires isolated PostgreSQL and Milvus",
)
async def test_pg_migration_revision_fence_and_daily_memory(tmp_path):
    from pathlib import Path

    from aegis_pa.memory.contracts import Filter, Page, Query
    from aegis_pa.memory.journal import Journal
    from aegis_pa.memory.store import MemoryStore
    from aegis_pa.security.vault import CredentialVault

    suffix = uuid.uuid4().hex
    uri = os.environ["AEGIS_TEST_MILVUS_URI"]
    cfg = Settings(
        _env_file=None,
        AEGIS_PERSONAL_MEMORY_MODE="legacy",
        AEGIS_VECTOR_BACKEND="milvus",
        MILVUS_URI=uri,
        MILVUS_MEMORY_COLLECTION="memory_" + suffix,
        MILVUS_KB_COLLECTION="kb_" + suffix,
    )
    db = DatabaseManager(
        os.environ["AEGIS_TEST_DATABASE_URL"], personal_memory_mode=cfg.personal_memory_mode
    )
    await db.init_schema()
    vault = CredentialVault(uuid.uuid4().hex)
    enc = LocalEmbeddingService(enable_onnx=False)
    mv = create_vector_backend(cfg, db)
    tenant = {"tenant_id": "test_" + suffix, "user_id": "owner"}
    paragraph = next(
        line for line in Path("README.md").read_text().splitlines() if line.startswith("[时间预算]")
    )
    page = Page(
        session_id="readme",
        revision=1,
        title="Aegis-PA",
        started_at=now(),
        items=[{"utterance_key": "deadline", "text": paragraph, "start_ms": 0, "end_ms": 100}],
    )
    query = Query(query=paragraph, rerank=False)
    legacy = Journal(
        db, vault, enc, cfg.model_copy(update={"aegis_vector_backend": "pgvector"}), None, None
    )
    current = Journal(db, vault, enc, cfg, None, None, vector_backend=mv)
    old_store = MemoryStore(db=db, workspace_dir=tmp_path, embeddings=enc)
    store = MemoryStore(db=db, workspace_dir=tmp_path, embeddings=enc, vector_backend=mv)
    try:
        with tenant_scope(**tenant):
            key = (await legacy.archive.ingest(page))["id"]
            assert not (await legacy.process_one())["error"]
            assert (await legacy.retrieval.search(query, track=False))["semantic"] == 1
            previous = await old_store.write_memory(content="我习惯在周三整理项目资料。")
            assert (await current.archive.coverage(Filter()))["vector_ready"] == 0
            assert (await current.jobs())[0]["vector_state"] == "queued"
            assert not (await current.process_one())["error"]
            assert (await current.archive.coverage(Filter()))["vector_ready"] == 1
            assert (await current.retrieval.search(query, track=False))["semantic"] == 1
            assert (await current.process_one())["daily_indexed"] == 1
            assert await current.process_one() is None
            fresh = await store.write_memory(content="出差酒店预算为七百元。")
            for item, q in ((previous, "整理项目"), (fresh, "出差酒店")):
                rows = await store.hybrid_search(q, use_06b_rerank=False)
                assert rows[0]["id"] == item["id"]
                data = mv._get_client().get(
                    mv.memory_collection, ids=[item["id"]], output_fields=["space"]
                )
                assert data[0]["space"] == "daily:" + enc.space
            await current.archive.ingest(page.model_copy(update={"revision": 2}))
            assert not (await current.process_one())["error"]
            # An out-of-order retry of the revision-1 cleanup cannot erase revision 2.
            await mv.delete_by_source(**tenant, source_id=key, through_revision=1)
            result = await current.retrieval.search(query, track=False)
            assert result["semantic"] == 1 and result["hits"][0]["revision"] == 2
            with tenant_scope(tenant_id=tenant["tenant_id"], user_id="someone-else"):
                assert not (await current.retrieval.search(query, track=False))["hits"]
                assert not await store.hybrid_search("出差酒店", use_06b_rerank=False)
            await current.archive.revoke(key)
            assert not (await current.retrieval.search(query, track=False))["hits"]
            doc = next(
                row for row in KnowledgeBaseIndex(enc).docs.values() if row["acl_role"] == "public"
            )
            vector = await enc.embed_one(doc["question"])
            for space in ("space-a", "space-b"):
                await mv.upsert_kb_docs(
                    [
                        {
                            "doc_id": doc["doc_id"],
                            "space": space,
                            "acl_role": "public",
                            "embedding": vector,
                        }
                    ]
                )
            for space in ("space-a", "space-b"):
                assert doc["doc_id"] in await mv.search_kb(
                    acl_roles={"public"}, space=space, vector=vector
                )
    finally:
        for name in (cfg.milvus_memory_collection, cfg.milvus_kb_collection):
            if mv._get_client().has_collection(name):
                mv._get_client().drop_collection(name)
        mv.close()
        enc.close()
        await db.close()
