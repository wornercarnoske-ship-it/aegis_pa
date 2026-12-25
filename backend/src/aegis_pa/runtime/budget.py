from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import wraps

from sqlalchemy import delete, func, or_, select, update

from aegis_pa.db.models import RunExecutionRecord, UsageEntryRecord
from aegis_pa.tenancy import get_tenant_context

current_budget: ContextVar[str] = ContextVar("pa_budget_id", default="")
reservation: ContextVar[str] = ContextVar("pa_reservation", default="")


class BudgetExceeded(RuntimeError):
    pass


@contextmanager
def budget_scope(key):
    token = current_budget.set(key)
    try:
        yield
    finally:
        current_budget.reset(token)


async def totals(db, key, *, include_pending=False):
    entry = UsageEntryRecord
    owner = get_tenant_context()
    live = entry.status == "ok"
    if include_pending:
        live = or_(live, (entry.status == "reserved") &
                   (entry.created_at > datetime.now(UTC) - timedelta(minutes=10)))
    row = (await db.execute(select(
        func.sum(entry.prompt_tokens), func.sum(entry.completion_tokens),
        func.sum(entry.cached_tokens), func.sum(entry.cost_usd)
    ).where(entry.tenant_id == owner.tenant_id, entry.user_id == owner.user_id,
            entry.budget_id == key, live))).one()
    return tuple(v or 0 for v in row)


async def reserve(router, key, kwargs):
    from aegis_pa.llm.router import estimate_cost_usd
    from aegis_pa.runtime.context_projector import ContextProjector

    owner = get_tenant_context()
    config = router.settings
    prompt = kwargs.get("task_prompt") or json.dumps(
        [kwargs.get("messages"), kwargs.get("tools")], ensure_ascii=False)
    tokens = ContextProjector._estimate_tokens(prompt)
    output = kwargs.get("max_tokens", 32 if "task_prompt" in kwargs else 2048)
    model = kwargs.get("model_override") or config.model_main_name
    cost = estimate_cost_usd(model, tokens, output, 0)
    rid = uuid.uuid4().hex
    async with router.db.session() as db:
        # 锁逻辑任务根记录，避免并行分支同时拿走同一份余额。
        root = RunExecutionRecord
        where = (root.run_id == key, root.tenant_id == owner.tenant_id, root.user_id == owner.user_id)
        if not router.db.is_postgres:
            await db.execute(update(root).where(*where).values(step=root.step))
        parent = await db.scalar(select(root).where(*where).with_for_update())
        if not parent or parent.status == "CANCELLED":
            raise BudgetExceeded("cancelled")
        used, generated, _, charged = await totals(db, key, include_pending=True)
        if used + generated + tokens + output > config.harness_max_tokens_per_run:
            raise BudgetExceeded("token_budget_exceeded")
        if charged + cost > config.harness_max_cost_usd_per_run:
            raise BudgetExceeded("cost_budget_exceeded")
        db.add(UsageEntryRecord(
            id=rid, tenant_id=owner.tenant_id, user_id=owner.user_id, budget_id=key,
            session_id=kwargs.get("session_id", parent.session_id), run_id=kwargs.get("run_id", key),
            model=model, prompt_tokens=tokens, completion_tokens=output, cost_usd=cost, status="reserved",
        ))
    return rid


def budgeted(method):
    @wraps(method)
    async def call(router, *args, **kwargs):
        key = current_budget.get()
        if not key:
            return await method(router, *args, **kwargs)
        rid = await reserve(router, key, kwargs)
        token = reservation.set(rid)
        try:
            return await method(router, *args, **kwargs)
        finally:
            reservation.reset(token)
            async with router.db.session() as db:
                await db.execute(delete(UsageEntryRecord).where(
                    UsageEntryRecord.id == rid, UsageEntryRecord.status == "reserved"))
    return call
