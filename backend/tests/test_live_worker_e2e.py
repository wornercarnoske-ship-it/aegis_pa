from __future__ import annotations

import asyncio
import os
import secrets
from pathlib import Path

import pytest

from aegis_pa.config import get_settings
from aegis_pa.infra.worker_pool import DistributedTaskBroker, HarnessWorker
from aegis_pa.sdk import AegisHarness


async def test_single_worker_live_interaction_and_completed_replay(tmp_path: Path) -> None:
    url = os.getenv("AEGIS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Requires AEGIS_TEST_REDIS_URL")
    cfg = get_settings()
    async with await AegisHarness.create(
        workspace_dir=tmp_path,
        redis_url=url,
        stateless_mode=True,
        model_name=cfg.model_main_name,
        model_base_url=cfg.model_main_base_url,
        model_api_key=cfg.model_main_api_key,
        llm_provider=cfg.model_main_provider,
    ) as h:
        broker = DistributedTaskBroker(
            redis_cp=h.redis_cp, queue_name="live_worker_" + secrets.token_hex(8)
        )
        h.runtime.task_broker = broker
        worker = HarnessWorker(
            broker=broker, runtime=h.runtime, max_concurrency=2, interactive_reserved=1
        )
        queued = await h.send_main("查上海天气", force_spawn_task=True, deadline_ms=120000)
        sid = queued["task_session_id"]
        main = queued["main_session_id"]
        async with h.redis_cp.lane_lock(sid):
            consumer = asyncio.create_task(worker.run_forever(poll_interval=0.02))
            try:
                async with asyncio.timeout(5):
                    while not (
                        await h.redis_cp._client.xpending(
                            broker._stream_key("default", "background"),
                            broker.GROUP_NAME,
                        )
                    )["pending"]:
                        await asyncio.sleep(0.01)
                key = "live-greeting"
                sent = await h.send_main("你好", message_id=key, deadline_ms=60000)
                async with asyncio.timeout(70):
                    while not (result := await broker.get_job_result(sent["job_id"])):
                        await asyncio.sleep(0.05)
                assert (
                    result["status"] == "completed" and result["assistant_node"]["content"].strip()
                )
                assert await broker.get_job_result(queued["job_id"]) is None
                await h.tree_store.append_node(
                    session_id=main,
                    parent_id=result["head_node_id"],
                    role="user",
                    node_type="user",
                    content="先记下周五开会这件事。",
                )
                replay = await h.send_main("你好", message_id=key)
                assert replay["idempotent_replay"] and replay["status"] == "completed"
                assert replay["content"] == result["assistant_node"]["content"]
                assert replay["head_node_id"] == result["head_node_id"]
                assert (await h.tree_store.get_branch_path(main))[-1][
                    "content"
                ] == "先记下周五开会这件事。"
            finally:
                await h.orchestrator.cancel_task_session(sid)
                worker.stop()
        await asyncio.wait_for(consumer, timeout=5)
        assert (await broker.get_job_result(queued["job_id"]))["status"] == "cancelled"
        # An expired redelivery must still resolve to the original completed node.
        await broker.enqueue(
            job_type="run_turn",
            session_id=main,
            job_id=sent["job_id"],
            payload={"user_message": "你好", "deadline_ms": 0},
        )
        # A stopped worker must not consume even if an embedder calls process_one().
        assert await worker.process_one() is None
        replacement = HarnessWorker(broker=broker, runtime=h.runtime)
        late = await replacement.process_one()
        assert late and late["job_id"] == sent["job_id"]
        assert late["result"]["idempotent_replay"] and late["result"]["status"] == "completed"
        assert late["result"]["content"] == replay["content"]
        assert late["result"]["head_node_id"] == replay["head_node_id"]
