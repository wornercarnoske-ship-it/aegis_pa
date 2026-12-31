from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, false
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class SessionRecord(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    device_id: Mapped[str] = mapped_column(String(64), default="")
    session_kind: Mapped[str] = mapped_column(String(24), default="chat", index=True)  # main | chat | task | branch
    root_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    parent_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    fork_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_status: Mapped[str] = mapped_column(String(32), default="IDLE", index=True)
    task_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # task_status: IDLE | QUEUED | RUNNING | WAITING_USER | WAITING_AUTH | WAITING_APPROVAL | SUCCEEDED | FAILED | CANCELLED | TIMED_OUT
    task_goal: Mapped[str] = mapped_column(Text, default="")
    result_summary: Mapped[str] = mapped_column(Text, default="")
    artifact_refs_json: Mapped[str] = mapped_column(Text, default="[]")
    pending_question_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str] = mapped_column(String(200), default="新对话")
    active_head_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_override: Mapped[str | None] = mapped_column(String(128), nullable=True)
    steering_json: Mapped[str] = mapped_column(Text, default="[]")
    plan_steps_json: Mapped[str] = mapped_column(Text, default="[]")
    cancellation_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    unlocked_tools_json: Mapped[str] = mapped_column(Text, default="[]")
    compaction_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_sessions_tenant_user_updated", "tenant_id", "user_id", "updated_at"),
        Index("ix_sessions_tenant_kind_status", "tenant_id", "user_id", "session_kind", "task_status"),
    )


class SessionNodeRecord(Base):
    """Tree-structured append-only session nodes supporting zero-copy branching."""

    __tablename__ = "session_nodes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    session_id: Mapped[str] = mapped_column(String(64), ForeignKey("sessions.id", ondelete="CASCADE"), index=True)
    parent_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("session_nodes.id", ondelete="SET NULL"), nullable=True, index=True)
    node_type: Mapped[str] = mapped_column(String(32), default="message")
    # node_type: user | assistant | tool_result | compaction | context_edit | system_note
    role: Mapped[str] = mapped_column(String(24), default="user")
    content: Mapped[str] = mapped_column(Text, default="")
    tool_calls_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tool_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    details_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    provenance: Mapped[str] = mapped_column(String(48), default="owner_direct")
    tainted: Mapped[bool] = mapped_column(Boolean, default=False)
    turn_index: Mapped[int] = mapped_column(Integer, default=0)
    meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        Index("ix_session_nodes_session_created", "session_id", "created_at"),
    )


class UsageEntryRecord(Base):
    """Unified token, cache, latency, and cost ledger across all model tiers."""

    __tablename__ = "usage_entries"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    trace_id: Mapped[str] = mapped_column(String(64), default="")
    budget_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tier: Mapped[str] = mapped_column(String(32), default="main")  # main | fast | decision | compaction
    model: Mapped[str] = mapped_column(String(128))
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    prefix_hash: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(32), default="ok")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ActionExecutionRecord(Base):
    """Idempotent execution ledger for W1/W2/W3 risk-tiered actions (HITL state machine)."""

    __tablename__ = "action_executions"

    action_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    turn_id: Mapped[str] = mapped_column(String(64), index=True)
    tool_call_id: Mapped[str] = mapped_column(String(128), default="")
    tool_name: Mapped[str] = mapped_column(String(128))
    risk_level: Mapped[str] = mapped_column(String(8), default="W2")
    args_json: Mapped[str] = mapped_column(Text, default="{}")
    preview_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="PENDING_APPROVAL")
    auto_resume: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # status: PENDING_APPROVAL | EXECUTING | SUCCEEDED | FAILED | REJECTED | UNDONE
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    undo_ref_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    tainted: Mapped[bool] = mapped_column(Boolean, default=False)
    toxic_flow: Mapped[bool] = mapped_column(Boolean, default=False)
    taint_trace_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_host: Mapped[str] = mapped_column(String(128), default="")
    owner_pid: Mapped[int] = mapped_column(Integer, default=0)
    owner_instance_id: Mapped[str] = mapped_column(String(96), default="")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_action_exec_tenant_status", "tenant_id", "user_id", "status", "created_at"),
    )


