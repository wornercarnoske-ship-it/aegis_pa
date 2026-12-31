from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import uuid
from ipaddress import ip_address
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from aegis_pa.api.auth import COOKIE_NAME, resolve_authenticated_tenant, verify_tenant_token
from aegis_pa.assistant.context import WorkingContext
from aegis_pa.assistant.execution import execute
from aegis_pa.assistant.meeting import asks_current_meeting
from aegis_pa.infra.worker_pool import BackpressureError
from aegis_pa.runtime.deadline import OUTCOME_HEADER, deadline_scope
from aegis_pa.tenancy import TenantContext, tenant_scope

router = APIRouter(prefix="/api/assistant")
logger = logging.getLogger(__name__)


def validate_timezone(value: str) -> str | None:
    value = value.strip()
    if value:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Unknown timezone") from exc
    return value or None


RequestTimezone = Annotated[str, Field(max_length=80), AfterValidator(validate_timezone)]


class SpeechTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    _meeting_id: str = PrivateAttr(default="")
    _web_delivery: bool = PrivateAttr(default=False)
    turn_id: str = Field(pattern=r"^[a-zA-Z0-9._:-]{1,110}$")
    text: str = Field(min_length=1, max_length=2000)
    language: str = Field(default="zh-CN", pattern=r"^[a-zA-Z]{2,3}-[a-zA-Z]{2}$")
    source: Literal["glasses", "app"] = "glasses"
    timezone: RequestTimezone | None = None
    longitude: float | None = Field(default=None, ge=-180, le=180)
    latitude: float | None = Field(default=None, ge=-90, le=90)

    @model_validator(mode="after")
    def coordinates(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("Both coordinates required")
        return self


async def identity(request: Request) -> TenantContext:
    settings = request.app.state.settings
    h = request.headers
    if any(
        len(h.getlist(key)) > 1
        for key in (
            "authorization",
            "x-halliday-user-id",
            "x-halliday-tenant-id",
            "x-halliday-meeting-id",
        )
    ):
        raise HTTPException(400, "Duplicate identity header")
    auth = h.get("authorization", "")
    if "authorization" not in h:
        # A bad service identity must never fall back to the browser's cookie.
        if any(
            k in h for k in ("x-halliday-user-id", "x-halliday-tenant-id", "x-halliday-meeting-id")
        ):
            raise HTTPException(401, "Missing service authorization")
        if settings.aegis_enterprise_mode:
            raise HTTPException(401, "Bearer tenant token required in enterprise mode")
        if h.get("sec-fetch-site") == "cross-site":
            raise HTTPException(403, "Cross-site console request")
        if not settings.aegis_auth_passphrase:
            try:
                local = request.client and ip_address(request.client.host).is_loopback
            except ValueError:
                local = False
            if not local:
                raise HTTPException(401, "Local console only")
        request.state.web_delivery = True
        return await resolve_authenticated_tenant(request, request.cookies.get(COOKIE_NAME))
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "Missing authorization")
    token = auth[7:]
    uid, tid = h.get("x-halliday-user-id"), h.get("x-halliday-tenant-id")
    meeting = h.get("x-halliday-meeting-id")
    service = settings.assistant_secret
    if len(service) >= 32 and secrets.compare_digest(token.encode(), service.encode()):
        if not uid or tid != settings.assistant_tenant or not tid:
            raise HTTPException(403, "Identity required")
        if meeting is not None:
            if not re.fullmatch(r"(?!\.{1,2}$)[A-Za-z0-9_.:@-]{1,128}", meeting):
                raise HTTPException(400, "Invalid meeting")
            request.state.meeting_id = meeting
        try:
            return TenantContext(tenant_id=tid, user_id=uid)
        except ValueError:
            raise HTTPException(403, "Invalid identity") from None
    ctx = (
        verify_tenant_token(token, settings.aegis_session_secret)
        if len(settings.aegis_session_secret) >= 32
        else None
    )
    if not ctx:
        raise HTTPException(401, "Invalid authorization")
    if meeting is not None:
        raise HTTPException(403, "Trusted meeting identity required")
    if (uid is not None and uid != ctx.user_id) or (tid is not None and tid != ctx.tenant_id):
        raise HTTPException(403, "Identity mismatch")
    return ctx


