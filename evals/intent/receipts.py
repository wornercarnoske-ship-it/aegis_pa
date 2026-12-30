"""Count only actual model calls and their own HTTP receipts. No replacement responses."""

from __future__ import annotations

import json
from collections import Counter
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

_CURRENT = ContextVar("intent_observation", default=None)


@dataclass
class Observation:
    model_calls: int = 0
    product_calls: int = 0
    http_attempts: int = 0
    http_ok: int = 0
    http_errors: Counter = field(default_factory=Counter)
    route_retries: int = 0
    http_retries: int = 0
    fallbacks: int = 0
    tiers: Counter = field(default_factory=Counter)

    def __enter__(self):
        self._token = _CURRENT.set(self)
        return self

    def __exit__(self, *args):
        _CURRENT.reset(self._token)

    def report(self):
        return {
            **{k: v for k, v in vars(self).items() if not k.startswith("_")},
            "model_errors": self.model_calls - self.product_calls,
        }


def _repair(messages):
    # This is the QA validator's specific retry contract. A separate review
    # question is another model call, not a failed transport or route attempt.
    text = messages[-1].get("content") if messages else None
    if not isinstance(text, str) or not text.startswith("{"):
        return False
    try:
        payload = json.loads(text)
    except ValueError:
        return False
    return (
        isinstance(payload, dict)
        and {"first_decision", "validation_feedback"} <= payload.keys()
    )


def observe(router):
    original = router.stream_chat

    async def on_request(request):
        count = _CURRENT.get()
        if count is not None and request.method == "POST":
            count.http_attempts += 1

    async def on_response(response):
        count = _CURRENT.get()
        if count is None or response.request.method != "POST":
            return
        if response.is_success:
            count.http_ok += 1
        else:
            count.http_errors[response.status_code] += 1

    async def tracked(**kwargs):
        count = _CURRENT.get()
        if count is None:
            return await original(**kwargs)
        count.model_calls += 1
        count.route_retries += int(_repair(kwargs.get("messages")))
        attempts, ok = count.http_attempts, count.http_ok
        try:
            result = await original(**kwargs)
        finally:
            count.http_retries += max(0, count.http_attempts - attempts - 1)
        count.fallbacks += int(result.fallback_used)
        if (
            count.http_ok > ok
            and result.finish_reason != "cancelled"
            and result.content.strip()
        ):
            count.product_calls += 1
            count.tiers[result.tier] += 1
        return result

    router._client.event_hooks["request"].append(on_request)
    router._client.event_hooks["response"].append(on_response)
    router.stream_chat = tracked


@asynccontextmanager
async def live_client(main_only):
    from aegis_pa.config import Settings
    from aegis_pa.db.engine import DatabaseManager
    from aegis_pa.infra.redis_client import RedisControlPlane
    from aegis_pa.llm.router import LLMRouter

    cfg = Settings()
    if main_only:
        from evals.product.model_run import use_main

        use_main(cfg)
    db = DatabaseManager("sqlite+aiosqlite:///:memory:")
    redis = RedisControlPlane()
    await db.init_schema()
    router = LLMRouter(cfg, redis, db)
    observe(router)
    try:
        yield router, redis
    finally:
        await router.close()
        await redis.close()
        await db.close()


def totals(rows):
    merged = Observation()
    for row in rows:
        for key, value in vars(merged).items():
            if isinstance(value, Counter):
                value.update(row.get(key, {}))
            else:
                setattr(merged, key, value + row.get(key, 0))
    return merged.report()