class LocalEmailRecord(Base):
    """Built-in local sandbox mailbox for M2 testing/demo before Google OAuth binding."""

    __tablename__ = "local_emails"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    thread_id: Mapped[str] = mapped_column(String(64), index=True)
    folder: Mapped[str] = mapped_column(String(24), default="INBOX", index=True)  # INBOX | DRAFTS | SENT | TRASH
    sender: Mapped[str] = mapped_column(String(255), default="")
    recipient: Mapped[str] = mapped_column(String(255), default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    body_html: Mapped[str] = mapped_column(Text, default="")
    body_text: Mapped[str] = mapped_column(Text, default="")
    rfc822_message_id: Mapped[str] = mapped_column(String(255), default="", index=True)
    is_unread: Mapped[bool] = mapped_column(Boolean, default=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LocalCalendarEventRecord(Base):
    """Built-in local calendar table (also serves as fallback when Google Calendar is unbound)."""

    __tablename__ = "local_calendar_events"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    calendar_id: Mapped[str] = mapped_column(String(64), default="primary", index=True)
    summary: Mapped[str] = mapped_column(String(300), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    location: Mapped[str] = mapped_column(String(300), default="")
    start_iso: Mapped[str] = mapped_column(String(64), index=True)
    end_iso: Mapped[str] = mapped_column(String(64), index=True)
    all_day: Mapped[bool] = mapped_column(Boolean, default=False)
    organizer_email: Mapped[str] = mapped_column(String(255), default="me@local")
    attendees_json: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String(24), default="confirmed")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TrustedContactRecord(Base):
    """User-maintained whitelist for distinguishing known vs external/stranger email addresses."""

    __tablename__ = "trusted_contacts"

    email: Mapped[str] = mapped_column(String(255), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    raw_email: Mapped[str] = mapped_column(String(255), default="")
    name: Mapped[str] = mapped_column(String(128), default="")
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MemoryItemRecord(Base):
    """5-layer traceable memory store with supersession chain, taint guard, and 768-dim embedding."""

    __tablename__ = "memory_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    layer: Mapped[str] = mapped_column(String(24), default="L2_DAILY", index=True)  # L1_PROFILE | L2_DAILY | L3_INTENT
    category: Mapped[str] = mapped_column(String(32), default="fact", index=True)  # preference | fact | contact | intent
    fact_key: Mapped[str] = mapped_column(String(128), default="", index=True)
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    search_terms: Mapped[str | None] = mapped_column(Text)
    speaker: Mapped[str] = mapped_column(String(32), default="owner")  # owner | assistant | external
    provenance: Mapped[str] = mapped_column(String(48), default="owner_direct")
    tainted: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(24), default="active", index=True)  # active | superseded | quarantined
    superseded_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    source_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    vector_target: Mapped[str | None] = mapped_column(String(64))
    pg_vector_target: Mapped[str | None] = mapped_column(String(64))
    recall_count: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_memory_items_tenant_status_updated", "tenant_id", "user_id", "status", "updated_at"),
    )


class RoutineRecord(Base):
    """Proactive scheduled Routines (disabled by default; Quiet-on-Noop; pause after 2 consecutive failures)."""

    __tablename__ = "routines"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    prompt: Mapped[str] = mapped_column(Text)
    interval_minutes: Mapped[int] = mapped_column(Integer, default=60)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)  # Always disabled on creation!
    status: Mapped[str] = mapped_column(String(32), default="IDLE")  # IDLE | RUNNING | PAUSED_FAILURE
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_snapshot_hash: Mapped[str] = mapped_column(String(64), default="")
    last_output: Mapped[str] = mapped_column(Text, default="")
    last_verdict: Mapped[str] = mapped_column(String(24), default="NEVER_RUN")  # PUSHED | NOOP | FAILED | NEVER_RUN
    claimed_by: Mapped[str] = mapped_column(String(96), default="")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SubAgentTaskRecord(Base):
    """Async Sub-Agent background tasks (read-only research)."""

    __tablename__ = "subagent_tasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    role: Mapped[str] = mapped_column(String(64), default="analyst")
    goal: Mapped[str] = mapped_column(Text)
    batch_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    job_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    job_payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    dispatched_until: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="QUEUED")  # 包括 PARTIAL 和 SKIPPED_DEPENDENCY_FAILED
    result_text: Mapped[str] = mapped_column(Text, default="")
    artifacts_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class MCPServerRecord(Base):
    """Registered external MCP servers governed by mcp-lock.json Schema Pinning."""

    __tablename__ = "mcp_servers"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    transport: Mapped[str] = mapped_column(String(32), default="stdio")  # stdio | streamable_http
    alias: Mapped[str] = mapped_column(String(64), default="")
    pin_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    command_or_url: Mapped[str] = mapped_column(String(500))
    args_json: Mapped[str] = mapped_column(Text, default="[]")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(32), default="DISCONNECTED")
    last_error: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ConnectorGrantRecord(Base):
    """Tracks OAuth granted scopes for M2 Google/external connectors (scoped PK for multi-tenancy)."""

    __tablename__ = "connector_grants"

    provider: Mapped[str] = mapped_column(String(192), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    account_email: Mapped[str] = mapped_column(String(255), default="")
    granted_scopes_json: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String(32), default="DISCONNECTED")
    encrypted_token_blob: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class RunExecutionRecord(Base):
    """Durable per-turn run checkpoint ledger for crash detection, dangling tool repair, and resume."""

    __tablename__ = "run_executions"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    device_id: Mapped[str] = mapped_column(String(64), default="")
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), default="RUNNING", index=True)
    outcome: Mapped[str | None] = mapped_column(String(64), nullable=True)
    budget_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    remaining_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deadline_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    plan_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    resume_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    dispatch_attempts: Mapped[int] = mapped_column(Integer, default=0)
    dispatch_failures: Mapped[int] = mapped_column(Integer, default=0)
    dispatch_error: Mapped[str] = mapped_column(String(64), default="")
    next_dispatch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    queue_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # status: PREPARING | QUEUED | RUNNING | AWAITING_APPROVAL | COMPLETED | INTERRUPTED | FAILED | CANCELLED
    step: Mapped[int] = mapped_column(Integer, default=0)
    head_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pid: Mapped[int] = mapped_column(Integer, default=0)
    owner_host: Mapped[str] = mapped_column(String(128), default="")
    owner_instance_id: Mapped[str] = mapped_column(String(96), default="")
    error_text: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TenantDocumentRecord(Base):
    """Stateless DB-backed artifact/profile/spill/upload document store scoped by tenant_id + user_id."""

    __tablename__ = "tenant_documents"

    id: Mapped[str] = mapped_column(String(320), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    doc_key: Mapped[str] = mapped_column(String(200), index=True)
    content: Mapped[str] = mapped_column(Text, default="")
    content_type: Mapped[str] = mapped_column(String(64), default="text/markdown")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_tenant_docs_lookup", "tenant_id", "user_id", "doc_key"),
    )


