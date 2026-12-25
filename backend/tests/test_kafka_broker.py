from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest
from aiokafka import AIOKafkaConsumer, TopicPartition

from aegis_pa.config import Settings
from aegis_pa.infra.kafka_broker import KafkaTaskBroker
from aegis_pa.infra.queue_backend import TaskQueueBackend, create_task_broker
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.infra.worker_pool import DistributedTaskBroker
from aegis_pa.tenancy import TenantContext


def test_kafka_broker_protocol_topics_and_factory() -> None:
    redis_cp = RedisControlPlane(None, use_memory_fallback=True)
    broker = KafkaTaskBroker(
        redis_cp=redis_cp,
        bootstrap_servers="127.0.0.1:9092",
        topic_prefix="aegis.test",
    )
    assert isinstance(broker, TaskQueueBackend)
    assert broker.topic_for("interactive") == "aegis.test.interactive"
    assert broker.topic_for("background") == "aegis.test.background"
    assert broker.topic_for("scheduled") == "aegis.test.scheduled"

    sub = KafkaTaskBroker(
        redis_cp=redis_cp,
        bootstrap_servers="127.0.0.1:9092",
        topic_prefix="aegis.test",
        queue_name="subagents",
    )
    assert sub.topic_for("interactive") == "aegis.test.subagents.interactive"

    r_broker = create_task_broker(Settings(AEGIS_QUEUE_BACKEND="redis"), redis_cp)
    assert isinstance(r_broker, DistributedTaskBroker)
    k_broker = create_task_broker(
        Settings(AEGIS_QUEUE_BACKEND="kafka", KAFKA_BOOTSTRAP_SERVERS="127.0.0.1:9092"),
        redis_cp,
    )
    assert isinstance(k_broker, KafkaTaskBroker)
    with pytest.raises(ValueError, match="Unsupported AEGIS_QUEUE_BACKEND"):
        create_task_broker(Settings(AEGIS_QUEUE_BACKEND="invalid"), redis_cp)


@pytest.mark.skipif(
    not os.environ.get("AEGIS_TEST_KAFKA_BOOTSTRAP"),
    reason="AEGIS_TEST_KAFKA_BOOTSTRAP is not set",
)
async def test_kafka_real_enqueue_dequeue_ack_dlq_and_events() -> None:
    bootstrap = os.environ["AEGIS_TEST_KAFKA_BOOTSTRAP"]
    redis_url = os.environ.get("AEGIS_TEST_REDIS_URL")
    redis_cp = RedisControlPlane(redis_url, use_memory_fallback=not redis_url)
    await redis_cp.connect()
    suffix = uuid.uuid4().hex[:8]
    broker = KafkaTaskBroker(
        redis_cp=redis_cp,
        bootstrap_servers=bootstrap,
        topic_prefix=f"aegis.it.{suffix}",
        consumer_group=f"aegis-it-grp-{suffix}",
        dlq_topic=f"aegis.it.{suffix}.dlq",
        events_topic=f"aegis.it.{suffix}.events",
    )
    tenant = TenantContext(tenant_id=f"t_{suffix}", user_id="u1")
    try:
        await broker.start()
        j1 = await broker.enqueue(
            job_type="run_turn",
            session_id="sess-same",
            payload={"n": 1},
            tenant=tenant,
            job_id=f"job1_{suffix}",
        )
        j2 = await broker.enqueue(
            job_type="run_turn",
            session_id="sess-same",
            payload={"n": 2},
            tenant=tenant,
            job_id=f"job2_{suffix}",
        )
        assert j1.stream_key == j2.stream_key  # Same session_id routes to identical partition.

        got1 = await broker.dequeue_fair("w1", allowed=("interactive",))
        assert got1 is not None and got1.job_id == j1.job_id
        assert await broker.renew(got1) is True
        await broker.ack(got1, result={"status": "completed", "n": 1})
        assert await broker.get_job_result(j1.job_id, consume=True) == {
            "status": "completed",
            "n": 1,
        }
        assert await broker.get_job_result(j1.job_id) is None

        got2 = await broker.dequeue_fair("w1", allowed=("interactive",))
        assert got2 is not None and got2.job_id == j2.job_id
        await broker.send_to_dlq(got2, "poison_pill")

        explicit = {"event": "turn_done", "n": 1, "event_id": f"explicit_{suffix}"}
        await broker.publish_turn_event(explicit, session_id="sess-same")

        assert await broker.reclaim_stale_jobs(worker_id="w2") == []

        dlq_consumer = AIOKafkaConsumer(
            broker.dlq_topic,
            bootstrap_servers=bootstrap,
            group_id=f"dlq-check-{suffix}",
            auto_offset_reset="earliest",
            consumer_timeout_ms=5000,
        )
        evt_consumer = AIOKafkaConsumer(
            broker.events_topic,
            bootstrap_servers=bootstrap,
            group_id=f"evt-check-{suffix}",
            auto_offset_reset="earliest",
            consumer_timeout_ms=5000,
        )
        await dlq_consumer.start()
        await evt_consumer.start()
        try:
            dlq_rec = await dlq_consumer.getone()
            dlq_obj = json.loads(dlq_rec.value.decode("utf-8"))
            assert dlq_obj["job"]["job_id"] == j2.job_id
            assert dlq_obj["error"] == "poison_pill"

            automatic = await asyncio.wait_for(evt_consumer.getone(), 5)
            assert automatic.key == b"sess-same"
            assert json.loads(automatic.value)["event_id"] == j1.job_id
            evt_rec = await asyncio.wait_for(evt_consumer.getone(), 5)
            assert evt_rec.key == b"sess-same"
            assert evt_rec.partition == automatic.partition and evt_rec.offset > automatic.offset
            assert json.loads(evt_rec.value) == explicit
            evt_obj = json.loads(evt_rec.value.decode("utf-8"))
            assert evt_obj["event"] == "turn_done"
        finally:
            await dlq_consumer.stop()
            await evt_consumer.stop()
    finally:
        await broker.stop()
        await redis_cp.close()


