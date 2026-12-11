from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, runtime_checkable

import httpx
from sqlalchemy import delete, select, update

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import TenantDocumentRecord
from aegis_pa.tenancy import TenantContext, get_tenant_context

logger = logging.getLogger(__name__)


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

    async def delete_key(self, doc_key: str, *, ctx: TenantContext | None = None) -> bool: ...


def _doc_pk(ctx: TenantContext, doc_key: str) -> str:
    clean_key = doc_key.lstrip("/")[:200]
    raw = f"{ctx.tenant_id}:{ctx.user_id}:{clean_key}"
    if len(raw) <= 300:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{ctx.tenant_id}:{ctx.user_id}:{clean_key[:140]}:{digest}"


class DatabaseArtifactStore:
    """Stateless DB-backed artifact store shared identically across all API & Worker pods.

    Eliminates single-host local filesystem dependency so any pod can project profiles,
    read spilled tool outputs, or analyze uploaded files for any tenant.
    """

    def __init__(self, db: DatabaseManager, *, local_fallback_dir: Path | None = None) -> None:
        self.db = db
        self.local_fallback_dir = local_fallback_dir

    async def get_text(self, doc_key: str, *, ctx: TenantContext | None = None) -> str | None:
        eff = ctx or get_tenant_context()
        pk = _doc_pk(eff, doc_key)
        async with self.db.session(tenant_id=eff.tenant_id, user_id=eff.user_id) as sess:
            rec = await sess.get(TenantDocumentRecord, pk)
            if rec is not None:
                return rec.content
        if self.local_fallback_dir is not None and eff.is_default:
            p = (self.local_fallback_dir / doc_key).resolve()
            try:
                if p.is_file() and str(p).startswith(str(self.local_fallback_dir.resolve())):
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

        async with self.db.session(tenant_id=eff.tenant_id, user_id=eff.user_id) as sess:
            rec = await sess.get(TenantDocumentRecord, pk)
            if rec is None:
                if expected_sha256:
                    # Caller expected an existing document hash, yet document does not exist
                    return False, new_sha
                sess.add(
                    TenantDocumentRecord(
                        id=pk,
                        tenant_id=eff.tenant_id,
                        user_id=eff.user_id,
                        doc_key=doc_key[:200],
                        content=content,
                        content_type=content_type,
                        sha256=new_sha,
                        version=1,
                        created_at=now_utc,
                        updated_at=now_utc,
                    )
                )
                return True, new_sha

            if expected_sha256 is not None:
                res = await sess.execute(
                    update(TenantDocumentRecord)
                    .where(
                        TenantDocumentRecord.id == pk,
                        TenantDocumentRecord.sha256 == expected_sha256,
                    )
                    .values(
                        content=content,
                        content_type=content_type,
                        sha256=new_sha,
                        version=rec.version + 1,
                        updated_at=now_utc,
                    )
                )
                return (res.rowcount or 0) == 1, new_sha

            rec.content = content
            rec.content_type = content_type
            rec.sha256 = new_sha
            rec.version = rec.version + 1
            rec.updated_at = now_utc
            await sess.flush()
            return True, new_sha

    async def list_keys(self, prefix: str = "", *, ctx: TenantContext | None = None) -> list[str]:
        eff = ctx or get_tenant_context()
        async with self.db.session(tenant_id=eff.tenant_id, user_id=eff.user_id) as sess:
            stmt = select(TenantDocumentRecord.doc_key).where(
                TenantDocumentRecord.tenant_id == eff.tenant_id,
                TenantDocumentRecord.user_id == eff.user_id,
            )
            if prefix:
                stmt = stmt.where(TenantDocumentRecord.doc_key.like(f"{prefix}%"))
            rows = (await sess.execute(stmt.order_by(TenantDocumentRecord.doc_key))).all()
            return [str(r[0]) for r in rows]

    async def delete_key(self, doc_key: str, *, ctx: TenantContext | None = None) -> bool:
        eff = ctx or get_tenant_context()
        pk = _doc_pk(eff, doc_key)
        async with self.db.session(tenant_id=eff.tenant_id, user_id=eff.user_id) as sess:
            res = await sess.execute(
                delete(TenantDocumentRecord).where(
                    TenantDocumentRecord.id == pk,
                    TenantDocumentRecord.tenant_id == eff.tenant_id,
                    TenantDocumentRecord.user_id == eff.user_id,
                )
            )
            return (res.rowcount or 0) > 0


class S3CompatibleArtifactStore:
    """S3-compatible HTTP object store adapter (MinIO / AWS S3 / Aliyun OSS presigned or gateway endpoint)."""

    def __init__(self, *, endpoint_url: str, bucket: str, bearer_token: str = "") -> None:
        if not endpoint_url or not bucket:
            raise ValueError("S3CompatibleArtifactStore requires non-empty endpoint_url and bucket")
        self.endpoint_url = endpoint_url.rstrip("/")
        self.bucket = bucket
        self.bearer_token = bearer_token
        self._client = httpx.AsyncClient(timeout=15.0)

    def _obj_url(self, doc_key: str, ctx: TenantContext) -> str:
        clean = doc_key.lstrip("/")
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
        if expected_sha256:
            headers["If-Match"] = expected_sha256
        resp = await self._client.put(self._obj_url(doc_key, eff), content=content.encode("utf-8"), headers=headers)
        if resp.status_code == 412:
            return False, new_sha
        resp.raise_for_status()
        return True, new_sha

    async def list_keys(self, prefix: str = "", *, ctx: TenantContext | None = None) -> list[str]:
        eff = ctx or get_tenant_context()
        resp = await self._client.get(
            f"{self.endpoint_url}/{self.bucket}",
            params={"prefix": f"{eff.tenant_id}/{eff.user_id}/{prefix.lstrip('/')}"},
            headers=self._headers(),
        )
        if resp.status_code != 200:
            return []
        try:
            data = resp.json()
            return list(data.get("keys") or [])
        except Exception:
            return []

    async def delete_key(self, doc_key: str, *, ctx: TenantContext | None = None) -> bool:
        eff = ctx or get_tenant_context()
        resp = await self._client.delete(self._obj_url(doc_key, eff), headers=self._headers())
        return resp.status_code in (200, 204)

    async def close(self) -> None:
        await self._client.aclose()
