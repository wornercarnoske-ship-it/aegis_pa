from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from aegis_pa.api.auth import require_local_auth
from aegis_pa.connectors.mcp_client import MCPSchemaPinningError
from aegis_pa.memory import preference_dream
from aegis_pa.memory.common import Conflict
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)

m3_router = APIRouter(prefix="/api")


# ---- Schemas ----

class MemorySearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    top_k: int = Field(default=5, ge=1, le=20)
    include_superseded: bool = False


class DreamSelection(BaseModel, extra="forbid"):
    session_id: str | None = Field(default=None, min_length=1, max_length=64)


class DreamSettings(BaseModel, extra="forbid"):
    enabled: bool
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=96)


class CreateRoutineRequest(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    description: str = ""
    checks: list[dict[str, Any]] = Field(default_factory=list)
    summary_instruction: str = "简明汇总变动要点。"
    interval_minutes: int = Field(default=60, ge=5, le=10080)


class ToggleRoutineRequest(BaseModel):
    enabled: bool


class RunRoutineRequest(BaseModel):
    force_push: bool = False


class ConnectMCPRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    transport: Literal["stdio", "streamable_http"] = "stdio"
    command_or_url: str = Field(min_length=1, max_length=500)
    args: list[str] = Field(default_factory=list)
    allowed_tools: set[str] | None = None
    allow_initial_pin: bool = False


# ---- Memory & Dreaming ----

@m3_router.get("/memory/items", dependencies=[Depends(require_local_auth)])
async def list_memory_items(
    request: Request,
    status: str | None = Query(default=None),
    limit: int = Query(default=60, ge=1, le=200),
) -> dict[str, Any]:
    items = await request.app.state.memory_store.list_memories(status=status, limit=limit)
    return {
        "items": items,
        "embedding_backend": request.app.state.embeddings.backend_name,
    }


@m3_router.post("/memory/search", dependencies=[Depends(require_local_auth)])
async def search_memory_items(body: MemorySearchRequest, request: Request) -> dict[str, Any]:
    items = await request.app.state.memory_store.hybrid_search(
        body.query, top_k=body.top_k, include_superseded=body.include_superseded
    )
    return {"items": items, "embedding_backend": request.app.state.embeddings.backend_name}


@m3_router.get("/memory/dream/settings", dependencies=[Depends(require_local_auth)])
async def dream_settings(request: Request):
    return await preference_dream.settings(request.app.state.dreaming.artifacts)


@m3_router.put("/memory/dream/settings", dependencies=[Depends(require_local_auth)])
async def update_dream_settings(request: Request, body: DreamSettings):
    engine = request.app.state.dreaming
    if engine.db.personal_memory_mode != "direct":
        raise HTTPException(409, "旧版模式不支持按账号启用")
    try:
        return await preference_dream.configure(
            engine.db, engine.artifacts, enabled=body.enabled, timezone=body.timezone
        )
    except ValueError as exc:
        raise HTTPException(422, "请提供有效时区") from exc
    except Conflict as exc:
        raise HTTPException(409, "设置已变化，请刷新") from exc


@m3_router.post("/memory/dream", dependencies=[Depends(require_local_auth)])
async def trigger_dreaming(request: Request, body: DreamSelection | None = None) -> dict[str, Any]:
    from aegis_pa.memory.model import ModelUnavailable
    try:
        summary = await request.app.state.dreaming.run_consolidation(
            session_id=body.session_id if body else None
        )
    except ModelUnavailable as exc:
        raise HTTPException(503,"整理服务暂时不可用，本次没有推进进度。") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="记忆文件格式或容量校验失败，未提交变更") from exc
    return {"summary": summary}


@m3_router.get("/memory/dreams", dependencies=[Depends(require_local_auth)])
async def get_dreams_audit(request: Request) -> dict[str, Any]:
    return {"dreams_md": await request.app.state.dreaming.artifacts.get_text("DREAMS.md") or ""}


# ---- Proactive Routines ----

@m3_router.get("/routines", dependencies=[Depends(require_local_auth)])
async def list_routines(request: Request) -> dict[str, Any]:
    await request.app.state.routines.ensure_default_routines()
    items = await request.app.state.routines.list_routines()
    return {"routines": items}


