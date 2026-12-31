from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from aegis_pa.harness.facts import preview
from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.harness.observability import traced_span
from aegis_pa.harness.safety import compute_action_id, probe_injection_signals
from aegis_pa.infra.queue_backend import require_delivery
from aegis_pa.llm.router import LLMResponse
from aegis_pa.runtime.approval_dialog import guard_requests
from aegis_pa.runtime.hooks import HookRegistry, ToolExecContext
from aegis_pa.runtime.public_review import search_records, verified_travel_brief
from aegis_pa.runtime.public_search import SEARCH_TOOLS, public_scope
from aegis_pa.runtime.read_evidence import READ_TOOLS, limited_request
from aegis_pa.runtime.receipt_evidence import receipt_line
from aegis_pa.runtime.resident_actions import permitted_tools
from aegis_pa.runtime.run_state import RunState, TurnState
from aegis_pa.runtime.session_tree import SteeringPending
from aegis_pa.runtime.tools import FinalizedToolResult, PreparedCall, ToolRegistry

IDEMPOTENT_READ_TOOLS = READ_TOOLS | frozenset({
    "datetime_calc",
    "weather_forecast",
    "hotel_search",
    "stock_quote",
    "fx_convert",
    "web_search",
    "news_search",
    "web_fetch_page",
    "perplexity_research",
    "kb_search",
    "history_search",
    "history_read",
    "memory_search",
    "memory_read_topic",
    "tool_search",
})


def _cover_forecast_date(prompt: str, args: dict[str, Any]) -> None:
    """Open-Meteo counts today as day one, including for a single-day request."""
    # Mirror the connector's default and bounds before checking the requested date.
    try:
        days = max(1, min(16, int(args.get("days") or 3)))
    except (TypeError, ValueError, OverflowError):
        # Let the connector surface bad input as a recoverable tool error.
        return
    if "days" in args:
        args["days"] = days
    for word, minimum in (("大后天", 4), ("后天", 3), ("明天", 2), ("明日", 2), ("tomorrow", 2)):
        if days < minimum and word in prompt.lower():
            args["days"] = minimum
            return


def _read_key(call: PreparedCall) -> tuple[str, str] | None:
    name = call.tool_call.name
    if (call.blocked_reason or call.needs_approval or not call.spec or call.risk_level != "R0"
            or call.spec.risk_level != "R0" or name not in IDEMPOTENT_READ_TOOLS):
        return None
    args = dict(call.parsed_args)
    if name.startswith("calendar_"):
        args.setdefault("calendar_scope", "visible")
    if name == "calendar_check_conflicts":
        for key in ("start_time", "end_time"):
            try:
                instant = datetime.fromisoformat(args[key])
            except (KeyError, ValueError, TypeError):
                return None
            if instant.tzinfo:
                args[key] = instant.astimezone(UTC).isoformat()
    return name, json.dumps(args, sort_keys=True, ensure_ascii=False)


def _preference_receipt(result: FinalizedToolResult, turn: TurnState) -> str:
    """Return a receipt only for the current owner's completed profile write."""
    data = result.details
    if (
        not result.ok or result.tool_name != "memory_remember" or result.risk_level != "W1"
        or result.provenance != "private_memory" or data.get("card_type") != "memory_write"
        or data.get("status") not in ("active", "candidate")
        or not turn.request_id or data.get("source_node") != turn.request_id
    ):
        return ""
    return result.content


