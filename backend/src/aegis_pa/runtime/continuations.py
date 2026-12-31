from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import (
    ActionExecutionRecord,
    RunExecutionRecord,
    SessionRecord,
    SubAgentTaskRecord,
)
from aegis_pa.harness.observability import (
    METRIC_DISPATCH_ALERT,
    METRIC_DISPATCH_BACKLOG,
    METRIC_DISPATCH_FAILURES,
    METRIC_DISPATCH_OLDEST,
)
from aegis_pa.infra.worker_pool import BackpressureError
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.preflight import ExecutionPlan
from aegis_pa.runtime.run_results import APPROVAL_FAILURES
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.tenancy import TenantContext, get_tenant_context, tenant_scope

logger = logging.getLogger(__name__)
PENDING = "RESUME_PENDING"
DISPATCHING = "DISPATCHING"
ATTENTION = "NEEDS_ATTENTION"
ACTIVE = (PENDING, DISPATCHING, ATTENTION, "QUEUED")


def _owner(ctx: TenantContext):
    return (
        RunExecutionRecord.tenant_id == ctx.tenant_id,
        RunExecutionRecord.user_id == ctx.user_id,
    )


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def approval_plan(
    sess: AsyncSession, session_id: str, *, current_run_id: str | None = None,
) -> str | None:
    """Resolve the last executed turn, never an unrelated historical approval."""
    r = RunExecutionRecord
    scope = (*_owner(get_tenant_context()), r.session_id == session_id)
    if current_run_id is not None:
        pinned = await sess.scalar(select(r.plan_json).where(*scope, r.run_id == current_run_id))
        if pinned:
            return pinned
    previous = (await sess.execute(
        select(r.status, r.plan_json)
        .where(*scope, r.run_id != current_run_id, r.status.not_in((*ACTIVE, "PREPARING")))
        .order_by(r.started_at.desc(), r.run_id.desc()).limit(1)
    )).first()
    return (
        previous.plan_json
        if previous and previous.status in ("AWAITING_APPROVAL", "AWAITING_SUBAGENTS")
        else None
    )


async def stage_continuation(
    dbs: AsyncSession,
    *,
    session_id: str,
    user_message: str | None = None,
    previous_run_id: str | None = None,
    model_override: str | None = None,
    deadline_ms: int | None = None,
    inherited_queue_deadline: datetime | None = None,
    tenant: TenantContext | None = None,
    plan: ExecutionPlan | None = None,
) -> str | None:
    """Write the intent in the decision transaction. Only the model loop may claim RUNNING."""
    ctx = tenant or get_tenant_context()
    session = await dbs.scalar(
        select(SessionRecord)
        .where(
            SessionRecord.id == session_id,
            SessionRecord.tenant_id == ctx.tenant_id,
            SessionRecord.user_id == ctx.user_id,
        )
        .with_for_update()
    )
    if session is None or session.task_status == "CANCELLED":
        return None
    previous = await dbs.scalar(
        select(RunExecutionRecord).where(*_owner(ctx), RunExecutionRecord.run_id == previous_run_id)
    ) if previous_run_id else None
    if previous and previous.session_id != session_id:
        raise ValueError("Approval run belongs to another session")
    run_id = f"run_{uuid.uuid4().hex[:16]}"
    eff_qd = (
        inherited_queue_deadline
        if inherited_queue_deadline is not None
        else (Deadline.start(deadline_ms).timestamp if deadline_ms is not None else None)
    )
    eff_remaining = (
        deadline_ms
        if inherited_queue_deadline is not None and deadline_ms is not None
        else (previous.remaining_ms if previous else None)
    )
    dbs.add(
        RunExecutionRecord(
            run_id=run_id,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            device_id=ctx.device_id,
            session_id=session_id,
            status=PENDING,
            budget_id=(previous.budget_id or previous.run_id) if previous else None,
            remaining_ms=eff_remaining,
            queue_deadline=eff_qd,
            head_node_id=session.active_head_id,
            plan_json=json.dumps(plan.to_dict(), ensure_ascii=False)
            if plan
            else (previous.plan_json if previous else None),
            resume_json=json.dumps(
                {
                    "tier": ctx.tier,
                    "queue_class": "background"
                    if session.session_kind == "task"
                    else "interactive",
                    "user_message": user_message,
                    "model_override": model_override,
                    "deadline_ms": deadline_ms,
                },
                ensure_ascii=False,
            ),
        )
    )
    if session.session_kind == "task":
        session.task_status = "QUEUED"
        session.task_run_id = run_id
        session.pending_question_json = None
    return run_id


