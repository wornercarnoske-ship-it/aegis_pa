from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from aegis_pa.config import Settings
from aegis_pa.harness.observability import traced_span
from aegis_pa.llm.router import LLMResponse, LLMRouter
from aegis_pa.runtime.compaction import StructuredCompactor, is_context_error
from aegis_pa.runtime.context_projector import ContextProjector, ProjectionStats
from aegis_pa.runtime.hooks import HookRegistry, ModelCallContext
from aegis_pa.runtime.run_state import RunState, TurnState, usage_dict


def dynamic_guidance(plan: dict[str, Any] | None) -> str:
    plan = plan or {}
    notes = []
    if entity := plan.get("resolved_entity"):
        notes.append(f"历史复核已确定指代实体：{entity}，请直接使用该实体完成查询。")
    if missing_auth := plan.get("missing_auth_capabilities"):
        auth_desc = ", ".join(
            f"{m.get('capability_key')}({m.get('missing_auth')})" for m in missing_auth
        )
        notes.append(
            f"缺授权挂起项：[{auth_desc}] 当前尚未完成对应账号授权，相关工具暂不可用。"
            "请勿重复用 tool_search 搜索未授权的邮箱或日历工具，先完成其余可执行查询，并在答复中告知用户补齐授权（系统会自动附加授权入口）。"
        )
    if blocked := plan.get("blocked_subtasks"):
        codes = ", ".join(f"{b.get('capability_key')}({b.get('reason_code')})" for b in blocked)
        notes.append(
            f"边界约束：以下子目标属于不可执行边界 [{codes}]，严禁越界执行，请优先完成其余可执行子目标。"
        )
    return "[Dynamic Capability Plan]\n" + "\n".join(notes) + "\n" if notes else ""


def comparison_guidance(turn: TurnState) -> str:
    notes = []
    if turn.completed_reads:
        names = ", ".join(sorted({name for name, _ in turn.completed_reads}))
        notes.append(f"本轮已有成功查询 {names}。直接根据工具结果回答，勿重复请求同一查询。")
    if turn.limited:
        notes.append("只核对匹配数量或是否存在，不读取正文，不复述个人资料或标识符。")
    if turn.chat_only_draft:
        notes.append("用户要求在对话里拟稿。直接展示文案，不要调用 email_draft 写入邮箱。")
    if "hotel_search" in turn.successful:
        notes.append(
            "预算是查询条件。仅当实价明确且满足用户上限时才列为符合。“不超过”包括等于，“低于”不包括。"
            "无价格证据的酒店单列为待核实，标题和总结都不得宣称这些酒店在预算内。"
        )
    elif turn.empty_hotel_search:
        notes.append("酒店检索没有取得可核实报价。说明缺少报价，勿猜测房价或补充无来源的替代行程费用。")
    elif "hotel_search" in turn.blocked_counts:
        notes.append("本次没有新增报价。若只追问此前酒店的预算或排序，直接核对上轮已有报价，注明沿用上轮数据。")
    if len(turn.forecasts) == 2:
        (a, left), (b, right) = turn.forecasts.items()
        notes.append("气温逐城逐日分行，行首写城市，数值紧跟所属城市。只对同一日期同一指标比较，温差另列。")
        for day in sorted(left.keys() & right.keys()):
            delta = left[day] - right[day]
            notes.append(
                f"{day} 最高气温 {a} {left[day]}°C，{b} {right[day]}°C。"
                f"两地最高温差 {abs(delta):.1f}°C。"
            )
    return "\n".join(notes) + "\n" if notes else ""


