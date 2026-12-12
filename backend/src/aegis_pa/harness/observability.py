from __future__ import annotations

import json
import logging
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

from aegis_pa.tenancy import ctx_device_id, ctx_tenant_id, ctx_user_id

ctx_session_id: ContextVar[str] = ContextVar("aegis_session_id", default="")
ctx_run_id: ContextVar[str] = ContextVar("aegis_run_id", default="")

# Prometheus metrics
METRIC_DISPATCH_BACKLOG = Gauge("aegis_dispatch_backlog", "Unstarted dispatches in the database", ["status"])
METRIC_DISPATCH_OLDEST = Gauge("aegis_dispatch_oldest_seconds", "Age of the oldest unstarted dispatch")
METRIC_DISPATCH_ALERT = Gauge("aegis_dispatch_alert", "At least one owner has a backlog alert")
METRIC_DISPATCH_FAILURES = Counter("aegis_dispatch_failures_total", "Failed continuation submissions", ["reason"])
METRIC_RUNS_TOTAL = Counter(
    "aegis_runs_total",
    "Total agent runs",
    ["status", "model"],
)
METRIC_LLM_LATENCY = Histogram(
    "aegis_llm_latency_seconds",
    "LLM call latency in seconds",
    ["tier", "model"],
)
METRIC_TOKENS_TOTAL = Counter(
    "aegis_tokens_total",
    "Tokens consumed across model tiers",
    ["tier", "kind"],  # prompt | completion | cached
)
METRIC_TOOL_CALLS_TOTAL = Counter(
    "aegis_tool_calls_total",
    "Total tool invocations",
    ["tool", "risk_level", "status"],
)
METRIC_PREFIX_STABILITY = Counter(
    "aegis_prefix_cache_checks_total",
    "Prefix stability checks across turns",
    ["result"],  # hit | miss | first
)
METRIC_LLM_TTFT = Histogram(
    "aegis_llm_ttft_seconds",
    "Time to first token in seconds",
    ["endpoint_id", "model"],
)
METRIC_LLM_ENDPOINT_SWITCHES = Counter(
    "aegis_llm_endpoint_switches_total",
    "LLM gateway endpoint failovers and hedged switches",
    ["reason", "from_ep", "to_ep"],
)
METRIC_TENANT_QUOTA_REJECTS = Counter(
    "aegis_tenant_quota_rejects_total",
    "Tenant RPM/TPM/concurrency quota rejections",
    ["tenant_id", "kind"],
)
METRIC_QUEUE_JOBS_TOTAL = Counter(
    "aegis_queue_jobs_total",
    "Distributed task broker jobs",
    ["queue", "status"],
)


class JsonLogFormatter(logging.Formatter):
    """Single-line JSON structured log formatter enriched with OTel trace_id."""

    def format(self, record: logging.LogRecord) -> str:
        span = trace.get_current_span()
        span_ctx = span.get_span_context() if span is not None else None
        trace_id = (
            format(span_ctx.trace_id, "032x")
            if span_ctx is not None and span_ctx.is_valid
            else ""
        )
        span_id = (
            format(span_ctx.span_id, "016x")
            if span_ctx is not None and span_ctx.is_valid
            else ""
        )
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "otel_trace_id": trace_id,
            "otel_span_id": span_id,
            "tenant_id": ctx_tenant_id.get("default"),
            "user_id": ctx_user_id.get("default"),
            "device_id": ctx_device_id.get(""),
            "session_id": ctx_session_id.get(""),
            "run_id": ctx_run_id.get(""),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


_initialized = False


def init_observability(service_name: str = "aegis-pa", log_level: str = "INFO") -> None:
    """Fail-safe OTel + structured JSON logging initialization."""
    global _initialized
    if _initialized:
        return
    try:
        provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        trace.set_tracer_provider(provider)
    except Exception:
        pass

    root = logging.getLogger()
    root.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())
    root.handlers = [handler]
    _initialized = True


def get_tracer(name: str = "aegis-pa") -> trace.Tracer:
    return trace.get_tracer(name)


def current_trace_id() -> str:
    span = trace.get_current_span()
    if span is None:
        return ""
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid:
        return ""
    return format(ctx.trace_id, "032x")


@contextmanager
def traced_span(name: str, attributes: dict[str, Any] | None = None) -> Iterator[trace.Span]:
    tracer = get_tracer()
    with tracer.start_as_current_span(name) as span:
        if attributes:
            for k, v in attributes.items():
                try:
                    span.set_attribute(k, v)
                except Exception:
                    pass
        yield span


async def prometheus_metrics_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """Pure ASGI /metrics endpoint bypassing BaseHTTPMiddleware overhead."""
    body = generate_latest()
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", CONTENT_TYPE_LATEST.encode("utf-8")),
                (b"content-length", str(len(body)).encode("utf-8")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
