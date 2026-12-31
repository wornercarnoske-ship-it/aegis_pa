from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import Any

from aegis_pa.harness.delivery import DeliveryOutboxManager, TurnIdempotencyManager
from aegis_pa.harness.handoff import (
    CapabilityGapLedger,
    LastMileHandoffBuilder,
    TaskSuspensionManager,
)
from aegis_pa.harness.safety import scrub_pii_for_memory, spotlight_untrusted
from aegis_pa.infra.worker_pool import BackpressureError
from aegis_pa.memory.team_plan import eligible
from aegis_pa.runtime.approval_dialog import cancel_pending
from aegis_pa.runtime.capabilities import DEFAULT_CAPABILITY_DOMAINS, CapabilityRegistry
from aegis_pa.runtime.deadline import Deadline, DeadlineExceeded, deadline_scope
from aegis_pa.runtime.hooks import FinalAnswerContext
from aegis_pa.runtime.hotel_budget import ASK_PRICE, task_budget, waiting_budget
from aegis_pa.runtime.interruptions import (
    _ACTIVE_STATUS,
    classify_interruption,
    match_choice,
    match_task_choice,
)
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.preflight import ExecutionPlan, PreflightPlanner, unbound_followup
from aegis_pa.runtime.public_search import PublicScope, approved_terms
from aegis_pa.runtime.resident_actions import REVIEW_ACTIONS, resolve_action
from aegis_pa.runtime.run_results import read_run
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.task_dialog import is_draft_constraint, option_rates, review_interruption
from aegis_pa.runtime.time_questions import conversion_followup
from aegis_pa.tenancy import TenantContext, get_tenant_context, tenant_scope

logger = logging.getLogger(__name__)

AssistantHandler = Callable[[str, str, list[dict], Deadline], Awaitable[dict[str, Any]]]


def _extract_run_content(res: dict[str, Any]) -> str:
    if res.get("content"):
        return str(res["content"]).strip()
    anode = res.get("assistant_node")
    if isinstance(anode, dict) and anode.get("content"):
        return str(anode["content"]).strip()
    return ""


