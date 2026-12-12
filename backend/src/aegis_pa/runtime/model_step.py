from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aegis_pa.config import Settings
from aegis_pa.llm.router import LLMResponse, LLMRouter
from aegis_pa.runtime.answer_step import hold_draft
from aegis_pa.runtime.compaction import StructuredCompactor
from aegis_pa.runtime.context_projector import ContextProjector, ProjectionStats
from aegis_pa.runtime.hooks import HookRegistry, ModelCallContext
from aegis_pa.runtime.run_state import RunState, TurnState, usage_dict


def dynamic_guidance(plan: dict[str, Any] | None) -> str:
    plan = plan or {}
    notes = []
    if entity := plan.get("resolved_entity"):
        notes.append(f"历史复核已确定指代实体：{entity}，请直接使用该实体完成查询。")
    if blocked := plan.get("blocked_subtasks"):
        codes = ", ".join(f"{b.get('capability_key')}({b.get('reason_code')})" for b in blocked)
        notes.append(
            f"边界约束：以下子目标属于不可执行边界 [{codes}]，严禁越界执行，请优先完成其余可执行子目标。"
        )
    return "[Dynamic Capability Plan]\n" + "\n".join(notes) + "\n" if notes else ""


@dataclass(slots=True)
class ModelStep:
    settings: Settings
    router: LLMRouter
    hooks: HookRegistry
    projector: ContextProjector
    compactor: StructuredCompactor

    async def check_budget(self, run: RunState) -> str | None:
        ctx = ModelCallContext(
            session_id=run.session_id,
            run_id=run.run_id,
            step=run.step,
            deadline_at=run.deadline,
            total_tokens=run.usage.prompt_tokens + run.usage.completion_tokens,
            total_cost_usd=run.usage.cost_usd,
            max_tokens=self.settings.harness_max_tokens_per_run,
            max_cost_usd=self.settings.harness_max_cost_usd_per_run,
        )
        await self.hooks.run_before_model_call(ctx)
        if ctx.abort_status:
            await run.emit(
                "harness_guard",
                guard=ctx.abort_guard or "hook_abort",
                message=ctx.abort_message or "Hook 触发运行终止。",
            )
        return ctx.abort_status

    async def _project(
        self,
        run: RunState,
        turn: TurnState,
        tools: list[dict[str, Any]],
        guidance: str,
    ) -> tuple[list[dict[str, Any]], ProjectionStats]:
        path = await run.tree.get_context_path(run.session_id, run.head)
        if run.step == 1 and self.projector.artifact_store is not None:
            await self.projector.preload_profile(run.session_id)

        def project(nodes: list[dict[str, Any]]):
            return self.projector.project(
                session_id=run.session_id,
                branch_nodes=nodes,
                tools_schema=tools,
                dynamic_plan=guidance,
                tainted=turn.taint.tainted,
            )

        messages, stats = project(path)
        await run.emit(
            "context_projected", step=run.step, stats=stats.to_dict(), taint=turn.taint.to_dict()
        )
        if stats.needs_compaction and stats.safe_cut_node_id:
            result = await self.compactor.compact(
                session_id=run.session_id,
                current_head=run.head,
                safe_cut_node_id=stats.safe_cut_node_id,
                branch_path=path,
                run_id=run.run_id,
            )
            if result.committed and result.compaction_node_id:
                run.head = result.compaction_node_id
                await run.emit("compaction_committed", **result.to_dict())
                return project(await run.tree.get_context_path(run.session_id, run.head))
        return messages, stats

    async def request(self, run: RunState, turn: TurnState, guidance: str) -> LLMResponse:
        tools = turn.tools
        if turn.lookup_retry:
            tools = [item for item in tools if item["function"]["name"] == turn.lookup_retry]
        messages, stats = await self._project(run, turn, tools, guidance)
        hold = hold_draft(turn)

        async def token(delta: str) -> None:
            if not hold:
                await run.emit("token_delta", step=run.step, delta=delta)

        async def reasoning(delta: str) -> None:
            await run.emit("reasoning_delta", step=run.step, delta=delta)

        response = await self.router.stream_chat(
            messages=messages,
            tools=tools,
            session_id=run.session_id,
            run_id=run.run_id,
            tier="main",
            model_override=run.model,
            prefix_hash=stats.static_prefix_hash,
            on_token=token,
            on_reasoning=reasoning,
            cancel_event=run.controller.cancel_event,
        )
        run.usage.prompt_tokens += response.usage.prompt_tokens
        run.usage.completion_tokens += response.usage.completion_tokens
        run.usage.cached_tokens += response.usage.cached_tokens
        run.usage.cost_usd += response.usage.cost_usd
        await run.emit(
            "usage_recorded",
            step=run.step,
            tier=response.tier,
            model=response.model,
            fallback_used=response.fallback_used,
            latency_ms=response.latency_ms,
            **usage_dict(response.usage),
            run_totals=usage_dict(run.usage),
        )
        return response
