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
from aegis_pa.infra.queue_backend import TaskQueueBackend, delivery_guard, require_delivery
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.router import LLMResponse, LLMRouter
from aegis_pa.runtime.answer_step import (
    _detect_missing_required_tool as _detect_missing_required_tool,
)
from aegis_pa.runtime.answer_step import accept_answer, is_text_only_review
from aegis_pa.runtime.approval_dialog import requests_draft_send
from aegis_pa.runtime.budget import BudgetExceeded, budget_scope
from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.compaction import StructuredCompactor, extract_entity_anchors
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.continuations import ContinuationDispatcher, approval_plan, stage_continuation
from aegis_pa.runtime.deadline import (
    Deadline,
    DeadlineExceeded,
    ResponseHeaderTimeout,
    deadline_scope,
)
from aegis_pa.runtime.hooks import (
    HookRegistry,
    create_default_hook_registry,
)
from aegis_pa.runtime.model_step import ModelStep, dynamic_guidance
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.public_review import brief_request
from aegis_pa.runtime.resident_actions import permitted_tools
from aegis_pa.runtime.run_lifecycle import RunLifecycle
from aegis_pa.runtime.run_results import close_reservation
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.runtime.session_tree import SessionTreeStore, SteeringPending
from aegis_pa.runtime.tool_step import ToolStep
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.tenancy import get_tenant_context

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
        task_broker: TaskQueueBackend | None = None,
        instance_id: str | None = None,
    ) -> None:
        self.settings = settings
        self.journal = None
        self.subagent_dispatcher = None
        self.tree_store = tree_store
        self.projector = projector
        self.tool_registry = tool_registry
        self.llm_router = llm_router
        self.redis_cp = redis_cp
        self.hitl_manager = hitl_manager
        self.google_oauth = google_oauth
        self.tool_registry.visibility = self._tool_visibility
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
        remote = None if ctrl else await self.redis_cp.get_active_run_meta(session_id)
        run_id = ctrl.run_id if ctrl else (remote or {}).get("run_id")
        if not run_id:
            run_id = await self.tree_store.get_queued_task_run_id(session_id)
        if not run_id:
            return False
        key = await self.tree_store.enqueue_steering(session_id, content, run_id)
        await self.redis_cp.publish_control_signal(session_id, "steer", {"id": key, "run_id": run_id})
        await self.redis_cp.publish_event(session_id, "steering_queued", {"id": key, "run_id": run_id})
        return True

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

    async def cancel_run(self, session_id: str, *, with_receipt: bool = False) -> bool | dict[str, Any]:
        manager = self.hitl_manager or HITLApprovalManager(self.tree_store.db, self.tool_registry)
        controller = self.get_active_run(session_id)
        active, run_id = await self.is_session_running(session_id)
        receipt = await manager.cancel_run(session_id, run_id=run_id)
        receipt["signalled"] = receipt["cancelled"] and active and await self._signal_cancel(session_id, run_id)
        if receipt["cancelled"] and active:
            try:
                async with asyncio.timeout(2.5):
                    if controller:
                        await controller.stopped.wait()
                    else:
                        while (await self.is_session_running(session_id))[1] == run_id:
                            await asyncio.sleep(0.03)
            except TimeoutError:
                receipt.update(aborted_read_steps=False, stopping=True)
            else:
                receipt.update(aborted_read_steps=True, stopping=False)
                await manager.confirm_cancel(session_id)
        return receipt if with_receipt else receipt["cancelled"]

    async def _signal_cancel(self, session_id: str, run_id: str | None) -> bool:
        ctrl = self._active_runs.get(session_id)
        if ctrl is not None and ctrl.run_id == run_id:
            ctrl.cancel_event.set()
            await self.redis_cp.publish_event(
                session_id,
                "run_cancelling",
                {"run_id": ctrl.run_id},
            )
            return True
        remote = await self.redis_cp.get_active_run_meta(session_id)
        if remote is not None and remote.get("run_id") == run_id:
            await self.redis_cp.publish_control_signal(session_id, "cancel", {"run_id": run_id})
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
            run_id = await self.continuations.reserve_turn(session_id, clock, resume=user_message is None)
        if not clock.remaining_ms:
            return await self.expire_run(session_id, run_id)
        if user_message is not None:
            job_type = "run_turn"
        elif plan and plan.subagent_synthesis_only:
            job_type = "resume_subagents"
        else:
            job_type = "resume_approvals"
        try:
            job = await self.task_broker.enqueue(
                job_type=job_type,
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
        result = None
        try:
            async with AsyncExitStack() as resources:
                resources.enter_context(deadline_scope(clock))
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
                await require_delivery()
                self._active_runs[session_id] = controller
                with traced_span("agent.run_turn", {"session.id": session_id, "run.id": run_id}):
                    result = await self._execute_double_loop(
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
            controller.stopped.set()
            if controller.cancel_event.is_set() and self.hitl_manager:
                await self.hitl_manager.confirm_cancel(session_id)
            ctx_session_id.reset(tok_sess)
            ctx_run_id.reset(tok_run)
        # Side A of two-sided handshake: after releasing lane_lock, immediately check if children already finished.
        if (
            result is not None
            and result.get("status") in {"awaiting_subagents", "awaiting_approval"}
            and self.subagent_dispatcher is not None
        ):
            await self.subagent_dispatcher.try_resume_parent_run(session_id, run_id)
        return result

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
        error_text: str = "",
    ) -> dict[str, Any]:
        result, changed = await close_reservation(
            self.tree_store.db,
            session_id,
            run_id,
            status,
            create_missing=create_missing,
            error_text=error_text,
        )
        if changed:
            task = await self.tree_store.get_session(session_id)
            if task and task["session_kind"] == "task":
                await self.delivery_outbox.finish_task(self.tree_store, task, result)
            if result["run_status"] == "TIMED_OUT" or error_text:
                await self.redis_cp.publish_event(session_id, "run_done", result)
        return result

    async def _tool_visibility(self) -> dict[str, Any]:
        status = await self.google_oauth.get_status() if self.google_oauth else None
        return {
            "granted_google_caps": status.capabilities if status and status.connected else {},
            "local_sandbox_enabled": self.settings.enable_local_mail_cal_sandbox,
        }

    async def _resolve_tools_schema(
        self, selected_domains: list[str] | None = None
    ) -> list[dict[str, Any]]:
        return self.tool_registry.openai_schemas(**await self._tool_visibility())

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
                raw_plan = await approval_plan(sess, session_id, current_run_id=controller.run_id)
                if raw_plan:
                    preflight_plan = json.loads(raw_plan)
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
            revision=await self.projector.memory_revision(),
            limit_ms=deadline.remaining_ms,
            clock=deadline,
            head=explicit_parent_id
            if explicit_parent_id is not None
            else session_meta.get("active_head_id"),
            domains=selected_domains,
            plan=task_plan,
            suspension_ids=suspension_ids,
            suspend_subagents=bool(
                self.task_broker is not None
                and self.subagent_dispatcher is not None
                and self.subagent_dispatcher.pool.broker is not None
            ),
            max_tokens=self.settings.harness_max_tokens_per_run,
        )
        # A revoked delivery may return to the same process. Give every claim
        # a distinct database owner so abandoned runs can expire there too.
        owner = self.instance_id
        if delivery_guard.get() is not None:
            owner = f"{owner[:60]}:{uuid.uuid4().hex}"
        lifecycle = RunLifecycle(
            run,
            self.owner_host,
            owner,
            run.model or self.settings.model_main_name,
            self.delivery_outbox,
        )
        if prior := await lifecycle.claim(preflight_plan, continuing=initial_message is None):
            return prior
        if run.is_task:
            steps = run.session.get("plan_steps", [])
            if not any(s["status"] == "running" for s in steps):
                if pending := next((s for s in steps if s["status"] == "pending"), None):
                    await run.replan([{"id": pending["id"], "status": "running"}])
        with budget_scope(run.budget_id), deadline_scope(run.clock):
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
        turn = TurnState(
            message,
            run.domains,
            [],
            resolved_entity=run.plan.resolved_entity if run.plan else None,
        )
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
                            # Reset turn-scoped plan, handoff, suspension, and answer state for queued follow-up.
                            run.plan = None
                            run.domains = None
                            run.handoff = None
                            run.suspension_ids = []
                            run.answer = None
                            run.evidence = {"status": "skipped"}
                            guidance = ""
                            turn = TurnState(next_message, run.domains, [])
                except BudgetExceeded as exc:
                    status = str(exc)
                except DeadlineExceeded as exc:
                    run.deadline_outcome = exc.outcome
                    status = "deadline_exceeded"
                except TimeoutError:
                    if not budget.expired():
                        raise
                    status = "deadline_exceeded"
                except TaskCancelledError:
                    status = "cancelled"
                await run.settle_compaction(stop=True)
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
        finally:
            await run.settle_compaction(stop=True)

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
        # An accepted plan is not an authorization lease. Recheck the queued
        # owner's grants before opening the model turn, including on redelivery.
        if run.is_task and turn.prompt and self.capability_registry and run.domains:
            gated = [
                key for key in run.domains
                if (domain := self.capability_registry.get_domain(key))
                and domain.required_google_capability
            ]
            if gated:
                visibility = await self._tool_visibility()
                if any(
                    self.capability_registry.assess_domain(key, **visibility)["availability"] == "needs_auth"
                    for key in gated
                ):
                    return "authorization_revoked"
        await self._open_turn(run, turn)
        for step in range(1, self.settings.harness_max_turns + 1):
            run.step = step
            turn.receipt_answer = ""
            if not await lifecycle.checkpoint():
                return "interrupted"
            if run.controller.cancel_event.is_set():
                return "cancelled"
            if await run.apply_steering():
                turn.completed_reads.clear()
            if aborted := await model.check_budget(run):
                return aborted
            brief = brief_request(run, turn, self.tool_registry) if step == 1 and run.is_task else None
            if brief is not None:
                response = brief
            elif step == 1 and run.plan and run.plan.time_conversion and turn.prompt:
                from aegis_pa.llm.router import ToolCallItem

                spec = self.tool_registry.builtin("datetime_calc")
                if not spec or spec.risk_level != "R0" or self.tool_registry.get_spec("datetime_calc") is not spec:
                    return "grounding_failed"
                response = LLMResponse(tool_calls=[
                    ToolCallItem("convert_" + run.run_id, "datetime_calc", json.dumps(run.plan.time_conversion))
                ], finish_reason="tool_calls",model="local-time")
            elif run.plan and run.plan.team and turn.prompt and step == 1:
                from aegis_pa.runtime.team_turn import team_response

                try:
                    response = await team_response(self.journal, run, turn)
                except TimeoutError:
                    return "deadline_exceeded"
            else:
                from aegis_pa.runtime.agent_pool import until_cancelled

                try:
                    response = await until_cancelled(
                        model.request(run, turn, guidance), run.controller.cancel_event.wait()
                    )
                except TimeoutError as timeout:
                    fallback = ""
                    if (not run.is_task and turn.successful and not turn.failed_notes
                            and not turn.confirmed_actions and not turn.limited
                            and run.clock.remaining_ms > 350 and not run.controller.cancel_event.is_set()):
                        from aegis_pa.runtime.receipt_evidence import timed_receipt

                        recent = await run.tree.get_recent_branch(run.session_id, run.head, limit=32)
                        fallback = timed_receipt(turn.prompt or "", recent, turn.successful)
                    if fallback:
                        response = LLMResponse(content=fallback, model="verified-receipt")
                        turn.receipt_answer = fallback
                    elif not isinstance(timeout, ResponseHeaderTimeout):
                        raise
                    else:
                        # Only a failed first generation can use the next normal loop step.
                        # Recheck the original deadline, budget, cancellation and steering.
                        if (step != 1 or step >= self.settings.harness_max_turns
                                or run.clock.remaining_ms < 15_000 or turn.successful
                                or turn.confirmed_actions):
                            raise
                        if run.revision != await self.projector.memory_revision():
                            return "source_changed"
                        await run.emit("harness_guard", guard="model_header_timeout", step=step,
                                       message="模型服务未及时响应，正在原时限内重试一次。")
                        continue
                if response is None:
                    return "cancelled"
            if run.revision != await self.projector.memory_revision():
                return "source_changed"
            if response.finish_reason == "cancelled" or run.controller.cancel_event.is_set():
                return "cancelled"
            if await run.apply_steering():
                continue
            try:
                if response.tool_calls and not is_text_only_review(run, turn):
                    if turn.evidence_retries:
                        # Verification permits a rewrite only. Do not run
                        # additional calls even if a model ignores tools=[].
                        return "grounding_failed"
                    status = await tools.execute(run, turn, response)
                    if (
                        status is None
                        and not turn.receipt_answer
                        and self.settings.harness_max_turns >= 3
                        and step == self.settings.harness_max_turns - 1
                    ):
                        await run.correction(
                            "[Harness Budget Notice] 仅剩最后 1 步执行预算，请勿再调用工具，"
                            "请直接基于已有工具结果给出完整、简洁的最终答复，并说明未完成或受限项。"
                        )
                    if status is not None:
                        return status
                    if not turn.receipt_answer:
                        continue
                    response = LLMResponse(content=turn.receipt_answer, model="verified-receipt")
                status = await accept_answer(
                    run,
                    turn,
                    response,
                    hooks=self.hooks,
                    router=self.llm_router,
                    projector=self.projector,
                    can_retry=step < self.settings.harness_max_turns,
                )
            except SteeringPending:
                continue
            if status is not None:
                return status
        return "step_budget_exceeded"

    async def _confirmed_actions(self, run: RunState) -> list[str]:
        """Carry committed receipts through approval resume without echoing private payloads."""
        from aegis_pa.runtime.public_search import public_text
        from aegis_pa.runtime.read_evidence import limited_request

        pending = []
        branch = await run.tree.get_recent_branch(run.session_id, run.head, limit=64)
        for node in reversed(branch):
            if node["role"] == "user" and node["provenance"] == "owner_direct":
                if limited_request(node["content"]):
                    return []
                anchors = extract_entity_anchors([node])
                break
            if node["role"] == "assistant" and not node.get("tool_calls"):
                return []
            meta = node.get("meta") or {}
            if (node["role"] == "tool" and node["provenance"] in {"harness_hitl", "crash_recovery"}
                    and meta.get("hitl_decision") == "approve" and meta.get("action_id")):
                pending.append(node)
        else:
            return []
        receipts = []
        for node in reversed(pending):
            row = await self.hitl_manager.get_action(node["meta"]["action_id"])
            if (not row or row["status"] != "SUCCEEDED" or row["session_id"] != run.session_id
                    or row["tool_call_id"] != node["tool_call_id"] or row["tool_name"] != node["tool_name"]):
                continue
            if row["tool_name"] == "calendar_create_event":
                title = str(row["args"].get("summary") or "")
                # Only share public references explicitly named by the owner and present
                # on the approved event. Never emit a title, attendee list, link or event ID.
                common = [value for value in anchors if value in title and public_text(value)
                          and value.isalnum() and not value.isdecimal()]
                label = "（" + "、".join(common[:3]) + "）" if common else ""
                receipts.append("已创建日程" + label)
            elif row["tool_name"] == "email_send":
                receipts.append("已发送邮件")
        return receipts

    async def _open_turn(self, run: RunState, turn: TurnState) -> None:
        recovering = run.is_task and run.head and run.steering_scope is None
        voice = bool(run.plan and run.plan.voice_origin)
        if run.is_task and not voice and (run.head or not run.plan or not run.plan.should_spawn_task):
            # A clarification or a queued continuation can replace the original plan.
            async with run.tree.db.session() as sess:
                voice = await self.delivery_outbox.is_voice_task(
                    sess, run.session_id, get_tenant_context()
                )
        owner_prompt = turn.prompt or ""
        if turn.prompt is not None:
            user_node = await run.append(
                announce=True,
                node_type="user",
                role="user",
                content=turn.prompt,
                provenance="owner_direct",
                meta={"resident_action": run.plan.resident_action} if run.plan and run.plan.resident_action else None,
            )
            turn.request_id = user_node["id"]
        recent = await run.tree.get_recent_branch(run.session_id, run.head, limit=8)
        if turn.prompt is None:
            if self.hitl_manager:
                turn.confirmed_actions = await self._confirmed_actions(run)
            # Restore approved public terms from the original owner_direct prompt on approval/subagent resume.
            prior_owner = next(
                (n for n in reversed(recent) if n.get("role") == "user" and n.get("provenance") == "owner_direct"),
                None,
            )
            if prior_owner and prior_owner.get("content"):
                from aegis_pa.runtime.public_search import PublicScope, approved_terms

                owner_prompt = str(prior_owner["content"])
                turn.origin_prompt = owner_prompt
                turn.public = PublicScope(approved_terms(owner_prompt))
                turn.public.bind_research(owner_prompt, turn.domains)
            if run.plan and run.plan.subagent_synthesis_only:
                history = await run.tree.get_recent_branch(run.session_id, run.head, limit=32)
                ok_snippets: list[str] = []
                err_notes: list[str] = []
                for node in reversed(history):
                    if node.get("role") == "user" and node.get("provenance") == "owner_direct":
                        if not turn.origin_prompt and node.get("content"):
                            turn.origin_prompt = str(node["content"])
                        break
                    if node.get("role") == "tool" and node.get("tool_name"):
                        tname = str(node["tool_name"])
                        if node.get("tainted"):
                            turn.turn_tainted = True
                        if (node.get("meta") or {}).get("ok"):
                            turn.successful.add(tname)
                            if tname == "dispatch_subagent":
                                from aegis_pa.runtime.subagent import format_subagent_evidence_snippet

                                ok_snippets.append(
                                    format_subagent_evidence_snippet(
                                        node.get("details"), str(node.get("content") or "")
                                    )
                                )
                            else:
                                ok_snippets.append(f"[{tname}] {str(node.get('content') or '')[:2400]}")
                        else:
                            err_notes.append(f"[{tname} FAILED] {str(node.get('content') or '')[:240]}")
                ok_snippets.reverse()
                err_notes.reverse()
                turn.snippets.extend(ok_snippets)
                turn.failed_notes.extend(err_notes)
        if run.is_task and run.plan and run.plan.hotel_refinement is not None:
            from aegis_pa.runtime.public_search import PublicScope, approved_terms

            # The relayed question can contain untrusted options. Use only the task owner’s
            # original hotel query and the parsed correction from the clarification turn.
            filters = run.plan.hotel_refinement
            turn.public = PublicScope(
                approved_terms(run.session.get("task_goal") or ""), hotel_only=True,
                hotel_limit=filters.get("hotel_limit"), hotel_area=filters.get("hotel_area"),
                hotel_budget_state=filters.get("hotel_budget_state", "absent"),
                hotel_stay=filters.get("hotel_stay"), hotel_checkin=filters.get("hotel_checkin"),
            )
        if voice:
            turn.bind_voice_search(
                run.session.get("task_goal") or owner_prompt,
                run.plan.inherited_public_entities if run.plan and run.plan.voice_origin else [],
            )
            if run.plan and run.plan.voice_origin and run.plan.hotel_refinement:
                verified = run.plan.hotel_refinement.get("verified_city")
                if verified:
                    turn.public.bind_hotel_city(verified)
        if turn.prompt is None and turn.public.research_seed:
            # Only successful searches following this owner's utterance count on resume.
            history = recent if prior_owner else await run.tree.get_branch_path(run.session_id, run.head)
            for node in reversed(history):
                if node.get("role") == "user":
                    break
                if (
                    node.get("role") == "tool" and node.get("provenance") == "public_web"
                    and (node.get("meta") or {}).get("ok")
                    and turn.public.is_seed_search(node.get("tool_name"), node.get("details") or {})
                ):
                    turn.public.research_done = True
                    break
        for node in recent:
            source = str(node.get("provenance") or "")
            turn.taint.inherit_node(node)
            if (
                source in TurnTaintState.PRIVATE_PROVENANCES
                or source in TurnTaintState.UNTRUSTED_PROVENANCES
            ):
                snippet = str(node.get("content") or "")[:1500]
                if source in TurnTaintState.PRIVATE_PROVENANCES or source in {"untrusted_email", "untrusted_calendar"}:
                    turn.public.record_private_context(snippet)
        if recovering and turn.public.has_hotel_goal:
            # A worker may lose memory after consuming a correction. Reapply
            # verified entries for the *same* run only, in original order.
            history = await run.tree.get_branch_path(run.session_id, run.head)
            for node in history:
                run.replay_hotel_change(turn.public, node)
            turn.superseded_hotel = turn.public.hotel_revision > 0
        run.steering_scope = turn.public if run.is_task else None
        run.steering_turn = turn if run.is_task else None
        if run.plan and (run.plan.advice_only or run.plan.subagent_synthesis_only):
            turn.tools = []
            turn.deferred = set()
            turn.directory = ""
            turn.skills = ""
            return
        visibility = await self._tool_visibility()
        if (allowed := permitted_tools(run.plan, resuming=turn.prompt is None)) is not None:
            turn.tools = [
                spec.to_openai_schema() for spec in self.tool_registry.list_specs(**visibility)
                if spec.name in allowed and self.tool_registry.builtin(spec.name) is spec
            ]
            return
        turn.tools = self.tool_registry.openai_schemas(**visibility)
        directory = self.tool_registry.deferred_directory(**visibility)
        turn.deferred = {line.partition(":")[0] for line in directory}
        # Resolve this one visible schema on demand for the current turn only.
        # Tool preparation rechecks permission and still requires normal W2 approval.
        if (run.session.get("session_kind") == "main" and "email_send" in turn.deferred
                and requests_draft_send(turn.prompt, recent)):
            send = self.tool_registry.builtin("email_send")
            if (send and self.tool_registry.get_spec("email_send") is send
                    and send.risk_level == "W2" and send.required_google_capability == "gmail_write"):
                turn.tools.append(send.to_openai_schema())
                turn.deferred.remove("email_send")
                directory = [entry for entry in directory if entry.partition(":")[0] != "email_send"]
        turn.directory = "\n".join(directory)
        loader = self.projector.skill_loader
        if loader:
            turn.skills = await loader.directory_summary()
