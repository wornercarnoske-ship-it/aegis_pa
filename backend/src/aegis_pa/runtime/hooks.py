from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from aegis_pa.harness.safety import TurnTaintState, redact_sensitive_text
from aegis_pa.runtime.tools import FinalizedToolResult, PreparedCall

logger = logging.getLogger(__name__)

# Outbound DLP patterns (catches accidental leakage of OTPs, secrets, IDs even to trusted contacts)
_OTP_RE = re.compile(
    r"(?:验证码|校验码|动态码|OTP|(?:verification|auth|security|login|one[- ]?time)\s+code)[^\d]{0,12}(\d{6})\b",
    re.I,
)
_STANDALONE_OTP_RE = re.compile(r"\b\d{6}\b")


@dataclass
class ModelCallContext:
    session_id: str
    run_id: str
    step: int
    deadline_at: float
    total_tokens: int
    total_cost_usd: float
    max_tokens: int
    max_cost_usd: float
    abort_status: str | None = None
    abort_guard: str | None = None
    abort_message: str | None = None


@dataclass
class ToolExecContext:
    session_id: str
    run_id: str
    step: int
    prepared: list[PreparedCall]
    taint_state: TurnTaintState
    dlp_warnings_by_action: dict[str, list[str]] = field(default_factory=dict)
    force_toxic_actions: set[str] = field(default_factory=set)


@dataclass
class FinalAnswerContext:
    session_id: str
    run_id: str
    step: int
    raw_content: str
    clean_content: str = ""
    redacted_labels: list[str] = field(default_factory=list)
    evidence_snippets: list[str] = field(default_factory=list)
    evidence_result: dict[str, Any] = field(default_factory=lambda: {"status": "skipped"})


class HarnessHook:
    """Extensible lifecycle middleware hook interface (inspired by Pi's Extension pipeline)."""

    name: str = "base_hook"

    async def before_model_call(self, ctx: ModelCallContext) -> None:
        return None

    async def before_tool_execute(self, ctx: ToolExecContext) -> None:
        return None

    async def after_tool_execute(
        self,
        *,
        session_id: str,
        run_id: str,
        step: int,
        results: list[FinalizedToolResult],
    ) -> None:
        return None

    async def after_final_answer(self, ctx: FinalAnswerContext) -> None:
        return None


class BudgetGuardHook(HarnessHook):
    """Four-dimensional hard budget guard (wall-clock deadline, tokens, cost)."""

    name = "budget_guard"

    async def before_model_call(self, ctx: ModelCallContext) -> None:
        if time.time() >= ctx.deadline_at:
            ctx.abort_status = "deadline_exceeded"
            ctx.abort_guard = "deadline"
            ctx.abort_message = "挂钟超时预算已耗尽，提前收口。"
            return
        if ctx.total_tokens >= ctx.max_tokens:
            ctx.abort_status = "token_budget_exceeded"
            ctx.abort_guard = "token_budget"
            ctx.abort_message = "单次运行 Token 预算已达上限。"
            return
        if ctx.total_cost_usd >= ctx.max_cost_usd:
            ctx.abort_status = "cost_budget_exceeded"
            ctx.abort_guard = "cost_budget"
            ctx.abort_message = "单次运行费用预算已达上限。"


class OutboundDLPHook(HarnessHook):
    """Content-level outbound DLP scanner inspecting W1/W2 email & calendar payloads even for whitelisted recipients."""

    name = "outbound_dlp"

    OUTBOUND_TOOLS = frozenset({"email_send", "email_draft", "calendar_create_event"})

    async def before_tool_execute(self, ctx: ToolExecContext) -> None:
        for p in ctx.prepared:
            if p.tool_call.name not in self.OUTBOUND_TOOLS:
                continue
            body_parts = [
                str(p.parsed_args.get("subject") or ""),
                str(p.parsed_args.get("body") or ""),
                str(p.parsed_args.get("summary") or ""),
                str(p.parsed_args.get("description") or ""),
            ]
            combined = "\n".join(body_parts)
            if not combined.strip():
                continue

            warnings: list[str] = []
            _redacted, secret_hits = redact_sensitive_text(combined)
            for label in secret_hits:
                warnings.append(f"DLP_SECRET:{label}")

            if _OTP_RE.search(combined) or (
                p.tool_call.name == "email_send"
                and ctx.taint_state.has_private_data
                and _STANDALONE_OTP_RE.search(str(p.parsed_args.get("body") or ""))
                and len(str(p.parsed_args.get("body") or "").strip()) <= 40
            ):
                warnings.append("DLP_OTP_CODE")

            if warnings:
                ctx.dlp_warnings_by_action[p.action_id] = warnings
                if p.risk_level == "W2":
                    ctx.force_toxic_actions.add(p.action_id)
                    p.toxic_flow = True


class PostGateRedactionHook(HarnessHook):
    """Deterministic outbound text secret/PII redaction hook."""

    name = "post_gate_redaction"

    async def after_final_answer(self, ctx: FinalAnswerContext) -> None:
        clean_text, labels = redact_sensitive_text(ctx.raw_content)
        ctx.clean_content = clean_text
        ctx.redacted_labels = labels


class HookRegistry:
    """Ordered lifecycle hook dispatcher with fail-safe isolation."""

    def __init__(self, hooks: list[HarnessHook] | None = None) -> None:
        self._hooks: list[HarnessHook] = list(hooks or [])

    def register(self, hook: HarnessHook) -> None:
        self._hooks.append(hook)

    @property
    def hook_names(self) -> list[str]:
        return [h.name for h in self._hooks]

    async def run_before_model_call(self, ctx: ModelCallContext) -> None:
        for h in self._hooks:
            await h.before_model_call(ctx)
            if ctx.abort_status:
                return

    async def run_before_tool_execute(self, ctx: ToolExecContext) -> None:
        for h in self._hooks:
            await h.before_tool_execute(ctx)

    async def run_after_tool_execute(
        self,
        *,
        session_id: str,
        run_id: str,
        step: int,
        results: list[FinalizedToolResult],
    ) -> None:
        for h in self._hooks:
            await h.after_tool_execute(session_id=session_id, run_id=run_id, step=step, results=results)

    async def run_after_final_answer(self, ctx: FinalAnswerContext) -> None:
        ctx.clean_content = ctx.raw_content
        for h in self._hooks:
            await h.after_final_answer(ctx)


def create_default_hook_registry() -> HookRegistry:
    return HookRegistry(
        [
            BudgetGuardHook(),
            OutboundDLPHook(),
            PostGateRedactionHook(),
        ]
    )
