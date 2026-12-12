from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from sqlalchemy import update

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import ActionExecutionRecord
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)


async def renew_action_lease(db: DatabaseManager, action_id: str, owner: str) -> bool:
    ctx = get_tenant_context()
    action = ActionExecutionRecord
    async with db.session() as sess:
        result = await sess.execute(
            update(action)
            .where(
                action.tenant_id == ctx.tenant_id,
                action.user_id == ctx.user_id,
                action.action_id == action_id,
                action.status == "EXECUTING",
                action.owner_instance_id == owner,
            )
            .values(heartbeat_at=datetime.now(UTC))
        )
        return result.rowcount == 1


@asynccontextmanager
async def maintain_action_lease(
    db: DatabaseManager, action_id: str, owner: str
) -> AsyncIterator[None]:
    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(2)
            try:
                if not await renew_action_lease(db, action_id, owner):
                    return
            except Exception:
                logger.warning(
                    "Failed to renew action lease %s, retrying", action_id, exc_info=True
                )

    task = asyncio.create_task(heartbeat())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
