from datetime import UTC, datetime
from pathlib import Path

from workbench import workbench

from aegis_pa.db.memory import Segment
from aegis_pa.infra.queue_backend import TaskQueueBackend
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.infra.worker_pool import DistributedTaskBroker
from aegis_pa.llm.embeddings import cosine_similarity
from aegis_pa.memory.contracts import Page, Query
from aegis_pa.memory.retrieval import Retrieval
from aegis_pa.memory.vector_backend import PgVectorBackend, VectorIndexBackend


async def test_task_queue_protocol():
    redis = RedisControlPlane()
    broker = DistributedTaskBroker(redis_cp=redis)
    assert isinstance(broker, TaskQueueBackend)
    job = await broker.enqueue(job_type="run_turn", session_id="queue-contract")
    received = await broker.dequeue_fair("consumer")
    assert received.job_id == job.job_id
    assert await broker.renew(received)
    await broker.ack(received, {"job_id": received.job_id})
    assert await broker.get_job_result(job.job_id, consume=True) == {"job_id": job.job_id}
    assert await broker.get_job_result(job.job_id) is None
    assert await broker.reclaim_stale_jobs(worker_id="other") == []
    await redis.close()


class MemoryIndex:
    calls = 0

    async def search(self, *, db, base, space, vector, limit=30):
        self.calls += 1
        rows = await db.execute(base.where(Segment.space == space).add_columns(Segment.vector_json))
        scores = [(cosine_similarity(vector, v), key) for key, v in rows if v]
        return [key for _, key in sorted(scores, reverse=True)[:limit]]


async def test_vector_protocol_and_injected_retrieval(tmp_path):
    # This contract explicitly compares SQLite vectors against the pgvector adapter.
    app = workbench(tmp_path, vector_backend="pgvector", AEGIS_PERSONAL_MEMORY_MODE="legacy")
    async with app.router.lifespan_context(app):
        journal = app.state.journal
        assert isinstance(PgVectorBackend(journal.db), VectorIndexBackend)
        assert isinstance(journal.retrieval.vector_backend, PgVectorBackend)
        readme = Path("README.md").read_text(encoding="utf-8")
        paragraph = next(line for line in readme.splitlines() if line.startswith("[时间预算]"))
        await journal.archive.ingest(
            Page(
                session_id="readme",
                revision=1,
                title="Aegis-PA",
                started_at=datetime.now(UTC),
                items=[
                    {"utterance_key": "deadline", "text": paragraph, "start_ms": 0, "end_ms": 1}
                ],
            )
        )
        await journal.process_one()
        index = MemoryIndex()
        assert isinstance(index, VectorIndexBackend)
        retrieval = Retrieval(
            journal.db,
            journal.encoder,
            journal.settings,
            journal.router,
            vector_backend=index,
        )
        query = Query(query=paragraph, rerank=False)
        actual = await retrieval.search(query, track=False)
        default = await journal.retrieval.search(query, track=False)
        assert index.calls == 1
        assert actual["semantic"] == default["semantic"] == 1
        assert actual["hits"][0]["id"] == default["hits"][0]["id"]
        outside = await retrieval.search(Query(query=paragraph, project="其他项目"), track=False)
        assert index.calls == 2 and outside["semantic"] == 0 and not outside["hits"]