class ResidentSessionOrchestrator:
    """Resident Main Session + Independent Task Session orchestrator with capability-boundary closure.

    Core invariants:
    1. Each `(tenant_id, user_id)` has one lightweight Resident Main Session (`session_kind='main'`).
    2. Long / multi-source tasks spawn an independent `Task Session` (`session_kind='task'`) with its
       own `lane_lock(task_session_id)` so Main Session instant questions are NEVER blocked and Main
       Session context NEVER accumulates noisy multi-step search logs.
    3. Incoming messages while tasks are running pass through a 4-way interruption router:
       `cancel_task` | `answer_task_question` | `supplement_correction` | `new_question`.
    4. Every turn honors `message_id` idempotency, capability preflight planning, Last-Mile Handoff,
       `TaskSuspension` for missing OAuth/clarification, `CapabilityGapLedger` telemetry, and
       reliable `DeliveryOutbox` push/fallback/reconnect replay.
    """

    def __init__(
        self,
        *,
        runtime: AgentRuntime,
        tree_store: SessionTreeStore,
        capability_registry: CapabilityRegistry,
        preflight: PreflightPlanner,
        turn_idempotency: TurnIdempotencyManager,
        delivery_outbox: DeliveryOutboxManager,
        suspension_manager: TaskSuspensionManager,
        gap_ledger: CapabilityGapLedger,
        default_task_timeout_seconds: float = 180.0,
    ) -> None:
        self.runtime = runtime
        self.tree_store = tree_store
        self.capability_registry = capability_registry
        self.preflight = preflight
        self.turn_idempotency = turn_idempotency
        self.delivery_outbox = delivery_outbox
        self.suspension_manager = suspension_manager
        self.gap_ledger = gap_ledger
        self.default_task_timeout_seconds = default_task_timeout_seconds
        self._bg_tasks: dict[str, asyncio.Task[Any]] = {}

    async def get_or_create_main_session(
        self,
        *,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        return await self.tree_store.get_or_create_main_session(tenant=tenant)

    async def list_active_tasks(
        self,
        main_session_id: str,
        *,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        return await self.tree_store.list_sessions(
            limit=100, session_kind="task", parent_session_id=main_session_id, tenant=tenant,
            task_status=("QUEUED", "NEEDS_ATTENTION", "RUNNING", "WAITING_USER", "WAITING_AUTH", "WAITING_APPROVAL"),
        )

    async def list_all_tasks(
        self,
        main_session_id: str | None = None,
        *,
        limit: int = 30,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        return await self.tree_store.list_sessions(
            limit=limit,
            session_kind="task",
            parent_session_id=main_session_id,
            tenant=tenant,
        )

    classify_interruption = staticmethod(classify_interruption)

    async def _granted_google_caps(self) -> dict[str, bool] | None:
        if self.runtime.google_oauth is None:
            return None
        st = await self.runtime.google_oauth.get_status()
        return st.capabilities if st.connected else {}

    def team_plan(self, text: str, *, allow_task_spawn: bool = True) -> ExecutionPlan | None:
        """Use the same bounded, read-only plan at both entry points."""
        journal = self.runtime.journal
        team = eligible(text) if journal is not None else None
        if team == "research" and journal.agent_pool is None:
            # The embedded SDK can run ordinary tools without a team reader pool.
            return None
        if not team:
            return None
        if any(
            (d.tier in ("forbidden", "no_channel") or d.risk_level == "W2") and (
                any(word.casefold() in text.casefold() for word in d.keywords)
                or (d.action_pattern and d.action_pattern.search(text))
            ) for d in DEFAULT_CAPABILITY_DOMAINS
        ):
            return None
        return ExecutionPlan(
            route="spawn_task" if allow_task_spawn else "mixed_execution",
            should_spawn_task=allow_task_spawn, team=team,
        )

    async def _record_plan_gaps(
        self,
        *,
        session_id: str,
        plan: ExecutionPlan,
        user_message: str,
        tenant: TenantContext,
    ) -> list[dict[str, Any]]:
        recorded: list[dict[str, Any]] = []
        for st in plan.blocked_subtasks:
            gap_type = "POLICY_W3" if st.tier == "forbidden" else "NO_CHANNEL"
            gap = await self.gap_ledger.record_gap(
                session_id=session_id,
                gap_type=gap_type,
                capability_key=st.capability_key,
                domain=st.capability_key,
                raw_intent=user_message,
                fallback_provided=st.handoff_hint or "last_mile_handoff",
                tenant=tenant,
            )
            recorded.append(gap)
        return recorded

    async def spawn_task_session(
        self,
        *,
        main_session_id: str,
        user_message: str,
        plan: ExecutionPlan,
        deadline_ms: int | None = None,
        deadline: Deadline | None = None,
        task_timeout_seconds: float | None = None,
        model_override: str | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Spawn an isolated background Task Session whose execution never blocks `main_session_id`."""
        ctx = tenant or get_tenant_context()
        title = f"任务: {user_message.strip().replace(chr(10), ' ')[:28]}"
        timeout_s = float(task_timeout_seconds or self.default_task_timeout_seconds)
        task_ms = max(1, int(timeout_s * 1000))
        clock = (deadline or Deadline.start(deadline_ms if deadline_ms is not None else task_ms)).capped(task_ms)
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        distributed = self.runtime.task_broker is not None
        goal = user_message.strip()
        if not plan.reference_time:
            plan.reference_time = datetime.now(UTC).isoformat()
        if plan.inherited_public_entities:
            goal += "\n已确认的公开地点：" + "、".join(plan.inherited_public_entities)
        task_sess = await self.tree_store.create_session(
            title=title,
            model_override=model_override,
            session_kind="task",
            root_session_id=main_session_id,
            parent_session_id=main_session_id,
            task_goal=goal,
            task_status="QUEUED" if distributed else "RUNNING",
            task_run_id=run_id,
            queue_deadline=clock.timestamp if distributed else None,
            plan=plan.to_dict(),
            tenant=ctx,
        )
        task_sid = task_sess["id"]

        try:
            await self.runtime.redis_cp.publish_event(
                main_session_id,
                "task_session_spawned",
                {
                    "task_session_id": task_sid,
                    "title": title,
                    "goal": user_message.strip()[:200],
                    "plan": plan.to_dict(),
                },
            )
        except (Exception, asyncio.CancelledError):
            # The job was definitely not submitted. Release the durable reservation.
            await asyncio.shield(self.runtime.fail_reservation(task_sid, run_id, "failed"))
            raise

        async def dispatch() -> dict[str, Any]:
            return await self.runtime.dispatch_turn(
                session_id=task_sid, user_message=user_message, model_override=model_override,
                deadline=clock, plan=plan, run_id=run_id, queue_class="background",
            )

        if distributed:
            with tenant_scope(ctx):
                try:
                    queued = await dispatch()
                    if queued["status"] != "run_queued":
                        return {**task_sess, "dispatch_result": queued}
                    return {**task_sess, "job_id": queued["job_id"]}
                except (Exception, asyncio.CancelledError):
                    # Closing the pending reservation is atomic with respect to worker
                    # pickup. A late delivery cannot execute a failed reservation.
                    await asyncio.shield(self.runtime.fail_reservation(task_sid, run_id, "failed"))
                    raise

        async def _runner() -> None:
            with tenant_scope(ctx):
                try:
                    await dispatch()
                except asyncio.CancelledError:
                    await self.tree_store.update_session(
                        task_sid, task_status="CANCELLED", result_summary="后台任务已取消。", tenant=ctx,
                    )
                    raise
                except Exception:
                    logger.exception("Task session %s failed", task_sid)
                    current = await self.tree_store.get_session(task_sid, tenant=ctx)
                    if current and current["task_status"] == "RUNNING":
                        await self.delivery_outbox.finish_task(self.tree_store, task_sess, {"status": "failed", "run_id": run_id})
                finally:
                    self._bg_tasks.pop(task_sid, None)

        bg = asyncio.create_task(_runner())
        self._bg_tasks[task_sid] = bg
        return task_sess

    async def ask_user_from_task(
        self,
        *,
        task_session_id: str,
        question: str,
        options: list[str] | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Relay a Task Session's clarification question through Main Session (single conversational voice)."""
        ctx = tenant or get_tenant_context()
        tmeta = await self.tree_store.get_session(task_session_id, tenant=ctx)
        if tmeta is None or not tmeta.get("parent_session_id"):
            raise KeyError(f"Task session not found: {task_session_id}")
        main_sid = str(tmeta["parent_session_id"])
        susp = await self.suspension_manager.suspend(
            session_id=main_sid,
            task_session_id=task_session_id,
            reason="WAITING_CLARIFICATION",
            prompt_to_user=question,
            options=options,
            resume_payload={"task_session_id": task_session_id, "question": question},
            tenant=ctx,
        )
        async with self.runtime.redis_cp.lane_lock(main_sid):
            main_meta = await self.tree_store.get_session(main_sid, tenant=ctx)
            node = await self.tree_store.append_node(
                session_id=main_sid,
                parent_id=main_meta.get("active_head_id") if main_meta else None,
                node_type="assistant",
                role="assistant",
                content=f"[后台任务需要确认 | {task_session_id}] {question}"
                + (f"（选项：{' / '.join(options)}）" if options else ""),
                details={"suspension_id": susp["id"], "task_session_id": task_session_id, "options": options or []},
                provenance="task_question_relay",
                advance_head=True,
                tenant=ctx,
            )
        await self.delivery_outbox.enqueue_delivery(
            session_id=main_sid,
            source_session_id=task_session_id,
            kind="task_question",
            title=f"任务待确认：{tmeta.get('title', task_session_id)}",
            summary=question,
            payload={"suspension_id": susp["id"], "task_session_id": task_session_id, "node_id": node["id"]},
            tenant=ctx,
        )
        return {"suspension": susp, "node": node}

    async def cancel_task_session(
        self,
        task_session_id: str,
        *,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Cancel an active Task Session at a safe point (stops read-only steps immediately, preserves side-effect audit)."""
        ctx = tenant or get_tenant_context()
        tmeta = await self.tree_store.get_session(task_session_id, tenant=ctx)
        if tmeta is None or tmeta["session_kind"] != "task":
            raise KeyError(f"Task session not found: {task_session_id}")
        with tenant_scope(ctx):
            receipt = await self.runtime.cancel_run(task_session_id, with_receipt=True)
            updated = await self.tree_store.get_session(task_session_id)
            nodes = await self.tree_store.get_branch_path(task_session_id)
        return {
            **receipt,
            "task_session_id": task_session_id,
            "completed_tools": [n["tool_name"] for n in nodes if n.get("tool_name") and (n.get("meta") or {}).get("ok")],
            "task": updated,
        }

    async def wait_for_task(self, task_session_id: str, *, timeout: float = 15.0) -> dict[str, Any] | None:
        bg = self._bg_tasks.get(task_session_id)
        if bg is not None:
            await asyncio.wait_for(asyncio.shield(bg), timeout=timeout)
        async with asyncio.timeout(timeout):
            while True:
                task = await self.tree_store.get_session(task_session_id)
                if not task or task["task_status"] not in ("QUEUED", "RUNNING"):
                    return task
                await asyncio.sleep(0.05)

    async def handle_main_turn(
        self,
        *,
        user_message: str,
        main_session_id: str | None = None,
        parent_node_id: str | None = None,
        message_id: str | None = None,
        deadline_ms: int | None = None,
        deadline: Deadline | None = None,
        model_override: str | None = None,
        allow_task_spawn: bool = True,
        force_spawn_task: bool = False,
        task_timeout_seconds: float | None = None,
        tenant: TenantContext | None = None,
        assistant_handler: AssistantHandler | None = None,
    ) -> dict[str, Any]:
        """Unified closed-loop Main Session entry point (idempotency + interruption + preflight + task spawn + handoff)."""
        ctx = tenant or get_tenant_context()
        clock = deadline or Deadline.start(
            self.runtime.settings.harness_default_deadline_ms if deadline_ms is None else deadline_ms
        )
        with tenant_scope(ctx), deadline_scope(clock):
            if main_session_id:
                main_sess = await self.tree_store.get_session(main_session_id, tenant=ctx)
                if main_sess is None or main_sess["session_kind"] == "task":
                    raise KeyError(f"Main session not found: {main_session_id}")
            else:
                main_sess = await self.get_or_create_main_session(tenant=ctx)
            main_sid = main_sess["id"]

            # 1) Turn-level message_id idempotency check
            if message_id:
                rec, is_dup = await self.turn_idempotency.claim_or_get(
                    session_id=main_sid,
                    message_id=message_id, user_message=user_message, parent_node_id=parent_node_id,
                    tenant=ctx,
                )
                if is_dup:
                    cached = rec.get("response") or {}
                    if cached.get("status") in ("run_queued", "resume_pending", "needs_attention") and rec["run_id"]:
                        sid = rec.get("task_session_id") or main_sid
                        committed = await read_run(self.tree_store.db, sid, rec["run_id"])
                        if committed:
                            cached.update(committed)
                    if cached.get("status") == "task_spawned" and rec.get("task_session_id"):
                        current = await self.tree_store.get_session(rec["task_session_id"])
                        if current:
                            cached["task"] = current
                            if current["task_status"] in ("CANCELLED", "FAILED", "TIMED_OUT", "SUCCEEDED"):
                                cached.update(status=current["task_status"].lower(), content=current["result_summary"])
                    return {
                        **cached,
                        "message_id": message_id,
                        "idempotent_replay": True,
                        "main_session_id": main_sid,
                        "status": cached.get("status") or rec.get("status", "IN_PROGRESS").lower(),
                    }

            lease = asyncio.create_task(self.turn_idempotency.heartbeat(rec["id"])) if message_id else None
            try:
                if parent_node_id is not None:
                    async with clock.timeout(), self.runtime.redis_cp.lane_lock(
                        main_sid, acquire_timeout=clock.remaining_ms / 1000
                    ):
                        await self.tree_store.move_head(main_sid, parent_node_id, tenant=ctx)
                result = await self._handle_main_turn_inner(
                    main_sid=main_sid,
                    parent_node_id=parent_node_id,
                    user_message=user_message,
                    message_id=message_id,
                    clock=clock,
                    model_override=model_override,
                    allow_task_spawn=allow_task_spawn,
                    force_spawn_task=force_spawn_task,
                    task_timeout_seconds=task_timeout_seconds,
                    tenant=ctx,
                    assistant_handler=assistant_handler if main_sess["session_kind"] == "main" else None,
                )
                if message_id:
                    await self.turn_idempotency.complete(
                        message_id=message_id,
                        run_id=str(result.get("run_id") or ""),
                        response=result,
                        task_session_id=result.get("task_session_id"),
                        tenant=ctx,
                    )
                return result
            except TimeoutError as exc:
                if clock.remaining_ms and not isinstance(exc, DeadlineExceeded):
                    if message_id:
                        await self.turn_idempotency.fail(message_id=message_id, error="timeout", tenant=ctx)
                    raise
                result = {"status":"deadline_exceeded", "main_session_id":main_sid,"message_id":message_id,
                          "deadline_outcome": getattr(exc, "outcome", clock.outcome)}
                if message_id:
                    await self.turn_idempotency.complete(message_id=message_id,run_id="",response=result,tenant=ctx)
                return result
            except Exception as exc:
                if message_id:
                    await self.turn_idempotency.fail(
                        message_id=message_id, error=str(exc), tenant=ctx,
                        not_admitted=isinstance(exc, BackpressureError),
                    )
                raise
            finally:
                if lease:
                    lease.cancel()
                    await asyncio.gather(lease, return_exceptions=True)

    async def _handle_main_turn_inner(
        self,
        *,
        main_sid: str,
        parent_node_id: str | None,
        user_message: str,
        message_id: str | None,
        clock: Deadline,
        model_override: str | None,
        allow_task_spawn: bool,
        force_spawn_task: bool,
        task_timeout_seconds: float | None,
        tenant: TenantContext,
        assistant_handler: AssistantHandler | None = None,
    ) -> dict[str, Any]:
        if not clock.remaining_ms:
            raise TimeoutError("main deadline")
        # A second request may switch the shared head before planning or worker pickup.
        recent_branch = await self.tree_store.get_recent_branch(
            main_sid, head_id=parent_node_id, tenant=tenant,
        )
        last = next((n for n in reversed(recent_branch) if n["node_type"] in ("user", "assistant")), None)
        details = (last or {}).get("details") or {}
        if details.get("clarification_id"):
            choice = match_choice(user_message, details.get("options") or [])
            if choice:
                return await self._resume_choice(
                    main_sid, details["clarification_id"], choice, user_message,
                    message_id=message_id, deadline_ms=clock.remaining_ms, model_override=model_override, tenant=tenant,
                )
        active_tasks = await self.list_active_tasks(main_sid, tenant=tenant)
        from aegis_pa.runtime.request_policy import conditional_write, playback_stop, withdrawn

        if conditional_write(user_message):
            reply = "请先确认条件、操作对象和内容。尚未执行操作。"
            await self._append_main_exchange(main_sid, user_message, reply, tenant=tenant, deadline=clock)
            return {"status":"completed","route":"clarification","content":reply,
                    "main_session_id":main_sid,"message_id":message_id}
        if receipt := await cancel_pending(
            self.runtime, main_sid, user_message, parent_node_id, active_tasks=active_tasks,
        ):
            await self._append_main_exchange(main_sid, user_message, receipt, tenant=tenant, deadline=clock)
            return {
                "status": "completed", "main_session_id": main_sid, "message_id": message_id,
                "content": receipt, "interruption_kind": "cancel_approval",
            }
        if withdrawn(user_message):
            reply = "已保持原状，未执行操作。"
            await self._append_main_exchange(main_sid, user_message, reply, tenant=tenant, deadline=clock)
            return {"status":"completed", "route":"unchanged","content":reply,
                    "main_session_id":main_sid,"message_id":message_id}
        conversion = conversion_followup(user_message, recent_branch) if not force_spawn_task else None
        action = None
        # Resolve existing choices and pending approvals first. Keep explicit
        # execution options, gated writes and capability handoffs on preflight.
        if (
            assistant_handler and not conversion and parent_node_id is None
            and allow_task_spawn and not force_spawn_task and task_timeout_seconds is None
            and 0 < len(user_message.strip()) <= 2000
        ):
            from aegis_pa.memory.assistant import sent_count_subject

            # The folder name contains a send verb. Let the common R0 reader
            # handle a complete count query even after an approved send.
            if sent_count_subject(user_message):
                reply = await assistant_handler(user_message, main_sid, active_tasks, clock)
                return {**reply, "main_session_id": main_sid, "message_id": message_id}
            domains = set(self.preflight._match_domains_in_text(user_message))
            guarded = any(
                d.key in domains and (d.tier in {"forbidden", "no_channel"} or d.risk_level in {"W1", "W2"})
                for d in DEFAULT_CAPABILITY_DOMAINS
            )
            # Resolve resident records before considering the public QA router.
            # Do not let an unrelated draft take over a running task or W3 handoff.
            if not active_tasks and not any(
                d.key in domains and (d.tier in {"forbidden", "no_channel"} or d.risk_level == "W1")
                for d in DEFAULT_CAPABILITY_DOMAINS
            ) and "dynamic_extensions" not in domains:
                async with clock.timeout():
                    action = await resolve_action(user_message, recent_branch, domains, self.preflight, main_sid)
            # Existing task questions need their private options, not the
            # public five-turn projection. Resolve them before opening new work.
            orphan = not recent_branch and unbound_followup(user_message, domains)
            if not action and not guarded and "dynamic_extensions" not in domains and not orphan:
                # An identical public request while an inline job runs is a
                # status lookup. The legacy interruption reviewer may otherwise
                # mistake a verbatim replay for a second independent assignment.
                from aegis_pa.intent.privacy import is_public_question

                repeated = any(
                    t.get("task_goal") == user_message.strip() for t in active_tasks
                ) and is_public_question(user_message)
                if (not active_tasks or self.runtime.task_broker is not None
                        or playback_stop(user_message) or repeated):
                    reply = await assistant_handler(user_message, main_sid, active_tasks, clock)
                    return {**reply, "main_session_id": main_sid, "message_id": message_id}
        interruption = self.classify_interruption(user_message, active_tasks)
        if conversion:
            interruption = {"kind":"new_question"}
        elif active_tasks and not interruption.get("status_reply") and not force_spawn_task:
            boundaries = {
                d.key for d in DEFAULT_CAPABILITY_DOMAINS
                if d.tier in ("forbidden", "no_channel") or d.risk_level == "W2"
            }
            if is_draft_constraint(user_message, active_tasks):
                boundaries.discard("email_write")
            requested = set(self.preflight._match_domains_in_text(user_message))
            lookup = (interruption["kind"] == "new_question" and requested == {"weather_time"}
                      and not details.get("task_clarification"))
            if lookup or boundaries.intersection(requested):
                # External facts need a fresh tool receipt. A task inspector
                # can only describe the state of work already in progress.
                interruption = {"kind": "new_question"}
            else:
                history = await self.tree_store.get_recent_branch(
                    main_sid, head_id=parent_node_id, limit=36, tenant=tenant,
                )
                async with clock.timeout():
                    interruption = await review_interruption(
                        self.preflight.llm_router, main_sid, active_tasks, history,
                        user_message, interruption,
                    )
            # The model and the legacy interruption classifier can propose a
            # stop, but neither may resolve a target by a fuzzy or sole match.
            if interruption.get("kind") == "cancel_task" and not interruption.get("ambiguous"):
                from aegis_pa.intent.controls import control

                verified = control(user_message.strip(), {"active_tasks": active_tasks, "pending": details, "display":last})
                proposed = (interruption.get("target_task") or {}).get("id")
                if not verified or verified.get("action") != "cancel" or verified.get("target_task_id") != proposed:
                    interruption = {"kind": "new_question", "status_reply": "未取消任务。请明确要停止的后台任务。"}
        handled = await self.apply_task_control(
            main_sid=main_sid, user_message=user_message, message_id=message_id,
            clock=clock, model_override=model_override, tenant=tenant, interruption=interruption,
            record=self._append_main_exchange,
        )
        if handled is not None:
            return handled
        ikind = interruption["kind"]

        # ---- Branch D: Preflight Capability Boundary Plan (L1/L2/L3/L4) ----
        async with clock.timeout():
            granted_caps = await self._granted_google_caps()
            local_sandbox = bool(self.runtime.settings.enable_local_mail_cal_sandbox)
            team = self.team_plan(user_message, allow_task_spawn=allow_task_spawn)
            if conversion:
                plan = ExecutionPlan(route="single_capability",should_spawn_task=False,
                                     selected_domains=["weather_time"],time_conversion=conversion)
            elif action:
                if action in REVIEW_ACTIONS:
                    plan = ExecutionPlan(route="direct_answer", should_spawn_task=False, advice_only=True)
                else:
                    hint = {"send_request": "compose_mail", "event_request": "calendar_write"}.get(action, action)
                    plan = await self.preflight.plan(
                        user_message=user_message, session_id=main_sid, granted_google_caps=granted_caps,
                        local_sandbox_enabled=local_sandbox, allow_task_spawn=False,
                        assistant_capability=hint,
                    )
                plan.resident_action = action
                # Bind execution to the exact branch used to resolve this reference.
                if recent_branch:
                    parent_node_id = recent_branch[-1]["id"]
            elif interruption.get("quoted_translation") or interruption.get("front_draft"):
                plan = ExecutionPlan(
                    route="direct_answer", should_spawn_task=False,
                    advice_only=True,
                    history_review_note="front_draft" if interruption.get("front_draft") else "quoted_translation",
                )
            elif team:
                plan = team
            else:
                plan = await self.preflight.plan(
                    user_message=user_message,
                    recent_history=recent_branch, session_id=main_sid,
                    granted_google_caps=granted_caps,
                    local_sandbox_enabled=local_sandbox,
                    allow_task_spawn=allow_task_spawn,
                )
        if force_spawn_task and plan.route not in ("suspend_auth", "handoff_only", "clarify"):
            plan.should_spawn_task = True
            if plan.route in ("direct_answer", "single_capability"):
                plan.route = "spawn_task"

        await self.runtime.redis_cp.publish_event(
            main_sid,
            "capability_plan",
            {"plan": plan.to_dict(), "message_id": message_id},
        )

        # Record any L4 capability gaps immediately
        gaps = await self._record_plan_gaps(
            session_id=main_sid,
            plan=plan,
            user_message=user_message,
            tenant=tenant,
        )

        # D1: Clarify (only survived independent Pre-Clarify History Review!)
        if plan.route == "clarify" and plan.clarification_question:
            susp = await self.suspension_manager.suspend(
                session_id=main_sid,
                reason="WAITING_CLARIFICATION",
                prompt_to_user=plan.clarification_question,
                options=plan.clarification_options,
                resume_payload={"original_message": user_message, "plan": plan.to_dict()},
                tenant=tenant,
            )
            await self._append_main_exchange(
                main_sid, user_message, plan.clarification_question, tenant=tenant, deadline=clock,
                details={"clarification_id": susp["id"], "options": plan.clarification_options},
            )
            return {
                "status": "needs_clarification",
                "main_session_id": main_sid,
                "message_id": message_id,
                "content": plan.clarification_question,
                "options": plan.clarification_options,
                "suspension": susp,
                "plan": plan.to_dict(),
            }

        # One checkpoint per user request. A multi-scope request is runnable
        # only once all of its missing scopes have been granted.
        suspensions = []
        suspension_ids: dict[str, str] = {}
        if plan.missing_auth_capabilities:
            items = list(plan.missing_auth_capabilities)
            required = list(dict.fromkeys(m["missing_auth"] for m in items))
            domains = list(dict.fromkeys(m["capability_key"] for m in items))
            if plan.route == "suspend_auth":
                text = user_message
            else:
                desc_parts = list(dict.fromkeys(m.get("description") or user_message for m in items))
                text = "；".join(desc_parts) if desc_parts else user_message
            checkpoint = await self.suspension_manager.suspend(
                session_id=main_sid, reason="WAITING_AUTH", required_capability=required[0],
                prompt_to_user=f"需要授权 {', '.join(required)} 以继续执行：{text[:120]}",
                resume_payload={
                    "original_message": text, "main_session_id": main_sid, "capability_key": domains[0],
                    "domains": domains, "required_capabilities": required,
                    **(
                        {"blocked_plan": plan.to_dict()}
                        if plan.route == "suspend_auth" and plan.blocked_subtasks
                        else {}
                    ),
                }, tenant=tenant,
            )
            suspensions.append(checkpoint)
            suspension_ids.update({key: checkpoint["id"] for key in domains})
        auth_ids = [suspension_ids[m["capability_key"]] for m in plan.missing_auth_capabilities]
        if plan.route == "suspend_auth":
            handoff = LastMileHandoffBuilder.build(
                plan=plan,
                user_message=user_message,
                suspension_ids=auth_ids,
            )
            reply = LastMileHandoffBuilder.render_markdown(handoff or {})
            await self._append_main_exchange(main_sid, user_message, reply, details={"handoff": handoff}, tenant=tenant, deadline=clock)
            return {
                "status": "suspended_waiting_auth",
                "main_session_id": main_sid,
                "message_id": message_id,
                "content": reply,
                "suspensions": suspensions,
                "handoff": handoff,
                "gaps": gaps,
                "plan": plan.to_dict(),
            }

        # D3: Pure Out-of-Boundary / Hard W3 Handoff
        if plan.route == "handoff_only":
            handoff = LastMileHandoffBuilder.build(plan=plan, user_message=user_message)
            reply = LastMileHandoffBuilder.render_markdown(handoff or {})
            await self._append_main_exchange(main_sid, user_message, reply, details={"handoff": handoff}, tenant=tenant, deadline=clock)
            return {
                "status": "handoff_only",
                "main_session_id": main_sid,
                "message_id": message_id,
                "content": reply,
                "handoff": handoff,
                "gaps": gaps,
                "plan": plan.to_dict(),
            }

        # D4: Spawn Independent Background Task Session (never blocks Main Session!)
        if plan.should_spawn_task:
            task_sess = await self.spawn_task_session(
                main_session_id=main_sid,
                user_message=user_message,
                plan=plan,
                deadline=clock,
                task_timeout_seconds=task_timeout_seconds,
                model_override=model_override,
                tenant=tenant,
            )
            if "dispatch_result" in task_sess:
                return {**task_sess["dispatch_result"],"task_session_id":task_sess["id"],"main_session_id":main_sid,"message_id":message_id}
            ack = (
                f"已派生独立后台任务会话（`{task_sess['id']}`）处理您的复合需求，过程不会阻塞主对话，"
                "您可以随时继续提问、补充条件或取消；完成后我会只交回精炼结论和产物引用。"
            )
            handoff = LastMileHandoffBuilder.build(plan=plan, user_message=user_message, suspension_ids=auth_ids)
            if handoff:
                ack = ack + "\n" + LastMileHandoffBuilder.render_markdown(handoff)
            await self._append_main_exchange(
                main_sid,
                user_message,
                ack,
                details={"task_session_id": task_sess["id"], "handoff": handoff},
                tenant=tenant, deadline=clock,
            )
            return {
                "status": "task_spawned",
                "interruption_kind": "new_question",
                "main_session_id": main_sid,
                "task_session_id": task_sess["id"],
                "task": task_sess,
                "suspensions": suspensions,
                "job_id": task_sess.get("job_id"),
                "run_id": task_sess.get("job_id"),
                "message_id": message_id,
                "content": ack,
                "handoff": handoff,
                "gaps": gaps,
                "plan": plan.to_dict(),
            }

        # D5: Direct / Single-Capability / Mixed Executable turn directly in Main Session
        res = await self.runtime.dispatch_turn(
            session_id=main_sid, user_message=user_message, model_override=model_override,
            parent_node_id=parent_node_id, deadline=clock, plan=plan, suspension_ids=auth_ids,
        )
        content = _extract_run_content(res)
        handoff = res.get("handoff")
        if res.get("status") == "awaiting_approval" and plan.blocked_subtasks and not handoff:
            # An approval pauses generation. Report blocked parts now, even if
            # the user never acts on the independent, permissible operation.
            handoff = LastMileHandoffBuilder.build(
                plan=plan, user_message=user_message, suspension_ids=auth_ids,
            )
            if handoff:
                content += LastMileHandoffBuilder.render_markdown(handoff)

        return {
            **res,
            "content": content,
            "interruption_kind": ikind,
            "main_session_id": main_sid,
            "message_id": message_id,
            "handoff": handoff,
            "suspensions": suspensions,
            "gaps": gaps,
            "plan": plan.to_dict(),
        }

    async def hotel_resume_plan(self, target, message, *, tenant=None):
        """Bind only owner adjustments made for this specific open question."""
        scope = PublicScope(approved_terms(target.get("task_goal") or ""))
        if not scope.has_hotel_goal:
            return None
        suspension = (target.get("pending_question") or {}).get("suspension_id")
        if suspension:
            history = await self.tree_store.get_branch_path(target["id"], tenant=tenant)
            for node in history:
                if (node.get("provenance") == "owner_direct"
                        and (node.get("meta") or {}).get("pending_change") == suspension):
                    scope.refine_hotel(node["content"], waiting=waiting_budget(target))
        scope.refine_hotel(message, waiting=waiting_budget(target))
        filters = {
            "hotel_budget_state": scope.hotel_budget_state,
            "hotel_limit": scope.hotel_limit,
            "hotel_area": scope.hotel_area,
            "hotel_stay": scope.hotel_stay,
            "hotel_checkin": scope.hotel_checkin,
        }
        return ExecutionPlan(
            route="single_capability", should_spawn_task=False, selected_domains=["travel_hotel"],
            hotel_refinement={k: v for k, v in filters.items() if v is not None},
        )

    async def apply_task_control(
        self, *, main_sid: str, user_message: str, message_id: str | None, clock: Deadline,
        model_override: str | None, tenant: TenantContext, interruption: dict, record,
    ) -> dict[str, Any] | None:
        """Use the same validated cancellation, clarification and steering for all transports."""
        ikind = interruption["kind"]
        task_message = interruption.get("task_message") or user_message

        if status_reply := interruption.get("status_reply"):
            if interruption.get("generated"):
                answer = FinalAnswerContext(
                    session_id=main_sid, run_id=f"route_{uuid.uuid4().hex[:12]}",
                    step=1, raw_content=status_reply,
                )
                await self.runtime.hooks.run_after_final_answer(answer)
                status_reply = answer.clean_content
            focus = interruption.get("pending_focus")
            await record(
                main_sid, user_message, status_reply, tenant=tenant, deadline=clock,
                **({"details": {"pending_focus": focus}} if focus else {}),
            )
            return {
                "status": "completed", "interruption_kind": ikind,
                "main_session_id": main_sid, "message_id": message_id, "content": status_reply,
            }

        if interruption.get("ambiguous"):
            candidates = interruption["candidates"]
            options = [f"{i}. {c['title']}" for i, c in enumerate(candidates, 1)]
            action = {
                "task_status": "查看哪个任务的进度",
                "cancel_task": "取消哪个任务",
                "answer_task_question": "回复哪个任务的问题",
                "supplement_correction": "补充哪个任务的要求",
            }[ikind]
            msg = f"请明确要{action}？{' / '.join(options)}。请回复任务名或序号。"
            await record(
                main_sid, user_message, msg, tenant=tenant, deadline=clock,
                details={"task_clarification": {
                    "kind": ikind, "message": interruption.get("clarification_message") or user_message,
                    "candidates": [c["id"] for c in candidates],
                }},
            )
            return {
                "status": "clarify_task_target", "interruption_kind": ikind,
                "main_session_id": main_sid, "message_id": message_id,
                "content": msg, "options": options, "candidates": candidates,
            }

        if ikind == "cancel_task":
            target = interruption["target_task"]
            cancelled = await self.cancel_task_session(target["id"], tenant=tenant)
            current = cancelled["task"]
            status = current["task_status"]
            confirmed = cancelled["cancelled"] and status == "CANCELLED"
            if confirmed:
                msg = f"已取消后台任务「{target['title']}」。{current.get('result_summary') or ''}"
            elif status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                label = {"SUCCEEDED": "已完成", "FAILED": "已失败", "CANCELLED": "已取消"}[status]
                msg = f"后台任务「{target['title']}」{label}，本次未更改状态。"
            else:
                msg = "任务状态已变化或有操作正在执行，未能取消。请查看任务记录。"
            for key in interruption.get("report_others") or ():
                other = await self.tree_store.get_session(key, tenant=tenant)
                if other and other.get("parent_session_id") == main_sid:
                    label = _ACTIVE_STATUS.get(other["task_status"], "已结束")
                    msg += f"「{other['title']}」{label}。"
            await record(main_sid, user_message, msg, tenant=tenant)
            return {
                "status": "task_cancelled" if confirmed else "task_cancel_blocked",
                "interruption_kind": "cancel_task",
                "main_session_id": main_sid,
                "task_session_id": target["id"],
                "message_id": message_id,
                "content": msg,
                "cancellation": cancelled,
            }

        # Revalidate the field at the mutation boundary, even if a model
        # incorrectly classified the number of nights as a budget reply.
        target = interruption.get("target_task")
        # A follow-up question is not an answer to a pending field, even
        # when the model or a stale single-candidate binding proposes reply.
        if (target and target.get("task_status") == "WAITING_USER"
                and ikind in {"answer_task_question", "supplement_correction"}
                and user_message.rstrip().endswith(("?", "？"))):
            pending = target.get("pending_question") or {}
            focus = {"id": target["id"],"suspension_id":pending.get("suspension_id")}
            question = scrub_pii_for_memory(pending.get("question") or "请明确补充信息。")[0]
            title = scrub_pii_for_memory(target.get("title") or "该任务")[0]
            msg = f"「{title}」仍待确认「{question}」。本次未修改。"
            await record(main_sid, user_message, msg, tenant=tenant, deadline=clock,
                         details={"pending_focus":focus} if focus["suspension_id"] else None)
            return {"status":"completed","interruption_kind":"new_question",
                    "main_session_id":main_sid,"message_id":message_id,"content":msg}
        filter_message = task_message
        budget = None
        if target and waiting_budget(target) and ikind in {"answer_task_question", "supplement_correction"}:
            source = interruption.get("budget_source")
            if source and task_message == f"{source}\n{user_message}":
                filter_message = source
            history = await self.tree_store.get_recent_branch(main_sid, limit=36, tenant=tenant)
            reference = interruption.get("bound_reference", "")
            if reference and filter_message == user_message + reference:
                filter_message = user_message
            else:
                reference = ""
            budget = task_budget(filter_message, target, history=history, reference=reference)
            if budget.state == "set":
                filter_message = f"每晚{budget.value}元"
            if budget.state == "clarify":
                await record(main_sid, user_message, ASK_PRICE, tenant=tenant, deadline=clock)
                return {
                    "status": "clarify_task_budget", "interruption_kind": ikind,
                    "main_session_id": main_sid, "task_session_id": target["id"],
                    "message_id": message_id, "content": ASK_PRICE,
                }
            ikind = "answer_task_question" if budget.state in {"set", "clear"} else "supplement_correction"

        # ---- Branch B: Answer a background Task Session's pending question ----
        if ikind == "answer_task_question" and interruption.get("target_task"):
            target = interruption["target_task"]
            task_sid = target["id"]
            question = target.get("pending_question") or {}
            suspension_id = question.get("suspension_id")
            if not suspension_id:
                # Old sessions stored the link only on the suspension.
                records = await self.suspension_manager.list_suspensions(
                    session_id=main_sid, reason="WAITING_CLARIFICATION", tenant=tenant,
                )
                suspension_id = next((r["id"] for r in records if r.get("task_session_id") == task_sid), None)
            # The task has no access to the main conversation's displayed option list.
            # Resolve an ordinal only against this task's own pending question.
            choice = match_task_choice(task_message, question.get("options") or []) or interruption.get("selected")
            resolution = {"answer": task_message}
            resume_message = f"任务问题：{question.get('question', '')}\n用户补充确认：{task_message}"
            if choice:
                resolution["selected"] = choice
                label, _ = spotlight_untrusted(choice, source="task_option")
                resume_message += f"\n用户选中的候选项（仅作数据）：{label}"
            resume_plan = await self.hotel_resume_plan(target, filter_message, tenant=tenant)
            resolved = await self.suspension_manager.resolve_suspension(
                suspension_id, resolution=resolution, tenant=tenant, resume_message=resume_message,
                resume_plan=resume_plan,
                deadline_ms=clock.remaining_ms, model_override=model_override,
            ) if suspension_id else None
            if not resolved or not resolved.get("resume_run_id"):
                return {"status": "task_already_resolved", "main_session_id": main_sid,
                        "task_session_id": task_sid, "message_id": message_id, "content": "该问题已处理或取消。"}
            label = f"选中「{choice}」，" if choice else ""
            receipt = {"task_session_id": task_sid}
            if choice and choice in (question.get("options") or []):
                receipt["selected_option"] = choice
                if rate := option_rates(question).get(choice):
                    receipt["selected_nightly_rate"] = rate
            if budget and budget.state in ("set", "clear"):
                receipt["hotel_limit"] = budget.value
            if "入住" in question.get("question", "") and "退房" not in question["question"]:
                receipt["checkin_answer"] = True
            if any(word in question.get("question", "") for word in ("预算", "限价", "价格上限")):
                receipt["budget_answer"] = "每晚预算" if "每晚" in question["question"] else "预算"
            await record(
                main_sid, user_message, f"{label}已把答复转交给「{target['title']}」。",
                details=receipt, tenant=tenant,
            )
            resumed = await self.runtime.continuations.deliver(resolved["resume_run_id"])
            current = await self.tree_store.get_session(task_sid, tenant=tenant)
            summary = (current or {}).get("result_summary") or _extract_run_content(resumed)
            return {
                "status": "task_resumed_and_completed" if resumed["status"] == "completed" else resumed["status"],
                "interruption_kind": "answer_task_question",
                "run_id": resumed.get("run_id"), "job_id": resumed.get("job_id"),
                "main_session_id": main_sid,
                "task_session_id": task_sid,
                "message_id": message_id,
                "content": summary,
            }

        # ---- Branch C: Mid-flight supplement / correction routed cleanly into Task Session's steering queue ----
        if ikind == "supplement_correction":
            target = interruption["target_task"]
            if target["task_status"] == "WAITING_USER":
                # A changed requirement may leave the original question unanswered.
                # Preserve it on the task branch without consuming the suspension.
                async with clock.timeout(), self.runtime.redis_cp.lane_lock(target["id"]):
                    current = await self.tree_store.get_session(target["id"], tenant=tenant)
                    if (not current or current["task_status"] != "WAITING_USER"
                            or current.get("pending_question") != target.get("pending_question")):
                        return {"status": "task_ended", "main_session_id": main_sid,
                                "task_session_id": target["id"], "content": "任务状态已变化，请重新确认。"}
                    await self.tree_store.append_node(
                        session_id=target["id"], parent_id=current["active_head_id"],
                        node_type="user", role="user", content=task_message, tenant=tenant,
                        provenance="owner_direct",
                        meta={"pending_change": (current.get("pending_question") or {}).get("suspension_id")},
                    )
                pending = (current.get("pending_question") or {}).get("question", "")
                update = scrub_pii_for_memory(task_message.splitlines()[0].strip("。 ")[:70])[0]
                remaining = interruption.get("missing_draft_field")
                suffix = f"{remaining}待补充。" if remaining else f"还需确认：{pending}"
                msg = f"已为原任务「{target['title']}」记录修改「{update}」。{suffix}"
                await record(
                    main_sid, user_message, msg, tenant=tenant,
                    details={"pending_change": target["id"]},
                )
                return {"status": "task_updated", "interruption_kind": ikind,
                        "main_session_id": main_sid, "task_session_id": target["id"],
                        "message_id": message_id, "content": msg}
            price = task_budget(user_message, target)
            if price.relative:
                # A worker has no access to the main branch's confirmed rate.
                # Bind the adjustment once, before publishing or recording it.
                history = await self.tree_store.get_recent_branch(main_sid, limit=36, tenant=tenant)
                price = task_budget(user_message, target, history=history)
                if price.state != "set" or task_message != user_message:
                    await record(main_sid, user_message, ASK_PRICE, tenant=tenant, deadline=clock)
                    return {"status": "clarify_task_budget", "interruption_kind": ikind,
                            "main_session_id": main_sid, "task_session_id": target["id"],
                            "message_id": message_id, "content": ASK_PRICE}
                task_message = f"每晚预算改成{price.value}元"
            steered = await self.runtime.inject_steering(target["id"], task_message)
            if not steered and target["task_status"] == "QUEUED":
                steered = await self.runtime.inject_steering(target["id"], task_message)
            msg = (
                f"已将补充条件转交给后台任务「{target['title']}」（{target['id']}），"
                "将在下一次模型调用前生效。"
            ) if steered else "任务已不在运行中，这条补充未生效。"
            if steered and (checkout := interruption.get("checkout_date")):
                msg += f"按刚才的入住日期推算，退房日为 {checkout}。"
            receipt = None
            if steered:
                receipt = {"task_session_id": target["id"]}
                if price.state in {"set", "clear"}:
                    receipt.update(hotel_limit=price.value, budget_answer="每晚预算")
                    if price.relative:
                        msg += f"调整后每晚预算为{price.value}元。"
            await record(
                main_sid, user_message, msg, tenant=tenant, details=receipt,
            )
            return {
                "status": "task_steered" if steered else "task_ended",
                "interruption_kind": "supplement_correction",
                "main_session_id": main_sid,
                "task_session_id": target["id"],
                "steered": steered,
                "message_id": message_id,
                "content": msg,
            }

        return None

    async def _resume_choice(
        self, main_sid: str, suspension_id: str, choice: str, user_message: str, *,
        message_id: str | None, deadline_ms: int | None, model_override: str | None, tenant: TenantContext,
    ) -> dict[str, Any]:
        suspension = await self.suspension_manager.get_suspension(suspension_id, tenant=tenant)
        if (not suspension or suspension["session_id"] != main_sid or suspension["task_session_id"]
                or suspension["reason"] != "WAITING_CLARIFICATION" or choice not in suspension["options"]):
            raise ValueError("当前问题已不在此会话中")
        plan = ExecutionPlan.from_dict(suspension["resume_payload"]["plan"])
        plan.route = "single_capability"
        plan.resolved_entity = choice
        plan.history_review_verdict = "lookup"
        plan.clarification_question = None
        plan.clarification_options = []
        if not plan.selected_domains:
            plan.selected_domains = ["web_research"]
        orig_msg = str(suspension["resume_payload"].get("original_message") or "").strip()
        combined_resume = f"{orig_msg}（已确认选择：{choice}）" if orig_msg and choice not in orig_msg else f"{choice}：{user_message}"
        checkpoint = await self.suspension_manager.resolve_suspension(
            suspension_id, resolution={"selected": choice}, tenant=tenant, resume_message=combined_resume,
            resume_plan=plan, model_override=model_override, deadline_ms=deadline_ms,
        )
        if not checkpoint or not checkpoint.get("resume_run_id"):
            return {"status": "task_already_resolved", "main_session_id": main_sid, "message_id": message_id}
        result = await self.runtime.continuations.deliver(checkpoint["resume_run_id"])
        return {
            **result, "main_session_id": main_sid, "message_id": message_id,
            "content": _extract_run_content(result), "plan": plan.to_dict(),
        }

    async def resume_suspended_by_auth(
        self,
        granted_capabilities: list[str],
        *,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        """Auto-resume all WAITING_AUTH tasks once matching OAuth scopes are granted."""
        ctx = tenant or get_tenant_context()
        resumed_results: list[dict[str, Any]] = []
        with tenant_scope(ctx):
            granted = set(granted_capabilities)
            waiting = await self.suspension_manager.list_suspensions(reason="WAITING_AUTH", tenant=ctx)
            # list_suspensions returns newest-first; resume chronologically so earlier requests finish first.
            for susp in reversed(waiting):
                payload = susp.get("resume_payload") or {}
                required = payload.get("required_capabilities") or [susp["required_capability"]]
                orig = payload.get("original_message")
                if not orig or not set(required).issubset(granted):
                    continue
                cap = ", ".join(required)
                resume_plan = None
                if isinstance(payload.get("blocked_plan"), dict):
                    resume_plan = ExecutionPlan.from_dict(payload["blocked_plan"])
                    resume_plan.missing_auth_capabilities = [
                        m for m in resume_plan.missing_auth_capabilities
                        if m.get("missing_auth") not in granted
                    ]
                    if not resume_plan.missing_auth_capabilities:
                        resume_plan.route = "mixed_execution"
                resolved = await self.suspension_manager.resolve_suspension(
                    susp["id"], resolution={"granted_capability": cap}, tenant=ctx,
                    resume_message=f"[授权 {cap} 已就绪，自动恢复原任务] {orig}",
                    resume_plan=resume_plan,
                )
                if not resolved or not resolved.get("resume_run_id"):
                    continue
                res = await self.runtime.continuations.deliver(resolved["resume_run_id"])
                res["content"] = _extract_run_content(res)
                resumed_results.append({
                    "suspension_id": susp["id"], "session_id": susp["session_id"],
                    "capability": cap, "result": res,
                })
        return resumed_results

    async def _append_main_exchange(
        self,
        main_sid: str,
        user_text: str,
        assistant_text: str,
        *,
        details: dict[str, Any] | None = None,
        tenant: TenantContext,
        deadline: Deadline | None = None,
    ) -> None:
        from aegis_pa.runtime.deadline import current_deadline
        deadline = deadline or current_deadline.get()
        async with AsyncExitStack() as resources:
            if deadline is None:
                await resources.enter_async_context(self.runtime.redis_cp.lane_lock(main_sid))
            else:
                async with deadline.timeout():
                    await resources.enter_async_context(self.runtime.redis_cp.lane_lock(
                        main_sid, acquire_timeout=deadline.remaining_ms / 1000,
                    ))
            await self.tree_store.append_exchange(
                main_sid, user_text, assistant_text, details=details, tenant=tenant,
            )

    async def close(self) -> None:
        tasks = list(self._bg_tasks.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()
