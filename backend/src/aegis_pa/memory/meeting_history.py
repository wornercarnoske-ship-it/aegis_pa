"""Owner-scoped, read-only meeting records. Local imports and remote MF never mix."""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urlsplit

import httpx
from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import func, or_, select

from aegis_pa.db.memory import Event, Segment, Source, utc
from aegis_pa.memory.common import clean, row
from aegis_pa.runtime.deadline import DeadlineClient
from aegis_pa.tenancy import get_tenant_context


class MeetingUnavailable(Exception):
    pass


class CatalogEntry(BaseModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_:@-][a-zA-Z0-9_:@.-]{0,127}$")
    title: str
    started_at: AwareDatetime
    ended_at: AwareDatetime | None = None
    summary: str = ""
    status: str
    revision: int = Field(ge=1)


class Catalog(BaseModel):
    items: list[CatalogEntry]
    total: int = Field(ge=0)


class Line(BaseModel):
    id: str
    speaker: str
    text: str
    start_ms: int
    end_ms: int


class Meeting(CatalogEntry):
    lines: list[Line]
    total_lines: int = Field(ge=0)
    coverage: str
    decisions: list[str] = []
    commitments: list[str] = []
    assignments: list[str] = []
    open_items: list[str] = []
    other: list[str] = []
    evidence: dict[str, str] = {}


def _role(value):
    return {"self": "self", "other": "other"}.get(value.casefold(), "unknown")