@pytest.fixture
async def kafka_instances():
    bootstrap = os.getenv("AEGIS_TEST_KAFKA_BOOTSTRAP")
    redis_url = os.getenv("AEGIS_TEST_REDIS_URL")
    if not (bootstrap and redis_url):
        pytest.skip("Requires isolated Kafka and Redis")
    cp = RedisControlPlane(redis_url, use_memory_fallback=False)
    await cp.connect()
    suffix = uuid.uuid4().hex
    params = {
        "redis_cp": cp,
        "bootstrap_servers": bootstrap,
        "topic_prefix": f"it.{suffix}",
        "consumer_group": f"it-{suffix}",
        "dlq_topic": f"it.{suffix}.dlq",
        "events_topic": f"it.{suffix}.events",
    }
    first, peer = KafkaTaskBroker(**params), KafkaTaskBroker(**params)
    try:
        yield first, peer
    finally:
        await first.stop()
        await peer.stop()
        await cp.close()


async def _receive(broker, worker):
    async with asyncio.timeout(8):
        while True:
            job = await broker.dequeue_fair(worker, allowed=("interactive",))
            if job is not None:
                return job


@pytest.mark.parametrize("restart", [False, True])
async def test_kafka_partition_gap_and_rebalance(kafka_instances, restart):
    broker, peer = kafka_instances
    jobs = [
        await broker.enqueue(job_type="run_turn", session_id=s)
        for s in ("first-session", "second-session")
    ]
    # On multi-partition clusters, find two different session keys on the same partition.
    while jobs[-1].stream_key != jobs[0].stream_key:
        assert len(jobs) < 128
        jobs.append(await broker.enqueue(job_type="run_turn", session_id=uuid.uuid4().hex))
    same = []
    for _ in jobs:
        job = await _receive(broker, "w1")
        if job.stream_key == jobs[0].stream_key:
            same.append(job)
        else:
            await broker.ack(job)
    first, second = same
    consumer = broker._consumers["interactive"]
    topic, partition = first.stream_key.rsplit(":", 1)
    tp = TopicPartition(topic, int(partition))
    await broker.ack(second)
    assert await consumer.committed(tp) in (None, int(first.stream_entry_id))
    assert await broker.redis_cp._client.get(broker._pending_key(first.tenant_id)) == "1"

    if restart:
        await broker.stop()
        recovered = await _receive(peer, "w2")
        assert recovered.job_id == first.job_id
        assert not await broker.renew(first)
        await broker.ack(first)
        assert await peer.renew(recovered)
        assert await peer.redis_cp._client.get(peer._pending_key(first.tenant_id)) == "1"
        await peer.ack(recovered)
        # The second message already finished and must not execute again.
        assert not await peer.dequeue_fair("w2", allowed=("interactive",))
        consumer = peer._consumers["interactive"]
    else:
        await broker.ack(first)
        assert await consumer.committed(tp) == int(second.stream_entry_id) + 1
        await broker.stop()
        assert not await peer.dequeue_fair("w2", allowed=("interactive",))
        consumer = peer._consumers["interactive"]
    assert await consumer.committed(tp) == int(second.stream_entry_id) + 1
    assert not await broker.redis_cp._client.get(broker._pending_key(first.tenant_id))


