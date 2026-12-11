from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import DeliveryOutboxRecord, TurnIdempotencyRecord
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.tenancy import TenantContext, get_tenant_context, scoped_key

logger = logging.getLogger(__name__)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


class TurnIdempotencyManager:
    """Turn-level message_id deduplication preventing duplicate task spawns or duplicate replies on retries."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    async def claim_or_get(
        self,
        *,
        session_id: str,
        message_id: str,
        tenant: TenantContext | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically claim `message_id`. Returns `(record_dict, is_duplicate)`."""
        ctx = tenant or get_tenant_context()
        pk = scoped_key(f"msg:{message_id}", ctx)
        rec = TurnIdempotencyRecord(
            id=pk,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=session_id,
            message_id=message_id,
            status="IN_PROGRESS",
        )
        try:
            async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                sess.add(rec)
                await sess.flush()
                return self._to_dict(rec), False
        except IntegrityError:
            async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                existing = await sess.get(TurnIdempotencyRecord, pk)
                if existing is None:
                    raise
                return self._to_dict(existing), True

    async def complete(
        self,
        *,
        message_id: str,
        run_id: str,
        response: dict[str, Any],
        task_session_id: str | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        pk = scoped_key(f"msg:{message_id}", ctx)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = await sess.get(TurnIdempotencyRecord, pk)
            if rec is None:
                return None
            rec.status = "COMPLETED"
            rec.run_id = run_id
            rec.task_session_id = task_session_id
            rec.response_json = json.dumps(response, ensure_ascii=False, default=str)
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            return self._to_dict(rec)

    async def fail(
        self,
        *,
        message_id: str,
        error: str,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        pk = scoped_key(f"msg:{message_id}", ctx)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = await sess.get(TurnIdempotencyRecord, pk)
            if rec is None:
                return None
            rec.status = "FAILED"
            rec.response_json = json.dumps({"error": error[:500]}, ensure_ascii=False)
            rec.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            return self._to_dict(rec)

    @staticmethod
    def _to_dict(rec: TurnIdempotencyRecord) -> dict[str, Any]:
        return {
            "id": rec.id,
            "tenant_id": rec.tenant_id,
            "user_id": rec.user_id,
            "session_id": rec.session_id,
            "message_id": rec.message_id,
            "status": rec.status,
            "run_id": rec.run_id,
            "task_session_id": rec.task_session_id,
            "response": json.loads(rec.response_json) if rec.response_json else None,
            "created_at": _iso(rec.created_at),
            "updated_at": _iso(rec.updated_at),
        }


class DeliveryOutboxManager:
    """Reliable multi-channel result delivery outbox.

    Delivery semantics:
    1. Primary online -> push live over Redis stream/SSE & mark `DELIVERED_PRIMARY`.
    2. Primary offline -> automatically route to secondary fallback channel & mark `FALLBACK_SECONDARY`.
    3. Primary reconnect -> replay ONLY unacknowledged items (deduplicated by `delivery_id`),
       skipping query-type items already acked on secondary so users never receive duplicates.
    """

    def __init__(self, db: DatabaseManager, redis_cp: RedisControlPlane) -> None:
        self.db = db
        self.redis_cp = redis_cp
        self._online_sessions: set[str] = set()

    def set_primary_online(self, session_id: str, online: bool) -> None:
        if online:
            self._online_sessions.add(session_id)
        else:
            self._online_sessions.discard(session_id)

    def is_primary_online(self, session_id: str) -> bool:
        if session_id in self._online_sessions:
            return True
        # Also detect live local SSE subscribers on the multiplexer
        subs = getattr(self.redis_cp, "_local_subscribers", {})
        if session_id in subs and len(subs[session_id]) > 0:
            return True
        return False

    async def enqueue_delivery(
        self,
        *,
        session_id: str,
        source_session_id: str,
        kind: str,
        title: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        primary_online: bool | None = None,
        delivery_id: str | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        ctx = tenant or get_tenant_context()
        did = delivery_id or f"dlv_{uuid.uuid4().hex[:12]}"
        online = self.is_primary_online(session_id) if primary_online is None else bool(primary_online)

        status = "DELIVERED_PRIMARY" if online else "FALLBACK_SECONDARY"
        delivered_channel = "primary" if online else "secondary"
        rec = DeliveryOutboxRecord(
            delivery_id=did,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=session_id,
            source_session_id=source_session_id,
            kind=kind,
            title=title[:200],
            summary=summary,
            payload_json=json.dumps(payload or {}, ensure_ascii=False, default=str),
            status=status,
            primary_channel="primary",
            delivered_channel=delivered_channel,
            attempts=1,
        )
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            existing = await sess.get(DeliveryOutboxRecord, did)
            if existing is not None:
                return self._to_dict(existing)
            sess.add(rec)
            await sess.flush()
            out = self._to_dict(rec)

        event_type = "delivery_push" if online else "delivery_fallback_secondary"
        await self.redis_cp.publish_event(
            session_id,
            event_type,
            {"delivery": out},
        )
        return out

    async def ack_delivery(
        self,
        delivery_id: str,
        *,
        channel: str = "primary",
        tenant: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(DeliveryOutboxRecord).where(
                        DeliveryOutboxRecord.delivery_id == delivery_id,
                        DeliveryOutboxRecord.tenant_id == ctx.tenant_id,
                        DeliveryOutboxRecord.user_id == ctx.user_id,
                    )
                )
            ).scalar_one_or_none()
            if rec is None:
                return None
            if rec.status != "ACKED":
                rec.status = "ACKED"
                rec.delivered_channel = channel or rec.delivered_channel
                rec.acked_at = datetime.now(timezone.utc)
                rec.updated_at = datetime.now(timezone.utc)
                await sess.flush()
            return self._to_dict(rec)

    async def replay_unacked_on_reconnect(
        self,
        session_id: str,
        *,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        """Replay unacknowledged deliveries when the primary client reconnects (zero duplicates)."""
        ctx = tenant or get_tenant_context()
        self.set_primary_online(session_id, True)
        replayed: list[dict[str, Any]] = []
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rows = (
                await sess.execute(
                    select(DeliveryOutboxRecord)
                    .where(
                        DeliveryOutboxRecord.session_id == session_id,
                        DeliveryOutboxRecord.tenant_id == ctx.tenant_id,
                        DeliveryOutboxRecord.user_id == ctx.user_id,
                        DeliveryOutboxRecord.status.in_(("PENDING", "FALLBACK_SECONDARY")),
                    )
                    .order_by(DeliveryOutboxRecord.created_at.asc())
                )
            ).scalars().all()
            for rec in rows:
                rec.status = "DELIVERED_PRIMARY"
                rec.delivered_channel = "primary_replay"
                rec.attempts = int(rec.attempts or 0) + 1
                rec.updated_at = datetime.now(timezone.utc)
                replayed.append(self._to_dict(rec))
            await sess.flush()

        for item in replayed:
            await self.redis_cp.publish_event(
                session_id,
                "delivery_replay",
                {"delivery": item},
            )
        return replayed

    async def list_deliveries(
        self,
        *,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        tenant: TenantContext | None = None,
    ) -> list[dict[str, Any]]:
        ctx = tenant or get_tenant_context()
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            stmt = select(DeliveryOutboxRecord).where(
                DeliveryOutboxRecord.tenant_id == ctx.tenant_id,
                DeliveryOutboxRecord.user_id == ctx.user_id,
            )
            if session_id:
                stmt = stmt.where(DeliveryOutboxRecord.session_id == session_id)
            if status:
                stmt = stmt.where(DeliveryOutboxRecord.status == status)
            rows = (
                await sess.execute(stmt.order_by(desc(DeliveryOutboxRecord.created_at)).limit(limit))
            ).scalars().all()
            return [self._to_dict(r) for r in rows]

    @staticmethod
    def _to_dict(rec: DeliveryOutboxRecord) -> dict[str, Any]:
        return {
            "delivery_id": rec.delivery_id,
            "tenant_id": rec.tenant_id,
            "user_id": rec.user_id,
            "session_id": rec.session_id,
            "source_session_id": rec.source_session_id,
            "kind": rec.kind,
            "title": rec.title,
            "summary": rec.summary,
            "payload": json.loads(rec.payload_json) if rec.payload_json else {},
            "status": rec.status,
            "primary_channel": rec.primary_channel,
            "delivered_channel": rec.delivered_channel,
            "attempts": rec.attempts,
            "created_at": _iso(rec.created_at),
            "updated_at": _iso(rec.updated_at),
            "acked_at": _iso(rec.acked_at),
        }
