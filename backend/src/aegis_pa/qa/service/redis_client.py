"""Perplexity uses the current Aegis control plane, with no separate Redis connection."""

from contextvars import ContextVar

from .model_gateway import bindings

# The audit writer runs in the lifespan context, outside any assistant turn.
lifespan_redis = ContextVar("qa_redis", default=None)


def get_redis():
    turn = bindings.get()
    cp = turn.redis_cp if turn else lifespan_redis.get()
    client = getattr(cp, "_client", None)
    if client is None:
        raise RuntimeError("Redis is not configured for this turn")
    return client
