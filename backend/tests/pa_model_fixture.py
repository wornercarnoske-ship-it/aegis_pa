"""Scripted tool contracts for offline integration tests only.

These responses exercise dispatch, isolation, evidence, expiry and persistence.
Intent/extraction quality is measured separately by evals/qwen_memory.py.
"""

import json
from unittest.mock import AsyncMock

from aegis_pa.llm.router import LLMResponse, LLMUsage


def reply(item):
    if isinstance(item, str):
        item = {"intent": "assistant", "capability": item}
    return LLMResponse(
        content=json.dumps(item, ensure_ascii=False),
        model="offline-contract",
        usage=LLMUsage(prompt_tokens=8, completion_tokens=4),
    )


def script(state, *items):
    responses = iter(items)

    async def answer(**kwargs):
        item = next(responses)
        if callable(item):
            item = item(kwargs)
        return reply(item)

    state.llm_router.stream_chat = AsyncMock(side_effect=answer)


def proposals(*pairs):
    data = {"items": [dict(source=1, key=k, value=v) for k, v in pairs]}
    return (data, data) if pairs else (data,)


def write(key, value):
    return ("memory", dict(op="set", key=key, value=value), dict(decision="allow"))


def read(*targets):
    return ("memory_read", dict(op="read", targets=list(targets)))


def add(value):
    return ("memory", dict(op="add", value=value))


def detail(field="summary", meeting=None, **kwargs):
    return ("meeting", dict(op="detail", field=field, meeting=meeting, **kwargs))


def commitments(item=None):
    return (*detail("commitments", item=item), {"lines": [1, 2]})


def bookmark(item):
    return ("memory_task", dict(op="meeting"), dict(op="detail", field="decisions", item=item))


BUDGET = ("memory", dict(op="budget_unit", value="700元"))


async def legacy_meeting(state, key, value):
    """Insert the historical data that revocation and migration tests exercise."""
    from sqlalchemy import select

    from aegis_pa.db.memory import Profile, Segment, owner
    from aegis_pa.memory.common import ident
    from aegis_pa.memory.profiles import Profiles

    async with state.db.session() as db:
        seg = await db.scalar(
            select(Segment).where(*Segment.scope(), Segment.excerpt.contains(value))
        )
        assert seg
        p = Profile(
            id=ident(),
            **owner(),
            fact_key=key,
            value=value,
            evidence_id=seg.id,
            context="default",
            status="candidate",
            origin="meeting",
        )
        await Profiles.record(db, p, candidate=True, method="migration")


def catalog_fixture(state, *decisions):
    """Feed legacy topic rendering tests structured plans, never infer from the input."""
    router = AsyncMock()
    plans = iter(decisions)

    async def answer(**kwargs):
        request = json.loads(kwargs["messages"][1]["content"])
        if "records" not in request:
            return await state.llm_router.stream_chat(**kwargs)
        rows = request["records"]
        plan = next(plans, [])
        items = []
        for i, props in enumerate(plan):
            if props is not None:
                row = rows[i]
                items.append(
                    dict(
                        {
                            "source": i + 1,
                            "name": row["project"] or "Work",
                            "key": "决定",
                            "text": row["text"],
                            "publish": True,
                        },
                        **props,
                    )
                )
        return reply(dict(items=items))

    router.stream_chat = answer
    state.dreaming.llm_router = router
