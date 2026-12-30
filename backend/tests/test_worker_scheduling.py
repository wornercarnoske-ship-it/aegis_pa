from __future__ import annotations

import asyncio
import os
import secrets
import time
from pathlib import Path

import httpx
import pytest
from workbench import auth, workbench

from aegis_pa.db.models import RunExecutionRecord
from aegis_pa.infra.worker_pool import DistributedTaskBroker, HarnessWorker
from aegis_pa.tenancy import tenant_scope


def redis_url() -> str:
    value = os.getenv("AEGIS_TEST_REDIS_URL")
    if not value:
        pytest.skip("Requires AEGIS_TEST_REDIS_URL")
    return value


def queue(state, **limits):
    broker = DistributedTaskBroker(
        redis_cp=state.redis_cp,
        queue_name=f"capacity_{secrets.token_hex(8)}",
        **limits,
    )
    state.runtime.task_broker = broker
    return broker


async def result_of(broker, job_id, timeout=2):
    async with asyncio.timeout(timeout):
        while True:
            result = await broker.get_job_result(job_id)
            if result is not None:
                return result
            await asyncio.sleep(0.01)


async def checkpoint(state, rid: str):
    async with state.db.session() as db:
        return await db.get(RunExecutionRecord, rid)


@pytest.mark.parametrize("distributed", [False, True])
async def test_deadline_includes_lane_wait_without_writing_a_user_node(
    tmp_path: Path, distributed: bool
):
    app = workbench(tmp_path, redis_url() if distributed else "")
    async with app.router.lifespan_context(app):
        h = app.state
        sid = (await h.tree_store.create_session("行程确认"))["id"]
        async with h.redis_cp.lane_lock(sid):
            start = time.monotonic()
            if distributed:
                broker = queue(h)
                job = await h.runtime.dispatch_turn(
                    session_id=sid, user_message="确认周五出发时间", deadline_ms=260
                )
                await asyncio.sleep(0.14)
                result = (
                    await asyncio.wait_for(
                        HarnessWorker(broker=broker, runtime=h.runtime).process_one(), 1
                    )
                )["result"]
                assert (await broker.get_job_result(job["job_id"]))["status"] == result["status"]
            else:
                result = await asyncio.wait_for(
                    h.runtime.run_turn(
                        session_id=sid, user_message="确认周五出发时间", deadline_ms=260
                    ),
                    1,
                )
            assert 0.19 < time.monotonic() - start < 0.85
            assert result["status"] == "deadline_exceeded"
            record = await checkpoint(h, result["run_id"])
            assert record.status == "TIMED_OUT" and record.finished_at and record.step == 0
            assert await h.tree_store.get_branch_path(sid) == []
            assert not (await h.runtime.is_session_running(sid))[0]
        assert (await h.runtime.run_turn(session_id=sid, user_message="重试", deadline_ms=0))[
            "status"
        ] == "deadline_exceeded"
        assert not await h.tree_store.get_branch_path(sid)


