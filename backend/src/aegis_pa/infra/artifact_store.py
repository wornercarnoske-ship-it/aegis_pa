from __future__ import annotations

import base64
import hashlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import quote
from xml.etree import ElementTree


from aegis_pa.runtime.deadline import DeadlineClient
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import TenantDocumentRecord
from aegis_pa.tenancy import TenantContext, get_tenant_context

logger = logging.getLogger(__name__)
_BINARY_TYPE = "application/octet-stream; encoding=base64; size="


@runtime_checkable
class ArtifactStore(Protocol):
    """Stateless multi-tenant artifact storage protocol (AGENTS.md, MEMORY.md, spill blobs, uploads)."""

    async def get_text(self, doc_key: str, *, ctx: TenantContext | None = None) -> str | None: ...

    async def put_text(
        self,
        doc_key: str,
        content: str,
        *,
        content_type: str = "text/markdown",
        expected_sha256: str | None = None,
        ctx: TenantContext | None = None,
    ) -> tuple[bool, str]: ...

    async def list_keys(self, prefix: str = "", *, ctx: TenantContext | None = None) -> list[str]: ...

    async def put_bytes(self, doc_key: str, data: bytes, *, ctx: TenantContext | None = None) -> None: ...

    async def get_bytes(self, doc_key: str, *, ctx: TenantContext | None = None) -> bytes | None: ...

    async def list_sizes(self, prefix: str, *, ctx: TenantContext | None = None) -> dict[str, int]: ...

    async def delete_key(self, doc_key: str, *, ctx: TenantContext | None = None) -> bool: ...


def _doc_pk(ctx: TenantContext, doc_key: str) -> str:
    clean_key = doc_key.lstrip("/")[:200]
    raw = f"{ctx.namespace}:{clean_key}"
    if len(raw) <= 300:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"doc:{digest}"


