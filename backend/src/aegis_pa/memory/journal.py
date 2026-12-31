from __future__ import annotations

from aegis_pa.memory.notebook import DocumentProfiles

import asyncio
import logging
import time

from sqlalchemy import delete, select, text, update

from aegis_pa.db.memory import PageAttempt, PageJob, Segment, Source, VectorReplica, now, owner
from aegis_pa.memory.archive import Archive
from aegis_pa.memory.common import ident, owned, row
from aegis_pa.memory.extraction import extract
from aegis_pa.memory.items import Items
from aegis_pa.memory.page_queue import EVENTS, claim_page, finish_page
from aegis_pa.memory.profiles import Profiles
from aegis_pa.memory.retrieval import Retrieval, encode
from aegis_pa.memory.skills import Skills
from aegis_pa.memory.vector_backend import VectorUnavailable, create_vector_backend, vector_target
from aegis_pa.memory.vector_sync import (
    audit_replicas,
    backfill_daily,
    cleanup_one,
    page_ready,
    plan_replicas,
)
from aegis_pa.tenancy import tenant_scope

logger = logging.getLogger(__name__)


class Journal:
    def __init__(
        self, db, vault, encoder, settings, router, registry, redis=None, vector_backend=None
    ):
        self.direct = db.personal_memory_mode == "direct"
        self.clock = now
        self.agent_pool = None
        self._audit_cursor = ""
        self._next_audit = 0.0
        self.redis = redis
        self.db, self.encoder, self.settings, self.router = db, encoder, settings, router
        self.registry = registry
        self.vector_backend = (
            vector_backend if vector_backend is not None else create_vector_backend(settings, db)
        )
        self.archive = Archive(
            db, vault, settings.memory_extract, vector_backend=self.vector_backend, encoder=encoder
        )
        self.items = Items(db)
        self.skills = Skills(self)
        self.profiles = DocumentProfiles(db) if self.direct else Profiles(db, self.vector_backend)
        self.retrieval = Retrieval(
            db, encoder, settings, router, vector_backend=self.vector_backend
        )

    async def process_one(self, *, admin=False):
        if self.direct:
            return None
        lease = ident()
        await self.vector_backend.ensure_ready()
        external = hasattr(self.vector_backend, "refresh_memory")
        available = not external or await self.vector_backend.refresh_memory()
        await cleanup_one(self.db, self.vector_backend, admin=admin)
        target = vector_target(self.vector_backend, self.encoder)

        async def acquire():
            async with self.db.admin_session() if admin else self.db.session() as db:
                return await claim_page(
                    db,
                    self.vector_backend,
                    target,
                    lease,
                    admin=admin,
                    postgres=self.db.is_postgres,
                )

        # Poll a bounded batch even under continuous ingestion. A failed read
        # leaves both the cursor and SQL readiness untouched for the next poll.
        if admin and external and available and time.monotonic() >= self._next_audit:
            gaps = await audit_replicas(
                self.db,
                self.vector_backend,
                target=target,
                apply=True,
                admin=True,
                cursor=self._audit_cursor,
            )
            self._audit_cursor = gaps.cursor
            self._next_audit = time.monotonic() + 2
        claim = await acquire()
        if not admin and claim is None and external and available:
            gaps = await audit_replicas(self.db, self.vector_backend, target=target, apply=True)
            if gaps.missing:
                claim = await acquire()
        if claim is None:
            if not available:
                return None
            if count := await backfill_daily(
                self.db, self.vector_backend, self.encoder, admin=admin
            ):
                return {"daily_indexed": count, "error": ""}
            return None
        job, index, extract_events = claim
        with tenant_scope(tenant_id=job.tenant_id, user_id=job.user_id):
            error = ""
            try:
                async with asyncio.timeout(120):
                    await self._process(job, lease, index, extract_events)
            except Exception as exc:
                error = type(exc).__name__
                logger.warning("Memory job %s deferred (%s)", job.id, error)
            async with self.db.session() as db:
                await finish_page(db, job, lease, index, extract_events, error)
        return {"job_id": job.id, "error": error}

    async def _process(self, job, lease, index, extract_events):
        async with self.db.session() as db:
            source = await owned(db, Source, job.source_id)
            segments = (
                await db.scalars(
                    select(Segment)
                    .where(
                        *Segment.scope(),
                        Segment.source_id == source.id,
                        Segment.revision == job.revision,
                        Segment.page == job.page,
                    )
                    .order_by(Segment.ordinal)
                )
            ).all()
        if source.status == "revoked" or source.revision != job.revision:
            return
        vector_error = None
        if index:
            try:
                await self._index(job, source, segments, lease)
            except Exception as exc:
                vector_error = exc
        if extract_events:
            await extract(self, job, source, segments, lease)
        if vector_error is not None:
            raise vector_error

    async def _index(self, job, source, segments, lease):
        external = hasattr(self.vector_backend, "memory_collection")
        if external:
            async with self.db.session() as db:
                if not await self._claim_valid(db, job, lease):
                    return
                keys = await plan_replicas(
                    db,
                    self.vector_backend,
                    job.vector_target,
                    segments,
                    space=self.encoder.space + ":v1",
                    job=job,
                )
        for i in range(0, len(segments), 16):
            batch = segments[i : i + 16]
            space, vectors = await encode(
                self.encoder, [f"{source.title} {source.project} {s.excerpt}" for s in batch]
            )
            upsert_rows = []
            async with self.db.session() as db:
                if not await self._claim_valid(db, job, lease):
                    return
                for seg, vec in zip(batch, vectors, strict=True):
                    if external:
                        upsert_rows.append(
                            {
                                "id": keys[seg.id],
                                "tenant_id": job.tenant_id,
                                "user_id": job.user_id,
                                "source_id": source.id,
                                "revision": job.revision,
                                "space": space,
                                "embedding": vec,
                            }
                        )
                        continue
                    scope = (*Segment.scope(), Segment.id == seg.id)
                    await db.execute(
                        update(Segment)
                        .where(*scope)
                        .values(
                            space=space,
                            vector_json=None if self.db.is_postgres else vec,
                        )
                    )
                    if self.db.is_postgres:
                        await db.execute(
                            text(
                                "UPDATE pa_segments SET embedding=CAST(:v AS vector) "
                                "WHERE id=:id AND tenant_id=:tenant_id AND user_id=:user_id"
                            ),
                            {**owner(), "id": seg.id, "v": "[" + ",".join(map(str, vec)) + "]"},
                        )
                # Hold the source lock until the write settles, so revoke and
                # revision replacement cannot be overtaken by an old indexer.
                if external:
                    await self.vector_backend.upsert_segments(upsert_rows)
        async with self.db.session() as db:
            if not await self._claim_valid(db, job, lease):
                return
            if external:
                await db.execute(
                    update(VectorReplica)
                    .where(
                        *VectorReplica.scope(),
                        VectorReplica.job_id == job.id,
                        VectorReplica.target == job.vector_target,
                    )
                    .values(ready=True)
                )
            await db.execute(
                update(PageJob)
                .where(*PageJob.scope(), PageJob.id == job.id, PageJob.claim == lease)
                .values(vector_state="ready")
            )

    @staticmethod
    async def _claim_valid(db, job, lease):
        current = await owned(db, Source, job.source_id, lock=True)
        return (
            current.revision == job.revision
            and current.status != "revoked"
            and await db.scalar(
                select(PageJob.id)
                .where(*PageJob.scope(), PageJob.id == job.id, PageJob.claim == lease)
                .with_for_update()
            )
        )

    async def jobs(self):
        if self.direct:
            return []
        await self.vector_backend.ensure_ready()
        available = True
        if hasattr(self.vector_backend, "refresh_memory"):
            available = await self.vector_backend.refresh_memory()
        target = vector_target(self.vector_backend, self.encoder)
        async with self.db.session() as db:
            jobs = (
                await db.scalars(
                    select(PageJob)
                    .where(*PageJob.scope())
                    .order_by(PageJob.created_at.desc())
                    .limit(50)
                )
            ).all()
            ready = (
                set(
                    await db.scalars(
                        select(PageJob.id).where(
                            *PageJob.scope(),
                            PageJob.id.in_([j.id for j in jobs]),
                            page_ready(self.vector_backend, target),
                        )
                    )
                )
                if available
                else set()
            )
            retries = {
                r.job_id: r
                for r in await db.scalars(
                    select(PageAttempt).where(
                        *PageAttempt.scope(),
                        PageAttempt.job_id.in_([j.id for j in jobs]),
                        PageAttempt.target == target,
                    )
                )
            }
        if ready and hasattr(self.vector_backend, "physical_rows"):
            try:
                gaps = await audit_replicas(
                    self.db, self.vector_backend, target=target, pages=ready
                )
            except VectorUnavailable:
                ready.clear()
            else:
                ready.difference_update(gaps.jobs)
        for job in jobs:
            if job.vector_target != target:
                retry = retries.get(job.id)
                job.attempts = retry.attempts if retry else 0
                job.available_at = retry.available_at if retry else job.created_at
                job.error = retry.error if retry else ""
            if job.id in ready:
                job.vector_state = "ready"
            elif job.vector_state == "ready" or (
                job.vector_state != "skipped" and job.vector_target != target
            ):
                job.vector_state = "failed" if job.attempts >= 4 and job.error else "queued"
        return [
            row(
                j,
                "source_id",
                "revision",
                "page",
                "vector_state",
                "event_state",
                "attempts",
                "error",
                "available_at",
            )
            for j in jobs
        ]

    async def retry(self, key, extract=False):
        if self.direct:
            raise ValueError("当前模式不生成私人向量索引")
        await self.vector_backend.ensure_ready()
        target = vector_target(self.vector_backend, self.encoder)
        async with self.db.session() as db:
            j = await owned(db, PageJob, key, lock=True)
            if j.vector_state == "skipped":
                return
            if extract and j.event_state != "ready":
                source = await owned(db, Source, j.source_id)
                if source.category != "meeting_copilot":
                    raise ValueError("只支持会议抽取")
                j.event_state = "queued"
            await db.execute(
                update(VectorReplica)
                .where(
                    *VectorReplica.scope(),
                    VectorReplica.job_id == key,
                    VectorReplica.target == target,
                )
                .values(ready=False)
            )
            await db.execute(
                delete(PageAttempt).where(
                    *PageAttempt.scope(),
                    PageAttempt.job_id == key,
                    PageAttempt.target.in_([target, EVENTS] if extract else [target]),
                )
            )
            j.vector_target = target
            j.claim = ""
            j.attempts = 0
            j.available_at = now()
            j.vector_state = "queued"
            j.error = ""

    async def _schedule(self):
        while True:
            try:
                await self.skills.tick(admin=True)
            except Exception as exc:
                logger.error("Memory scheduler failed: %s", type(exc).__name__)
            await asyncio.sleep(15)

    async def run(self):
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self._schedule())
            if not self.direct:
                tg.create_task(self._consume())

    async def _consume(self):
        while True:
            try:
                if await self.process_one(admin=True):
                    continue
            except Exception as exc:
                logger.error("Memory consumer failed: %s", type(exc).__name__)
            await asyncio.sleep(2)
