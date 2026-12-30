"""Bridge the QA prompt steps to the same quota, usage ledger and deadline as the PA runtime."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from types import SimpleNamespace

import httpx

from aegis_pa.qa.config import settings
from aegis_pa.runtime.deadline import current_deadline

_flow_var: ContextVar[str | None] = ContextVar("qa_flow", default=None)
_limit: ContextVar[float | None] = ContextVar("qa_limit", default=None)


@dataclass
class TurnBindings:
    llm_router: object
    redis_cp: object
    turn_id: str
    on_partial: Callable | None = None
    tokens: int = 0
    estimated: bool = False
    model_override: str | None = None
    reserved: bool = False
    interactive: bool = True


bindings: ContextVar[TurnBindings | None] = ContextVar("qa_bindings", default=None)


def set_flow(intent: str) -> None:
    _flow_var.set(intent)


@contextmanager
def request_budget(total_timeout_ms: int | None):
    ms = total_timeout_ms
    if ms is None:
        ms = int(settings.MODEL_GATEWAY_TOTAL_TIMEOUT_SECONDS * 1000)
    limit = min(time.monotonic() + ms / 1000, _limit.get() or float("inf"))
    token = _limit.set(limit)
    try:
        yield limit
    finally:
        _limit.reset(token)


def remaining_budget_ms() -> int:
    remaining = 600_000
    if (limit := _limit.get()) is not None:
        remaining = int((limit - time.monotonic()) * 1000)
    if (parent := current_deadline.get()) is not None:
        remaining = min(remaining, parent.remaining_ms)
    if remaining < 1:
        raise request_timeout_error()
    return remaining


class ModelServiceError(RuntimeError):
    def __init__(self, status_code: int, error_type: str, code: str, message: str,
                 *, deadline_outcome: str = "upstream_slow"):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.code = code
        self.deadline_outcome = deadline_outcome


class ModelContentError(RuntimeError):
    """The provider completed a request but the content cannot be used."""


def request_timeout_error() -> ModelServiceError:
    return ModelServiceError(504, "request_timeout", "MODEL_TOTAL_TIMEOUT", "request budget exhausted",
                             deadline_outcome="caller_exhausted")


@dataclass(frozen=True)
class ModelCallContext:
    app_name: str = ""
    user_id: str = ""
    session_id: str = ""
    trace_id: str = ""
    recipe_run_id: str = ""
    recipe_filename: str = ""
    log_stage: str = ""
    pre_request_id: str = ""
    recipe_total_timeout_ms: int | None = None


def completion_kwargs(messages: list[dict], *, scene: str, out_language: str,
                      context: ModelCallContext | None = None) -> dict:
    """These tags stay in process. No identity or private headers go to external models."""
    context = context or ModelCallContext()
    remaining = min(remaining_budget_ms(), context.recipe_total_timeout_ms or 600_000)
    return {
        "messages": messages,
        "extra_headers": {
            "X-Halliday-Scene": scene,
            "X-Halliday-Out-Language": out_language,
            "X-Halliday-Deadline-Ms": str(remaining),
            "X-Halliday-Recipe-Run-Id": context.recipe_run_id,
            "X-Halliday-User-Id": context.user_id,
            "X-Halliday-Session-Id": context.session_id,
            "X-Trace-Id": context.trace_id,
        },
    }


_FAST_SCENES = frozenset({
    "router_system", "clarification_review_system", "timeweather.params",
    "websearch.params", "knowledge_topic_system", "chat.lookup",
})


async def _invoke(kwargs, on_token=None) -> str:
    turn = bindings.get()
    if turn is None:
        raise RuntimeError("QA model calls must be bound to an Aegis turn")
    headers = kwargs["extra_headers"]
    scene = headers["X-Halliday-Scene"]
    cap = int(headers["X-Halliday-Deadline-Ms"])
    fast = scene in _FAST_SCENES
    try:
        async with asyncio.timeout(min(cap, remaining_budget_ms()) / 1000):
            result = await turn.llm_router.stream_chat(
                messages=kwargs["messages"],
                session_id=turn.turn_id,
                run_id=turn.turn_id,
                tier="fast" if fast else "main",
                allow_main_fallback=fast,
                **({"model_override": turn.model_override} if turn.model_override and not fast else {}),
                temperature=0.0,
                max_tokens=512 if scene == "router_system" else 2048,
                json_mode=kwargs.get("response_format", {}).get("type") == "json_object",
                on_token=on_token,
            )
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise ModelServiceError(504, "request_timeout", "QA_MODEL_TIMEOUT", "QA model deadline",
                                deadline_outcome=getattr(exc, "outcome", "upstream_slow")) from None
    except (RuntimeError, httpx.HTTPError):
        raise ModelServiceError(502, "upstream_error", "QA_MODEL_UNAVAILABLE", "QA model unavailable") from None
    turn.tokens += result.usage.prompt_tokens + result.usage.completion_tokens
    turn.estimated |= result.prompt_estimated
    if not result.content.strip():
        raise ModelContentError("QA model returned empty content")
    return result.content


async def acompletion(**kwargs):
    content = await _invoke(kwargs)
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


async def astream_completion(**kwargs) -> AsyncIterator[str]:
    """Expose accumulated answer snapshots and cancel generation when the reader disconnects."""
    queue = asyncio.Queue(maxsize=32)

    async def receive(delta):
        if delta:
            await queue.put(delta)

    async def generate():
        try:
            return await _invoke(kwargs, receive)
        finally:
            if not asyncio.current_task().cancelling():
                await queue.put(None)

    task = asyncio.create_task(generate())
    text = ""
    try:
        while (delta := await queue.get()) is not None:
            text += delta
            yield text
        complete = await task
        if complete != text:
            yield complete
    finally:
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