async def test_main_handoff_does_not_wait_past_request_deadline(tmp_path: Path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        sid = (await h.orchestrator.get_or_create_main_session())["id"]
        async with h.redis_cp.lane_lock(sid):
            reply = await asyncio.wait_for(
                h.orchestrator.handle_main_turn(
                    user_message="直接代我付款",
                    message_id="short",
                    deadline_ms=160,
                ),
                1,
            )
            assert reply["status"] == "deadline_exceeded"
        replay = await h.orchestrator.handle_main_turn(
            user_message="直接代我付款", message_id="short"
        )
        assert replay["idempotent_replay"] and replay["status"] == reply["status"]
        assert not await h.tree_store.get_branch_path(sid)


@pytest.mark.parametrize("use_redis", [False, True])
async def test_worker_reserves_one_slot_and_serializes_each_session(
    tmp_path: Path, use_redis: bool
):
    app = workbench(tmp_path, redis_url() if use_redis else "")
    async with app.router.lifespan_context(app):
        h = app.state
        broker = queue(h)
        worker = HarnessWorker(
            broker=broker,
            runtime=h.runtime,
            max_concurrency=2,
            interactive_reserved=1,
            stale_reclaim_ms=120,
        )
        first = await h.orchestrator.handle_main_turn(
            user_message="查上海天气", force_spawn_task=True, deadline_ms=5000
        )
        second = await h.orchestrator.handle_main_turn(
            user_message="查询北京天气", force_spawn_task=True, deadline_ms=5000
        )
        sid = first["task_session_id"]
        lock = h.redis_cp.lane_lock(sid)
        async with lock:
            consumer = asyncio.create_task(worker.run_forever(poll_interval=0.005))
            try:
                # Allow the blocked job to age beyond the ordinary reclaim interval.
                await asyncio.sleep(0.32)
                assert not await broker.reclaim_stale_jobs(worker_id="peer", min_idle_ms=220)
                urgent = await h.orchestrator.handle_main_turn(
                    user_message="现在几点", deadline_ms=700
                )
                result = await result_of(broker, urgent["job_id"])
                # The real budget guard, rather than a live model, terminates each admitted turn.
                assert result["status"] == "token_budget_exceeded"
                assert await broker.get_job_result(first["job_id"]) is None
                assert await broker.get_job_result(second["job_id"]) is None
                assert not await h.tree_store.get_branch_path(sid)
            except BaseException:
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)
                raise
        try:
            assert (await result_of(broker, first["job_id"]))["status"] == "token_budget_exceeded"
            assert (await result_of(broker, second["job_id"]))["status"] == "token_budget_exceeded"
            regular = (await h.tree_store.create_session("连续消息"))["id"]
            messages = [f"第{i}次确认" for i in range(5)]
            jobs = [
                await h.runtime.dispatch_turn(session_id=regular, user_message=msg)
                for msg in messages
            ]
            await asyncio.gather(*(result_of(broker, j["job_id"]) for j in jobs))
            assert [n["content"] for n in await h.tree_store.get_branch_path(regular)] == messages
        finally:
            worker.stop()
            await asyncio.wait_for(consumer, 2)


async def test_web_replay_follows_checkpoint_even_when_broker_result_is_gone(tmp_path: Path):
    app = workbench(tmp_path, redis_url())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/",
            headers=auth(app, "payroll"),
        ) as client,
    ):
        h = app.state
        broker = queue(h)
        worker = HarnessWorker(broker=broker, runtime=h.runtime)
        # Use a durable write. Clock replies now bypass the worker entirely.
        data = {"content": "请记住我周末喜欢徒步", "message_id": "same-turn"}
        first = (await client.post("main/message", json=data)).json()
        assert first["status"] == "run_queued"
        sid = first["main_session_id"]
        before = (await client.post(f"sessions/{sid}/messages", json=data)).json()
        assert before["idempotent_replay"] and before["status"] == "run_queued"
        finished = await worker.process_one()
        assert finished["result"]["status"] == "token_budget_exceeded"
        # Expire only this job's Redis projection. The SQL outcome must still suffice.
        await h.redis_cp._client.delete("pa:jobs:res:" + first["job_id"])
        after = (await client.post(f"sessions/{sid}/messages", json=data)).json()
        assert after["idempotent_replay"] and not after["accepted"]
        assert after["run_status"] == "FAILED" and after["status"] == finished["result"]["status"]
        assert after["run_id"] == first["job_id"]
        assert not await worker.process_one()
        with tenant_scope(tenant_id="payroll", user_id="owner"):
            assert len(await h.tree_store.get_branch_path(sid)) == 1


@pytest.mark.parametrize("recover_first", [True, False])
async def test_cancel_wins_over_expired_queue_item_without_false_event(
    tmp_path: Path, recover_first: bool
):
    app = workbench(tmp_path, redis_url())
    async with app.router.lifespan_context(app):
        h = app.state
        broker = queue(h)
        job = await h.orchestrator.handle_main_turn(
            user_message="查询上海天气",
            force_spawn_task=True,
            deadline_ms=200,
            message_id="trip",
        )
        sid = job["task_session_id"]
        assert (await h.orchestrator.cancel_task_session(sid))["cancelled"]
        await asyncio.sleep(0.24)
        if recover_first:
            await h.recovery_manager.repair_interrupted_runs()
        result = await HarnessWorker(broker=broker, runtime=h.runtime).process_one()
        assert result["result"]["status"] == "cancelled"
        assert (await broker.get_job_result(job["job_id"]))["status"] == "cancelled"
        assert (await checkpoint(h, job["job_id"])).status == "CANCELLED"
        assert (await h.tree_store.get_session(sid))["task_status"] == "CANCELLED"
        events = await h.redis_cp._client.xrange(f"pa:events:{sid}")
        assert not any("timed_out" in entry["data"] for _, entry in events)
        assert not await h.tree_store.get_branch_path(sid)
        assert not await h.delivery_outbox.list_deliveries(session_id=job["main_session_id"])


