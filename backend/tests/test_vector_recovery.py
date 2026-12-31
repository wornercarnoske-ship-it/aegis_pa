from __future__ import annotations

import asyncio
import os
import secrets
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select, update

from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.db.memory import PageJob, Source, VectorCleanup, VectorReplica, now
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.infra.kafka_broker import KafkaTaskBroker
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.memory.contracts import Filter, Page, Query
from aegis_pa.memory.journal import Journal
from aegis_pa.memory.knowledge_base import KnowledgeBaseIndex
from aegis_pa.memory.milvus_backend import MilvusVectorBackend
from aegis_pa.memory.retrieval import Retrieval
from aegis_pa.tenancy import tenant_scope


@pytest.fixture
async def integrated(tmp_path):
    required = (
        "AEGIS_TEST_MILVUS_URI",
        "AEGIS_TEST_DATABASE_URL",
        "AEGIS_TEST_REDIS_URL",
        "AEGIS_TEST_KAFKA_BOOTSTRAP",
    )
    if not all(os.getenv(key) for key in required):
        pytest.skip("Requires isolated Milvus, PostgreSQL, Redis and Kafka")
    suffix = uuid.uuid4().hex
    cfg = Settings(
        AEGIS_PERSONAL_MEMORY_MODE="legacy",
        _env_file=None,
        AEGIS_SESSION_SECRET=secrets.token_urlsafe(32),
        AEGIS_EXECUTION_MODE="distributed",
        AEGIS_QUEUE_BACKEND="kafka",
        AEGIS_VECTOR_BACKEND="milvus",
        MILVUS_URI=os.environ["AEGIS_TEST_MILVUS_URI"],
        MILVUS_MEMORY_COLLECTION="private_" + suffix,
        MILVUS_KB_COLLECTION="faq_" + suffix,
        KAFKA_BOOTSTRAP_SERVERS=os.environ["AEGIS_TEST_KAFKA_BOOTSTRAP"],
        REDIS_URL=os.environ["AEGIS_TEST_REDIS_URL"],
        DATABASE_URL=os.environ["AEGIS_TEST_DATABASE_URL"],
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=False,
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        EMBEDDINGS_CACHE_DIR=tmp_path / "models",
    )
    cfg.workspace_dir = tmp_path
    cfg.mcp_lock_path = tmp_path / "mcp.json"
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        state = app.state
        mv = state.journal.vector_backend
        assert isinstance(mv, MilvusVectorBackend)
        assert isinstance(state.runtime.task_broker, KafkaTaskBroker)
        assert state.memory_store.vector_backend is state.journal.retrieval.vector_backend is mv
        raw = next(
            line
            for line in Path("README.md").read_text().splitlines()
            if line.startswith("[时间预算]")
        )
        page = Page(
            session_id="readme",
            revision=1,
            title="Aegis-PA",
            project="Aegis",
            started_at=now(),
            items=[{"utterance_key": "deadline", "text": raw, "start_ms": 0, "end_ms": 1}],
        )
        with tenant_scope(tenant_id="it" + suffix, user_id="owner"):
            try:
                yield state, page, Query(query=raw, rerank=False)
            finally:
                c = mv._get_client()
                for name in (
                    cfg.milvus_memory_collection,
                    cfg.milvus_kb_collection,
                    cfg.milvus_memory_collection + "_hold",
                    cfg.milvus_memory_collection + "_next",
                ):
                    if c.has_collection(name):
                        c.drop_collection(name)


