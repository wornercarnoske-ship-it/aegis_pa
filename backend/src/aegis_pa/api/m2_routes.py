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
    hitl = state.hitl_manager

    existing = await hitl.get_action(action_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="审批单不存在")

    session_id = existing["session_id"]
    turn_id = existing["turn_id"]
    tool_call_id = existing.get("tool_call_id") or ""
    tool_name = existing["tool_name"]

    if body.decision == "approve":
        updated = await hitl.approve_and_execute(action_id, edited_args=body.edited_args)
        is_replay = bool(updated.get("idempotent_replay"))
        res_obj = updated.get("result") or {}
        tool_text = str(res_obj.get("content") or "已执行完成。")
        tool_details = res_obj.get("details") or {}
    else:
        updated = await hitl.reject_action(action_id, reason=body.reason or "用户拒绝执行")
        is_replay = existing["status"] != "PENDING_APPROVAL"
        tool_text = f"用户已拒绝执行操作 {tool_name}（原因：{body.reason or '用户取消'}）。请向用户确认已取消，不要再重复发起。"
        tool_details = {"rejected": True, "reason": body.reason or "用户拒绝执行"}

    # Append tool_result node to Session Tree once (skip on idempotent replay)
    if not is_replay and tool_call_id:
        sess_meta = await state.tree_store.get_session(session_id)
        if sess_meta:
            tr_node = await state.tree_store.append_node(
                session_id=session_id,
                parent_id=sess_meta.get("active_head_id"),
                node_type="tool_result",
                role="tool",
                content=tool_text,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                details=tool_details,
                provenance="harness_hitl",
                tainted=bool(updated.get("tainted")),
                meta={"action_id": action_id, "hitl_decision": body.decision},
                advance_head=True,
            )
            await state.redis_cp.publish_event(
                session_id,
                "node_created",
                {"action_id": action_id, "node": tr_node},
            )

    await state.redis_cp.publish_event(
        session_id,
        "approval_resolved",
        {"action": updated, "decision": body.decision, "idempotent_replay": is_replay},
    )

    # Check if all pending W2 approvals in this turn are now resolved -> auto resume loop
    resumed = False
    if body.auto_resume and not is_replay:
        still_pending = [
            a
            for a in await hitl.list_actions(session_id=session_id, status="PENDING_APPROVAL")
            if a["turn_id"] == turn_id
        ]
        if not still_pending:
            resumed = True

            async def _bg_resume() -> None:
                try:
                    await state.runtime.resume_after_approvals(session_id)
                except Exception as exc:
                    logger.exception("Auto-resume after approval failed: %s", exc)

            task = asyncio.create_task(_bg_resume())
            state.background_tasks.add(task)
            task.add_done_callback(state.background_tasks.discard)

    return {"action": updated, "idempotent_replay": is_replay, "resumed": resumed}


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
        return RedirectResponse(url=f"/?google_oauth=connected&account={acct}")
    except Exception as exc:
        logger.exception("Google OAuth callback error: %s", exc)
        return RedirectResponse(url=f"/?google_oauth=error&msg={urllib.parse.quote(str(exc)[:180])}")


@m2_router.post("/connectors/google/disconnect", dependencies=[Depends(require_local_auth)])
async def google_oauth_disconnect(request: Request) -> dict[str, Any]:
    return await request.app.state.google_oauth.revoke_and_disconnect()


# ---- Trusted Contacts Whitelist ----

@m2_router.get("/contacts", dependencies=[Depends(require_local_auth)])
async def list_contacts(request: Request) -> dict[str, Any]:
    async with request.app.state.db.session() as sess:
        rows = (await sess.execute(select(TrustedContactRecord).order_by(TrustedContactRecord.email))).scalars().all()
    return {
        "contacts": [{"email": r.email, "name": r.name, "note": r.note} for r in rows]
    }


@m2_router.post("/contacts", dependencies=[Depends(require_local_auth)])
async def upsert_contact(body: ContactCreateRequest, request: Request) -> dict[str, Any]:
    email_norm = body.email.strip().lower()
    async with request.app.state.db.session() as sess:
        rec = TrustedContactRecord(email=email_norm, name=body.name.strip(), note=body.note.strip())
        await sess.merge(rec)
    return {"contact": {"email": email_norm, "name": body.name.strip(), "note": body.note.strip()}}


@m2_router.delete("/contacts/{email}", dependencies=[Depends(require_local_auth)])
async def delete_contact(email: str, request: Request) -> dict[str, Any]:
    async with request.app.state.db.session() as sess:
        await sess.execute(delete(TrustedContactRecord).where(TrustedContactRecord.email == email.strip().lower()))
    return {"deleted": True}


# ---- Local Sandbox Mailbox & Calendar Management (for zero-risk M2 verification) ----

@m2_router.get("/sandbox/status", dependencies=[Depends(require_local_auth)])
async def sandbox_status(request: Request) -> dict[str, Any]:
    async with request.app.state.db.session() as sess:
        emails = (await sess.execute(select(LocalEmailRecord))).scalars().all()
        events = (await sess.execute(select(LocalCalendarEventRecord))).scalars().all()
        contacts = (await sess.execute(select(TrustedContactRecord))).scalars().all()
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
