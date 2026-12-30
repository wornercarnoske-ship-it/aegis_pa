"""Time the first nonempty answer on a loopback server with no worker.

The default workload queues tasks directly through the runtime, then times
model-free clock and status requests. Use --semantic to time actual voice
submission with the configured model and public data providers.
Use separate, empty test databases for independent cold comparisons.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import secrets
import socket
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import httpx
import uvicorn
from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.tenancy import TenantContext, tenant_scope


def percentiles(values):
    ordered = sorted(values)
    return {
        "n": len(ordered),
        **{
            f"p{p}_ms": ordered[math.ceil(p * len(ordered) / 100) - 1] for p in (50, 95)
        },
    }


async def measure(work, parallel, rounds, *, saturated=False):
    prefix = "sse." + uuid4().hex
    secret = secrets.token_urlsafe(32)
    cfg = Settings(
        _env_file=None,
        DATABASE_URL=os.environ["AEGIS_TEST_DATABASE_URL"],
        REDIS_URL=os.environ["AEGIS_TEST_REDIS_URL"],
        AEGIS_QUEUE_BACKEND="kafka",
        AEGIS_EXECUTION_MODE="distributed",
        KAFKA_BOOTSTRAP_SERVERS=os.environ["AEGIS_TEST_KAFKA_BOOTSTRAP"],
        KAFKA_TOPIC_PREFIX=prefix,
        KAFKA_CONSUMER_GROUP=prefix,
        KAFKA_EVENTS_TOPIC=prefix + ".events",
        KAFKA_DLQ_TOPIC=prefix + ".dlq",
        AEGIS_ASSISTANT_SECRET=secret,
        AEGIS_ASSISTANT_NOTIFY_URL="",
        AEGIS_SESSION_SECRET=secrets.token_urlsafe(32),
        AEGIS_ENTERPRISE_MODE=True,
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=False,
        HARNESS_MAX_TOKENS_PER_RUN=0,
        MODEL_DECISION_ENABLED=False,
    )
    cfg.workspace_dir = work
    cfg.mcp_lock_path = work / "mcp-lock.json"
    app = create_app(cfg)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}/api/assistant/stream"
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("Could not start local Aegis")
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:

            async def request(user, question, route):
                headers = {
                    "Authorization": "Bearer " + secret,
                    "X-Halliday-Tenant-Id": cfg.assistant_tenant,
                    "X-Halliday-User-Id": prefix + str(user),
                    "X-Halliday-Deadline-Ms": "9000",
                }
                body = {
                    "turn_id": uuid4().hex,
                    "text": question,
                    "timezone": "Asia/Shanghai",
                }
                start = time.monotonic()
                frames = []
                elapsed = None
                async with client.stream(
                    "POST", url, json=body, headers=headers
                ) as res:
                    res.raise_for_status()
                    async for line in res.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        data = json.loads(line[6:])
                        if (
                            data["type"] == "answer"
                            and data["text"]
                            and elapsed is None
                        ):
                            elapsed = round((time.monotonic() - start) * 1000, 1)
                        frames.append(data)
                assert elapsed is not None and frames[0]["type"] == "status"
                assert frames[-1]["is_final"] and not any(
                    f.get("is_final") for f in frames[:-1]
                )
                assert frames[-1]["route"] == route and not frames[-1]["error_code"]
                assert frames[-1]["tokens"] == 0
                return elapsed

            # This is setup only. Natural-language submission requires routing
            # and is measured separately via --semantic.
            async def queue_task(user):
                ctx = TenantContext(
                    tenant_id=cfg.assistant_tenant, user_id=prefix + str(user)
                )
                with tenant_scope(ctx):
                    orchestrator = app.state.orchestrator
                    main = await orchestrator.get_or_create_main_session()
                    queued = await orchestrator.spawn_task_session(
                        main_session_id=main["id"],
                        user_message="对比上海五家酒店",
                        plan=ExecutionPlan(route="spawn_task", should_spawn_task=True),
                        tenant=ctx,
                    )
                    assert queued["task_status"] == "QUEUED" and queued["job_id"]

            await asyncio.gather(*(queue_task(i) for i in range(parallel)))
            broker = app.state.task_broker
            if saturated:
                from aegis_pa.infra.worker_pool import BackpressureError

                broker.max_pending_per_tenant = parallel
                try:
                    await broker.enqueue(
                        job_type="capacity_probe", session_id=prefix, queue_class="background",
                        tenant=TenantContext(tenant_id=cfg.assistant_tenant, user_id=prefix+"probe"),
                    )
                except BackpressureError:
                    pass
                else:
                    raise AssertionError("Queue did not reject the extra task")
            cold = {
                "time": await request(0, "现在几点？", "time"),
                "status": await request(0, "任务进度怎么样", "task_control"),
            }
            times, status = [], []
            for _ in range(rounds):
                times.extend(
                    await asyncio.gather(
                        *(request(i, "现在几点？", "time") for i in range(parallel))
                    )
                )
                status.extend(
                    await asyncio.gather(
                        *(request(i, "任务进度怎么样", "task_control") for i in range(parallel))
                    )
                )
            assert await broker.dequeue_fair("check", allowed=("interactive",)) is None
            return {
                "parallel": parallel,
                "native_setup_tasks": parallel,
                "saturated": saturated,
                "first_pair_ms": cold,
                "interactive_empty": True,
                "time": percentiles(times),
                "status": percentiles(status),
            }
    finally:
        server.should_exit = True
        await task
        sock.close()


# Independent users prevent a pending hotel task from affecting the language probes.
SEMANTIC_TURNS = (
    ("booking", "clock", "现在几点？"),
    ("booking", "weather", "上海天气怎么样？"),
    ("booking", "hotel", "我想定宾馆"),
    ("booking", "background", "对比五家酒店"),
    ("booking", "progress", "酒店查得怎么样了？"),
    ("natural", "advice", "我今晚到上海，出门需要带伞吗？"),
    ("natural", "lodging", "帮我看看附近能住的酒店"),
    ("translate", "translation", "请把早上好翻译成法语"),
    ("chat", "conversation", "给我讲一个关于眼镜的笑话。"),
)


async def semantic_measure(work, rounds, checkpoint=None):
    """Exercise real inference and public data providers. Never retain response bodies."""
    from evals.product.model_run import use_main

    prefix = "sse." + uuid4().hex
    secret = secrets.token_urlsafe(32)
    cfg = Settings(
        DATABASE_URL=os.environ["AEGIS_TEST_DATABASE_URL"],
        REDIS_URL=os.environ["AEGIS_TEST_REDIS_URL"],
        AEGIS_QUEUE_BACKEND="kafka",
        AEGIS_EXECUTION_MODE="distributed",
        KAFKA_BOOTSTRAP_SERVERS=os.environ["AEGIS_TEST_KAFKA_BOOTSTRAP"],
        KAFKA_TOPIC_PREFIX=prefix,
        KAFKA_CONSUMER_GROUP=prefix,
        KAFKA_EVENTS_TOPIC=prefix + ".events",
        KAFKA_DLQ_TOPIC=prefix + ".dlq",
        AEGIS_ASSISTANT_SECRET=secret,
        AEGIS_SESSION_SECRET=secrets.token_urlsafe(40),
        AEGIS_ASSISTANT_NOTIFY_URL="",
        AEGIS_ASSISTANT_MEETING_URL="",
        AEGIS_ENTERPRISE_MODE=True,
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=False,
        AEGIS_VECTOR_BACKEND="pgvector",
        MODEL_DECISION_ENABLED=False,
    )
    use_main(cfg)
    cfg.workspace_dir = work
    cfg.mcp_lock_path = work / "mcp-lock.json"
    app = create_app(cfg)
    records = []
    report = {
        "rounds": rounds,
        "parallel": 1,
        "deadline_ms": 30000,
        "tier": "main",
        "turns": records,
    }
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}/api/assistant/stream"
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("Could not start local Aegis")
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(trust_env=False, timeout=36.0) as client:
            for iteration in range(rounds):
                for account, label, question in SEMANTIC_TURNS:
                    body = {
                        "turn_id": uuid4().hex,
                        "text": question,
                        "timezone": "Asia/Shanghai",
                    }
                    headers = {
                        "Authorization": "Bearer " + secret,
                        "X-Halliday-Tenant-Id": cfg.assistant_tenant,
                        "X-Halliday-User-Id": f"{prefix}-{account}-{iteration}",
                        "X-Halliday-Deadline-Ms": str(report["deadline_ms"]),
                    }
                    record = {
                        "round": iteration + 1,
                        "case": label,
                        "question": question,
                        "status_ms": None,
                        "first_ms": None,
                        "final_ms": None,
                        "partials": 0,
                        "final_count": 0,
                        "error": "",
                    }
                    records.append(record)
                    start = time.monotonic()
                    try:
                        async with client.stream(
                            "POST", url, json=body, headers=headers
                        ) as res:
                            record["http"] = res.status_code
                            res.raise_for_status()
                            async for line in res.aiter_lines():
                                if not line.startswith("data: "):
                                    continue
                                frame = json.loads(line[6:])
                                elapsed = round((time.monotonic() - start) * 1000, 1)
                                if frame["type"] == "status":
                                    record["status_ms"] = elapsed
                                elif frame["type"] == "answer":
                                    text = frame.get("text") or ""
                                    if text and record["first_ms"] is None:
                                        record["first_ms"] = elapsed
                                    if not frame.get("is_final"):
                                        record["partials"] += 1
                                        continue
                                    record["final_count"] += 1
                                    record.update(
                                        route=frame.get("route"),
                                        error=frame.get("error_code", ""),
                                        tokens=frame.get("tokens"),
                                        final_ms=elapsed,
                                        has_city="上海" in text,
                                        has_task=bool(frame.get("task_id")),
                                        has_options="可参考" in text,
                                        chars=len(text),
                                        has_temperature="℃" in text or "度" in text,
                                        has_umbrella="伞" in text,
                                        has_greeting="bonjour" in text.lower(),
                                    )
                    except (httpx.HTTPError, ValueError) as exc:
                        record["error"] = type(exc).__name__
                    if checkpoint:
                        checkpoint(report)
        report["interactive_empty"] = (
            await app.state.task_broker.dequeue_fair("check", allowed=("interactive",))
            is None
        )
        if checkpoint:
            checkpoint(report)
        return report
    finally:
        server.should_exit = True
        await task
        sock.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--saturated", action="store_true",
                        help="Require a rejected background submission before timing local requests")
    parser.add_argument("--parallel", type=int, default=4, choices=range(1, 17))
    parser.add_argument(
        "--rounds",
        type=int,
        choices=range(1, 101),
        help="Default 10, or 1 with --semantic",
    )
    parser.add_argument(
        "--semantic",
        action="store_true",
        help="Call configured model and public providers",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        if args.semantic:
            result = asyncio.run(semantic_measure(Path(tmp), args.rounds or 1))
        else:
            result = asyncio.run(measure(Path(tmp), args.parallel, args.rounds or 10, saturated=args.saturated))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
