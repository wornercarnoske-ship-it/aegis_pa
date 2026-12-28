from __future__ import annotations

import asyncio
import logging
import urllib.parse
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from aegis_pa.api.auth import require_local_auth
from aegis_pa.connectors.sandbox_seed import seed_local_sandbox_data
from aegis_pa.db.models import LocalCalendarEventRecord, LocalEmailRecord, TrustedContactRecord
from aegis_pa.tenancy import get_tenant_context, scoped_key

logger = logging.getLogger(__name__)

m2_router = APIRouter(prefix="/api")


# ---- Schemas ----

class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    edited_args: dict[str, Any] | None = None
    reason: str = ""
    auto_resume: bool = True


class ContactCreateRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    name: str = ""
    note: str = ""


class GoogleStartRequest(BaseModel):
    preset: Literal["read", "read_write", "gmail_write", "calendar_write", "contacts"] = "read_write"
    incremental: bool = False


class SandboxSeedRequest(BaseModel):
    reset: bool = True


# ---- HITL Approvals & Action History + Undo ----

@m2_router.get("/approvals", dependencies=[Depends(require_local_auth)])
async def list_approvals(
    request: Request,
    session_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    items = await request.app.state.hitl_manager.list_actions(
        session_id=session_id, status=status, limit=limit
    )
    return {"actions": items}


@m2_router.post("/approvals/{action_id}/decision", dependencies=[Depends(require_local_auth)])
async def decide_approval(
    action_id: str,
    body: ApprovalDecisionRequest,
    request: Request,
) -> dict[str, Any]:
    state = request.app.state
    try:
        await state.mcp_manager.sync_current_tenant()
        resolved = await state.runtime.resolve_approval(
            action_id,
            decision=body.decision,
            edited_args=body.edited_args,
            reason=body.reason,
            auto_resume=body.auto_resume,
            defer_resume=state.runtime.task_broker is None,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="审批单不存在")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    updated = resolved["action"]
    is_replay = bool(resolved["idempotent_replay"])
    resume_id = resolved["resume_run_id"]
    result = resolved["resumed_run"]
    if resume_id and state.runtime.task_broker is None:
        async def _bg_resume() -> None:
            try:
                await state.runtime.continuations.deliver(resume_id)
            except Exception as exc:
                logger.exception("Auto-resume failed for %s", resume_id)
                try:
                    await state.redis_cp.publish_event(
                        updated["session_id"],
                        "run_error",
                        {"error": f"审批后续续跑异常 ({type(exc).__name__})，请刷新查看状态。"},
                    )
                except Exception:
                    logger.debug("Failed to publish run_error after resume failure", exc_info=True)

        task = asyncio.create_task(_bg_resume())
        state.background_tasks.add(task)
        task.add_done_callback(state.background_tasks.discard)

    pending = (result or {}).get("status") in ("resume_pending", "needs_attention")
    return {
        "action": updated, "idempotent_replay": is_replay, "resumed": bool(resume_id) and not pending,
        "resume_run_id": resume_id, "resume_pending": pending,
    }


@m2_router.post("/approvals/{action_id}/undo", dependencies=[Depends(require_local_auth)])
async def undo_approval(action_id: str, request: Request) -> dict[str, Any]:
    state = request.app.state
    try:
        updated = await state.hitl_manager.undo_action(action_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="操作记录不存在")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await state.redis_cp.publish_event(
        updated["session_id"],
        "approval_undone",
        {"action": updated},
    )
    return {"action": updated}


# ---- Google OAuth 2.0 Binding, Granular Consent, Diagnose & Disconnect ----

@m2_router.get("/connectors/google/status", dependencies=[Depends(require_local_auth)])
async def google_status(request: Request, diagnose: bool = Query(default=False)) -> dict[str, Any]:
    oauth = request.app.state.google_oauth
    if diagnose:
        return await oauth.diagnose_connectivity()
    return (await oauth.get_status()).to_dict()


@m2_router.post("/connectors/google/start", dependencies=[Depends(require_local_auth)])
async def google_oauth_start(body: GoogleStartRequest, request: Request) -> dict[str, Any]:
    try:
        return await request.app.state.google_oauth.start_authorization(
            preset=body.preset, incremental=body.incremental
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@m2_router.get("/connectors/google/callback")
async def google_oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> RedirectResponse:
    if error:
        return RedirectResponse(url=f"/?google_oauth=error&msg={urllib.parse.quote(error)}")
    if not code or not state:
        return RedirectResponse(url="/?google_oauth=error&msg=missing_code_or_state")
    try:
        status = await request.app.state.google_oauth.handle_callback(code=code, state=state)
        acct = urllib.parse.quote(status.account_email or "connected")
        # Auto-resume any tasks suspended waiting for newly granted Google OAuth capabilities
        orchestrator = getattr(request.app.state, "orchestrator", None)
        if orchestrator is not None and status.connected:
            granted = [k for k, v in (status.capabilities or {}).items() if v]
            if granted:
                bg = asyncio.create_task(orchestrator.resume_suspended_by_auth(granted, tenant=status.owner))
                request.app.state.background_tasks.add(bg)
                bg.add_done_callback(request.app.state.background_tasks.discard)
        return RedirectResponse(url=f"/?google_oauth=connected&account={acct}")
    except Exception as exc:
        logger.warning("Google OAuth callback failed (%s)", type(exc).__name__)
        err_code = "authorization_failed"
        if isinstance(exc, ValueError):
            err_code = "invalid_or_expired_state"
        elif isinstance(exc, PermissionError):
            err_code = "permission_denied"
        elif type(exc).__name__ in {"ConnectError", "ConnectTimeout", "ReadTimeout", "ProxyError", "HTTPStatusError"}:
            err_code = "google_network_error"
        return RedirectResponse(url=f"/?google_oauth=error&msg={err_code}")


@m2_router.post("/connectors/google/disconnect", dependencies=[Depends(require_local_auth)])
async def google_oauth_disconnect(request: Request) -> dict[str, Any]:
    return await request.app.state.google_oauth.revoke_and_disconnect()


# ---- Trusted Contacts Whitelist ----

@m2_router.get("/contacts", dependencies=[Depends(require_local_auth)])
async def list_contacts(request: Request) -> dict[str, Any]:
    ctx = get_tenant_context()
    async with request.app.state.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
        rows = (
            await sess.execute(
                select(TrustedContactRecord)
                .where(
                    TrustedContactRecord.tenant_id == ctx.tenant_id,
                    TrustedContactRecord.user_id == ctx.user_id,
                )
                .order_by(TrustedContactRecord.email)
            )
        ).scalars().all()
    return {
        "contacts": [{"email": r.raw_email or r.email, "name": r.name, "note": r.note} for r in rows]
    }


@m2_router.post("/contacts", dependencies=[Depends(require_local_auth)])
async def upsert_contact(body: ContactCreateRequest, request: Request) -> dict[str, Any]:
    ctx = get_tenant_context()
    email_norm = body.email.strip().lower()
    pk = scoped_key(email_norm, ctx)
    async with request.app.state.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
        rec = TrustedContactRecord(
            email=pk,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            raw_email=email_norm,
            name=body.name.strip(),
            note=body.note.strip(),
        )
        await sess.merge(rec)
    return {"contact": {"email": email_norm, "name": body.name.strip(), "note": body.note.strip()}}


@m2_router.delete("/contacts/{email}", dependencies=[Depends(require_local_auth)])
async def delete_contact(email: str, request: Request) -> dict[str, Any]:
    ctx = get_tenant_context()
    email_norm = email.strip().lower()
    async with request.app.state.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
        await sess.execute(
            delete(TrustedContactRecord).where(
                TrustedContactRecord.tenant_id == ctx.tenant_id,
                TrustedContactRecord.user_id == ctx.user_id,
                TrustedContactRecord.email == scoped_key(email_norm, ctx),
            )
        )
    return {"deleted": True}


# ---- Local Sandbox Mailbox & Calendar Management (for zero-risk M2 verification) ----

@m2_router.get("/sandbox/status", dependencies=[Depends(require_local_auth)])
async def sandbox_status(request: Request) -> dict[str, Any]:
    ctx = get_tenant_context()
    async with request.app.state.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
        emails = (
            await sess.execute(
                select(LocalEmailRecord).where(
                    LocalEmailRecord.tenant_id == ctx.tenant_id,
                    LocalEmailRecord.user_id == ctx.user_id,
                )
            )
        ).scalars().all()
        events = (
            await sess.execute(
                select(LocalCalendarEventRecord).where(
                    LocalCalendarEventRecord.tenant_id == ctx.tenant_id,
                    LocalCalendarEventRecord.user_id == ctx.user_id,
                )
            )
        ).scalars().all()
        contacts = (
            await sess.execute(
                select(TrustedContactRecord).where(
                    TrustedContactRecord.tenant_id == ctx.tenant_id,
                    TrustedContactRecord.user_id == ctx.user_id,
                )
            )
        ).scalars().all()
    by_folder: dict[str, int] = {}
    for em in emails:
        by_folder[em.folder] = by_folder.get(em.folder, 0) + 1
    return {
        "enabled": request.app.state.settings.enable_local_mail_cal_sandbox,
        "emails_by_folder": by_folder,
        "calendar_events_count": len(events),
        "trusted_contacts_count": len(contacts),
    }


@m2_router.post("/sandbox/seed", dependencies=[Depends(require_local_auth)])
async def sandbox_seed(body: SandboxSeedRequest, request: Request) -> dict[str, Any]:
    counts = await seed_local_sandbox_data(request.app.state.db, reset=body.reset)
    return {"seeded": True, "counts": counts}