def failure(code, status=502, outcome=""):
    return dict(
        type="answer",
        is_final=True,
        route="error",
        tokens=0,
        text="",
        error_code=code,
        error_msg="Assistant request failed",
        http_status=status,
        deadline_outcome=outcome,
    )


async def _finish(turn, result, *, interrupted=False):
    if turn.accepted_task and not result.get("task_id"):
        # Failure of the short half must not hide a durable job or prompt a resubmission.
        result.clear()
        result.update(
            type="answer",
            is_final=True,
            route="mixed",
            task_id=turn.accepted_task,
            text="后台任务已受理，本次即时查询未完成。",
            tokens=0,
            error_code="",
            error_msg="",
            details={"task_session_id": turn.accepted_task},
        )
    await turn.finish(
        result["text"],
        result["route"],
        public=result.pop("public", False),
        interrupted=interrupted,
        details=result.pop("details", None),
    )


async def _persist(state, turn, message_id, result, *, interrupted=False):
    await _finish(turn, result, interrupted=interrupted)
    await state.turn_idempotency.complete(
        message_id=message_id,
        run_id=turn.turn_id,
        response=result,
        task_session_id=result.get("task_id"),
    )


async def answer(state, ctx, req, budget, emit=None):
    message_id = "voice:" + req.turn_id
    with tenant_scope(ctx), deadline_scope(budget):
        turn = None
        pulse = None
        last = ""

        async def partial(text):
            nonlocal last
            if emit and text and text != last:
                await emit(text)
                last = text

        try:
            async with budget.timeout():
                main = await state.tree_store.get_or_create_main_session()
                try:
                    rec, duplicate = await state.turn_idempotency.claim_or_get(
                        session_id=main["id"],
                        message_id=message_id,
                        user_message=req.model_dump_json(exclude={"source"}) + req._meeting_id,
                    )
                except ValueError:
                    return failure("TURN_CONFLICT", 409)
                if duplicate:
                    if rec["status"] == "COMPLETED":
                        return rec["response"]
                    return failure("TURN_" + rec["status"], 409)
                pulse = asyncio.create_task(state.turn_idempotency.heartbeat(rec["id"]))
                run_id = hashlib.sha256(rec["id"].encode()).hexdigest()
                turn = WorkingContext(state, main["id"], run_id)
                snapshot = await turn.begin(
                    req.text, private=bool(req._meeting_id and asks_current_meeting(req.text))
                )
                result = await execute(state, turn, req, snapshot, budget, partial)
                result.update(type="answer", is_final=True, error_code="", error_msg="")
        except asyncio.CancelledError:
            if turn:
                result = failure("INTERRUPTED", 409)
                result.update(text=last, public=turn.public)
                await asyncio.shield(_persist(state, turn, message_id, result, interrupted=True))
            raise
        except TimeoutError as exc:
            result = failure("ASSISTANT_TIMEOUT", 504, getattr(exc, "outcome", budget.outcome))
        except BackpressureError:
            result = failure("QUEUE_FULL", 429)
        except PermissionError:
            result = failure("PERMISSION_DENIED", 403)
        except Exception as exc:
            logger.warning("Assistant failed: %s", type(exc).__name__)
            if getattr(exc, "status_code", 0) == 504:
                result = failure(
                    "ASSISTANT_TIMEOUT",
                    504,
                    getattr(exc, "deadline_outcome", "") or "upstream_slow",
                )
            else:
                result = failure("ASSISTANT_UNAVAILABLE")
        finally:
            if pulse:
                pulse.cancel()
                await asyncio.gather(pulse, return_exceptions=True)
        if result.get("error_code") in {"ASSISTANT_TIMEOUT", "ASSISTANT_UNAVAILABLE"}:
            result["text"] = (
                "请求未能及时完成，请稍后重试。涉及后台任务时请先查看任务列表。"
                if req.language.startswith("zh")
                else "I couldn't finish this request. Check your tasks before trying again."
            )
        if turn:
            interrupted = bool(result.get("error_code"))
            if interrupted:
                result["public"] = turn.public
            await asyncio.shield(_persist(state, turn, message_id, result, interrupted=interrupted))
        return result


