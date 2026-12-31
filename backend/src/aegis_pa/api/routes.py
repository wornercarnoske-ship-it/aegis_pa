from __future__ import annotations

import asyncio
import hmac
import json
import logging
from functools import partial
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, desc, func, select

from aegis_pa.api.assistant import RequestTimezone, workbench_reply
from aegis_pa.api.auth import (
    COOKIE_NAME,
    clear_auth_cookie,
    require_local_auth,
    resolve_authenticated_tenant,
    set_auth_cookie,
    verify_session_token,
)
from aegis_pa.db.models import (
    ActionExecutionRecord,
    DeliveryOutboxRecord,
    RunExecutionRecord,
    SessionNodeRecord,
    SessionRecord,
    SubAgentTaskRecord,
    TaskSuspensionRecord,
    TurnIdempotencyRecord,
    UsageEntryRecord,
)
from aegis_pa.harness.facts import history_preview
from aegis_pa.harness.safety import public_payload
from aegis_pa.infra.worker_pool import BackpressureError
from aegis_pa.runtime.compaction import CompactionOutcome
from aegis_pa.runtime.deadline import DEADLINE_HEADER, DeadlineExceeded
from aegis_pa.tenancy import get_tenant_context, tenant_scope

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


# ---- Request Schemas ----

class LoginRequest(BaseModel):
    passphrase: str


class CreateSessionRequest(BaseModel):
    title: str = "新对话"
    model_override: str | None = None


class UpdateSessionRequest(BaseModel):
    title: str | None = None
    model_override: str | None = None
    clear_model_override: bool = False


class RewindRequest(BaseModel):
    target_node_id: str = Field(min_length=1)


class SwitchHeadRequest(BaseModel):
    target_node_id: str | None = None


class SendMessageRequest(BaseModel):
    timezone: RequestTimezone | None = None
    content: str = Field(min_length=1, max_length=32_000)
    mode: Literal["send", "steer", "followup"] = "send"
    parent_node_id: str | None = None
    model_override: str | None = None
    message_id: str | None = Field(default=None, min_length=1, max_length=128)


class MainMessageRequest(BaseModel):
    timezone: RequestTimezone | None = None
    parent_node_id: str | None = None
    content: str = Field(min_length=1, max_length=32_000)
    main_session_id: str | None = None
    message_id: str | None = Field(default=None, min_length=1, max_length=128)
    model_override: str | None = None
    allow_task_spawn: bool = True
    force_spawn_task: bool = False
    task_timeout_seconds: float | None = Field(default=None, ge=1.0, le=600.0)


class DispatchDecision(BaseModel):
    action: Literal["retry", "stop"]
    expected_attempts: int = Field(ge=0)


class ForkSessionRequest(BaseModel):
    fork_node_id: str | None = None
    title: str = "分支追问"


class ResolveSuspensionRequest(BaseModel):
    resolution: dict[str, Any] = Field(default_factory=dict)
    auto_resume: bool = True


class UpdateMemoryRequest(BaseModel):
    content: str = Field(max_length=40_000)


# ---- Auth & Health ----

@router.get("/health")
async def health(request: Request, probe_models: bool = Query(default=False)) -> dict[str, Any]:
    state = request.app.state
    try:
        ctx = await resolve_authenticated_tenant(request, request.cookies.get(COOKIE_NAME))
    except HTTPException as exc:
        if probe_models or exc.status_code != 401:
            raise
        ctx = None
    db_health = await state.db.health_check()
    redis_health = await state.redis_cp.health_check()
    # Public liveness must not disclose credentials, endpoint details or the tool catalog.
    out = {
        "ok": bool(db_health.get("ok")) and bool(redis_health.get("ok")),
        "database": {k: db_health[k] for k in ("ok", "backend") if k in db_health},
        "redis": {k: redis_health[k] for k in ("ok", "backend") if k in redis_health},
    }
    if ctx is not None:
        with tenant_scope(ctx):
            out.update(
                database=db_health, redis=redis_health,
                config=state.settings.redacted_summary(),
                llm_pool_size=len(state.llm_router.endpoint_pool.endpoints),
                tools=state.tool_registry.catalog_summary(**await state.runtime._tool_visibility()),
            )
            if probe_models:
                out["model_probes"] = await state.llm_router.probe_models()
    return out


