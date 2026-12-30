"""Public, bounded question-answering capabilities for Aegis Assistant."""

from contextlib import contextmanager

from .config import connector_settings
from .language import to_supported_language
from .service import model_gateway as gateway
from .service import stream_events


@contextmanager
def qa_scope(*, llm_router, turn_id: str, redis_cp=None, on_partial=None, timeout_ms=None):
    """Bind a request to Aegis without creating a second model or Redis client."""
    turn = gateway.TurnBindings(llm_router, redis_cp, turn_id, on_partial)
    token = gateway.bindings.set(turn)
    stream = stream_events._channel_var.set(stream_events.StreamChannel() if on_partial else None)
    flow = gateway._flow_var.set(None)
    try:
        with connector_settings(getattr(llm_router, "settings", None)), gateway.request_budget(timeout_ms):
            yield turn
    finally:
        gateway._flow_var.reset(flow)
        stream_events._channel_var.reset(stream)
        gateway.bindings.reset(token)


def _history(turns):
    """Only explicitly public callers may supply unlabelled QA pairs.

    Never give private evidence or a task transcript to public prompt steps.
    """
    from aegis_pa.intent import is_public_question

    result = []
    for turn in turns or ():
        if (not turn.get("public", True) or turn.get("expired") or turn.get("private") or turn.get("private_derived") or turn.get("tainted")
                or turn.get("provenance", "owner_direct") not in {"owner_direct", "public", "qa"}
                or turn.get("visibility", "public") != "public"):
            continue
        question = turn.get("question", "")
        if not is_public_question(question) or (turn.get("answer") and not is_public_question(turn["answer"])):
            continue
        result.append({
            "question": question[:2000],
            "answer": str(turn.get("answer") or "")[:5000] if not turn.get("interrupted") else "",
            **({"interrupted": True} if turn.get("interrupted") else {}),
        })
    return result[-5:]


def _context(user_id):
    turn = gateway.bindings.get()
    if not turn:
        raise RuntimeError("Missing Aegis QA scope")
    return gateway.ModelCallContext(
        app_name="assistant", user_id=user_id or "", session_id=turn.turn_id,
        trace_id=turn.turn_id, recipe_run_id=turn.turn_id,
    )


async def select_route(query: str, history=None, out_language="zh-CN", user_id=None, *, allow_direct=True, assistant=None):
    from .orchestrator import pipeline

    gateway.remaining_budget_ms()
    return await pipeline.select_route(
        query, _history(history), to_supported_language(out_language)[0], _context(user_id),
        allow_direct=allow_direct, assistant=assistant,
    )


async def run(query: str, history=None, out_language="zh-CN", response_mode="summary", user_id=None,
              longitude=None, latitude=None, timezone=None, decision=None, **kwargs) -> dict:
    """Run one public capability in process. Private and write requests stay in Aegis."""
    from .orchestrator import pipeline

    if decision is None:
        decision = await select_route(query, history, out_language, user_id)
    gateway.remaining_budget_ms()
    return await pipeline.run(
        query=query, history=_history(history), out_language=to_supported_language(out_language)[0],
        response_mode=response_mode, user_id=user_id, model_context=_context(user_id),
        longitude=longitude, latitude=latitude, timezone=timezone, decision=decision, **kwargs,
    )


async def open_qa(*, redis_cp=None):
    from .capabilities.websearch.perplexity.usage import open_usage_writer

    from .service.redis_client import lifespan_redis

    lifespan_redis.set(redis_cp)
    await open_usage_writer()


async def close_qa():
    from .capabilities.common.language import close_answer_language_observer
    from .capabilities.websearch.http_client import close_clients
    from .capabilities.websearch.perplexity.usage import close_usage_writer

    from .service.redis_client import lifespan_redis

    await close_usage_writer()
    lifespan_redis.set(None)
    await close_clients()
    close_answer_language_observer()
