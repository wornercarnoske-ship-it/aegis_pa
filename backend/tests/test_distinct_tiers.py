"""Routing tests for deployments where both logical tiers use one model."""

import asyncio
from dataclasses import replace

import httpx
import pytest
import respx

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.gateway import UpstreamEndpoint
from aegis_pa.llm.router import LLMRouter, _distinct_tiers


def test_default_fast_and_main_use_qwen4(monkeypatch):
    monkeypatch.delenv("MODEL_MAIN_NAME", raising=False)
    monkeypatch.delenv("MODEL_FAST_NAME", raising=False)
    cfg = Settings(_env_file=None)
    assert cfg.model_fast_name == cfg.model_main_name == "qwen4-35b-a3b"


def test_aliases_preserve_requested_tier_and_genuine_fallbacks():
    primary = UpstreamEndpoint(id="a", tier="main", base_url="https://test.invalid")
    secondary = replace(primary, id="b", tier="fast")
    for pair in ([primary, secondary], [secondary, primary]):
        assert _distinct_tiers(pair, "fast") == [secondary]
        assert _distinct_tiers(pair, "main") == [primary]
    for field, value in (
        ("provider", "other"),
        ("api_key", "different"),
        ("model", "other"),
        ("base_url", "https://backup.invalid"),
        ("extra_headers", {"x": "a"}),
        ("tier", "main"),
    ):
        pair = [primary, replace(secondary, **{field: value})]
        assert _distinct_tiers(pair, "main") == pair


@pytest.mark.parametrize("tier", ["fast", "main"])
async def test_serve_slow_first_token_once_on_shared_model(tmp_path, tier):
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}")
    await db.init_schema()
    redis = RedisControlPlane(None, use_memory_fallback=True)
    await redis.connect()
    url = "https://single.invalid/v1"
    cfg = Settings(
        _env_file=None,
        MODEL_MAIN_BASE_URL=url,
        MODEL_FAST_BASE_URL=url + "/",
        MODEL_MAIN_NAME="shared",
        MODEL_FAST_NAME="shared",
        MODEL_MAIN_PROVIDER="openai",
        MODEL_FAST_PROVIDER="openai",
        MODEL_TTFT_TIMEOUT_SECONDS=0.01,
        AEGIS_ENTERPRISE_MODE=False,
    )
    router = LLMRouter(cfg, redis, db)

    async def slow_first_token(request):
        await asyncio.sleep(0.06)
        return httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
            headers={"content-type": "text/event-stream"},
        )

    attempts = []

    async def handle(request):
        attempts.append(1)
        return await slow_first_token(request)

    try:
        with respx.mock:
            respx.post(url + "/chat/completions").mock(side_effect=handle)
            result = await router.stream_chat(
                messages=[{"role": "user", "content": "hello"}],
                tier=tier,
                session_id="one",
                run_id="one",
                allow_main_fallback=True,
            )
        assert attempts == [1]
        assert result.content == "answer" and result.tier == tier and not result.fallback_used
    finally:
        await router.close()
        await redis.close()
        await db.close()


@pytest.mark.parametrize(
    "deadline,failures,expected_count,outcome",
    [
        (120000, 1, 2, "completed"),
        (120000, 2, 2, "deadline_exceeded"),
        (10000, 1, 1, "deadline_exceeded"),
    ],
)
async def test_one_header_timeout_retry_within_original_deadline(
    tmp_path, deadline, failures, expected_count, outcome
):
    from aegis_pa.runtime.deadline import DEADLINE_HEADER
    from aegis_pa.sdk import AegisHarness

    url = "https://single.invalid/v1"
    seen = []

    async def serve(request):
        seen.append(int(request.headers[DEADLINE_HEADER]))
        if len(seen) <= failures:
            await asyncio.sleep(0.01)
            raise httpx.ReadTimeout("slow headers", request=request)
        return httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"hello"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
            headers={"content-type": "text/event-stream"},
        )

    async with await AegisHarness.create(
        workspace_dir=tmp_path, model_base_url=url, run_recovery_on_start=False
    ) as h:
        sid = (await h.create_session())["id"]
        h.llm_router._client.timeout = httpx.Timeout(1.0)
        with respx.mock:
            respx.post(url + "/chat/completions").mock(side_effect=serve)
            result = await h.run(sid, "你好。", deadline_ms=deadline)
        assert result["status"] == outcome
        assert len(seen) == expected_count
        assert seen[0] < deadline and (len(seen) == 1 or seen[1] < seen[0])


async def test_no_retry_after_response_started():
    from aegis_pa.runtime.deadline import (
        Deadline,
        DeadlineClient,
        DeadlineExceeded,
        ResponseHeaderTimeout,
        deadline_scope,
    )

    class Partial(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"part"
            raise httpx.ReadTimeout("body timed out")

    async def serve(request):
        return httpx.Response(200, stream=Partial())

    with deadline_scope(Deadline.start(120000)), pytest.raises(DeadlineExceeded) as error:
        async with (
            DeadlineClient(transport=httpx.MockTransport(serve), timeout=1) as client,
            client.stream("POST", "https://single.invalid/v1/chat/completions") as response,
        ):
            await response.aread()
    assert error.value.outcome == "hop_cap"
    assert not isinstance(error.value, ResponseHeaderTimeout)