@router.get("/auth/status")
async def auth_status(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    if settings.aegis_enterprise_mode:
        try:
            await resolve_authenticated_tenant(request, None)
        except HTTPException:
            return {"authenticated": False, "auth_required": True}
        return {"authenticated": True, "auth_required": True}
    if not settings.aegis_auth_passphrase:
        return {"authenticated": True, "auth_required": False}
    cookie_val = request.cookies.get(COOKIE_NAME)
    authed = verify_session_token(cookie_val, settings.aegis_session_secret)
    return {"authenticated": authed, "auth_required": True}


@router.post("/auth/login")
async def auth_login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    settings = request.app.state.settings
    if settings.aegis_enterprise_mode:
        raise HTTPException(status_code=401, detail="Bearer tenant token required in enterprise mode")
    if settings.aegis_auth_passphrase and not hmac.compare_digest(
        body.passphrase, settings.aegis_auth_passphrase
    ):
        raise HTTPException(status_code=401, detail="口令不正确")
    set_auth_cookie(response, settings)
    return {"authenticated": True}


@router.post("/auth/logout")
async def auth_logout(response: Response) -> dict[str, Any]:
    clear_auth_cookie(response)
    return {"authenticated": False}


@router.get("/dispatches", dependencies=[Depends(require_local_auth)])
async def dispatch_queue(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    return await request.app.state.runtime.continuations.snapshot(limit)


@router.post("/dispatches/{run_id}/decision", dependencies=[Depends(require_local_auth)])
async def decide_dispatch(run_id: str, body: DispatchDecision, request: Request) -> dict[str, Any]:
    dispatcher = request.app.state.runtime.continuations
    try:
        if body.action == "retry":
            result = await dispatcher.deliver(run_id, manual_attempt=body.expected_attempts)
        else:
            result = await dispatcher.stop(run_id, body.expected_attempts)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="未找到待投递的任务") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"run_id":run_id, "status":result["status"]}


# ---- Sessions & Session Tree ----

@router.get("/sessions", dependencies=[Depends(require_local_auth)])
async def list_sessions(
    request: Request, limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=512), include_tasks: bool = True,
) -> dict[str, Any]:
    try:
        return await request.app.state.history_pages.sessions(limit, cursor, include_tasks=include_tasks)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/sessions", dependencies=[Depends(require_local_auth)])
async def create_session(body: CreateSessionRequest, request: Request) -> dict[str, Any]:
    sess = await request.app.state.tree_store.create_session(
        title=body.title, model_override=body.model_override
    )
    return {"session": sess}


@router.patch("/sessions/{session_id}", dependencies=[Depends(require_local_auth)])
async def update_session(session_id: str, body: UpdateSessionRequest, request: Request) -> dict[str, Any]:
    sess = await request.app.state.tree_store.update_session(
        session_id,
        title=body.title,
        model_override=body.model_override,
        clear_model_override=body.clear_model_override,
    )
    if sess is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"session": sess}