async def test_milvus_application_contract_and_scoped_degradation(integrated):
    state, page, q = integrated
    j = state.journal
    await j.archive.ingest(page)
    assert not (await j.process_one())["error"]
    other = MilvusVectorBackend(
        uri=j.vector_backend.uri,
        memory_collection=j.vector_backend.memory_collection,
        kb_collection=j.vector_backend.kb_collection,
    )
    try:
        injected = Retrieval(j.db, j.encoder, j.settings, j.router, vector_backend=other)
        for retrieval in [injected, j.retrieval]:
            yes = await retrieval.search(q, track=False)
            assert yes["semantic"] == 1 and not yes["vector_degraded"]
            assert yes["hits"][0]["excerpt"] in q.query
            excluded = await retrieval.search(
                q.model_copy(update={"project": "其他项目"}), track=False
            )
            assert excluded["semantic"] == 0 and not excluded["hits"]
        assert (await j.retrieval.search(q, track=False))["hits"][0]["id"] == yes["hits"][0]["id"]
        c = other._get_client()
        name = other.memory_collection
        c.rename_collection(name, name + "_hold")
        try:
            degraded = await j.retrieval.search(q, track=False)
            assert degraded["vector_degraded"] and degraded["semantic"] == 0 and degraded["hits"]
            assert (await j.archive.coverage(Filter()))["vector_ready"] == 0
            with tenant_scope(user_id="different"):
                assert not (await j.retrieval.search(q, track=False))["hits"]
        finally:
            c.rename_collection(name + "_hold", name)
            c.load_collection(name)
        assert (await j.retrieval.search(q, track=False))["semantic"] == 1
    finally:
        other.close()


async def test_rebuild_memory_and_kb_without_restarting_original_client(integrated):
    state, page, q = integrated
    j = state.journal
    mv = j.vector_backend
    kb = KnowledgeBaseIndex(j.encoder, j.settings, vector_backend=mv)
    await j.archive.ingest(page)
    assert not (await j.process_one())["error"]
    assert (await kb.search("DigiWindow 指环 IP54 防水", mode="vector"))["hits"]
    c = mv._get_client()
    for name in (mv.memory_collection, mv.kb_collection):
        c.drop_collection(name)
    replacement = MilvusVectorBackend(
        uri=mv.uri, memory_collection=mv.memory_collection, kb_collection=mv.kb_collection
    )
    try:
        await replacement.ensure_ready()
        assert replacement.collection_id != mv.collection_id
        assert (await j.archive.coverage(Filter()))["vector_ready"] == 0
        assert not (await j.process_one())["error"]
        assert (await j.retrieval.search(q, track=False))["semantic"] == 1
        assert (await kb.search("DigiWindow 指环 IP54 防水", mode="vector"))["hits"]
        assert await j.process_one() is None
    finally:
        replacement.close()


async def test_old_and_new_destinations_removed_on_revoke(integrated):
    state, page, q = integrated
    j = state.journal
    mv = j.vector_backend
    other = MilvusVectorBackend(
        uri=mv.uri, memory_collection=mv.memory_collection + "_next", kb_collection=mv.kb_collection
    )
    second = Journal(
        j.db, j.archive.vault, j.encoder, j.settings, j.router, j.registry, vector_backend=other
    )
    try:
        source = (await j.archive.ingest(page))["id"]
        for target in (j, second):
            assert not (await target.process_one())["error"]
            assert (await target.retrieval.search(q, track=False))["semantic"] == 1
        assert await j.process_one() is None
        await second.archive.revoke(source)
        for client in (mv, other):
            assert not client._get_client().query(
                client.memory_collection, filter=f'source_id == "{source}"', output_fields=["id"]
            )
        async with j.db.session() as db:
            assert not await db.scalar(select(VectorCleanup.id).where(*VectorCleanup.scope()))
            assert not await db.scalar(select(VectorReplica.id).where(*VectorReplica.scope()))
    finally:
        other.close()


async def test_daily_index_deferred_until_reachable(integrated):
    state, _, _ = integrated
    j = state.journal
    mv = j.vector_backend
    c = mv._get_client()
    name = mv.memory_collection
    c.rename_collection(name, name + "_hold")
    try:
        result = await state.memory_store.write_memory(content="我喜欢住安静的酒店。")
        async with j.db.session() as db:
            item = await db.get(MemoryItemRecord, result["id"])
            assert item is not None and not item.vector_target
            replica = await db.scalar(select(VectorReplica).where(VectorReplica.item_id == item.id))
            assert replica and not replica.ready
    finally:
        c.rename_collection(name + "_hold", name)
        c.load_collection(name)
    assert (await j.process_one())["daily_indexed"] == 1
    assert await j.process_one() is None
    assert len(c.get(name, ids=[item.id], output_fields=["space"])) == 1


