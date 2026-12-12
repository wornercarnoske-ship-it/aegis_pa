from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import uuid
from contextlib import AsyncExitStack
from typing import Any

from sqlalchemy import select

from aegis_pa.config import Settings
from aegis_pa.db.models import ActionExecutionRecord, RunExecutionRecord
from aegis_pa.harness.delivery import DeliveryOutboxManager
from aegis_pa.harness.hitl import HITLApprovalManager, TaskCancelledError
from aegis_pa.harness.observability import (
    ctx_run_id,
    ctx_session_id,
    traced_span,
)
from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.infra.worker_pool import DistributedTaskBroker
from aegis_pa.llm.router import LLMRouter
from aegis_pa.runtime.answer_step import (
    _detect_missing_required_tool as _detect_missing_required_tool,
)
from aegis_pa.runtime.answer_step import accept_answer
from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.compaction import StructuredCompactor
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.continuations import ContinuationDispatcher, stage_continuation
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.hooks import (
    HookRegistry,
    create_default_hook_registry,
)
from aegis_pa.runtime.model_step import ModelStep, dynamic_guidance
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.run_lifecycle import RunLifecycle
from aegis_pa.runtime.run_results import close_reservation
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tool_step import ToolStep
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.security.google_oauth import GoogleOAuthManager

logger = logging.getLogger(__name__)