@router.delete("/sessions/{session_id}", dependencies=[Depends(require_local_auth)])
async def delete_session(session_id: str, request: Request) -> dict[str, Any]:
    state = request.app.state
    ctx = get_tenant_context()
    sess = await state.tree_store.get_session(session_id, tenant=ctx)
    if sess is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if sess.get("session_kind") == "main":
        raise HTTPException(status_code=400, detail="常驻主会话不可删除")
    is_running, _ = await state.runtime.is_session_running(session_id)
    if is_running:
        raise HTTPException(status_code=409, detail="会话正在运行中，请先停止再删除")
    async with state.redis_cp.lane_lock(session_id):
        async with state.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as db_sess:
            for model in (
                UsageEntryRecord,
                ActionExecutionRecord,
                DeliveryOutboxRecord,
                TaskSuspensionRecord,
                TurnIdempotencyRecord,
                SubAgentTaskRecord,
                RunExecutionRecord,
                SessionNodeRecord,
            ):
                await db_sess.execute(
                    delete(model).where(
                        model.session_id == session_id,
                        model.tenant_id == ctx.tenant_id,
                        model.user_id == ctx.user_id,
                    )
                )
            await db_sess.execute(
                delete(SessionRecord).where(
                    SessionRecord.id == session_id,
                    SessionRecord.tenant_id == ctx.tenant_id,
                    SessionRecord.user_id == ctx.user_id,
                )
            )
        state.projector.forget_session(session_id)
    return {"deleted": True, "session_id": session_id}