class DatabaseArtifactStore:
    """Stateless DB-backed artifact store shared identically across all API & Worker pods.

    Eliminates single-host local filesystem dependency so any pod can project profiles,
    read spilled tool outputs, or analyze uploaded files for any tenant.
    """

    def __init__(self, db: DatabaseManager, *, local_fallback_dir: Path | None = None) -> None:
        self.db = db
        self.local_fallback_dir = local_fallback_dir
        self._bound: tuple[TenantContext, AsyncSession] | None = None

    def bind(self, session: AsyncSession) -> DatabaseArtifactStore:
        """在调用方的事务内读写，同一批文档与业务记录一起提交或回滚。"""
        store = DatabaseArtifactStore(self.db)
        store._bound = (get_tenant_context(), session)
        return store

    @asynccontextmanager
    async def _session(self, eff: TenantContext) -> AsyncIterator[AsyncSession]:
        if self._bound is not None:
            ctx, sess = self._bound
            if eff.namespace != ctx.namespace:
                raise ValueError("Artifact transaction scope mismatch")
            yield sess
        else:
            async with self.db.session(tenant_id=eff.tenant_id, user_id=eff.user_id) as sess:
                yield sess

    async def get_texts(self, keys: tuple[str, ...]) -> dict[str, str]:
        """一次读取同版前缀，避免整理提交时跨两次查询读到不同版本。"""
        ctx = get_tenant_context()
        doc = TenantDocumentRecord
        async with self._session(ctx) as sess:
            rows = await sess.execute(select(doc.doc_key, doc.content).where(
                doc.tenant_id == ctx.tenant_id, doc.user_id == ctx.user_id,
                doc.doc_key.in_(keys),
            ))
            return dict(rows.all())

    async def revisions(self, prefix: str) -> dict[str, str]:
        ctx = get_tenant_context()
        doc = TenantDocumentRecord
        async with self._session(ctx) as sess:
            rows = await sess.execute(select(doc.doc_key, doc.sha256).where(
                doc.tenant_id == ctx.tenant_id, doc.user_id == ctx.user_id,
                doc.doc_key.startswith(prefix, autoescape=True),
            ).order_by(doc.doc_key))
            return dict(rows.all())

    async def get_text(self, doc_key: str, *, ctx: TenantContext | None = None) -> str | None:
        eff = ctx or get_tenant_context()
        pk = _doc_pk(eff, doc_key)
        async with self._session(eff) as sess:
            doc = TenantDocumentRecord
            content = await sess.scalar(select(doc.content).where(
                doc.id == pk, doc.tenant_id == eff.tenant_id, doc.user_id == eff.user_id,
                doc.doc_key == doc_key,
            ))
            if content is not None:
                return content
        if self.local_fallback_dir is not None and eff.is_default:
            p = (self.local_fallback_dir / doc_key).resolve()
            try:
                if p.is_file() and p.is_relative_to(self.local_fallback_dir.resolve()):
                    return p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass
        return None

    async def put_text(
        self,
        doc_key: str,
        content: str,
        *,
        content_type: str = "text/markdown",
        expected_sha256: str | None = None,
        ctx: TenantContext | None = None,
    ) -> tuple[bool, str]:
        eff = ctx or get_tenant_context()
        pk = _doc_pk(eff, doc_key)
        new_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        now_utc = datetime.now(timezone.utc)

        # A missing document has the empty revision "". A legacy local file is a
        # read-only seed until its first conditional import.
        insert = pg_insert if self.db.is_postgres else sqlite_insert
        values = dict(content=content, content_type=content_type, sha256=new_sha, updated_at=now_utc)
        stmt = insert(TenantDocumentRecord).values(
            id=pk, tenant_id=eff.tenant_id, user_id=eff.user_id, doc_key=doc_key[:200],
            version=1, created_at=now_utc, **values,
        )
        scope = (
            (TenantDocumentRecord.tenant_id == eff.tenant_id)
            & (TenantDocumentRecord.user_id == eff.user_id)
        )
        if expected_sha256 and self.local_fallback_dir is None:
            # Conditional updates must never recreate a concurrently deleted document.
            doc = TenantDocumentRecord
            stmt_update = update(doc).where(
                scope, doc.id == pk, doc.doc_key == doc_key, doc.sha256 == expected_sha256,
            ).values(**values, version=doc.version + 1).returning(doc.id)
            async with self._session(eff) as sess:
                return await sess.scalar(stmt_update) is not None, new_sha
        if expected_sha256:
            previous = await self.get_text(doc_key, ctx=eff)
            if previous is None or hashlib.sha256(previous.encode()).hexdigest() != expected_sha256:
                return False, new_sha
            scope &= TenantDocumentRecord.sha256 == expected_sha256
        if expected_sha256 == "":
            stmt = stmt.on_conflict_do_nothing(index_elements=["id"])
        else:
            stmt = stmt.on_conflict_do_update(
                index_elements=["id"], where=scope,
                set_={**values, "version": TenantDocumentRecord.version + 1},
            )
        async with self._session(eff) as sess:
            saved = await sess.scalar(stmt.returning(TenantDocumentRecord.id))
            return saved is not None, new_sha

    async def put_bytes(self, doc_key: str, data: bytes, *, ctx: TenantContext | None = None) -> None:
        # The existing text column can carry arbitrary bytes losslessly. Store the
        # length in the same atomic upsert, so listing never loads file bodies.
        if len(doc_key) > 200:
            raise ValueError("Artifact key exceeds 200 characters")
        saved, _ = await self.put_text(
            doc_key, base64.b64encode(data).decode("ascii"),
            content_type=f"{_BINARY_TYPE}{len(data)}", ctx=ctx,
        )
        if not saved:
            raise RuntimeError("Artifact write failed")

    async def get_bytes(self, doc_key: str, *, ctx: TenantContext | None = None) -> bytes | None:
        # No disk fallback. A missing upload on a stateless worker stays missing.
        eff = ctx or get_tenant_context()
        async with self._session(eff) as sess:
            record = await sess.get(TenantDocumentRecord, _doc_pk(eff, doc_key))
            if not record or (record.tenant_id, record.user_id, record.doc_key) != (
                eff.tenant_id, eff.user_id, doc_key,
            ):
                return None
            if not record.content_type.startswith(_BINARY_TYPE):
                return record.content.encode("utf-8")
            return base64.b64decode(record.content, validate=True)

    async def list_sizes(self, prefix: str, *, ctx: TenantContext | None = None) -> dict[str, int]:
        eff = ctx or get_tenant_context()
        doc = TenantDocumentRecord
        async with self._session(eff) as sess:
            rows = await sess.execute(select(doc.doc_key, doc.content_type).where(
                doc.tenant_id == eff.tenant_id, doc.user_id == eff.user_id,
                doc.doc_key.startswith(prefix, autoescape=True),
                doc.content_type.startswith(_BINARY_TYPE),
            ))
            return {key: int(kind.removeprefix(_BINARY_TYPE)) for key, kind in rows}

    async def list_keys(self, prefix: str = "", *, ctx: TenantContext | None = None) -> list[str]:
        eff = ctx or get_tenant_context()
        async with self._session(eff) as sess:
            stmt = select(TenantDocumentRecord.doc_key).where(
                TenantDocumentRecord.tenant_id == eff.tenant_id,
                TenantDocumentRecord.user_id == eff.user_id,
            )
            if prefix:
                stmt = stmt.where(TenantDocumentRecord.doc_key.startswith(prefix, autoescape=True))
            rows = (await sess.execute(stmt.order_by(TenantDocumentRecord.doc_key))).all()
            return [str(r[0]) for r in rows]

    async def delete_key(
        self, doc_key: str, *, ctx: TenantContext | None = None, expected_sha256: str | None = None,
    ) -> bool:
        eff = ctx or get_tenant_context()
        pk = _doc_pk(eff, doc_key)
        async with self._session(eff) as sess:
            res = await sess.execute(
                delete(TenantDocumentRecord).where(
                    TenantDocumentRecord.id == pk,
                    TenantDocumentRecord.doc_key == doc_key,
                    TenantDocumentRecord.sha256 == expected_sha256 if expected_sha256 is not None else True,
                    TenantDocumentRecord.tenant_id == eff.tenant_id,
                    TenantDocumentRecord.user_id == eff.user_id,
                )
            )
            return (res.rowcount or 0) > 0


