from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import (
    ActionExecutionRecord,
    RunExecutionRecord,
    SessionRecord,
    SubAgentTaskRecord,
    TaskSuspensionRecord,
)
from aegis_pa.harness.action_lease import maintain_action_lease, renew_action_lease
from aegis_pa.harness.observability import METRIC_TOOL_CALLS_TOTAL
from aegis_pa.harness.safety import TurnTaintState, compute_action_id
from aegis_pa.runtime.continuations import stage_approval_followup
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.task_plan import record_outcome, terminal_steps
from aegis_pa.runtime.tools import PreparedCall, ToolOutcome, ToolRegistry
from aegis_pa.runtime.hooks import OutboundDLPHook, ToolExecContext
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)


class TaskCancelledError(Exception):
    """The owner cancelled this task before the approval could be recorded."""


class HITLApprovalManager:
    """Persistent HITL approval & deterministic action_id idempotency state machine.

    State transitions:
      PENDING_APPROVAL -> EXECUTING -> SUCCEEDED (-> UNDONE if reversible)
                                    -> FAILED
      PENDING_APPROVAL -> REJECTED

    Guarantees:
    - Network retries or double-clicks on Approve NEVER execute a W2 action twice.
    - Pending approvals survive process restarts in PostgreSQL/SQLite.
    """

    def __init__(
        self,
        db: DatabaseManager,
        tool_registry: ToolRegistry,
        *,
        instance_id: str | None = None,
    ) -> None:
        self.db = db
        self.tool_registry = tool_registry
        self.owner_host = socket.gethostname()
        self.instance_id = instance_id or f"{self.owner_host}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    async def _lock_action_session(self, sess: AsyncSession, action_id: str) -> SessionRecord | None:
        ctx = get_tenant_context()
        return await SessionTreeStore.lock_session(sess, select(ActionExecutionRecord.session_id).where(
            ActionExecutionRecord.action_id == action_id, ActionExecutionRecord.tenant_id == ctx.tenant_id,
            ActionExecutionRecord.user_id == ctx.user_id,
        ).scalar_subquery())

    async def confirm_cancel(self, session_id: str):
        async with self.db.session() as db:
            session = await SessionTreeStore.lock_session(db, session_id)
            if session and session.task_status == "CANCELLED" and session.cancellation_json:
                data = json.loads(session.cancellation_json)
                data.update(stopping=False, aborted_read_steps=True)
                session.cancellation_json = json.dumps(data)
                session.result_summary = session.result_summary.replace("已请求停止", "已停止")

    async def cancel_run(self, session_id: str, *, run_id: str | None = None) -> dict[str, Any]:
        """与审批抢占共用会话行锁，执行中拒绝取消，绝不回滚已成功的写入。"""
        ctx = get_tenant_context()
        active = bool(run_id)
        result = {"cancelled": False, "completed_writes": [],
                  "cancelled_pending_approvals": [], "aborted_read_steps": False}
        async with self.db.session() as sess:
            task = await SessionTreeStore.lock_session(sess, session_id)
            if task is None:
                raise KeyError(session_id)
            is_task = task.session_kind == "task"
            if is_task and task.task_status == "CANCELLED":
                return json.loads(task.cancellation_json) if task.cancellation_json else {
                    **result, "cancelled": True, "aborted_read_steps": True,
                }
            if is_task and task.task_status not in (
                "RUNNING", "QUEUED", "NEEDS_ATTENTION", "WAITING_USER", "WAITING_AUTH", "WAITING_APPROVAL"
            ):
                return result
            if is_task and task.task_run_id and task.task_status in ("RUNNING", "QUEUED"):
                current = await sess.get(RunExecutionRecord, task.task_run_id, with_for_update=True)
                if current and current.status in ("COMPLETED", "FAILED", "TIMED_OUT", "INTERRUPTED"):
                    return result
            action_scope, run_scope = [], []
            if not is_task:
                a, rr = ActionExecutionRecord, RunExecutionRecord
                if not run_id:
                    run_id = await sess.scalar(select(rr.run_id).filter_by(
                        session_id=session_id, tenant_id=ctx.tenant_id, user_id=ctx.user_id
                    ).where(rr.status.in_(("RUNNING", "QUEUED", "PREPARING", "AWAITING_APPROVAL",
                                           "AWAITING_SUBAGENTS", "RESUME_PENDING", "DISPATCHING"))).order_by(rr.started_at.desc()).limit(1))
                if run_id:
                    run_scope = [rr.run_id == run_id]
                    action_scope = [a.turn_id.startswith(run_id + "_s", autoescape=True)]
                else:
                    turn_id = await sess.scalar(select(a.turn_id).filter_by(
                        session_id=session_id, tenant_id=ctx.tenant_id, user_id=ctx.user_id,
                        status="PENDING_APPROVAL").order_by(a.created_at.desc()).limit(1))
                    if not turn_id:
                        return result
                    action_scope, run_scope = [a.turn_id == turn_id], [False]
            actions = (await sess.scalars(select(ActionExecutionRecord).where(
                *action_scope,
                ActionExecutionRecord.tenant_id == ctx.tenant_id, ActionExecutionRecord.user_id == ctx.user_id,
                ActionExecutionRecord.session_id == session_id,
                ActionExecutionRecord.status.in_(("PENDING_APPROVAL", "EXECUTING", "SUCCEEDED")),
            ).order_by(ActionExecutionRecord.created_at, ActionExecutionRecord.action_id).with_for_update())).all()
            if any(action.status == "EXECUTING" for action in actions):
                return result
            for action in actions:
                item = {"action_id": action.action_id, "tool_name": action.tool_name,
                        "risk_level": action.risk_level}
                if action.status == "SUCCEEDED":
                    if action.risk_level in {"W1", "W2"}:
                        result["completed_writes"].append(item)
                    continue
                result["cancelled_pending_approvals"].append(item)
                action.status = "REJECTED"
                action.result_json = json.dumps({"ok": False, "rejected": True, "reason": "任务已取消"}, ensure_ascii=False)
                action.updated_at = datetime.now(timezone.utc)
                await SessionTreeStore.stage_approval_receipt(sess, action)
            if is_task:
                await sess.execute(update(TaskSuspensionRecord).where(
                    TaskSuspensionRecord.tenant_id == ctx.tenant_id, TaskSuspensionRecord.user_id == ctx.user_id,
                    TaskSuspensionRecord.task_session_id == session_id, TaskSuspensionRecord.status == "SUSPENDED",
                ).values(status="CANCELLED"))
            sub_q = update(SubAgentTaskRecord).where(
                SubAgentTaskRecord.tenant_id == ctx.tenant_id,
                SubAgentTaskRecord.user_id == ctx.user_id,
                SubAgentTaskRecord.session_id == session_id,
                SubAgentTaskRecord.status == "QUEUED",
            )
            if not is_task and run_id:
                sub_q = sub_q.where(SubAgentTaskRecord.parent_run_id == run_id)
            await sess.execute(
                sub_q.values(
                    status="CANCELLED",
                    result_text="主任务已取消。",
                    updated_at=datetime.now(timezone.utc),
                )
            )
            cancelled = await sess.execute(update(RunExecutionRecord).where(
                *run_scope,
                RunExecutionRecord.session_id == session_id,
                RunExecutionRecord.tenant_id == ctx.tenant_id, RunExecutionRecord.user_id == ctx.user_id,
                RunExecutionRecord.status.in_(("RESUME_PENDING", "DISPATCHING", "NEEDS_ATTENTION", "QUEUED",
                                                "PREPARING", "RUNNING", "AWAITING_APPROVAL", "AWAITING_SUBAGENTS")),
            ).values(status="CANCELLED", outcome="cancelled", resume_json=None, next_dispatch_at=None,
                     finished_at=datetime.now(timezone.utc)))
            if is_task or cancelled.rowcount or result["cancelled_pending_approvals"]:
                result.update(cancelled=True, aborted_read_steps=not active, stopping=active)
            if is_task:
                task.task_status = "CANCELLED"
                done = "、".join(a["tool_name"] for a in result["completed_writes"]) or "无"
                count = len(result["cancelled_pending_approvals"])
                state = "已请求停止" if active else "已停止"
                task.result_summary = f"{state}任务并驳回 {count} 项待审批操作。已完成且仍生效的写操作有 {done}。"
                task.pending_question_json = None
                task.plan_steps_json = json.dumps(terminal_steps(json.loads(task.plan_steps_json or "[]"), "CANCELLED"), ensure_ascii=False)
                task.cancellation_json = json.dumps(result, ensure_ascii=False)
                task.updated_at = datetime.now(timezone.utc)
            return result

    async def create_or_get_pending(
        self,
        *,
        action_id: str,
        session_id: str,
        turn_id: str,
        tool_call_id: str,
        tool_name: str,
        risk_level: str,
        args: dict[str, Any],
        taint_state: TurnTaintState,
        toxic_flow: bool,
        dlp_warnings: list[str] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Persist a W2 action awaiting user approval. Returns (action_dict, already_succeeded)."""
        spec = self.tool_registry.get_spec(tool_name)
        preview: dict[str, Any] = {
            "tool_name": tool_name,
            "risk_level": risk_level,
            "reversible": bool(spec.reversible) if spec else False,
            "args": args,
        }
        if spec and spec.preview_builder is not None:
            try:
                extra_preview = await spec.preview_builder(args)
                preview.update(extra_preview)
            except Exception as exc:
                logger.warning("Preview builder failed for %s: %s", tool_name, exc)
                preview["preview_error"] = str(exc)

        taint_trace = taint_state.to_dict()
        if preview.get("stranger_recipient"):
            taint_trace["stranger_recipient"] = True
        if dlp_warnings:
            preview["dlp_warnings"] = list(dlp_warnings)
            taint_trace["dlp_warnings"] = list(dlp_warnings)
        # Elevate toxic_flow if tainted + stranger external recipient OR outbound DLP secret/OTP alert
        effective_toxic = (
            toxic_flow or taint_state.is_toxic_flow(risk_level)
            or (taint_state.tainted and bool(taint_state.injection_signals))
            or (taint_state.tainted and bool(preview.get("stranger_recipient")))
            or bool(dlp_warnings)
        )

        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            task = await SessionTreeStore.lock_session(sess, session_id)
            if task is not None and task.task_status == "CANCELLED":
                raise TaskCancelledError(session_id)
            run_id, sep, step = turn_id.rpartition("_s")
            if sep and step.isdigit():
                row = await sess.get(RunExecutionRecord, run_id)
                if row and row.session_id == session_id and row.status == "CANCELLED":
                    raise TaskCancelledError(session_id)
            existing = (
                await sess.execute(
                    select(ActionExecutionRecord).where(
                        ActionExecutionRecord.action_id == action_id,
                        ActionExecutionRecord.tenant_id == ctx.tenant_id,
                        ActionExecutionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return self._to_dict(existing), existing.status == "SUCCEEDED"

            rec = ActionExecutionRecord(
                action_id=action_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                session_id=session_id,
                turn_id=turn_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                risk_level=risk_level,
                args_json=json.dumps(args, ensure_ascii=False, default=str),
                preview_json=json.dumps(preview, ensure_ascii=False, default=str),
                status="PENDING_APPROVAL",
                tainted=taint_state.tainted,
                toxic_flow=effective_toxic,
                taint_trace_json=json.dumps(taint_trace, ensure_ascii=False),
            )
            sess.add(rec)
            await sess.flush()
            return self._to_dict(rec), False

    async def record_auto_w1(
        self,
        *,
        action_id: str,
        session_id: str,
        turn_id: str,
        tool_call_id: str,
        tool_name: str,
        args: dict[str, Any],
        result_content: str,
        details: dict[str, Any],
        undo_ref: dict[str, Any] | None,
        tainted: bool,
        ok: bool,
    ) -> dict[str, Any]:
        """Record an automatically executed reversible W1 action (e.g. email_draft) for audit & undo."""
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            existing = (
                await sess.execute(
                    select(ActionExecutionRecord).where(
                        ActionExecutionRecord.action_id == action_id,
                        ActionExecutionRecord.tenant_id == ctx.tenant_id,
                        ActionExecutionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return self._to_dict(existing)
            rec = ActionExecutionRecord(
                action_id=action_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                session_id=session_id,
                turn_id=turn_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                risk_level="W1",
                args_json=json.dumps(args, ensure_ascii=False, default=str),
                preview_json=json.dumps({"tool_name": tool_name, "args": args, "reversible": bool(undo_ref)}, ensure_ascii=False, default=str),
                status="SUCCEEDED" if ok else "FAILED",
                result_json=json.dumps({"content": result_content, "details": details, "ok": ok}, ensure_ascii=False, default=str),
                undo_ref_json=json.dumps(undo_ref, ensure_ascii=False) if undo_ref else None,
                tainted=tainted,
                toxic_flow=False,
            )
            sess.add(rec)
            await sess.flush()
            return self._to_dict(rec)

    async def execute_w1(self, item: PreparedCall, session_id: str, turn_id: str, taint: TurnTaintState) -> ToolOutcome:
        spec, aid = item.spec, item.action_id
        if not spec or spec.risk_level != "W1" or item.blocked_reason:
            raise PermissionError("无效轻写操作")
        ctx = get_tenant_context()
        async with self.db.session() as db:
            session = await SessionTreeStore.lock_session(db, session_id)
            run_id = turn_id.rpartition("_s")[0]
            run = await db.get(RunExecutionRecord, run_id) if run_id else None
            if not session or session.task_status == "CANCELLED" or (run and run.status != "RUNNING"):
                raise TaskCancelledError(session_id)
            prior = await db.get(ActionExecutionRecord, aid)
            if prior:
                if (prior.tenant_id, prior.user_id, prior.session_id) != (ctx.tenant_id, ctx.user_id, session_id):
                    raise PermissionError("操作归属不匹配")
                data = json.loads(prior.result_json or "{}")
                return ToolOutcome(
                    data.get("content") or "操作已领取，等待对账。", data.get("details", {}),
                    provenance=spec.provenance, ok=prior.status == "SUCCEEDED", cached=True,
                    undo_ref=json.loads(prior.undo_ref_json or "null"),
                )
            db.add(ActionExecutionRecord(
                action_id=aid, tenant_id=ctx.tenant_id, user_id=ctx.user_id, session_id=session_id,
                turn_id=turn_id, tool_call_id=item.tool_call.id, tool_name=spec.name, risk_level="W1",
                status="EXECUTING", args_json=json.dumps(item.parsed_args, ensure_ascii=False),
                preview_json=json.dumps({"tool_name": spec.name, "reversible": spec.reversible}),
                owner_host=self.owner_host, owner_pid=os.getpid(), owner_instance_id=self.instance_id,
                tainted=taint.tainted, heartbeat_at=datetime.now(timezone.utc),
            ))
        async with maintain_action_lease(self.db, aid, self.instance_id):
            if not await renew_action_lease(self.db, aid, self.instance_id):
                raise PermissionError("写操作租约已失效")
            try:
                out = await spec.handler({**item.parsed_args, "_action_id": aid})
                status = "SUCCEEDED" if out.ok else "FAILED"
                payload = {"ok": out.ok, "content": out.content, "details": out.details}
            except Exception:
                status, payload, undo = await self.reconcile_uncertain(aid, spec, item.parsed_args)
                out = ToolOutcome(payload["content"], payload.get("details", {}), ok=status == "SUCCEEDED", undo_ref=undo)
            # 轻写回执仍由 ToolStep 按原始批次顺序追加。
            async with self.db.session() as db:
                await SessionTreeStore.lock_session(db, session_id)
                rec = await db.get(ActionExecutionRecord, aid, with_for_update=True)
                if not rec or rec.status != "EXECUTING" or rec.owner_instance_id != self.instance_id:
                    raise PermissionError("轻写状态已由其他实例接管")
                rec.status = status
                rec.result_json = json.dumps(payload, ensure_ascii=False, default=str)
                rec.undo_ref_json = json.dumps(out.undo_ref) if out.undo_ref else None
            return out

    async def _review_edit(self, record, args, spec):
        errors = spec.argument_errors(args)
        if errors or any(key.startswith("_") for key in args):
            raise ValueError("审批参数不合法，请按工具定义重新填写")
        trace = json.loads(record.taint_trace_json or "{}")
        state = TurnTaintState(tainted=record.tainted, has_private_data=trace.get("has_private_data", False),
                               injection_signals=trace.get("injection_signals", []))
        # A changed envelope no longer has the original owner's exact field
        # binding. Re-evaluate both historic exposure and short-code DLP.
        if trace.get("owner_fields_only") and args != json.loads(record.args_json):
            for source in trace.get("historical_sources", []):
                state.record_source(source, historical=True)
            record.tainted = state.tainted
            trace.pop("owner_fields_only")
            trace.update(state.to_dict())
        from aegis_pa.llm.router import ToolCallItem

        new_id = compute_action_id(record.session_id, record.turn_id, spec.name, args)
        call = PreparedCall(0, ToolCallItem(record.tool_call_id, spec.name, json.dumps(args)),
                            spec, args, new_id, needs_approval=True, risk_level="W2")
        review = ToolExecContext(record.session_id, record.turn_id, 0, [call], state)
        await OutboundDLPHook().before_tool_execute(review)
        prev = json.loads(record.preview_json or "{}")
        preview = {"tool_name": spec.name, "risk_level": "W2", "args": args, "reversible": spec.reversible}
        if spec.preview_builder:
            preview.update(await spec.preview_builder(args))
        warnings = review.dlp_warnings_by_action.get(new_id, [])
        preview["dlp_warnings"] = trace["dlp_warnings"] = warnings
        trace["stranger_recipient"] = bool(preview.get("stranger_recipient"))
        previous = json.loads(record.args_json)
        changes = [*prev.get("revisions", []), {"action_id": record.action_id, "args": previous,
                    "dlp_warnings": prev.get("dlp_warnings", []), "toxic_flow": record.toxic_flow}]
        preview.update(revisions=changes, execution_fingerprint=new_id)
        record.toxic_flow = bool(record.toxic_flow or warnings or state.is_toxic_flow("W2")
                                 or trace["stranger_recipient"] or state.injection_signals)
        record.taint_trace_json = json.dumps(trace, ensure_ascii=False)
        record.args_json = json.dumps(args, ensure_ascii=False)
        record.preview_json = json.dumps(preview, ensure_ascii=False)
        critical = ("to", "attendees", "start_time", "end_time", "send_updates", "thread_id", "in_reply_to")
        return (record.toxic_flow or spec.name.startswith("mcp__")
                or any(previous.get(key) != args.get(key) for key in critical)
                or any(prev.get(key) != preview.get(key) for key in ("stranger_recipient", "conflicts")))

    async def reconcile_uncertain(self, action_id, spec, args):
        # 只能依据外部凭据认定成功。未查到不等于未执行，尤其是异步写入。
        probe = {}
        if spec.reconcile_handler:
            try:
                async with asyncio.timeout(10):
                    probe = await spec.reconcile_handler(action_id, args)
            except Exception as exc:
                logger.warning("写入对账未能确认 %s (%s)", action_id, type(exc).__name__)
        if probe.get("state") == "CONFIRMED_EXECUTED":
            return "SUCCEEDED", {
                "ok": True, "content": probe.get("content") or "已对账确认执行成功。",
                "details": probe.get("details") or {}, "reconciled": True,
            }, probe.get("undo_ref")
        status = ("RECOVERABLE_FAILED" if spec.reversible and probe.get("state") == "CONFIRMED_ABSENT"
                  else "FAILED_NEEDS_REVIEW")
        return status, {
            "ok": False, "content": "写入未确认，已停止续跑。请先核对外部记录。",
            "details": {"state": probe.get("state", "UNKNOWN")},
        }, None

    async def approve_and_execute(
        self,
        action_id: str,
        *,
        edited_args: dict[str, Any] | None = None,
        auto_resume: bool = False,
    ) -> dict[str, Any]:
        """Atomically claim PENDING_APPROVAL -> EXECUTING and execute idempotently."""
        now_utc = datetime.now(timezone.utc)
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            task = await self._lock_action_session(sess, action_id)
            if task is not None and task.task_status == "CANCELLED":
                # Legacy pending cards from before cancellation became transactional.
                await sess.execute(update(ActionExecutionRecord).where(
                    ActionExecutionRecord.action_id == action_id, ActionExecutionRecord.session_id == task.id,
                    ActionExecutionRecord.status == "PENDING_APPROVAL",
                ).values(status="REJECTED", result_json=json.dumps({"ok": False, "rejected": True, "reason": "任务已取消"})))
            res = await sess.execute(
                update(ActionExecutionRecord)
                .where(
                    ActionExecutionRecord.action_id == action_id,
                    ActionExecutionRecord.tenant_id == ctx.tenant_id,
                    ActionExecutionRecord.user_id == ctx.user_id,
                    ActionExecutionRecord.status == "PENDING_APPROVAL",
                )
                .values(
                    status="EXECUTING",
                    auto_resume=auto_resume,
                    owner_host=self.owner_host,
                    owner_pid=os.getpid(),
                    owner_instance_id=self.instance_id,
                    heartbeat_at=now_utc,
                    updated_at=now_utc,
                )
            )
            claimed = (res.rowcount or 0) == 1
            rec = (
                await sess.execute(
                    select(ActionExecutionRecord).where(
                        ActionExecutionRecord.action_id == action_id,
                        ActionExecutionRecord.tenant_id == ctx.tenant_id,
                        ActionExecutionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if rec is None:
                raise KeyError(f"Action not found: {action_id}")
            if not claimed:
                return await self._record_decision(sess, rec, replay=True)

            args = edited_args if isinstance(edited_args, dict) else json.loads(rec.args_json or "{}")
            spec = self.tool_registry.get_spec(rec.tool_name)
            if not spec or spec.risk_level != "W2" or rec.risk_level != "W2":
                raise ValueError("审批能力已变更，请重新发起")
            if spec.required_google_capability and spec not in await self.tool_registry.visible_specs():
                raise ValueError("授权已变化，请重新授权")
            if edited_args is not None and edited_args != json.loads(rec.args_json):
                needs_confirmation = await self._review_edit(rec, args, spec)
                if needs_confirmation:
                    rec.action_id = json.loads(rec.preview_json)["execution_fingerprint"]
                    rec.status, rec.auto_resume = "PENDING_APPROVAL", False
                    rec.heartbeat_at, rec.owner_instance_id = None, ""
                    await sess.flush()
                    return {**self._to_dict(rec), "idempotent_replay": False, "pending_remaining": 1,
                            "tool_result_node": None, "review_required": True}
            execution_id = json.loads(rec.preview_json or "{}").get("execution_fingerprint", action_id)
            tool_name = rec.tool_name
            risk_level = rec.risk_level

        spec = self.tool_registry.get_spec(tool_name)
        if spec is None:
            await self._finalize_action(action_id, "FAILED", {"ok": False, "content": f"Unknown tool: {tool_name}"}, None)
            raise ValueError(f"Unknown tool: {tool_name}")

        # Pass deterministic action_id to the connector (used as Google Calendar event id / Gmail dedupe key)
        exec_args = {**args, "_action_id": execution_id}
        t0 = time.perf_counter()
        async with maintain_action_lease(self.db, action_id, self.instance_id):
            try:
                async with self.tool_registry.write_lock(spec):
                    # A stalled executor can lose its lease while waiting behind another write.
                    if not await renew_action_lease(self.db, action_id, self.instance_id):
                        async with self.db.session() as sess:
                            await self._lock_action_session(sess, action_id)
                            rec = await sess.get(ActionExecutionRecord, action_id, with_for_update=True)
                            if rec is None:
                                raise KeyError(action_id)
                            return await self._record_decision(sess, rec, replay=True)
                    if spec.required_google_capability and spec not in await self.tool_registry.visible_specs():
                        raise PermissionError("授权已变化，请重新授权")
                    outcome: ToolOutcome = await spec.handler(exec_args)
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                result_payload = {
                    "ok": outcome.ok,
                    "content": outcome.content,
                    "details": outcome.details,
                    "latency_ms": latency_ms,
                    "provenance": outcome.provenance,
                }
                new_status = "SUCCEEDED" if outcome.ok else "FAILED"
                METRIC_TOOL_CALLS_TOTAL.labels(tool=tool_name, risk_level=risk_level, status="ok" if outcome.ok else "error").inc()
                undo_ref = outcome.undo_ref
            except Exception as exc:
                logger.warning("写操作异常 %s (%s)", action_id, type(exc).__name__)
                METRIC_TOOL_CALLS_TOTAL.labels(tool=tool_name, risk_level=risk_level, status="error").inc()
                rejected = isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500 and exc.response.status_code != 408
                if rejected or isinstance(exc, PermissionError):
                    new_status, undo_ref = "FAILED", None
                    result_payload = {"ok": False, "content": "请求被拒绝或参数无效。"}
                else:
                    new_status, result_payload, undo_ref = await self.reconcile_uncertain(execution_id, spec, args)
                    auto_resume = auto_resume and new_status == "SUCCEEDED"
            # Keep EXECUTING on persistence failures after the external call.
            return await self._finalize_action(action_id, new_status, result_payload, undo_ref, auto_resume=auto_resume)

    async def reject_action(self, action_id: str, reason: str = "用户拒绝执行", *, auto_resume: bool = False) -> dict[str, Any]:
        ctx = get_tenant_context()
        async with self.db.session() as sess:
            await self._lock_action_session(sess, action_id)
            scope = (
                ActionExecutionRecord.action_id == action_id,
                ActionExecutionRecord.tenant_id == ctx.tenant_id,
                ActionExecutionRecord.user_id == ctx.user_id,
            )
            changed = await sess.execute(
                update(ActionExecutionRecord)
                .where(*scope, ActionExecutionRecord.status == "PENDING_APPROVAL")
                .values(
                    status="REJECTED",
                    auto_resume=auto_resume,
                    result_json=json.dumps({"ok": False, "rejected": True, "reason": reason}, ensure_ascii=False),
                    updated_at=datetime.now(timezone.utc),
                )
            )
            rec = await sess.scalar(select(ActionExecutionRecord).where(*scope))
            if rec is None:
                raise KeyError(f"Action not found: {action_id}")
            return await self._record_decision(sess, rec, replay=changed.rowcount != 1, auto_resume=auto_resume)

    async def undo_action(self, action_id: str) -> dict[str, Any]:
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(ActionExecutionRecord).where(
                        ActionExecutionRecord.action_id == action_id,
                        ActionExecutionRecord.tenant_id == ctx.tenant_id,
                        ActionExecutionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if rec is None:
                raise KeyError(f"Action not found: {action_id}")
            if rec.status != "SUCCEEDED":
                raise ValueError(f"当前状态 {rec.status} 不支持撤销")
            if not rec.undo_ref_json:
                raise ValueError("该操作不可撤回（例如已发送的邮件无法撤回）")
            tool_name = rec.tool_name
            undo_ref = json.loads(rec.undo_ref_json)

        spec = self.tool_registry.get_spec(tool_name)
        if spec is None or spec.undo_handler is None:
            raise ValueError(f"工具 {tool_name} 未注册撤销处理器")

        undo_res = await spec.undo_handler(undo_ref)
        async with self.db.session() as sess:
            rec = await sess.get(ActionExecutionRecord, action_id)
            assert rec is not None
            rec.status = "UNDONE"
            prev = json.loads(rec.result_json or "{}")
            prev["undo"] = undo_res
            rec.result_json = json.dumps(prev, ensure_ascii=False, default=str)
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            return self._to_dict(rec)

    async def get_action(self, action_id: str) -> dict[str, Any] | None:
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(ActionExecutionRecord).where(
                        ActionExecutionRecord.action_id == action_id,
                        ActionExecutionRecord.tenant_id == ctx.tenant_id,
                        ActionExecutionRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            return self._to_dict(rec) if rec else None

    async def list_actions(
        self,
        *,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            stmt = (
                select(ActionExecutionRecord)
                .where(
                    ActionExecutionRecord.tenant_id == ctx.tenant_id,
                    ActionExecutionRecord.user_id == ctx.user_id,
                )
                .order_by(desc(ActionExecutionRecord.created_at))
                .limit(limit)
            )
            if session_id:
                stmt = stmt.where(ActionExecutionRecord.session_id == session_id)
            if status:
                stmt = stmt.where(ActionExecutionRecord.status == status)
            rows = (await sess.execute(stmt)).scalars().all()
            return [self._to_dict(r) for r in rows]

    async def _finalize_action(
        self,
        action_id: str,
        status: str,
        result_payload: dict[str, Any],
        undo_ref: dict[str, Any] | None,
        *, auto_resume: bool = False,
    ) -> dict[str, Any]:
        async with self.db.session() as sess:
            await self._lock_action_session(sess, action_id)
            rec = await sess.get(ActionExecutionRecord, action_id, with_for_update=True)
            if rec is None:
                raise KeyError(action_id)
            if rec.status != "EXECUTING" or rec.owner_instance_id != self.instance_id:
                return await self._record_decision(sess, rec, replay=True)
            rec.status = status
            rec.result_json = json.dumps(result_payload, ensure_ascii=False, default=str)
            if undo_ref is not None:
                rec.undo_ref_json = json.dumps(undo_ref, ensure_ascii=False, default=str)
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            return await self._record_decision(sess, rec, replay=False, auto_resume=auto_resume)

    async def _record_decision(
        self, sess: AsyncSession, rec: ActionExecutionRecord, *, replay: bool, auto_resume: bool = False
    ) -> dict[str, Any]:
        if not replay and rec.status not in ("EXECUTING", "PENDING_APPROVAL"):
            session = await SessionTreeStore.lock_session(sess, rec.session_id)
            if session and session.session_kind == "task" and session.task_status != "CANCELLED":
                steps = json.loads(session.plan_steps_json or "[]")
                session.plan_steps_json = json.dumps(
                    record_outcome(steps, rec.tool_name, rec.status == "SUCCEEDED", rec.action_id),
                    ensure_ascii=False,
                )
        out = self._to_dict(rec)
        out["idempotent_replay"] = replay
        out["tool_result_node"] = await SessionTreeStore.stage_approval_receipt(sess, rec)
        if auto_resume and out["tool_result_node"] is None:
            # An intervening question or branch switch can leave an older card detached.
            # Never rerun the current main-session prompt as that card's continuation.
            current = await SessionTreeStore.lock_session(sess, rec.session_id)
            if current and current.session_kind == "main":
                auto_resume = False
        out["pending_remaining"], resume_id = await stage_approval_followup(
            sess, rec, auto_resume=auto_resume and not replay,
        )
        if resume_id:
            out["resume_run_id"] = resume_id
        return out

    @staticmethod
    def _to_dict(rec: ActionExecutionRecord) -> dict[str, Any]:
        return {
            "action_id": rec.action_id,
            "session_id": rec.session_id,
            "turn_id": rec.turn_id,
            "tool_call_id": rec.tool_call_id,
            "tool_name": rec.tool_name,
            "risk_level": rec.risk_level,
            "args": json.loads(rec.args_json or "{}"),
            "preview": json.loads(rec.preview_json) if rec.preview_json else None,
            "status": rec.status,
            "result": json.loads(rec.result_json) if rec.result_json else None,
            "can_undo": bool(rec.undo_ref_json) and rec.status == "SUCCEEDED",
            "tainted": rec.tainted,
            "toxic_flow": rec.toxic_flow,
            "taint_trace": json.loads(rec.taint_trace_json) if rec.taint_trace_json else None,
            "created_at": rec.created_at.isoformat() if rec.created_at else "",
            "updated_at": rec.updated_at.isoformat() if rec.updated_at else "",
        }
