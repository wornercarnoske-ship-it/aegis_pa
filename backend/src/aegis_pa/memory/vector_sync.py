from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import delete, select, text, update
from sqlalchemy.orm.attributes import flag_modified

from aegis_pa.db.memory import PageJob, Segment, Source, VectorCleanup, VectorReplica, now
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.memory.vector_backend import vector_target
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)


def replica_ready(model, target):
    return (
        select(VectorReplica.id)
        .where(
            VectorReplica.job_id == model.id,
            VectorReplica.tenant_id == model.tenant_id,
            VectorReplica.user_id == model.user_id,
            VectorReplica.target == target,
            VectorReplica.ready.is_(True),
        )
        .exists()
    )


def page_ready(backend, target):
    if hasattr(backend, "memory_collection"):
        # A single indexed segment does not make a multi-segment page complete.
        segment = (
            Segment.tenant_id == PageJob.tenant_id,
            Segment.user_id == PageJob.user_id,
            Segment.source_id == PageJob.source_id,
            Segment.revision == PageJob.revision,
            Segment.page == PageJob.page,
        )
        ready = (
            select(VectorReplica.id)
            .where(
                VectorReplica.job_id == PageJob.id,
                VectorReplica.item_id == Segment.id,
                VectorReplica.tenant_id == PageJob.tenant_id,
                VectorReplica.user_id == PageJob.user_id,
                VectorReplica.ready.is_(True),
                VectorReplica.target == target,
            )
            .correlate(Segment, PageJob)
            .exists()
        )
        return (
            select(Segment.id).where(*segment).correlate(PageJob).exists()
            & ~select(Segment.id).where(*segment, ~ready).correlate(PageJob).exists()
        )
    return (PageJob.vector_state == "ready") & PageJob.vector_target.is_not_distinct_from(target)


async def plan_replicas(db, backend, target, records, *, space, job=None):
    """Called with source/item locks held. Commit the intent before any external write."""
    ids = [item.id for item in records]
    replicas = (await db.scalars(select(VectorReplica).where(VectorReplica.item_id.in_(ids)))).all()
    existing = {r.item_id for r in replicas}
    planned = {r.item_id: r for r in replicas if r.target == target}
    for item in records:
        if item.id in planned:
            planned[item.id].generation = str(backend.collection_id)
            planned[item.id].space = space
            continue
        # Existing readers and the first target keep the original ID. Other
        # generations/encoders must never overwrite it, even on the same server.
        physical = (
            item.id
            if item.id not in existing
            else hashlib.sha256(f"{target}:{item.id}".encode()).hexdigest()
        )
        replica = VectorReplica(
            id=physical,
            tenant_id=item.tenant_id,
            user_id=item.user_id,
            item_id=item.id,
            job_id=job.id if job else item.id,
            source_id=job.source_id if job else item.id,
            revision=job.revision if job else 0,
            collection=backend.memory_collection,
            generation=str(backend.collection_id),
            space=space,
            target=target,
            ready=False,
        )
        db.add(replica)
        planned[item.id] = replica
    return {key: row.id for key, row in planned.items()}


async def queue_cleanup(db, backend, record, revision: int) -> list[str]:
    # Remove progress and persist all physical destinations in the same
    # transaction as revocation. Include the configured legacy destination.
    locations = set(
        await db.scalars(
            delete(VectorReplica)
            .where(
                VectorReplica.tenant_id == record.tenant_id,
                VectorReplica.user_id == record.user_id,
                VectorReplica.source_id == record.id,
                VectorReplica.revision <= revision,
            )
            .returning(VectorReplica.collection)
        )
    )
    if hasattr(backend, "memory_collection") and getattr(backend, "personal", True):
        locations.add(backend.memory_collection)
    tasks = []
    for collection in locations:
        key = uuid.uuid4().hex
        db.add(
            VectorCleanup(
                id=key,
                tenant_id=record.tenant_id,
                user_id=record.user_id,
                collection=collection,
                source_id=record.id,
                through_revision=revision,
            )
        )
        tasks.append(key)
    return tasks