async def test_lost_ack_after_terminal_commit_does_not_publish_timeout(tmp_path: Path):
    app = workbench(tmp_path, redis_url())
    async with app.router.lifespan_context(app):
        h = app.state
        broker = queue(h)
        sid = (await h.tree_store.create_session("重投验收"))["id"]
        job = await h.runtime.dispatch_turn(
            session_id=sid, user_message="检查时间", deadline_ms=220
        )
        claimed = await broker.dequeue_fair("before-restart")
        before = await h.runtime.run_turn(
            session_id=sid, run_id=claimed.job_id, user_message=claimed.payload["user_message"]
        )
        assert before["status"] == "token_budget_exceeded"
        await asyncio.sleep(0.25)
        worker = HarnessWorker(broker=broker, runtime=h.runtime, stale_reclaim_ms=15)
        retried = await worker.process_one(reclaim_stale=True)
        assert retried["result"]["idempotent_replay"]
        assert retried["result"]["status"] == before["status"]
        assert (await broker.get_job_result(job["run_id"]))["status"] == before["status"]
        events = await h.redis_cp._client.xrange(f"pa:events:{sid}")
        assert sum(entry["event"] == "run_done" for _, entry in events) == 1
        assert len(await h.tree_store.get_branch_path(sid)) == 1


async def test_scheduled_work_has_lower_priority_and_rechecks_enabled(tmp_path: Path):
    app = workbench(tmp_path, redis_url())
    async with app.router.lifespan_context(app):
        h = app.state
        broker = queue(h)
        h.routines.broker = broker
        routine = await h.routines.create_routine(
            name="每周提醒", description="提醒", checks=[], summary_instruction="总结"
        )
        await h.routines.set_enabled(routine["id"], True)
        await h.routines._tick_due_routines()
        await h.routines._tick_due_routines()
        await h.routines.set_enabled(routine["id"], False)
        slow = await h.orchestrator.handle_main_turn(
            user_message="查询北京天气", force_spawn_task=True
        )
        interactive = await h.orchestrator.handle_main_turn(user_message="现在几点")
        worker = HarnessWorker(broker=broker, runtime=h.runtime, scheduler=h.routines)
        assert (await worker.process_one())["job_id"] == interactive["job_id"]
        assert (await worker.process_one())["job_id"] == slow["job_id"]
        assert (await worker.process_one())["result"]["status"] == "SKIPPED_NOT_DUE"
        assert not await worker.process_one()


@pytest.mark.parametrize("use_redis", [False, True])
async def test_priority_rotation_shared_cap_and_lost_consumer_cannot_ack(
    tmp_path: Path, use_redis: bool
):
    from aegis_pa.infra.worker_pool import BackpressureError

    app = workbench(tmp_path, redis_url() if use_redis else "")
    async with app.router.lifespan_context(app):
        broker = queue(app.state, max_pending_per_tenant=12)
        for lane, count in (("scheduled", 2), ("background", 3), ("interactive", 7)):
            for i in range(count):
                await broker.enqueue(
                    job_type="run_turn", session_id=f"{lane}-{i}", queue_class=lane
                )
        with pytest.raises(BackpressureError):
            await broker.enqueue(job_type="run_turn", session_id="over-capacity")
        entries = [await broker.dequeue_fair("first") for _ in range(7)]
        lanes = [item.queue_class for item in entries]
        assert (
            lanes[0] == "interactive"
            and lanes.count("background") == 2
            and lanes.count("scheduled") == 1
        )
        for item in entries[1:]:
            await broker.ack(item)
        old = entries[0]
        await asyncio.sleep(0.04)
        (reclaimed,) = await broker.reclaim_stale_jobs(worker_id="next", min_idle_ms=20)
        assert reclaimed.job_id == old.job_id and await broker.renew(reclaimed)
        assert not await broker.renew(old)
        await broker.ack(old)
        assert await broker.renew(reclaimed)
        await broker.ack(reclaimed)
        assert not await broker.renew(reclaimed)
        while (rest := await broker.dequeue_fair("next")) is not None:
            await broker.ack(rest)
        assert not await broker.reclaim_stale_jobs(worker_id="first", min_idle_ms=1)


