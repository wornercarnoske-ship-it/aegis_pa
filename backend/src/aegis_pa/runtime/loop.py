from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update

from aegis_pa.config import Settings
from aegis_pa.db.models import RunExecutionRecord, SessionRecord
from aegis_pa.harness.handoff import LastMileHandoffBuilder
from aegis_pa.infra.worker_pool import DistributedTaskBroker
from aegis_pa.harness.delivery import DeliveryOutboxManager
from aegis_pa.harness.hitl import HITLApprovalManager, TaskCancelledError
from aegis_pa.harness.observability import (
    METRIC_RUNS_TOTAL,
    ctx_run_id,
    ctx_session_id,
    current_trace_id,
    traced_span,
)
from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.router import LLMRouter
from aegis_pa.runtime.capabilities import CapabilityRegistry
from aegis_pa.runtime.compaction import StructuredCompactor
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.hooks import (
    FinalAnswerContext,
    HookRegistry,
    ModelCallContext,
    ToolExecContext,
    create_default_hook_registry,
)
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import FinalizedToolResult, PreparedCall, ToolRegistry
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)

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
    for tool_name, prompt_pat in _TOOL_GROUNDING_RULES:
        if tool_name in available_tool_names and prompt_pat.search(user_prompt):
            return tool_name
    return None


