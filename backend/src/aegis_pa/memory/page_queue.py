from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import and_, case, or_, select, update

from aegis_pa.db.memory import PageAttempt, PageJob, now
from aegis_pa.memory.vector_sync import page_ready

EVENTS = "events"
MAX_ATTEMPTS = 4


def _paused(target, stamp):
    return (
        select(PageAttempt.id)
        .where(
            PageAttempt.job_id == PageJob.id,
            PageAttempt.target == target,
            or_(PageAttempt.available_at > stamp, PageAttempt.attempts >= MAX_ATTEMPTS),
        )
        .exists()
    )


async def _attempt(db, job, target):
    attempt = await db.scalar(
        select(PageAttempt).where(PageAttempt.job_id == job.id, PageAttempt.target == target)
    )
    if attempt is None:
        attempt = PageAttempt(
            id=uuid.uuid4().hex,
            tenant_id=job.tenant_id,
            user_id=job.user_id,
            job_id=job.id,
            source_id=job.source_id,
            target=target,
            attempts=0,
        )
        db.add(attempt)
    return attempt


async def claim_page(db, backend, target, lease, *, admin, postgres):
    # Serialize writes to the same page. PageJob owns the active lease and
    # projects the most recent vector attempt for existing clients.
    stamp = now()
    scope = () if admin else PageJob.scope()
    same = PageJob.vector_target.is_not_distinct_from(target)
    unlocked = or_(PageJob.claim == "", PageJob.available_at <= stamp)
    vector_due = and_(
        PageJob.vector_state != "skipped",
        ~page_ready(backend, target),
        or_(
            and_(
                same,
                PageJob.vector_state == "queued",
                PageJob.attempts < MAX_ATTEMPTS,
                PageJob.available_at <= stamp,
            ),
            and_(or_(~same, PageJob.vector_state == "ready"), ~_paused(target, stamp)),
        ),
    )
    event_due = and_(PageJob.event_state == "queued", ~_paused(EVENTS, stamp))
    exhausted_events = select(PageAttempt.job_id).where(
        PageAttempt.target == EVENTS,
        PageAttempt.attempts >= MAX_ATTEMPTS,
    )
    vector_exhausted = and_(PageJob.vector_state == "queued", PageJob.attempts >= MAX_ATTEMPTS)
    event_exhausted = and_(PageJob.event_state == "queued", PageJob.id.in_(exhausted_events))
    await db.execute(
        update(PageJob)
        .where(
            *scope,
            PageJob.available_at <= stamp,
            or_(vector_exhausted, event_exhausted),
        )
        .values(
            claim="",
            error="attempts_exhausted",
            vector_state=case((vector_exhausted, "failed"), else_=PageJob.vector_state),
            event_state=case((event_exhausted, "failed"), else_=PageJob.event_state),
        )
        .execution_options(synchronize_session=False)
    )
    stmt = (
        select(PageJob, vector_due, event_due)
        .where(
            *scope,
            unlocked,
            or_(vector_due, event_due),
        )
        .order_by(PageJob.available_at, PageJob.id)
        .limit(1)
    )
    if postgres:
        stmt = stmt.with_for_update(skip_locked=True)
    record = (await db.execute(stmt)).first()
    if not record:
        return None
    job, index, extract = record
    until = stamp + timedelta(seconds=150)
    if index:
        # Adopt legacy state when another target first takes over an old page.
        if job.vector_target and job.vector_target != target and job.vector_state != "ready":
            old = await _attempt(db, job, job.vector_target)
            old.attempts, old.available_at, old.error = job.attempts, job.available_at, job.error
        current = await _attempt(db, job, target)
        if job.vector_target == target and job.vector_state == "queued":
            current.attempts = job.attempts
        current.attempts += 1
        current.available_at = until
        job.attempts = current.attempts
        job.vector_target = target
        job.vector_state = "queued"
    if extract:
        event = await _attempt(db, job, EVENTS)
        event.attempts += 1
        event.available_at = until
    job.claim = lease
    job.available_at = until
    return job, index, extract


async def finish_page(db, job, lease, index, extract, error):
    current = await db.scalar(
        select(PageJob)
        .where(*PageJob.scope(), PageJob.id == job.id, PageJob.claim == lease)
        .with_for_update()
    )
    if current is None:
        return
    current.claim = ""
    current.error = error
    stamp = now()
    current.available_at = stamp
    for target, field, attempted in (
        (job.vector_target, "vector_state", index),
        (EVENTS, "event_state", extract),
    ):
        if not target:
            continue
        attempt = await db.scalar(
            select(PageAttempt).where(
                *PageAttempt.scope(), PageAttempt.job_id == job.id, PageAttempt.target == target
            )
        )
        if attempt is None:
            continue
        if getattr(current, field) == "ready":
            await db.delete(attempt)
            continue
        if attempted:
            attempt.error = error
            attempt.available_at = stamp + timedelta(seconds=5**attempt.attempts)
            if attempt.attempts >= MAX_ATTEMPTS:
                setattr(current, field, "failed")
        if field == "vector_state":
            current.available_at = attempt.available_at
