from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from aegis_pa.db.models import Base
from aegis_pa.db.memory import TABLES as MEMORY_TABLES
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)

_SAFE_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

TENANT_SCOPED_TABLES: tuple[str, ...] = (
    "sessions",
    "session_nodes",
    "usage_entries",
    "action_executions",
    "local_emails",
    "local_calendar_events",
    "trusted_contacts",
    "memory_items",
    "routines",
    "subagent_tasks",
    "mcp_servers",
    "connector_grants",
    "run_executions",
    "tenant_documents",
    "turn_idempotency",
    "delivery_outbox",
    "task_suspensions",
    "capability_gaps",
    *MEMORY_TABLES,
)


class DatabaseManager:
    def __init__(
        self,
        database_url: str,
        *,
        pool_size: int = 20,
        max_overflow: int = 30,
        enable_rls: bool = True,
        enable_pgvector: bool = True,
        rls_role: str = "",
        personal_memory_mode: str = "direct",
    ) -> None:
        self.database_url = database_url
        self.is_postgres = database_url.startswith("postgresql")
        self.enable_rls = enable_rls
        self.personal_memory_mode = personal_memory_mode
        self.enable_pgvector = enable_pgvector and personal_memory_mode == "legacy"
        if rls_role and not _SAFE_SQL_IDENT_RE.fullmatch(rls_role):
            raise ValueError(f"Invalid SQL RLS role identifier: {rls_role}")
        self.rls_role = rls_role
        engine_kwargs: dict[str, object] = {"echo": False, "future": True}
        if self.is_postgres:
            engine_kwargs.update(
                {
                    "pool_size": max(2, pool_size),
                    "max_overflow": max(2, max_overflow),
                    "pool_pre_ping": True,
                }
            )
        self.engine: AsyncEngine = create_async_engine(database_url, **engine_kwargs)
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def init_schema(self) -> None:
        async with self.engine.begin() as conn:
            if self.is_postgres:
                # Serialize fresh installs and additive migrations across gateway and worker.
                await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('aegis_pa_schema'))"))
                if self.enable_pgvector:
                    await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.run_sync(Base.metadata.create_all)

            for statement in (
                "CREATE INDEX IF NOT EXISTS ix_subagent_active_created ON subagent_tasks (created_at) "
                "WHERE status IN ('QUEUED', 'RUNNING')",
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_pa_active_profile ON pa_profile_revisions "
                "(tenant_id,user_id,context,fact_key) WHERE status='active'",
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_pa_published ON pa_skill_versions "
                "(tenant_id,user_id,name) WHERE state='published'",
            ):
                await conn.execute(text(statement))
            if self.is_postgres:
                await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pa_terms ON pa_segments "
                                        "USING gin (to_tsvector('simple',terms))"))
                if self.enable_pgvector:
                    await conn.execute(text("ALTER TABLE pa_segments ADD COLUMN IF NOT EXISTS embedding vector(768)"))
                    await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pa_hnsw ON pa_segments "
                                        "USING hnsw (embedding vector_cosine_ops)"))
            else:
                for statement in (
                    "CREATE VIRTUAL TABLE IF NOT EXISTS pa_fts USING fts5(segment_id UNINDEXED, terms)",
                    "CREATE TRIGGER IF NOT EXISTS pa_fts_insert AFTER INSERT ON pa_segments BEGIN "
                    "INSERT INTO pa_fts(segment_id,terms) VALUES(new.id,new.terms); END",
                    "CREATE TRIGGER IF NOT EXISTS pa_fts_update AFTER UPDATE OF terms ON pa_segments BEGIN "
                    "UPDATE pa_fts SET terms=new.terms WHERE segment_id=new.id; END",
                    "CREATE TRIGGER IF NOT EXISTS pa_fts_delete AFTER DELETE ON pa_segments BEGIN "
                    "DELETE FROM pa_fts WHERE segment_id=old.id; END",
                ):
                    await conn.execute(text(statement))

            per_table_migrations: dict[str, list[tuple[str, str]]] = {
                "pa_sources": [("meeting_outcomes", "TEXT")],
                "pa_personal_notes": [
                    ("source_revision", "INTEGER"),
                    ("decision_index", "INTEGER"),
                    ("decision_hash", "VARCHAR(64)"),
                ],
                "pa_profile_revisions": [("source_node","VARCHAR(64)"), ("proposal", "JSON")],
                "sessions": [
                    ("steering_json", "TEXT DEFAULT '[]'"),
                    ("plan_steps_json", "TEXT DEFAULT '[]'"),
                    ("cancellation_json", "TEXT"),
                    ("unlocked_tools_json", "TEXT DEFAULT '[]'"),
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("device_id", "VARCHAR(64) DEFAULT ''"),
                    ("session_kind", "VARCHAR(24) DEFAULT 'main'"),
                    ("root_session_id", "VARCHAR(64)"),
                    ("parent_session_id", "VARCHAR(64)"),
                    ("fork_node_id", "VARCHAR(64)"),
                    ("task_run_id", "VARCHAR(64)"),
                    ("task_status", "VARCHAR(32) DEFAULT 'IDLE'"),
                    ("task_goal", "TEXT DEFAULT ''"),
                    ("result_summary", "TEXT DEFAULT ''"),
                    ("artifact_refs_json", "TEXT DEFAULT '[]'"),
                    ("pending_question_json", "TEXT"),
                ],
                "session_nodes": [
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                ],
                "usage_entries": [
                    ("budget_id", "VARCHAR(64)"),
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                ],
                "action_executions": [
                    ("auto_resume", "BOOLEAN NOT NULL DEFAULT FALSE"),
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("tool_call_id", "VARCHAR(128) DEFAULT ''"),
                    ("preview_json", "TEXT"),
                    ("undo_ref_json", "TEXT"),
                    ("toxic_flow", "BOOLEAN DEFAULT FALSE"),
                    ("taint_trace_json", "TEXT"),
                    ("owner_host", "VARCHAR(128) DEFAULT ''"),
                    ("owner_pid", "INTEGER DEFAULT 0"),
                    ("owner_instance_id", "VARCHAR(96) DEFAULT ''"),
                    ("heartbeat_at", "TIMESTAMP"),
                ],
                "local_emails": [
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                ],
                "local_calendar_events": [
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                ],
                "trusted_contacts": [
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("raw_email", "VARCHAR(255) DEFAULT ''"),
                ],
                "pa_vector_replicas": [("generation", "VARCHAR(64)"), ("space", "VARCHAR(128)")],
                "pa_memory_jobs": [("vector_target", "VARCHAR(64)")],
                "memory_items": [
                    ("search_terms", "TEXT"),
                    ("pg_vector_target", "VARCHAR(64)"),
                    ("vector_target", "VARCHAR(64)"),
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("expires_at", "TIMESTAMP"),
                ],
                "routines": [
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("claimed_by", "VARCHAR(96) DEFAULT ''"),
                    ("lease_until", "TIMESTAMP"),
                ],
                "subagent_tasks": [
                    ("batch_id", "VARCHAR(64)"), ("job_key", "VARCHAR(64)"), ("job_payload", "TEXT"),
                    ("parent_run_id", "VARCHAR(64)"), ("tool_call_id", "VARCHAR(128)"),
                    ("retry_count", "INTEGER DEFAULT 0"),
                    ("expires_at", "DOUBLE PRECISION"), ("dispatched_until", "DOUBLE PRECISION"),
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                ],
                "turn_idempotency": [
                    ("request_hash", "VARCHAR(64)"),
                    ("owner_host", "VARCHAR(128) DEFAULT ''"),
                    ("owner_pid", "INTEGER DEFAULT 0"),
                ],
                "mcp_servers": [
                    ("alias", "VARCHAR(64) DEFAULT ''"),
                    ("pin_json", "TEXT"),
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                ],
                "connector_grants": [
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                ],
                "run_executions": [
                    ("budget_id", "VARCHAR(64)"), ("remaining_ms", "INTEGER"),
                    ("deadline_outcome", "VARCHAR(32)"),
                    ("outcome", "VARCHAR(64)"),
                    ("plan_json", "TEXT"),
                    ("resume_json", "TEXT"),
                    ("dispatch_attempts", "INTEGER NOT NULL DEFAULT 0"),
                    ("dispatch_failures", "INTEGER NOT NULL DEFAULT 0"),
                    ("dispatch_error", "VARCHAR(64) NOT NULL DEFAULT ''"),
                    ("next_dispatch_at", "TIMESTAMP WITH TIME ZONE" if self.is_postgres else "DATETIME"),
                    ("queue_deadline", "TIMESTAMP WITH TIME ZONE" if self.is_postgres else "DATETIME"),
                    ("tenant_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("user_id", "VARCHAR(64) DEFAULT 'default'"),
                    ("device_id", "VARCHAR(64) DEFAULT ''"),
                    ("owner_host", "VARCHAR(128) DEFAULT ''"),
                    ("owner_instance_id", "VARCHAR(96) DEFAULT ''"),
                ],
            }

            if self.is_postgres:
                for tbl, cols in per_table_migrations.items():
                    for col, ddl in cols:
                        await conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {ddl}"))
                await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_daily_terms ON memory_items "
                                        "USING gin (to_tsvector('simple',search_terms))"))
                await conn.execute(text("ALTER TABLE subagent_tasks ALTER COLUMN status TYPE VARCHAR(32)"))
                # Expand connector_grants.provider length for scoped keys when migrated from legacy schema
                try:
                    await conn.execute(text("ALTER TABLE connector_grants ALTER COLUMN provider TYPE VARCHAR(192)"))
                except Exception:
                    pass
                # Composite tenant indexes
                for idx_sql in (
                    "CREATE INDEX IF NOT EXISTS ix_sessions_tenant_user_updated ON sessions (tenant_id, user_id, updated_at)",
                    "CREATE INDEX IF NOT EXISTS ix_sessions_tenant_kind_status ON sessions (tenant_id, user_id, session_kind, task_status)",
                    "CREATE INDEX IF NOT EXISTS ix_action_exec_tenant_status ON action_executions (tenant_id, user_id, status, created_at)",
                    "CREATE INDEX IF NOT EXISTS ix_memory_items_tenant_status_updated ON memory_items (tenant_id, user_id, status, updated_at)",
                    "CREATE INDEX IF NOT EXISTS ix_turn_idemp_tenant_msg ON turn_idempotency (tenant_id, user_id, message_id)",
                    "CREATE INDEX IF NOT EXISTS ix_delivery_tenant_status ON delivery_outbox (tenant_id, user_id, status, created_at)",
                    "CREATE INDEX IF NOT EXISTS ix_suspensions_tenant_status ON task_suspensions (tenant_id, user_id, status, created_at)",
                    "CREATE INDEX IF NOT EXISTS ix_cap_gaps_tenant_key_status ON capability_gaps (tenant_id, capability_key, status)",
                ):
                    await conn.execute(text(idx_sql))

                if self.enable_pgvector:
                    await conn.execute(text("ALTER TABLE memory_items ADD COLUMN IF NOT EXISTS embedding vector(768)"))
                    await conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_memory_items_embedding_hnsw "
                            "ON memory_items USING hnsw (embedding vector_cosine_ops)"
                        )
                    )

                if self.enable_rls:
                    await self._apply_postgres_rls_policies(conn)
            else:
                for tbl, cols in per_table_migrations.items():
                    res = await conn.execute(text(f"PRAGMA table_info({tbl})"))
                    existing = {row[1] for row in res.fetchall()}
                    for col, ddl in cols:
                        if col not in existing:
                            await conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}"))
                # Full-corpus SQLite FTS5 index for CJK/ASCII bigram lexical search
                try:
                    await conn.execute(
                        text(
                            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_items_fts "
                            "USING fts5(memory_id UNINDEXED, tokens)"
                        )
                    )
                    await conn.execute(
                        text(
                            "CREATE VIRTUAL TABLE IF NOT EXISTS session_nodes_fts "
                            "USING fts5(node_id UNINDEXED, session_id UNINDEXED, tokens)"
                        )
                    )
                except Exception as exc:
                    logger.warning("SQLite FTS5 virtual table creation skipped: %s", exc)

            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_session_nodes_history "
                "ON session_nodes (tenant_id, user_id, session_id, created_at, id)"
            ))

            # A branch page checks for a second child per visible node. Match
            # the complete owner + parent key instead of scanning the history index.
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_session_nodes_children "
                "ON session_nodes (tenant_id, user_id, session_id, parent_id, id)"
            ))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_run_dispatch_due ON run_executions (status, next_dispatch_at, heartbeat_at)"
            ))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_subagent_parent_run ON subagent_tasks (tenant_id, user_id, parent_run_id)"
            ))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_budget_usage ON usage_entries (tenant_id, user_id, budget_id)"
            ))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_run_owner_status ON run_executions (tenant_id, user_id, status, started_at)"
            ))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_actions_reconcile "
                "ON action_executions (status, heartbeat_at)"
            ))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_receipts_by_call "
                "ON session_nodes (session_id, tool_call_id, tenant_id, user_id) "
                "WHERE role='tool' AND tool_call_id IS NOT NULL"
            ))
            # Older releases labelled every ordinary chat "main". Keep the oldest resident
            # head per user (the previous lookup order) and preserve all other chats and nodes.
            if self.is_postgres:
                await conn.execute(text("SELECT set_config('app.rls_bypass', 'on', true)"))
            await conn.execute(text("""
                WITH previous_mains AS (
                    SELECT id, ROW_NUMBER() OVER (
                        PARTITION BY tenant_id, user_id ORDER BY created_at, id
                    ) AS position_in_user
                    FROM sessions WHERE session_kind = 'main'
                )
                UPDATE sessions SET session_kind = 'chat'
                WHERE id IN (SELECT id FROM previous_mains WHERE position_in_user > 1)
            """))
            await conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_sessions_resident "
                "ON sessions (tenant_id, user_id) WHERE session_kind = 'main'"
            ))

    async def _apply_postgres_rls_policies(self, conn: Any) -> None:
        """Install & enforce PostgreSQL Row-Level Security (RLS) policies on all multi-tenant tables."""
        for tbl in TENANT_SCOPED_TABLES:
            if not _SAFE_SQL_IDENT_RE.fullmatch(tbl):
                continue
            await conn.execute(text(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY"))
            await conn.execute(text(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY"))
            policy_name = f"tenant_isolation_{tbl}"
            await conn.execute(
                text(
                    f"""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_policies
                            WHERE schemaname = current_schema()
                              AND tablename = '{tbl}'
                              AND policyname = '{policy_name}'
                        ) THEN
                            CREATE POLICY {policy_name} ON {tbl}
                            USING (
                                COALESCE(current_setting('app.rls_bypass', true), '') = 'on'
                                OR (
                                    tenant_id = COALESCE(NULLIF(current_setting('app.tenant_id', true), ''), 'default')
                                    AND (
                                        COALESCE(current_setting('app.user_id', true), '') = ''
                                        OR user_id = current_setting('app.user_id', true)
                                    )
                                )
                            )
                            WITH CHECK (
                                COALESCE(current_setting('app.rls_bypass', true), '') = 'on'
                                OR (
                                    tenant_id = COALESCE(NULLIF(current_setting('app.tenant_id', true), ''), 'default')
                                    AND (
                                        COALESCE(current_setting('app.user_id', true), '') = ''
                                        OR user_id = current_setting('app.user_id', true)
                                    )
                                )
                            );
                        END IF;
                    END $$;
                    """
                )
            )

    async def health_check(self) -> dict[str, object]:
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return {
                "ok": True,
                "backend": "postgresql" if self.is_postgres else "sqlite",
                "rls_enabled": bool(self.is_postgres and self.enable_rls),
            }
        except Exception as exc:
            return {"ok": False, "backend": "postgresql" if self.is_postgres else "sqlite", "error": str(exc)}

    @asynccontextmanager
    async def session(
        self,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        bypass_rls: bool = False,
    ) -> AsyncIterator[AsyncSession]:
        ctx = get_tenant_context()
        eff_tid = tenant_id if tenant_id is not None else ctx.tenant_id
        eff_uid = user_id if user_id is not None else ctx.user_id
        async with self.session_factory() as sess:
            try:
                if self.is_postgres:
                    if self.rls_role and not bypass_rls:
                        await sess.execute(text(f"SET LOCAL ROLE {self.rls_role}"))
                    await sess.execute(
                        text(
                            "SELECT "
                            "set_config('app.tenant_id', :tid, true), "
                            "set_config('app.user_id', :uid, true), "
                            "set_config('app.rls_bypass', :bypass, true)"
                        ),
                        {
                            "tid": eff_tid,
                            "uid": eff_uid,
                            "bypass": "on" if bypass_rls else "off",
                        },
                    )
                yield sess
                await sess.commit()
            except Exception:
                await sess.rollback()
                raise

    @asynccontextmanager
    async def admin_session(self) -> AsyncIterator[AsyncSession]:
        """Cluster-wide control-plane session (crash recovery / worker cleanup) with explicit RLS bypass."""
        async with self.session(bypass_rls=True) as sess:
            yield sess

    async def close(self) -> None:
        await self.engine.dispose()
