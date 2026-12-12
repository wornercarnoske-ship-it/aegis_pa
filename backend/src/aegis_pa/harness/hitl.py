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

from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import ActionExecutionRecord, RunExecutionRecord, SessionRecord, TaskSuspensionRecord
from aegis_pa.harness.observability import METRIC_TOOL_CALLS_TOTAL
from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.runtime.continuations import stage_continuation
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry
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

    async def cancel_task(self, session_id: str, summary: str) -> bool:
        ctx = get_tenant_context()
        async with self.db.session() as sess:
            task = await SessionTreeStore.lock_session(sess, session_id)
            if task is None or task.session_kind != "task":
                raise KeyError(session_id)
            if task.task_status == "CANCELLED":
                return True
            if task.task_status not in ("RUNNING", "QUEUED", "NEEDS_ATTENTION", "WAITING_USER", "WAITING_AUTH", "WAITING_APPROVAL"):
                return False
            if task.task_run_id and task.task_status in ("RUNNING", "QUEUED"):
                # The terminal checkpoint can commit just before the outbox transaction.
                # In that window cancellation must not rewrite a finished run.
                current = await sess.get(RunExecutionRecord, task.task_run_id, with_for_update=True)
                if current and current.status in ("COMPLETED", "FAILED", "TIMED_OUT", "INTERRUPTED"):
                    return False
            actions = (await sess.scalars(select(ActionExecutionRecord).where(
                ActionExecutionRecord.tenant_id == ctx.tenant_id, ActionExecutionRecord.user_id == ctx.user_id,
                ActionExecutionRecord.session_id == session_id,
                ActionExecutionRecord.status.in_(("PENDING_APPROVAL", "EXECUTING")),
            ).with_for_update())).all()
            if any(action.status == "EXECUTING" for action in actions):
                return False
            for action in actions:
                action.status = "REJECTED"
                action.result_json = json.dumps({"ok": False, "rejected": True, "reason": "任务已取消"}, ensure_ascii=False)
                action.updated_at = datetime.now(timezone.utc)
                await SessionTreeStore.stage_approval_receipt(sess, action)
            await sess.execute(update(TaskSuspensionRecord).where(
                TaskSuspensionRecord.tenant_id == ctx.tenant_id, TaskSuspensionRecord.user_id == ctx.user_id,
                TaskSuspensionRecord.task_session_id == session_id, TaskSuspensionRecord.status == "SUSPENDED",
            ).values(status="CANCELLED"))
            await sess.execute(update(RunExecutionRecord).where(
                RunExecutionRecord.session_id == session_id,
                RunExecutionRecord.tenant_id == ctx.tenant_id, RunExecutionRecord.user_id == ctx.user_id,
                RunExecutionRecord.status.in_(("RESUME_PENDING", "DISPATCHING", "NEEDS_ATTENTION", "QUEUED", "PREPARING", "RUNNING")),
            ).values(status="CANCELLED", resume_json=None, next_dispatch_at=None, finished_at=datetime.now(timezone.utc)))
            task.task_status = "CANCELLED"
            task.result_summary = summary
            task.pending_question_json = None
            task.updated_at = datetime.now(timezone.utc)
            return True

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
            toxic_flow
            or (taint_state.tainted and bool(preview.get("stranger_recipient")))
            or bool(dlp_warnings)
        )

        ctx = get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            task = await SessionTreeStore.lock_session(sess, session_id)
            if task is not None and task.task_status == "CANCELLED":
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
            if edited_args is not None:
                rec.args_json = json.dumps(args, ensure_ascii=False, default=str)
            tool_name = rec.tool_name
            risk_level = rec.risk_level

        spec = self.tool_registry.get_spec(tool_name)
        if spec is None:
            await self._finalize_action(action_id, "FAILED", {"ok": False, "content": f"Unknown tool: {tool_name}"}, None)
            raise ValueError(f"Unknown tool: {tool_name}")

        # Keep action lease heartbeat fresh while external side-effect runs (protects against multi-instance false recovery)
        async def _action_heartbeat() -> None:
            while True:
                await asyncio.sleep(2.0)
                try:
                    async with self.db.session() as hs:
                        await hs.execute(
                            update(ActionExecutionRecord)
                            .where(
                                ActionExecutionRecord.action_id == action_id,
                                ActionExecutionRecord.status == "EXECUTING",
                            )
                            .values(heartbeat_at=datetime.now(timezone.utc))
                        )
                except Exception:
                    return

        hb_task = asyncio.create_task(_action_heartbeat())
        # Pass deterministic action_id to the connector (used as Google Calendar event id / Gmail dedupe key)
        exec_args = {**args, "_action_id": action_id}
        t0 = time.perf_counter()
        try:
            try:
                async with self.tool_registry.write_lock(spec):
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
                logger.exception("Approved action %s (%s) execution error: %s", action_id, tool_name, exc)
                result_payload = {"ok": False, "content": f"执行失败：{exc}", "details": {"error": str(exc)}}
                METRIC_TOOL_CALLS_TOTAL.labels(tool=tool_name, risk_level=risk_level, status="error").inc()
                new_status, undo_ref = "FAILED", None
            # Keep EXECUTING on persistence failures after the external call.
            return await self._finalize_action(action_id, new_status, result_payload, undo_ref, auto_resume=auto_resume)
        finally:
            hb_task.cancel()
            await asyncio.gather(hb_task, return_exceptions=True)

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
        out = self._to_dict(rec)
        out["idempotent_replay"] = replay
        out["tool_result_node"] = await SessionTreeStore.stage_approval_receipt(sess, rec)
        # Count inside the same serialized receipt transaction. Sibling approvals which
        # have been claimed but are still executing must also delay resumption.
        out["pending_remaining"] = await sess.scalar(
            select(func.count()).select_from(ActionExecutionRecord).where(
                ActionExecutionRecord.tenant_id == rec.tenant_id,
                ActionExecutionRecord.user_id == rec.user_id,
                ActionExecutionRecord.session_id == rec.session_id,
                ActionExecutionRecord.turn_id == rec.turn_id,
                ActionExecutionRecord.status.in_(("PENDING_APPROVAL", "EXECUTING")),
            )
        )
        if auto_resume and not replay and out["pending_remaining"] == 0:
            previous, _, step = rec.turn_id.rpartition("_s")
            out["resume_run_id"] = await stage_continuation(
                sess, session_id=rec.session_id, previous_run_id=previous if step.isdigit() else None,
            )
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
