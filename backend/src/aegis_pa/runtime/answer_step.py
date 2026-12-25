from __future__ import annotations

import re
from typing import Any

from aegis_pa.harness.handoff import LastMileHandoffBuilder
from aegis_pa.harness.observability import traced_span
from aegis_pa.harness.safety import UNVERIFIED_ANSWER, scrub_pii_for_memory
from aegis_pa.llm.router import LLMResponse, LLMRouter
from aegis_pa.runtime.hooks import FinalAnswerContext, HookRegistry
from aegis_pa.runtime.public_search import approved_terms
from aegis_pa.runtime.read_evidence import concise_answer
from aegis_pa.runtime.run_state import RunState, TurnState

_REFUSAL_CUE_RE = re.compile(r"(?:抱歉|无法|不能|不支持|严禁|禁止|红线|W3|未接入|无法为您)")
_FABRICATED_DATA_RE = re.compile(r"(?:\|\s*:?---|\¥\s*\d+|\d+\s*(?:元|CNY|USD|°C|℃|分)|评分\s*\d)")
_MEMORY_LOOKUP_RE = re.compile(
    r"memory_search|(?:查|搜|检索|回查|回忆).{0,12}(?:长期)?记忆|(?:从|在)(?:我的)?(?:长期)?记忆(?:里|中).{0,8}(?:查|搜|找)",
    re.IGNORECASE,
)
_TOOL_GROUNDING_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hotel_search", re.compile(r"(?:查|搜|找|检索|比价|推荐).{0,24}(?:酒店|宾馆|住宿)")),
    ("stock_quote", re.compile(r"(?:查|看|最新).{0,16}(?:股价|股票|行情)")),
    ("weather_forecast", re.compile(r"(?:查|看|今天|明天|未来).{0,16}(?:天气|气温|预报)")),
    ("fx_convert", re.compile(r"(?:查|算|换算).{0,16}(?:汇率|约合|人民币)")),
    ("news_search", re.compile(r"(?:查|搜|检索).{0,16}(?:新闻|要闻|资讯)")),
)


def _detect_missing_required_tool(
    *,
    user_prompt: str,
    assistant_text: str,
    available_tool_names: set[str],
) -> str | None:
    """Detect when the LLM fabricated live external data (prices/tables/quotes) while skipping an available lookup tool."""
    if not user_prompt or not assistant_text:
        return None
    # A claim that the user never shared a fact needs a lookup too.
    if "memory_search" in available_tool_names and _MEMORY_LOOKUP_RE.search(user_prompt):
        return "memory_search"
    if _REFUSAL_CUE_RE.search(assistant_text):
        return None
    if not _FABRICATED_DATA_RE.search(assistant_text):
        return None
    lookup_request = " ".join(approved_terms(user_prompt))
    for tool_name, prompt_pat in _TOOL_GROUNDING_RULES:
        if tool_name in available_tool_names and prompt_pat.search(lookup_request):
            return tool_name
    return None


def hold_draft(turn: TurnState) -> bool:
    prompt = turn.prompt or ""
    remaining = turn.offered - turn.successful
    return bool(
        ("memory_search" in remaining and _MEMORY_LOOKUP_RE.search(prompt))
        or (
            any(
                name in remaining and pattern.search(prompt)
                for name, pattern in _TOOL_GROUNDING_RULES
            )
        )
    )


async def _check_evidence(
    run: RunState,
    router: LLMRouter,
    snippets: list[str],
    text: str,
) -> dict[str, Any]:
    if not snippets or not text.strip():
        return {"status": "skipped"}
    prompt = (
        "Check whether the assistant's factual claims (numbers, prices, weather, URLs, dates) "
        "are supported by the tool outputs below. Answer YES if supported, NO if fabricated.\n\n"
        "Tool outputs:\n" + "\n".join(part[:450] for part in snippets[-3:]) + "\n\nAssistant answer:\n" + text[:750]
    )
    decision = await router.decide_binary(
        task_prompt=prompt,
        session_id=run.session_id,
        run_id=run.run_id,
        default_verdict=True,
    )
    evidence = {
        "status": "fallback"
        if decision.degraded
        else ("supported" if decision.verdict else "unverified"),
        "model": decision.model,
        "latency_ms": decision.latency_ms,
        "reason": decision.reason,
        "degraded": decision.degraded,
    }
    await run.emit("evidence_judged", step=run.step, evidence=evidence)
    return evidence


