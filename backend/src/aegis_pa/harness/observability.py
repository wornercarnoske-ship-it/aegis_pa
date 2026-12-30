from __future__ import annotations

import json
import logging
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator
from urllib.parse import urlsplit

from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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


def _http_summary(record: logging.LogRecord) -> str:
    """Keep the method and status without rendering the URL, headers or response text."""
    args = record.args
    # HTTPX passes method, URL, HTTP version, status and reason separately. Treat
    # unknown formats (including httpcore debug logs) as sensitive by default.
    if (
        record.name == "httpx"
        and isinstance(args, tuple)
        and len(args) == 5
        and isinstance(args[0], str)
        and args[0] in {"GET", "POST", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"}
        and isinstance(args[3], int)
        and 100 <= args[3] <= 599
    ):
        return f"HTTP request method={args[0]} status={int(args[3])}"
    return "HTTP transport event"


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
        transport = record.name.partition(".")[0] in {"httpx", "httpcore"}
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": _http_summary(record) if transport else record.getMessage(),
            "otel_trace_id": trace_id,
            "otel_span_id": span_id,
            "tenant_id": ctx_tenant_id.get("default"),
            "user_id": ctx_user_id.get("default"),
            "device_id": ctx_device_id.get(""),
            "session_id": ctx_session_id.get(""),
            "run_id": ctx_run_id.get(""),
        }
        if record.exc_info:
            payload["exc"] = (
                type(record.exc_info[1]).__name__
                if transport else self.formatException(record.exc_info)
            )
        return json.dumps(payload, ensure_ascii=False)


_provider: TracerProvider | None = None
_previous_logging: tuple[int, list[logging.Handler]] | None = None
logger = logging.getLogger(__name__)


def _trace_endpoint(endpoint: str) -> str:
    url = urlsplit(endpoint.strip())
    if url.scheme not in {"http", "https"} or not url.hostname or url.port == 0:
        raise ValueError("Invalid OTLP HTTP endpoint")
    path = url.path.rstrip("/")
    if not path.endswith("/v1/traces"):
        path += "/v1/traces"
    return url._replace(path=path, fragment="").geturl()


def init_observability(
    service_name: str = "aegis-pa", log_level: str = "INFO", otlp_endpoint: str = ""
) -> None:
    global _provider, _previous_logging
    if _provider is not None:
        return
    root = logging.getLogger()
    _previous_logging = root.level, root.handlers
    root.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())
    root.handlers = [handler]
    try:
        _provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        # OTel 只允许注册一次全局 provider。后续应用生命周期使用本次的实例。
        if isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            trace.set_tracer_provider(_provider)
    except Exception as exc:
        logger.warning("OTel initialization failed (%s)", type(exc).__name__)
        return

    if otlp_endpoint.strip():
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            exporter = OTLPSpanExporter(endpoint=_trace_endpoint(otlp_endpoint))
            _provider.add_span_processor(BatchSpanProcessor(exporter))
        except Exception as exc:
            logger.warning("OTLP export disabled (%s)", type(exc).__name__)


def shutdown_observability() -> None:
    global _provider, _previous_logging
    if _previous_logging is not None:
        root = logging.getLogger()
        level, root.handlers = _previous_logging
        root.setLevel(level)
        _previous_logging = None
    provider, _provider = _provider, None
    if provider is None:
        return
    for operation in (provider.force_flush, provider.shutdown):
        try:
            operation()
        except Exception as exc:
            logger.warning("OTel %s failed (%s)", operation.__name__, type(exc).__name__)


def get_tracer(name: str = "aegis-pa") -> trace.Tracer:
    return trace.get_tracer(name, tracer_provider=_provider)


class TraceContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in {"/metrics", "/favicon.ico"} or (
            scope["path"].startswith(("/assets/", "/static/"))
        ):
            return await self.app(scope, receive, send)

        method = scope["method"]
        context = propagate.extract(Headers(scope=scope))
        with get_tracer().start_as_current_span(
            method, context=context, kind=trace.SpanKind.SERVER,
            attributes={"http.request.method": method},
            record_exception=False, set_status_on_exception=False,
        ) as span:
            trace_id = current_trace_id()

            async def reply(message: Message) -> None:
                if message["type"] == "http.response.start":
                    if trace_id:
                        MutableHeaders(scope=message)["X-Trace-Id"] = trace_id
                    status = message["status"]
                    span.set_attribute("http.response.status_code", status)
                    if status >= 500:
                        span.set_status(trace.StatusCode.ERROR)
                    # 只记录匹配的路由模板，避免泄露路径参数和查询字符串。
                    route = getattr(scope.get("route"), "path", None)
                    if route:
                        span.update_name(f"{method} {route}")
                        span.set_attribute("http.route", route)
                await send(message)

            try:
                await self.app(scope, receive, reply)
            except Exception:
                span.set_status(trace.StatusCode.ERROR)
                raise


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
    with tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as span:
        if attributes:
            for k, v in attributes.items():
                try:
                    span.set_attribute(k, v)
                except Exception:
                    pass
        try:
            yield span
        except Exception:
            span.set_status(trace.StatusCode.ERROR)
            raise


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
