from __future__ import annotations

import asyncio
import json
import os

import pytest
from aiokafka import AIOKafkaConsumer
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError
from test_kafka_broker import kafka_instances as kafka_instances
from test_vector_recovery import integrated as integrated

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import VectorReplica
from aegis_pa.db.models import RunExecutionRecord
from aegis_pa.infra.worker_pool import HarnessWorker
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.memory.contracts import Filter
from aegis_pa.memory.journal import Journal
from aegis_pa.memory.knowledge_base import KnowledgeBaseIndex
from aegis_pa.memory.store import MemoryStore
from aegis_pa.memory.vector_sync import reconcile_orphans
from aegis_pa.sdk import AegisHarness
from aegis_pa.tenancy import get_tenant_context


async def harness(tmp_path, broker):
    if not os.getenv("AEGIS_TEST_DATABASE_URL"):
        pytest.skip("Requires isolated PostgreSQL")
    runtime = await AegisHarness.create(
        workspace_dir=tmp_path,
        database_url=os.environ["AEGIS_TEST_DATABASE_URL"],
        redis_url=os.environ["AEGIS_TEST_REDIS_URL"],
    )
    runtime.settings.harness_max_tokens_per_run = 0
    runtime.runtime.task_broker = broker
    return runtime


async def receive(broker):
    async with asyncio.timeout(8):
        while True:
            job = await broker.dequeue_fair("worker", allowed=("interactive",))
            if job is not None:
                return job


async def events(broker, topic):
    async with AIOKafkaConsumer(
        topic,
        bootstrap_servers=broker.bootstrap_servers,
        group_id=broker.consumer_group + "-check-" + topic,
        auto_offset_reset="earliest",
        enable_auto_commit=False,
    ) as reader:
        first = await asyncio.wait_for(reader.getone(), 5)
        assert not await reader.getmany(timeout_ms=200)
        return json.loads(first.value)


async def test_same_job_two_offsets_one_business_result(kafka_instances, tmp_path):
    broker, peer = kafka_instances
    async with await harness(tmp_path, broker) as h:
        worker = HarnessWorker(runtime=h.runtime, broker=broker)
        sid = (await h.tree_store.create_session("会议安排"))["id"]
        msg = "确认周三会议时间"
        request = await h.runtime.dispatch_turn(session_id=sid, user_message=msg)
        key = request["job_id"]
        await h.runtime.dispatch_turn(session_id=sid, run_id=key, user_message=msg)
        first, second = await receive(broker), await receive(broker)
        assert first.job_id == second.job_id == key
        assert first.stream_entry_id != second.stream_entry_id
        assert await broker.renew(first)
        done = await worker._execute(first)
        assert done["job_id"] == key
        assert await broker.get_job_result(key, consume=True) == done["result"]
        await worker._execute(second)
        assert await broker.get_job_result(key) is None
        assert [n["content"] for n in await h.tree_store.get_branch_path(sid)] == [msg]
        assert not await h.redis_cp._client.get(broker._total_pending_key())
        assert not await h.redis_cp._client.get(broker._pending_key(first.tenant_id))
        assert (await events(broker, broker.events_topic))["job_id"] == key
        await broker.stop()
        assert await peer.dequeue_fair("next", allowed=("interactive",)) is None
        c = peer._consumers["interactive"]
        assert await c.committed(next(iter(c.assignment()))) == 2


async def test_retry_exhaustion_survives_restart_and_persists_terminal_state(
    kafka_instances, tmp_path
):
    broker, peer = kafka_instances
    async with await harness(tmp_path, broker) as h:
        sid = (await h.tree_store.create_session("行程安排"))["id"]
        rid = (await h.runtime.dispatch_turn(session_id=sid, user_message="确认周三出发时间"))[
            "job_id"
        ]
        worker = HarnessWorker(runtime=h.runtime, broker=broker)

        @event.listens_for(h.db.engine.sync_engine, "begin")
        def lock_timeout(conn):
            conn.exec_driver_sql("SET LOCAL lock_timeout = '90ms'")

        async with h.db.session() as lock:
            await lock.scalar(
                select(RunExecutionRecord).where(RunExecutionRecord.run_id == rid).with_for_update()
            )
            async with asyncio.timeout(12):
                for _ in range(broker.max_attempts):
                    while True:
                        try:
                            await worker.process_one()
                        except DBAPIError as err:
                            assert err.orig.sqlstate == "55P03"
                            break
            consumer = broker._consumers["interactive"]
            assert await consumer.committed(next(iter(consumer.assignment()))) is None
            assert not await broker.get_job_result(rid)
            await broker.stop()
        replacement = HarnessWorker(runtime=h.runtime, broker=peer)
        async with asyncio.timeout(8):
            while not await peer.get_job_result(rid):
                await replacement.process_one()
        result = await peer.get_job_result(rid)
        assert result["status"] == "failed" and result["error"] == "OperationalError"
        await h.recovery_manager.run_periodic_recovery()
        async with h.db.session() as db:
            row = await db.get(RunExecutionRecord, rid)
            assert row.status == "FAILED" and row.finished_at and row.outcome == "failed"
            assert "OperationalError" in row.error_text
        assert not await h.tree_store.get_branch_path(sid)
        assert (await events(peer, peer.dlq_topic))["job"]["job_id"] == rid
        terminal = await events(peer, peer.events_topic)
        assert terminal["event_id"] == rid and terminal["status"] == "failed"
        consumer = peer._consumers["interactive"]
        assert await consumer.committed(next(iter(consumer.assignment()))) == 1
        assert not await h.redis_cp._client.get(peer._total_pending_key())