@dataclass
class ActiveRunController:
    run_id: str
    session_id: str
    steering_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    followup_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    budget: asyncio.Timeout | None = None
    started_at: float = field(default_factory=time.time)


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
        self.compactor = compactor or StructuredCompactor(tree_store=tree_store, llm_router=llm_router)
        self.capability_registry = capability_registry
        self.delivery_outbox = delivery_outbox or DeliveryOutboxManager(tree_store.db, redis_cp)
        self.task_broker = task_broker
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
        self, *, session_id: str, user_message: str | None, model_override: str | None = None,
        deadline_ms: int | None = None, plan: ExecutionPlan | None = None,
        run_id: str | None = None, suspension_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "user_message": user_message, "model_override": model_override, "deadline_ms": deadline_ms,
            "preflight_plan": plan.to_dict() if plan else None, "suspension_ids": suspension_ids or [],
        }
        if self.task_broker is None:
            return await self.run_turn(session_id=session_id, run_id=run_id, **payload)
        job = await self.task_broker.enqueue(
            job_type="resume_approvals" if user_message is None else "run_turn",
            session_id=session_id, job_id=run_id, payload=payload,
        )
        return {"status": "run_queued", "session_id": session_id, "job_id": job.job_id, "run_id": job.job_id}

    async def run_turn(
        self,
        *,
        session_id: str,
        user_message: str | None,
        parent_node_id: str | None = None,
        model_override: str | None = None,
        deadline_ms: int | None = None,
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

        limit_ms = deadline_ms if deadline_ms is not None else self.settings.harness_default_deadline_ms
        budget = controller.budget = asyncio.timeout(max(limit_ms, 0) / 1000)
        try:
            async with self.redis_cp.lane_lock(session_id), budget:
                self._active_runs[session_id] = controller
                with traced_span("agent.run_turn", {"session.id": session_id, "run.id": run_id}):
                    return await self._execute_double_loop(
                        controller=controller,
                        initial_message=user_message,
                        explicit_parent_id=parent_node_id,
                        model_override=model_override,
                        deadline_ms=limit_ms,
                        selected_domains=selected_domains,
                        preflight_plan=preflight_plan,
                        suspension_ids=suspension_ids or [],
                    )
        except TimeoutError:
            if not budget.expired():
                raise
            result = {"status": "deadline_exceeded", "run_id": run_id, "session_id": session_id}
            task = await self.tree_store.get_session(session_id)
            if task and task["session_kind"] == "task":
                nodes = await self.tree_store.get_branch_path(session_id)
                completed = [n["tool_name"] for n in nodes if n["node_type"] == "tool_result" and n.get("tool_name")]
                result["summary"] = (
                    f"任务超过 {limit_ms / 1000:.1f} 秒预算，已停止执行。"
                    f"已完成步骤：{', '.join(completed) or '初始化阶段'}。请在任务会话中查看记录。"
                )
                await self.delivery_outbox.finish_task(self.tree_store, task, result)
            await self.redis_cp.publish_event(session_id, "run_done", result)
            return result
        finally:
            if self._active_runs.get(session_id) is controller:
                self._active_runs.pop(session_id, None)
            ctx_session_id.reset(tok_sess)
            ctx_run_id.reset(tok_run)

    async def resume_after_approvals(self, session_id: str) -> dict[str, Any]:
        """Resume the loop cleanly after all pending W2 HITL approvals for the turn are resolved."""
        return await self.dispatch_turn(session_id=session_id, user_message=None)

    async def resume_interrupted_run(self, session_id: str) -> dict[str, Any]:
        """Resume an interrupted session cleanly from its repaired checkpoint head node."""
        return await self.dispatch_turn(session_id=session_id, user_message=None)

    async def resolve_approval(
        self,
        action_id: str,
        *,
        decision: str = "approve",
        edited_args: dict[str, Any] | None = None,
        reason: str = "",
        auto_resume: bool = False,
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
        if decision == "approve":
            updated = await self.hitl_manager.approve_and_execute(action_id, edited_args=edited_args)
        elif decision == "reject":
            updated = await self.hitl_manager.reject_action(action_id, reason=reason or "用户拒绝执行")
        else:
            raise ValueError(f"Unsupported HITL decision: {decision}")
        is_replay = bool(updated.get("idempotent_replay"))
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
        if auto_resume and not is_replay and pending_remaining == 0:
            resumed_run = await self.resume_after_approvals(session_id)

        return {
            "action": updated,
            "idempotent_replay": is_replay,
            "tool_result_node": tool_result_node,
            "pending_remaining": pending_remaining,
            "resumed_run": resumed_run,
        }

    async def _checkpoint_run(
        self,
        *,
        run_id: str,
        session_id: str,
        status: str,
        step: int,
        head_node_id: str | None,
        error_text: str = "",
        finished: bool = False,
    ) -> None:
        ctx = get_tenant_context()
        try:
            async with self.tree_store.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                rec = await sess.get(RunExecutionRecord, run_id)
                now_utc = datetime.now(timezone.utc)
                if rec is None:
                    rec = RunExecutionRecord(
                        run_id=run_id,
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        device_id=ctx.device_id,
                        session_id=session_id,
                        status=status,
                        step=step,
                        head_node_id=head_node_id,
                        owner_host=self.owner_host,
                        pid=os.getpid(),
                        owner_instance_id=self.instance_id,
                        error_text=error_text[:500],
                        heartbeat_at=now_utc,
                        finished_at=now_utc if finished else None,
                    )
                    sess.add(rec)
                else:
                    if rec.status != "RUNNING" or rec.owner_instance_id != self.instance_id:
                        return
                    rec.status = status
                    rec.step = step
                    rec.head_node_id = head_node_id
                    rec.owner_host = self.owner_host
                    rec.pid = os.getpid()
                    rec.owner_instance_id = self.instance_id
                    rec.heartbeat_at = now_utc
                    if error_text:
                        rec.error_text = error_text[:500]
                    if finished:
                        rec.finished_at = now_utc
                await sess.flush()
        except Exception:
            logger.exception("Cannot persist run checkpoint %s", run_id)
            raise

    async def fail_reservation(self, session_id: str, run_id: str, status: str) -> None:
        ctx = get_tenant_context()
        async with self.tree_store.db.session() as sess:
            result = await sess.execute(update(RunExecutionRecord).where(
                RunExecutionRecord.run_id == run_id, RunExecutionRecord.session_id == session_id,
                RunExecutionRecord.tenant_id == ctx.tenant_id, RunExecutionRecord.user_id == ctx.user_id,
                RunExecutionRecord.status.in_(("PREPARING", "QUEUED")),
            ).values(status=status.upper(), finished_at=datetime.now(timezone.utc)))
        if result.rowcount:
            task = await self.tree_store.get_session(session_id)
            if task and task["session_kind"] == "task":
                await self.delivery_outbox.finish_task(
                    self.tree_store, task, {"status": status, "run_id": run_id},
                )

    async def _claim_run(
        self, run_id: str, session_id: str, head_id: str | None, plan: dict[str, Any] | None,
    ) -> str | None:
        """Consume a reservation once, even on Redis redelivery after a lost ACK."""
        ctx = get_tenant_context()
        async with self.tree_store.db.session() as sess:
            session = await sess.scalar(select(SessionRecord).where(
                SessionRecord.id == session_id, SessionRecord.tenant_id == ctx.tenant_id,
                SessionRecord.user_id == ctx.user_id,
            ).with_for_update())
            if session is None:
                raise KeyError(session_id)
            rec = await sess.get(RunExecutionRecord, run_id, with_for_update=True)
            if rec is not None:
                if rec.session_id != session_id or rec.tenant_id != ctx.tenant_id or rec.user_id != ctx.user_id:
                    raise ValueError("Conflicting run identity")
                if rec.status not in ("PREPARING", "QUEUED"):
                    return rec.status.lower()
            if session.task_status == "CANCELLED":
                if rec:
                    rec.status = "CANCELLED"
                    rec.finished_at = datetime.now(timezone.utc)
                return "cancelled"
            if rec is None:
                rec = RunExecutionRecord(
                    run_id=run_id, session_id=session_id, tenant_id=ctx.tenant_id, user_id=ctx.user_id,
                    device_id=ctx.device_id, plan_json=json.dumps(plan, ensure_ascii=False) if plan else None,
                )
                sess.add(rec)
            rec.status = "RUNNING"
            rec.head_node_id = head_id
            rec.owner_host = self.owner_host
            rec.pid = os.getpid()
            rec.owner_instance_id = self.instance_id
            rec.heartbeat_at = datetime.now(timezone.utc)
            if session.session_kind == "task":
                session.task_status = "RUNNING"
                session.task_run_id = run_id
        return None

    async def _resolve_tools_schema(self, selected_domains: list[str] | None = None) -> list[dict[str, Any]]:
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
        deadline_ms: int,
        selected_domains: list[str] | None = None,
        preflight_plan: ExecutionPlan | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session_id = controller.session_id
        run_id = controller.run_id
        deadline_at = time.time() + (deadline_ms / 1000.0)
        trace_id = current_trace_id()

        session_meta = await self.tree_store.get_session(session_id)
        if session_meta is None:
            raise KeyError(f"Session not found: {session_id}")

        if initial_message is None and not preflight_plan:
            async with self.tree_store.db.session() as sess:
                previous = await sess.scalar(select(RunExecutionRecord).where(
                    RunExecutionRecord.session_id == session_id,
                ).order_by(RunExecutionRecord.started_at.desc()).limit(1))
                if previous and previous.status == "AWAITING_APPROVAL" and previous.plan_json:
                    preflight_plan = json.loads(previous.plan_json)
        if isinstance(preflight_plan, ExecutionPlan):
            preflight_plan = preflight_plan.to_dict()
        task_plan = ExecutionPlan.from_dict(preflight_plan) if preflight_plan and "route" in preflight_plan else None
        if task_plan:
            selected_domains = task_plan.selected_domains
        is_task = session_meta.get("session_kind") == "task" and session_meta.get("parent_session_id")
        effective_model = model_override or session_meta.get("model_override")
        current_head = explicit_parent_id if explicit_parent_id is not None else session_meta.get("active_head_id")

        prior = await self._claim_run(run_id, session_id, current_head, preflight_plan)
        if prior:
            return {"session_id": session_id, "run_id": run_id, "status": prior, "idempotent_replay": True}

        # Auto-title new session from first user message
        if initial_message and not current_head and session_meta.get("title") in ("新对话", "New Session", ""):
            short_title = initial_message.strip().replace("\n", " ")[:36]
            if short_title:
                await self.tree_store.update_session(session_id, title=short_title)

        await self.redis_cp.publish_event(
            session_id,
            "run_start",
            {
                "run_id": run_id,
                "trace_id": trace_id,
                "model": effective_model or self.settings.model_main_name,
                "deadline_ms": deadline_ms,
                "resumed": initial_message is None,
            },
        )

        await self.redis_cp.register_active_run(session_id, run_id, self.instance_id, ttl_seconds=30)
        if is_task:
            await self.redis_cp.publish_event(
                session_meta["parent_session_id"], "task_session_started",
                {"task_session_id": session_id, "run_id": run_id},
            )

        # Apply any pre-queued remote control signals + subscribe live for cross-pod steer/followup/cancel
        async def _apply_signal(sig_type: str, sig_payload: dict[str, Any]) -> None:
            if sig_type == "cancel":
                controller.cancel_event.set()
            elif sig_type == "steer" and sig_payload.get("content"):
                await controller.steering_queue.put(str(sig_payload["content"]))
            elif sig_type == "followup" and sig_payload.get("content"):
                await controller.followup_queue.put(str(sig_payload["content"]))

        async def _control_listener() -> None:
            try:
                async with self.redis_cp.subscribe_control_signals(session_id) as cq:
                    # Subscribe before the first drain. Pub/Sub only wakes the
                    # consumer, the durable queue is consumed exactly once.
                    while True:
                        for sig_type, sig_payload in await self.redis_cp.drain_control_signals(session_id):
                            await _apply_signal(sig_type, sig_payload)
                        controls_ready.set()
                        await cq.get()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Control listener stopped: %s", exc)
            finally:
                controls_ready.set()

        controls_ready = asyncio.Event()
        ctrl_task = asyncio.create_task(_control_listener())

        # Renew run lease heartbeat every 2.0s in DB + Redis so peer instances never interrupt live turns
        ctx = get_tenant_context()

        async def _run_heartbeat() -> None:
            while True:
                await asyncio.sleep(2.0)
                try:
                    await self.redis_cp.refresh_active_run(
                        session_id, run_id, self.instance_id, ttl_seconds=30
                    )
                    async with self.tree_store.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as hs:
                        await hs.execute(
                            update(RunExecutionRecord)
                            .where(
                                RunExecutionRecord.run_id == run_id,
                                RunExecutionRecord.status == "RUNNING",
                            )
                            .values(heartbeat_at=datetime.now(timezone.utc))
                        )
                except Exception:
                    logger.warning("Could not renew lease for %s", run_id)

        hb_task = asyncio.create_task(_run_heartbeat())

        # Outer loop: process initial message (or None when resuming after HITL) + follow-ups
        outer_queue: list[str | None] = [initial_message]
        last_assistant_node: dict[str, Any] | None = None
        handoff = None
        pending_approvals_out: list[dict[str, Any]] = []
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_cached_tokens = 0
        total_cost_usd = 0.0
        final_status = "completed"
        step = 0
        last_evidence: dict[str, Any] = {"status": "skipped"}
        taint_state = TurnTaintState()

        try:
            await controls_ready.wait()
            while outer_queue:
                pending_outer_msg = outer_queue.pop(0)
                if pending_outer_msg is not None:
                    user_node = await self.tree_store.append_node(
                        session_id=session_id,
                        parent_id=current_head,
                        node_type="user",
                        role="user",
                        content=pending_outer_msg,
                        provenance="owner_direct",
                        advance_head=True,
                    )
                    current_head = user_node["id"]
                    await self.redis_cp.publish_event(
                        session_id,
                        "node_created",
                        {"run_id": run_id, "node": user_node},
                    )

                # Inner loop state: seed taint from recent branch history so cross-turn toxic flows are caught too
                taint_state = TurnTaintState()
                recent_branch = await self.tree_store.get_branch_path(session_id, current_head)
                for prev_node in recent_branch[-8:]:
                    prov = str(prev_node.get("provenance") or "")
                    if prov in TurnTaintState.PRIVATE_PROVENANCES or prov in TurnTaintState.UNTRUSTED_PROVENANCES:
                        taint_state.record_source(prov, str(prev_node.get("content") or "")[:1000])
                recent_signatures: deque[str] = deque(maxlen=6)
                consecutive_tool_errors = 0
                truncation_retries = 0
                grounding_retries = 0
                successful_tools: set[str] = set()
                lookup_retry: str | None = None
                evidence_snippets: list[str] = []
                active_domains: list[str] | None = list(selected_domains) if selected_domains is not None else None
                reroute_count = 0
                tools_schema = await self._resolve_tools_schema(selected_domains=active_domains)

                for step in range(1, self.settings.harness_max_turns + 1):
                    await self._checkpoint_run(
                        run_id=run_id,
                        session_id=session_id,
                        status="RUNNING",
                        step=step,
                        head_node_id=current_head,
                    )
                    if controller.cancel_event.is_set():
                        final_status = "cancelled"
                        break

                    # Lifecycle Hook: BeforeModelCall (4D budget guard & extensible policy checks)
                    mc_ctx = ModelCallContext(
                        session_id=session_id,
                        run_id=run_id,
                        step=step,
                        deadline_at=deadline_at,
                        total_tokens=total_prompt_tokens + total_completion_tokens,
                        total_cost_usd=total_cost_usd,
                        max_tokens=self.settings.harness_max_tokens_per_run,
                        max_cost_usd=self.settings.harness_max_cost_usd_per_run,
                    )
                    await self.hooks.run_before_model_call(mc_ctx)
                    if mc_ctx.abort_status:
                        final_status = mc_ctx.abort_status
                        await self.redis_cp.publish_event(
                            session_id,
                            "harness_guard",
                            {
                                "run_id": run_id,
                                "guard": mc_ctx.abort_guard or "hook_abort",
                                "message": mc_ctx.abort_message or "Hook 触发运行终止。",
                            },
                        )
                        break

                    dynamic_plan = ""
                    # Inject preflight capability contract into dynamic Segment-5 tail ONLY (preserves KV Prefix Cache)
                    if preflight_plan:
                        blocked_list = preflight_plan.get("blocked_subtasks") or []
                        resolved_ent = preflight_plan.get("resolved_entity")
                        note_parts: list[str] = []
                        if resolved_ent:
                            note_parts.append(f"历史复核已确定指代实体：{resolved_ent}，请直接使用该实体完成查询。")
                        if blocked_list:
                            blk_codes = ", ".join(
                                f"{b.get('capability_key')}({b.get('reason_code')})" for b in blocked_list
                            )
                            note_parts.append(
                                f"边界约束：以下子目标属于不可执行边界 [{blk_codes}]，严禁越界执行，请优先完成其余可执行子目标。"
                            )
                        if note_parts:
                            dynamic_plan = "[Dynamic Capability Plan]\n" + "\n".join(note_parts) + "\n"

                    # Project 5-segment context from current branch head (preload stateless profile if configured)
                    branch_path = await self.tree_store.get_branch_path(session_id, current_head)
                    if step == 1 and getattr(self.projector, "artifact_store", None) is not None:
                        await self.projector.preload_profile(session_id)
                    messages, proj_stats = self.projector.project(
                        session_id=session_id,
                        branch_nodes=branch_path,
                        tools_schema=tools_schema,
                        dynamic_plan=dynamic_plan,
                        tainted=taint_state.tainted,
                    )
                    await self.redis_cp.publish_event(
                        session_id,
                        "context_projected",
                        {
                            "run_id": run_id,
                            "step": step,
                            "stats": proj_stats.to_dict(),
                            "taint": taint_state.to_dict(),
                        },
                    )

                    # Trigger safe-cut compaction if context approaches window redline
                    if proj_stats.needs_compaction and proj_stats.safe_cut_node_id:
                        new_head = await self._run_safe_compaction(
                            session_id=session_id,
                            current_head=current_head,
                            safe_cut_node_id=proj_stats.safe_cut_node_id,
                            branch_path=branch_path,
                            run_id=run_id,
                        )
                        if new_head:
                            current_head = new_head
                            branch_path = await self.tree_store.get_branch_path(session_id, current_head)
                            messages, proj_stats = self.projector.project(
                                session_id=session_id,
                                branch_nodes=branch_path,
                                tools_schema=tools_schema,
                                dynamic_plan=dynamic_plan,
                                tainted=taint_state.tainted,
                            )

                    # Do not show tentative answers in the workbench until the lookup guard
                    # has accepted them. The persisted assistant node delivers the verified text.
                    prompt = pending_outer_msg or ""
                    offered = {tool["function"]["name"] for tool in tools_schema}
                    needs_lookup = bool(
                        ("memory_search" in offered - successful_tools and _MEMORY_LOOKUP_RE.search(prompt))
                        or (not evidence_snippets and any(
                            name in offered and pattern.search(prompt) for name, pattern in _TOOL_GROUNDING_RULES
                        ))
                    )

                    async def _on_tok(delta: str, *, hold: bool = needs_lookup) -> None:
                        if hold:
                            return
                        await self.redis_cp.publish_event(
                            session_id,
                            "token_delta",
                            {"run_id": run_id, "step": step, "delta": delta},
                        )

                    async def _on_reason(delta: str) -> None:
                        await self.redis_cp.publish_event(
                            session_id,
                            "reasoning_delta",
                            {"run_id": run_id, "step": step, "delta": delta},
                        )

                    llm_resp = await self.llm_router.stream_chat(
                        messages=messages,
                        tools=(
                            [tool for tool in tools_schema if tool["function"]["name"] == lookup_retry]
                            if lookup_retry else tools_schema
                        ),
                        session_id=session_id,
                        run_id=run_id,
                        tier="main",
                        model_override=effective_model,
                        prefix_hash=proj_stats.static_prefix_hash,
                        on_token=_on_tok,
                        on_reasoning=_on_reason,
                        cancel_event=controller.cancel_event,
                    )

                    total_prompt_tokens += llm_resp.usage.prompt_tokens
                    total_completion_tokens += llm_resp.usage.completion_tokens
                    total_cached_tokens += llm_resp.usage.cached_tokens
                    total_cost_usd += llm_resp.usage.cost_usd

                    await self.redis_cp.publish_event(
                        session_id,
                        "usage_recorded",
                        {
                            "run_id": run_id,
                            "step": step,
                            "tier": llm_resp.tier,
                            "model": llm_resp.model,
                            "fallback_used": llm_resp.fallback_used,
                            "latency_ms": llm_resp.latency_ms,
                            "prompt_tokens": llm_resp.usage.prompt_tokens,
                            "completion_tokens": llm_resp.usage.completion_tokens,
                            "cached_tokens": llm_resp.usage.cached_tokens,
                            "cost_usd": round(llm_resp.usage.cost_usd, 6),
                            "run_totals": {
                                "prompt_tokens": total_prompt_tokens,
                                "completion_tokens": total_completion_tokens,
                                "cached_tokens": total_cached_tokens,
                                "cost_usd": round(total_cost_usd, 6),
                            },
                        },
                    )

                    if llm_resp.finish_reason == "cancelled":
                        final_status = "cancelled"
                        break

                    # TRUNCATION WALL: block ALL tool calls if output was truncated by length
                    if llm_resp.finish_reason == "length" and llm_resp.tool_calls:
                        truncation_retries += 1
                        await self.redis_cp.publish_event(
                            session_id,
                            "harness_guard",
                            {
                                "run_id": run_id,
                                "guard": "truncation_wall",
                                "step": step,
                                "message": "检测到输出因 length 截断，已整批拦截残缺工具调用并触发自愈重试。",
                            },
                        )
                        if truncation_retries <= 1:
                            note_node = await self.tree_store.append_node(
                                session_id=session_id,
                                parent_id=current_head,
                                node_type="user",
                                role="user",
                                content="[System Recovery] Your previous tool call response was truncated by max_tokens. Please produce a shorter, complete tool call or direct answer.",
                                provenance="harness_recovery",
                                turn_index=step,
                                advance_head=True,
                            )
                            current_head = note_node["id"]
                            continue
                        else:
                            final_status = "truncated_tool_call_aborted"
                            break

                    # If assistant returned tool calls, run 3-stage pipeline + steering checks
                    if llm_resp.tool_calls:
                        # Steering Checkpoint A: before executing tools, check if user already intervened
                        steered = self._drain_steering(controller)
                        if steered:
                            current_head = await self._commit_steering(
                                session_id=session_id,
                                run_id=run_id,
                                parent_id=current_head,
                                steered_messages=steered,
                                step=step,
                            )
                            continue

                        # Doom-loop detection (sliding window identical calls)
                        batch_sig = json.dumps(
                            [(tc.name, tc.arguments) for tc in llm_resp.tool_calls],
                            sort_keys=True,
                            ensure_ascii=False,
                        )
                        recent_signatures.append(batch_sig)
                        if recent_signatures.count(batch_sig) >= 3:
                            await self.redis_cp.publish_event(
                                session_id,
                                "harness_guard",
                                {
                                    "run_id": run_id,
                                    "guard": "doom_loop",
                                    "step": step,
                                    "message": "检测到连续 3 次重复工具调用僵局，已强制打破循环。",
                                },
                            )
                            break_node = await self.tree_store.append_node(
                                session_id=session_id,
                                parent_id=current_head,
                                node_type="user",
                                role="user",
                                content="[Harness Doom-Loop Guard] You repeated the exact same tool call 3 times. Stop calling this tool and summarize what you have or explain the limitation to the user.",
                                provenance="harness_recovery",
                                turn_index=step,
                                advance_head=True,
                            )
                            current_head = break_node["id"]
                            continue

                        # Persist assistant tool-calling node
                        tc_dicts = [
                            {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                            for tc in llm_resp.tool_calls
                        ]
                        asst_node = await self.tree_store.append_node(
                            session_id=session_id,
                            parent_id=current_head,
                            node_type="assistant",
                            role="assistant",
                            content=llm_resp.content,
                            tool_calls=tc_dicts,
                            provenance="assistant",
                            turn_index=step,
                            meta={"reasoning_content": llm_resp.reasoning_content} if llm_resp.reasoning_content else None,
                            advance_head=True,
                        )
                        current_head = asst_node["id"]
                        await self.redis_cp.publish_event(
                            session_id,
                            "node_created",
                            {"run_id": run_id, "node": asst_node},
                        )

                        # 3-stage tool pipeline: Prepare -> BeforeToolExecute Hooks (Outbound DLP) -> Execute -> Finalize
                        turn_id = f"{run_id}_s{step}"
                        prepared = self.tool_registry.prepare_batch(
                            tool_calls=llm_resp.tool_calls,
                            session_id=session_id,
                            turn_id=turn_id,
                            taint_state=taint_state,
                        )
                        tool_ctx = ToolExecContext(
                            session_id=session_id,
                            run_id=run_id,
                            step=step,
                            prepared=prepared,
                            taint_state=taint_state,
                        )
                        await self.hooks.run_before_tool_execute(tool_ctx)
                        if tool_ctx.dlp_warnings_by_action:
                            await self.redis_cp.publish_event(
                                session_id,
                                "harness_guard",
                                {
                                    "run_id": run_id,
                                    "guard": "outbound_dlp",
                                    "step": step,
                                    "warnings": tool_ctx.dlp_warnings_by_action,
                                    "message": "出站内容级 DLP 检测到疑似验证码/密钥/高敏信息，已升级强提示告警。",
                                },
                            )

                        async def _on_tool_start(p: PreparedCall) -> None:
                            await self.redis_cp.publish_event(
                                session_id,
                                "tool_start",
                                {
                                    "run_id": run_id,
                                    "step": step,
                                    "tool_call_id": p.tool_call.id,
                                    "tool_name": p.tool_call.name,
                                    "risk_level": p.risk_level,
                                    "action_id": p.action_id,
                                    "args": p.parsed_args,
                                },
                            )

                        async def _on_tool_finish(res: FinalizedToolResult) -> None:
                            await self.redis_cp.publish_event(
                                session_id,
                                "tool_result",
                                {
                                    "run_id": run_id,
                                    "step": step,
                                    "tool_call_id": res.tool_call_id,
                                    "tool_name": res.tool_name,
                                    "risk_level": res.risk_level,
                                    "action_id": res.action_id,
                                    "provenance": res.provenance,
                                    "ok": res.ok,
                                    "latency_ms": res.latency_ms,
                                    "tainted": res.tainted,
                                    "details": res.details,
                                    "preview": res.content[:400],
                                },
                            )

                        # Separate immediate executions (R0/W1/W3) from W2 HITL approvals
                        immediate_calls = [p for p in prepared if not p.needs_approval]
                        approval_calls = [p for p in prepared if p.needs_approval]

                        if immediate_calls:
                            finalized = await self.tool_registry.execute_and_finalize(
                                prepared=immediate_calls,
                                taint_state=taint_state,
                                on_start=_on_tool_start,
                                on_finish=_on_tool_finish,
                            )
                            await self.hooks.run_after_tool_execute(
                                session_id=session_id,
                                run_id=run_id,
                                step=step,
                                results=finalized,
                            )

                            all_failed = True
                            for fres in finalized:
                                if fres.ok:
                                    all_failed = False
                                    successful_tools.add(fres.tool_name)
                                    if fres.tool_name == lookup_retry:
                                        lookup_retry = None
                                    evidence_snippets.append(f"[{fres.tool_name}] {fres.content[:600]}")
                                # Controlled capability handoff / reroute (bounded to max 2 hops to prevent ping-pong)
                                reroute_domain = str((fres.details or {}).get("reroute_to_domain") or "").strip()
                                if reroute_domain and reroute_count < 2 and self.capability_registry is not None:
                                    reroute_count += 1
                                    active_domains = list(active_domains or [])
                                    if reroute_domain not in active_domains:
                                        active_domains.append(reroute_domain)
                                    tools_schema = await self._resolve_tools_schema(selected_domains=active_domains)
                                    await self.redis_cp.publish_event(
                                        session_id,
                                        "capability_rerouted",
                                        {
                                            "run_id": run_id,
                                            "from_tool": fres.tool_name,
                                            "to_domain": reroute_domain,
                                            "reroute_count": reroute_count,
                                        },
                                    )
                                if fres.risk_level == "W1" and self.hitl_manager is not None:
                                    await self.hitl_manager.record_auto_w1(
                                        action_id=fres.action_id,
                                        session_id=session_id,
                                        turn_id=turn_id,
                                        tool_call_id=fres.tool_call_id,
                                        tool_name=fres.tool_name,
                                        args=fres.details.get("args") or {},
                                        result_content=fres.content,
                                        details=fres.details,
                                        undo_ref=fres.undo_ref,
                                        tainted=fres.tainted,
                                        ok=fres.ok,
                                    )
                                tr_node = await self.tree_store.append_node(
                                    session_id=session_id,
                                    parent_id=current_head,
                                    node_type="tool_result",
                                    role="tool",
                                    content=fres.content,
                                    tool_call_id=fres.tool_call_id,
                                    tool_name=fres.tool_name,
                                    details=fres.details,
                                    provenance=fres.provenance,
                                    tainted=fres.tainted,
                                    turn_index=step,
                                    meta={"ok": fres.ok, "latency_ms": fres.latency_ms, "spill_path": fres.spill_path, "action_id": fres.action_id},
                                    advance_head=True,
                                )
                                current_head = tr_node["id"]

                            if all_failed:
                                consecutive_tool_errors += 1
                            else:
                                consecutive_tool_errors = 0

                        await self.redis_cp.publish_event(
                            session_id,
                            "taint_updated",
                            {"run_id": run_id, "step": step, "taint": taint_state.to_dict()},
                        )

                        # Handle W2 HITL approvals: persist to DB, emit interactive cards, suspend loop cleanly!
                        if approval_calls:
                            created_pending: list[dict[str, Any]] = []
                            for p in approval_calls:
                                if self.hitl_manager is None:
                                    # Fallback when HITL manager is not wired (unit tests)
                                    tr_node = await self.tree_store.append_node(
                                        session_id=session_id,
                                        parent_id=current_head,
                                        node_type="tool_result",
                                        role="tool",
                                        content=f"HITL_APPROVAL_REQUIRED: {p.tool_call.name} requires explicit approval.",
                                        tool_call_id=p.tool_call.id,
                                        tool_name=p.tool_call.name,
                                        provenance="harness_policy",
                                        turn_index=step,
                                        advance_head=True,
                                    )
                                    current_head = tr_node["id"]
                                    continue

                                act_dict, already_done = await self.hitl_manager.create_or_get_pending(
                                    action_id=p.action_id,
                                    session_id=session_id,
                                    turn_id=turn_id,
                                    tool_call_id=p.tool_call.id,
                                    tool_name=p.tool_call.name,
                                    risk_level=p.risk_level,
                                    args=p.parsed_args,
                                    taint_state=taint_state,
                                    toxic_flow=p.toxic_flow,
                                    dlp_warnings=tool_ctx.dlp_warnings_by_action.get(p.action_id),
                                )
                                if already_done:
                                    # Deterministic idempotent replay hit!
                                    res_txt = str((act_dict.get("result") or {}).get("content") or "已幂等执行完成。")
                                    tr_node = await self.tree_store.append_node(
                                        session_id=session_id,
                                        parent_id=current_head,
                                        node_type="tool_result",
                                        role="tool",
                                        content=res_txt,
                                        tool_call_id=p.tool_call.id,
                                        tool_name=p.tool_call.name,
                                        details=(act_dict.get("result") or {}).get("details"),
                                        provenance="harness_policy",
                                        turn_index=step,
                                        meta={"action_id": p.action_id, "idempotent_replay": True},
                                        advance_head=True,
                                    )
                                    current_head = tr_node["id"]
                                else:
                                    created_pending.append(act_dict)
                                    if act_dict.get("toxic_flow"):
                                        await self.redis_cp.publish_event(
                                            session_id,
                                            "harness_guard",
                                            {
                                                "run_id": run_id,
                                                "guard": "lethal_trifecta_toxic_flow",
                                                "action_id": p.action_id,
                                                "message": f"高危毒流拦截：本轮接触过不可信外源并尝试外发写操作 {p.tool_call.name}，已升级为红色审批态。",
                                            },
                                        )
                                    await self.redis_cp.publish_event(
                                        session_id,
                                        "approval_required",
                                        {"run_id": run_id, "step": step, "action": act_dict},
                                    )

                            if created_pending:
                                pending_approvals_out.extend(created_pending)
                                final_status = "awaiting_approval"
                                break

                        # Steering Checkpoint B: after tools complete, inject any user steering immediately
                        steered_after = self._drain_steering(controller)
                        if steered_after:
                            current_head = await self._commit_steering(
                                session_id=session_id,
                                run_id=run_id,
                                parent_id=current_head,
                                steered_messages=steered_after,
                                step=step,
                            )

                        if consecutive_tool_errors >= 3:
                            await self.redis_cp.publish_event(
                                session_id,
                                "harness_guard",
                                {
                                    "run_id": run_id,
                                    "guard": "error_circuit_breaker",
                                    "step": step,
                                    "message": "连续 3 步工具全部失败，触发自愈熔断。",
                                },
                            )
                        continue

                    # Zero-Tool Hallucination Guard (bounded to max 1 automatic correction per turn):
                    # If the user asked for live external data and the model fabricated prices/tables
                    # without calling an available lookup tool, reject the ungrounded draft and require tool lookup.
                    if needs_lookup:
                        missing_tool = _detect_missing_required_tool(
                            user_prompt=prompt,
                            assistant_text=llm_resp.content,
                            available_tool_names=offered - successful_tools,
                        )
                        if missing_tool is not None:
                            if grounding_retries:
                                final_status = "grounding_failed"
                                break
                            grounding_retries += 1
                            # Retry with the required read-only tool; avoid an unrelated lookup
                            # satisfying the guard.
                            lookup_retry = missing_tool
                            await self.redis_cp.publish_event(
                                session_id,
                                "harness_guard",
                                {
                                    "run_id": run_id,
                                    "guard": "tool_required_grounding",
                                    "step": step,
                                    "required_tool": missing_tool,
                                    "message": f"正在通过 `{missing_tool}` 核对回答内容。",
                                },
                            )
                            rec_node = await self.tree_store.append_node(
                                session_id=session_id,
                                parent_id=current_head,
                                node_type="user",
                                role="user",
                                content=(
                                    f"[Harness Tool-Required Guard] 请先调用 {missing_tool} 检索，再根据本次工具结果作答。"
                                    "个人记忆检索应使用精简关键词。查询失败时请明确说明，不能声称已查到或未找到记录。"
                                ),
                                provenance="harness_recovery",
                                turn_index=step,
                                advance_head=True,
                            )
                            current_head = rec_node["id"]
                            continue

                    # Final assistant text response -> AfterFinalAnswer Hooks (Post-Gate Redaction + 0.6B Evidence Judge)
                    final_ctx = FinalAnswerContext(
                        session_id=session_id,
                        run_id=run_id,
                        step=step,
                        raw_content=llm_resp.content,
                        evidence_snippets=list(evidence_snippets),
                    )
                    await self.hooks.run_after_final_answer(final_ctx)
                    clean_text = final_ctx.clean_content
                    redacted_labels = final_ctx.redacted_labels
                    if redacted_labels:
                        await self.redis_cp.publish_event(
                            session_id,
                            "harness_guard",
                            {
                                "run_id": run_id,
                                "guard": "post_gate_redaction",
                                "labels": redacted_labels,
                                "message": f"Post-Gate 出口脱敏触发：{', '.join(redacted_labels)}",
                            },
                        )

                    # Run Tier 1 0.6B Evidence Judge when real tool evidence was gathered
                    last_evidence = {"status": "skipped"}
                    if evidence_snippets and clean_text.strip():
                        judge_prompt = (
                            "Check whether the assistant's factual claims (numbers, prices, weather, URLs, dates) "
                            "are supported by the tool outputs below. Answer YES if supported, NO if fabricated.\n\n"
                            "Tool outputs:\n"
                            + "\n".join(evidence_snippets[-3:])[:1600]
                            + "\n\nAssistant answer:\n"
                            + clean_text[:900]
                        )
                        dec = await self.llm_router.decide_binary(
                            task_prompt=judge_prompt,
                            session_id=session_id,
                            run_id=run_id,
                            default_verdict=True,
                        )
                        last_evidence = {
                            "status": (
                                "fallback"
                                if dec.degraded
                                else ("supported" if dec.verdict else "unverified")
                            ),
                            "model": dec.model,
                            "latency_ms": dec.latency_ms,
                            "reason": dec.reason,
                            "degraded": dec.degraded,
                        }
                        await self.redis_cp.publish_event(
                            session_id,
                            "evidence_judged",
                            {"run_id": run_id, "step": step, "evidence": last_evidence},
                        )

                    if not is_task and task_plan and not handoff and clean_text.strip():
                        handoff = LastMileHandoffBuilder.build(
                            plan=task_plan, user_message=initial_message or "",
                            completed_summary=clean_text, suspension_ids=suspension_ids,
                        )
                        if handoff and "能力边界与最后一公里交接" not in clean_text:
                            clean_text = f"{clean_text}\n{LastMileHandoffBuilder.render_markdown(handoff)}".strip()
                    last_assistant_node = await self.tree_store.append_node(
                        details={"handoff": handoff} if handoff else None,
                        session_id=session_id,
                        parent_id=current_head,
                        node_type="assistant",
                        role="assistant",
                        content=clean_text,
                        provenance="assistant",
                        tainted=taint_state.tainted,
                        turn_index=step,
                        meta={
                            "model": llm_resp.model,
                            "evidence": last_evidence,
                            "redacted_labels": redacted_labels,
                            "reasoning_content": llm_resp.reasoning_content,
                        },
                        advance_head=True,
                    )
                    current_head = last_assistant_node["id"]
                    await self.redis_cp.publish_event(
                        session_id,
                        "node_created",
                        {"run_id": run_id, "node": last_assistant_node},
                    )

                    # Steering Checkpoint C: if user steered right as final answer landed, keep going
                    steered_tail = self._drain_steering(controller)
                    if steered_tail:
                        current_head = await self._commit_steering(
                            session_id=session_id,
                            run_id=run_id,
                            parent_id=current_head,
                            steered_messages=steered_tail,
                            step=step,
                        )
                        continue
                    break

                else:
                    final_status = "step_budget_exceeded"

                # Never dispatch follow-ups after an interrupted or suspended run.
                if controller.cancel_event.is_set() or final_status != "completed":
                    break
                if not controller.followup_queue.empty():
                    next_msg = controller.followup_queue.get_nowait()
                    outer_queue.append(next_msg)
                    await self.redis_cp.publish_event(
                        session_id,
                        "followup_started",
                        {"run_id": run_id, "content": next_msg},
                    )

            if final_status == "completed" and not (last_assistant_node or {}).get("content", "").strip():
                final_status = "empty_response"
            final_cp_status = {
                "completed": "COMPLETED",
                "awaiting_approval": "AWAITING_APPROVAL",
                "cancelled": "CANCELLED",
                "deadline_exceeded": "TIMED_OUT",
                "timed_out": "TIMED_OUT",
            }.get(final_status, "FAILED")
            await self._checkpoint_run(
                run_id=run_id,
                session_id=session_id,
                status=final_cp_status,
                error_text=final_status if final_cp_status in ("FAILED", "TIMED_OUT") else "",
                step=step,
                head_node_id=current_head,
                finished=True,
            )

            METRIC_RUNS_TOTAL.labels(
                status=final_status,
                model=effective_model or self.settings.model_main_name,
            ).inc()

            summary = {
                "run_id": run_id,
                "session_id": session_id,
                "trace_id": trace_id,
                "status": final_status,
                "head_node_id": current_head,
                "assistant_node": last_assistant_node,
                "handoff": handoff,
                "pending_approvals": pending_approvals_out,
                "taint": taint_state.to_dict(),
                "evidence": last_evidence,
                "usage": {
                    "prompt_tokens": total_prompt_tokens,
                    "completion_tokens": total_completion_tokens,
                    "cached_tokens": total_cached_tokens,
                    "cost_usd": round(total_cost_usd, 6),
                },
            }
            if is_task:
                await self.delivery_outbox.finish_task(self.tree_store, session_meta, summary, plan=task_plan)
            await self.redis_cp.publish_event(session_id, "run_done", summary)
            return summary

        except TaskCancelledError:
            await self._checkpoint_run(
                run_id=run_id, session_id=session_id, status="CANCELLED", step=step,
                head_node_id=current_head, finished=True,
            )
            result = {"status": "cancelled", "run_id": run_id, "session_id": session_id}
            await self.redis_cp.publish_event(session_id, "run_done", result)
            return result
        except asyncio.CancelledError:
            await self._checkpoint_run(
                run_id=run_id, session_id=session_id,
                status="TIMED_OUT" if controller.budget and controller.budget.expired() else "CANCELLED", step=step,
                head_node_id=current_head, finished=True,
            )
            raise
        except Exception as exc:
            logger.exception("Agent run failed: %s", exc)
            await self._checkpoint_run(
                run_id=run_id,
                session_id=session_id,
                status="FAILED",
                step=0,
                head_node_id=current_head,
                error_text=str(exc),
                finished=True,
            )

            if is_task:
                await self.delivery_outbox.finish_task(
                    self.tree_store, session_meta, {"status": "failed", "run_id": run_id},
                )
            METRIC_RUNS_TOTAL.labels(
                status="error",
                model=effective_model or self.settings.model_main_name,
            ).inc()
            await self.redis_cp.publish_event(
                session_id,
                "run_error",
                {"run_id": run_id, "error": str(exc)},
            )
            raise
        finally:
            hb_task.cancel()
            ctrl_task.cancel()
            await asyncio.gather(hb_task, ctrl_task, return_exceptions=True)
            await self.redis_cp.clear_active_run(session_id, run_id)

    @staticmethod
    def _drain_steering(controller: ActiveRunController) -> list[str]:
        items: list[str] = []
        while not controller.steering_queue.empty():
            items.append(controller.steering_queue.get_nowait())
        return items

    async def _commit_steering(
        self,
        *,
        session_id: str,
        run_id: str,
        parent_id: str | None,
        steered_messages: list[str],
        step: int,
    ) -> str:
        merged = "\n".join(steered_messages)
        node = await self.tree_store.append_node(
            session_id=session_id,
            parent_id=parent_id,
            node_type="user",
            role="user",
            content=f"[用户实时插话 / Steering] {merged}",
            provenance="owner_direct",
            turn_index=step,
            meta={"steering": True},
            advance_head=True,
        )
        await self.redis_cp.publish_event(
            session_id,
            "steering_injected",
            {"run_id": run_id, "step": step, "node": node},
        )
        return str(node["id"])

    async def _run_safe_compaction(
        self,
        *,
        session_id: str,
        current_head: str | None,
        safe_cut_node_id: str,
        branch_path: list[dict[str, Any]],
        run_id: str,
    ) -> str | None:
        """Delegate safe-cut compaction to StructuredCompactor (zero-tool LLM slots + entity anchor fidelity + CAS)."""
        outcome = await self.compactor.compact(
            session_id=session_id,
            current_head=current_head,
            safe_cut_node_id=safe_cut_node_id,
            branch_path=branch_path,
            run_id=run_id,
        )
        if outcome.committed and outcome.compaction_node_id:
            await self.redis_cp.publish_event(
                session_id,
                "compaction_committed",
                {
                    "run_id": run_id,
                    **outcome.to_dict(),
                },
            )
            return outcome.compaction_node_id
        return None
