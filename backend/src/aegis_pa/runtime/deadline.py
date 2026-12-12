from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True, slots=True)
class Deadline:
    """One wall-clock expiry for transport, one monotonic cutoff within this process."""

    expires_at: float
    cutoff: float

    @classmethod
    def start(cls, ms: int) -> Deadline:
        seconds = max(ms, 0) / 1000
        return cls(time.time() + seconds, asyncio.get_running_loop().time() + seconds)

    @classmethod
    def restore(cls, expires_at: float, ceiling_ms: int | None = None) -> Deadline:
        remaining = expires_at - time.time()
        if ceiling_ms is not None:
            remaining = min(remaining, ceiling_ms / 1000)
        return cls(expires_at, asyncio.get_running_loop().time() + max(0, remaining))

    def capped(self, ms: int) -> Deadline:
        other = self.start(ms)
        return Deadline(min(self.expires_at, other.expires_at), min(self.cutoff, other.cutoff))

    @property
    def remaining_ms(self) -> int:
        return max(0, math.ceil((self.cutoff - asyncio.get_running_loop().time()) * 1000))

    @property
    def timestamp(self) -> datetime:
        return datetime.fromtimestamp(self.expires_at, tz=UTC)

    def timeout(self) -> asyncio.Timeout:
        return asyncio.timeout_at(self.cutoff)