class TurnIdempotencyRecord(Base):
    """Turn-level message_id deduplication table preventing duplicate task spawns or replies on retries."""

    __tablename__ = "turn_idempotency"

    id: Mapped[str] = mapped_column(String(256), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    message_id: Mapped[str] = mapped_column(String(128), index=True)
    request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="IN_PROGRESS", index=True)  # IN_PROGRESS | COMPLETED | FAILED
    run_id: Mapped[str] = mapped_column(String(64), default="")
    task_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    owner_host: Mapped[str] = mapped_column(String(128), default="")
    owner_pid: Mapped[int] = mapped_column(Integer, default=0)
    response_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_turn_idemp_tenant_msg", "tenant_id", "user_id", "message_id"),
    )


class DeliveryOutboxRecord(Base):
    """Reliable multi-channel result delivery outbox (primary -> offline secondary fallback -> reconnect replay)."""

    __tablename__ = "delivery_outbox"

    delivery_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    source_session_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    kind: Mapped[str] = mapped_column(String(32), default="task_result", index=True)
    # kind: task_result | task_question | approval_needed | boundary_handoff | notification
    title: Mapped[str] = mapped_column(String(200), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(32), default="PENDING", index=True)
    # status: PENDING | DELIVERED_PRIMARY | FALLBACK_SECONDARY | ACKED
    primary_channel: Mapped[str] = mapped_column(String(32), default="primary")
    delivered_channel: Mapped[str] = mapped_column(String(32), default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_delivery_tenant_status", "tenant_id", "user_id", "status", "created_at"),
    )


class TaskSuspensionRecord(Base):
    """Unified suspension checkpoints for missing OAuth auth, clarification slots, or pending approvals."""

    __tablename__ = "task_suspensions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    task_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    reason: Mapped[str] = mapped_column(String(32), default="WAITING_AUTH", index=True)
    # reason: WAITING_AUTH | WAITING_CLARIFICATION | WAITING_APPROVAL
    status: Mapped[str] = mapped_column(String(24), default="SUSPENDED", index=True)
    # status: SUSPENDED | RESUMED | CANCELLED | EXPIRED
    required_capability: Mapped[str] = mapped_column(String(96), default="", index=True)
    prompt_to_user: Mapped[str] = mapped_column(Text, default="")
    options_json: Mapped[str] = mapped_column(Text, default="[]")
    resume_payload_json: Mapped[str] = mapped_column(Text, default="{}")
    resolution_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_suspensions_tenant_status", "tenant_id", "user_id", "status", "created_at"),
    )


class CapabilityGapRecord(Base):
    """Sanitized telemetry ledger of out-of-scope or blocked user intents driving capability evolution."""

    __tablename__ = "capability_gaps"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(64), default="default", index=True)
    session_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    gap_type: Mapped[str] = mapped_column(String(32), default="NO_CHANNEL", index=True)
    # gap_type: NO_CHANNEL | POLICY_W3 | MISSING_TOOL | MISSING_AUTH
    capability_key: Mapped[str] = mapped_column(String(96), index=True)
    domain: Mapped[str] = mapped_column(String(64), default="general", index=True)
    sanitized_intent: Mapped[str] = mapped_column(Text, default="")
    fallback_provided: Mapped[str] = mapped_column(String(96), default="")
    occurrence_count: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(24), default="OPEN", index=True)  # OPEN | RESOLVED
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_cap_gaps_tenant_key_status", "tenant_id", "capability_key", "status"),
    )


def row_to_dict(row: Any) -> dict[str, Any]:
    return {col.name: getattr(row, col.name) for col in row.__table__.columns}