@dataclass(slots=True)
class ModelStep:
    settings: Settings
    router: LLMRouter
    hooks: HookRegistry
    projector: ContextProjector
    compactor: StructuredCompactor

    async def check_budget(self, run: RunState) -> str | None:
        await run.refresh_usage()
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
        *, force: bool = False,
    ) -> tuple[list[dict[str, Any]], ProjectionStats]:
        await run.settle_compaction(stop=force)
        path = await run.tree.get_context_path(run.session_id, run.head)
        if run.step == 1 and not run.last_prompt_tokens:
            for i in range(len(path) - 1, -1, -1):
                meta = path[i].get("meta") or {}
                if meta.get("prompt_tokens") and meta.get("usage_node_count") == i:
                    run.last_prompt_tokens, run.last_usage_node_count = meta["prompt_tokens"], i
                    break
        if run.step == 1 and self.projector.memory_artifacts is not None:
            await self.projector.preload_profile(run.session_id)

        if run.revision:
            path = self.projector.filter_revoked(path, run.revision)
        if self.projector.has_memory(run.session_id) or turn.taint.has_private_data:
            run.memory_dependent = True
        initial_guidance = guidance
        guidance += comparison_guidance(turn)
        if turn.prompt is None and turn.confirmed_actions:
            guidance += (
                "已批准的操作以工具回执为准，勿重复查询或提交已完成的操作。"
                "继续处理尚未完成的请求。若只剩汇总，先确认执行结果，再简述关键证据、限制和待办。"
                "保留用户提供的必要标识，不复述工具原文。\n"
            )
            if run.clock.remaining_ms < 45_000:
                guidance += "剩余时间有限，汇总控制在四句内，每句只保留关键信息。\n"
        if self.projector.profile_provider is not None:
            guidance += await self.projector.profile_provider(run.session_id,turn.prompt or "")
        def project(nodes: list[dict[str, Any]], *, forced=False):
            with traced_span("agent.context_project"):
                return self.projector.project(
                    session_id=run.session_id,
                    branch_nodes=nodes,
                    tools_schema=tools,
                    dynamic_plan=guidance,
                    tainted=turn.taint.tainted,
                    last_usage_tokens=run.last_prompt_tokens,
                    last_usage_node_count=run.last_usage_node_count,
                    skill_directory=turn.skills,
                    unlocked_deferred_tools=sorted(set(run.session.get("unlocked_deferred_tools", [])) & turn.deferred),
                    active_plan_steps=run.session.get("plan_steps"),
                    compaction_hard_ratio=0 if forced else 0.85,
                )

        messages, stats = project(path, forced=force)
        await run.emit(
            "context_projected", step=run.step, stats=stats.to_dict(), taint=turn.taint.to_dict()
        )
        if run.compaction_task and stats.compaction_mode == "blocking":
            await run.settle_compaction(stop=True)
            return await self._project(run, turn, tools, initial_guidance, force=force)
        if not stats.safe_cut_node_id or run.compaction_task:
            if stats.compaction_mode == "blocking" and not stats.safe_cut_node_id:
                turn.emergency = True
                messages = await self.projector.emergency_view(messages, run.session_id)
            return messages, stats
        operation = self.compactor.compact(
            session_id=run.session_id, current_head=run.head,
            safe_cut_node_id=stats.safe_cut_node_id, branch_path=path, run_id=run.run_id,
            prefix_messages=messages[:stats.cut_message_count], prefix_tools=tools,
            prefix_hash=stats.static_prefix_hash, model_override=run.model,
            commit_lock=run.head_lock, revision=run.revision,
        )
        if stats.compaction_mode == "background":
            run.compaction_task = asyncio.create_task(operation, name=f"compact-{run.run_id}")
            return messages, stats
        result = await operation
        if result.committed:
            run.head = result.compaction_node_id
            run.last_prompt_tokens = None
            run.last_usage_node_count = 0
            await run.emit("compaction_committed", **result.to_dict())
            return project(self.projector.filter_revoked(
                await run.tree.get_context_path(run.session_id, run.head), run.revision
            ))
        return messages, stats

    async def request(self, run: RunState, turn: TurnState, guidance: str) -> LLMResponse:
        tools = turn.tools
        if turn.directory:
            guidance += "\n延迟工具目录（仅作索引，请先 tool_search，再 call_deferred_tool）：\n" + turn.directory + "\n"
        messages, stats = await self._project(run, turn, tools, guidance)
        # 必须在完整回答通过事实和脱敏闸门后才向外发布，避免跨分片泄露。
        for attempt in range(2):
            try:
                with traced_span("agent.model_request"):
                    response = await self.router.stream_chat(
                        messages=messages, tools=tools, session_id=run.session_id, run_id=run.run_id,
                        tier="main", model_override=run.model, prefix_hash=stats.static_prefix_hash,
                        on_token=None, on_reasoning=None, cancel_event=run.controller.cancel_event,
                    )
                break
            except Exception as exc:
                if attempt or not is_context_error(exc):
                    raise
                before = run.head
                messages, stats = await self._project(run, turn, tools, guidance, force=True)
                if before == run.head and not turn.emergency:
                    turn.emergency = True
                    messages = await self.projector.emergency_view(messages, run.session_id)
        run.last_prompt_tokens = None if response.prompt_estimated else response.usage.prompt_tokens or None
        run.last_usage_node_count = stats.total_nodes_in_path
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
