from __future__ import annotations

import errno
import json
import logging
import os
import socket
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, or_, select, true, update

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import (
    ActionExecutionRecord, RunExecutionRecord, SessionNodeRecord, SessionRecord, TurnIdempotencyRecord,
)
from aegis_pa.harness.action_lease import maintain_action_lease
from aegis_pa.harness.delivery import DeliveryOutboxManager
from aegis_pa.infra.queue_backend import failure_key
from aegis_pa.runtime.continuations import stage_approval_followup
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.task_plan import record_outcome
from aegis_pa.runtime.run_results import APPROVAL_FAILURES, close_reservation
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.tenancy import TenantContext, tenant_scope

logger = logging.getLogger(__name__)

# Safe multi-instance lease TTL: active runs/actions renew heartbeats every 2s.
# A peer instance opening the same DB will NEVER mark a live run/action interrupted!
DEFAULT_STALE_AFTER_SECONDS = 30.0
_RECEIPT_PAGE_SIZE = 256


def _pid_is_alive(pid: int) -> bool:
    """Return True if a local OS process with `pid` currently exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists, owned by another UID
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


class CrashRecoveryManager:
    """Multi-instance safe crash-recovery & outbox reconciliation engine.

    Liveness guarantee (prevents Instance B from killing live runs of Instance A on a shared DB):
    - Every active run and EXECUTING action records (owner_host, owner_pid, owner_instance_id, heartbeat_at)
      and renews heartbeat_at every 2.0s via a background async lease task.
    - Recovery triggers ONLY when:
        1. Same host + foreign PID that is PROVABLY DEAD (`_pid_is_alive(pid) is False`), OR
        2. Heartbeat lease has expired (`age > stale_after_seconds`, default 30s) and is not owned by this instance, OR
        3. Explicit `force_stale=True` admin override.
    """

    def __init__(
        self,
        *,
        db: DatabaseManager,
        tree_store: SessionTreeStore,
        tool_registry: ToolRegistry,
        instance_id: str | None = None,
        delivery_outbox: DeliveryOutboxManager | None = None,
        tenant: TenantContext | None = None,
    ) -> None:
        self._receipt_cursor: str | None = None
        self.tenant = tenant
        self.db = db
        self.tree_store = tree_store
        self.delivery_outbox = delivery_outbox
        self.tool_registry = tool_registry
        self.owner_host = socket.gethostname()
        self.instance_id = instance_id or f"{self.owner_host}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    def for_tenant(self, tenant: TenantContext) -> CrashRecoveryManager:
        return CrashRecoveryManager(
            db=self.db, tree_store=self.tree_store, tool_registry=self.tool_registry,
            instance_id=self.instance_id, delivery_outbox=self.delivery_outbox, tenant=tenant,
        )

    def _scan(self):
        if self.tenant is None:
            return self.db.admin_session()
        return self.db.session(tenant_id=self.tenant.tenant_id, user_id=self.tenant.user_id)

    def _scope(self, model: Any):
        if self.tenant is None:
            return true()
        return and_(model.tenant_id == self.tenant.tenant_id, model.user_id == self.tenant.user_id)

    def _should_recover(
        self,
        *,
        owner_host: str,
        owner_pid: int,
        owner_instance_id: str,
        heartbeat_at: datetime | None,
        stale_after_seconds: float,
        force_stale: bool,
        action: bool = False,
    ) -> tuple[bool, str]:
        if force_stale:
            return True, "forced_stale_override"

        # A cancelled HTTP request can leave an abandoned write on a still-live gateway.
        # The action heartbeat, including for this instance, is the authority for writes.
        if not action and owner_instance_id and owner_instance_id == self.instance_id:
            return False, "owned_by_self"

        now_utc = datetime.now(timezone.utc)
        hb_age: float | None = None
        if heartbeat_at is not None:
            hb_utc = heartbeat_at if heartbeat_at.tzinfo else heartbeat_at.replace(tzinfo=timezone.utc)
            hb_age = max(0.0, (now_utc - hb_utc).total_seconds())

        # Same-host PID liveness check:
        # - If sibling PID is provably dead -> instant recovery (even before 30s lease expiry!)
        # - If sibling PID is alive AND heartbeat is fresh -> DO NOT TOUCH!
        if owner_host and owner_host == self.owner_host and owner_pid > 0:
            if owner_pid != os.getpid() and not _pid_is_alive(owner_pid):
                return True, f"owner_pid_dead:{owner_pid}"
            # Owner PID is alive on this host (either same process or sibling live process)
            if hb_age is not None and hb_age <= max(1.0, stale_after_seconds):
                return False, f"owner_pid_alive_fresh_hb:{owner_pid}({hb_age:.1f}s)"
            if hb_age is None:
                return False, f"owner_pid_alive_no_hb:{owner_pid}"
            return True, f"owner_hb_expired:{hb_age:.1f}s"

        # Legacy record (no host/pid recorded) or remote host: rely strictly on heartbeat lease expiry
        if hb_age is not None:
            if stale_after_seconds > 0 and hb_age > stale_after_seconds:
                return True, f"remote_hb_expired:{hb_age:.1f}s"
            return False, f"remote_hb_fresh:{hb_age:.1f}s"
        return False, "unknown_owner_fresh"

    async def repair_missing_receipts(self, *, periodic: bool = False) -> int:
        """Backfill legacy receipts. Bound the candidate set *before* the anti-join on each tick."""
        action = ActionExecutionRecord
        receipt = SessionNodeRecord
        has_result = select(receipt.id).where(
            receipt.tenant_id == action.tenant_id,
            receipt.user_id == action.user_id,
            receipt.session_id == action.session_id,
            receipt.tool_call_id == action.tool_call_id,
            receipt.role == "tool",
            receipt.created_at >= action.created_at,
        ).exists()
        missing = select(action).where(
            self._scope(action), action.risk_level == "W2",
            action.status.in_(("SUCCEEDED", "REJECTED", "FAILED", "RECOVERABLE_FAILED", "FAILED_NEEDS_REVIEW")),
            action.tool_call_id != "",
            ~has_result,
        )
        async with self._scan() as sess:
            if periodic:
                page = select(action.action_id).where(self._scope(action)).order_by(action.action_id)
                if self._receipt_cursor is not None:
                    page = page.where(action.action_id > self._receipt_cursor)
                ids = (await sess.scalars(page.limit(_RECEIPT_PAGE_SIZE))).all()
                self._receipt_cursor = ids[-1] if len(ids) == _RECEIPT_PAGE_SIZE else None
                if not ids:
                    return 0
                missing = missing.where(action.action_id.in_(ids))
            rows = (await sess.scalars(missing)).all()
        repaired = 0
        for row in rows:
            with tenant_scope(tenant_id=row.tenant_id, user_id=row.user_id):
                async with self.db.session() as sess:
                    # Lock in the same order as approval and cancellation, including on SQLite.
                    await self.tree_store.lock_session(sess, row.session_id)
                    target = await sess.scalar(missing.where(action.action_id == row.action_id).with_for_update())
                    if target is not None and await self.tree_store.stage_approval_receipt(sess, target):
                        repaired += 1
        return repaired

    async def _claim_reconciliation(self, rec: ActionExecutionRecord) -> str | None:
        """Lease the read-only probe without holding a DB transaction across external I/O."""
        action = ActionExecutionRecord
        lease_id = f"reconcile_{uuid.uuid4().hex}"
        now = datetime.now(timezone.utc)
        async with self.db.session() as sess:
            changed = await sess.execute(update(action).where(
                action.action_id == rec.action_id,
                action.tenant_id == rec.tenant_id,
                action.user_id == rec.user_id,
                action.status == "EXECUTING",
                action.owner_instance_id == rec.owner_instance_id,
                action.heartbeat_at == rec.heartbeat_at,
                action.updated_at == rec.updated_at,
            ).values(
                owner_instance_id=lease_id, owner_host=self.owner_host, owner_pid=os.getpid(),
                heartbeat_at=now, updated_at=now,
            ))
            return lease_id if changed.rowcount == 1 else None

    async def reconcile_stuck_actions(
        self,
        *,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        force_stale: bool = False,
    ) -> list[dict[str, Any]]:
        async with self._scan() as sess:
            rows = (
                await sess.execute(
                    select(ActionExecutionRecord).where(self._scope(ActionExecutionRecord), ActionExecutionRecord.status == "EXECUTING")
                )
            ).scalars().all()

        reconciled: list[dict[str, Any]] = []
        for rec in rows:
            eligible, reason = self._should_recover(
                action=True,
                owner_host=rec.owner_host or "",
                owner_pid=int(rec.owner_pid or 0),
                owner_instance_id=rec.owner_instance_id or "",
                heartbeat_at=rec.heartbeat_at or rec.updated_at,
                stale_after_seconds=stale_after_seconds,
                force_stale=force_stale,
            )
            if not eligible:
                continue

            rec_tid = getattr(rec, "tenant_id", "default") or "default"
            rec_uid = getattr(rec, "user_id", "default") or "default"
            with tenant_scope(tenant_id=rec_tid, user_id=rec_uid):
                lease_id = await self._claim_reconciliation(rec)
                if lease_id is None:
                    continue
                spec = self.tool_registry.get_spec(rec.tool_name)
                probe: dict[str, Any] = {"state": "UNKNOWN", "reason": "no_reconcile_handler"}
                if spec is not None and spec.reconcile_handler is not None:
                    try:
                        args = json.loads(rec.args_json or "{}")
                        async with maintain_action_lease(self.db, rec.action_id, lease_id):
                            execution_id = json.loads(rec.preview_json or "{}").get("execution_fingerprint", rec.action_id)
                            probe = await spec.reconcile_handler(execution_id, args)
                    except Exception as exc:
                        probe = {"state": "UNKNOWN", "reason": f"probe_error:{exc}"}

                state = str(probe.get("state") or "UNKNOWN")
                if state == "CONFIRMED_EXECUTED":
                    new_status = "SUCCEEDED"
                    result_payload = {
                        "ok": True,
                        "content": probe.get("content") or "崩溃后对账确认已执行。",
                        "details": probe.get("details") or {"reconciled": True},
                        "reconciled": True,
                    }
                    undo_ref = probe.get("undo_ref")
                elif state == "CONFIRMED_ABSENT" and spec is not None and spec.reversible:
                    new_status = "RECOVERABLE_FAILED"
                    result_payload = {
                        "ok": False,
                        "content": "崩溃后对账确认外部未落盘，可安全重新发起。",
                        "details": {"reconciled": True, "probe": probe},
                    }
                    undo_ref = None
                else:
                    new_status = "FAILED_NEEDS_REVIEW"
                    result_payload = {
                        "ok": False,
                        "content": f"崩溃后对账状态为 {state}（不可逆操作禁止盲目重发，请人工核对外部状态）。",
                        "details": {"reconciled": True, "probe": probe},
                    }
                    undo_ref = None

                async with self.db.session() as sess:
                    locked_session = await self.tree_store.lock_session(sess, rec.session_id)
                    target = await sess.get(ActionExecutionRecord, rec.action_id, with_for_update=True)
                    if target is None or target.status != "EXECUTING" or target.owner_instance_id != lease_id:
                        continue
                    if locked_session and locked_session.session_kind == "task":
                        steps = json.loads(locked_session.plan_steps_json or "[]")
                        locked_session.plan_steps_json = json.dumps(
                            record_outcome(steps, rec.tool_name, new_status == "SUCCEEDED", rec.action_id),
                            ensure_ascii=False,
                        )
                    target.status = new_status
                    target.result_json = json.dumps(result_payload, ensure_ascii=False, default=str)
                    if undo_ref is not None:
                        target.undo_ref_json = json.dumps(undo_ref, ensure_ascii=False)
                    target.updated_at = datetime.now(timezone.utc)
                    await sess.flush()
                    receipt = await self.tree_store.stage_approval_receipt(sess, target)
                    await stage_approval_followup(
                        sess, target, auto_resume=bool(receipt and target.auto_resume and new_status == "SUCCEEDED"),
                    )

            entry = {
                "action_id": rec.action_id,
                "tenant_id": rec_tid,
                "user_id": rec_uid,
                "tool_name": rec.tool_name,
                "probe_state": state,
                "new_status": new_status,
                "has_undo_ref": undo_ref is not None,
                "recovery_reason": reason,
            }
            logger.info("Crash recovery reconciled stuck action %s -> %s (%s, %s)", rec.action_id, new_status, state, reason)
            reconciled.append(entry)

        return reconciled

    async def _repair_claims(self, stale_after_seconds: float, force_stale: bool) -> None:
        async with self._scan() as sess:
            claims = (await sess.scalars(select(TurnIdempotencyRecord).where(
                self._scope(TurnIdempotencyRecord), TurnIdempotencyRecord.status == "IN_PROGRESS",
            ))).all()
            for claim in claims:
                eligible, _ = self._should_recover(
                    owner_host=claim.owner_host, owner_pid=claim.owner_pid, owner_instance_id="",
                    heartbeat_at=claim.updated_at, stale_after_seconds=stale_after_seconds, force_stale=force_stale,
                )
                if eligible:
                    await sess.execute(update(TurnIdempotencyRecord).where(
                        TurnIdempotencyRecord.id == claim.id, TurnIdempotencyRecord.status == "IN_PROGRESS",
                        TurnIdempotencyRecord.updated_at == claim.updated_at,
                    ).values(
                        status="INTERRUPTED", response_json=json.dumps({"status": "interrupted"}),
                    ))

    async def _repair_task_receipts(self, stale_after_seconds: float, force_stale: bool) -> None:
        # A run can commit a terminal checkpoint and die before the delivery transaction.
        async with self._scan() as sess:
            # Do not open one transaction per healthy task on every periodic scan.
            tasks = (await sess.scalars(select(SessionRecord).outerjoin(
                RunExecutionRecord, RunExecutionRecord.run_id == SessionRecord.task_run_id,
            ).where(
                self._scope(SessionRecord), SessionRecord.session_kind == "task",
                or_(
                    SessionRecord.task_status.in_(("RUNNING", "QUEUED")),
                    and_(
                        SessionRecord.task_status == "WAITING_APPROVAL",
                        RunExecutionRecord.status == "FAILED",
                        RunExecutionRecord.outcome.in_(tuple(APPROVAL_FAILURES.values())),
                    ),
                ),
                or_(RunExecutionRecord.run_id.is_(None), RunExecutionRecord.status.not_in(
                    ("NEEDS_ATTENTION", "RESUME_PENDING", "DISPATCHING", "PREPARING", "QUEUED", "RUNNING", "AWAITING_SUBAGENTS"),
                )),
            ))).all()
        for task in tasks:
            with tenant_scope(tenant_id=task.tenant_id, user_id=task.user_id):
                async with self.db.session() as sess:
                    query = select(RunExecutionRecord).where(
                        RunExecutionRecord.session_id == task.id,
                        RunExecutionRecord.tenant_id == task.tenant_id,
                        RunExecutionRecord.user_id == task.user_id,
                    )
                    if task.task_run_id:
                        query = query.where(RunExecutionRecord.run_id == task.task_run_id)
                    run = await sess.scalar(query.order_by(RunExecutionRecord.started_at.desc()).limit(1))
                    if run and run.status in ("NEEDS_ATTENTION", "RESUME_PENDING", "DISPATCHING", "PREPARING", "QUEUED", "RUNNING", "AWAITING_SUBAGENTS"):
                        continue
                    if not run and not force_stale:
                        then = task.updated_at.replace(tzinfo=timezone.utc)
                        if (datetime.now(timezone.utc) - then).total_seconds() < stale_after_seconds:
                            continue
                    result = {
                        "run_id": run.run_id if run else f"lost_{task.id}",
                        "status": run.status.lower() if run else "interrupted",
                    }
                    if run and run.status == "COMPLETED" and run.head_node_id:
                        node = await sess.get(SessionNodeRecord, run.head_node_id)
                        if node and node.session_id == task.id and node.role == "assistant":
                            result["assistant_node"] = {"content": node.content}
                    elif run and run.status == "FAILED" and run.outcome in APPROVAL_FAILURES.values():
                        result["status"] = run.outcome
                    elif run and run.status == "FAILED" and run.error_text.endswith("_exceeded"):
                        result["status"] = run.error_text
                    elif run and run.status in ("AWAITING_APPROVAL", "INTERRUPTED"):
                        actions = await sess.scalars(select(ActionExecutionRecord.action_id).where(
                            ActionExecutionRecord.session_id == task.id,
                            ActionExecutionRecord.status.in_(("PENDING_APPROVAL", "EXECUTING")),
                        ))
                        pending = [{"action_id": action} for action in actions]
                        if pending:
                            result.update(status="awaiting_approval", pending_approvals=pending)
                    plan = ExecutionPlan.from_dict(json.loads(run.plan_json)) if run and run.plan_json else None
                if self.delivery_outbox and task.parent_session_id:
                    await self.delivery_outbox.finish_task(
                        self.tree_store, self.tree_store._session_dict(task), result, plan=plan,
                    )
                else:
                    await self.tree_store.update_session(task.id, task_status="FAILED", result_summary="任务中断。")

    async def repair_interrupted_runs(
        self,
        *,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        force_stale: bool = False,
    ) -> list[dict[str, Any]]:
        async with self._scan() as sess:
            runs = (
                await sess.execute(
                    select(RunExecutionRecord).where(
                        self._scope(RunExecutionRecord),
                        RunExecutionRecord.status.in_(("PREPARING", "QUEUED", "RUNNING")),
                    )
                )
            ).scalars().all()

        repaired_runs: list[dict[str, Any]] = []
        for r in runs:
            if r.status == "QUEUED" and r.queue_deadline and not force_stale:
                # A queued task belongs to the broker, not the gateway which enqueued it.
                if r.queue_deadline.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc):
                    continue
                with tenant_scope(tenant_id=r.tenant_id, user_id=r.user_id):
                    try:
                        redis = self.delivery_outbox.redis_cp if self.delivery_outbox else None
                        reason = None
                        if redis is not None and redis._client is not None:
                            reason = await redis._client.get(
                                failure_key(r.tenant_id, r.user_id, r.session_id, r.run_id)
                            )
                        result, changed = await close_reservation(
                            self.db, r.session_id, r.run_id,
                            "failed" if reason else "timed_out", error_text=reason or "",
                        )
                    except KeyError:
                        # A session removed after the scan has no recipient.
                        continue
                    if changed and self.delivery_outbox:
                        await self.delivery_outbox.redis_cp.publish_event(r.session_id, "run_done", result)
                continue
            eligible, reason = self._should_recover(
                owner_host=r.owner_host or "",
                owner_pid=int(r.pid or 0),
                owner_instance_id=r.owner_instance_id or "",
                heartbeat_at=r.heartbeat_at or r.started_at,
                stale_after_seconds=stale_after_seconds,
                force_stale=force_stale,
            )
            if not eligible:
                continue

            rec_tid = getattr(r, "tenant_id", "default") or "default"
            rec_uid = getattr(r, "user_id", "default") or "default"
            repaired_tool_ids: list[str] = []
            with tenant_scope(tenant_id=rec_tid, user_id=rec_uid):
                async with self.db.session() as sess:
                    changed = await sess.execute(update(RunExecutionRecord).where(
                        RunExecutionRecord.run_id == r.run_id, RunExecutionRecord.status == r.status,
                        RunExecutionRecord.heartbeat_at == r.heartbeat_at,
                    ).values(
                        status="INTERRUPTED", error_text=f"Process exited before run completion ({reason}).",
                        finished_at=datetime.now(timezone.utc),
                    ))
                    if not changed.rowcount:
                        continue
                try:
                    path = await self.tree_store.get_branch_path(r.session_id)
                    seen_tcs: list[tuple[str, str]] = []
                    answered_tcs: set[str] = set()
                    for node in path:
                        if node.get("role") == "assistant" and node.get("tool_calls"):
                            for tc in node["tool_calls"]:
                                seen_tcs.append((str(tc.get("id", "")), str(tc.get("name", "tool"))))
                        elif node.get("role") == "tool" and node.get("tool_call_id"):
                            answered_tcs.add(str(node["tool_call_id"]))

                    async with self.db.session(tenant_id=rec_tid, user_id=rec_uid) as sess:
                        pending_rows = (
                            await sess.execute(
                                select(ActionExecutionRecord.tool_call_id).where(
                                    ActionExecutionRecord.session_id == r.session_id,
                                    ActionExecutionRecord.tenant_id == rec_tid,
                                    ActionExecutionRecord.user_id == rec_uid,
                                    ActionExecutionRecord.risk_level == "W2",
                                )
                            )
                        ).all()
                    # W2 outcomes have their own reconciliation path. A generic interruption
                    # receipt would hide a real approval receipt from another replica.
                    approval_tc_ids = {str(row[0]) for row in pending_rows}

                    sess_meta = await self.tree_store.get_session(r.session_id)
                    head_id = sess_meta.get("active_head_id") if sess_meta else None
                    for tc_id, tc_name in seen_tcs:
                        if tc_id and tc_id not in answered_tcs and tc_id not in approval_tc_ids:
                            node = await self.tree_store.append_node(
                                session_id=r.session_id,
                                parent_id=head_id,
                                node_type="tool_result",
                                role="tool",
                                tool_call_id=tc_id,
                                tool_name=tc_name,
                                content=(
                                    f"[Crash Recovery] Process interrupted before tool '{tc_name}' finished. "
                                    "Side-effect state has been reconciled; safe to continue or retry."
                                ),
                                provenance="crash_recovery",
                                meta={"recovered_run_id": r.run_id},
                                advance_head=True,
                            )
                            head_id = node["id"]
                            repaired_tool_ids.append(tc_id)
                except Exception as exc:
                    logger.warning("Session %s dangling tool repair warning: %s", r.session_id, exc)

            repaired_runs.append(
                {
                    "run_id": r.run_id,
                    "tenant_id": rec_tid,
                    "user_id": rec_uid,
                    "session_id": r.session_id,
                    "recovery_reason": reason,
                    "repaired_dangling_tool_calls": repaired_tool_ids,
                }
            )
        await self._repair_claims(stale_after_seconds, force_stale)
        await self._repair_task_receipts(stale_after_seconds, force_stale)
        return repaired_runs

    async def run_periodic_recovery(
        self, *, stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS
    ) -> dict[str, Any]:
        return await self._recover(stale_after_seconds, force_stale=False, periodic=True)

    async def run_startup_recovery(
        self,
        *,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        force_stale: bool = False,
    ) -> dict[str, Any]:
        return await self._recover(stale_after_seconds, force_stale=force_stale, periodic=False)

    async def _recover(
        self, stale_after_seconds: float, *, force_stale: bool, periodic: bool
    ) -> dict[str, Any]:
        actions = await self.reconcile_stuck_actions(
            stale_after_seconds=stale_after_seconds, force_stale=force_stale
        )
        receipts = await self.repair_missing_receipts(periodic=periodic)
        runs = await self.repair_interrupted_runs(
            stale_after_seconds=stale_after_seconds, force_stale=force_stale
        )
        return {
            "reconciled_actions": actions,
            "repaired_runs": runs,
            "actions_count": len(actions),
            "repaired_receipts": receipts,
            "runs_count": len(runs),
        }
