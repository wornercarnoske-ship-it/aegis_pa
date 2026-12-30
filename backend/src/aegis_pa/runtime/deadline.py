from __future__ import annotations

import asyncio
import math
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import httpx

DEADLINE_HEADER = "X-Halliday-Deadline-Ms"
OUTCOME_HEADER = "X-Halliday-Deadline-Outcome"
EGRESS_RESERVE_MS = 200
# 将预留中的 50 ms 留给下游回传超时原因，其余留给本地收口。
RESPONSE_GRACE_MS = 50
Outcome = Literal["caller_exhausted", "hop_cap", "upstream_slow"]
OUTCOMES = {"caller_exhausted", "hop_cap", "upstream_slow"}


class DeadlineExceeded(TimeoutError):
    def __init__(self, outcome: Outcome):
        self.outcome = outcome
        super().__init__(outcome)
        if (state := request_state.get()) is not None:
            state["downstream_outcome"] = outcome


class ResponseHeaderTimeout(DeadlineExceeded):
    """A streaming request exhausted its read cap before receiving a response."""


@dataclass(frozen=True, slots=True)
class Deadline:
    """One wall-clock expiry for transport, one monotonic cutoff within this process."""

    expires_at: float
    cutoff: float
    capped_locally: bool = False

    @classmethod
    def start(cls, ms: int) -> Deadline:
        seconds = max(ms, 0) / 1000
        candidate = cls(time.time() + seconds, asyncio.get_running_loop().time() + seconds)
        parent = current_deadline.get()
        return parent if parent and parent.cutoff <= candidate.cutoff else candidate

    @classmethod
    def restore(cls, expires_at: float, ceiling_ms: int | None = None) -> Deadline:
        remaining = expires_at - time.time()
        if ceiling_ms is not None:
            remaining = min(remaining, ceiling_ms / 1000)
        cutoff = asyncio.get_running_loop().time() + max(0, remaining)
        return cls(min(expires_at, time.time() + max(0, remaining)), cutoff)

    def capped(self, ms: int) -> Deadline:
        other = self.start(ms)
        if other.cutoff >= self.cutoff:
            return self
        return Deadline(other.expires_at, other.cutoff, True)

    @property
    def remaining_ms(self) -> int:
        return max(0, math.ceil((self.cutoff - asyncio.get_running_loop().time()) * 1000))

    @property
    def timestamp(self) -> datetime:
        return datetime.fromtimestamp(self.expires_at, tz=UTC)

    def timeout(self) -> asyncio.Timeout:
        return asyncio.timeout_at(self.cutoff)

    @property
    def outcome(self) -> Outcome:
        return "hop_cap" if self.capped_locally else "caller_exhausted"

    def outgoing_headers(self, minimum_ms: int = 1) -> dict[str, str]:
        remaining = self.remaining_ms - EGRESS_RESERVE_MS
        if remaining < max(1, minimum_ms):
            raise DeadlineExceeded(self.outcome)
        return {DEADLINE_HEADER: str(remaining)}


request_state: ContextVar[dict | None] = ContextVar("pa_deadline_state", default=None)
current_deadline: ContextVar[Deadline | None] = ContextVar("pa_deadline", default=None)


@contextmanager
def deadline_scope(clock: Deadline | None, state=None):
    state_token = request_state.set(state if state is not None or clock is None else request_state.get())
    token = current_deadline.set(clock)
    try:
        yield
    finally:
        current_deadline.reset(token)
        request_state.reset(state_token)


async def _before_send(request: httpx.Request):
    if clock := current_deadline.get():
        headers = clock.outgoing_headers()
        request.headers.update(headers)
        seconds = (int(headers[DEADLINE_HEADER]) + RESPONSE_GRACE_MS) / 1000
        limits = request.extensions.get("timeout", {})
        request.extensions["hop_caps"] = {k for k, v in limits.items() if v is not None and v < seconds}
        request.extensions["timeout"] = {
            k: min(seconds, v) if v is not None else seconds for k, v in limits.items()
        }


class _TimedStream(httpx.AsyncByteStream):
    def __init__(self, source, clock: Deadline, capped: bool):
        self.source, self.clock, self.capped = source, clock, capped

    async def __aiter__(self):
        iterator = self.source.__aiter__()
        while True:
            try:
                async with asyncio.timeout_at(self.clock.cutoff - (EGRESS_RESERVE_MS - RESPONSE_GRACE_MS) / 1000):
                    chunk = await anext(iterator)
            except StopAsyncIteration:
                return
            except DeadlineExceeded:
                raise
            except httpx.TimeoutException as exc:
                raise DeadlineExceeded("hop_cap" if self.capped else "upstream_slow") from exc
            except TimeoutError as exc:
                raise DeadlineExceeded("upstream_slow") from exc
            yield chunk

    async def aclose(self):
        await self.source.aclose()


class DeadlineClient(httpx.AsyncClient):
    """发出每一跳前重算预算，包含重定向、连接池排队及重试消耗。"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.event_hooks["request"].append(_before_send)

    async def send(self, request, **kwargs):
        clock = current_deadline.get()
        if not clock:
            return await super().send(request, **kwargs)
        clock.outgoing_headers()
        try:
            async with asyncio.timeout_at(clock.cutoff - (EGRESS_RESERVE_MS - RESPONSE_GRACE_MS) / 1000):
                response = await super().send(request, **kwargs)
        except DeadlineExceeded:
            raise
        except TimeoutError as exc:
            raise DeadlineExceeded("upstream_slow") from exc
        except httpx.TimeoutException as exc:
            stage = type(exc).__name__.removesuffix("Timeout").lower()
            outcome = "hop_cap" if stage in request.extensions.get("hop_caps", set()) else "upstream_slow"
            if (isinstance(exc, httpx.ReadTimeout) and kwargs.get("stream")
                    and outcome == "hop_cap" and clock.remaining_ms):
                raise ResponseHeaderTimeout(outcome) from exc
            raise DeadlineExceeded(clock.outcome if not clock.remaining_ms else outcome) from exc
        outcome = response.headers.get(OUTCOME_HEADER)
        if response.status_code in (408, 504) or outcome in OUTCOMES:
            await response.aclose()
            raise DeadlineExceeded(outcome if outcome in OUTCOMES else "upstream_slow")
        if kwargs.get("stream") and not response.is_stream_consumed:
            response.stream = _TimedStream(response.stream, clock, "read" in request.extensions.get("hop_caps", ()))
        return response
