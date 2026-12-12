from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.llm.router import LLMResponse
from aegis_pa.runtime.hooks import HookRegistry, ToolExecContext
from aegis_pa.runtime.run_state import RunState, TurnState
from aegis_pa.runtime.tools import FinalizedToolResult, PreparedCall, ToolRegistry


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

        await run.append(
            announce=True,
            node_type="assistant",
            role="assistant",
            content=response.content,
            tool_calls=[
                {"id": c.id, "name": c.name, "arguments": c.arguments} for c in response.tool_calls
            ],
            provenance="assistant",
            turn_index=run.step,
            meta={"reasoning_content": response.reasoning_content}
            if response.reasoning_content
            else None,
        )
        turn_id = f"{run.run_id}_s{run.step}"
        ctx = await self._prepare(run, turn, response, turn_id)
        immediate = [call for call in ctx.prepared if not call.needs_approval]
        if immediate:
            results = await self._execute_calls(run, turn, immediate)
            for result in results:
                await self._record(run, turn, result, turn_id)
            turn.errors = 0 if any(r.ok for r in results) else turn.errors + 1
        await run.emit("taint_updated", step=run.step, taint=turn.taint.to_dict())

        for call in ctx.prepared:
            if call.needs_approval:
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
        signature = json.dumps(
            [(tc.name, tc.arguments) for tc in response.tool_calls],
            sort_keys=True,
            ensure_ascii=False,
        )
        turn.signatures.append(signature)
        if turn.signatures.count(signature) < 3:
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
        )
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
                args=call.parsed_args,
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

        results = await self.registry.execute_and_finalize(
            prepared=calls,
            taint_state=turn.taint,
            on_start=started,
            on_finish=finished,
        )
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
        if result.ok:
            turn.successful.add(result.tool_name)
            if result.tool_name == turn.lookup_retry:
                turn.lookup_retry = None
            turn.snippets.append(f"[{result.tool_name}] {result.content[:600]}")
        domain = str((result.details or {}).get("reroute_to_domain") or "").strip()
        if domain and turn.reroutes < 2 and self.resolve_tools:
            turn.reroutes += 1
            turn.domains = list(dict.fromkeys([*(turn.domains or []), domain]))
            turn.tools = await self.resolve_tools(turn.domains)
            await run.emit(
                "capability_rerouted",
                from_tool=result.tool_name,
                to_domain=domain,
                reroute_count=turn.reroutes,
            )
        if result.risk_level == "W1" and self.approvals:
            await self.approvals.record_auto_w1(
                action_id=result.action_id,
                session_id=run.session_id,
                turn_id=turn_id,
                tool_call_id=result.tool_call_id,
                tool_name=result.tool_name,
                args=result.details.get("args") or {},
                result_content=result.content,
                details=result.details,
                undo_ref=result.undo_ref,
                tainted=result.tainted,
                ok=result.ok,
            )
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
