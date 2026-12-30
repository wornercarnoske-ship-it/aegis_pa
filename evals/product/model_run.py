"""Audited real-model runs. The HTTP receipt and nonempty response must agree."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import tempfile
import time
import weakref
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime
from importlib import import_module
from pathlib import Path

from aegis_pa.config import Settings
from aegis_pa.connectors import register_all_connectors
from aegis_pa.llm.gateway import EndpointPool
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.llm.router import LLMRouter
from aegis_pa.sdk import AegisHarness

from evals.product import GROUPS, ROOT, cases
from evals.product.fixtures import Disconnected, isolated_feeds

_supplement = ContextVar("supplement", default=False)
_receipt = ContextVar("response_receipt", default=None)


class Meter:
    def __init__(self, clients=None, slots=None):
        self.clients = clients if clients is not None else set()
        self.slots = slots or asyncio.Semaphore(6)
        self.product_calls = 0
        self.supplement_calls = 0
        self.http_ok = 0
        self.errors = {}
        self.fallbacks = 0
        self.interrupted = 0
        self.http_errors = {}
        self.tiers = {}
        self.post_headers_ms = []
        self.call_ms = []

    @contextmanager
    def supplement(self):
        token = _supplement.set(True)
        try:
            yield
        finally:
            _supplement.reset(token)

    def watch(self, router):
        assert isinstance(router, LLMRouter)
        client = router._client
        assert client not in self.clients
        self.clients.add(client)
        original = router.stream_chat

        async def sending(request):
            if _receipt.get() is not None and request.method == "POST":
                request.extensions["eval_sent_at"] = time.monotonic()

        async def received(response):
            receipt = _receipt.get()
            if receipt is None or response.request.method != "POST":
                return
            started = response.request.extensions.get("eval_sent_at")
            if started is not None:
                self.post_headers_ms.append(round((time.monotonic() - started) * 1000))
            if response.is_success:
                receipt.append(response.status_code)
                self.http_ok += 1
            else:
                code = response.status_code
                self.http_errors[code] = self.http_errors.get(code, 0) + 1

        async def observed(**kwargs):
            replies = []
            token = _receipt.set(replies)
            try:
                async with self.slots:
                    started = time.monotonic()
                    try:
                        result = await original(**kwargs)
                    finally:
                        self.call_ms.append(round((time.monotonic() - started) * 1000))
            except asyncio.CancelledError:
                self.interrupted += 1
                raise
            except Exception as exc:
                # The gateway wraps transport errors. Keep only the original error type.
                kind = type(exc.__cause__ or exc).__name__
                self.errors[kind] = self.errors.get(kind, 0) + 1
                raise
            finally:
                _receipt.reset(token)
            self.fallbacks += int(result.fallback_used)
            if (
                replies
                and result.finish_reason != "cancelled"
                and (result.tool_calls or result.content.strip())
            ):
                if _supplement.get():
                    self.supplement_calls += 1
                else:
                    self.product_calls += 1
                self.tiers[result.tier] = self.tiers.get(result.tier, 0) + 1
            return result

        client.event_hooks["request"].append(sending)
        client.event_hooks["response"].append(received)
        router.stream_chat = observed

    def metrics(self):
        return {
            "product_calls": self.product_calls,
            "supplement_calls": self.supplement_calls,
            "http_ok": self.http_ok,
            "model_errors": sum(self.errors.values()),
            "error_types": self.errors,
            "tiers": self.tiers,
            "fallbacks": self.fallbacks,
            "interrupted": self.interrupted,
            "http_errors": self.http_errors,
            "post_headers_ms": self.post_headers_ms.copy(),
            "call_ms": self.call_ms.copy(),
        }


def use_main(settings):
    """Redirect both tiers in this process only. No credentials or files are changed."""
    for name in ("name", "provider", "base_url", "api_key"):
        setattr(settings, f"model_fast_{name}", getattr(settings, f"model_main_{name}"))


def configure(cfg, settings, work):
    for tier in ("main", "fast"):
        for name in ("name", "provider", "base_url", "api_key"):
            key = f"model_{tier}_{name}"
            setattr(cfg, key, getattr(settings, key))
    cfg.model_main_timeout_seconds = settings.model_main_timeout_seconds
    cfg.model_decision_enabled = False
    cfg.aegis_enable_inline_scheduler = False
    cfg.memory_extract = False
    cfg.embeddings_cache_dir = work / "models"
    cfg.embeddings_remote_url = ""
    cfg.otel_exporter_otlp_endpoint = ""
    cfg.amap_api_key = cfg.perplexity_api_key = ""
    cfg.workspace_dir = work
    cfg.mcp_lock_path = work / "mcp.json"
    (work / "AGENTS.md").write_bytes(
        (ROOT.parents[1] / "workspace/AGENTS.md").read_bytes()
    )
    return cfg


@asynccontextmanager
async def harness(work, settings, meter, *, account=None, sandbox=True):
    async with await AegisHarness.create(
        workspace_dir=work,
        model_name=settings.model_main_name,
        model_base_url=settings.model_main_base_url,
        model_api_key=settings.model_main_api_key,
        llm_provider=settings.model_main_provider,
    ) as h:
        configure(h.settings, settings, work)
        h.llm_router.endpoint_pool = EndpointPool.from_settings(h.settings)
        h.settings.enable_local_mail_cal_sandbox = sandbox
        meter.watch(h.llm_router)
        oauth = account or Disconnected()
        h.runtime.google_oauth = oauth
        register_all_connectors(
            h.tool_registry,
            settings=h.settings,
            db=h.db,
            redis_cp=h.redis_cp,
            google_oauth=oauth,
            q_llm=QuarantineExtractor(h.llm_router),
        )
        yield h


async def execute(row, work, settings, meter):
    if row["id"].startswith("A"):
        from evals.product.grade import grade
        from evals.product.live import run_one

        record = await run_one(row, work, settings, meter.clients, meter=meter)
        try:
            grade(row, record)
        except AssertionError:
            if raw := os.environ.get("AEGIS_EVAL_DIAGNOSTICS"):
                debug = [
                    {
                        "status": t["status"],
                        "answer": t.get("answer", ""),
                        "tools": [c["name"] for c in t.get("calls", [])],
                    }
                    for t in record["turns"]
                ]
                (Path(raw) / (row["id"] + ".json")).write_text(
                    json.dumps(debug, ensure_ascii=False)
                )
            raise
        return {
            "statuses": [t["status"] for t in record["turns"]],
            "tools": [[c["name"] for c in t["calls"]] for t in record["turns"]],
        }
    group = next(g for g, prefix in GROUPS.items() if row["id"].startswith(prefix))
    return await import_module(f"evals.product.live_{group}").run_case(
        row, work, settings, meter
    )


def concurrency_limits(concurrency, model_limit):
    """Keep a single live scenario's concurrent readers independent of other cases."""
    cap = max(1, model_limit)
    jobs = min(cap, max(1, concurrency))
    return jobs, min(cap, max(3, jobs))


