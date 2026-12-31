from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

from grpc import RpcError, StatusCode
from pymilvus import DataType, MilvusClient
from pymilvus.exceptions import ConnectError, ConnectionNotExistException, MilvusException
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_pa.db.memory import Segment, VectorReplica
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.llm.embeddings import EMBEDDING_DIM
from aegis_pa.memory.vector_backend import VectorUnavailable
from aegis_pa.runtime.deadline import DeadlineExceeded, current_deadline
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)


async def _read(call, *args, **kwargs):
    try:
        async with asyncio.timeout(3):
            return await asyncio.to_thread(call, *args, timeout=2.5, **kwargs)
    except DeadlineExceeded:
        raise
    except RpcError as exc:
        if exc.code() == StatusCode.DEADLINE_EXCEEDED:
            clock = current_deadline.get()
            if clock is not None and not clock.remaining_ms:
                raise DeadlineExceeded(clock.outcome) from exc
        elif exc.code() != StatusCode.UNAVAILABLE:
            raise
        raise VectorUnavailable("Milvus RPC unavailable") from exc
    except (ConnectError, ConnectionNotExistException, ConnectionError, TimeoutError) as exc:
        raise VectorUnavailable("Vector service unavailable") from exc
    except MilvusException as exc:
        if exc.code in (100, 101) or getattr(exc, "retriable", False):
            raise VectorUnavailable("Vector collection unavailable") from exc
        raise


def _escape_milvus_str(val: str) -> str:
    return str(val).replace("\\", "\\\\").replace('"', '\\"')


def _eq_expr(field: str, val: str) -> str:
    return f'{field} == "{_escape_milvus_str(val)}"'


def _in_expr(field: str, values: set[str] | list[str] | tuple[str, ...]) -> str:
    escaped = ", ".join(f'"{_escape_milvus_str(v)}"' for v in sorted(values))
    return f"{field} in [{escaped}]"


