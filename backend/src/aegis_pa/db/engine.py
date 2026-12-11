from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from aegis_pa.db.models import Base

logger = logging.getLogger(__name__)


class DatabaseManager:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self.is_postgres = database_url.startswith("postgresql")
        engine_kwargs: dict[str, object] = {"echo": False, "future": True}
        if self.is_postgres:
            engine_kwargs.update({"pool_size": 10, "max_overflow": 10, "pool_pre_ping": True})
        self.engine: AsyncEngine = create_async_engine(database_url, **engine_kwargs)
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def init_schema(self) -> None:
        async with self.engine.begin() as conn:
            if self.is_postgres:
                try:
                    await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                except Exception as exc:  # pragma: no cover
                    logger.warning("pgvector extension check skipped: %s", exc)
            await conn.run_sync(Base.metadata.create_all)
            # Idempotent additive column migrations for existing databases
            add_cols = [
                ("tool_call_id", "VARCHAR(128) DEFAULT ''"),
                ("preview_json", "TEXT"),
                ("undo_ref_json", "TEXT"),
                ("toxic_flow", "BOOLEAN DEFAULT FALSE"),
                ("taint_trace_json", "TEXT"),
                ("owner_host", "VARCHAR(128) DEFAULT ''"),
                ("owner_pid", "INTEGER DEFAULT 0"),
                ("owner_instance_id", "VARCHAR(96) DEFAULT ''"),
                ("heartbeat_at", "TIMESTAMP"),
            ]
            run_add_cols = [
                ("owner_host", "VARCHAR(128) DEFAULT ''"),
                ("owner_instance_id", "VARCHAR(96) DEFAULT ''"),
            ]
            if self.is_postgres:
                for col, ddl in add_cols:
                    await conn.execute(
                        text(f"ALTER TABLE action_executions ADD COLUMN IF NOT EXISTS {col} {ddl}")
                    )
                for col, ddl in run_add_cols:
                    await conn.execute(
                        text(f"ALTER TABLE run_executions ADD COLUMN IF NOT EXISTS {col} {ddl}")
                    )
                # Ensure native pgvector 768-dim column + HNSW index on memory_items when extension exists
                try:
                    await conn.execute(
                        text("ALTER TABLE memory_items ADD COLUMN IF NOT EXISTS embedding vector(768)")
                    )
                    await conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_memory_items_embedding_hnsw "
                            "ON memory_items USING hnsw (embedding vector_cosine_ops)"
                        )
                    )
                except Exception as exc:
                    logger.warning("pgvector column/index setup skipped: %s", exc)
            else:
                res = await conn.execute(text("PRAGMA table_info(action_executions)"))
                existing = {row[1] for row in res.fetchall()}
                for col, ddl in add_cols:
                    if col not in existing:
                        await conn.execute(text(f"ALTER TABLE action_executions ADD COLUMN {col} {ddl}"))
                res_r = await conn.execute(text("PRAGMA table_info(run_executions)"))
                existing_r = {row[1] for row in res_r.fetchall()}
                for col, ddl in run_add_cols:
                    if col not in existing_r:
                        await conn.execute(text(f"ALTER TABLE run_executions ADD COLUMN {col} {ddl}"))
                # Full-corpus SQLite FTS5 index for CJK/ASCII bigram lexical search (eliminates 200-row recency cliff)
                try:
                    await conn.execute(
                        text(
                            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_items_fts "
                            "USING fts5(memory_id UNINDEXED, tokens)"
                        )
                    )
                except Exception as exc:
                    logger.warning("SQLite FTS5 virtual table creation skipped: %s", exc)

    async def health_check(self) -> dict[str, object]:
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return {"ok": True, "backend": "postgresql" if self.is_postgres else "sqlite"}
        except Exception as exc:
            return {"ok": False, "backend": "postgresql" if self.is_postgres else "sqlite", "error": str(exc)}

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as sess:
            try:
                yield sess
                await sess.commit()
            except Exception:
                await sess.rollback()
                raise

    async def close(self) -> None:
        await self.engine.dispose()
