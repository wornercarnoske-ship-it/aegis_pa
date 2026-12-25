from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import case, func, select

from aegis_pa.db.memory import Event, Segment, Source, now, owner, utc
from aegis_pa.memory.common import Conflict, check_evidence, clean, ident, owned, row
from aegis_pa.memory.contracts import Item, ItemQuery
from aegis_pa.memory.markdown_memory import time_weight

STATE_KINDS = ("decision", "commitment", "completed", "cancelled", "disputed")


def event_view(e: Event):
    return row(
        e,
        "item_key",
        "project",
        "kind",
        "actor",
        "value",
        "reason",
        "evidence_id",
        "verified",
        "occurred_at",
        "valid_from",
        "due_at",
        "created_at",
    )


def current_event_ids(as_of: datetime, known_at: datetime | None = None):
    # Temporal projection works for backfills and future changes, with no second mutable status table.
    stamp = utc(as_of)
    predicates = [
        *Event.scope(),
        Event.verified.is_(True),
        Event.valid_from <= stamp,
        Event.occurred_at <= stamp,
        Event.kind.in_(STATE_KINDS),
    ]
    if known_at:
        predicates.append(Event.created_at <= utc(known_at))
    ranked = (
        select(
            Event.id,
            func.row_number()
            .over(
                partition_by=(Event.project, Event.item_key),
                order_by=(
                    Event.valid_from.desc(),
                    Event.occurred_at.desc(),
                    Event.created_at.desc(),
                    Event.id.desc(),
                ),
            )
            .label("rn"),
        )
        .where(*predicates)
        .subquery()
    )
    return select(ranked.c.id).where(ranked.c.rn == 1)


class Items:
    def __init__(self, db):
        self.db = db

    async def write(self, p: Item, *, candidate=False):
        async with self.db.session() as db:
            await check_evidence(db, p.evidence_id)
            t = utc(p.occurred_at or now())
            e = Event(
                id=ident(),
                **owner(),
                kind=p.kind,
                item_key=clean(p.item_key),
                project=clean(p.project),
                value=clean(p.value),
                actor=clean(p.actor),
                reason=clean(p.reason),
                verified=not candidate,
                occurred_at=t,
                valid_from=utc(p.valid_from or t),
                due_at=utc(p.due_at) if p.due_at else None,
                evidence_id=p.evidence_id,
            )
            db.add(e)
            await db.flush()
            return event_view(e)

    async def confirm(self, key, *, item_key=None, actor=None):
        async with self.db.session() as db:
            e = await owned(db, Event, key, lock=True)
            if e.verified:
                return event_view(e)
            await check_evidence(db, e.evidence_id)
            if item_key:
                e.item_key = clean(item_key)
            if actor:
                e.actor = clean(actor)
            e.verified = True
            e.created_at = now()
            return event_view(e)

    async def dismiss(self, key):
        async with self.db.session() as db:
            e = await owned(db, Event, key, lock=True)
            if e.verified:
                raise Conflict("已确认事项请追加更正或取消记录")
            await db.delete(e)

    async def query(self, q: ItemQuery):
        t = utc(q.as_of or now())
        stmt = select(Event).where(*Event.scope())
        if q.mode == "candidates":
            stmt = stmt.where(Event.verified.is_(False))
        elif q.mode in ("history", "risks"):
            stmt = stmt.where(Event.verified.is_(True), Event.occurred_at <= t)
            if q.known_at:
                stmt = stmt.where(Event.created_at <= utc(q.known_at))
            if q.mode == "risks":
                stmt = stmt.where(Event.kind == "risk")
        else:
            stmt = stmt.where(Event.id.in_(current_event_ids(t, q.known_at)))
            if q.mode != "all":
                stmt = stmt.where(
                    Event.kind
                    == {"decisions": "decision", "open": "commitment"}.get(q.mode, q.mode)
                )
        if q.start:
            stmt = stmt.where(Event.occurred_at >= utc(q.start))
        if q.end:
            stmt = stmt.where(Event.occurred_at < utc(q.end))
        if q.project:
            stmt = stmt.where(Event.project == q.project)
        if q.category:
            stmt = (
                stmt.join(Segment, Segment.id == Event.evidence_id)
                .join(Source, Source.id == Segment.source_id)
                .where(
                    *Segment.scope(),
                    *Source.scope(),
                    Source.category == q.category,
                    Source.status != "revoked",
                )
            )
        if q.item_key:
            stmt = stmt.where(Event.item_key == q.item_key)
        if q.mine:
            stmt = stmt.where(Event.actor == "self")
        if q.due_before:
            stmt = stmt.where(Event.due_at < utc(q.due_before))
        async with self.db.session() as db:
            count = await db.scalar(select(func.count()).select_from(stmt.subquery()))
            if q.mode == "open":
                stmt = stmt.order_by(case((Event.due_at <= t + timedelta(hours=72), 0), else_=1))
            rows = (
                await db.scalars(
                    stmt.order_by(
                        Event.occurred_at.desc(), Event.created_at.desc(), Event.id.desc()
                    )
                    .offset(q.offset)
                    .limit(q.limit)
                )
            ).all()
        return {
            "total": count,
            "items": [
                {
                    **event_view(e),
                    "time_decay": time_weight(e.kind, e.created_at, now=t, due_at=e.due_at),
                }
                if q.mode == "open"
                else event_view(e)
                for e in rows
            ],
            "next_offset": q.offset + len(rows) if q.offset + len(rows) < count else None,
        }