async def test_kafka_worker_dead_letter_and_redacted_turn(kafka_instances, tmp_path):
    from aegis_pa.infra.worker_pool import HarnessWorker
    from aegis_pa.sdk import AegisHarness

    broker, _ = kafka_instances
    async with await AegisHarness.create(workspace_dir=tmp_path) as harness:
        worker = HarnessWorker(runtime=harness.runtime, broker=broker)
        bad = await broker.enqueue(
            job_type="unsupported", session_id="orphan", payload={"text": "private-content"}
        )
        async with asyncio.timeout(10):
            for _ in range(broker.max_attempts):
                while True:
                    try:
                        await worker.process_one()
                    except ValueError as exc:
                        assert "Unsupported worker job_type" in str(exc)
                        break
            assert (await broker.get_job_result(bad.job_id, consume=True))["status"] == "failed"
            assert await broker.get_job_result(bad.job_id) is None

            sid = (await harness.tree_store.create_session("deadline"))["id"]
            harness.runtime.task_broker = broker
            harness.settings.harness_max_tokens_per_run = 0
            sent = await harness.runtime.dispatch_turn(
                session_id=sid, user_message="private-content"
            )
            done = await worker.process_one()
            assert done["job_id"] == sent["job_id"]
            for topic in (broker.events_topic, broker.dlq_topic):
                consumer = AIOKafkaConsumer(
                    topic,
                    bootstrap_servers=broker.bootstrap_servers,
                    group_id="audit-" + uuid.uuid4().hex,
                    auto_offset_reset="earliest",
                )
                async with consumer:
                    record = await consumer.getone()
                    assert b"private-content" not in record.value
                    body = json.loads(record.value)
                    if topic == broker.events_topic:
                        assert body["event_id"] == sent["job_id"]
                        assert body["status"] == done["result"]["status"]
                    else:
                        assert body["job"]["job_id"] == bad.job_id
                        assert body["error"] == "ValueError"


async def test_disconnected_redis_cannot_ack_or_lose_job(kafka_instances):
    broker, peer = kafka_instances
    sent = await broker.enqueue(job_type="reader", session_id=uuid.uuid4().hex)
    job = await _receive(broker, "disconnected")
    await broker.redis_cp.close()
    with pytest.raises(RuntimeError, match="connected Redis"):
        await broker.ack(job)
    await broker.stop()
    assert await peer.redis_cp.connect()
    replay = await _receive(peer, "replacement")
    assert replay.job_id == sent.job_id
    await peer.ack(replay)
    assert not await peer.redis_cp._client.get(peer._pending_key(job.tenant_id))


def test_kafka_auto_distributed_and_explicit_inline():
    opts = {
        "_env_file": None,
        "AEGIS_QUEUE_BACKEND": "kafka",
        "REDIS_URL": "redis://localhost:6389",
    }
    assert Settings(**opts, AEGIS_EXECUTION_MODE="inline").aegis_execution_mode == "inline"
    assert (
        Settings(**opts, AEGIS_EXECUTION_MODE="distributed").aegis_execution_mode == "distributed"
    )
    if "AEGIS_EXECUTION_MODE" not in os.environ:
        assert Settings(**opts).aegis_execution_mode == "distributed"


async def test_redis_assignment_eviction_recovers_without_worker_restart(kafka_instances):
    broker, _ = kafka_instances
    await broker.enqueue(job_type="reader", session_id="session")
    first = await _receive(broker, "one")
    await broker.ack(first)
    fence = f"pa:kafka_assignment:{broker.consumer_group}:{first.stream_key}"
    client = broker.redis_cp._client
    previous = await client.get(fence)
    assert previous and await client.delete(fence) == 1
    sent = [await broker.enqueue(job_type="reader", session_id="session") for _ in range(3)]
    for expected in sent:
        received = await _receive(broker, "one")
        assert received.job_id == expected.job_id
        await broker.ack(received)
    assert await client.get(fence) not in (None, previous)
    consumer = broker._consumers["interactive"]
    assert await consumer.committed(next(iter(consumer.assignment()))) == 4
    assert not await client.get(broker._total_pending_key())


