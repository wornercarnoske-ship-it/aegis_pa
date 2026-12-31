from __future__ import annotations

import hashlib
import heapq
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from sqlalchemy import Select, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import Segment
from aegis_pa.llm.embeddings import cosine_similarity

if TYPE_CHECKING:
    from aegis_pa.config import Settings


class VectorUnavailable(RuntimeError):
    """Transient vector infrastructure failure, eligible for scoped lexical fallback."""


@runtime_checkable
class VectorIndexBackend(Protocol):
    async def search(
        self, *, db: AsyncSession, base: Select, space: str, vector: list[float], limit: int = 30
    ) -> list[str]: ...


@runtime_checkable
class WritableVectorIndexBackend(VectorIndexBackend, Protocol):
    async def ensure_ready(self) -> None: ...

    async def upsert_segments(self, rows: list[dict[str, Any]]) -> None: ...

    async def delete_by_source(
        self, *, tenant_id: str, user_id: str, source_id: str, through_revision: int | None = None
    ) -> None: ...

    async def delete_by_ids(self, *, tenant_id: str, user_id: str, ids: list[str]) -> None: ...


class PgVectorBackend:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    async def ensure_ready(self) -> None:
        return None

    async def upsert_segments(self, rows: list[dict[str, Any]]) -> None:
        return None

    async def delete_by_source(
        self, *, tenant_id: str, user_id: str, source_id: str, through_revision: int | None = None
    ) -> None:
        return None

    async def delete_by_ids(self, *, tenant_id: str, user_id: str, ids: list[str]) -> None:
        return None

    async def search(
        self, *, db: AsyncSession, base: Select, space: str, vector: list[float], limit: int = 30
    ) -> list[str]:
        stmt = base.where(Segment.space == space)
        if self.db.is_postgres:
            # Exact distance on the authorized subset. A global ANN scan can starve small tenants.
            literal = "[" + ",".join(str(v) for v in vector) + "]"
            sub = stmt.add_columns(
                text("pa_segments.embedding <=> CAST(:vec AS vector) AS dist")
            ).subquery()
            maximum = 0.86 if space.startswith("deterministic") else 0.72
            return list(
                (
                    await db.scalars(
                        select(sub.c.id)
                        .where(text("dist < :maximum"))
                        .order_by(text("dist + 0"), sub.c.id)
                        .limit(limit),
                        {"vec": literal, "maximum": maximum},
                    )
                ).all()
            )
        rows = await db.stream(
            stmt.add_columns(Segment.vector_json).execution_options(yield_per=128)
        )
        top = []
        async for key, vec in rows:
            if not vec:
                continue
            score = cosine_similarity(vector, vec)
            if score <= (0.14 if space.startswith("deterministic") else 0.28):
                continue
            heapq.heappush(top, (score, key))
            if len(top) > limit:
                heapq.heappop(top)
        return [k for _, k in sorted(top, reverse=True)]


def vector_target(backend, encoder) -> str:
    collection = getattr(backend, "memory_collection", "pgvector")
    generation = getattr(backend, "collection_id", None)
    space = getattr(encoder, "space", encoder.backend_name)
    return hashlib.sha256(f"{collection}:{generation}:{space}:v1".encode()).hexdigest()


def create_vector_backend(settings: Settings, db: DatabaseManager) -> WritableVectorIndexBackend:
    mode = (settings.aegis_vector_backend or "pgvector").strip().lower()
    if mode == "pgvector":
        return PgVectorBackend(db)
    if mode == "milvus":
        if not settings.milvus_uri.strip():
            raise ValueError("AEGIS_VECTOR_BACKEND=milvus requires MILVUS_URI")
        from aegis_pa.memory.milvus_backend import MilvusVectorBackend

        return MilvusVectorBackend(
            uri=settings.milvus_uri.strip(),
            token=settings.milvus_token,
            memory_collection=settings.milvus_memory_collection,
            kb_collection=settings.milvus_kb_collection,
            personal=getattr(settings, "personal_memory_mode", "legacy") == "legacy",
        )
    raise ValueError(f"Unsupported AEGIS_VECTOR_BACKEND: {settings.aegis_vector_backend}")
