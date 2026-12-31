from __future__ import annotations

import hashlib
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field

from aegis_pa.api.auth import require_local_auth
from aegis_pa.memory.assistant import ask
from aegis_pa.memory.model import ModelUnavailable
from aegis_pa.memory.common import Conflict
from aegis_pa.memory.contracts import Contract, PersonalRequest
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.tenancy import get_tenant_context, tenant_scope

router = APIRouter(prefix="/api")


class ReadRequest(Contract):
    user_id: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1, max_length=2000)
    language: str = Field(pattern=r"^[a-zA-Z-]{2,20}$", default="zh-CN")
    mode: Literal[
        "auto",
        "team",
        "dialog",
        "calendar",
        "email",
        "open",
        "decisions",
        "history",
        "preferences",
        "statistics",
        "voice",
    ] = "auto"
    session_id: str = Field(default="", max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    raw: bool = False


def _key(grant):
    return "delegated_read:" + hashlib.sha256(grant.encode()).hexdigest()


def _service_secret(request):
    settings = request.app.state.settings
    secret = settings.memory_delegation_secret
    if (
        len(secret) < 32
        or not settings.aegis_enterprise_mode
        or len(settings.aegis_session_secret) < 32
    ):
        raise HTTPException(404, "Integration disabled")
    return secret


@router.post("/memory/delegations", dependencies=[Depends(require_local_auth)])
async def delegate(request: Request, response: Response):
    _service_secret(request)
    ctx = get_tenant_context()
    grant = secrets.token_urlsafe(32)
    await request.app.state.redis_cp.cache_set(_key(grant), ctx.to_dict(), ttl_seconds=300)
    response.headers["Cache-Control"] = "no-store"
    return {"grant": grant, "expires_in": 300}


@router.post("/memory/delegated-read")
async def delegated_read(p: ReadRequest, request: Request, response: Response):
    state = request.app.state
    secret = _service_secret(request)
    if not secrets.compare_digest(
        request.headers.get("authorization", "").encode(), ("Bearer " + secret).encode()
    ):
        raise HTTPException(401, "Unauthorized")
    grant = request.headers.get("X-Aegis-Read-Grant", "")
    if not grant or len(grant) > 128:
        raise HTTPException(403, "User grant required")
    deadlines = request.headers.getlist("X-Halliday-Deadline-Ms")
    if (
        len(deadlines) != 1
        or not deadlines[0].isascii()
        or not deadlines[0].isdigit()
        or len(deadlines[0]) > 6
    ):
        raise HTTPException(400, "Invalid deadline")
    remaining = int(deadlines[0])
    if remaining > 600000:
        raise HTTPException(400, "Invalid deadline")
    response.headers["Cache-Control"] = "no-store"
    try:
        if remaining<=0:
            raise TimeoutError
        deadline = Deadline.start(remaining)
        async with deadline.timeout():
            ctx = await state.redis_cp.cache_get(_key(grant))
            if not ctx or ctx["user_id"] != p.user_id:
                raise HTTPException(
                    403,
                    "请重新授权后再查询个人资料。" if p.mode == "dialog" else "User grant denied",
                )
            with tenant_scope(**ctx):
                # A separate entry point. No worker reservation, unrestricted tool loop or MCP sync.
                result = await ask(
                    state.journal,
                    PersonalRequest(
                        query=p.query,
                        language=p.language,
                        mode=p.mode,
                        context="session:" + (p.session_id or p.request_id),
                    ),
                    synthesize=not p.raw,
                    run_id=p.request_id,
                    delegated=True,
                    deadline=deadline,
                    grant_key=_key(grant),
                )
                if await state.redis_cp.cache_get(_key(grant)) != ctx:
                    raise HTTPException(403, "User grant expired")
                return {
                    key: result[key]
                    for key in ("status", "answer", "coverage", "tokens", "source", "tool")
                    if key in result
                }
    except TimeoutError:
        raise HTTPException(
            504, "Request expired", headers={"X-Halliday-Deadline-Outcome": "caller_exhausted"}
        ) from None
    except ModelUnavailable:
        raise HTTPException(503,"暂时无法核实个人资料。") from None
    except PermissionError:
        raise HTTPException(
            403, "个人授权已失效，请重新授权。" if p.mode == "dialog" else "Account not connected"
        ) from None
    except (ValueError, Conflict, KeyError):
        raise HTTPException(409, "Read unavailable") from None
