from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.harness.observability import traced_span
from aegis_pa.harness.safety import compute_action_id
from aegis_pa.infra.queue_backend import require_delivery
from aegis_pa.llm.router import LLMResponse
from aegis_pa.runtime.hooks import HookRegistry, ToolExecContext
from aegis_pa.runtime.public_search import SEARCH_TOOLS, public_scope
from aegis_pa.runtime.read_evidence import READ_TOOLS, limited_request
from aegis_pa.runtime.run_state import RunState, TurnState
from aegis_pa.runtime.tools import FinalizedToolResult, PreparedCall, ToolRegistry


def _read_key(call: PreparedCall) -> tuple[str, str] | None:
    name = call.tool_call.name
    if (call.blocked_reason or call.needs_approval or not call.spec or call.risk_level != "R0"
            or call.spec.risk_level != "R0" or name not in READ_TOOLS):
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
        retained = []
        original = []
        for call in ctx.prepared:
            key = _read_key(call)
            if key is not None and self.registry.builtin(key[0]) is call.spec:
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
            meta={"reasoning_content": response.reasoning_content}
            if response.reasoning_content and not turn.limited else None,
        )
        immediate = [call for call in ctx.prepared if not call.needs_approval]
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
                    if result.ok and (key := _read_key(call)) and self.registry.builtin(key[0]) is call.spec:
                        turn.completed_reads.add(key)
            for result in results:
                await self._record(run, turn, result, turn_id)
            turn.errors = 0 if any(r.ok for r in results) else turn.errors + 1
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
        if await run.apply_steering():
            turn.errors = 0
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
        prepared = self.registry.prepare_batch(
            tool_calls=response.tool_calls,
            session_id=run.session_id,
            turn_id=turn_id,
            taint_state=turn.taint,
            visible_names={spec.name for spec in await self.registry.visible_specs()},
        )
        if any(c.tool_call.name in READ_TOOLS for c in prepared):
            turn.limited |= limited_request(turn.prompt or "", reading=True)
        for call in prepared:
            if call.blocked_reason:
                continue
            if call.tool_call.name in {"calendar_list", "calendar_check_conflicts"}:
                if re.search(r"全部日历|所有日历", turn.prompt or ""):
                    call.parsed_args["calendar_scope"] = "all"
                elif re.search(r"主日历|primary calendar", turn.prompt or "", re.IGNORECASE):
                    call.parsed_args["calendar_scope"] = "primary"
            if turn.limited and call.tool_call.name == "email_read":
                call.blocked_reason = "查询数量或是否匹配时只使用 email_search，不读取邮件正文。"
                continue
            if call.risk_level == "W1":
                # 同一项用户请求内，换步骤号重试仍然只允许一次写入。
                call.action_id = compute_action_id(run.session_id, turn.request_id or run.budget_id or run.run_id,
                                                  call.tool_call.name, call.parsed_args)
            if turn.emergency and (call.risk_level != "R0" or call.tool_call.name in {"load_skill", "dispatch_subagent"}):
                call.blocked_reason = "超窗降级期间只允许直接核对已有资料，请拆分请求后确认写入。"
                call.needs_approval = False
                continue
            if not turn.public.permits(call.tool_call.name, call.parsed_args):
                call.blocked_reason = "公网查询只允许用户本轮明确给出的公开词，其他内容须先澄清。"
                continue
            if call.tool_call.name == "load_skill":
                if turn.skill_loads >= 2:
                    call.blocked_reason = "每轮最多加载两个技能。"
                    continue
                turn.skill_loads += 1
                call.parsed_args["_goal"] = turn.prompt or ""
            if call.tool_call.name == "memory_remember":
                # The model cannot assert ownership or rewrite a third-party quote into a preference.
                value = call.parsed_args.get("content")
                if (not isinstance(value,str) or not value.strip() or value.strip() not in (turn.prompt or "")
                        or turn.taint.tainted or len(prepared)!=1 or not turn.prompt
                        or not re.search(r"记住|记下|记忆里|保存.*偏好|remember|save my",turn.prompt,re.I)):
                    call.blocked_reason="只能单独保存本人本轮直接提出的记忆原文。"
                else:
                    origin=next((n for n in reversed(await run.tree.get_recent_branch(
                        run.session_id,run.head,limit=16)) if n["role"]=="user"),None)
                    if not origin or origin.get("provenance")!="owner_direct" or origin["content"]!=turn.prompt:
                        call.blocked_reason="缺少已核对的记忆来源。"
                    else:
                        call.parsed_args["_source_session_id"]=run.session_id
                        call.parsed_args["_source_node_id"]=origin["id"]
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

        async def finished(result: FinalizedToolResult) -> None:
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
                details=result.details,
                preview=result.content[:400],
            )

        async def execute_w1(item):
            manager = self.approvals or HITLApprovalManager(run.tree.db, self.registry)
            await require_delivery()
            return await manager.execute_w1(item, run.session_id, f"{run.run_id}_s{run.step}", turn.taint)

        token = public_scope.set(turn.public)
        try:
            await require_delivery()
            results = await self.registry.execute_and_finalize(
                prepared=calls, taint_state=turn.taint, execute_w1=execute_w1, on_start=started, on_finish=finished,
                minimize_reads=turn.limited,
            )
        finally:
            public_scope.reset(token)
        await self.hooks.run_after_tool_execute(
            session_id=run.session_id,
            run_id=run.run_id,
            step=run.step,
            results=results,
        )
        return results

    async def _record(
        self,
        run: RunState,
        turn: TurnState,
        result: FinalizedToolResult,
        turn_id: str,
    ) -> None:
        if result.provenance == "private_memory":
            run.memory_dependent = True
        if result.ok:
            if result.tool_name == "tool_search":
                unlocked = set(run.session.get("unlocked_deferred_tools", []))
                unlocked.update(result.details.get("unlocked_tools", []))
                names = sorted(unlocked & turn.deferred)
                await run.tree.update_session(run.session_id, unlocked_deferred_tools=names)
                run.session["unlocked_deferred_tools"] = names
            if result.tool_name in SEARCH_TOOLS:
                turn.public.remember(result.details)
            turn.successful.add(result.tool_name)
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
            if result.tool_name not in {"tool_search", "load_skill", "dispatch_subagent"}:
                turn.snippets.append(f"[{result.tool_name}] {result.content[:600]}")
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
        await run.append(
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
            taint_state=turn.taint,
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
