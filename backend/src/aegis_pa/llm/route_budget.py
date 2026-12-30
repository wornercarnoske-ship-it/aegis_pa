"""A single foreground selection owns its network and schema repair attempts."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from prometheus_client import Histogram

from aegis_pa.runtime.deadline import DeadlineExceeded

STAGE_SECONDS = Histogram(
    "aegis_assistant_stage_seconds",
    "Assistant stage duration including unsuccessful attempts",
    ("stage", "outcome"),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 1.5, 2, 2.5, 3, 5, 10, 30),
)


@dataclass
class RouteBudget:
    cutoff: float
    attempts: int = 0

    def claim(self):
        if self.attempts >= 2:
            raise RuntimeError("Route attempt limit reached")
        if self.cutoff - asyncio.get_running_loop().time() < (0.25 if self.attempts else 0.05):
            raise DeadlineExceeded("hop_cap")
        self.attempts += 1


route_budget: ContextVar[RouteBudget | None] = ContextVar("route_budget", default=None)


@asynccontextmanager
async def selection_budget(remaining_ms: int, *, reserved=False, interactive=True):
    # Reserve the caller's last 300 ms once. No fresh window for a retry.
    # Speech uses a short decision window. A console may have queued for
    # inference; spend at most half its remaining time on a non-voice route.
    available = remaining_ms if reserved else remaining_ms - 300
    limit = min(3000, available) if interactive else min(30000, available // 2)
    if limit < 100:
        raise DeadlineExceeded("caller_exhausted")
    start = asyncio.get_running_loop().time()
    budget = RouteBudget(start + limit / 1000)
    token = route_budget.set(budget)
    outcome = "ok"
    try:
        async with asyncio.timeout_at(budget.cutoff):
            yield limit
    except TimeoutError as exc:
        outcome = "timeout"
        if isinstance(exc, DeadlineExceeded):
            raise
        raise DeadlineExceeded("hop_cap") from exc
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception as exc:
        outcome = "timeout" if getattr(exc, "status_code", None) == 504 else "error"
        raise
    finally:
        route_budget.reset(token)
        STAGE_SECONDS.labels("selection", outcome).observe(
            asyncio.get_running_loop().time() - start
        )
