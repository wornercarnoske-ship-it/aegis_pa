from __future__ import annotations

import errno
import json
import logging
import os
import socket
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import ActionExecutionRecord, RunExecutionRecord
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.tenancy import tenant_scope

logger = logging.getLogger(__name__)

# Safe multi-instance lease TTL: active runs/actions renew heartbeats every 2s.
# A peer instance opening the same DB will NEVER mark a live run/action interrupted!
DEFAULT_STALE_AFTER_SECONDS = 30.0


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
    ) -> None:
        self.db = db
        self.tree_store = tree_store
        self.tool_registry = tool_registry
        self.owner_host = socket.gethostname()
        self.instance_id = instance_id or f"{self.owner_host}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    def _should_recover(
        self,
        *,
        owner_host: str,
        owner_pid: int,
        owner_instance_id: str,
        heartbeat_at: datetime | None,
        stale_after_seconds: float,
        force_stale: bool,
    ) -> tuple[bool, str]:
        if force_stale:
            return True, "forced_stale_override"

        # Never touch records actively owned by this exact harness instance
        if owner_instance_id and owner_instance_id == self.instance_id:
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

    async def _ensure_reconciled_tool_result_node(
        self,
        *,
        session_id: str,
        tool_call_id: str,
        tool_name: str,
        action_id: str,
        content: str,
        details: dict[str, Any],
        tainted: bool,
    ) -> bool:
        """Idempotently append a tool_result node if tool_call_id is still unanswered on the active branch."""
        if not tool_call_id:
            return False
        try:
            path = await self.tree_store.get_branch_path(session_id)
            if any(n.get("role") == "tool" and n.get("tool_call_id") == tool_call_id for n in path):
                return False
            if not any(
                n.get("role") == "assistant"
                and any(str(tc.get("id", "")) == tool_call_id for tc in (n.get("tool_calls") or []))
                for n in path
            ):
                return False
            sess_meta = await self.tree_store.get_session(session_id)
            if not sess_meta:
                return False
            await self.tree_store.append_node(
                session_id=session_id,
                parent_id=sess_meta.get("active_head_id"),
                node_type="tool_result",
                role="tool",
                content=content,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                details=details,
                provenance="crash_recovery",
                tainted=tainted,
                meta={"action_id": action_id, "reconciled": True},
                advance_head=True,
            )
            return True
        except Exception as exc:
            logger.debug("Reconciled tool_result writeback skipped for %s: %s", action_id, exc)
            return False

    async def reconcile_stuck_actions(
        self,
        *,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        force_stale: bool = False,
    ) -> list[dict[str, Any]]:
        async with self.db.admin_session() as sess:
            rows = (
                await sess.execute(
                    select(ActionExecutionRecord).where(ActionExecutionRecord.status == "EXECUTING")
                )
            ).scalars().all()

        reconciled: list[dict[str, Any]] = []
        for rec in rows:
            eligible, reason = self._should_recover(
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
                args = json.loads(rec.args_json or "{}")
                spec = self.tool_registry.get_spec(rec.tool_name)
                probe: dict[str, Any] = {"state": "UNKNOWN", "reason": "no_reconcile_handler"}
                if spec is not None and spec.reconcile_handler is not None:
                    try:
                        probe = await spec.reconcile_handler(rec.action_id, args)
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

                async with self.db.session(tenant_id=rec_tid, user_id=rec_uid) as sess:
                    target = await sess.get(ActionExecutionRecord, rec.action_id)
                    if target is not None and target.status == "EXECUTING":
                        target.status = new_status
                        target.result_json = json.dumps(result_payload, ensure_ascii=False, default=str)
                        if undo_ref is not None:
                            target.undo_ref_json = json.dumps(undo_ref, ensure_ascii=False)
                        target.updated_at = datetime.now(timezone.utc)
                        await sess.flush()

                await self._ensure_reconciled_tool_result_node(
                    session_id=rec.session_id,
                    tool_call_id=rec.tool_call_id or "",
                    tool_name=rec.tool_name,
                    action_id=rec.action_id,
                    content=str(result_payload["content"]),
                    details=result_payload.get("details") or {},
                    tainted=bool(rec.tainted),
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

    async def repair_interrupted_runs(
        self,
        *,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        force_stale: bool = False,
    ) -> list[dict[str, Any]]:
        async with self.db.admin_session() as sess:
            runs = (
                await sess.execute(
                    select(RunExecutionRecord).where(RunExecutionRecord.status == "RUNNING")
                )
            ).scalars().all()

        repaired_runs: list[dict[str, Any]] = []
        for r in runs:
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
                                    ActionExecutionRecord.status == "PENDING_APPROVAL",
                                )
                            )
                        ).all()
                    pending_tc_ids = {str(row[0]) for row in pending_rows}

                    sess_meta = await self.tree_store.get_session(r.session_id)
                    head_id = sess_meta.get("active_head_id") if sess_meta else None
                    for tc_id, tc_name in seen_tcs:
                        if tc_id and tc_id not in answered_tcs and tc_id not in pending_tc_ids:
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

                async with self.db.session(tenant_id=rec_tid, user_id=rec_uid) as sess:
                    rec = await sess.get(RunExecutionRecord, r.run_id)
                    if rec is not None and rec.status == "RUNNING":
                        rec.status = "INTERRUPTED"
                        rec.error_text = f"Process exited before run completion ({reason}); repaired on startup."
                        rec.finished_at = datetime.now(timezone.utc)
                        await sess.flush()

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
        return repaired_runs

    async def run_startup_recovery(
        self,
        *,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        force_stale: bool = False,
    ) -> dict[str, Any]:
        actions = await self.reconcile_stuck_actions(
            stale_after_seconds=stale_after_seconds, force_stale=force_stale
        )
        runs = await self.repair_interrupted_runs(
            stale_after_seconds=stale_after_seconds, force_stale=force_stale
        )
        return {
            "reconciled_actions": actions,
            "repaired_runs": runs,
            "actions_count": len(actions),
            "runs_count": len(runs),
        }
