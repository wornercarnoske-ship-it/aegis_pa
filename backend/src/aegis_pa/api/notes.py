from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime

from aegis_pa.api.auth import require_local_auth
from aegis_pa.memory.common import Conflict
from aegis_pa.memory.notes import Category, ChangeNote, CreateNote, Notes, Status

router = APIRouter(prefix="/api/memory/notes", dependencies=[Depends(require_local_auth)])


async def get_notes(request: Request, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        yield Notes(request.app.state.db, journal=request.app.state.journal)
    except KeyError:
        raise HTTPException(404, "记录不可用") from None
    except Conflict:
        raise HTTPException(409, "记事已更改，请刷新后重试") from None
    except ValueError:
        raise HTTPException(422, "请检查记事参数或移除敏感内容") from None


service = Depends(get_notes)


@router.post("")
async def create(payload: CreateNote, notes: Notes = service):
    return await notes.create(payload)


@router.get("")
async def list_notes(
    q: str = Query("", max_length=256),
    category: Category | None = None,
    status: Status = "active",
    start: AwareDatetime | None = None,
    end: AwareDatetime | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    notes: Notes = service,
):
    return await notes.list(
        q=q, category=category, status=status, start=start, end=end, offset=offset, limit=limit
    )


@router.get("/{key}")
async def get(key: str, notes: Notes = service):
    return await notes.get(key)


@router.patch("/{key}")
async def edit(key: str, payload: ChangeNote, notes: Notes = service):
    return await notes.edit(key, payload)


@router.delete("/{key}")
async def forget(key: str, notes: Notes = service):
    return await notes.delete(key)