async def workbench_reply(
    state, text, main_sid, active, clock, *, source_id=None, model_override=None, timezone=None
):
    """The workbench orchestrator already owns the request lease and task/approval state."""
    # Opaque, stable per-source identity. Do not send raw client IDs to the model.
    key = source_id or uuid.uuid4().hex
    origin = hashlib.sha256(f"main:{main_sid}:{key}".encode()).hexdigest()
    req = SpeechTurn(text=text, turn_id=origin, source="app", timezone=timezone or "Asia/Shanghai")
    req._web_delivery = True
    turn = WorkingContext(state, main_sid, req.turn_id)
    turn.model_override = model_override
    turn.approval_checked = True
    turn.workbench = True

    async def no_stream(_):
        pass

    try:
        clock = clock.capped(max(0, clock.remaining_ms - 300))
        async with clock.timeout():
            snapshot = await turn.begin(req.text)
            result = await execute(state, turn, req, snapshot, clock, no_stream, active=active)
    except (Exception, asyncio.CancelledError) as exc:
        result = failure("INTERRUPTED")
        result["text"] = "本次请求未完成，请稍后重试。"
        await asyncio.shield(_finish(turn, result, interrupted=True))
        if isinstance(exc, asyncio.CancelledError):
            raise
        if not turn.accepted_task:
            if isinstance(exc, (TimeoutError, BackpressureError)):
                raise
            if isinstance(exc, PermissionError):
                raise HTTPException(403, "Permission denied") from exc
            logger.warning("Workbench assistant failed: %s", type(exc).__name__)
            status = 504 if getattr(exc, "status_code", 0) == 504 else 502
            raise HTTPException(status, "Assistant request failed") from exc
    else:
        await _finish(turn, result)
    return {
        "route": result["route"],
        "content": result["text"],
        "status": "task_spawned" if result.get("task_id") else "completed",
        "task_session_id": result.get("task_id"),
        "tokens": result["tokens"],
        "interruption_kind": "new_question",
        **turn.submission_receipt,
        **turn.control_receipt,
    }


def _frame(payload):
    return "data: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n\n"


async def events(state, ctx, req, budget):
    queue = asyncio.Queue(maxsize=8)
    producer = asyncio.create_task(answer(state, ctx, req, budget, queue.put))
    pending = None
    try:
        yield _frame(
            {
                "type": "status",
                "text": "正在处理…" if req.language.startswith("zh") else "Thinking…",
                "route": "assistant",
            }
        )
        while not producer.done() or not queue.empty():
            pending = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait(
                (producer, pending),
                return_when=asyncio.FIRST_COMPLETED,
                timeout=10,
            )
            if pending in done:
                yield _frame({"type": "answer", "text": pending.result(), "is_final": False})
            else:
                pending.cancel()
                if not done:
                    yield ": ping\n\n"
        try:
            result = producer.result()
        except Exception as exc:
            logger.warning("Unable to finalize voice turn: %s", type(exc).__name__)
            result = failure("TURN_PERSISTENCE_FAILED")
        yield _frame(result)
    finally:
        if pending:
            pending.cancel()
        if not producer.done():
            producer.cancel()
        await asyncio.shield(asyncio.gather(producer, return_exceptions=True))


def _budget(request: Request):
    clock = request.state.turn_deadline
    return clock.capped(max(0, clock.remaining_ms - 300))


@router.post("/stream")
async def stream(req: SpeechTurn, request: Request, ctx: TenantContext = Depends(identity)):
    req._meeting_id = getattr(request.state, "meeting_id", "")
    req._web_delivery = getattr(request.state, "web_delivery", False) or req.source == "app"
    return StreamingResponse(
        events(request.app.state, ctx, req, _budget(request)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/turn")
async def turn(req: SpeechTurn, request: Request, ctx: TenantContext = Depends(identity)):
    req._meeting_id = getattr(request.state, "meeting_id", "")
    req._web_delivery = getattr(request.state, "web_delivery", False) or req.source == "app"
    result = await answer(request.app.state, ctx, req, _budget(request))
    headers = {"Cache-Control": "no-store"}
    if result.get("deadline_outcome"):
        headers[OUTCOME_HEADER] = result["deadline_outcome"]
    return JSONResponse(result, status_code=result.get("http_status", 200), headers=headers)