async def test_rebalance_cancels_running_and_prefetched_turns(kafka_instances, tmp_path):
    from contextlib import AsyncExitStack

    from aiokafka.admin import AIOKafkaAdminClient, NewTopic
    from aiokafka.partitioner import DefaultPartitioner

    from aegis_pa.db.models import RunExecutionRecord
    from aegis_pa.infra.worker_pool import HarnessWorker
    from aegis_pa.sdk import AegisHarness

    a, b = kafka_instances
    admin = AIOKafkaAdminClient(bootstrap_servers=a.bootstrap_servers)
    await admin.start()
    try:
        await admin.create_topics([NewTopic(a.topic_for("interactive"), 2, 1)])
    finally:
        await admin.close()
    async with await AegisHarness.create(
        workspace_dir=tmp_path, redis_url=os.environ["AEGIS_TEST_REDIS_URL"]
    ) as h:
        h.settings.harness_max_tokens_per_run = 0
        h.runtime.task_broker = a
        worker = HarnessWorker(runtime=h.runtime, broker=a, worker_id="old", stale_reclaim_ms=900)
        runner = None
        try:
            sessions = {}
            async with asyncio.timeout(10):
                while len(sessions) < 2:
                    sid = (await h.tree_store.create_session("调整会议"))["id"]
                    sessions[DefaultPartitioner()(sid.encode(), [0, 1], [0, 1])] = sid
            async with AsyncExitStack() as locks:
                for sid in sessions.values():
                    await locks.enter_async_context(h.redis_cp.lane_lock(sid))
                    for message in ("周三出发", "改到周四"):
                        await h.runtime.dispatch_turn(
                            session_id=sid, user_message=message, deadline_ms=60000
                        )
                runner = asyncio.create_task(worker.run_forever(poll_interval=0.01))
                async with asyncio.timeout(10):
                    while (
                        sum(bool(d.token) for rows in a._inflight.values() for d in rows.values())
                        < 4
                    ):
                        await asyncio.sleep(0.01)
                old = {tp: [d.env for d in rows.values()] for tp, rows in a._inflight.items()}
                consumer = await b._ensure_consumer("interactive")
                moved = [await _receive(b, "replacement") for _ in range(2)]
                tp = next(iter(consumer.assignment()))
                assert tp not in a._consumers["interactive"].assignment()
                assert [j.job_id for j in moved] == [j.job_id for j in old[tp]]
                for job in old[tp]:
                    assert not await a.renew(job)
            await asyncio.sleep(0.7)
            sid = sessions[tp.partition]
            assert not await h.tree_store.get_branch_path(sid)
            async with h.db.session() as db:
                for job in moved:
                    assert (await db.get(RunExecutionRecord, job.job_id)).status == "QUEUED"
                    assert await b.renew(job)
            replacement = HarnessWorker(runtime=h.runtime, broker=b)
            for job in moved:
                assert (await replacement._execute(job))["job_id"] == job.job_id
            assert [n["content"] for n in await h.tree_store.get_branch_path(sid)] == [
                "周三出发",
                "改到周四",
            ]
        finally:
            worker.stop()
            if runner:
                await asyncio.wait_for(runner, 8)


async def test_same_session_keeps_order_after_postgres_lock_timeout(kafka_instances, tmp_path):
    from sqlalchemy import event, select
    from sqlalchemy.exc import DBAPIError

    from aegis_pa.db.models import RunExecutionRecord
    from aegis_pa.infra.worker_pool import HarnessWorker
    from aegis_pa.sdk import AegisHarness

    url = os.getenv("AEGIS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires isolated PostgreSQL")
    b, _ = kafka_instances
    async with await AegisHarness.create(
        workspace_dir=tmp_path, database_url=url, redis_url=os.environ["AEGIS_TEST_REDIS_URL"]
    ) as h:
        h.settings.harness_max_tokens_per_run = 0
        h.runtime.task_broker = b
        worker = HarnessWorker(runtime=h.runtime, broker=b, max_concurrency=1)
        sid = (await h.tree_store.create_session("行程调整"))["id"]
        messages = ["周一上午出发", "改到周二下午"]
        jobs = [
            await h.runtime.dispatch_turn(session_id=sid, user_message=m, deadline_ms=60000)
            for m in messages
        ]
        for lane in ["interactive", "background", "scheduled"]:
            await b._ensure_consumer(lane)

        @event.listens_for(h.db.engine.sync_engine, "begin")
        def transaction_timeout(conn):
            conn.exec_driver_sql("SET LOCAL lock_timeout = '90ms'")

        async with h.db.session() as db:
            await db.scalar(
                select(RunExecutionRecord)
                .where(RunExecutionRecord.run_id == jobs[0]["job_id"])
                .with_for_update()
            )
            with pytest.raises(DBAPIError) as exc:
                await worker.process_one()
            assert exc.value.orig.sqlstate == "55P03"
        done = []
        async with asyncio.timeout(10):
            while len(done) < 2:
                if item := await worker.process_one():
                    done.append(item["job_id"])
        assert done == [j["job_id"] for j in jobs]
        assert [
            n["content"] for n in await h.tree_store.get_branch_path(sid) if n["role"] == "user"
        ] == messages
        c = b._consumers["interactive"]
        assert await c.committed(next(iter(c.assignment()))) == 2
