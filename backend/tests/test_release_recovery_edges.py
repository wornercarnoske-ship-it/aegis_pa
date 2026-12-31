from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from test_kafka_broker import kafka_instances as kafka_instances
from test_release_consistency import events, receive
from test_vector_recovery import integrated as integrated

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import VectorReplica
from aegis_pa.memory.contracts import Filter, Page
from aegis_pa.memory.journal import Journal
from aegis_pa.memory.vector_sync import reconcile_orphans
from aegis_pa.tenancy import get_tenant_context


async def test_concurrent_broker_acks_do_not_republish_a_run(kafka_instances):
    broker, _ = kafka_instances
    first = await broker.enqueue(job_type="run_turn", session_id="conference")
    await broker.enqueue(job_type="run_turn", session_id=first.session_id, job_id=first.job_id)
    a, b = await receive(broker), await receive(broker)
    await asyncio.gather(broker.ack(a), broker.ack(b))
    assert (await events(broker, broker.events_topic))["job_id"] == first.job_id
    c = broker._consumers["interactive"]
    assert await c.committed(next(iter(c.assignment()))) == 2
    assert not await broker.redis_cp._client.get(broker._total_pending_key())


async def test_scoped_search_reports_missing_index_and_keeps_lexical_evidence(integrated):
    state, page, query = integrated
    j = state.journal
    mv = j.vector_backend
    ctx = get_tenant_context()
    await j.archive.ingest(page)
    assert not (await j.process_one())["error"]
    result = await j.retrieval.search(query, track=False)
    key = result["hits"][0]["id"]
    await mv.delete_by_ids(tenant_id=ctx.tenant_id, user_id=ctx.user_id, ids=[key])
    degraded = await j.retrieval.search(query, track=False)
    assert degraded["vector_degraded"] and not degraded["semantic"]
    assert degraded["hits"][0]["id"] == key
    assert (await j.jobs())[0]["vector_state"] == "queued"
    assert not (await j.process_one())["error"]
    restored = await j.retrieval.search(query, track=False)
    assert not restored["vector_degraded"] and restored["semantic"] == 1


@pytest.fixture
async def admin_journal(integrated):
    # An admin poll can pick up any owner's job. Give it a private PG schema.
    state, page, _ = integrated
    shared = state.journal
    schema = "page_" + uuid4().hex
    db = DatabaseManager(
        state.settings.database_url,
        enable_pgvector=False,
        personal_memory_mode=state.settings.personal_memory_mode,
    )
    async with shared.db.engine.begin() as conn:
        await conn.exec_driver_sql(f"CREATE SCHEMA {schema}")

    @event.listens_for(db.engine.sync_engine, "begin")
    def isolate(conn):
        conn.exec_driver_sql(f"SET LOCAL search_path TO {schema}")

    try:
        await db.init_schema()
        yield (
            Journal(
                db,
                shared.archive.vault,
                shared.encoder,
                shared.settings,
                shared.router,
                shared.registry,
                vector_backend=shared.vector_backend,
            ),
            page,
        )
    finally:
        await db.close()
        async with shared.db.engine.begin() as conn:
            await conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")


async def test_partial_page_bad_revision_reconciles_without_overstating_coverage(admin_journal):
    j, page = admin_journal
    mv = j.vector_backend
    data = page.model_dump()
    data["items"].append(
        dict(
            utterance_key="approval",
            text="审批记录需要关联原来的操作。",
            start_ms=30000,
            end_ms=31500,
        )
    )
    await j.archive.ingest(Page.model_validate(data))
    assert not (await j.process_one())["error"]
    async with j.db.session() as db:
        ids = list(await db.scalars(select(VectorReplica.id).where(*VectorReplica.scope())))
    assert len(ids) == 2
    client = mv._get_client()
    key = ids[0]
    actual = client.get(
        mv.memory_collection, ids=[key], output_fields=["*"], consistency_level="Strong"
    )[0]
    actual["revision"] += 1
    await mv.upsert_segments([actual])
    assert (await reconcile_orphans(j.db, mv))["missing"] == 1
    async with j.db.session() as db:
        assert (await db.get(VectorReplica, key)).ready
    assert (await reconcile_orphans(j.db, mv, apply=True))["missing"] == 1
    async with j.db.session() as db:
        assert not (await db.get(VectorReplica, key)).ready
        assert (await db.get(VectorReplica, ids[1])).ready
    assert (await j.archive.coverage(Filter()))["vector_ready"] == 0
    assert not (await j.process_one(admin=True))["error"]
    assert (await j.archive.coverage(Filter()))["vector_ready"] == 1
    rows = client.get(
        mv.memory_collection, ids=ids, output_fields=["revision"], consistency_level="Strong"
    )
    assert len(rows) == 2 and all(r["revision"] == page.revision for r in rows)
