import json
import logging
import subprocess
import sys

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from workbench import workbench

from aegis_pa.harness import observability as otel


async def test_http_trace_context_and_child(tmp_path):
    app = workbench(tmp_path)
    exporter = InMemorySpanExporter()
    parent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    @app.post("/inspect/{item}")
    async def inspect_trace(item: str):
        with otel.traced_span("agent.tool_batch", {"tool_count": 1}):
            record = logging.getLogger().makeRecord("check", logging.INFO, "", 0, "ok", (), None)
            return json.loads(otel.JsonLogFormatter().format(record))

    async with app.router.lifespan_context(app):
        otel._provider.add_span_processor(SimpleSpanProcessor(exporter))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            response = await client.post(
                "/inspect/private?value=secret", headers={"traceparent": parent}
            )
            assert response.status_code == 200
            assert (
                response.headers["X-Trace-Id"] == response.json()["otel_trace_id"] == parent[3:35]
            )
            for path in ("/metrics", "/assets/index.js", "/static/file"):
                assert "X-Trace-Id" not in (await client.get(path)).headers
            child, server = exporter.get_finished_spans()
            assert server.kind == trace.SpanKind.SERVER
            assert server.parent.is_remote and server.parent.span_id == int(
                parent.split("-")[2], 16
            )
            assert server.name == "POST /inspect/{item}"
            assert child.parent.span_id == server.context.span_id
            assert child.context.trace_id == server.context.trace_id == int(parent[3:35], 16)
            assert response.json()["otel_span_id"] == format(child.context.span_id, "016x")
            assert child.attributes["tool_count"] == 1
            for span in (server, child):
                assert "private" not in span.to_json() and "secret" not in span.to_json()
            fresh = await client.post("/inspect/new", headers={"traceparent": "invalid"})
            assert len(fresh.headers["X-Trace-Id"]) == 32
            assert exporter.get_finished_spans()[-1].parent is None
    assert otel._provider is None


@pytest.mark.parametrize("endpoint", ["", "invalid://bad-address"])
def test_no_network_and_idempotent_shutdown(endpoint):
    # 在子进程安装真实 socket 审计钩子，避免永久改变 pytest 进程。
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from aegis_pa.harness import observability as otel
events = []
sys.addaudithook(lambda name, args: events.append(name) if name == 'socket.connect' else None)
otel.init_observability(otlp_endpoint=sys.argv[1])
with otel.traced_span('startup'):
    assert otel.current_trace_id()
otel.shutdown_observability()
otel.shutdown_observability()
assert not events
""",
            endpoint,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert ("OTLP export disabled" in result.stdout) == bool(endpoint)


def test_otlp_endpoint():
    assert otel._trace_endpoint(" http://localhost:4318/ ") == "http://localhost:4318/v1/traces"
    url = "https://localhost:4318/otlp/v1/traces?key=value"
    assert otel._trace_endpoint(url) == url