@m3_router.post("/routines", dependencies=[Depends(require_local_auth)])
async def create_routine(body: CreateRoutineRequest, request: Request) -> dict[str, Any]:
    item = await request.app.state.routines.create_routine(
        name=body.name,
        description=body.description,
        checks=body.checks,
        summary_instruction=body.summary_instruction,
        interval_minutes=body.interval_minutes,
    )
    return {"routine": item}


@m3_router.post("/routines/{routine_id}/toggle", dependencies=[Depends(require_local_auth)])
async def toggle_routine(routine_id: str, body: ToggleRoutineRequest, request: Request) -> dict[str, Any]:
    try:
        item = await request.app.state.routines.set_enabled(routine_id, body.enabled)
    except KeyError:
        raise HTTPException(status_code=404, detail="Routine not found")
    return {"routine": item}


@m3_router.post("/routines/{routine_id}/run", dependencies=[Depends(require_local_auth)])
async def run_routine_now(routine_id: str, body: RunRoutineRequest, request: Request) -> dict[str, Any]:
    try:
        res = await request.app.state.routines.run_routine(routine_id, force_push=body.force_push)
    except KeyError:
        raise HTTPException(status_code=404, detail="Routine not found")
    return {"result": res}


# ---- MCP Servers & Schema Pinning ----

@m3_router.get("/mcp/servers", dependencies=[Depends(require_local_auth)])
async def list_mcp_servers(request: Request) -> dict[str, Any]:
    await request.app.state.mcp_manager.sync_current_tenant()
    return {
        "servers": request.app.state.mcp_manager.list_status(),
        "lock_file": str(request.app.state.mcp_manager.lock_path),
    }


@m3_router.post("/mcp/servers/connect", dependencies=[Depends(require_local_auth)])
async def connect_mcp_server(body: ConnectMCPRequest, request: Request) -> dict[str, Any]:
    try:
        info = await request.app.state.mcp_manager.connect_server(
            name=body.name,
            transport=body.transport,
            command_or_url=body.command_or_url,
            args=body.args,
            allow_initial_pin=body.allow_initial_pin,
            allowed_tools=body.allowed_tools,
        )
        return {"server": info}
    except MCPSchemaPinningError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@m3_router.post("/mcp/servers/{name}/disconnect", dependencies=[Depends(require_local_auth)])
async def disconnect_mcp_server(name: str, request: Request) -> dict[str, Any]:
    await request.app.state.mcp_manager.disconnect_server(name)
    return {"disconnected": True}


# ---- Sub-Agents ----

@m3_router.get("/subagents", dependencies=[Depends(require_local_auth)])
async def list_subagent_tasks(
    request: Request,
    session_id: str | None = Query(default=None),
) -> dict[str, Any]:
    tasks = await request.app.state.subagent_dispatcher.list_tasks(session_id=session_id)
    return {"tasks": tasks}


@m3_router.post("/subagents/{task_id}/handoff", dependencies=[Depends(require_local_auth)])
async def handoff_subagent_task(task_id: str, request: Request) -> dict[str, Any]:
    try:
        node = await request.app.state.subagent_dispatcher.handoff_to_session(task_id)
        return {"node": node}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


# ---- Crash Recovery & Interrupted Run Resume ----

@m3_router.post("/recovery/reconcile", dependencies=[Depends(require_local_auth)])
async def trigger_crash_reconciliation(
    request: Request,
    stale_after_seconds: float = Query(default=30.0, ge=0.0, le=3600.0),
    force_stale: bool = Query(default=False),
) -> dict[str, Any]:
    recovery = request.app.state.recovery_manager.for_tenant(get_tenant_context())
    report = await recovery.run_startup_recovery(
        stale_after_seconds=stale_after_seconds,
        force_stale=force_stale,
    )
    return {"recovery": report}


@m3_router.post("/sessions/{session_id}/resume", dependencies=[Depends(require_local_auth)])
async def resume_interrupted_session(session_id: str, request: Request) -> dict[str, Any]:
    try:
        res = await request.app.state.runtime.resume_interrupted_run(session_id)
        return {"run": res}
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