async def test_final_lease_expiration_does_not_strand_queue(integrated):
    state, page, _ = integrated
    j = state.journal
    mv = j.vector_backend
    c = mv._get_client()
    name = mv.memory_collection
    source = (await j.archive.ingest(page))["id"]
    job = (await j.jobs())[0]["id"]

    async def expire():
        async with j.db.session() as db:
            await db.execute(
                update(PageJob)
                .where(*PageJob.scope(), PageJob.id == job)
                .values(available_at=now())
            )

    c.rename_collection(name, name + "_hold")
    try:
        for attempt in range(1, 4):
            assert (await j.process_one())["error"]
            assert (await j.jobs())[0]["attempts"] == attempt
            await expire()
    finally:
        c.rename_collection(name + "_hold", name)
        c.load_collection(name)
    async with j.db.session() as lock:
        await lock.scalar(select(Source).where(Source.id == source).with_for_update())
        task = asyncio.create_task(j.process_one())
        try:
            async with asyncio.timeout(6):
                while (await j.jobs())[0]["attempts"] < 4:
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    await expire()
    assert await j.process_one() is None
    async with j.db.session() as db:
        item = await db.get(PageJob, job)
        assert item.vector_state == "failed" and not item.claim and item.error
    await j.retry(job)
    assert not (await j.process_one())["error"]
    assert (await j.jobs())[0]["vector_state"] == "ready"


async def test_two_real_encoders_do_not_reindex_each_other(integrated):
    state, page, q = integrated
    encoder = LocalEmbeddingService(cache_dir=Settings().embeddings_cache_dir)
    if not encoder.snapshot:
        pytest.skip("Requires Granite ONNX snapshot")
    j = state.journal
    other = Journal(
        j.db,
        j.archive.vault,
        encoder,
        j.settings,
        j.router,
        j.registry,
        vector_backend=j.vector_backend,
    )
    try:
        assert encoder.space != j.encoder.space
        await j.archive.ingest(page)
        for target in (j, other):
            assert not (await target.process_one())["error"]
        for target in (j, other):
            assert await target.process_one() is None
            assert (await target.retrieval.search(q, track=False))["semantic"] == 1
            assert (await target.archive.coverage(Filter()))["vector_ready"] == 1
    finally:
        encoder.close()


async def test_reconcile_legacy_keys_is_scoped_and_defaults_to_read_only(integrated):
    from sqlalchemy import delete

    from aegis_pa.memory.vector_sync import reconcile_orphans

    state, _, _ = integrated
    j = state.journal
    mv = j.vector_backend
    good = await state.memory_store.write_memory(content="我通常在周五整理预算。")
    legacy = await state.memory_store.write_memory(content="下次出差优先早班机。")
    with tenant_scope(user_id="other"):
        other = await state.memory_store.write_memory(content="我想要靠窗位置。")
    # A legacy interruption could leave physical vectors without either SQL row.
    async with j.db.session() as db:
        await db.execute(
            delete(VectorReplica).where(
                *VectorReplica.scope(), VectorReplica.item_id == legacy["id"]
            )
        )
        await db.execute(delete(MemoryItemRecord).where(MemoryItemRecord.id == legacy["id"]))
    assert await reconcile_orphans(j.db, mv) == {"scanned": 2, "orphaned": 1, "deleted": 0}
    assert await reconcile_orphans(j.db, mv, apply=True) == {
        "scanned": 2,
        "orphaned": 1,
        "deleted": 1,
    }
    assert await reconcile_orphans(j.db, mv) == {"scanned": 1, "orphaned": 0, "deleted": 0}
    keep = {good["id"], other["id"]}
    rows = mv._get_client().get(mv.memory_collection, ids=list(keep), output_fields=["id"])
    assert {row["id"] for row in rows} == keep