async def test_recovery_and_consumer_publish_only_one_timeout(tmp_path: Path):
    app = workbench(tmp_path, redis_url())
    async with app.router.lifespan_context(app):
        h = app.state
        broker = queue(h)
        sid = (await h.tree_store.create_session("排队到期"))["id"]
        job = await h.runtime.dispatch_turn(
            session_id=sid, user_message="行程检查", deadline_ms=110
        )
        await asyncio.sleep(0.13)
        await h.recovery_manager.repair_interrupted_runs()
        worker = HarnessWorker(broker=broker, runtime=h.runtime)
        item = await worker.process_one()
        assert item["result"]["status"] == "timed_out" and item["result"]["idempotent_replay"]
        assert (await checkpoint(h, job["run_id"])).status == "TIMED_OUT"
        assert not await h.tree_store.get_branch_path(sid)
        events = await h.redis_cp._client.xrange(f"pa:events:{sid}")
        assert sum(fields["event"] == "run_done" for _, fields in events) == 1


async def test_queued_main_turn_keeps_explicit_branch_across_workbench_requests(tmp_path: Path):
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/",
            headers=auth(app, "itinerary"),
        ) as client,
    ):
        h = app.state
        broker = queue(h)
        worker = HarnessWorker(broker=broker, runtime=h.runtime)
        with tenant_scope(tenant_id="itinerary", user_id="owner"):
            main = (await h.orchestrator.get_or_create_main_session())["id"]
            other = (await h.tree_store.create_session("其他行程"))["id"]
            parents = [
                await h.tree_store.append_node(
                    session_id=sid, parent_id=None, node_type="user", role="user", content=text
                )
                for sid, text in ((main, "上海出差"), (main, "北京出差"), (other, "深圳出差"))
            ]

        # Neither request has a worker yet. The second selection moves the shared head.
        expected = []
        for route, parent, question in (
            ("main/message", parents[0], "查上海天气"),
            (f"sessions/{main}/messages", parents[1], "查北京天气"),
        ):
            response = await client.post(
                route,
                json={
                    "content": question,
                    "message_id": parent["id"],
                    "parent_node_id": parent["id"],
                },
            )
            assert response.status_code == 200
            assert response.json()["status"] == "run_queued"
            expected.append((response.json()["job_id"], parent, question))
        # Even a node owned by the same user is not a valid parent in another session.
        invalid = await client.post(
            f"sessions/{main}/messages",
            json={"content": "查深圳天气", "parent_node_id": parents[2]["id"]},
        )
        assert invalid.status_code == 404
        for jid, parent, question in expected:
            execution = await worker.process_one()
            assert execution and execution["job_id"] == jid
            assert execution["result"]["status"] == "token_budget_exceeded"
            with tenant_scope(tenant_id="itinerary", user_id="owner"):
                branch = await h.tree_store.get_branch_path(
                    main, execution["result"]["head_node_id"]
                )
                assert branch[-1]["parent_id"] == parent["id"]
                assert [n["content"] for n in branch] == [parent["content"], question]
        assert await worker.process_one() is None

async def test_dequeue_expired_before_recovery_has_no_user_or_model_call(tmp_path: Path):
    from sqlalchemy import select
    from aegis_pa.db.models import UsageEntryRecord

    app = workbench(tmp_path, redis_url())
    async with app.router.lifespan_context(app):
        h = app.state
        broker = queue(h)
        sid = (await h.tree_store.create_session("队列过期"))["id"]
        job = await h.runtime.dispatch_turn(session_id=sid, user_message="核对会议", deadline_ms=120)
        assert job["status"] == "run_queued"
        await asyncio.sleep(0.15)
        item = await HarnessWorker(broker=broker, runtime=h.runtime).process_one()
        assert item["result"]["run_status"] == "TIMED_OUT"
        assert (await checkpoint(h, job["run_id"])).step == 0
        assert not await h.tree_store.get_branch_path(sid)
        async with h.db.session() as db:
            assert not await db.scalar(select(UsageEntryRecord).filter_by(session_id=sid))
