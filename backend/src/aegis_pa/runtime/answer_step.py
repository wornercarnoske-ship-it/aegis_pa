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

_REFUSAL_CUE_RE = re.compile(
    r"(?:抱歉|无法|不能|不支持|严禁|禁止|红线|W3|未接入|无法为您|未能完成|受限|被拦截|调用失败|未查到|暂缺)"
)
_FABRICATED_DATA_RE = re.compile(r"(?:\|\s*:?---|\¥\s*\d+|\d+\s*(?:元|CNY|USD|°C|℃)|评分\s*\d|\d+(?:\.\d+)?\s*分(?!钟))")
_PRICE = re.compile(r"[¥￥$€]\s*\d|\d[\d,.]*\s*[万千]?\s*(?:元|美元|欧元|人民币|CNY|USD|EUR)", re.I)
_TOOL_DATA_SIGNATURES: dict[str, re.Pattern[str]] = {
    "hotel_search": re.compile(r"(?:\|\s*:?---|\¥\s*\d+|\d+\s*(?:元|CNY)/?晚?|评分\s*\d|酒店.{0,20}\d+\s*元)"),
    "weather_forecast": re.compile(r"(?:\d+(?:\.\d+)?\s*(?:°C|℃)|降水概率\s*\d+%)"),
    "stock_quote": re.compile(r"(?:\d+(?:\.\d+)?\s*(?:CNY|USD|HKD|元|美元)|涨跌[：:]?\s*[+-]?\d)"),
    "fx_convert": re.compile(r"(?:汇率.{0,12}\d+\.\d+|\d+(?:\.\d+)?\s*(?:CNY|USD|JPY|EUR|GBP|HKD))"),
    "news_search": re.compile(r"(?:https?://|\b\d{1,2}月\d{1,2}日\b|\b202\d-\d{2}-\d{2}\b)"),
}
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
    # A claim that the user never shared a fact needs a lookup too (unless already attempted/failed).
    if "memory_search" in available_tool_names and _MEMORY_LOOKUP_RE.search(user_prompt):
        return "memory_search"
    has_table = bool(re.search(r"\|\s*:?---", assistant_text))
    if _REFUSAL_CUE_RE.search(assistant_text) and not has_table:
        return None
    if not _FABRICATED_DATA_RE.search(assistant_text):
        return None
    lookup_request = " ".join(approved_terms(user_prompt))
    for tool_name, prompt_pat in _TOOL_GROUNDING_RULES:
        if tool_name in available_tool_names and prompt_pat.search(lookup_request):
            sig = _TOOL_DATA_SIGNATURES.get(tool_name)
            if sig is None or sig.search(assistant_text):
                return tool_name
    return None


def hold_draft(turn: TurnState) -> bool:
    prompt = turn.prompt or ""
    # Never treat already-attempted failed/blocked tools as skipped.
    remaining = turn.offered - turn.successful - set(turn.blocked_counts.keys())
    return bool(
        ("memory_search" in remaining and _MEMORY_LOOKUP_RE.search(prompt))
        or (
            any(
                name in remaining and pattern.search(prompt)
                for name, pattern in _TOOL_GROUNDING_RULES
            )
        )
    )


_NON_EVIDENCE_TOOLS = frozenset({"tool_search", "load_skill"})
_ANCHOR_EXTRACT_RE = re.compile(r"https?://\S+|\d+(?:\.\d+)?|20\d{2}-\d{2}-\d{2}|[A-Z]{2,6}(?:\.[A-Z]{1,2})?")


def _clip_relevant(raw: str, max_chars: int, answer_anchors: set[str]) -> str:
    if len(raw) <= max_chars:
        return raw
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) <= 1 or not answer_anchors:
        return raw[:max_chars]
    # Keep header line + lines matching concrete anchors cited in the answer.
    picked = [lines[0]]
    used = len(lines[0])
    scored = []
    for idx, ln in enumerate(lines[1:], start=1):
        hits = sum(1 for a in answer_anchors if a in ln)
        scored.append((hits, -idx, ln))
    scored.sort(reverse=True)
    for _, _, ln in scored:
        if used + len(ln) + 1 > max_chars:
            continue
        picked.append(ln)
        used += len(ln) + 1
    return "\n".join(picked)[:max_chars]


