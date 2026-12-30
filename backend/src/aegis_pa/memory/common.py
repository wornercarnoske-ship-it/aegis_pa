from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime

from sqlalchemy import func, or_, select, update

from aegis_pa.db.memory import Profile, Segment, Source, owner, utc
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.harness.safety import scrub_pii_for_memory
from aegis_pa.memory.contracts import Filter
from aegis_pa.text_terms import terms as terms


class Conflict(Exception):
    pass


def ident(*parts: object) -> str:
    if not parts:
        return uuid.uuid4().hex
    return hashlib.sha256(
        json.dumps([owner(), *parts], sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def clean(value: str) -> str:
    return scrub_pii_for_memory(value)[0]


def budget(text: str, size: int) -> str:
    # Conservative UTF-8 fallback for unknown model tokenizers.
    return text.encode()[:size].decode(errors="ignore")


def unshadowed_memory():
    """默认画像一旦由版本表接管，旧 L1 不能在隔离、过期或撤回后补位。"""
    m = MemoryItemRecord
    controlled = (
        select(Profile.id)
        .where(
            Profile.tenant_id == m.tenant_id,
            Profile.user_id == m.user_id,
            Profile.context == "default",
            Profile.fact_key == func.coalesce(func.nullif(m.fact_key, ""), m.id),
            or_(
                Profile.status.in_(("active", "superseded", "blocked", "forgotten")),
                Profile.origin == "review",
            ),
        )
        .correlate(m)
        .exists()
    )
    return or_(m.layer != "L1_PROFILE", ~controlled)


def source_filters(f: Filter):
    conditions = [*Source.scope(), Source.status != "revoked"]
    if f.start:
        conditions.append(Source.started_at >= utc(f.start))
    if f.end:
        conditions.append(Source.started_at < utc(f.end))
    if f.category:
        conditions.append(Source.category == f.category)
    if f.project:
        conditions.append(Source.project == f.project)
    return conditions


def row(record, *fields: str) -> dict:
    def value(v):
        return utc(v).isoformat() if isinstance(v, datetime) else v

    return {k: value(getattr(record, k)) for k in ("id", *fields)}


async def owned(db, model, key: str, lock: bool = False):
    stmt = select(model).where(*model.scope(), model.id == key)
    if lock:
        if db.bind.dialect.name == "sqlite":
            await db.execute(
                update(model).where(*model.scope(), model.id == key).values(id=model.id)
            )
        stmt = stmt.with_for_update()
    result = await db.scalar(stmt)
    if not result:
        raise KeyError("Record unavailable")
    return result


async def check_evidence(db, evidence_id: str | None):
    if not evidence_id:
        return
    source_id = await db.scalar(
        select(Segment.source_id).where(*Segment.scope(), Segment.id == evidence_id)
    )
    if not source_id:
        raise KeyError("Missing evidence")
    source = await owned(db, Source, source_id, lock=True)
    if source.status == "revoked" or not await db.scalar(
        select(Segment.id).where(
            *Segment.scope(), Segment.id == evidence_id, Segment.revision == source.revision
        )
    ):
        raise KeyError("Stale evidence")


def parse_object(text: str):
    obj = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    if not isinstance(obj, dict):
        raise ValueError("Invalid model result")
    return obj