class MilvusVectorBackend:
    def __init__(
        self,
        *,
        uri: str,
        token: str = "",
        personal: bool = True,
        memory_collection: str = "aegis_personal_memory",
        kb_collection: str = "aegis_public_kb",
        dim: int = EMBEDDING_DIM,
    ) -> None:
        if memory_collection == kb_collection:
            raise ValueError("Memory and KB collections must be different")
        self.personal = personal
        self.collection_id = None
        self.uri = uri
        self.token = token
        self.memory_collection = memory_collection
        self.kb_collection = kb_collection
        self.dim = dim
        self._client: MilvusClient | None = None
        self._ready = False
        self._init_lock = asyncio.Lock()

    def _get_client(self) -> MilvusClient:
        if self._client is None:
            kwargs: dict[str, Any] = {"uri": self.uri}
            if self.token:
                kwargs["token"] = self.token
            self._client = MilvusClient(timeout=10, **kwargs)
        return self._client

    def _ensure_collections_sync(self) -> None:
        client = self._get_client()
        if self.personal and not client.has_collection(self.memory_collection):
            schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
            schema.add_field("id", DataType.VARCHAR, is_primary=True, max_length=64)
            schema.add_field("tenant_id", DataType.VARCHAR, max_length=64)
            schema.add_field("user_id", DataType.VARCHAR, max_length=64)
            schema.add_field("source_id", DataType.VARCHAR, max_length=64)
            schema.add_field("revision", DataType.INT64)
            schema.add_field("space", DataType.VARCHAR, max_length=128)
            schema.add_field("embedding", DataType.FLOAT_VECTOR, dim=self.dim)
            index_params = client.prepare_index_params()
            index_params.add_index(
                field_name="embedding",
                index_type="HNSW",
                metric_type="COSINE",
                params={"M": 16, "efConstruction": 200},
            )
            client.create_collection(
                collection_name=self.memory_collection,
                schema=schema,
                index_params=index_params,
                consistency_level="Strong",
            )
        if self.personal:
            self.collection_id = client.describe_collection(self.memory_collection)["collection_id"]
        if client.has_collection(self.kb_collection):
            fields = client.describe_collection(self.kb_collection)["fields"]
            if not any(f["name"] == "entry_id" and f.get("is_primary") for f in fields):
                # Keep the legacy collection intact while the FAQ is re-seeded.
                self.kb_collection += "_v2"
        if not client.has_collection(self.kb_collection):
            schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
            schema.add_field("entry_id", DataType.VARCHAR, is_primary=True, max_length=64)
            schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
            schema.add_field("acl_role", DataType.VARCHAR, max_length=32)
            schema.add_field("category", DataType.VARCHAR, max_length=64)
            schema.add_field("space", DataType.VARCHAR, max_length=128)
            schema.add_field("embedding", DataType.FLOAT_VECTOR, dim=self.dim)
            index_params = client.prepare_index_params()
            index_params.add_index(
                field_name="embedding",
                index_type="HNSW",
                metric_type="COSINE",
                params={"M": 16, "efConstruction": 200},
            )
            client.create_collection(
                collection_name=self.kb_collection,
                schema=schema,
                index_params=index_params,
                consistency_level="Strong",
            )
        if self.personal:
            client.load_collection(self.memory_collection)
        client.load_collection(self.kb_collection)

    async def ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._init_lock:
            if not self._ready:
                await asyncio.to_thread(self._ensure_collections_sync)
                self._ready = True

    async def memory_generation(self):
        client = await asyncio.to_thread(self._get_client)
        return (await _read(client.describe_collection, self.memory_collection))["collection_id"]

    async def refresh_memory(self) -> bool:
        await self.ensure_ready()
        try:
            self.collection_id = await self.memory_generation()
        except VectorUnavailable:
            return False
        return True

    async def kb_generation(self):
        await self.ensure_ready()
        return (await _read(self._get_client().describe_collection, self.kb_collection))[
            "collection_id"
        ]

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except (MilvusException, RpcError, OSError):
                logger.warning("Milvus client shutdown failed", exc_info=True)
            self._client = None
            self._ready = False

    async def upsert_segments(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        await self.ensure_ready()
        payload = [
            {
                "id": str(r["id"]),
                "tenant_id": str(r["tenant_id"]),
                "user_id": str(r["user_id"]),
                "source_id": str(r["source_id"]),
                "revision": int(r["revision"]),
                "space": str(r["space"]),
                "embedding": [float(x) for x in r["embedding"]],
            }
            for r in rows
        ]
        # Cancellation cannot stop an already running RPC. Retain the source
        # lock until the bounded write settles, so a late write cannot undo revoke.
        pending = asyncio.create_task(
            asyncio.to_thread(self._get_client().upsert, self.memory_collection, payload, timeout=5)
        )
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            await asyncio.gather(pending, return_exceptions=True)
            raise

    async def delete_by_source(
        self,
        *,
        tenant_id: str,
        user_id: str,
        source_id: str,
        through_revision: int | None = None,
        collection: str | None = None,
    ) -> None:
        await self.ensure_ready()
        expr = " && ".join(
            (
                _eq_expr("tenant_id", tenant_id),
                _eq_expr("user_id", user_id),
                _eq_expr("source_id", source_id),
            )
        )
        if through_revision is not None:
            expr += f" && revision <= {int(through_revision)}"
        await asyncio.to_thread(
            self._get_client().delete, collection or self.memory_collection, filter=expr, timeout=5
        )

    async def owned_keys(self):
        """Stream only primary keys for maintenance, without loading vector data."""
        ctx = get_tenant_context()
        expr = " && ".join((_eq_expr("tenant_id", ctx.tenant_id), _eq_expr("user_id", ctx.user_id)))
        client = await asyncio.to_thread(self._get_client)
        it = await asyncio.to_thread(
            client.query_iterator,
            self.memory_collection,
            batch_size=256,
            filter=expr,
            output_fields=["id"],
            timeout=10,
        )
        try:
            while rows := await asyncio.to_thread(it.next):
                yield [str(row["id"]) for row in rows]
        finally:
            await asyncio.to_thread(it.close)

    async def physical_rows(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        if not ids:
            return {}
        client = await asyncio.to_thread(self._get_client)
        rows = await _read(
            client.query,
            self.memory_collection,
            filter=_in_expr("id", ids),
            output_fields=["id", "tenant_id", "user_id", "source_id", "revision", "space"],
            consistency_level="Strong",
        )
        return {row["id"]: row for row in rows}

    async def delete_by_ids(self, *, tenant_id: str, user_id: str, ids: list[str]) -> None:
        if not ids:
            return
        await self.ensure_ready()
        expr = " && ".join(
            (
                _eq_expr("tenant_id", tenant_id),
                _eq_expr("user_id", user_id),
                _in_expr("id", ids),
            )
        )
        await asyncio.to_thread(self._get_client().delete, self.memory_collection, filter=expr)

    async def search(
        self, *, db: AsyncSession, base: Select, space: str, vector: list[float], limit: int = 30
    ) -> list[str]:
        await self.ensure_ready()
        ctx = get_tenant_context()
        expr = " && ".join(
            (
                _eq_expr("tenant_id", ctx.tenant_id),
                _eq_expr("user_id", ctx.user_id),
                _eq_expr("space", space),
            )
        )
        daily = space.startswith("daily:")
        threshold = -2.0 if daily else (0.14 if space.startswith("deterministic") else 0.28)
        raw = await _read(
            self._get_client().search,
            collection_name=self.memory_collection,
            data=[[float(x) for x in vector]],
            filter=expr,
            limit=max(limit * 3, 60),
            output_fields=["id"],
            search_params={"metric_type": "COSINE", "params": {"ef": max(64, limit * 3)}},
        )
        hits = raw[0] if raw else []
        ordered_ids: list[str] = []
        for item in hits:
            score = float(item.get("distance") if isinstance(item, dict) else item.distance)
            if score <= threshold:
                continue
            item_id = str(item.get("id") if isinstance(item, dict) else item.id)
            ordered_ids.append(item_id)
        if not ordered_ids:
            # No rows at all for this owner and space is different from a
            # nonempty search whose scores fell below the relevance threshold.
            if not hits and await db.scalar(
                select(VectorReplica.id)
                .where(
                    *VectorReplica.scope(),
                    VectorReplica.collection == self.memory_collection,
                    VectorReplica.space == space,
                    VectorReplica.item_id.in_(base),
                )
                .limit(1)
            ):
                raise VectorUnavailable("Expected vector index is empty")
            return []
        # Map per-space physical keys back to logical IDs. Legacy rows with no
        # registration still pass through the original owner/revision predicate.
        replicas = (
            await db.execute(
                select(VectorReplica.id, VectorReplica.item_id, VectorReplica.ready).where(
                    *VectorReplica.scope(),
                    VectorReplica.collection == self.memory_collection,
                    VectorReplica.id.in_(ordered_ids),
                )
            )
        ).all()
        logical = {key: item if ready else None for key, item, ready in replicas}
        ordered_ids = list(
            dict.fromkeys(logical.get(key, key) for key in ordered_ids if logical.get(key, key))
        )
        # Cross-store privacy/revision authority check against PostgreSQL before returning any ID.
        allowed = set(
            (
                await db.scalars(
                    base.where((MemoryItemRecord.id if daily else Segment.id).in_(ordered_ids))
                )
            ).all()
        )
        return [key for key in ordered_ids if key in allowed][:limit]

    async def upsert_kb_docs(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        await self.ensure_ready()
        payload = [
            {
                "entry_id": hashlib.sha256(f"{r['space']}\0{r['doc_id']}".encode()).hexdigest(),
                "doc_id": str(r["doc_id"]),
                "acl_role": str(r["acl_role"]),
                "category": str(r.get("category") or ""),
                "space": str(r["space"]),
                "embedding": [float(x) for x in r["embedding"]],
            }
            for r in rows
        ]
        await _read(self._get_client().upsert, self.kb_collection, payload)

    async def search_kb(
        self,
        *,
        acl_roles: set[str],
        space: str,
        vector: list[float],
        limit: int = 50,
    ) -> dict[str, float]:
        if not acl_roles:
            return {}
        await self.ensure_ready()
        expr = " && ".join((_in_expr("acl_role", acl_roles), _eq_expr("space", space)))
        raw = await _read(
            self._get_client().search,
            collection_name=self.kb_collection,
            data=[[float(x) for x in vector]],
            filter=expr,
            limit=limit,
            output_fields=["doc_id"],
            search_params={"metric_type": "COSINE", "params": {"ef": max(64, limit)}},
        )
        hits = raw[0] if raw else []
        scores: dict[str, float] = {}
        for item in hits:
            if isinstance(item, dict):
                doc_id = str(item.get("doc_id") or (item.get("entity") or {}).get("doc_id") or "")
                score = float(item.get("distance"))
            else:
                entity = getattr(item, "entity", None)
                doc_id = str(
                    item.get("doc_id")
                    if hasattr(item, "get") and item.get("doc_id") is not None
                    else (
                        entity.get("doc_id")
                        if isinstance(entity, dict) and entity.get("doc_id") is not None
                        else getattr(item, "id", "")
                    )
                )
                score = float(item.distance)
            if doc_id:
                scores[doc_id] = score
        return scores