async def run(rows, out, concurrency, *, main_only=False):
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    settings = Settings()
    if main_only:
        use_main(settings)
    clients = weakref.WeakSet()
    limit, calls = concurrency_limits(concurrency, settings.model_main_max_concurrency)
    jobs, slots = asyncio.Semaphore(limit), asyncio.Semaphore(calls)
    out.mkdir(parents=True, exist_ok=False)
    results = {}

    async def one(row):
        async with jobs:
            key = row["id"]
            meter = Meter(clients, slots)
            start = time.monotonic()
            result = {}
            started = datetime.now().astimezone().isoformat()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    data = await execute(row, Path(tmp), settings, meter)
                result = {k: data[k] for k in ("statuses", "tools") if k in data}
                assert meter.product_calls + meter.supplement_calls > 0, (
                    "无真实模型回执"
                )
                assert meter.http_ok >= meter.product_calls + meter.supplement_calls
                assert len(result["statuses"]) == len(row["turns"]), (
                    "未执行全部用户轮次"
                )
                assert meter.product_calls or not meter.errors, (
                    "独立检查不能代替失败的产品请求"
                )
                result["passed"] = True
            except Exception as exc:  # noqa: BLE001 - one failed scenario must not skip later cases
                import traceback

                stack = [
                    f
                    for f in traceback.extract_tb(exc.__traceback__)
                    if Path(f.filename).parent == ROOT
                ]
                point = (
                    f"{Path(stack[-1].filename).name}:{stack[-1].lineno}"
                    if stack
                    else ""
                )
                result.update(passed=False, failure=f"{type(exc).__name__} {point}")
                if isinstance(exc, AssertionError) and str(exc):
                    result["reason"] = str(exc)[:150]
            result.update(meter.metrics(), seconds=round(time.monotonic() - start, 2))
            if "AEGIS_EVAL_BATCH" in os.environ:
                result.update(
                    id=key,
                    batch=os.environ["AEGIS_EVAL_BATCH"],
                    version=os.environ["AEGIS_EVAL_VERSION"],
                    started=started,
                    main_only=main_only,
                )
            results[key] = result
            (out / f"{key}.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n"
            )
            print(
                key,
                "ok" if result["passed"] else result["failure"],
                meter.product_calls,
                meter.supplement_calls,
                flush=True,
            )

    # Interleave groups so multi-reader cases can share capacity with short requests.
    from itertools import zip_longest

    buckets = [
        [r for r in rows if r["id"].startswith(prefix)] for prefix in GROUPS.values()
    ]
    ordered = [r for batch in zip_longest(*buckets) for r in batch if r]
    with isolated_feeds(clients):
        await asyncio.gather(*(one(row) for row in ordered))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("--main-only", action="store_true")
    parser.add_argument("--group", choices=GROUPS)
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--concurrency", type=int, default=3, choices=range(1, 7))
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    selected = [
        row
        for group in GROUPS
        if not args.group or group == args.group
        for row in cases(group)
        if not args.ids or row["id"] in args.ids
    ]
    if not selected or args.ids and len(selected) != len(set(args.ids)):
        parser.error("No matching scenarios or invalid ID")
    rows = asyncio.run(
        run(selected, args.out, args.concurrency, main_only=args.main_only)
    )
    raise SystemExit(0 if all(r["passed"] for r in rows.values()) else 1)