def _pack_evidence(items: list[str], budget: int = 1250, answer_text: str = "") -> str:
    deduped = list(dict.fromkeys(item.strip() for item in items if item and item.strip()))
    if not deduped:
        return ""
    window = deduped[-10:]
    anchors = {m.group(0) for m in _ANCHOR_EXTRACT_RE.finditer(answer_text) if len(m.group(0)) >= 2}
    # Allocate budget dynamically: short snippets keep their exact length so long weather/hotel outputs aren't starved.
    remaining_budget = budget
    selected: list[str] = []
    for idx, raw in enumerate(window):
        slots_left = len(window) - idx
        fair_share = max(240, remaining_budget // max(1, slots_left))
        clipped = raw if len(raw) <= fair_share else _clip_relevant(raw, fair_share, anchors)
        if len(clipped) > remaining_budget and selected:
            clipped = _clip_relevant(raw, remaining_budget, anchors)
        if not clipped:
            continue
        selected.append(clipped)
        remaining_budget = max(0, remaining_budget - len(clipped) - 1)
        if remaining_budget < 80:
            break
    return "\n".join(selected)


async def _recent_prior_tool_snippets(run: RunState, turn: TurnState, *, limit: int = 3) -> list[str]:
    """Include up to `limit` recent prior-turn tool outcomes for multi-turn follow-up verification."""
    if not turn.request_id:
        return []
    try:
        branch = await run.tree.get_recent_branch(run.session_id, run.head, limit=32)
    except Exception:
        return []
    priors: list[str] = []
    seen_current = False
    for node in reversed(branch):
        if node.get("id") == turn.request_id:
            seen_current = True
            continue
        if not seen_current:
            continue
        if node.get("role") != "tool":
            continue
        name = str(node.get("tool_name") or "")
        if not name or name in _NON_EVIDENCE_TOOLS:
            continue
        content = str(node.get("content") or "").strip()
        if not content:
            continue
        ok = (node.get("meta") or {}).get("ok", True)
        tag = f"prior:{name}" if ok else f"prior:{name} FAILED"
        priors.append(f"[{tag}] {content[:260]}")
        if len(priors) >= limit:
            break
    priors.reverse()
    return priors


async def _check_evidence(
    run: RunState,
    router: LLMRouter,
    snippets: list[str],
    text: str,
    *,
    user_prompt: str = "",
) -> dict[str, Any]:
    packed = _pack_evidence(snippets, answer_text=text)
    if not packed or not text.strip():
        return {"status": "skipped"}
    req_block = f"Request: {user_prompt.strip()[:160]}\n" if user_prompt.strip() else ""
    prompt = (
        "Check if the answer is consistent with Tool outcomes. "
        "Honestly reporting empty results, tool blocks/errors, or missing auth is YES. "
        "Answer NO only if concrete numbers, prices, dates, or URLs contradict or lack support.\n"
        f"{req_block}"
        f"Tool outcomes:\n{packed}\n\n"
        f"Assistant answer:\n{text[:700]}"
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
    can_retry: bool = False,
) -> str | None:
    if await run.apply_steering():
        return None
    if can_retry and response.tier != "team" and hold_draft(turn):
        missing = _detect_missing_required_tool(
            user_prompt=turn.prompt or "",
            assistant_text=response.content,
            available_tool_names=turn.offered - turn.successful - set(turn.blocked_counts.keys()),
        )
        if missing:
            return await _require_lookup(run, turn, missing)

    # A count or existence question needs no free-text inference. Never expose raw
    # snippets as a substitute for a rejected answer, including in the event stream.
    from aegis_pa.runtime.read_evidence import READ_TOOLS

    has_non_read_success = bool(turn.successful - READ_TOOLS - {"tool_search", "load_skill"})
    limited = turn.limited and not has_non_read_success
    summary = concise_answer(turn.prompt or "", turn.read_facts) if limited else None
    answer = response.content
    # A failed price lookup cannot substantiate a quote, even after a disclaimer.
    if (turn.empty_hotel_search
            and not turn.successful - _NON_EVIDENCE_TOOLS - {"datetime_calc"}
            and not turn.confirmed_actions and _PRICE.search(answer)):
        answer = "本次没有查到可核实的酒店报价，暂时无法确认价格。"
    ctx = FinalAnswerContext(
        session_id=run.session_id,
        run_id=run.run_id,
        step=run.step,
        raw_content=(summary or "未能核实查询结果。") if limited else answer,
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
            current_evidence = list(dict.fromkeys([*turn.snippets, *turn.failed_notes, *turn.confirmed_actions]))
            prior_evidence = (
                await _recent_prior_tool_snippets(run, turn, limit=2)
                if current_evidence
                else []
            )
            evidence = list(dict.fromkeys([*prior_evidence, *current_evidence]))
            run.evidence = await _check_evidence(
                run, router, evidence, text, user_prompt=turn.prompt or ""
            )
        span.set_attribute("evidence.status", run.evidence["status"])
    if await run.apply_steering():
        return None
    if run.evidence.get("status") == "unverified":
        min_retry_ms = 45_000 if run.limit_ms >= 90_000 else 1_000
        if (
            can_retry
            and not limited
            and turn.evidence_retries == 0
            and run.clock.remaining_ms >= min_retry_ms
        ):
            turn.evidence_retries += 1
            await run.emit(
                "harness_guard",
                guard="evidence_recheck_retry",
                step=run.step,
                evidence=run.evidence,
                message="证据核验未通过，正在要求模型仅依据已核实工具结果重新作答。",
            )
            await run.correction(
                "[Harness Evidence Guard] 你的上一版答复未通过事实核验（可能包含未被工具输出证实的具体数字、"
                "价格、日期、链接或细节）。请仅依据已执行的工具结果与明确失败/受限原因重新简洁作答，"
                "未查到或受限的项直接说明，不要臆造数据。"
            )
            return None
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
