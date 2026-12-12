from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import ActionExecutionRecord, RunExecutionRecord, SessionNodeRecord
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.tenancy import get_tenant_context

APPROVAL_FAILURES = {
    "FAILED_NEEDS_REVIEW": "approval_needs_review",
    "RECOVERABLE_FAILED": "approval_not_applied",
}

RESERVATIONS = ("PREPARING", "QUEUED", "DISPATCHING", "RESUME_PENDING")
PUBLIC_STATUS = {
    "QUEUED": "run_queued",
    "PREPARING": "in_progress",
    "DISPATCHING": "resume_pending",
    "TIMED_OUT": "timed_out",
}
TERMINAL = {
    "completed": "COMPLETED",
    "awaiting_approval": "AWAITING_APPROVAL",
    "cancelled": "CANCELLED",
    "deadline_exceeded": "TIMED_OUT",
    "timed_out": "TIMED_OUT",
    "interrupted": "INTERRUPTED",
}


def run_status(code: str) -> str:
    return TERMINAL.get(code, "FAILED")


async def snapshot(sess: AsyncSession, row: RunExecutionRecord) -> dict[str, Any]:
    """Reconstruct a reply from the committed run, never from another turn's current head."""
    code = row.outcome if row.outcome and run_status(row.outcome) == row.status else None
    result = {
        "status": code or PUBLIC_STATUS.get(row.status, row.status.lower()),
        "run_status": row.status,
        "run_id": row.run_id,
        "session_id": row.session_id,
        "head_node_id": row.head_node_id,
        "idempotent_replay": True,
    }
    if row.status == "COMPLETED" and row.head_node_id:
        node = await sess.get(SessionNodeRecord, row.head_node_id)
        if (
            node
            and node.session_id == row.session_id
            and node.tenant_id == row.tenant_id
            and node.user_id == row.user_id
            and node.role == "assistant"
        ):
            answer = SessionTreeStore._node_dict(node)
            result.update(
                content=answer["content"],
                assistant_node=answer,
                handoff=(answer.get("details") or {}).get("handoff"),
            )
    if row.status == "AWAITING_APPROVAL":
        actions = await sess.scalars(
            select(ActionExecutionRecord).where(
                ActionExecutionRecord.tenant_id == row.tenant_id,
                ActionExecutionRecord.user_id == row.user_id,
                ActionExecutionRecord.session_id == row.session_id,
                ActionExecutionRecord.turn_id.startswith(row.run_id + "_s", autoescape=True),
                ActionExecutionRecord.status == "PENDING_APPROVAL",
            )
        )
        result["pending_approvals"] = [
            {"action_id": a.action_id, "tool_name": a.tool_name, "status": a.status}
            for a in actions
        ]
    return result


async def read_run(db: DatabaseManager, session_id: str, run_id: str) -> dict[str, Any] | None:
    ctx = get_tenant_context()
    async with db.session() as sess:
        row = await sess.scalar(
            select(RunExecutionRecord).where(
                RunExecutionRecord.run_id == run_id,
                RunExecutionRecord.session_id == session_id,
                RunExecutionRecord.tenant_id == ctx.tenant_id,
                RunExecutionRecord.user_id == ctx.user_id,
            )
        )
        return await snapshot(sess, row) if row else None


async def close_reservation(
    db: DatabaseManager,
    session_id: str,
    run_id: str,
    code: str,
    *,
    create_missing: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Only the transaction that wins a pending -> terminal transition may publish completion."""
    ctx = get_tenant_context()
    async with db.session() as sess:
        session = await SessionTreeStore.lock_session(sess, session_id)
        if session is None:
            raise KeyError(session_id)
        row = await sess.get(RunExecutionRecord, run_id, with_for_update=True)
        if row is None:
            if not create_missing:
                raise KeyError(run_id)
            row = RunExecutionRecord(
                run_id=run_id,
                session_id=session_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                device_id=ctx.device_id,
                status="PREPARING",
            )
            sess.add(row)
        if (row.session_id, row.tenant_id, row.user_id) != (session_id, ctx.tenant_id, ctx.user_id):
            raise ValueError("Conflicting run identity")
        if row.status not in RESERVATIONS:
            return await snapshot(sess, row), False
        if session.task_status == "CANCELLED":
            code = "cancelled"
        row.status = run_status(code)
        row.outcome = code
        row.finished_at = datetime.now(UTC)
        row.resume_json = None
        row.next_dispatch_at = None
        await sess.flush()
        return {
            "run_id": run_id,
            "session_id": session_id,
            "status": code,
            "run_status": row.status,
        }, True