async def test_two_encoders_respect_backoff_on_collection_outage(integrated):
    state, page, _ = integrated
    a = state.journal
    enc = LocalEmbeddingService(cache_dir=Settings().embeddings_cache_dir)
    if not enc.snapshot:
        pytest.skip("Requires Granite ONNX")
    b = Journal(
        a.db,
        a.archive.vault,
        enc,
        a.settings,
        a.router,
        a.registry,
        vector_backend=a.vector_backend,
    )
    await enc.embed_one(page.title)
    await a.archive.ingest(page)
    mv = a.vector_backend
    name = mv.memory_collection
    client = mv._get_client()
    client.rename_collection(name, name + "_hold")
    try:
        assert a.encoder.space != b.encoder.space
        for target in (a, b):
            assert (await target.process_one())["error"]
        for target in (a, b, a, b):
            assert await target.process_one() is None
            job = (await target.jobs())[0]
            assert job["attempts"] == 1 and job["vector_state"] == "queued"
    finally:
        client.rename_collection(name + "_hold", name)
        client.load_collection(name)
        enc.close()


async def test_missing_physical_vectors_in_same_generation_are_repaired(integrated):
    state, page, q = integrated
    journal = state.journal
    mv = journal.vector_backend
    source = (await journal.archive.ingest(page))["id"]
    assert not (await journal.process_one())["error"]
    initial = await journal.retrieval.search(q, track=False)
    assert initial["semantic"] == 1
    daily = await state.memory_store.write_memory(content="下次出差请优先选择靠窗座位。")
    keys = [initial["hits"][0]["id"], daily["id"]]
    ctx = get_tenant_context()
    generation = mv.collection_id
    await mv.delete_by_ids(tenant_id=ctx.tenant_id, user_id=ctx.user_id, ids=keys)
    assert not mv._get_client().get(mv.memory_collection, ids=keys, output_fields=["id"])
    assert (await journal.archive.coverage(Filter()))["vector_ready"] == 0
    assert mv.collection_id == generation
    assert (await reconcile_orphans(journal.db, mv))["missing"] == 2
    fresh = Journal(
        journal.db,
        journal.archive.vault,
        journal.encoder,
        journal.settings,
        journal.router,
        journal.registry,
    )
    try:
        for _ in range(3):
            await fresh.process_one()
        assert await fresh.process_one() is None
        assert (await fresh.archive.coverage(Filter()))["vector_ready"] == 1
        assert (await fresh.retrieval.search(q, track=False))["semantic"] == 1
        rows = mv._get_client().get(mv.memory_collection, ids=keys, output_fields=["id"])
        assert {i["id"] for i in rows} == set(keys)
        async with journal.db.session() as db:
            replicas = (
                await db.scalars(
                    select(VectorReplica).where(
                        *VectorReplica.scope(), VectorReplica.source_id.in_([source, daily["id"]])
                    )
                )
            ).all()
            assert len(replicas) == 2 and all(r.ready for r in replicas)
    finally:
        fresh.vector_backend.close()


async def test_pgvector_rollback_rebuilds_milvus_only_daily_rows(integrated, tmp_path):
    state, _, _ = integrated
    item = await state.memory_store.write_memory(content="下次出差请优先选择靠窗座位。")
    db = DatabaseManager(
        state.settings.database_url,
        enable_pgvector=True,
        personal_memory_mode=state.settings.personal_memory_mode,
    )
    try:
        await db.init_schema()
        j = state.journal
        pg = Journal(
            db,
            j.archive.vault,
            j.encoder,
            state.settings.model_copy(update={"aegis_vector_backend": "pgvector"}),
            j.router,
            j.registry,
        )
        store = MemoryStore(db=db, workspace_dir=tmp_path, embeddings=j.encoder)
        assert (await pg.process_one()) == {"daily_indexed": 1, "error": ""}
        assert await pg.process_one() is None
        async with db.session() as sess:
            row = (
                await sess.execute(
                    text(
                        "SELECT embedding IS NOT NULL,embedding_json IS NOT NULL FROM memory_items WHERE id=:id"
                    ),
                    {"id": item["id"]},
                )
            ).one()
            assert tuple(row) == (True, True)
        assert (await store.hybrid_search("机票偏好", use_06b_rerank=False))[0]["id"] == item["id"]
    finally:
        await db.close()


async def test_faq_codes_preserve_context_and_handle_typography():
    encoder = LocalEmbeddingService(cache_dir=Settings().embeddings_cache_dir)
    try:
        index = KnowledgeBaseIndex(encoder)
        for query, expected in (
            ("订单编号 A19283，我买的 G2 的充电方式是什么？", "g2-charge"),
            ("G2 蓝牙版本是多少？（工单编号 B9087）", "g2-link"),
            ("G2 支持 Bluetooth5.4 吗？", "g2-link"),
            ("G2 眼镜标注的是 IP-54 吗？", "g2-ip"),
            ("型号 G2 的单眼分辨率是多少？参考订单号 ORD-55931。", "g2-display"),
        ):
            hits = (await index.search(query, limit=3))["hits"]
            assert expected in {row["doc_id"] for row in hits}, query
        for query in (
            "无线充电板支持 Qi 2 吗？",
            "底座支持 Qi-2 无线充电吗？",
            "支持 IP 68 标准吗？",
        ):
            assert not (await index.search(query))["hits"], query
    finally:
        encoder.close()