async def _remote(j, key="", **params):
    """Use only an administrator-configured, authenticated service. Never use user-provided URLs."""
    cfg = j.settings
    ctx = get_tenant_context()
    base = cfg.meeting_history_url.rstrip("/")
    parsed = urlsplit(base)
    if (
        not (
            parsed.scheme == "https"
            or (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"})
        )
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or len(cfg.meeting_history_secret) < 32
        or cfg.meeting_history_secret == cfg.assistant_secret
    ):
        raise MeetingUnavailable
    if key and not re.fullmatch(r"[a-zA-Z0-9_:@-][a-zA-Z0-9_:@.-]{0,127}", key):
        raise KeyError
    headers = {
        "Authorization": "Bearer " + cfg.meeting_history_secret,
        "X-Halliday-User-Id": ctx.user_id,
        "X-Halliday-Tenant-Id": ctx.tenant_id,
    }
    query = {
        k: v.isoformat() if isinstance(v, datetime) else v
        for k, v in params.items()
        if v is not None
    }
    try:
        async with DeadlineClient(trust_env=False, timeout=4.0, follow_redirects=False) as client:
            r = await client.get(base + ("/" + key if key else ""), params=query, headers=headers)
        if r.status_code in (403, 404):
            raise KeyError
        r.raise_for_status()
        payload = r.json()
        if payload.get("user_id") != ctx.user_id or payload.get("tenant_id") != ctx.tenant_id:
            raise KeyError
        result = (Meeting if key else Catalog).model_validate(payload).model_dump(mode="json")
        for item in [result] if key else result["items"]:
            if item["status"] not in {"ready", "partial", "catalog_only", "processing"} or (
                key and item["id"] != key
            ):
                raise KeyError
            item["remote"] = True
        for line in result.get("lines", []):
            line["speaker"] = _role(line["speaker"])
            if (params.get("speaker") and line["speaker"] != params["speaker"]) or (
                params.get("q") and params["q"].casefold() not in line["text"].casefold()
            ):
                raise MeetingUnavailable
        return result
    except (httpx.HTTPError, ValueError, ValidationError, AttributeError) as exc:
        raise MeetingUnavailable from exc


def _scope():
    return (*Source.scope(), Source.category == "meeting_copilot", Source.status != "revoked")


def _catalog(s):
    return {
        **row(s, "title", "started_at", "ended_at", "summary", "status", "revision"),
        "remote": False,
    }


async def meeting_list(j, *, q="", start=None, end=None, offset=0, limit=25):
    if start and end and start >= end:
        raise ValueError("无效时间范围")
    if j.settings.meeting_history_url:
        return await _remote(j, q=q, start=start, end=end, offset=offset, limit=limit)
    filters = list(_scope())
    if start:
        filters.append(or_(Source.ended_at > utc(start), Source.started_at >= utc(start)))
    if end:
        filters.append(Source.started_at < utc(end))
    if q := q.strip():
        hit = (
            select(Segment.id)
            .where(
                *Segment.scope(),
                Segment.source_id == Source.id,
                Segment.revision == Source.revision,
                Segment.excerpt.icontains(q, autoescape=True),
            )
            .exists()
        )
        filters.append(
            or_(
                hit,
                Source.title.icontains(q, autoescape=True),
                Source.summary.icontains(q, autoescape=True),
            )
        )
    async with j.db.session() as db:
        total = await db.scalar(select(func.count()).select_from(Source).where(*filters))
        records = await db.scalars(
            select(Source)
            .where(*filters)
            .order_by(Source.started_at.desc(), Source.id)
            .offset(offset)
            .limit(limit)
        )
        return {"items": [_catalog(s) for s in records], "total": total}


def _outcomes(data, evidence, verified):
    quotes = {}
    result = {key: [] for key in ("commitments", "assignments", "other", "open_items", "decisions")}

    def append(key, text):
        value = clean(text.strip())
        if value and value not in result[key]:
            result[key].append(value)

    for key in ("open_items", "decisions", "to_do"):
        values = data.get(key, [])
        for value in values if isinstance(values, list) else values.splitlines():
            append("other" if key == "to_do" else key, value)
    for c in data.get("commitments", []):
        accepted = c["acceptance_type"] in {"owner_committed", "owner_confirmed_assignment"}
        key = "other"
        if c["owner"].lower() == "self":
            quote = c["acceptance_evidence"]
            if accepted and quote and evidence.get(quote) == {"self"}:
                key = "commitments"
                quotes[clean(c["content"].strip())] = clean(c["acceptance_evidence"])
            elif c["acceptance_type"] == "assignment_only":
                key = "assignments"
        append(key, c["content"])
    for event in verified:
        if event.kind == "decision":
            append("decisions", event.value)
        if event.kind == "commitment":
            # A legacy event has no per-speaker acceptance evidence.
            append("other", event.value)
    result["other"] = [
        x for x in result["other"] if x not in result["commitments"] + result["assignments"]
    ]
    if quotes:
        result["evidence"] = quotes
    return result


async def meeting_detail(j, key, *, q="", speaker=None, offset=0, limit=30, revision=None):
    if j.settings.meeting_history_url:
        result = await _remote(
            j, key, q=q, speaker=speaker, offset=offset, limit=limit, revision=revision
        )
        if revision is not None and result["revision"] != revision:
            raise KeyError
        return result
    async with j.db.session() as db:
        s = await db.scalar(select(Source).where(*_scope(), Source.id == key))
        if not s or (revision is not None and s.revision != revision):
            raise KeyError
        segments = select(Segment).where(
            *Segment.scope(), Segment.source_id == key, Segment.revision == s.revision
        )
        events = (
            await db.scalars(
                select(Event)
                .where(
                    *Event.scope(),
                    Event.verified.is_(True),
                    Event.evidence_id.in_(segments.with_only_columns(Segment.id)),
                )
                .order_by(Event.occurred_at, Event.id)
            )
        ).all()
        q = q.strip().casefold()
        lines, total = [], 0
        data = (
            j.archive.vault.decrypt_json(f"{s.id}:{s.revision}", s.meeting_outcomes)
            if s.meeting_outcomes
            else {}
        )
        evidence = {c["acceptance_evidence"]: set() for c in data.get("commitments", [])}
        parts = await db.stream_scalars(
            segments.order_by(Segment.page, Segment.ordinal).execution_options(yield_per=50)
        )
        async for seg in parts:
            for line in j.archive.vault.decrypt_json(seg.id, seg.sealed)["lines"]:
                role = _role(line["speaker"])
                body = line["text"]
                if body in evidence:
                    evidence[body].add(role)
                if (speaker and role != speaker) or (q and q not in body.casefold()):
                    continue
                if offset <= total < offset + limit:
                    lines.append(
                        dict(
                            id=f"{seg.id}:{line['utterance_key']}:{line.get('char_offset', 0)}",
                            speaker=role,
                            text=body,
                            start_ms=line["start_ms"],
                            end_ms=line["end_ms"],
                        )
                    )
                total += 1
        outcomes = _outcomes(data, evidence, events)
        if not await db.scalar(
            select(Source.id).where(*_scope(), Source.id == key, Source.revision == s.revision)
        ):
            raise KeyError
        coverage = "仅展示已授权导入的内容。"
        if s.status != "ready":
            coverage = "本场记录尚不完整。"
        if not any(outcomes.values()):
            coverage += "没有可核对的事项记录，不能据此判断会上没有事项。"
        return {
            **_catalog(s),
            **outcomes,
            "total_lines": total,
            "lines": lines,
            "coverage": coverage,
        }