async def cleanup_one(manager, backend, *, admin=False, key=None):
    if not hasattr(backend, "memory_collection"):
        return
    async with manager.admin_session() if admin else manager.session() as db:
        stmt = select(VectorCleanup).where(VectorCleanup.available_at <= now())
        if not admin:
            stmt = stmt.where(*VectorCleanup.scope())
        if key:
            stmt = stmt.where(VectorCleanup.id == key)
        pending = await db.scalar(
            stmt.order_by(VectorCleanup.available_at).limit(1).with_for_update(skip_locked=True)
        )
        if pending is None:
            return
        try:
            await backend.delete_by_source(
                tenant_id=pending.tenant_id,
                user_id=pending.user_id,
                collection=pending.collection,
                source_id=pending.source_id,
                through_revision=pending.through_revision,
            )
        except Exception:
            pending.available_at = now() + timedelta(seconds=15)
            logger.warning("Vector cleanup deferred for %s", pending.id, exc_info=True)
        else:
            await db.delete(pending)


async def backfill_daily(
    manager, backend, encoder, *, admin=False, item_id=None, batch=None, tenant=None
):
    external = hasattr(backend, "memory_collection")
    await backend.ensure_ready()
    if item_id and external:
        await backend.refresh_memory()
    model = MemoryItemRecord
    target = vector_target(backend, encoder)
    ctx = tenant or get_tenant_context()

    def session():
        if admin:
            return manager.admin_session()
        return manager.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id)

    def eligible():
        if external:
            missing = ~replica_ready(model, target)
        else:
            missing = model.embedding_json.is_(None) | model.pg_vector_target.is_distinct_from(
                target
            )
            if manager.is_postgres:
                missing |= text("memory_items.embedding IS NULL")
        stmt = select(model).where(
            missing,
            model.tainted.is_(False),
            model.status.in_(("active", "superseded")),
            model.expires_at.is_(None) | (model.expires_at > now()),
        )
        if not admin:
            stmt = stmt.where(model.tenant_id == ctx.tenant_id, model.user_id == ctx.user_id)
        if item_id:
            stmt = stmt.where(model.id == item_id)
        return stmt.order_by(model.id).with_for_update(skip_locked=True)

    async with session() as db:
        records = (await db.scalars(eligible().limit(16))).all()
        if not records:
            return 0
        keys = (
            await plan_replicas(db, backend, target, records, space="daily:" + encoder.space)
            if external
            else {m.id: m.id for m in records}
        )
    if batch is None:
        batch = await encoder.embed_with_space([m.content for m in records])
    space, vectors = batch
    if space != encoder.space:
        raise RuntimeError("Primary embedding unavailable")
    by_id = {m.id: vec for m, vec in zip(records, vectors, strict=True)}
    async with session() as db:
        # A purge can win while encoding. Never write a row that has disappeared.
        locked = (await db.scalars(eligible().where(model.id.in_(keys)))).all()
        if not locked:
            return 0
        if not external:
            for m in locked:
                encoded = json.dumps(by_id[m.id], allow_nan=False)
                if manager.is_postgres:
                    await db.execute(
                        text(
                            "UPDATE memory_items SET embedding=CAST(:vec AS vector) "
                            "WHERE id=:id AND tenant_id=:tenant AND user_id=:owner"
                        ),
                        {"vec": encoded, "id": m.id, "tenant": m.tenant_id, "owner": m.user_id},
                    )
                m.embedding_json = encoded
                m.pg_vector_target = target
                # Rebuilding an index is not a new user memory edit.
                flag_modified(m, "updated_at")
            return len(locked)
        await backend.upsert_segments(
            [
                {
                    "id": keys[m.id],
                    "tenant_id": m.tenant_id,
                    "user_id": m.user_id,
                    "source_id": m.id,
                    "revision": 0,
                    "space": "daily:" + space,
                    "embedding": by_id[m.id],
                }
                for m in locked
            ]
        )
        for m in locked:
            m.vector_target = target
            flag_modified(m, "updated_at")
            replica = await db.get(VectorReplica, keys[m.id])
            replica.ready = True
        return len(locked)


@dataclass
class ReplicaGaps:
    missing: int = 0
    jobs: set[str] = field(default_factory=set)
    cursor: str = ""


