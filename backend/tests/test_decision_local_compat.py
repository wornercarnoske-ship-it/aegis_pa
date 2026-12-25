from __future__ import annotations

import json

import httpx
import respx

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.router import LLMRouter


async def _make_router(tmp_path) -> tuple[LLMRouter, DatabaseManager, RedisControlPlane]:
    cfg = Settings(
        MODEL_DECISION_ENABLED=True,
        MODEL_DECISION_NAME="arc53/arc-decide-0.6b-v0.1",
        MODEL_DECISION_BASE_URL="http://decision.local/v1",
        MODEL_DECISION_TIMEOUT_SECONDS=1.5,
    )
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'dec.db'}", enable_rls=False)
    await db.init_schema()
    redis_cp = RedisControlPlane(None, use_memory_fallback=True)
    return LLMRouter(cfg, redis_cp, db), db, redis_cp


@respx.mock
async def test_decide_binary_vllm_token_ids(tmp_path) -> None:
    router, db, redis_cp = await _make_router(tmp_path)
    try:
        respx.post("http://decision.local/v1/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "text": "yes",
                            "logprobs": {"top_logprobs": [{"token_id:9834": -0.1, "token_id:902": -2.5}]},
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 1},
                },
            )
        )
        res = await router.decide_binary(task_prompt="fact", session_id="s1", run_id="r1")
        assert res.degraded is False
        assert res.verdict is True
        assert res.confidence > 0.9
        assert res.reason.startswith("p_yes=")
    finally:
        await router.close()
        await redis_cp.close()
        await db.close()


@respx.mock
async def test_decide_binary_local_word_logprobs_and_400_strip(tmp_path) -> None:
    router, db, redis_cp = await _make_router(tmp_path)
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if "allowed_token_ids" in body:
            return httpx.Response(400, json={"error": "unsupported field allowed_token_ids"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "text": " no",
                        "logprobs": {"top_logprobs": [{" yes": -3.0, " no": -0.2}]},
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 1},
            },
        )

    try:
        respx.post("http://decision.local/v1/completions").mock(side_effect=handler)
        res = await router.decide_binary(task_prompt="fact", session_id="s2", run_id="r2")
        assert len(seen_payloads) == 2
        assert "allowed_token_ids" in seen_payloads[0]
        assert "allowed_token_ids" not in seen_payloads[1]
        assert "return_tokens_as_token_ids" not in seen_payloads[1]
        assert res.degraded is False
        assert res.verdict is False
        assert res.confidence > 0.9
        assert res.reason.startswith("p_yes=")
    finally:
        await router.close()
        await redis_cp.close()
        await db.close()
