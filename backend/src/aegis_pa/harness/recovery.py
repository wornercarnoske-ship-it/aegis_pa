from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import ActionExecutionRecord, RunExecutionRecord
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolRegistry

logger = logging.getLogger(__name__)


class CrashRecoveryManager:
    """Durable crash-recovery & outbox reconciliation engine.

    Solves two real production failure modes:
    1. Stuck `EXECUTING` W2 actions (process crashed AFTER calling external API, BEFORE DB writeback):
       Probes each tool's deterministic `reconcile_handler` (e.g. Google Calendar event_id / Gmail rfc822msgid).
       - CONFIRMED_EXECUTED -> transitions atomically to SUCCEEDED and restores undo_ref (zero duplicate side-effect).
       - CONFIRMED_ABSENT on reversible/idempotent tool -> transitions to RECOVERABLE_FAILED (safe to re-approve).
       - CONFIRMED_ABSENT / UNKNOWN on irreversible W2 (e.g. email_send) -> FAILED_NEEDS_REVIEW (never blind-resends).
    2. Interrupted in-flight runs (`run_executions.status == RUNNING` from dead process):
       Marks run INTERRUPTED, inspects active session branch for dangling unanswered tool_calls, and appends
       explicit `crash_recovery` tool_result closure nodes so the session tree is immediately resumable without API 400.
    """

    def __init__(
        self,
        *,
        db: DatabaseManager,
        tree_store: SessionTreeStore,
        tool_registry: ToolRegistry,
    ) -> None:
        self.db = db
        self.tree_store = tree_store
        self.tool_registry = tool_registry

    async def reconcile_stuck_actions(self, *, stale_after_seconds: float = 0.0) -> list[dict[str, Any]]:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(0.0, stale_after_seconds))
        async with self.db.session() as sess:
            rows = (
                await sess.execute(
                    select(ActionExecutionRecord).where(ActionExecutionRecord.status == "EXECUTING")
                )
            ).scalars().all()

        reconciled: list[dict[str, Any]] = []
        for rec in rows:
            upd = rec.updated_at
            if upd is not None:
                upd_utc = upd if upd.tzinfo else upd.replace(tzinfo=timezone.utc)
                if stale_after_seconds > 0 and upd_utc > cutoff:
                    continue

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
                # Fail-safe for irreversible W2 actions (like email_send) or unknown upstream state:
                # NEVER auto-resend blindly; surface explicitly as FAILED_NEEDS_REVIEW!
                new_status = "FAILED_NEEDS_REVIEW"
                result_payload = {
                    "ok": False,
                    "content": f"崩溃后对账状态为 {state}（不可逆操作禁止盲目重发，请人工核对外部状态）。",
                    "details": {"reconciled": True, "probe": probe},
                }
                undo_ref = None

            async with self.db.session() as sess:
                target = await sess.get(ActionExecutionRecord, rec.action_id)
                if target is not None and target.status == "EXECUTING":
                    target.status = new_status
                    target.result_json = json.dumps(result_payload, ensure_ascii=False, default=str)
                    if undo_ref is not None:
                        target.undo_ref_json = json.dumps(undo_ref, ensure_ascii=False)
                    target.updated_at = datetime.now(timezone.utc)
                    await sess.flush()

            entry = {
                "action_id": rec.action_id,
                "tool_name": rec.tool_name,
                "probe_state": state,
                "new_status": new_status,
                "has_undo_ref": undo_ref is not None,
            }
            logger.info("Crash recovery reconciled stuck action %s -> %s (%s)", rec.action_id, new_status, state)
            reconciled.append(entry)

        return reconciled

    async def repair_interrupted_runs(self, *, stale_after_seconds: float = 0.0) -> list[dict[str, Any]]:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(0.0, stale_after_seconds))
        async with self.db.session() as sess:
            runs = (
                await sess.execute(
                    select(RunExecutionRecord).where(RunExecutionRecord.status == "RUNNING")
                )
            ).scalars().all()

        repaired_runs: list[dict[str, Any]] = []
        for r in runs:
            hb = r.heartbeat_at
            if hb is not None:
                hb_utc = hb if hb.tzinfo else hb.replace(tzinfo=timezone.utc)
                if stale_after_seconds > 0 and hb_utc > cutoff:
                    continue

            repaired_tool_ids: list[str] = []
            # Check active branch of this session for dangling unanswered tool_calls (excluding pending HITL approvals)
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

                # Don't close tool calls that legitimately have PENDING_APPROVAL records waiting for user!
                async with self.db.session() as sess:
                    pending_rows = (
                        await sess.execute(
                            select(ActionExecutionRecord.tool_call_id).where(
                                ActionExecutionRecord.session_id == r.session_id,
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

            async with self.db.session() as sess:
                rec = await sess.get(RunExecutionRecord, r.run_id)
                if rec is not None and rec.status == "RUNNING":
                    rec.status = "INTERRUPTED"
                    rec.error_text = "Process exited before run completion; repaired on startup."
                    rec.finished_at = datetime.now(timezone.utc)
                    await sess.flush()

            repaired_runs.append(
                {
                    "run_id": r.run_id,
                    "session_id": r.session_id,
                    "repaired_dangling_tool_calls": repaired_tool_ids,
                }
            )
        return repaired_runs

    async def run_startup_recovery(self, *, stale_after_seconds: float = 0.0) -> dict[str, Any]:
        actions = await self.reconcile_stuck_actions(stale_after_seconds=stale_after_seconds)
        runs = await self.repair_interrupted_runs(stale_after_seconds=stale_after_seconds)
        return {
            "reconciled_actions": actions,
            "repaired_runs": runs,
            "actions_count": len(actions),
            "runs_count": len(runs),
        }
