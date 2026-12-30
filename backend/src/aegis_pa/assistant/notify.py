from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import or_, select, update

from aegis_pa.db.models import DeliveryOutboxRecord as Delivery
from aegis_pa.harness.facts import preview
from aegis_pa.harness.safety import redact_sensitive_text
from aegis_pa.tenancy import TenantContext, tenant_scope

logger = logging.getLogger(__name__)


async def push_pending(state, client):
    """A short PG lease keeps concurrent gateway instances from claiming the same rows."""
    cfg = state.settings
    if not cfg.assistant_notify_url or len(cfg.assistant_secret) < 32:
        return
    now = datetime.now(UTC)
    eligible = (
        Delivery.tenant_id == cfg.assistant_tenant,
        Delivery.primary_channel == "glasses",
        Delivery.status != "ACKED",
        or_(Delivery.attempts == 0, Delivery.updated_at < now - timedelta(seconds=15)),
    )
    async with state.db.admin_session() as db:
        rows = (
            await db.scalars(
                select(Delivery)
                .where(*eligible)
                .order_by(Delivery.updated_at)
                .limit(8)
                .with_for_update(skip_locked=True)
            )
        ).all()
        batch = []
        for row in rows:
            reserved = await db.execute(
                update(Delivery)
                .where(
                    Delivery.delivery_id == row.delivery_id,
                    *eligible,
                )
                .values(updated_at=now, attempts=Delivery.attempts + 1)
                .execution_options(synchronize_session=False)
            )
            if reserved.rowcount:
                batch.append(
                    (
                        row.delivery_id,
                        row.user_id,
                        row.source_session_id,
                        row.kind,
                        row.summary,
                        row.payload_json,
                    )
                )

    async def send(item):
        did, uid, task, kind, text, payload = item
        try:
            if json.loads(payload).get("task_status") == "WAITING_APPROVAL":
                kind = "approval_needed"
            headers = {
                "Authorization": "Bearer " + cfg.assistant_secret,
                "X-Halliday-User-Id": uid,
                "X-Halliday-Tenant-Id": cfg.assistant_tenant,
            }
            async with asyncio.timeout(4):
                response = await client.post(
                    cfg.assistant_notify_url,
                    headers=headers,
                    json={
                        "delivery_id": did,
                        "task_id": task,
                        "type": kind,
                        "text": redact_sensitive_text(preview(text))[0][:300],
                    },
                )
                if response.status_code == 200 and response.json().get("delivered") is True:
                    with tenant_scope(TenantContext(tenant_id=cfg.assistant_tenant, user_id=uid)):
                        await state.delivery_outbox.ack_delivery(did, channel="glasses")
        except (httpx.HTTPError, ValueError, AttributeError, TimeoutError) as exc:
            logger.info("Notification pending retry (%s)", type(exc).__name__)

    await asyncio.gather(*(send(item) for item in batch))


async def notify_forever(state):
    async with httpx.AsyncClient(trust_env=False, timeout=3.0) as client:
        while True:
            try:
                await push_pending(state, client)
            except Exception as exc:
                logger.warning("Could not dispatch voice outbox (%s)", type(exc).__name__)
            await asyncio.sleep(1)
