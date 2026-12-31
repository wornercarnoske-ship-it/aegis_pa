from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from sqlalchemy.exc import IntegrityError

from aegis_pa.api.auth import require_local_auth
from aegis_pa.memory.assistant import ask
from aegis_pa.memory.model import ModelUnavailable
from aegis_pa.memory.common import Conflict
from aegis_pa.memory.contracts import (
    Filter,
    ImportPage,
    Item,
    ItemQuery,
    Page,
    PersonalRequest,
    Preference,
    Schedule,
    SkillRun,
    Workflow,
)
from aegis_pa.memory.contracts import Query as Search
from aegis_pa.memory.journal import Journal
from aegis_pa.tenancy import get_tenant_context


async def get_journal(request: Request):
    try:
        yield request.app.state.journal
    except ModelUnavailable:
        raise HTTPException(503,"暂时无法核实个人资料。") from None
    except PermissionError:
        raise HTTPException(403, "请先授权对应账户") from None
    except TimeoutError:
        raise HTTPException(504, "查询超时") from None
    except KeyError:
        raise HTTPException(404, "记录不可用") from None
    except (IntegrityError, Conflict):
        raise HTTPException(409, "版本冲突或状态已更改") from None
    except ValueError:
        raise HTTPException(422, "记忆参数无效") from None


router = APIRouter(prefix="/api/memory", dependencies=[Depends(require_local_auth)])
service = Depends(get_journal)


@router.post("/sources/import")
async def import_source(payload: ImportPage, request: Request, j: Journal = service):
    if (
        not request.app.state.settings.aegis_enterprise_mode
        or payload.owner != get_tenant_context().user_id
        or payload.owner.lower() in ("unknown", "none", "null")
    ):
        raise HTTPException(403, "需要匹配的已认证用户")
    return await j.archive.ingest(payload.page)


@router.post("/sources/pages")
async def ingest(payload: Page, j: Journal = service):
    return await j.archive.ingest(payload)


@router.post("/sources/list")
async def sources(
    payload: Filter,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    j: Journal = service,
):
    return {
        **await j.archive.catalog(payload, offset, limit),
        "coverage": await j.archive.coverage(payload),
    }


@router.delete("/sources/{key}")
async def revoke(key: str, j: Journal = service):
    return await j.archive.revoke(key)


@router.post("/segments/search")
async def search(payload: Search, j: Journal = service):
    return {**await j.retrieval.search(payload), "coverage": await j.archive.coverage(payload)}


@router.get("/evidence/{key}")
async def evidence(key: str, j: Journal = service):
    return await j.archive.evidence(key)


@router.get("/jobs")
async def jobs(j: Journal = service):
    return await j.jobs()


@router.post("/jobs/{key}/retry")
async def retry(key: str, extract: bool = False, j: Journal = service):
    await j.retry(key, extract)
    return {"accepted": True}


@router.post("/preferences")
async def write(payload: Preference, candidate: bool = False, j: Journal = service):
    return await j.profiles.write(payload, candidate=candidate)


@router.get("/preferences")
async def preferences(
    context: str = "default", history: bool = False, key: str | None = None, j: Journal = service
):
    return await j.profiles.list(context, history, key)


@router.post("/preferences/{key}/confirm")
async def confirm(key: str, unit: str | None = None, j: Journal = service):
    return await j.profiles.confirm(key, unit=unit)


@router.delete("/preferences/{key}")
async def forget(key: str, j: Journal = service):
    await j.profiles.forget(key)
    return {"deleted": True}


@router.post("/events")
async def create_event(payload: Item, candidate: bool = False, j: Journal = service):
    return await j.items.write(payload, candidate=candidate)


@router.post("/events/list")
async def events(payload: ItemQuery, j: Journal = service):
    return {**await j.items.query(payload), "coverage": await j.archive.coverage(payload)}


@router.post("/events/{key}/confirm")
async def confirm_item(
    key: str,
    item_key: str | None = Query(None, min_length=1, max_length=160),
    actor: str | None = Query(None, min_length=1, max_length=100),
    j: Journal = service,
):
    return await j.items.confirm(key, item_key=item_key, actor=actor)


@router.delete("/events/{key}")
async def dismiss_item(key: str, j: Journal = service):
    await j.items.dismiss(key)
    return {"deleted": True}


@router.get("/skills")
async def skills(j: Journal = service):
    return await j.skills.versions()


@router.post("/skills")
async def draft(payload: Workflow, j: Journal = service):
    return await j.skills.draft(payload)


@router.post("/skills/{key}/publish")
async def publish(key: str, j: Journal = service):
    return await j.skills.publish(key)


@router.post("/skills/{key}/disable")
async def disable(key: str, j: Journal = service):
    return await j.skills.publish(key, False)


@router.post("/skills/{key}/schedule")
async def schedule(key: str, payload: Schedule, j: Journal = service):
    return await j.skills.schedule(key, payload)


@router.post("/skills/{key}/run")
async def run_skill(key: str, payload: SkillRun, j: Journal = service):
    return await j.skills.execute(key, payload)


@router.post("/skills/propose")
async def proposal(
    instruction: str = Body(embed=True, min_length=2, max_length=800), j: Journal = service
):
    return await j.skills.propose(instruction)


@router.get("/notices/count")
async def unread(j: Journal = service):
    return {"count": await j.skills.unread()}


@router.get("/notices")
async def notices(j: Journal = service):
    return await j.skills.inbox()


@router.post("/notices/{key}/ack")
async def ack(key: str, j: Journal = service):
    return await j.skills.ack(key)


@router.post("/ask")
async def answer(payload: PersonalRequest, j: Journal = service):
    async with asyncio.timeout(j.settings.harness_default_deadline_ms / 1000):
        return await ask(j, payload)