async def stage_approval_followup(
    sess: AsyncSession, action: ActionExecutionRecord, *, auto_resume: bool,
) -> tuple[int, str | None]:
    """Decide once, with the session locked and the approval receipt already persisted."""
    a = ActionExecutionRecord
    statuses = (await sess.scalars(select(a.status).where(
        a.tenant_id == action.tenant_id, a.user_id == action.user_id,
        a.session_id == action.session_id, a.turn_id == action.turn_id,
    ))).all()
    remaining = sum(status in ("PENDING_APPROVAL", "EXECUTING") for status in statuses)
    if remaining:
        return remaining, None
    previous, _, step = action.turn_id.rpartition("_s")
    # A sibling's later approval must never resume an uncertain external write.
    failure = next((code for status, code in APPROVAL_FAILURES.items() if status in statuses), None)
    if failure:
        if step.isdigit():
            r = RunExecutionRecord
            await sess.execute(update(r).where(
                r.tenant_id == action.tenant_id, r.user_id == action.user_id,
                r.session_id == action.session_id, r.run_id == previous,
                r.status.in_(("AWAITING_APPROVAL", "AWAITING_SUBAGENTS", "INTERRUPTED")),
            ).values(status="FAILED", outcome=failure, finished_at=datetime.now(UTC)))
        return 0, None
    if step.isdigit():
        has_subs = await sess.scalar(
            select(SubAgentTaskRecord.id)
            .where(
                SubAgentTaskRecord.tenant_id == action.tenant_id,
                SubAgentTaskRecord.user_id == action.user_id,
                SubAgentTaskRecord.session_id == action.session_id,
                SubAgentTaskRecord.parent_run_id == previous,
            )
            .limit(1)
        )
        if has_subs:
            from aegis_pa.runtime.subagent import converge_parent_subagents

            with tenant_scope(
                TenantContext(action.tenant_id, action.user_id, "")
            ):
                resume_id, _nodes, _timed_out = await converge_parent_subagents(
                    sess,
                    tree_store=None,
                    session_id=action.session_id,
                    parent_run_id=previous,
                    allow_resume=auto_resume,
                )
            return 0, resume_id
    if not auto_resume:
        return 0, None
    run_id = await stage_continuation(
        sess, session_id=action.session_id, previous_run_id=previous if step.isdigit() else None,
    )
    return 0, run_id


def _dispatchable(now: datetime):
    return or_(
        and_(
            RunExecutionRecord.status == PENDING,
            or_(
                RunExecutionRecord.next_dispatch_at.is_(None),
                RunExecutionRecord.next_dispatch_at <= now,
            ),
        ),
        and_(
            RunExecutionRecord.status == DISPATCHING,
            RunExecutionRecord.heartbeat_at < now - timedelta(seconds=30),
        ),
    )


