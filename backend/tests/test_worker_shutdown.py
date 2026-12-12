from __future__ import annotations

import asyncio
import os
import secrets
from pathlib import Path

import pytest

from aegis_pa.infra.worker_pool import DistributedTaskBroker, HarnessWorker
from aegis_pa.sdk import AegisHarness


@pytest.mark.parametrize("use_redis", [False, True])
async def test_shutdown_drains_only_active_and_peer_reclaims_waiting(
    tmp_path: Path, use_redis: bool
) -> None:
    url = os.environ.get("AEGIS_TEST_REDIS_URL", "") if use_redis else ""
    if use_redis and not url:
        pytest.skip("Requires AEGIS_TEST_REDIS_URL")
    async with await AegisHarness.create(workspace_dir=tmp_path, redis_url=url) as h:
        h.settings.harness_max_tokens_per_run = 0
        broker = DistributedTaskBroker(
            redis_cp=h.redis_cp, queue_name="shutdown_" + secrets.token_hex(8)
        )
        h.runtime.task_broker = broker
        sid = (await h.tree_store.create_session("周五行程"))["id"]
        worker = HarnessWorker(
            broker=broker, runtime=h.runtime, worker_id="leaving", stale_reclaim_ms=150
        )
        peer = HarnessWorker(
            broker=broker, runtime=h.runtime, worker_id="staying", stale_reclaim_ms=150
        )
        first, second = [
            await h.runtime.dispatch_turn(session_id=sid, user_message=prompt, deadline_ms=8000)
            for prompt in ("周五下午出发", "改为周五上午出发")
        ]
        async with h.redis_cp.lane_lock(sid):
            runner = asyncio.create_task(worker.run_forever(poll_interval=0.005))
            try:
                async with asyncio.timeout(2):
                    while True:
                        if use_redis:
                            pending = await h.redis_cp._client.xpending(
                                broker._stream_key("default"), broker.GROUP_NAME
                            )
                            count = pending["pending"]
                        else:
                            count = len(broker._mem.inflight)
                        if count == 2:
                            break
                        await asyncio.sleep(0.01)
                # Both entries are claimed. Only the first has entered run_turn.
                await asyncio.sleep(0.1)
                worker.stop()
                await asyncio.sleep(0.32)
                assert not runner.done()
                reclaimed = await broker.reclaim_stale_jobs(
                    worker_id=peer.worker_id, min_idle_ms=220
                )
                assert [env.job_id for env in reclaimed] == [second["job_id"]]
            except BaseException:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                raise

        await asyncio.wait_for(runner, timeout=2)
        assert (await broker.get_job_result(first["job_id"]))["status"] == "token_budget_exceeded"
        assert await broker.get_job_result(second["job_id"]) is None
        assert [n["content"] for n in await h.tree_store.get_branch_path(sid)] == ["周五下午出发"]
        result = await peer._execute(reclaimed[0])
        assert result and result["job_id"] == second["job_id"]
        assert [n["content"] for n in await h.tree_store.get_branch_path(sid)] == [
            "周五下午出发",
            "改为周五上午出发",
        ]
        assert await peer.process_one(reclaim_stale=True) is None


async def test_shutdown_during_dequeue_leaves_job_unexecuted(tmp_path: Path) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path) as h:
        h.settings.harness_max_tokens_per_run = 0
        broker = DistributedTaskBroker(
            redis_cp=h.redis_cp, queue_name="poll_" + secrets.token_hex(8)
        )
        h.runtime.task_broker = broker
        sid = (await h.tree_store.create_session("等待取件"))["id"]
        queued = await h.runtime.dispatch_turn(session_id=sid, user_message="查周五天气")
        worker = HarnessWorker(broker=broker, runtime=h.runtime)
        async with broker._mem.lock:
            runner = asyncio.create_task(worker.run_forever(poll_interval=0.005))
            # The real broker lock holds the first claim in progress.
            await asyncio.sleep(0.05)
            assert not runner.done()
            worker.stop()
            await asyncio.wait_for(runner, timeout=1)
        assert not await h.tree_store.get_branch_path(sid)
        replacement = HarnessWorker(broker=broker, runtime=h.runtime, stale_reclaim_ms=1)
        result = await replacement.process_one(reclaim_stale=True)
        assert result and result["job_id"] == queued["job_id"]
        assert len(await h.tree_store.get_branch_path(sid)) == 1


@pytest.mark.parametrize("queue_class", ["interactive", "background"])
async def test_peer_drains_expired_batch_without_per_job_reclaim_delay(
    tmp_path: Path, queue_class: str
) -> None:
    async with await AegisHarness.create(workspace_dir=tmp_path, redis_url="") as h:
        h.settings.harness_max_tokens_per_run = 0
        broker = DistributedTaskBroker(redis_cp=h.redis_cp)
        h.runtime.task_broker = broker
        sid = (await h.create_session("行程变更"))["id"]
        messages = [f"出发日期改为下月 {day} 日" for day in range(1, 17)]
        jobs = [
            await h.runtime.dispatch_turn(
                session_id=sid, user_message=message, queue_class=queue_class, deadline_ms=15000
            )
            for message in messages
        ]
        leaving = HarnessWorker(broker=broker, runtime=h.runtime)
        async with asyncio.TaskGroup() as group, h.redis_cp.lane_lock(sid):
            group.create_task(leaving.run_forever(poll_interval=0.005))
            async with asyncio.timeout(2):
                while len(broker._mem.inflight) < len(jobs):
                    await asyncio.sleep(0.01)
            leaving.stop()
        assert len(broker._mem.inflight) == len(jobs) - 1

        # Wait for real leases to expire. A 300 ms delay per claim costs 4.2 s
        # for 15 waiting jobs, even when all of them have already expired.
        await asyncio.sleep(0.65)
        peer = HarnessWorker(
            broker=broker,
            runtime=h.runtime,
            stale_reclaim_ms=600,
            max_concurrency=2,
            interactive_reserved=1,
        )
        consumer = asyncio.create_task(peer.run_forever(poll_interval=0.005))
        try:
            async with asyncio.timeout(2):
                while broker._mem.inflight:
                    await asyncio.sleep(0.01)
        finally:
            peer.stop()
            await asyncio.wait_for(consumer, timeout=2)
        assert [n["content"] for n in await h.tree_store.get_branch_path(sid)] == messages
        for job in jobs:
            result = await broker.get_job_result(job["job_id"])
            assert result and result["status"] == "token_budget_exceeded"