@router.get("/sessions/{session_id}/tree", dependencies=[Depends(require_local_auth)])
async def get_session_tree(
    session_id: str, request: Request,
    limit: int | None = Query(default=None, ge=1, le=100),
    view: Literal["both", "path", "nodes"] = "both",
    cursor: str | None = Query(default=None, max_length=512),
) -> dict[str, Any]:
    try:
        state = request.app.state
        if limit is None and view == "both" and cursor is None:
            tree = await state.tree_store.get_full_tree(session_id)
        else:
            tree = await state.history_pages.tree(session_id, limit or 48, view=view, cursor=cursor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found")
    is_running, active_run_id = await request.app.state.runtime.is_session_running(session_id)
    tree["is_running"] = is_running
    tree["active_run_id"] = active_run_id
    return history_preview(tree)


@router.post("/sessions/{session_id}/switch-head", dependencies=[Depends(require_local_auth)])
async def switch_head(
    session_id: str, body: SwitchHeadRequest, request: Request,
    limit: int | None = Query(default=None, ge=1, le=100),
) -> dict[str, Any]:
    is_running, _ = await request.app.state.runtime.is_session_running(session_id)
    if is_running:
        raise HTTPException(status_code=409, detail="当前会话正在运行中，请先停止再切换分支")
    try:
        state = request.app.state
        async with state.redis_cp.lane_lock(session_id):
            await state.tree_store.move_head(session_id, body.target_node_id)
            state.projector.forget_session(session_id)
            tree = (await state.history_pages.tree(session_id, limit)
                    if limit else await state.tree_store.get_full_tree(session_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    tree["is_running"] = False
    tree["active_run_id"] = None
    return history_preview(tree)


@router.post("/sessions/{session_id}/rewind", dependencies=[Depends(require_local_auth)])
async def rewind(session_id: str, body: RewindRequest, request: Request) -> dict[str, Any]:
    return await switch_head(session_id, SwitchHeadRequest(**body.model_dump()), request, limit=48)


@router.post("/sessions/{session_id}/compact", dependencies=[Depends(require_local_auth)])
async def compact(session_id: str, request: Request) -> dict[str, Any]:
    state = request.app.state
    if (await state.runtime.is_session_running(session_id))[0]:
        raise HTTPException(status_code=409, detail="会话运行中")
    async with state.redis_cp.lane_lock(session_id):
        session = await state.tree_store.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        head = session["active_head_id"]
        path = await state.tree_store.get_context_path(session_id, head)
        revision = await state.projector.memory_revision()
        path = state.projector.filter_revoked(path, revision)
        tools = await state.runtime._resolve_tools_schema()
        await state.projector.preload_profile(session_id)
        messages, stats = state.projector.project(
            session_id=session_id, branch_nodes=path, tools_schema=tools, compaction_hard_ratio=0,
            skill_directory=await state.projector.skill_loader.directory_summary(),
        )
        if not stats.safe_cut_node_id:
            return CompactionOutcome(False).to_dict()
        result = await state.runtime.compactor.compact(
            session_id=session_id, current_head=head, safe_cut_node_id=stats.safe_cut_node_id,
            branch_path=path, run_id="manual", prefix_messages=messages[:stats.cut_message_count],
            prefix_tools=tools, prefix_hash=stats.static_prefix_hash,
            expected_version=session["compaction_version"], revision=revision, model_override=session.get("model_override"),
        )
        return result.to_dict()


# ---- Chat, Steering, Follow-up, Cancel & Resumable SSE ----

@router.post("/sessions/{session_id}/messages", dependencies=[Depends(require_local_auth)])
async def post_message(
    session_id: str,
    body: SendMessageRequest,
    request: Request,
    x_deadline_ms: str | None = Header(default=None, alias=DEADLINE_HEADER),
) -> dict[str, Any]:
    state = request.app.state
    clock = request.state.turn_deadline
    if not clock.remaining_ms:
        raise DeadlineExceeded(clock.outcome)
    sess = await state.tree_store.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="Session not found")

    is_running, active_run_id = await state.runtime.is_session_running(session_id)

    # Explicit steering or follow-up when a run is already active (local OR remote worker pod!)
    if body.mode == "steer":
        ok = await state.runtime.inject_steering(session_id, body.content)
        if not ok:
            pass
        else:
            return {"accepted": True, "action": "steering_queued", "run_id": active_run_id}

    if body.mode == "followup":
        ok = await state.runtime.enqueue_followup(session_id, body.content)
        if ok:
            return {"accepted": True, "action": "followup_queued", "run_id": active_run_id}

    if sess["session_kind"] == "main":
        result = await send_main_message(MainMessageRequest(
            content=body.content, main_session_id=session_id, message_id=body.message_id,
            model_override=body.model_override, parent_node_id=body.parent_node_id, timezone=body.timezone,
        ), request, str(x_deadline_ms) if x_deadline_ms is not None else None)
        return {
            **result, "session_id": session_id, "action": result["status"],
            "accepted": result.get("run_status") not in ("FAILED","TIMED_OUT","CANCELLED","INTERRUPTED") and result["status"] not in ("failed", "interrupted", "deadline_exceeded","timed_out","cancelled"),
        }

    # If user hits Enter while running in "send" mode, seamlessly steer the active run
    if is_running and body.mode == "send":
        await state.runtime.inject_steering(session_id, body.content)
        return {"accepted": True, "action": "steering_queued", "run_id": active_run_id}

    ctx = get_tenant_context()
    # Distributed Worker Pool mode (stateless Gateway Pod enqueues fair job -> Worker Pod executes)
    if state.settings.aegis_execution_mode == "distributed" and getattr(state, "task_broker", None) is not None:
        try:
            queued = await state.runtime.dispatch_turn(
                session_id=session_id, user_message=body.content, parent_node_id=body.parent_node_id,
                model_override=body.model_override, deadline=clock,
            )
            if queued.get("run_status") == "TIMED_OUT":
                request.state.deadline_outcome = clock.outcome
            return {**queued, "accepted": queued["status"] == "run_queued", "action": queued["status"]}
        except BackpressureError as exc:
            raise HTTPException(
                status_code=429,
                detail=str(exc),
                headers={"Retry-After": str(int(exc.retry_after_seconds))},
            )

    # Inline execution mode (preserves TenantContext across background asyncio task)
    async def _bg_run() -> None:
        with tenant_scope(ctx):
            try:
                await state.runtime.run_turn(
                    session_id=session_id,
                    user_message=body.content,
                    parent_node_id=body.parent_node_id,
                    model_override=body.model_override,
                    deadline=clock,
                )
            except Exception as exc:
                logger.exception("Background run_turn error: %s", exc)
                try:
                    await state.redis_cp.publish_event(
                        session_id,
                        "run_error",
                        {"error": f"后台运行异常 ({type(exc).__name__})，请重试。"},
                    )
                except Exception:
                    logger.debug("Failed to publish run_error event", exc_info=True)

    task = asyncio.create_task(_bg_run())
    state.background_tasks.add(task)
    task.add_done_callback(state.background_tasks.discard)
    return {"accepted": True, "action": "run_started", "session_id": session_id}


@router.post("/sessions/{session_id}/cancel", dependencies=[Depends(require_local_auth)])
async def cancel_session_run(session_id: str, request: Request) -> dict[str, Any]:
    state = request.app.state
    session = await state.tree_store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if session["session_kind"] == "task":
        return await state.orchestrator.cancel_task_session(session_id)
    return await state.runtime.cancel_run(session_id, with_receipt=True)


@router.get("/sessions/{session_id}/events", dependencies=[Depends(require_local_auth)])
async def stream_session_events(
    session_id: str,
    request: Request,
    last_id: str | None = Query(default=None),
    last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    state = request.app.state
    sess = await state.tree_store.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="Session not found")

    cursor = last_event_id_header or last_id or "$"

    async def event_generator():
        yield "retry: 2000\n\n"
        try:
            async for eid, etype, payload in state.redis_cp.read_events(session_id, last_id=cursor, block_ms=15_000):
                if await request.is_disconnected():
                    break
                if etype == "ping":
                    yield ": keep-alive\n\n"
                    continue
                if etype == "reasoning_delta":
                    continue
                data_json = json.dumps(public_payload(payload), ensure_ascii=False, default=str)
                if eid:
                    yield f"id: {eid}\nevent: {etype}\ndata: {data_json}\n\n"
                else:
                    yield f"event: {etype}\ndata: {data_json}\n\n"
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---- Live Harness Inspector & Workspace Memory ----

@router.get("/sessions/{session_id}/inspector", dependencies=[Depends(require_local_auth)])
async def get_inspector_snapshot(session_id: str, request: Request) -> dict[str, Any]:
    state = request.app.state
    ctx = get_tenant_context()
    where_clause = (
        UsageEntryRecord.session_id == session_id,
        UsageEntryRecord.tenant_id == ctx.tenant_id,
        UsageEntryRecord.user_id == ctx.user_id,
    )
    async with state.db.session() as db_sess:
        res = await db_sess.execute(
            select(UsageEntryRecord)
            .where(*where_clause)
            .order_by(desc(UsageEntryRecord.created_at))
            .limit(40)
        )
        rows = res.scalars().all()
        agg_row = (
            await db_sess.execute(
                select(
                    func.coalesce(func.sum(UsageEntryRecord.prompt_tokens), 0),
                    func.coalesce(func.sum(UsageEntryRecord.completion_tokens), 0),
                    func.coalesce(func.sum(UsageEntryRecord.cached_tokens), 0),
                    func.coalesce(func.sum(UsageEntryRecord.cost_usd), 0.0),
                    func.count(UsageEntryRecord.id),
                ).where(*where_clause)
            )
        ).one()

    entries = [
        {
            "id": r.id,
            "run_id": r.run_id,
            "trace_id": r.trace_id,
            "tier": r.tier,
            "model": r.model,
            "prompt_tokens": r.prompt_tokens,
            "completion_tokens": r.completion_tokens,
            "cached_tokens": r.cached_tokens,
            "latency_ms": r.latency_ms,
            "cost_usd": round(r.cost_usd, 6),
            "prefix_hash": r.prefix_hash,
            "status": r.status,
            "created_at": r.created_at.isoformat() if r.created_at else "",
        }
        for r in rows
    ]

    totals = {
        "prompt_tokens": int(agg_row[0] or 0),
        "completion_tokens": int(agg_row[1] or 0),
        "cached_tokens": int(agg_row[2] or 0),
        "cost_usd": round(float(agg_row[3] or 0.0), 6),
        "calls": int(agg_row[4] or 0),
    }

    main_hashes = [e["prefix_hash"] for e in entries if e["tier"] == "main" and e["prefix_hash"]]
    unique_hashes = len(set(main_hashes))
    stability_pct = (
        round((1.0 - (unique_hashes - 1) / max(1, len(main_hashes) - 1)) * 100.0, 1)
        if len(main_hashes) >= 2
        else (100.0 if len(main_hashes) == 1 else 0.0)
    )

    return {
        "session_id": session_id,
        "totals": totals,
        "prefix_stability_pct": stability_pct,
        "recent_prefix_hashes": main_hashes[:8],
        "usage_entries": entries,
        "tools": state.tool_registry.catalog_summary(**await state.runtime._tool_visibility()),
    }


@router.get("/workspace/memory", dependencies=[Depends(require_local_auth)])
async def get_workspace_memory(request: Request) -> dict[str, Any]:
    store = request.app.state.artifact_store
    from aegis_pa.memory.markdown_memory import INDEX, STATE, parse_state
    if request.app.state.memory_store.direct:
        from aegis_pa.memory.notebook import notebook
        async with notebook(request.app.state.db) as (book,_):
            index=book.visible_index()
        return {"memory_md":index,"agents_md":await store.get_text("AGENTS.md") or ""}
    docs = await request.app.state.memory_store.artifacts.get_texts((INDEX, STATE))
    memory = "" if parse_state(docs.get(STATE))["review"] else docs.get(INDEX)
    if memory is None:
        memory = await store.get_text("MEMORY.md")
    return {
        "memory_md": memory or "",
        "agents_md": await store.get_text("AGENTS.md") or "",
    }


@router.put("/workspace/memory", dependencies=[Depends(require_local_auth)])
async def update_workspace_memory(body: UpdateMemoryRequest, request: Request) -> dict[str, Any]:
    from aegis_pa.memory.markdown_memory import INDEX, STATE, digest, parse_index, parse_state

    state = request.app.state
    store = state.memory_store.artifacts
    if state.memory_store.direct:
        from aegis_pa.memory.notebook import notebook,check_content
        try:
            async with notebook(state.db) as (book,_):
                if book.notes:
                    raise HTTPException(status_code=409,detail="请在个人记事中逐条修改，索引随记事自动更新。")
                if body.content:
                    check_content(body.content)
                book.index=body.content
                book.dirty.add(INDEX)
            return {"saved":True,"chars":len(body.content)}
        except ValueError as exc:
            raise HTTPException(status_code=422,detail=str(exc)) from exc
    previous = await store.get_text(INDEX)
    # 旧工作台的手写笔记兼容到首次迁移，此后不能破坏一对一目录。
    topics = await store.list_keys("topics/")
    if topics or parse_state(await store.get_text(STATE)).get("last_run_at"):
        try:
            parse_index(body.content, topics)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    saved, _ = await store.put_text(INDEX, body.content, expected_sha256=digest(previous))
    if not saved:
        raise HTTPException(status_code=409, detail="画像已被更新，请刷新后重试")
    state.projector.invalidate_tenant_profile()
    return {"saved": True, "chars": len(body.content)}


@router.get("/workspace/user-profile", dependencies=[Depends(require_local_auth)])
async def get_workspace_user_profile(request: Request) -> dict[str, Any]:
    from aegis_pa.memory.markdown_memory import INDEX, STATE, USER, parse_state

    store = request.app.state.memory_store.artifacts
    if request.app.state.memory_store.direct:
        from aegis_pa.memory.notebook import notebook
        async with notebook(request.app.state.db) as (book,_):
            user, index=book.user,book.visible_index()
        return {"user_md":user,"memory_index_md":index,
                "agents_md":await request.app.state.artifact_store.get_text("AGENTS.md") or ""}
    docs = await store.get_texts((USER, INDEX, STATE))
    memory = "" if parse_state(docs.get(STATE))["review"] else (docs.get(INDEX) or "")
    return {
        "user_md": docs.get(USER) or "",
        "memory_index_md": memory,
        "agents_md": await request.app.state.artifact_store.get_text("AGENTS.md") or "",
    }


@router.put("/workspace/user-profile", dependencies=[Depends(require_local_auth)])
async def update_workspace_user_profile(body: UpdateMemoryRequest, request: Request) -> dict[str, Any]:
    from aegis_pa.memory.common import Conflict

    state = request.app.state
    try:
        await state.journal.profiles.update_document(body.content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    state.projector.invalidate_tenant_profile()
    return {"saved": True, "chars": len(body.content)}


# ---- Capability Boundary, Resident Main / Task Sessions, Suspensions & Delivery Outbox ----


@router.get("/capabilities", dependencies=[Depends(require_local_auth)])
async def list_capabilities(request: Request) -> dict[str, Any]:
    state = request.app.state
    oauth_st = await state.google_oauth.get_status()
    granted = oauth_st.capabilities if oauth_st.connected else {}
    directory = state.capability_registry.compact_directory(
        granted_google_caps=granted,
        local_sandbox_enabled=state.settings.enable_local_mail_cal_sandbox,
    )
    return {"capabilities": directory}


@router.get("/capabilities/gaps", dependencies=[Depends(require_local_auth)])
async def list_capability_gaps(
    request: Request,
    status: str | None = Query(default="OPEN"),
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    gaps = await request.app.state.gap_ledger.list_gaps(status=status, limit=limit)
    return {"gaps": gaps}


@router.post("/main/session", dependencies=[Depends(require_local_auth)])
async def open_main_session(request: Request) -> dict[str, Any]:
    return {"session": await request.app.state.orchestrator.get_or_create_main_session()}


@router.post("/main/message", dependencies=[Depends(require_local_auth)])
async def send_main_message(
    body: MainMessageRequest,
    request: Request,
    x_deadline_ms: str | None = Header(default=None, alias=DEADLINE_HEADER),
) -> dict[str, Any]:
    clock = request.state.turn_deadline
    if not clock.remaining_ms:
        raise DeadlineExceeded(clock.outcome)
    try:
        async with clock.timeout():
            await request.app.state.mcp_manager.sync_current_tenant(background=True)
    except TimeoutError:
        request.state.deadline_outcome = clock.outcome
        return {"status":"deadline_exceeded","message_id":body.message_id,"main_session_id":body.main_session_id}
    try:
        result = await request.app.state.orchestrator.handle_main_turn(
            user_message=body.content,
            assistant_handler=partial(
                workbench_reply, request.app.state, source_id=body.message_id, model_override=body.model_override,
                timezone=body.timezone,
            ),
            main_session_id=body.main_session_id,
            parent_node_id=body.parent_node_id,
            message_id=body.message_id,
            deadline=clock,
            model_override=body.model_override,
            allow_task_spawn=body.allow_task_spawn,
            force_spawn_task=body.force_spawn_task,
            task_timeout_seconds=body.task_timeout_seconds,
        )
        if result.get("status") in {"timed_out", "deadline_exceeded"} or result.get("run_status") == "TIMED_OUT":
            request.state.deadline_outcome = result.get("deadline_outcome") or clock.outcome
        return result
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BackpressureError as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": str(int(exc.retry_after_seconds))}) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/tasks", dependencies=[Depends(require_local_auth)])
async def list_task_sessions(
    request: Request,
    main_session_id: str | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    tasks = await request.app.state.orchestrator.list_all_tasks(
        main_session_id=main_session_id,
        limit=limit,
    )
    return {"tasks": tasks}


@router.post("/tasks/{task_session_id}/cancel", dependencies=[Depends(require_local_auth)])
async def cancel_task_session(task_session_id: str, request: Request) -> dict[str, Any]:
    try:
        return await request.app.state.orchestrator.cancel_task_session(task_session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/sessions/{session_id}/fork", dependencies=[Depends(require_local_auth)])
async def fork_session_branch(
    session_id: str,
    body: ForkSessionRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        branch = await request.app.state.tree_store.fork_branch_session(
            parent_session_id=session_id,
            fork_node_id=body.fork_node_id,
            title=body.title,
        )
        return {"session": branch}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/suspensions", dependencies=[Depends(require_local_auth)])
async def list_suspensions(
    request: Request,
    session_id: str | None = Query(default=None),
    status: str | None = Query(default="SUSPENDED"),
) -> dict[str, Any]:
    items = await request.app.state.suspension_manager.list_suspensions(
        session_id=session_id,
        status=status,
    )
    return {"suspensions": items}


@router.post("/suspensions/{suspension_id}/resolve", dependencies=[Depends(require_local_auth)])
async def resolve_suspension(
    suspension_id: str,
    body: ResolveSuspensionRequest,
    request: Request,
) -> dict[str, Any]:
    state = request.app.state
    item = await state.suspension_manager.get_suspension(suspension_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Suspension not found")
    payload = item["resume_payload"]
    if item["reason"] == "WAITING_AUTH" and item["status"] == "SUSPENDED":
        grant = await state.google_oauth.get_status()
        required = payload.get("required_capabilities") or [item["required_capability"]]
        if not grant.connected or not all(grant.capabilities.get(key) for key in required):
            raise HTTPException(status_code=409, detail="所需授权尚未完成")
    plan = None
    if item["reason"] == "WAITING_CLARIFICATION" and item["status"] == "SUSPENDED" and item.get("task_session_id"):
        from aegis_pa.runtime.hotel_budget import ASK_PRICE, nightly_budget, waiting_budget

        target = await state.tree_store.get_session(item["task_session_id"])
        if not target or (target.get("pending_question") or {}).get("suspension_id") != suspension_id:
            raise HTTPException(status_code=409, detail="待确认的问题已经变化。")
        reply = body.resolution.get("answer") or body.resolution.get("selected") or ""
        if not isinstance(reply, str):
            raise HTTPException(status_code=422, detail="请提供文字答复。")
        if waiting_budget(target) and nightly_budget(reply, waiting=True, correction=True).state not in {"set", "clear"}:
            raise HTTPException(status_code=422, detail=ASK_PRICE)
        plan = await state.orchestrator.hotel_resume_plan(target, reply)
    original = payload.get("original_message") or payload.get("question") or ""
    resume = None
    if body.auto_resume and original:
        resume = f"[挂起条件已补齐：{json.dumps(body.resolution, ensure_ascii=False)}] {original}"
    susp = await state.suspension_manager.resolve_suspension(
        suspension_id, resolution=body.resolution, resume_message=resume, resume_plan=plan,
    )
    if susp is None:
        raise HTTPException(status_code=404, detail="Suspension not found")
    resumed_run = None
    if susp.get("resume_run_id"):
        resumed_run = await state.runtime.continuations.deliver(susp["resume_run_id"])
    return {"suspension": susp, "resumed_run": resumed_run}


@router.get("/deliveries", dependencies=[Depends(require_local_auth)])
async def list_deliveries(
    request: Request,
    session_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    items = await request.app.state.delivery_outbox.list_deliveries(
        session_id=session_id,
        status=status,
    )
    return {"deliveries": items}


@router.post("/deliveries/{delivery_id}/ack", dependencies=[Depends(require_local_auth)])
async def ack_delivery(delivery_id: str, request: Request) -> dict[str, Any]:
    item = await request.app.state.delivery_outbox.ack_delivery(delivery_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Delivery not found")
    return {"delivery": item}


@router.post("/deliveries/reconnect/{session_id}", dependencies=[Depends(require_local_auth)])
async def replay_deliveries_on_reconnect(session_id: str, request: Request) -> dict[str, Any]:
    replayed = await request.app.state.delivery_outbox.replay_unacked_on_reconnect(session_id)
    return {"replayed": replayed, "count": len(replayed)}
