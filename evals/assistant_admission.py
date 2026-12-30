"""测量真实模型决策到 Kafka 受理。只在独立评测服务运行，不启动业务 Worker。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import tempfile
import time
from collections import Counter
from pathlib import Path
from uuid import uuid4

import httpx
from aegis_pa.api.auth import create_tenant_token
from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.tenancy import TenantContext, tenant_scope

from evals.assistant_sse import percentiles
from evals.intent.receipts import Observation, observe, totals

CITIES = (
    "上海",
    "杭州",
    "北京",
    "深圳",
    "成都",
    "广州",
    "西安",
    "南京",
    "武汉",
    "厦门",
)


async def measure(output, samples, parallel, work):
    prefix = "admission." + uuid4().hex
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
        AEGIS_SESSION_SECRET=secrets.token_urlsafe(36),
        AEGIS_ENTERPRISE_MODE=True,
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=False,
        MODEL_DECISION_ENABLED=False,
    )
    configured = Settings()
    for role in ("main", "fast"):
        for field in ("name", "provider", "base_url", "api_key"):
            key = f"model_{role}_{field}"
            setattr(cfg, key, getattr(configured, key))
    cfg.workspace_dir = work
    cfg.mcp_lock_path = work / "mcp.json"
    app = create_app(cfg)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client,
    ):
        observe(app.state.llm_router)
        semaphore = asyncio.Semaphore(parallel)
        broker = app.state.task_broker
        published = set()
        enqueue = broker.enqueue

        async def track(**kw):
            job = await enqueue(**kw)
            assert job.queue_class == "background"
            published.add(job.session_id)
            return job

        broker.enqueue = track

        async def query(i):
            async with semaphore:
                name = prefix + "." + str(i)
                ctx = TenantContext(tenant_id=name, user_id="owner")
                token = create_tenant_token(
                    cfg.aegis_session_secret, tenant_id=name, user_id="owner"
                )
                message = f"请详细对比{CITIES[i % len(CITIES)]}的五家酒店，比较价格、评分和位置。"
                with Observation() as meter:
                    start = time.perf_counter()
                    r = await client.post(
                        "/api/assistant/turn",
                        headers={
                            "Authorization": "Bearer " + token,
                            "X-Halliday-Deadline-Ms": "6000",
                        },
                        json={
                            "text": message,
                            "turn_id": str(i),
                            "timezone": "Asia/Shanghai",
                        },
                    )
                    ms = round((time.perf_counter() - start) * 1000, 2)
                reply = r.json()
                key = reply.get("task_id")
                with tenant_scope(ctx):
                    task = await app.state.tree_store.get_session(key) if key else None
                ok = bool(
                    r.is_success
                    and reply.get("route") == "background"
                    and key in published
                    and task
                    and task["task_status"] == "QUEUED"
                    and meter.product_calls
                )
                print("sample", i, ok, ms, flush=True)
                return {
                    "sample": i,
                    "ms": ms,
                    "ok": ok,
                    "route": reply.get("route"),
                    "error": reply.get("error_code", ""),
                    "http_status": r.status_code,
                    **meter.report(),
                }

        cold = await query(0)
        rows = await asyncio.gather(*(query(i + 1) for i in range(samples)))
        success = [r for r in rows if r["ok"]]
        report = {
            "transport": "ASGI",
            "parallel": parallel,
            "first": cold,
            "published_including_first": len(published),
            "samples": samples,
            "accepted": len(success),
            "errors": dict(
                Counter(r["error"] or r["route"] for r in rows if not r["ok"])
            ),
            "all": percentiles([r["ms"] for r in rows]),
            "success": percentiles([r["ms"] for r in success])
            if len(success) >= 2
            else {},
            "model": totals(rows),
        }
        output.write_text(
            json.dumps({**report, "rows": rows}, ensure_ascii=False, indent=2) + "\n"
        )
        print(json.dumps(report, ensure_ascii=False))
        return len(success) == samples and cold["ok"] and len(published) == samples + 1


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--parallel", type=int, choices=[1, 2], required=True)
    p.add_argument("--samples", type=int, choices=range(2, 101), default=100)
    p.add_argument("--report", type=Path, required=True)
    opts = p.parse_args()
    if opts.report.exists():
        p.error("报告文件已存在")
    with tempfile.TemporaryDirectory() as tmp:
        raise SystemExit(
            0
            if asyncio.run(measure(opts.report, opts.samples, opts.parallel, Path(tmp)))
            else 1
        )
