from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Index, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from aegis_pa.db.models import Base
from aegis_pa.tenancy import get_tenant_context


def now() -> datetime:
    return datetime.now(UTC)


def utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def owner() -> dict[str, str]:
    ctx = get_tenant_context()
    return {"tenant_id": ctx.tenant_id, "user_id": ctx.user_id}


class Owned:
    tenant_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    @classmethod
    def scope(cls):
        ctx = get_tenant_context()
        return (cls.tenant_id == ctx.tenant_id, cls.user_id == ctx.user_id)


class Source(Owned, Base):
    __tablename__ = "pa_sources"
    category: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(128))
    revision: Mapped[int]
    title: Mapped[str] = mapped_column(String(250))
    project: Mapped[str] = mapped_column(String(160))
    language: Mapped[str] = mapped_column(String(24))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    summary: Mapped[str] = mapped_column(Text)
    meeting_outcomes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))
    next_page: Mapped[int] = mapped_column(default=0)
    last_position: Mapped[list[int]] = mapped_column(JSON, default=list)
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", "category", "external_id"),
        Index("ix_pa_source_date", "tenant_id", "user_id", "started_at"),
    )


class Segment(Owned, Base):
    __tablename__ = "pa_segments"
    source_id: Mapped[str] = mapped_column(String(64), index=True)
    revision: Mapped[int]
    page: Mapped[int]
    ordinal: Mapped[int]
    start_ms: Mapped[int]
    end_ms: Mapped[int]
    content_hash: Mapped[str] = mapped_column(String(64))
    sealed: Mapped[str] = mapped_column(Text)
    # Searchable redacted projection. Original phrases are encrypted with segment-specific AAD.
    excerpt: Mapped[str] = mapped_column(Text)
    topic: Mapped[str] = mapped_column(Text, default="")
    terms: Mapped[str] = mapped_column(Text)
    vector_json: Mapped[list[float] | None] = mapped_column(JSON)
    space: Mapped[str | None] = mapped_column(String(128))
    __table_args__ = (
        Index(
            "ix_pa_seg_order", "tenant_id", "user_id", "source_id", "revision", "page", "ordinal"
        ),
        Index("ix_pa_seg_embedding", "tenant_id", "user_id", "space", "content_hash"),
    )


class PageJob(Owned, Base):
    __tablename__ = "pa_memory_jobs"
    source_id: Mapped[str] = mapped_column(String(64), index=True)
    revision: Mapped[int]
    page: Mapped[int]
    digest: Mapped[str] = mapped_column(String(64))
    vector_state: Mapped[str] = mapped_column(String(20))
    vector_target: Mapped[str | None] = mapped_column(String(64))
    event_state: Mapped[str] = mapped_column(String(20))
    attempts: Mapped[int] = mapped_column(default=0)
    claim: Mapped[str] = mapped_column(String(40), default="")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    error: Mapped[str] = mapped_column(String(90), default="")
    __table_args__ = (Index("ix_pa_job_due", "available_at", "attempts"),)


class PageAttempt(Owned, Base):
    """Retry state per vector destination or per extraction, independent of page ownership."""
    __tablename__ = "pa_page_attempts"
    job_id: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    error: Mapped[str] = mapped_column(String(90), default="")
    __table_args__ = (UniqueConstraint("job_id", "target"),)


class VectorReplica(Owned, Base):
    """Durable mapping from a physical Milvus key to a logical item or segment."""
    __tablename__ = "pa_vector_replicas"
    item_id: Mapped[str] = mapped_column(String(64))
    job_id: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[str] = mapped_column(String(64), index=True)
    collection: Mapped[str] = mapped_column(String(255))
    target: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int]
    generation: Mapped[str | None] = mapped_column(String(64))
    space: Mapped[str | None] = mapped_column(String(128))
    ready: Mapped[bool] = mapped_column(default=False)
    __table_args__ = (
        UniqueConstraint("item_id", "target"),
        Index("ix_pa_vector_target_ready", "job_id", "target", "ready"),
    )


class VectorCleanup(Owned, Base):
    __tablename__ = "pa_vector_cleanup"
    collection: Mapped[str] = mapped_column(String(255))
    source_id: Mapped[str] = mapped_column(String(64))
    through_revision: Mapped[int]
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class Profile(Owned, Base):
    __tablename__ = "pa_profile_revisions"
    fact_key: Mapped[str] = mapped_column(String(96))
    context: Mapped[str] = mapped_column(String(160))
    value: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    origin: Mapped[str] = mapped_column(String(24))
    source_node: Mapped[str | None] = mapped_column(String(64))
    proposal: Mapped[dict | None] = mapped_column(JSON)
    evidence_id: Mapped[str | None] = mapped_column(String(64), index=True)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index("ix_pa_profile_key", "tenant_id", "user_id", "context", "fact_key", "status"),
    )


class Event(Owned, Base):
    __tablename__ = "pa_item_events"
    item_key: Mapped[str] = mapped_column(String(160))
    project: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(24))
    actor: Mapped[str] = mapped_column(String(100))
    value: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text, default="")
    evidence_id: Mapped[str | None] = mapped_column(String(64), index=True)
    verified: Mapped[bool]
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index("ix_pa_item_time", "tenant_id", "user_id", "project", "item_key", "valid_from"),
        Index("ix_pa_item_due", "tenant_id", "user_id", "kind", "due_at"),
    )


class Note(Owned, Base):
    __tablename__ = "pa_personal_notes"
    category: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(160))
    original: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    search_terms: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="active")
    version: Mapped[int] = mapped_column(default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_id: Mapped[str | None] = mapped_column(String(64))
    source_revision: Mapped[int | None]
    decision_index: Mapped[int | None]
    decision_hash: Mapped[str | None] = mapped_column(String(64))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    __table_args__ = (
        Index("ix_pa_note_owner", "tenant_id", "user_id", "status", "created_at"),
        Index(
            "ix_pa_note_terms", text("to_tsvector('simple', search_terms)"), postgresql_using="gin"
        ).ddl_if(dialect="postgresql"),
    )


class Skill(Owned, Base):
    __tablename__ = "pa_skill_versions"
    name: Mapped[str] = mapped_column(String(72))
    version: Mapped[int]
    state: Mapped[str] = mapped_column(String(16))
    spec: Mapped[dict[str, Any]] = mapped_column(JSON)
    project: Mapped[str] = mapped_column(String(160), default="")
    interval_minutes: Mapped[int] = mapped_column(default=0)
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    executions: Mapped[int] = mapped_column(default=0)
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", "name", "version"),
        Index("ix_pa_skill_due", "state", "next_at"),
    )


class WorkflowUse(Owned, Base):
    __tablename__ = "pa_workflow_uses"
    pattern: Mapped[str] = mapped_column(String(72))
    __table_args__ = (Index("ix_pa_usage_pattern", "tenant_id", "user_id", "pattern"),)


class Notice(Owned, Base):
    __tablename__ = "pa_notices"
    kind: Mapped[str] = mapped_column(String(18))
    ref: Mapped[str] = mapped_column(String(64), index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16), default="ready")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (Index("ix_pa_notice_owner", "tenant_id", "user_id", "created_at"),)


TABLES = tuple(
    t.__tablename__
    for t in (
        Source,
        Segment,
        PageJob,
        PageAttempt,
        VectorReplica,
        VectorCleanup,
        Profile,
        Event,
        Note,
        Skill,
        Notice,
        WorkflowUse,
    )
)