class S3CompatibleArtifactStore:
    """Path-style S3 gateway with optional bearer authentication."""

    def __init__(self, *, endpoint_url: str, bucket: str, bearer_token: str = "") -> None:
        if not endpoint_url or not bucket:
            raise ValueError("S3CompatibleArtifactStore requires non-empty endpoint_url and bucket")
        self.endpoint_url = endpoint_url.rstrip("/")
        self.bucket = bucket
        self.bearer_token = bearer_token
        self._client = DeadlineClient(timeout=15.0)

    def _obj_url(self, doc_key: str, ctx: TenantContext) -> str:
        clean = quote(doc_key.lstrip("/"), safe="/")
        return f"{self.endpoint_url}/{self.bucket}/{ctx.tenant_id}/{ctx.user_id}/{clean}"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.bearer_token}"} if self.bearer_token else {}

    async def get_text(self, doc_key: str, *, ctx: TenantContext | None = None) -> str | None:
        eff = ctx or get_tenant_context()
        resp = await self._client.get(self._obj_url(doc_key, eff), headers=self._headers())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.text

    async def put_text(
        self,
        doc_key: str,
        content: str,
        *,
        content_type: str = "text/markdown",
        expected_sha256: str | None = None,
        ctx: TenantContext | None = None,
    ) -> tuple[bool, str]:
        eff = ctx or get_tenant_context()
        new_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        headers = {**self._headers(), "Content-Type": content_type}
        if expected_sha256 == "":
            headers["If-None-Match"] = "*"
        elif expected_sha256:
            current = await self._client.get(self._obj_url(doc_key, eff), headers=self._headers())
            if current.status_code == 404:
                return False, new_sha
            current.raise_for_status()
            etag = current.headers.get("ETag")
            if not etag or hashlib.sha256(current.content).hexdigest() != expected_sha256:
                return False, new_sha
            headers["If-Match"] = etag
        resp = await self._client.put(self._obj_url(doc_key, eff), content=content.encode("utf-8"), headers=headers)
        if resp.status_code == 412:
            return False, new_sha
        resp.raise_for_status()
        return True, new_sha

    async def put_bytes(self, doc_key: str, data: bytes, *, ctx: TenantContext | None = None) -> None:
        resp = await self._client.put(
            self._obj_url(doc_key, ctx or get_tenant_context()), content=data,
            headers={**self._headers(), "Content-Type": "application/octet-stream"},
        )
        resp.raise_for_status()

    async def get_bytes(self, doc_key: str, *, ctx: TenantContext | None = None) -> bytes | None:
        resp = await self._client.get(
            self._obj_url(doc_key, ctx or get_tenant_context()), headers=self._headers(),
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.content

    async def _objects(self, prefix: str, ctx: TenantContext) -> AsyncIterator[tuple[str, int | None]]:
        scope = f"{ctx.tenant_id}/{ctx.user_id}/"
        prefix = prefix.lstrip("/")
        params = {"list-type": "2", "prefix": scope + prefix}
        while True:
            resp = await self._client.get(
                f"{self.endpoint_url}/{self.bucket}", params=params, headers=self._headers(),
            )
            resp.raise_for_status()
            if resp.content.lstrip().startswith(b"<"):
                # Native ListObjectsV2 includes the full key and original byte length.
                root = ElementTree.fromstring(resp.content)
                for item in root.findall("{*}Contents"):
                    key = item.findtext("{*}Key", "")
                    if key.startswith(scope + prefix):
                        yield key[len(scope):], int(item.findtext("{*}Size", "0"))
                token = root.findtext("{*}NextContinuationToken")
            else:
                # Existing HTTP gateways may instead emit JSON with relative keys.
                data = resp.json()
                for key in data.get("keys", []):
                    relative = key.removeprefix(scope)
                    if relative.startswith(prefix):
                        yield relative, None
                token = data.get("next_token")
            if not token:
                return
            if token == params.get("continuation-token"):
                raise RuntimeError("Repeated object listing cursor")
            params["continuation-token"] = token

    async def list_keys(self, prefix: str = "", *, ctx: TenantContext | None = None) -> list[str]:
        return [key async for key, _ in self._objects(prefix, ctx or get_tenant_context())]

    async def list_sizes(self, prefix: str, *, ctx: TenantContext | None = None) -> dict[str, int]:
        eff = ctx or get_tenant_context()
        sizes: dict[str, int] = {}
        async for key, size in self._objects(prefix, eff):
            if size is None:
                response = await self._client.head(self._obj_url(key, eff), headers=self._headers())
                if response.status_code == 404:
                    continue
                if response.is_success and "content-length" in response.headers:
                    size = int(response.headers["content-length"])
                else:
                    content = await self.get_bytes(key, ctx=eff)
                    if content is None:
                        continue
                    size = len(content)
            sizes[key] = size
        return sizes

    async def delete_key(self, doc_key: str, *, ctx: TenantContext | None = None) -> bool:
        eff = ctx or get_tenant_context()
        resp = await self._client.delete(self._obj_url(doc_key, eff), headers=self._headers())
        return resp.status_code in (200, 204)

    async def close(self) -> None:
        await self._client.aclose()


def create_artifact_store(
    cfg: Settings, db: DatabaseManager, *, local_fallback_dir: Path | None = None,
) -> DatabaseArtifactStore | S3CompatibleArtifactStore:
    if cfg.aegis_artifact_backend == "s3":
        return S3CompatibleArtifactStore(
            endpoint_url=cfg.aegis_s3_endpoint_url,
            bucket=cfg.aegis_s3_bucket,
            bearer_token=cfg.aegis_s3_secret_key,
        )
    return DatabaseArtifactStore(db=db, local_fallback_dir=local_fallback_dir)
