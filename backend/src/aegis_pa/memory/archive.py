from __future__ import annotations

import hashlib
import json

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from aegis_pa.db.memory import (
    Event,
    Notice,
    PageAttempt,
    PageJob,
    Profile,
    Segment,
    Source,
    owner,
    utc,
)
from aegis_pa.db.models import SessionRecord
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.memory.common import Conflict, clean, ident, owned, row, source_filters, terms
from aegis_pa.memory.contracts import Filter, Page
from aegis_pa.memory.markdown_memory import SHANGHAI, MarkdownMemory, RevisionConflict, session_path
from aegis_pa.memory.store import is_recall_echo
from aegis_pa.memory.vector_backend import VectorUnavailable, vector_target
from aegis_pa.memory.vector_sync import audit_replicas, cleanup_one, page_ready, queue_cleanup
from aegis_pa.tenancy import tenant_scope


def compact(value):
    if isinstance(value, list):
        value = "；".join(str(v) for v in value)
    return " ".join(clean(str(value or "")).split())


async def session_document(
    store,
    *,
    started,
    session_id,
    source_id,
    title,
    category,
    project="",
    summary="",
    to_do="",
    open_items="",
    revision=1,
    remove=False,
):
    day = utc(started).astimezone(SHANGHAI).date()
    key = session_path(day, session_id)
    previous = await store.get_text(key)
    # 不同来源类型可能复用同一个外部 session_id，撤权不能误删其他来源。
    marker = f"- source_id: {source_id}\n"

    def matches(doc):
        return doc and doc.partition("\n\n")[2].startswith(marker)

    if not matches(previous):
        alternate = session_path(day, f"{session_id}_{source_id[:12]}")
        other = await store.get_text(alternate)
        if previous or other:
            key, previous = alternate, other
    memory = MarkdownMemory(store)
    if remove:
        if matches(previous):
            await memory.write(key, None, previous)
        def invalidate(state):
            state["review"][source_id] = key
            state["revision"] = state.get("revision", 0) + 1
        await memory.update_state(invalidate)
        return
    if previous and not matches(previous):
        raise RevisionConflict(key)
    fields = {"summary": summary, "to_do": to_do, "open_items": open_items}
    doc = (
        f"# {compact(title)}\n\n{marker}- date: {day}\n- started_at: {utc(started).isoformat()}\n"
        f"- category: {category}\n"
        f"- revision: {revision}\n- project: {compact(project)}\n"
    )
    for field, value in fields.items():
        doc += f"\n## {field}\n{compact(value)}\n"
    await memory.write(key, doc, previous)


async def close_dialog(manager, db, node):
    if manager.personal_memory_mode == "direct":
        return
    # 会话没有显式关闭 API，最终答复和压缩摘要均与当前 head 同事务收口。
    if node.tainted or node.provenance in ("private_memory", "public_web", "untrusted_email"):
        return
    with tenant_scope(tenant_id=node.tenant_id, user_id=node.user_id):
        session = await db.scalar(select(SessionRecord).filter_by(id=node.session_id, **owner()))
        if not session or session.session_kind == "task":
            return
        details = json.loads(node.details_json or "{}")
        summary = details.get("summary") or node.content
        if not isinstance(summary, str) or is_recall_echo(summary):
            return
        await session_document(
            DatabaseArtifactStore(manager).bind(db),
            started=session.created_at,
            session_id=session.id,
            source_id=session.id,
            title=session.title,
            category="chat",
            summary=compact(summary)[:500],
            to_do=details.get("to_do", ""),
            open_items=details.get("open_items", ""),
            revision=node.id,
        )


def source_view(s):
    return row(
        s,
        "category",
        "external_id",
        "revision",
        "title",
        "project",
        "language",
        "started_at",
        "ended_at",
        "summary",
        "status",
        "next_page",
    )