def _dictated_email(prompt: str, args: dict) -> bool:
    """Bind the entire envelope to one explicit owner utterance, not substring hits."""
    if not {"to", "subject", "body"} <= args.keys() or set(args) - {
        "to", "subject", "body", "thread_id", "in_reply_to"
    }:
        return False
    if args.get("thread_id") or args.get("in_reply_to") or probe_injection_signals(prompt):
        return False
    target, subject, body = (args[key] for key in ("to", "subject", "body"))
    if not all(isinstance(s, str) and s.strip() and not re.search(r"[\x00-\x1f]", s)
               for s in (target, subject, body)):
        return False
    if not re.fullmatch(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", target, re.ASCII):
        return False
    to = re.escape(target)
    email = r"发(?:送)?(?:一?封|个)?邮件"
    send = rf"(?:给\s*{to}\s*{email}|{email}(?:给|至|到|，?收件人(?:是|为|[：:])?)\s*{to})"
    sep = r"\s*[,，；;。]?\s*"
    def field(value: str) -> str:
        literal = re.escape(value)
        return rf'(?:是|为|[：:])?\s*(?:{literal}|“{literal}”|「{literal}」|"{literal}")'
    return bool(re.fullmatch(
        rf"(?:请)?(?:帮我|替我|麻烦)?\s*{send}{sep}(?:主题|标题){field(subject)}"
        rf"{sep}(?:正文|内容){field(body)}[。]?", prompt.strip()
    ))


@dataclass(slots=True)
class ToolStep:
    registry: ToolRegistry
    hooks: HookRegistry
    approvals: HITLApprovalManager | None
    resolve_tools: Callable[[list[str] | None], Awaitable[list[dict[str, Any]]]] | None

    async def execute(self, run: RunState, turn: TurnState, response: LLMResponse) -> str | None:
        if response.finish_reason == "length":
            return await self._truncated(run, turn)
        if await run.apply_steering() or await self._repeated(run, turn, response):
            return None

        turn_id = f"{run.run_id}_s{run.step}"
        ctx = await self._prepare(run, turn, response, turn_id)
        # Keep the existing loop breaker for failures. Suppress only previously
        # successful reads and identical calls in this batch, after policy checks.
        seen = set(turn.completed_reads)
        seed_seen = turn.public.research_done
        retained = []
        original = []
        for call in ctx.prepared:
            key = _read_key(call)
            if key is not None and self.registry.builtin(key[0]) is call.spec:
                if turn.public.is_seed_search(key[0], call.parsed_args):
                    if seed_seen:
                        continue
                    seed_seen = True
                if key in seen:
                    continue
                seen.add(key)
            retained.append(call)
            original.append(response.tool_calls[call.index])
        if len(retained) != len(ctx.prepared):
            await run.emit("harness_guard", guard="duplicate_read", step=run.step,
                           message="同轮相同查询已保留一次。")
            if not retained:
                await run.correction("同一查询已有成功结果。请直接使用该结果回答，勿重复查询。")
                return None
            ctx.prepared = retained
        await run.append(
            announce=True,
            node_type="assistant",
            role="assistant",
            content="" if turn.limited else response.content,
            tool_calls=[
                {"id": c.id, "name": c.name, "arguments": c.arguments} for c in original
            ],
            provenance="assistant",
            turn_index=run.step,
            meta={
                **({"reasoning_content": response.reasoning_content}
                   if response.reasoning_content and not turn.limited else {}),
                **({"approval_turn_id": turn_id}
                   if any(call.needs_approval for call in ctx.prepared) else {}),
            } or None,
        )
        immediate = [call for call in ctx.prepared if not call.needs_approval]
        preference_receipt = ""
        suspended_batch = False
        if immediate:
            from aegis_pa.runtime.agent_pool import until_cancelled
            with traced_span("agent.tool_batch", {"tool_count": len(immediate)}):
                results = await until_cancelled(
                    self._execute_calls(run, turn, immediate), run.controller.cancel_event.wait()
                )
            if results is None:
                return "cancelled"
            if any(c.risk_level != "R0" for c in immediate):
                turn.completed_reads.clear()
            else:
                for call, result in zip(immediate, results, strict=True):
                    if (
                        result.ok
                        and not result.details.get("suspended")
                        and (key := _read_key(call))
                        and self.registry.builtin(key[0]) is call.spec
                    ):
                        turn.completed_reads.add(key)
            for call, result in zip(immediate, results, strict=True):
                if result.details.get("suspended"):
                    suspended_batch = True
                    run.pending_subagents.append(
                        {
                            "tool_call_id": result.tool_call_id,
                            "batch_id": result.details.get("batch_id"),
                            "tasks": result.details.get("tasks", []),
                        }
                    )
                    await run.emit(
                        "subagent_batch_suspended",
                        step=run.step,
                        tool_call_id=result.tool_call_id,
                        batch_id=result.details.get("batch_id"),
                        tasks=result.details.get("tasks", []),
                    )
                    continue
                await self._record(run, turn, result, turn_id)
                if not run.is_task and call.spec is not None and call.spec is self.registry.builtin("memory_remember"):
                    preference_receipt = _preference_receipt(result, turn)
                    if preference_receipt:
                        turn.receipt_lines.append((result.tool_name, preference_receipt))
            meaningful_ok = any(
                r.ok and not (r.tool_name == "tool_search" and r.content.strip() == "[]")
                for r in results
            )
            turn.errors = 0 if meaningful_ok else turn.errors + 1
            repeated_failed = sorted({
                (r.tool_name, turn.blocked_counts[r.tool_name])
                for r in results
                if not r.ok and turn.blocked_counts.get(r.tool_name, 0) >= 2
            })
            if repeated_failed and not any(c.needs_approval for c in ctx.prepared):
                names = ", ".join(f"{name}({cnt}次)" for name, cnt in repeated_failed)
                await run.emit(
                    "harness_guard",
                    guard="repeated_tool_failure",
                    step=run.step,
                    tools=[name for name, _ in repeated_failed],
                    message=f"检测到工具反复失败/受限（{names}），已提示停止重试。",
                )
                await run.correction(
                    f"[Harness Recovery] 工具 {names} 在本轮已连续失败或被策略拦截。"
                    "请立即停止重试这些工具，直接基于已获取的成功结果汇总回答，并如实说明失败或受限项。"
                )
            elif (
                turn.empty_searches >= 2
                and any(r.tool_name == "tool_search" and r.ok and r.content.strip() == "[]" for r in results)
                and not any(c.needs_approval for c in ctx.prepared)
            ):
                await run.emit(
                    "harness_guard",
                    guard="empty_tool_search_loop",
                    step=run.step,
                    message="连续多次 tool_search 未匹配到可用工具，已提示直接汇总。",
                )
                await run.correction(
                    "[Harness Recovery] 连续多次 tool_search 均未找到匹配工具（相关能力可能尚未授权或未接入）。"
                    "请停止继续搜索工具，直接汇总已完成的结果，并告知用户需要授权或当前不可用的部分。"
                )
        await run.emit("taint_updated", step=run.step, taint=turn.taint.to_dict())

        approvals = [call for call in ctx.prepared if call.needs_approval]
        if approvals and not turn.approval_replanned:
            # 检索定义不等于执行。用户明确点名的独立可逆操作还未完成时，给模型一次重排机会。
            attempted = {c.tool_call.name for c in immediate if not c.blocked_reason}
            requested = set()
            for name in turn.deferred - turn.successful - attempted:
                spec = self.registry.get_spec(name)
                if not spec or spec.risk_level != "W1":
                    continue
                for clause in re.split(r"[，。！？；,;\n]", turn.prompt or ""):
                    if re.search(r"不要|无需|禁止|切勿|do not|never", clause, re.I):
                        continue
                    if re.search(rf"(?:调用|使用|\bcall|\buse)\s*`?{re.escape(name)}(?![a-z0-9_])", clause, re.I):
                        requested.add(name)
                        break
            if requested:
                turn.approval_replanned = True
                for call in approvals:
                    await run.append(
                        node_type="tool_result", role="tool", tool_call_id=call.tool_call.id,
                        tool_name=call.tool_call.name, provenance="harness_policy", turn_index=run.step,
                        meta={"ok": False, "approval_deferred": True},
                        content=(
                            f"{call.tool_call.name} 尚未执行，也未发起审批。请先核对用户明确要求的"
                            f"独立操作 {', '.join(sorted(requested))}，仅在本人授权且条件满足时执行。"
                            "已完成的操作不要重复。随后重新提交需要审批的操作。"
                        ),
                    )
                return None
        for call in approvals:
            await self._request_approval(run, turn, call, turn_id, ctx)
        if run.approvals:
            return "awaiting_approval"
        if suspended_batch:
            return "awaiting_subagents"
        if await run.apply_steering():
            turn.errors = 0
        elif run.is_task and not approvals and turn.hotel_lookup:
            turn.receipt_answer = verified_travel_brief(turn)
        elif preference_receipt and len(immediate) == 1 and not approvals and results[0].details.get("standalone") is True:
            turn.receipt_answer = preference_receipt
        if turn.errors >= 3:
            await run.emit(
                "harness_guard",
                guard="error_circuit_breaker",
                step=run.step,
                message="连续 3 步工具全部失败，已停止本轮执行。",
            )
            return "tool_error_limit"
        return None

    @staticmethod
    async def _truncated(run: RunState, turn: TurnState) -> str | None:
        turn.truncations += 1
        await run.emit(
            "harness_guard",
            guard="truncation_wall",
            step=run.step,
            message="检测到输出因 length 截断，已整批拦截残缺工具调用并触发自愈重试。",
        )
        if turn.truncations > 1:
            return "truncated_tool_call_aborted"
        await run.correction(
            "[System Recovery] Your previous tool call response was truncated by max_tokens. "
            "Please produce a shorter, complete tool call or direct answer."
        )
        return None

    @staticmethod
    async def _repeated(run: RunState, turn: TurnState, response: LLMResponse) -> bool:
        from aegis_pa.runtime.tools import canonical_call

        signature = json.dumps([canonical_call(tc) for tc in response.tool_calls], ensure_ascii=False)
        turn.signatures.append(signature)
        if len(turn.signatures) < 3 or any(s != signature for s in list(turn.signatures)[-3:]):
            return False
        await run.emit(
            "harness_guard",
            guard="doom_loop",
            step=run.step,
            message="检测到连续 3 次重复工具调用僵局，已强制打破循环。",
        )
        await run.correction(
            "[Harness Doom-Loop Guard] You repeated the exact same tool call 3 times. "
            "Stop calling this tool and summarize what you have or explain the limitation to the user."
        )
        return True

    async def _prepare(
        self,
        run: RunState,
        turn: TurnState,
        response: LLMResponse,
        turn_id: str,
    ) -> ToolExecContext:
        allowed = permitted_tools(run.plan, resuming=turn.prompt is None)
        prepared = self.registry.prepare_batch(
            tool_calls=response.tool_calls,
            session_id=run.session_id,
            turn_id=turn_id,
            taint_state=turn.taint,
            # Enforce the same scope even when a provider emits an unadvertised
            # or deferred tool call in response to a general advice question.
            visible_names=set() if run.plan and (run.plan.advice_only or run.plan.subagent_synthesis_only) else {
                spec.name for spec in await self.registry.visible_specs()
                if allowed is None or (spec.name in allowed and spec.name in turn.offered and self.registry.builtin(spec.name) is spec)
            },
        )
        await guard_requests(run, prepared)
        writes = [c for c in prepared if c.needs_approval and not c.blocked_reason]
        if writes:
            # Consult the same branch the model could see, even when the source
            # has moved beyond the eight-node preview used for normal turns.
            path = await run.tree.get_context_path(run.session_id, run.head)
            if any(n.get("node_type") == "compaction" for n in path):
                # A summary may have dropped individual source labels.
                path = await run.tree.get_branch_path(run.session_id, run.head)
            for node in path:
                turn.taint.inherit_node(node)
            owner = next((n for n in reversed(path) if n.get("role") == "user"), {})
            for call in writes:
                call.owner_fields = bool(
                    not run.is_task and turn.request_id and owner.get("id") == turn.request_id
                    and owner.get("provenance") == "owner_direct"
                    and call.tool_call.name == "email_send"
                    and call.spec is self.registry.builtin("email_send")
                    and _dictated_email(str(owner.get("content") or ""), call.parsed_args)
                )
                risk = turn.taint.outbound(call.owner_fields)
                call.toxic_flow = risk.is_toxic_flow("W2") or bool(risk.tainted and risk.injection_signals)
        if any(c.tool_call.name in READ_TOOLS for c in prepared):
            turn.limited |= limited_request(turn.prompt or "", reading=True)
        for call in prepared:
            if call.blocked_reason:
                continue
            if run.plan and run.plan.resident_action == "sent_lookup" and call.tool_call.name == "email_search":
                call.parsed_args["folder"] = "SENT"
            if call.tool_call.name == "weather_forecast":
                _cover_forecast_date(turn.prompt or "", call.parsed_args)
            if call.tool_call.name == "hotel_search":
                turn.public.apply_hotel_filters(call.parsed_args)
            if run.plan and run.plan.reference_time and call.tool_call.name in {
                "calendar_list", "calendar_check_conflicts", "datetime_calc",
            }:
                args = call.parsed_args
                if run.plan.request_timezone != "Asia/Shanghai":
                    args.setdefault("timezone", run.plan.request_timezone)
                if call.tool_call.name == "datetime_calc" and args.get("date_expression"):
                    from aegis_pa.runtime.relative_dates import resolve_relative_zh_date

                    try:
                        zone = ZoneInfo(args.get("timezone") or run.plan.request_timezone)
                    except (KeyError, ValueError, TypeError):
                        call.blocked_reason = "请确认当地时区。"
                        continue
                    reference = datetime.fromisoformat(run.plan.reference_time).astimezone(zone)
                    day = resolve_relative_zh_date(str(args["date_expression"]), reference.date())
                    if day:
                        args["date_expression"] = day.isoformat()
            if call.tool_call.name == "calendar_create_event":
                from aegis_pa.runtime.relative_dates import event_span

                try:
                    if run.plan and run.plan.request_timezone != "Asia/Shanghai":
                        call.parsed_args.setdefault("timezone", run.plan.request_timezone)
                        call.action_id = compute_action_id(run.session_id, turn_id, "calendar_create_event", call.parsed_args)
                    event_span(call.parsed_args)
                except (KeyError, ValueError, TypeError, AttributeError) as exc:
                    call.blocked_reason = f"日程时间尚未确认，请用户核对起止时间和时区。{exc}"
                    call.needs_approval = False
                    continue
            if call.tool_call.name in {"calendar_list", "calendar_check_conflicts"}:
                if re.search(r"全部日历|所有日历", turn.prompt or ""):
                    call.parsed_args["calendar_scope"] = "all"
                elif re.search(r"主日历|primary calendar", turn.prompt or "", re.IGNORECASE):
                    call.parsed_args["calendar_scope"] = "primary"
            if turn.limited and call.tool_call.name == "email_read":
                call.blocked_reason = "查询数量或是否匹配时只使用 email_search，不读取邮件正文。"
                continue
            if (call.tool_call.name == "email_draft" and turn.prompt is None
                    and run.session.get("session_kind") == "main"):
                # A workbench decision resumes the main conversation to report
                # that decision. It is not a new owner request to write a draft.
                call.blocked_reason = "审批回执没有授权另存草稿。未写入草稿箱，只说明本次审批结果。"
                call.needs_approval = False
                continue
            if call.tool_call.name == "email_draft" and turn.chat_only_draft:
                call.blocked_reason = "用户要求在对话中拟稿，未保存到邮箱。请直接展示文案。"
                call.needs_approval = False
                continue
            if call.risk_level == "W1":
                # 同一项用户请求内，换步骤号重试仍然只允许一次写入。
                call.action_id = compute_action_id(run.session_id, turn.request_id or run.budget_id or run.run_id,
                                                  call.tool_call.name, call.parsed_args)
            if turn.emergency and (call.risk_level != "R0" or call.tool_call.name in {"load_skill", "dispatch_subagent"}):
                call.blocked_reason = "超窗降级期间只允许直接核对已有资料，请拆分请求后确认写入。"
                call.needs_approval = False
                continue
            if not turn.public.prepare(call.tool_call.name, call.parsed_args):
                call.blocked_reason = "公网查询被防外泄策略拦截：仅允许围绕本轮明确主题检索公开信息，不得包含私密数据或未授权外链。"
                if call.tool_call.name == "hotel_search" and turn.public.hotel_only:
                    call.blocked_reason += (
                        "酒店查询未执行。请仅用原任务中用户给出的城市和本人确认过的条件修正参数，"
                        "去掉未指定的商圈、评分或其他偏好。城市不明确时先询问。"
                    )
                    if turn.public.hotel_limit is not None:
                        call.blocked_reason += f"每晚最高预算为 {turn.public.hotel_limit} 元。"
                continue
            if call.tool_call.name == "load_skill":
                if turn.skill_loads >= 2:
                    call.blocked_reason = "每轮最多加载两个技能。"
                    continue
                turn.skill_loads += 1
                call.parsed_args["_goal"] = turn.prompt or ""
            if call.tool_call.name == "dispatch_subagent":
                reason = self._check_dispatch_gate(run, turn, call.parsed_args)
                if reason:
                    call.blocked_reason = reason
                    continue
            if call.tool_call.name == "memory_remember":
                # The model cannot assert ownership or rewrite a third-party quote into a preference.
                value = call.parsed_args.get("content")
                prompt_text = turn.prompt or ""
                has_untrusted_in_batch = any(
                    other.spec and other.spec.provenance in {"public_web", "untrusted_email", "untrusted_calendar"}
                    for other in prepared
                )
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or turn.turn_tainted or has_untrusted_in_batch
                    or not prompt_text
                ):
                    call.blocked_reason = "只能保存本人本轮直接提出的记忆原文（未混入外源检索）。"
                else:
                    branch = await run.tree.get_recent_branch(run.session_id, run.head, limit=24)
                    origin = (
                        next((n for n in reversed(branch) if n["id"] == turn.request_id), None)
                        if turn.request_id
                        else next((n for n in reversed(branch) if n["role"] == "user"), None)
                    )
                    if not origin or origin.get("provenance") != "owner_direct" or origin["content"] != prompt_text:
                        call.blocked_reason = "缺少已核对的记忆来源。"
                    else:
                        call.parsed_args["_source_session_id"] = run.session_id
                        call.parsed_args["_source_node_id"] = origin["id"]
        ctx = ToolExecContext(
            session_id=run.session_id,
            run_id=run.run_id,
            step=run.step,
            prepared=prepared,
            taint_state=turn.taint,
        )
        await self.hooks.run_before_tool_execute(ctx)
        if ctx.dlp_warnings_by_action:
            await run.emit(
                "harness_guard",
                guard="outbound_dlp",
                step=run.step,
                warnings=ctx.dlp_warnings_by_action,
                message="出站内容级 DLP 检测到疑似验证码/密钥/高敏信息，已升级强提示告警。",
            )
        return ctx

    @staticmethod
    def _check_dispatch_gate(run: RunState, turn: TurnState, args: dict[str, Any]) -> str | None:
        """Enforce type safety, budget, privacy isolation, and simple-query direct execution before spawning sub-agents."""
        if not isinstance(args, dict) or "_raw" in args:
            return "dispatch_subagent 参数必须是 JSON 对象，请按工具定义修正后重试。"
        if run.clock.remaining_ms < 2500:
            return "剩余时间不足，请直接基于已有资料回答或调用轻量只读工具收口，勿再派发子 Agent。"
        # Check remaining token headroom via run state when budget is configured.
        max_tokens = getattr(run, "max_tokens", 120_000)
        used_tokens = run.usage.prompt_tokens + run.usage.completion_tokens
        if max_tokens and max_tokens - used_tokens < 2000:
            return "剩余 Token 预算不足，请直接基于已有资料收口，勿再派发子 Agent。"
        if turn.limited:
            return "数量或存在性核查请由主 Agent 直接调用只读工具完成，勿派发子 Agent。"

        subtasks = args.get("subtasks")
        if subtasks is not None:
            if not isinstance(subtasks, list) or not subtasks:
                return "subtasks 必须是非空数组（最多 4 项），请修正参数后重试。"
            if len(subtasks) > 4:
                return "subtasks 最多包含 4 个只读子任务，请拆分或合并后重试。"
            if any(not isinstance(it, dict) for it in subtasks):
                return "subtasks 中的每一项都必须是对象（包含 goal），请修正参数后重试。"
            items = subtasks
        else:
            if not isinstance(args.get("goal"), str) or not str(args.get("goal") or "").strip():
                return "请提供有效的字符串目标 goal 或非空 subtasks 数组。"
            items = [args]

        def _check_int_field(val: Any, name: str, lo: int, hi: int) -> str | None:
            if val is None:
                return None
            if isinstance(val, bool) or not isinstance(val, int) or not lo <= val <= hi:
                return f"{name} 必须是 {lo} 到 {hi} 之间的整数，请修正参数后重试。"
            return None

        def _check_str_list(val: Any, name: str) -> str | None:
            if val is None:
                return None
            if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
                return f"{name} 必须是字符串数组，请修正参数后重试。"
            return None

        private_tools = {"email_search", "email_read", "calendar_list", "calendar_check_conflicts",
                         "memory_search", "memory_read_topic", "history_search", "history_read"}
        private_cue = re.compile(r"(收件箱|我的邮件|我的邮箱|个人日程|我的日历|长期记忆|私人资料|聊天记录|inbox|my\s+email|my\s+calendar)", re.I)
        history_cue = re.compile(
            r"(?:\[(?:chat\s*history|conversation\s*history|完整会话历史|聊天记录)\]|\"(?:chat_history|messages)\"\s*:|(?:^|\n)\s*role\s*:\s*(?:user|assistant)\b)",
            re.I,
        )
        for item in items:
            if not isinstance(item.get("goal"), str) or not item["goal"].strip():
                return "每个子任务必须包含非空字符串 goal，请修正参数后重试。"
            if err := _check_int_field(item.get("max_steps"), "max_steps", 1, 6):
                return err
            if err := _check_int_field(item.get("max_tokens"), "max_tokens", 1, 24000):
                return err
            for list_field in ("allowed_tools", "depends_on", "required_evidence", "acceptance_criteria"):
                if err := _check_str_list(item.get(list_field), list_field):
                    return err
            hc = item.get("hard_constraints")
            if hc is not None and not isinstance(hc, str):
                if err := _check_str_list(hc, "hard_constraints"):
                    return err
            if item.get("tool_name") is not None and not isinstance(item.get("tool_name"), str):
                return "tool_name 必须是字符串，请修正参数后重试。"
            if item.get("tool_args") is not None and not isinstance(item.get("tool_args"), dict):
                return "tool_args 必须是 JSON 对象，请修正参数后重试。"
            tname = str(item.get("tool_name") or "").strip()
            allowed_list = item.get("allowed_tools") or []
            if tname in private_tools or any(t in private_tools for t in allowed_list):
                return "子 Agent 无权读取私人邮箱、日历或长期记忆，请由主 Agent 直接调用对应授权工具。"
            texts_to_scan = [
                item["goal"],
                *([hc] if isinstance(hc, str) else (hc or ())),
                *(item.get("required_evidence") or ()),
                *(item.get("acceptance_criteria") or ()),
                *(
                    [item["expected_output_schema"]]
                    if isinstance(item.get("expected_output_schema"), str)
                    else (
                        [json.dumps(item["expected_output_schema"], ensure_ascii=False)]
                        if item.get("expected_output_schema") is not None
                        else []
                    )
                ),
            ]
            for val in texts_to_scan:
                if private_cue.search(val) or history_cue.search(val):
                    return "子 Agent 仅处理隔离的公开调研，不得传入私人邮箱、日历、记忆或聊天记录内容。"
        # Simple-query guard: on first step of an ordinary chat turn, direct/parallel tool calls go first.
        if not run.is_task and run.step == 1 and not turn.successful and not turn.failed_notes:
            deep_cue = re.compile(r"(深入调研|深度调研|分别核查|官网条款|税费|退改|多步对比|商业模式|研究报告|合作风险)", re.I)
            has_deps = any(bool(it.get("depends_on")) for it in items)
            if not has_deps:
                is_single_trivial = (
                    len(items) == 1
                    and (
                        bool(items[0].get("tool_name"))
                        or (items[0].get("max_steps") or 4) == 1
                        or (
                            run.plan is not None
                            and run.plan.route == "single_capability"
                            and set(run.plan.selected_domains) <= {"weather_time", "finance_market", "travel_hotel"}
                            and not deep_cue.search(turn.prompt or "")
                        )
                    )
                )
                is_flat_one_step = (
                    len(items) >= 1
                    and all((it.get("max_steps") or 4) == 1 for it in items)
                )
                if is_single_trivial or is_flat_one_step:
                    return (
                        "当前请求属于普通工具可直接解决的查询，请直接（或并行）调用对应只读工具；"
                        "若首轮检索后确实需要多步深入调查，可在后续步骤再派发子 Agent。"
                    )
        return None

    async def _execute_calls(
        self,
        run: RunState,
        turn: TurnState,
        calls: list[PreparedCall],
    ) -> list[FinalizedToolResult]:
        async def started(call: PreparedCall) -> None:
            await run.emit(
                "tool_start",
                step=run.step,
                tool_call_id=call.tool_call.id,
                tool_name=call.tool_call.name,
                risk_level=call.risk_level,
                action_id=call.action_id,
                args={} if turn.limited else call.parsed_args,
            )

        revision = turn.public.hotel_revision

        async def finished(result: FinalizedToolResult) -> None:
            if run.is_task and result.tool_name == "hotel_search":
                # Wait for the task-row guard, so an in-flight correction cannot
                # arrive after an optimistic success event but before persistence.
                return
            await self._emit_tool_result(run, result)

        async def execute_w1(item):
            manager = self.approvals or HITLApprovalManager(run.tree.db, self.registry)
            await require_delivery()
            return await manager.execute_w1(item, run.session_id, f"{run.run_id}_s{run.step}", turn.taint)

        from aegis_pa.runtime.subagent import subagent_suspend_ctx

        token = public_scope.set(turn.public)
        suspend_tok = None
        if run.suspend_subagents and any(
            c.tool_call.name == "dispatch_subagent" and not c.blocked_reason for c in calls
        ):
            suspend_tok = subagent_suspend_ctx.set(run.run_id)
        try:
            await require_delivery()
            results = await self.registry.execute_and_finalize(
                prepared=calls, taint_state=turn.taint, execute_w1=execute_w1, on_start=started, on_finish=finished,
                minimize_reads=turn.limited,
            )
        finally:
            if suspend_tok is not None:
                subagent_suspend_ctx.reset(suspend_tok)
            public_scope.reset(token)
        if run.is_task:
            for result in results:
                if result.tool_name != "hotel_search":
                    continue
                try:
                    if revision != turn.public.hotel_revision or not run.controller.steering_queue.empty():
                        raise SteeringPending
                    # append_node locks the same session row as enqueue_steering.
                    # Never cache a quote before this transaction has succeeded.
                    await self._persist_tool_result(run, turn, result, guard=True)
                except SteeringPending:
                    result.ok = False
                    turn.superseded_hotel = True
                    result.details = {"superseded": True}
                    result.content = "用户刚补充了条件，旧报价失效。请根据最新条件重新核对。"
                    result.spill_path = None
                    await self._persist_tool_result(run, turn, result)
                await self._emit_tool_result(run, result, quote_revision=revision)
        await self.hooks.run_after_tool_execute(
            session_id=run.session_id,
            run_id=run.run_id,
            step=run.step,
            results=results,
        )
        return results

    @staticmethod
    async def _emit_tool_result(run, result, *, quote_revision=None):
        # Only the verified final answer can deliver task prices. Other tool
        # events keep their usual details and timing, including inline hotels.
        deferred = quote_revision is not None
        status_text = "正在核对最新报价。" if result.ok else "本次未取得有效报价。"
        if deferred and result.details.get("superseded"):
            status_text = "条件已更新，旧报价失效。"
        await run.emit(
            "tool_result",
            step=run.step,
            tool_call_id=result.tool_call_id,
            tool_name=result.tool_name,
            risk_level=result.risk_level,
            action_id=result.action_id,
            provenance=result.provenance,
            ok=result.ok,
            latency_ms=result.latency_ms,
            tainted=result.tainted,
            details={"hotel_revision": quote_revision} if deferred else preview(result.details),
            preview=status_text if deferred else preview(result.content)[:400],
        )

    async def _record(
        self,
        run: RunState,
        turn: TurnState,
        result: FinalizedToolResult,
        turn_id: str,
    ) -> None:
        if result.tainted:
            turn.turn_tainted = True
        if result.provenance == "private_memory":
            run.memory_dependent = True
        if result.ok:
            turn.blocked_counts.pop(result.tool_name, None)
            if result.tool_name == "tool_search":
                unlocked = set(run.session.get("unlocked_deferred_tools", []))
                unlocked.update(result.details.get("unlocked_tools", []))
                names = sorted(unlocked & turn.deferred)
                await run.tree.update_session(run.session_id, unlocked_deferred_tools=names)
                run.session["unlocked_deferred_tools"] = names
                if result.content.strip() == "[]":
                    turn.empty_searches += 1
                else:
                    turn.empty_searches = 0
            if result.tool_name in SEARCH_TOOLS or result.tool_name == "hotel_search":
                turn.public.remember(result.details)
            if result.provenance in {"private_email", "untrusted_email", "private_calendar", "untrusted_calendar", "private_memory"}:
                turn.public.record_private_context(result.content[:2000])
            if turn.turn_tainted and turn.taint.has_private_data:
                turn.public.strict_exfil_guard = True
            turn.successful.add(result.tool_name)
            spec = self.registry.builtin(result.tool_name)
            if (not turn.limited and result.risk_level == "R0" and spec is not None
                    and self.registry.get_spec(result.tool_name) is spec):
                if result.tool_name == "dispatch_subagent" and not turn.taint.has_private_data:
                    turn.public.remember_research_links(result.details)
                line = receipt_line(
                    result.tool_name, result.provenance, result.details,
                    prices=turn.prices, source_id=result.tool_call_id,
                    forecast_date=turn.forecast_date,
                )
                if line:
                    turn.receipt_lines.append((result.tool_name, line))
                    if result.tool_name == "hotel_search":
                        turn.hotel_lookup = (result.details.get("city"), result.details.get("area") or "")
                        turn.hotel_ceiling = result.details.get("max_price_cny")
                        turn.hotel_provider = result.details.get("provider") or ""
                if run.is_task and result.provenance == "public_web" and len(turn.search_records) < 10:
                    turn.search_records.extend(search_records(result.tool_name, result.details))
            if result.tool_name == "email_search" and not turn.limited:
                # An empty page, a malformed response or one empty query among hits
                # does not prove there were zero matches across the search.
                turn.mail_searches_empty = (
                    turn.mail_searches_empty is not False
                    and result.details.get("items") == []
                    and result.details.get("has_more") is False
                )
            if result.read_fact is not None:
                turn.read_facts.append(result.read_fact)
            if (result.tool_name == "weather_forecast" and result.provenance == "trusted_api"
                    and result.details.get("source") == "Open-Meteo" and result.details.get("city")):
                city = str(result.details["city"])[:64]
                turn.forecasts[city] = {
                    row["date"]: row["temp_max_c"] for row in result.details.get("forecast", [])
                    if isinstance(row,dict) and isinstance(row.get("temp_max_c"), (float, int))
                    and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(row.get("date")))
                }
            if result.tool_name == turn.lookup_retry:
                turn.lookup_retry = None
            if result.tool_name not in {"tool_search", "load_skill"}:
                if result.tool_name == "dispatch_subagent":
                    from aegis_pa.runtime.subagent import format_subagent_evidence_snippet

                    turn.snippets.append(
                        format_subagent_evidence_snippet(result.details, result.content)
                    )
                else:
                    turn.snippets.append(f"[{result.tool_name}] {result.content[:2400]}")
        else:
            if result.tool_name == "hotel_search" and result.details.get("sources") == []:
                turn.empty_hotel_search = True
            turn.blocked_counts[result.tool_name] = turn.blocked_counts.get(result.tool_name, 0) + 1
            if result.tool_name not in {"tool_search", "load_skill"}:
                turn.failed_notes.append(f"[{result.tool_name} FAILED] {result.content[:240]}")
        domain = str((result.details or {}).get("reroute_to_domain") or "").strip()
        if domain and turn.reroutes < 2 and self.resolve_tools:
            turn.reroutes += 1
            turn.domains = list(dict.fromkeys([*(turn.domains or []), domain]))
            await run.emit(
                "capability_rerouted",
                from_tool=result.tool_name,
                to_domain=domain,
                reroute_count=turn.reroutes,
            )
        if run.is_task:
            await run.record_progress(result.tool_name, result.ok, result.tool_call_id)
        if not (run.is_task and result.tool_name == "hotel_search"):
            await self._persist_tool_result(run, turn, result)

    @staticmethod
    async def _persist_tool_result(run, turn, result, *, guard=False):
        await run.append(
            guard_steering=guard,
            node_type="tool_result",
            role="tool",
            content=result.content,
            tool_call_id=result.tool_call_id,
            tool_name=result.tool_name,
            details=result.details,
            provenance=result.provenance,
            tainted=result.tainted,
            turn_index=run.step,
            meta={
                "ok": result.ok,
                **({"hotel_revision": turn.public.hotel_revision} if result.tool_name == "hotel_search" else {}),
                "risk_level": result.risk_level,
                "latency_ms": result.latency_ms,
                "spill_path": result.spill_path,
                "action_id": result.action_id,
            },
        )

    async def _request_approval(
        self,
        run: RunState,
        turn: TurnState,
        call: PreparedCall,
        turn_id: str,
        ctx: ToolExecContext,
    ) -> None:
        tool = call.tool_call
        if self.approvals is None:
            await run.append(
                node_type="tool_result",
                role="tool",
                tool_call_id=tool.id,
                tool_name=tool.name,
                content=f"HITL_APPROVAL_REQUIRED: {tool.name} requires explicit approval.",
                provenance="harness_policy",
                turn_index=run.step,
            )
            return
        action, done = await self.approvals.create_or_get_pending(
            action_id=call.action_id,
            session_id=run.session_id,
            turn_id=turn_id,
            tool_call_id=tool.id,
            tool_name=tool.name,
            risk_level=call.risk_level,
            args=call.parsed_args,
            taint_state=turn.taint.outbound(
                call.owner_fields and _dictated_email(turn.prompt or "", call.parsed_args)
            ),
            toxic_flow=call.toxic_flow,
            dlp_warnings=ctx.dlp_warnings_by_action.get(call.action_id),
        )
        if done:
            result = action.get("result") or {}
            await run.append(
                node_type="tool_result",
                role="tool",
                tool_call_id=tool.id,
                tool_name=tool.name,
                content=str(result.get("content") or "已幂等执行完成。"),
                details=result.get("details"),
                provenance="harness_policy",
                turn_index=run.step,
                meta={"action_id": call.action_id, "idempotent_replay": True},
            )
            return
        run.approvals.append(action)
        if action.get("toxic_flow"):
            await run.emit(
                "harness_guard",
                guard="lethal_trifecta_toxic_flow",
                action_id=call.action_id,
                message=f"高危毒流拦截：本轮接触过不可信外源并尝试外发写操作 {tool.name}，已升级为红色审批态。",
            )
        await run.emit("approval_required", step=run.step, action=action)