class ContinuationDispatcher:
    """Lease durable continuation requests across gateways and reuse their run IDs on retry."""

    def __init__(
        self,
        db: DatabaseManager,
        dispatch: Callable[..., Awaitable[dict[str, Any]]],
        settings: Settings,
    ) -> None:
        self.db = db
        self.dispatch = dispatch
        self.settings = settings
        self._alerting = False

    async def reserve_turn(
        self, session_id: str, deadline: Deadline, *, resume: bool = False,
    ) -> str:
        ctx = get_tenant_context()
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        async with self.db.session() as sess:
            session = await SessionTreeStore.lock_session(sess, session_id)
            if session is None:
                raise KeyError(session_id)
            if session.task_status == "CANCELLED":
                raise ValueError("任务已取消")
            sess.add(
                RunExecutionRecord(
                    run_id=run_id,
                    session_id=session_id,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    device_id=ctx.device_id,
                    status="QUEUED",
                    plan_json=await approval_plan(sess, session_id) if resume else None,
                    dispatch_attempts=1,
                    queue_deadline=deadline.timestamp,
                )
            )
        return run_id

    async def _acquire(
        self,
        run_id: str,
        manual_attempt: int | None,
    ) -> RunExecutionRecord | None:
        ctx, now = get_tenant_context(), datetime.now(UTC)
        r = RunExecutionRecord
        scope = (*_owner(ctx), r.run_id == run_id)
        async with self.db.session() as sess:
            sid = select(r.session_id).where(*scope).scalar_subquery()
            session = await SessionTreeStore.lock_session(sess, sid)
            if not session:
                raise KeyError(run_id)
            can_claim = _dispatchable(now)
            if manual_attempt is not None:
                can_claim = and_(
                    r.status.in_((ATTENTION, PENDING)), r.dispatch_attempts == manual_attempt
                )
            elif session.task_status == "CANCELLED":
                return None
            # Manual retry authorizes one additional attempt. Expired leases also count.
            if manual_attempt is None:
                expired = await sess.execute(
                    update(r)
                    .where(
                        *scope,
                        can_claim,
                        r.dispatch_attempts >= self.settings.dispatch_max_attempts,
                    )
                    .values(
                        status=ATTENTION,
                        dispatch_error="lease_expired",
                        next_dispatch_at=None,
                        dispatch_failures=r.dispatch_failures + 1,
                        owner_instance_id="",
                    )
                )
                if expired.rowcount:
                    if session.task_run_id == run_id:
                        session.task_status = ATTENTION
                    return None
            row = await sess.scalar(
                update(r)
                .where(*scope, can_claim)
                .values(
                    status=DISPATCHING,
                    dispatch_attempts=r.dispatch_attempts + 1,
                    next_dispatch_at=None,
                    heartbeat_at=now,
                    owner_instance_id=uuid.uuid4().hex,
                )
                .returning(r)
            )
            if manual_attempt is not None and (row is None or session.task_status == "CANCELLED"):
                raise ValueError("任务状态已变化，请刷新队列")
            if row and session.task_run_id == run_id:
                session.task_status = "QUEUED"
            return row

    async def _defer(self, row: RunExecutionRecord, exc: Exception, lease: tuple) -> dict[str, Any]:
        # Never expose raw connector errors or arguments via the queue inspection API.
        reason = "queue_full" if isinstance(exc, BackpressureError) else "dispatch_error"
        now = datetime.now(UTC)
        blocked = row.dispatch_attempts >= self.settings.dispatch_max_attempts
        delay = min(
            300, self.settings.dispatch_backoff_seconds * 2 ** min(16, row.dispatch_attempts - 1)
        )
        async with self.db.session() as sess:
            session = await SessionTreeStore.lock_session(sess, row.session_id)
            changed = await sess.execute(
                update(RunExecutionRecord)
                .where(*lease)
                .values(
                    status=ATTENTION if blocked else PENDING,
                    heartbeat_at=now,
                    owner_instance_id="",
                    dispatch_error=reason,
                    dispatch_failures=RunExecutionRecord.dispatch_failures + 1,
                    next_dispatch_at=None if blocked else now + timedelta(seconds=delay),
                )
            )
            if not changed.rowcount:
                # A worker may have committed an execution checkpoint since enqueue.
                raise exc
            if blocked and session and session.task_run_id == row.run_id:
                session.task_status = ATTENTION
        METRIC_DISPATCH_FAILURES.labels(reason=reason).inc()
        logger.warning(
            "Dispatch %s attempt %s: %s (manual=%s)",
            row.run_id,
            row.dispatch_attempts,
            reason,
            blocked,
        )
        return {
            "run_id": row.run_id,
            "session_id": row.session_id,
            "status": "needs_attention" if blocked else "resume_pending",
        }

    async def deliver(self, run_id: str, *, manual_attempt: int | None = None) -> dict[str, Any]:
        ctx = get_tenant_context()
        row = await self._acquire(run_id, manual_attempt)
        scope = (*_owner(ctx), RunExecutionRecord.run_id == run_id)
        if row is None:
            async with self.db.session() as sess:
                status = await sess.scalar(select(RunExecutionRecord.status).where(*scope))
            if not status:
                raise KeyError(run_id)
            return {"run_id": run_id, "status": status.lower(), "idempotent_replay": True}
        lease = (
            *scope,
            RunExecutionRecord.status == DISPATCHING,
            RunExecutionRecord.owner_instance_id == row.owner_instance_id,
        )
        try:
            payload = json.loads(row.resume_json)
            tier = payload.pop("tier")
            limit = payload.get("deadline_ms")
            deadline = (
                Deadline.restore(_utc(row.queue_deadline).timestamp(), limit)
                if row.queue_deadline
                else Deadline.start(
                    limit if limit is not None else self.settings.harness_default_deadline_ms
                )
            )
            with tenant_scope(TenantContext(ctx.tenant_id, ctx.user_id, row.device_id, tier)):
                result = await self.dispatch(
                    session_id=row.session_id,
                    run_id=run_id,
                    deadline=deadline,
                    plan=ExecutionPlan.from_dict(json.loads(row.plan_json))
                    if row.plan_json
                    else None,
                    **payload,
                )
        except Exception as exc:
            return await self._defer(row, exc, lease)

        if result["status"] == "run_queued":
            # The worker can claim this ID between XADD and this update.
            async with self.db.session() as sess:
                await sess.execute(
                    update(RunExecutionRecord)
                    .where(*lease)
                    .values(
                        status="QUEUED",
                        queue_deadline=deadline.timestamp,
                        owner_instance_id="",
                        resume_json=None,
                    )
                )
        return result

    async def retry_pending(self, limit: int = 32) -> int:
        async with self.db.admin_session() as sess:
            rows = (
                await sess.scalars(
                    select(RunExecutionRecord)
                    .where(
                        _dispatchable(datetime.now(UTC)),
                    )
                    .order_by(RunExecutionRecord.heartbeat_at)
                    .limit(limit)
                )
            ).all()
        consumed = 0
        for row in rows:
            try:
                with tenant_scope(TenantContext(row.tenant_id, row.user_id, row.device_id)):
                    result = await self.deliver(row.run_id)
                if not result.get("idempotent_replay") and result["status"] not in (
                    "resume_pending",
                    "needs_attention",
                ):
                    consumed += 1
            except Exception:
                logger.exception("Cannot dispatch continuation %s", row.run_id)
        return consumed

    async def stop(self, run_id: str, expected: int) -> dict[str, Any]:
        """Withdraw an unsent continuation only. Never reverse the approved action."""
        ctx = get_tenant_context()
        r = RunExecutionRecord
        scope = (*_owner(ctx), r.run_id == run_id)
        async with self.db.session() as sess:
            sid = select(r.session_id).where(*scope).scalar_subquery()
            session = await SessionTreeStore.lock_session(sess, sid)
            if session is None:
                raise KeyError(run_id)
            changed = await sess.execute(
                update(r)
                .where(
                    *scope,
                    r.status.in_((ATTENTION, PENDING)),
                    r.dispatch_attempts == expected,
                )
                .values(
                    status="CANCELLED",
                    resume_json=None,
                    next_dispatch_at=None,
                    finished_at=datetime.now(UTC),
                )
            )
            if not changed.rowcount:
                raise ValueError("任务状态已变化，请刷新队列")
            if session.task_run_id == run_id:
                session.task_status = "CANCELLED"
                session.result_summary = "已停止续跑。已完成的操作仍然有效。"
            return {"run_id": run_id, "session_id": session.id, "status": "cancelled"}

    async def observe_backlog(self) -> None:
        """Process-level gauges contain no user identifiers or message data."""
        r = RunExecutionRecord
        async with self.db.admin_session() as sess:
            rows = (
                await sess.execute(
                    select(r.status, func.count(), func.min(r.started_at))
                    .where(r.status.in_(ACTIVE))
                    .group_by(r.status)
                )
            ).all()
            saturated = await sess.scalar(
                select(func.count())
                .select_from(r)
                .where(r.status.in_(ACTIVE))
                .group_by(r.tenant_id, r.user_id)
                .having(func.count() >= self.settings.dispatch_warn_count)
                .limit(1)
            )
        counts = {status: count for status, count, _ in rows}
        for status in ACTIVE:
            METRIC_DISPATCH_BACKLOG.labels(status=status).set(counts.get(status, 0))
        now = datetime.now(UTC)
        age = max([0.0] + [(now - _utc(oldest)).total_seconds() for _, _, oldest in rows])
        alert = bool(
            saturated or counts.get(ATTENTION) or age >= self.settings.dispatch_warn_seconds
        )
        METRIC_DISPATCH_OLDEST.set(age)
        METRIC_DISPATCH_ALERT.set(int(alert))
        if alert != self._alerting:
            logger.log(
                logging.WARNING if alert else logging.INFO,
                "Dispatch alert %s: waiting=%s, manual=%s, oldest=%.1fs",
                "started" if alert else "cleared",
                sum(counts.values()),
                counts.get(ATTENTION, 0),
                age,
            )
            self._alerting = alert

    async def snapshot(self, limit: int = 50) -> dict[str, Any]:
        ctx, now = get_tenant_context(), datetime.now(UTC)
        r = RunExecutionRecord
        filters = (*_owner(ctx), r.status.in_(ACTIVE))
        async with self.db.session() as sess:
            count, oldest, attention, retrying = (
                await sess.execute(
                    select(
                        func.count(),
                        func.min(r.started_at),
                        func.sum(case((r.status == ATTENTION, 1), else_=0)),
                        func.sum(case((r.status == PENDING, 1), else_=0)),
                    ).where(*filters)
                )
            ).one()
            retries = await sess.scalar(
                select(func.sum(r.dispatch_attempts - 1)).where(
                    *_owner(ctx),
                    r.started_at >= now - timedelta(hours=24),
                    r.dispatch_attempts > 1,
                )
            )
            rows = (
                await sess.execute(
                    select(
                        r.run_id,
                        r.session_id,
                        r.status,
                        r.started_at,
                        r.next_dispatch_at,
                        r.dispatch_attempts,
                        r.dispatch_failures,
                        r.dispatch_error,
                        SessionRecord.title,
                    )
                    .join(SessionRecord, SessionRecord.id == r.session_id)
                    .where(
                        *filters,
                        SessionRecord.tenant_id == ctx.tenant_id,
                        SessionRecord.user_id == ctx.user_id,
                    )
                    .order_by(
                        case((r.status == ATTENTION, 0), (r.status == PENDING, 1), else_=2),
                        r.started_at,
                        r.run_id,
                    )
                    .limit(limit)
                )
            ).all()
        age = max(0, (now - _utc(oldest)).total_seconds()) if oldest else 0
        return {
            "count": count,
            "oldest_seconds": int(age),
            "attention": attention or 0,
            "retrying": retrying or 0,
            "retries_24h": retries or 0,
            "alert": bool(
                attention
                or age >= self.settings.dispatch_warn_seconds
                or count >= self.settings.dispatch_warn_count
            ),
            "warn_seconds": self.settings.dispatch_warn_seconds,
            "warn_count": self.settings.dispatch_warn_count,
            "max_attempts": self.settings.dispatch_max_attempts,
            "items": [
                {
                    "run_id": row.run_id,
                    "session_id": row.session_id,
                    "title": row.title,
                    "status": row.status,
                    "attempts": row.dispatch_attempts,
                    "failures": row.dispatch_failures,
                    "last_error": row.dispatch_error,
                    "wait_seconds": max(0, int((now - _utc(row.started_at)).total_seconds())),
                    "next_retry_at": _utc(row.next_dispatch_at).isoformat()
                    if row.next_dispatch_at
                    else None,
                }
                for row in rows
            ],
        }
