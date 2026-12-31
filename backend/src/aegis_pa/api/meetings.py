"""Authenticated read-only access to meeting history and pre-migration Markdown."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime

from aegis_pa.api.auth import require_local_auth
from aegis_pa.api.journal import get_journal
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.memory.markdown_memory import INDEX, STATE, parse_state, readable_path
from aegis_pa.memory.meeting_history import MeetingUnavailable, meeting_detail, meeting_list


async def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        yield
    except MeetingUnavailable:
        raise HTTPException(503, "会议历史服务暂时不可用") from None


router = APIRouter(
    prefix="/api/memory", dependencies=[Depends(require_local_auth), Depends(private)]
)


@router.get("/meetings")
async def meetings(
    q: str = Query("", max_length=128),
    start: AwareDatetime | None = None,
    end: AwareDatetime | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    j=Depends(get_journal),
):
    return await meeting_list(j, q=q, start=start, end=end, offset=offset, limit=limit)


@router.get("/meetings/{key}")
async def detail(
    key: str,
    q: str = Query("", max_length=128),
    speaker: Literal["self", "other", "unknown"] | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
    revision: int | None = Query(None, ge=1),
    j=Depends(get_journal),
):
    return await meeting_detail(
        j, key, q=q, speaker=speaker, offset=offset, limit=limit, revision=revision
    )


@router.get("/legacy")
async def legacy(path: str = "", j=Depends(get_journal)):
    store = DatabaseArtifactStore(j.db)
    key = INDEX if not path or path == INDEX else readable_path(path)
    from aegis_pa.memory.notebook import PREVIOUS_INDEX,BOOK
    if key==INDEX and parse_state(await store.get_text(STATE)).get(BOOK):
        key=PREVIOUS_INDEX
    docs = await store.get_texts((key, STATE))
    if parse_state(docs.get(STATE))["review"]:
        raise HTTPException(409, "旧资料来源已变更，暂不可读。")
    if path:
        content = docs.get(key)
        if content is None:
            raise KeyError
        return {"content": content}
    paths = [INDEX] if docs.get(key) else []
    for prefix in ("topics/", "archive/"):
        for key in await store.list_keys(prefix):
            try:
                paths.append(readable_path(key))
            except ValueError:
                continue
    return {"items": sorted(paths)}