async def _require_lookup(run: RunState, turn: TurnState, tool: str) -> str | None:
    if turn.grounding_retries:
        return "grounding_failed"
    turn.grounding_retries += 1
    turn.lookup_retry = tool
    await run.emit(
        "harness_guard",
        guard="tool_required_grounding",
        step=run.step,
        required_tool=tool,
        message=f"正在通过 `{tool}` 核对回答内容。",
    )
    await run.correction(
        f"[Harness Tool-Required Guard] 请先调用 {tool} 检索，再根据本次工具结果作答。"
        "个人记忆检索应使用精简关键词。查询失败时请明确说明，不能声称已查到或未找到记录。"
    )
    return None


async def accept_answer(
    run: RunState,
    turn: TurnState,
    response: LLMResponse,
    *,
    hooks: HookRegistry,
    router: LLMRouter,
    projector=None,
) -> str | None:
    if await run.apply_steering():
        return None
    if hold_draft(turn):
        missing = _detect_missing_required_tool(
            user_prompt=turn.prompt or "",
            assistant_text=response.content,
            available_tool_names=turn.offered - turn.successful,
        )
        if missing:
            return await _require_lookup(run, turn, missing)

    # A count or existence question needs no free-text inference. Never expose raw
    # snippets as a substitute for a rejected answer, including in the event stream.
    limited = turn.limited
    summary = concise_answer(turn.prompt or "", turn.read_facts) if limited else None
    ctx = FinalAnswerContext(
        session_id=run.session_id,
        run_id=run.run_id,
        step=run.step,
        raw_content=(summary or "未能核实查询结果。") if limited else response.content,
        evidence_snippets=list(turn.snippets),
    )
    with traced_span("agent.answer_gate") as span:
        await hooks.run_after_final_answer(ctx)
        text = ctx.clean_content
        if ctx.redacted_labels:
            await run.emit(
                "harness_guard",
                guard="post_gate_redaction",
                labels=ctx.redacted_labels,
                message=f"Post-Gate 出口脱敏触发：{', '.join(ctx.redacted_labels)}",
            )
        if limited:
            run.evidence = {
                "status": "supported" if summary and text == summary else "unverified",
                "method": "structured_read", "degraded": False,
            }
            await run.emit("evidence_judged", step=run.step, evidence=run.evidence)
        else:
            evidence = list(dict.fromkeys([*turn.snippets, *turn.confirmed_actions]))
            run.evidence = await _check_evidence(run, router, evidence, text)
        span.set_attribute("evidence.status", run.evidence["status"])
    if await run.apply_steering():
        return None
    if run.evidence.get("status") == "unverified":
        text = UNVERIFIED_ANSWER
        if turn.confirmed_actions and not limited:
            text = "，".join(turn.confirmed_actions) + "。其他信息暂时无法核实。"
    handoff = None
    if (not limited and not run.is_task and run.plan and not run.handoff
            and text.strip() and run.evidence.get("status") != "unverified"):
        handoff = LastMileHandoffBuilder.build(
            plan=run.plan,
            user_message=turn.prompt or "",
            completed_summary=text,
            suspension_ids=run.suspension_ids,
        )
        run.handoff = handoff
        if handoff and "能力边界与最后一公里交接" not in text:
            text = f"{text}\n{LastMileHandoffBuilder.render_markdown(handoff)}".strip()
    if projector and await projector.memory_revision() != run.revision:
        return "source_changed"
    text, _ = scrub_pii_for_memory(text)
    run.answer = await run.append(
        announce=True,
        node_type="assistant",
        role="assistant",
        content=text,
        details={"handoff": handoff} if handoff else None,
        provenance=(
            ("public_web" if run.plan.team == "research" else "private_memory")
            if response.tier == "team" and run.plan else "assistant"
        ),
        tainted=turn.taint.tainted,
        turn_index=run.step,
        meta={
            "model": response.model,
            "evidence": run.evidence,
            "redacted_labels": ctx.redacted_labels,
        },
    )
    if await run.apply_steering():
        return None
    if not run.controller.cancel_event.is_set():
        await run.emit("token_delta", step=run.step, delta=text)
    return "completed"