async def audit_replicas(
    manager, backend, *, target=None, apply=False, admin=False, pages=None, cursor=None
):
    """Verify SQL-ready rows with strong reads. Workers check one bounded batch per poll."""
    result = ReplicaGaps()
    filters = [VectorReplica.collection == backend.memory_collection, VectorReplica.ready.is_(True)]
    if not admin:
        filters.extend(VectorReplica.scope())
    if target is not None:
        filters.append(VectorReplica.target == target)
    else:
        generation = str(await backend.memory_generation())
        filters.append(
            VectorReplica.generation.is_(None) | (VectorReplica.generation == generation)
        )
    if pages is not None:
        filters.extend([VectorReplica.revision > 0, VectorReplica.job_id.in_(pages)])
    batch_size = 256
    after = cursor or ""
    while True:
        async with manager.admin_session() if admin else manager.session() as db:
            batch = (
                await db.scalars(
                    select(VectorReplica)
                    .where(*filters, VectorReplica.id > after)
                    .order_by(VectorReplica.id)
                    .limit(batch_size)
                )
            ).all()
        if not batch:
            break
        # An unavailable collection is never interpreted as an empty result.
        rows = await backend.physical_rows([r.id for r in batch])
        lost = []
        for replica in batch:
            row = rows.get(replica.id)
            if row is not None:
                if (row["tenant_id"], row["user_id"]) != (replica.tenant_id, replica.user_id):
                    raise RuntimeError("Vector ownership mismatch")
                if (
                    row["revision"] == replica.revision
                    and row["source_id"] == replica.source_id
                    and (replica.space is None or row["space"] == replica.space)
                ):
                    continue
            lost.append(replica.id)
            result.jobs.add(replica.job_id)
        result.missing += len(lost)
        if apply and lost:
            # Only invalidate existing intentions. Rebuilds take the normal source
            # lock and recheck revocation, revision and lease before each write.
            async with manager.admin_session() if admin else manager.session() as db:
                await db.execute(
                    update(VectorReplica)
                    .where(*filters, VectorReplica.id.in_(lost))
                    .values(ready=False)
                )
        if len(batch) < batch_size:
            break
        after = batch[-1].id
        if cursor is not None:
            result.cursor = after
            break
    return result


async def reconcile_orphans(manager, backend, *, apply=False):
    """Check legacy keys against the scoped SQL source of truth. Never infer ownership from a key."""
    ctx = get_tenant_context()
    seen = orphaned = deleted = 0
    async for keys in backend.owned_keys():
        seen += len(keys)
        async with manager.session() as db:
            physical = dict(
                (
                    await db.execute(
                        select(VectorReplica.id, VectorReplica.item_id).where(
                            *VectorReplica.scope(),
                            VectorReplica.collection == backend.memory_collection,
                            VectorReplica.id.in_(keys),
                        )
                    )
                ).all()
            )
            logical = [physical.get(k, k) for k in keys]
            valid = set(
                await db.scalars(
                    select(Segment.id)
                    .join(Source, Source.id == Segment.source_id)
                    .where(
                        *Segment.scope(),
                        *Source.scope(),
                        Source.status != "revoked",
                        Segment.revision == Source.revision,
                        Segment.id.in_(logical),
                    )
                )
            )
            valid.update(
                await db.scalars(
                    select(MemoryItemRecord.id).where(
                        MemoryItemRecord.tenant_id == ctx.tenant_id,
                        MemoryItemRecord.user_id == ctx.user_id,
                        MemoryItemRecord.id.in_(logical),
                    )
                )
            )
            missing = [k for k in keys if physical.get(k, k) not in valid]
            orphaned += len(missing)
            if apply and missing:
                await backend.delete_by_ids(
                    tenant_id=ctx.tenant_id, user_id=ctx.user_id, ids=missing
                )
                await db.execute(
                    delete(VectorReplica).where(
                        *VectorReplica.scope(),
                        VectorReplica.collection == backend.memory_collection,
                        VectorReplica.id.in_(missing),
                    )
                )
                deleted += len(missing)
    result = {"scanned": seen, "orphaned": orphaned, "deleted": deleted}
    gaps = await audit_replicas(manager, backend, apply=apply)
    if gaps.missing:
        result["missing"] = gaps.missing
    return result
