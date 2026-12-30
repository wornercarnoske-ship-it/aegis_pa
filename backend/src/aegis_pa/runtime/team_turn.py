from __future__ import annotations

from aegis_pa.llm.router import LLMResponse, LLMUsage
from aegis_pa.memory.contracts import PersonalRequest
from aegis_pa.memory.team import answer_team
from aegis_pa.memory.team_plan import eligible
from aegis_pa.runtime.agent_pool import until_cancelled
from aegis_pa.runtime.run_state import RunState, TurnState, usage_dict


async def team_response(journal, run: RunState, turn: TurnState) -> LLMResponse:
    """Execute a server-selected read plan inside the ordinary run lifecycle."""
    if journal is None or not run.plan or not turn.prompt or eligible(turn.prompt) != run.plan.team:
        raise ValueError("No eligible team request")
    if turn.public.voice and run.plan.team == "research":
        # The team planner extracts quoted titles independently of the ordinary tool loop.
        from aegis_pa.intent.privacy import is_public_question

        if not is_public_question(turn.prompt):
            return LLMResponse(content="请单独列出需要公开调研的对象。", finish_reason="stop")
    await run.emit("team_started", scenario=run.plan.team)
    outcome = await until_cancelled(
        answer_team(
            journal,
            PersonalRequest(
                query=turn.prompt, mode="team", context="session:" + run.session_id,
                reference_time=run.plan.reference_time, timezone=run.plan.request_timezone,
            ),
            deadline=run.clock,
        ),
        run.controller.cancel_event.wait(),
    )
    if outcome is None or run.controller.cancel_event.is_set():
        return LLMResponse(finish_reason="cancelled")
    usage = LLMUsage(**outcome.get("usage", {}))
    for field in ("prompt_tokens", "completion_tokens", "cached_tokens", "cost_usd"):
        setattr(run.usage, field, getattr(run.usage, field) + getattr(usage, field))
    await run.emit(
        "team_finished",
        scenario=run.plan.team,
        outcome=outcome["status"],
        calls=outcome.get("data", {}).get("calls", 0),
        **usage_dict(usage),
    )
    if run.plan.team != "research":
        turn.taint.record_source("private_memory")
    turn.taint.record_source("public_web" if run.plan.team == "research" else "untrusted_email")
    return LLMResponse(
        content=outcome["answer"],
        finish_reason="stop",
        model=outcome.get("model", "extracts"),
        tier="team",
        usage=usage,
    )