def split_page(page: Page):
    group = []
    length = 0
    for phrase in page.items:
        # Bound both ASR sentence count and the size of one decrypted evidence window.
        for offset in range(0, len(phrase.text), 360):
            text = phrase.text[offset : offset + 360]
            if group and (
                len(group) >= 8
                or length + len(text) > 420
                or phrase.start_ms - group[-1]["end_ms"] > 15000
                or phrase.end_ms - group[0]["start_ms"] > 90000
                or length >= 220
                and (
                    phrase.start_ms - group[0]["start_ms"] >= 45000
                    or phrase.speaker != group[-1]["speaker"]
                )
            ):
                yield group
                group = []
                length = 0
            group.append({**phrase.model_dump(), "text": text, "char_offset": offset})
            length += len(text)
    if group:
        yield group


class Archive:
    def __init__(self, db, vault, extract: bool, vector_backend=None, encoder=None):
        self.direct = db.personal_memory_mode == "direct"
        self.db, self.vault, self.extract = db, vault, extract and not self.direct
        self.vector_backend = vector_backend
        self.encoder = encoder

    async def _clear(self, db, source):
        await session_document(
            DatabaseArtifactStore(self.db).bind(db),
            started=source.started_at,
            session_id=source.external_id,
            source_id=source.id,
            category=source.category,
            title=source.title,
            remove=True,
        )
        await db.execute(delete(Notice).where(*Notice.scope(), Notice.kind == "scheduled"))
        segments = select(Segment.id).where(*Segment.scope(), Segment.source_id == source.id)
        events = select(Event.id).where(*Event.scope(), Event.evidence_id.in_(segments))
        await db.execute(delete(Notice).where(*Notice.scope(), Notice.ref.in_(events)))
        # Removing the winning decision must not silently revive an obsolete version.
        from sqlalchemy.orm import aliased

        from aegis_pa.db.memory import now
        from aegis_pa.memory.items import current_event_ids

        prior = aliased(Event)
        invalidated = (
            await db.scalars(
                select(Event).where(
                    *Event.scope(),
                    Event.id.in_(events),
                    Event.id.in_(current_event_ids(now())),
                    select(prior.id)
                    .where(
                        prior.tenant_id == Event.tenant_id,
                        prior.user_id == Event.user_id,
                        prior.item_key == Event.item_key,
                        prior.project == Event.project,
                        prior.verified.is_(True),
                        prior.id != Event.id,
                        prior.kind.in_(("commitment", "decision")),
                        (prior.evidence_id.is_(None)) | (prior.evidence_id.not_in(segments)),
                    )
                    .exists(),
                )
            )
        ).all()
        for old in invalidated:
            db.add(
                Event(
                    id=ident(),
                    **owner(),
                    project=old.project,
                    item_key=old.item_key,
                    actor="unknown",
                    kind="disputed",
                    value="请重新核对当前决定",
                    verified=True,
                    occurred_at=old.occurred_at,
                    valid_from=old.valid_from,
                )
            )
        for model in (Event, Profile):
            await db.execute(delete(model).where(*model.scope(), model.evidence_id.in_(segments)))
        for model in (Segment, PageAttempt, PageJob):
            await db.execute(delete(model).where(*model.scope(), model.source_id == source.id))

    async def revoke(self, key: str):
        async with self.db.session() as db:
            source = await owned(db, Source, key, lock=True)
            cleanup_ids = await queue_cleanup(db, self.vector_backend, source, source.revision)
            await self._clear(db, source)
            source.status = "revoked"
            source.title = source.project = source.summary = ""
            source.meeting_outcomes = None
            source.external_id = source.id
            source.last_position = []
            source.next_page = 0
        for cleanup_id in cleanup_ids:
            await cleanup_one(self.db, self.vector_backend, key=cleanup_id)
        return {"revoked": True}

    async def ingest(self, page: Page):
        try:
            return await self._save(page)
        except (IntegrityError, RevisionConflict) as exc:
            raise Conflict("并发写入，请用同一页重试") from exc

    async def _save(self, p: Page):
        key = ident("source", p.category, p.session_id)
        payload = p.model_dump(mode="json")
        # 旧导入页没有这两个可选字段，重放的内容哈希保持兼容。
        for name in ("to_do", "open_items", "decisions", "commitments"):
            if not payload[name]:
                payload.pop(name)
        digest = ident(payload)
        job_id = ident(key, p.revision, p.page)
        cleanup_ids = []
        async with self.db.session() as db:
            try:
                source = await owned(db, Source, key, lock=True)
            except KeyError:
                source = None
            if source and (source.status == "revoked" or source.revision > p.revision):
                raise Conflict("来源已撤销或版本过旧")
            if not source or source.revision < p.revision:
                if p.page:
                    raise Conflict("新版本必须从第 0 页开始")
                if source:
                    cleanup_ids = await queue_cleanup(db, self.vector_backend, source, source.revision)
                    await self._clear(db, source)
                else:
                    source = Source(
                        id=key, **owner(), external_id=p.session_id, category=p.category
                    )
                    db.add(source)
                source.revision = p.revision
                source.meeting_outcomes = None
                source.summary = clean(p.summary)
                source.project = clean(p.project)
                source.title = clean(p.title)
                source.language = p.language
                source.started_at = utc(p.started_at)
                source.ended_at = utc(p.ended_at) if p.ended_at else None
                source.status = "catalog_only"
                source.next_page = 0
                source.last_position = []
            if p.page < source.next_page:
                old = await db.scalar(select(PageJob).where(*PageJob.scope(), PageJob.id == job_id))
                if not old or old.digest != digest:
                    raise Conflict("同一页内容不一致")
                return {**source_view(source), "replay": True}
            if p.page != source.next_page or source.status == "ready":
                raise Conflict("分页不连续或已结束")
            if (
                source.last_position
                and p.items
                and tuple(source.last_position) >= p.items[0].position
                or utc(source.started_at) != p.started_at
                or source.project != clean(p.project)
                or source.title != clean(p.title)
                or source.language != p.language
            ):
                raise Conflict("时间游标或元数据不匹配")
            if p.ended_at:
                source.ended_at = utc(p.ended_at)
            if p.summary:
                source.summary = clean(p.summary)
            if p.items:
                source.last_position = list(p.items[-1].position)
                source.status = "ready" if p.final else "partial"
            source.next_page += 1
            for i, group in enumerate(split_page(p)):
                sid = ident(job_id, i)
                excerpt = clean(" ".join(x["text"] for x in group))
                context = f"{source.title} {source.project} {excerpt}"
                db.add(
                    Segment(
                        id=sid,
                        **owner(),
                        source_id=key,
                        revision=p.revision,
                        page=p.page,
                        ordinal=i,
                        start_ms=group[0]["start_ms"],
                        end_ms=max(line["end_ms"] for line in group),
                        sealed=self.vault.encrypt_json(sid, {"lines": group}),
                        excerpt=excerpt,
                        content_hash=hashlib.sha256(context.encode()).hexdigest(),
                        terms=" ".join(terms(context)),
                    )
                )
            db.add(
                PageJob(
                    id=job_id,
                    **owner(),
                    source_id=key,
                    revision=p.revision,
                    page=p.page,
                    digest=digest,
                    vector_state="queued" if p.items and not self.direct else "skipped",
                    event_state="queued"
                    if p.items and self.extract and p.category == "meeting_copilot"
                    else "skipped",
                )
            )
            await db.flush()
            if p.final and self.direct and p.category == "meeting_copilot":
                outcomes = {k: payload[k] for k in ("to_do", "open_items", "decisions", "commitments") if k in payload}
                if outcomes:
                    source.meeting_outcomes = self.vault.encrypt_json(f"{source.id}:{source.revision}", outcomes)
            if p.final and not self.direct:
                await session_document(
                    DatabaseArtifactStore(self.db).bind(db),
                    started=source.started_at,
                    session_id=p.session_id,
                    source_id=key,
                    title=source.title,
                    category=p.category,
                    project=source.project,
                    revision=p.revision,
                    summary=source.summary,
                    to_do=p.to_do,
                    open_items=p.open_items,
                )
            result = {**source_view(source), "replay": False}
        for cleanup_id in cleanup_ids:
            await cleanup_one(self.db, self.vector_backend, key=cleanup_id)
        return result

    async def catalog(self, f: Filter, offset: int = 0, limit: int = 25):
        async with self.db.session() as db:
            rows = (
                await db.scalars(
                    select(Source)
                    .where(*source_filters(f))
                    .order_by(Source.started_at.desc(), Source.id)
                    .offset(offset)
                    .limit(limit + 1)
                )
            ).all()
            return {"items": [source_view(s) for s in rows[:limit]], "more": len(rows) > limit}

    async def coverage(self, f: Filter):
        if not self.direct and self.vector_backend is not None:
            await self.vector_backend.ensure_ready()
        missing = PageJob.vector_state.not_in(("ready", "skipped"))
        if not self.direct and self.encoder is not None:
            target = vector_target(self.vector_backend, self.encoder)
            available = True
            if hasattr(self.vector_backend, "refresh_memory"):
                available = await self.vector_backend.refresh_memory()
                target = vector_target(self.vector_backend, self.encoder)
            incomplete = ~page_ready(self.vector_backend, target)
            if available and hasattr(self.vector_backend, "physical_rows"):
                pages = (
                    select(PageJob.id)
                    .join(Source, Source.id == PageJob.source_id)
                    .where(*PageJob.scope(), *source_filters(f))
                )
                try:
                    gaps = await audit_replicas(
                        self.db, self.vector_backend, target=target, pages=pages
                    )
                except VectorUnavailable:
                    available = False
                else:
                    if gaps.jobs:
                        incomplete |= PageJob.id.in_(gaps.jobs)
            missing = (PageJob.vector_state != "skipped") & (incomplete if available else True)
        async with self.db.session() as db:
            jobs = select(PageJob.source_id).where(*PageJob.scope())
            ready = Source.status == "ready"
            results = await db.execute(
                select(
                    func.count(),
                    func.count().filter(ready),
                    func.count().filter(
                        ready,
                        Source.id.not_in(
                            jobs.where(missing)
                        ),
                    ),
                    func.count().filter(
                        ready,
                        Source.category == "meeting_copilot",
                        Source.id.not_in(
                            jobs.where(
                                (PageJob.event_state != "ready")
                                & (PageJob.vector_state != "skipped")
                            )
                        ),
                        Source.id.in_(jobs.where(PageJob.event_state == "ready")),
                    ),
                    func.count().filter(Source.category == "meeting_copilot"),
                )
                .select_from(Source)
                .where(*source_filters(f))
            )
            total, lex, vec, events, meetings = results.one()
        return dict(
            scope="imported",
            sources=total,
            meetings=meetings,
            lexical_ready=lex,
            vector_ready=0 if self.direct else vec,
            vector_enabled=not self.direct,
            events_ready=events,
            partial=lex < total or (not self.direct and (vec < total or events < meetings)),
        )

    async def evidence(self, key: str):
        async with self.db.session() as db:
            seg = await owned(db, Segment, key)
            source = await owned(db, Source, seg.source_id)
            if source.status == "revoked" or seg.revision != source.revision:
                raise KeyError("Evidence revoked")
            lines = self.vault.decrypt_json(seg.id, seg.sealed)["lines"]
            return {
                **row(seg, "source_id", "revision", "start_ms", "end_ms"),
                "title": source.title,
                "time_basis": "unix_ms" if source.category == "voice_assistant" else "relative_ms",
                "items": lines,
            }