class AgentRuntime:
    """Double-Loop Agent Harness Runtime.

    - Outer Loop: processes follow-up queued turns sequentially
    - Inner Loop: LLM stream -> truncation wall -> steering check -> 3-stage tool pipeline -> doom-loop guard -> post-gate
    - Publishes every lifecycle event to Redis Stream for resumable Web Workbench SSE
    """

    def __init__(
        self,
        *,
        settings: Settings,
        tree_store: SessionTreeStore,
        projector: ContextProjector,
        tool_registry: ToolRegistry,
        llm_router: LLMRouter,
        redis_cp: RedisControlPlane,
        hitl_manager: HITLApprovalManager | None = None,
        google_oauth: GoogleOAuthManager | None = None,
        hooks: HookRegistry | None = None,
        compactor: StructuredCompactor | None = None,
        capability_registry: CapabilityRegistry | None = None,
        delivery_outbox: DeliveryOutboxManager | None = None,
        task_broker: DistributedTaskBroker | None = None,
        instance_id: str | None = None,
    ) -> None:
        self.settings = settings
        self.tree_store = tree_store
        self.projector = projector
        self.tool_registry = tool_registry
        self.llm_router = llm_router
        self.redis_cp = redis_cp
        self.hitl_manager = hitl_manager
        self.google_oauth = google_oauth
        self.hooks = hooks or create_default_hook_registry()
        self.compactor = compactor or StructuredCompactor(
            tree_store=tree_store, llm_router=llm_router
        )
        self.capability_registry = capability_registry
        self.delivery_outbox = delivery_outbox or DeliveryOutboxManager(tree_store.db, redis_cp)
        self.task_broker = task_broker
        self.continuations = ContinuationDispatcher(
            tree_store.db,
            self.dispatch_turn,
            settings,
        )
        self.owner_host = socket.gethostname()
        self.instance_id = instance_id or f"{self.owner_host}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._active_runs: dict[str, ActiveRunController] = {}

    def get_active_run(self, session_id: str) -> ActiveRunController | None:
        return self._active_runs.get(session_id)

    async def inject_steering(self, session_id: str, content: str) -> bool:
        ctrl = self._active_runs.get(session_id)
        if ctrl is not None:
            await ctrl.steering_queue.put(content)
            await self.redis_cp.publish_event(
                session_id,
                "steering_queued",
                {"run_id": ctrl.run_id, "content": content},
            )
            return True
        remote = await self.redis_cp.get_active_run_meta(session_id)
        if remote is not None:
            await self.redis_cp.publish_control_signal(session_id, "steer", {"content": content})
            await self.redis_cp.publish_event(
                session_id,
                "steering_queued",
                {"run_id": remote.get("run_id"), "content": content, "remote_routed": True},
            )
            return True
        return False

    async def enqueue_followup(self, session_id: str, content: str) -> bool:
        ctrl = self._active_runs.get(session_id)
        if ctrl is not None:
            await ctrl.followup_queue.put(content)
            await self.redis_cp.publish_event(
                session_id,
                "followup_queued",
                {"run_id": ctrl.run_id, "content": content},
            )
            return True
        remote = await self.redis_cp.get_active_run_meta(session_id)
        if remote is not None:
            await self.redis_cp.publish_control_signal(session_id, "followup", {"content": content})
            await self.redis_cp.publish_event(
                session_id,
                "followup_queued",
                {"run_id": remote.get("run_id"), "content": content, "remote_routed": True},
            )
            return True
        return False

    async def cancel_run(self, session_id: str) -> bool:
        ctrl = self._active_runs.get(session_id)
        if ctrl is not None:
            ctrl.cancel_event.set()
            await self.redis_cp.publish_event(
                session_id,
                "run_cancelling",
                {"run_id": ctrl.run_id},
            )
            return True
        remote = await self.redis_cp.get_active_run_meta(session_id)
        if remote is not None:
            await self.redis_cp.publish_control_signal(session_id, "cancel", {})
            await self.redis_cp.publish_event(
                session_id,
                "run_cancelling",
                {"run_id": remote.get("run_id"), "remote_routed": True},
            )
            return True
        return False

    async def is_session_running(self, session_id: str) -> tuple[bool, str | None]:
        """Check both local in-process active runs and distributed Redis active run registry."""
        local = self._active_runs.get(session_id)
        if local is not None:
            return True, local.run_id
        remote = await self.redis_cp.get_active_run_meta(session_id)
        if remote is not None:
            return True, str(remote.get("run_id") or "")
        return False, None

    async def dispatch_turn(
        self,
        *,
        session_id: str,
        user_message: str | None,
        parent_node_id: str | None = None,
        model_override: str | None = None,
        deadline_ms: int | None = None,
        deadline: Deadline | None = None,
        queue_class: str = "interactive",
        plan: ExecutionPlan | None = None,
        run_id: str | None = None,
        suspension_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        clock = deadline or Deadline.start(
            deadline_ms if deadline_ms is not None else self.settings.harness_default_deadline_ms
        )
        payload = {
            "user_message": user_message,
            "parent_node_id": parent_node_id,
            "model_override": model_override,
            "deadline_ms": deadline_ms,
            "preflight_plan": plan.to_dict() if plan else None,
            "suspension_ids": suspension_ids or [],
        }
        if self.task_broker is None:
            return await self.run_turn(
                session_id=session_id, run_id=run_id, deadline=clock, **payload
            )
        # Task spawns and continuations already have a durable reservation.
        # Direct queued turns also need a row for owner-scoped backlog and expiry.
        payload["deadline_ms"] = clock.remaining_ms
        payload["deadline_at"] = clock.expires_at
        direct = run_id is None
        if direct:
            run_id = await self.continuations.reserve_turn(session_id, clock)
        if not clock.remaining_ms:
            return await self.expire_run(session_id, run_id)
        try:
            job = await self.task_broker.enqueue(
                job_type="resume_approvals" if user_message is None else "run_turn",
                session_id=session_id,
                job_id=run_id,
                queue_class=queue_class,
                payload=payload,
            )
        except Exception:
            if direct:
                await self.fail_reservation(session_id, run_id, "failed")
            raise
        return {
            "status": "run_queued",
            "session_id": session_id,
            "job_id": job.job_id,
            "run_id": job.job_id,
        }

    async def run_turn(
        self,
        *,
        session_id: str,
        user_message: str | None,
        parent_node_id: str | None = None,
        model_override: str | None = None,
        deadline_ms: int | None = None,
        deadline: Deadline | None = None,
        selected_domains: list[str] | None = None,
        preflight_plan: ExecutionPlan | dict[str, Any] | None = None,
        run_id: str | None = None,
        suspension_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Run (or resume after HITL approvals) a Double-Loop agent turn protected by per-session Lane Lock."""
        run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
        tok_sess = ctx_session_id.set(session_id)
        tok_run = ctx_run_id.set(run_id)
        controller = ActiveRunController(run_id=run_id, session_id=session_id)

        clock = deadline or Deadline.start(
            deadline_ms if deadline_ms is not None else self.settings.harness_default_deadline_ms
        )
        try:
            async with AsyncExitStack() as resources:
                if not clock.remaining_ms:
                    return await self.expire_run(session_id, run_id)
                try:
                    async with clock.timeout():
                        await resources.enter_async_context(
                            self.redis_cp.lane_lock(
                                session_id, acquire_timeout=clock.remaining_ms / 1000
                            )
                        )
                except TimeoutError:
                    return await self.expire_run(session_id, run_id)
                if not clock.remaining_ms:
                    return await self.expire_run(session_id, run_id)
                self._active_runs[session_id] = controller
                with traced_span("agent.run_turn", {"session.id": session_id, "run.id": run_id}):
                    return await self._execute_double_loop(
                        controller=controller,
                        initial_message=user_message,
                        explicit_parent_id=parent_node_id,
                        model_override=model_override,
                        deadline=clock,
                        selected_domains=selected_domains,
                        preflight_plan=preflight_plan,
                        suspension_ids=suspension_ids or [],
                    )
        finally:
            if self._active_runs.get(session_id) is controller:
                self._active_runs.pop(session_id, None)
            ctx_session_id.reset(tok_sess)
            ctx_run_id.reset(tok_run)

    async def resume_after_approvals(self, session_id: str) -> dict[str, Any]:
        """Resume the loop cleanly after all pending W2 HITL approvals for the turn are resolved."""
        return await self.dispatch_turn(session_id=session_id, user_message=None)

    async def resume_interrupted_run(self, session_id: str) -> dict[str, Any]:
        """Only the latest interrupted run can be resumed, once, after recovery."""
        async with self.tree_store.db.session() as sess:
            session = await self.tree_store.lock_session(sess, session_id)
            if session is None:
                raise KeyError(session_id)
            previous = await sess.scalar(
                select(RunExecutionRecord)
                .where(
                    RunExecutionRecord.session_id == session_id,
                    RunExecutionRecord.tenant_id == session.tenant_id,
                    RunExecutionRecord.user_id == session.user_id,
                )
                .order_by(RunExecutionRecord.started_at.desc(), RunExecutionRecord.run_id.desc())
                .limit(1)
            )
            if (
                not previous
                or previous.status != "INTERRUPTED"
                or session.task_status == "CANCELLED"
            ):
                raise ValueError("没有可继续的中断任务")
            unresolved = await sess.scalar(
                select(ActionExecutionRecord.action_id)
                .where(
                    ActionExecutionRecord.session_id == session_id,
                    ActionExecutionRecord.turn_id.startswith(
                        f"{previous.run_id}_s", autoescape=True
                    ),
                    ActionExecutionRecord.status.in_(
                        ("PENDING_APPROVAL", "EXECUTING", "FAILED_NEEDS_REVIEW")
                    ),
                )
                .limit(1)
            )
            if unresolved:
                raise ValueError("请先确认该会话尚未完成的操作")
            resume_id = await stage_continuation(
                sess, session_id=session_id, previous_run_id=previous.run_id
            )
        if not resume_id:
            raise ValueError("任务已取消")
        return await self.continuations.deliver(resume_id)

    async def resolve_approval(
        self,
        action_id: str,
        *,
        decision: str = "approve",
        edited_args: dict[str, Any] | None = None,
        reason: str = "",
        auto_resume: bool = False,
        defer_resume: bool = False,
    ) -> dict[str, Any]:
        """Resolve a pending HITL approval and persist its tool_result node into SessionTreeStore.

        Single source of truth shared by both Web API routes and standalone AegisHarness SDK,
        guaranteeing `approve()` + `resume()` delivers real tool execution receipts identically.
        """
        if self.hitl_manager is None:
            raise RuntimeError("HITLApprovalManager is not configured on this runtime")

        existing = await self.hitl_manager.get_action(action_id)
        if existing is None:
            raise KeyError(f"Action not found: {action_id}")

        session_id = existing["session_id"]
        # Do not decide the first card before its sibling cards have been persisted.
        if (await self.is_session_running(session_id))[0]:
            async with self.redis_cp.lane_lock(session_id, acquire_timeout=180):
                pass
        if decision == "approve":
            updated = await self.hitl_manager.approve_and_execute(
                action_id, edited_args=edited_args, auto_resume=auto_resume
            )
        elif decision == "reject":
            updated = await self.hitl_manager.reject_action(
                action_id, reason=reason or "用户拒绝执行", auto_resume=auto_resume
            )
        else:
            raise ValueError(f"Unsupported HITL decision: {decision}")
        is_replay = bool(updated.get("idempotent_replay"))
        resume_id = updated.pop("resume_run_id", None)
        pending_remaining = updated.pop("pending_remaining")
        tool_result_node = updated.pop("tool_result_node")
        if tool_result_node is not None:
            if not self.tree_store.stateless_mode:
                self.tree_store._append_jsonl(tool_result_node)
            await self.redis_cp.publish_event(
                session_id,
                "node_created",
                {"action_id": action_id, "node": tool_result_node},
            )

        await self.redis_cp.publish_event(
            session_id,
            "approval_resolved",
            {"action": updated, "decision": decision, "idempotent_replay": is_replay},
        )

        resumed_run: dict[str, Any] | None = None
        if resume_id and not defer_resume:
            resumed_run = await self.continuations.deliver(resume_id)

        return {
            "action": updated,
            "idempotent_replay": is_replay,
            "tool_result_node": tool_result_node,
            "pending_remaining": pending_remaining,
            "resumed_run": resumed_run,
            "resume_run_id": resume_id,
        }

    async def expire_run(
        self, session_id: str, run_id: str, *, queued: bool = False
    ) -> dict[str, Any]:
        return await self.fail_reservation(
            session_id,
            run_id,
            "timed_out" if queued else "deadline_exceeded",
            create_missing=True,
        )

    async def fail_reservation(
        self,
        session_id: str,
        run_id: str,
        status: str,
        *,
        create_missing: bool = False,
    ) -> dict[str, Any]:
        result, changed = await close_reservation(
            self.tree_store.db,
            session_id,
            run_id,
            status,
            create_missing=create_missing,
        )
        if changed:
            task = await self.tree_store.get_session(session_id)
            if task and task["session_kind"] == "task":
                await self.delivery_outbox.finish_task(self.tree_store, task, result)
            if result["run_status"] == "TIMED_OUT":
                await self.redis_cp.publish_event(session_id, "run_done", result)
        return result

    async def _resolve_tools_schema(
        self, selected_domains: list[str] | None = None
    ) -> list[dict[str, Any]]:
        if selected_domains == []:
            return []
        granted_caps: dict[str, bool] | None = None
        if self.google_oauth is not None:
            st = await self.google_oauth.get_status()
            if st.connected:
                granted_caps = st.capabilities
        if self.capability_registry is not None and selected_domains:
            return self.capability_registry.resolve_tools_for_domains(
                selected_domains,
                granted_google_caps=granted_caps,
                local_sandbox_enabled=self.settings.enable_local_mail_cal_sandbox,
            )
        return self.tool_registry.openai_schemas(
            granted_google_caps=granted_caps,
            local_sandbox_enabled=self.settings.enable_local_mail_cal_sandbox,
        )

    async def _execute_double_loop(
        self,
        *,
        controller: ActiveRunController,
        initial_message: str | None,
        explicit_parent_id: str | None,
        suspension_ids: list[str],
        model_override: str | None,
        deadline: Deadline,
        selected_domains: list[str] | None = None,
        preflight_plan: ExecutionPlan | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session_id = controller.session_id
        session_meta = await self.tree_store.get_session(session_id)
        if session_meta is None:
            raise KeyError(f"Session not found: {session_id}")

        if initial_message is None and not preflight_plan:
            async with self.tree_store.db.session() as sess:
                previous = await sess.scalar(
                    select(RunExecutionRecord)
                    .where(
                        RunExecutionRecord.session_id == session_id,
                    )
                    .order_by(RunExecutionRecord.started_at.desc())
                    .limit(1)
                )
                if previous and previous.status == "AWAITING_APPROVAL" and previous.plan_json:
                    preflight_plan = json.loads(previous.plan_json)
        if isinstance(preflight_plan, ExecutionPlan):
            preflight_plan = preflight_plan.to_dict()
        task_plan = (
            ExecutionPlan.from_dict(preflight_plan)
            if preflight_plan and "route" in preflight_plan
            else None
        )
        if task_plan:
            selected_domains = task_plan.selected_domains
        run = RunState(
            controller=controller,
            tree=self.tree_store,
            redis=self.redis_cp,
            session=session_meta,
            model=model_override or session_meta.get("model_override"),
            limit_ms=deadline.remaining_ms,
            clock=deadline,
            head=explicit_parent_id
            if explicit_parent_id is not None
            else session_meta.get("active_head_id"),
            domains=selected_domains,
            plan=task_plan,
            suspension_ids=suspension_ids,
        )
        lifecycle = RunLifecycle(
            run,
            self.owner_host,
            self.instance_id,
            run.model or self.settings.model_main_name,
            self.delivery_outbox,
        )
        if prior := await lifecycle.claim(preflight_plan):
            return prior
        return await self._drive_run(lifecycle, initial_message, dynamic_guidance(preflight_plan))

    async def _drive_run(
        self,
        lifecycle: RunLifecycle,
        message: str | None,
        guidance: str,
    ) -> dict[str, Any]:
        """Share one lease and one budget across all follow-ups, with fresh state for each."""
        run = lifecycle.run
        model = ModelStep(
            self.settings, self.llm_router, self.hooks, self.projector, self.compactor
        )
        tools = ToolStep(
            self.tool_registry,
            self.hooks,
            self.hitl_manager,
            self._resolve_tools_schema if self.capability_registry else None,
        )
        turn = TurnState(message, run.domains, [])
        budget = run.controller.budget = run.clock.timeout()
        try:
            if not run.clock.remaining_ms:
                return await lifecycle.finish("deadline_exceeded", turn)
            async with AsyncExitStack() as resources:
                try:
                    async with budget:
                        await resources.enter_async_context(lifecycle.active(message))
                        while True:
                            status = await self._run_turn_steps(
                                lifecycle, turn, model, tools, guidance
                            )
                            if status != "completed" or run.controller.cancel_event.is_set():
                                break
                            if run.controller.followup_queue.empty():
                                break
                            next_message = run.controller.followup_queue.get_nowait()
                            await run.emit("followup_started", content=next_message)
                            turn = TurnState(next_message, run.domains, [])
                except TimeoutError:
                    if not budget.expired():
                        raise
                    status = "deadline_exceeded"
                except TaskCancelledError:
                    status = "cancelled"
                # Complete the checkpoint outside the model timeout; delivery is
                # idempotent and can be recovered independently after that commit.
                return await lifecycle.finish(status, turn)
        except asyncio.CancelledError:
            await lifecycle.checkpoint("CANCELLED")
            raise
        except Exception as exc:
            logger.exception("Agent run failed: %s", exc)
            await lifecycle.fail(exc)
            raise

    async def _run_turn_steps(
        self,
        lifecycle: RunLifecycle,
        turn: TurnState,
        model: ModelStep,
        tools: ToolStep,
        guidance: str,
    ) -> str:
        """A step returns a terminal status or requests the next model call."""
        run = lifecycle.run
        await self._open_turn(run, turn)
        for step in range(1, self.settings.harness_max_turns + 1):
            run.step = step
            if not await lifecycle.checkpoint():
                return "interrupted"
            if run.controller.cancel_event.is_set():
                return "cancelled"
            if aborted := await model.check_budget(run):
                return aborted
            response = await model.request(run, turn, guidance)
            if response.finish_reason == "cancelled" or run.controller.cancel_event.is_set():
                return "cancelled"
            if response.tool_calls:
                status = await tools.execute(run, turn, response)
            else:
                status = await accept_answer(
                    run, turn, response, hooks=self.hooks, router=self.llm_router
                )
            if status is not None:
                return status
        return "step_budget_exceeded"

    async def _open_turn(self, run: RunState, turn: TurnState) -> None:
        if turn.prompt is not None:
            await run.append(
                announce=True,
                node_type="user",
                role="user",
                content=turn.prompt,
                provenance="owner_direct",
            )
        recent = await run.tree.get_recent_branch(run.session_id, run.head, limit=8)
        for node in recent:
            source = str(node.get("provenance") or "")
            if (
                source in TurnTaintState.PRIVATE_PROVENANCES
                or source in TurnTaintState.UNTRUSTED_PROVENANCES
            ):
                turn.taint.record_source(source, str(node.get("content") or "")[:1000])
        turn.tools = await self._resolve_tools_schema(turn.domains)
