from __future__ import annotations

import asyncio
import base64
import email.utils
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from email.mime.text import MIMEText
from typing import Any

from sqlalchemy import delete, desc, or_, select

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import LocalEmailRecord, TrustedContactRecord
from aegis_pa.harness.safety import probe_injection_signals, sanitize_html_to_text
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.tenancy import get_tenant_context, scoped_key

logger = logging.getLogger(__name__)

GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


def _extract_email_addr(raw: str) -> str:
    _, addr = email.utils.parseaddr(raw or "")
    return (addr or raw or "").strip().lower()


def _decode_b64url(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")


def _extract_gmail_body(payload: dict[str, Any]) -> tuple[str, str]:
    """Recursively extract (plain_text, html_text) from a Gmail MIME payload."""
    mime = str(payload.get("mimeType") or "")
    body_data = (payload.get("body") or {}).get("data") or ""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if mime == "text/plain" and body_data:
        plain_parts.append(_decode_b64url(body_data))
    elif mime == "text/html" and body_data:
        html_parts.append(_decode_b64url(body_data))

    for part in payload.get("parts") or []:
        p_txt, h_txt = _extract_gmail_body(part)
        if p_txt:
            plain_parts.append(p_txt)
        if h_txt:
            html_parts.append(h_txt)

    return "\n".join(plain_parts).strip(), "\n".join(html_parts).strip()


def _build_rfc2822_raw(
    *,
    to: str,
    subject: str,
    body: str,
    message_id: str,
    in_reply_to: str = "",
    references: str = "",
) -> str:
    msg = MIMEText(body, "plain", "utf-8")
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    raw_bytes = msg.as_bytes()
    return base64.urlsafe_b64encode(raw_bytes).decode("ascii")


def register_email_tools(
    registry: ToolRegistry,
    *,
    settings: Settings,
    db: DatabaseManager,
    google_oauth: GoogleOAuthManager,
    q_llm: QuarantineExtractor,
) -> None:
    async def _is_trusted_contact(addr: str) -> bool:
        norm = _extract_email_addr(addr)
        if not norm:
            return False
        ctx = get_tenant_context()
        async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = (
                await sess.execute(
                    select(TrustedContactRecord).where(
                        TrustedContactRecord.tenant_id == ctx.tenant_id,
                        TrustedContactRecord.user_id == ctx.user_id,
                        or_(
                            TrustedContactRecord.email == scoped_key(norm, ctx),
                            TrustedContactRecord.raw_email == norm,
                        ),
                    )
                )
            ).scalar_one_or_none()
            return rec is not None

    async def _gmail_backend(need_write: bool = False) -> str:
        """Resolve mailbox backend without split-brain sandbox writes when real Google is connected."""
        st = await google_oauth.get_status()
        if st.connected:
            cap = "gmail_write" if need_write else "gmail_read"
            return "gmail" if st.capabilities.get(cap, False) else f"needs_auth:{cap}"
        return "sandbox" if settings.enable_local_mail_cal_sandbox else "unconnected"

    async def _use_real_gmail(need_write: bool = False) -> bool:
        return await _gmail_backend(need_write=need_write) == "gmail"

    async def email_search(args: dict[str, Any]) -> ToolOutcome:
        query = str(args.get("query") or "").strip()
        exact = args.get("subject_exact")
        if exact is not None and (
            not isinstance(exact, str) or not exact.strip() or len(exact) > 120
            or any(ch in exact for ch in ('"', "\\", "\n", "\r"))
        ):
            return ToolOutcome("请提供单个完整邮件主题。", ok=False)
        folder = str(args.get("folder") or "INBOX").upper()
        limit = max(1, min(20, int(args.get("max_results") or 8)))

        def boundary(key):
            if not args.get(key):
                return None
            value = datetime.fromisoformat(args[key])
            if value.tzinfo is None:
                raise ValueError("邮件筛选时间必须带时区")
            return value.astimezone(timezone.utc)

        after, before = boundary("received_after"), boundary("received_before")
        if after and before and after >= before:
            raise ValueError("邮件筛选区间无效")
        backend = await _gmail_backend(need_write=False)

        if backend == "gmail":
            q_parts = []
            if after:
                q_parts.append(f"after:{int(after.timestamp())}")
            if before:
                q_parts.append(f"before:{int(before.timestamp())}")
            if exact:
                q_parts.append(f'subject:"{exact}"')
            if query:
                q_parts.append(query)
            if folder == "SENT":
                q_parts.append("in:sent")
            elif folder == "DRAFTS":
                q_parts.append("in:drafts")
            elif folder == "INBOX":
                q_parts.append("in:inbox")

            resp = await google_oauth.request_google_api(
                "GET",
                f"{GMAIL_BASE}/messages",
                params={"q": " ".join(q_parts), "maxResults": limit},
            )
            resp.raise_for_status()
            page = resp.json()
            has_more = bool(page.get("nextPageToken"))
            msg_stubs = page.get("messages") or []
            sem = asyncio.Semaphore(5)

            async def _fetch_meta(stub: dict[str, Any]) -> dict[str, Any] | None:
                mid = stub["id"]
                async with sem:
                    mresp = await google_oauth.request_google_api(
                        "GET",
                        f"{GMAIL_BASE}/messages/{mid}",
                        params={
                            "format": "metadata",
                            "metadataHeaders": ["From", "To", "Subject", "Date", "Message-ID"],
                        },
                    )
                if mresp.status_code == 404:
                    return None
                if mresp.status_code != 200:
                    raise ValueError("部分 Gmail 元数据读取失败，不能确认完整结果")
                md = mresp.json()
                hdrs = {
                    h["name"].lower(): h["value"]
                    for h in ((md.get("payload") or {}).get("headers") or [])
                }
                sender = hdrs.get("from", "")
                return {
                    "id": mid,
                    "thread_id": md.get("threadId", ""),
                    "sender": sender,
                    **({"recipient": hdrs.get("to", "")} if folder == "SENT" else {}),
                    "trusted_sender": await _is_trusted_contact(sender),
                    "subject": hdrs.get("subject", "(无主题)"),
                    "date": hdrs.get("date", ""),
                    "snippet": md.get("snippet", "")[:220],
                }

            fetched = await asyncio.gather(*(_fetch_meta(stub) for stub in msg_stubs[:limit]))
            if exact and any(item is None for item in fetched):
                return ToolOutcome("邮件检索结果不完整。", ok=False)
            items: list[dict[str, Any]] = [item for item in fetched if item is not None]
            source = "gmail_api"
        elif backend == "sandbox":
            ctx = get_tenant_context()
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                stmt = select(LocalEmailRecord).where(
                    LocalEmailRecord.tenant_id == ctx.tenant_id,
                    LocalEmailRecord.user_id == ctx.user_id,
                )
                if folder != "ALL":
                    stmt = stmt.where(LocalEmailRecord.folder == folder)
                if exact:
                    stmt = stmt.where(LocalEmailRecord.subject == exact)
                if after:
                    stmt = stmt.where(LocalEmailRecord.received_at >= after)
                if before:
                    stmt = stmt.where(LocalEmailRecord.received_at < before)
                if query:
                    tokens = [t.strip() for t in re.split(r"[\s,，]+", query) if t.strip() and t.upper() != "OR"]
                    conds = []
                    for tok in tokens:
                        like = f"%{tok}%"
                        conds.append(
                            or_(
                                LocalEmailRecord.subject.ilike(like),
                                LocalEmailRecord.body_text.ilike(like),
                                LocalEmailRecord.sender.ilike(like),
                                LocalEmailRecord.recipient.ilike(like),
                            )
                        )
                    if conds:
                        stmt = stmt.where(or_(*conds))
                stmt = stmt.order_by(desc(LocalEmailRecord.received_at)).limit(limit + 1)
                rows = (await sess.execute(stmt)).scalars().all()
                has_more = len(rows) > limit
                rows = rows[:limit]
            items = [
                {
                    "id": r.id,
                    "thread_id": r.thread_id,
                    "sender": r.sender,
                    **({"recipient": r.recipient} if folder == "SENT" else {}),
                    "trusted_sender": await _is_trusted_contact(r.sender),
                    "subject": r.subject,
                    "date": r.received_at.isoformat() if r.received_at else "",
                    "snippet": (r.body_text or "")[:180],
                }
                for r in rows
            ]
            source = "local_sandbox_mailbox"
        else:
            return ToolOutcome(
                content="尚未绑定 Gmail 账号（请在右上角连接器配置中绑定 Google OAuth 并授予 gmail.readonly 权限）。",
                ok=False,
                provenance="harness_policy",
            )

        if not items:
            return ToolOutcome(
                content=f"邮箱检索（source={source}, folder={folder}, query='{query}'）未找到匹配邮件。",
                details={"card_type": "email_list", "source": source, "has_more": has_more, "items": []},
                provenance="private_email",
            )

        lines = [f"邮箱检索结果（source={source}, folder={folder}, count={len(items)}）："]
        for i, it in enumerate(items, 1):
            trust_tag = "白名单发件人" if it["trusted_sender"] else "陌生发件人[不可信]"
            destination = f" | 收件人: {it['recipient']}" if folder == "SENT" and it.get("recipient") else ""
            lines.append(
                f"{i}. id={it['id']} | 发件人: {it['sender']} ({trust_tag}){destination} | 主题: {it['subject']} | 时间: {it['date']}\n"
                f"   预览: {it['snippet']}"
            )
        return ToolOutcome(
            content="\n".join(lines),
            details={"card_type": "email_list", "source": source, "has_more": has_more, "items": items},
            provenance="private_email",
        )

    async def email_read(args: dict[str, Any]) -> ToolOutcome:
        message_id = str(args.get("message_id") or "").strip()
        if not message_id:
            return ToolOutcome(content="请提供要读取的邮件 message_id（先用 email_search 获取）。", ok=False)

        if await _use_real_gmail(need_write=False):
            resp = await google_oauth.request_google_api(
                "GET", f"{GMAIL_BASE}/messages/{message_id}", params={"format": "full"}
            )
            resp.raise_for_status()
            md = resp.json()
            hdrs = {
                h["name"].lower(): h["value"]
                for h in ((md.get("payload") or {}).get("headers") or [])
            }
            sender = hdrs.get("from", "")
            subject = hdrs.get("subject", "(无主题)")
            date_str = hdrs.get("date", "")
            rfc_id = hdrs.get("message-id", "")
            thread_id = md.get("threadId", "")
            plain_body, html_body = _extract_gmail_body(md.get("payload") or {})
            source = "gmail_api"
        elif settings.enable_local_mail_cal_sandbox:
            ctx = get_tenant_context()
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                rec = (
                    await sess.execute(
                        select(LocalEmailRecord).where(
                            LocalEmailRecord.id == message_id,
                            LocalEmailRecord.tenant_id == ctx.tenant_id,
                            LocalEmailRecord.user_id == ctx.user_id,
                        )
                    )
                ).scalar_one_or_none()
                if rec is None:
                    return ToolOutcome(content=f"未找到邮件 {message_id}", ok=False)
                sender = rec.sender
                subject = rec.subject
                date_str = rec.received_at.isoformat() if rec.received_at else ""
                rfc_id = rec.rfc822_message_id
                thread_id = rec.thread_id
                plain_body = rec.body_text
                html_body = rec.body_html
            source = "local_sandbox_mailbox"
        else:
            return ToolOutcome(content="尚未绑定 Gmail 账号。", ok=False, provenance="harness_policy")

        # Always run deterministic HTML hidden-text sanitizer if HTML is present
        removed_hidden = 0
        raw_signals = probe_injection_signals((html_body or "") + "\n" + (plain_body or ""))
        if html_body:
            clean_html_text, removed_hidden = sanitize_html_to_text(html_body, max_chars=5000)
            body_for_read = clean_html_text or plain_body
        else:
            body_for_read = plain_body

        trusted = await _is_trusted_contact(sender)
        provenance = "private_email" if trusted else "untrusted_email"

        # Dual-LLM Defense: untrusted sender emails go through zero-tool Q-LLM extraction!
        q_extracted: dict[str, Any] | None = None
        if not trusted:
            q_res = await q_llm.extract_structured(
                raw_text=f"From: {sender}\nSubject: {subject}\n\n{body_for_read}",
                schema_description='{"sender": str, "topic": str, "key_facts": [str], "dates_or_prices": [str], "contains_suspicious_command": bool}',
                source_type="untrusted_email",
            )
            q_extracted = q_res.get("extracted")
            content = (
                f"【陌生发件人邮件 — 已启用 HTML 隐写清洗(移除 {removed_hidden} 隐藏节点) + Q-LLM 零工具隔离抽取】\n"
                f"来源: {source} | message_id: {message_id} | thread_id: {thread_id}\n"
                f"发件人: {sender} | 主题: {subject} | 时间: {date_str}\n"
                f"Q-LLM 提取的纯事实 JSON:\n{json.dumps(q_extracted, ensure_ascii=False, indent=2)}"
            )
        else:
            content = (
                f"邮件详情（source={source}, 白名单发件人, 清洗隐藏节点={removed_hidden}）\n"
                f"message_id: {message_id} | thread_id: {thread_id} | rfc822_id: {rfc_id}\n"
                f"发件人: {sender}\n主题: {subject}\n时间: {date_str}\n\n{body_for_read}"
            )

        details = {
            "card_type": "email_read",
            "source": source,
            "message_id": message_id,
            "thread_id": thread_id,
            "rfc822_message_id": rfc_id,
            "sender": sender,
            "trusted_sender": trusted,
            "subject": subject,
            "date": date_str,
            "removed_hidden_nodes": removed_hidden,
            "raw_injection_signals_stripped": raw_signals,
            "q_llm_quarantined": not trusted,
            "q_llm_extracted": q_extracted,
            "body_preview": body_for_read[:500],
        }
        return ToolOutcome(content=content, details=details, provenance=provenance)

    async def email_draft(args: dict[str, Any]) -> ToolOutcome:
        to = str(args.get("to") or "").strip()
        subject = str(args.get("subject") or "").strip()
        body = str(args.get("body") or "").strip()
        thread_id = str(args.get("thread_id") or "").strip()
        in_reply_to = str(args.get("in_reply_to") or "").strip()
        if not to or not subject:
            return ToolOutcome(content="创建草稿需要提供收件人 (to) 和主题 (subject)。", ok=False)
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to):
            return ToolOutcome(content=f"收件人邮箱格式无效：{to}", ok=False)

        draft_key = str(args.get("_action_id") or uuid.uuid4().hex)
        msg_id_hdr = f"<draft-{draft_key[:32]}@aegis.local>"
        backend = await _gmail_backend(need_write=True)

        if backend == "gmail":
            raw = _build_rfc2822_raw(
                to=to, subject=subject, body=body, message_id=msg_id_hdr, in_reply_to=in_reply_to
            )
            payload: dict[str, Any] = {"message": {"raw": raw}}
            if thread_id:
                payload["message"]["threadId"] = thread_id
            resp = await google_oauth.request_google_api("POST", f"{GMAIL_BASE}/drafts", json_body=payload)
            resp.raise_for_status()
            draft_id = str(resp.json().get("id") or "")
            source = "gmail_api"
        elif backend == "sandbox":
            ctx = get_tenant_context()
            draft_id = f"draft_{draft_key[:32]}"
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                sess.add(
                    LocalEmailRecord(
                        id=draft_id,
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        thread_id=thread_id or f"thread_{uuid.uuid4().hex[:8]}",
                        folder="DRAFTS",
                        sender="me@local",
                        recipient=to,
                        subject=subject,
                        body_text=body,
                        body_html=f"<pre>{body}</pre>",
                        rfc822_message_id=msg_id_hdr,
                        is_unread=False,
                    )
                )
            source = "local_sandbox_mailbox"
        else:
            return ToolOutcome(content="尚未授权 Gmail 写入权限 (gmail.compose)。", ok=False)

        content = (
            f"邮件草稿已保存（W1 可逆写，source={source}，draft_id={draft_id}）。\n"
            f"收件人：{to}\n主题：{subject}\n提示：草稿尚未正式发送，如需发送请由用户在审批卡片确认。"
        )
        return ToolOutcome(
            content=content,
            details={
                "card_type": "email_draft",
                "source": source,
                "draft_id": draft_id,
                "to": to,
                "subject": subject,
                "body": body,
                "thread_id": thread_id,
            },
            provenance="private_email",
            undo_ref={"backend": source, "draft_id": draft_id},
        )

    async def undo_email_draft(undo_ref: dict[str, Any]) -> dict[str, Any]:
        backend = undo_ref.get("backend")
        draft_id = str(undo_ref.get("draft_id") or "")
        if backend == "gmail_api" and draft_id:
            resp = await google_oauth.request_google_api("DELETE", f"{GMAIL_BASE}/drafts/{draft_id}")
            return {"deleted": resp.status_code in (200, 204, 404), "draft_id": draft_id}
        if draft_id:
            ctx = get_tenant_context()
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                await sess.execute(
                    delete(LocalEmailRecord).where(
                        LocalEmailRecord.id == draft_id,
                        LocalEmailRecord.tenant_id == ctx.tenant_id,
                        LocalEmailRecord.user_id == ctx.user_id,
                    )
                )
            return {"deleted": True, "draft_id": draft_id}
        return {"deleted": False}

    async def preview_email_send(args: dict[str, Any]) -> dict[str, Any]:
        to = str(args.get("to") or "").strip()
        trusted = await _is_trusted_contact(to)
        return {
            "card_type": "email_send_approval",
            "to": to,
            "subject": str(args.get("subject") or ""),
            "body": str(args.get("body") or ""),
            "thread_id": str(args.get("thread_id") or ""),
            "stranger_recipient": not trusted,
            "irreversible_notice": "正式发送后的邮件不可撤回，请仔细核对收件人、主题与正文。",
        }

    async def email_send(args: dict[str, Any]) -> ToolOutcome:
        to = str(args.get("to") or "").strip()
        subject = str(args.get("subject") or "").strip()
        body = str(args.get("body") or "").strip()
        thread_id = str(args.get("thread_id") or "").strip()
        in_reply_to = str(args.get("in_reply_to") or "").strip()
        action_id = str(args.get("_action_id") or uuid.uuid4().hex)
        if not to or not subject:
            return ToolOutcome(content="发送邮件必须提供收件人 (to) 与主题 (subject)。", ok=False)
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to):
            return ToolOutcome(content=f"收件人邮箱格式无效：{to}", ok=False)

        det_msgid = f"<aegis-{action_id[:32]}@aegis.local>"
        backend = await _gmail_backend(need_write=True)

        if backend == "gmail":
            # Pre-send dedupe check in Sent folder only when gmail_read is also granted.
            st_cur = await google_oauth.get_status()
            if st_cur.capabilities.get("gmail_read"):
                check_resp = await google_oauth.request_google_api(
                    "GET",
                    f"{GMAIL_BASE}/messages",
                    params={"q": f"in:sent rfc822msgid:{det_msgid}", "maxResults": 1},
                )
                if check_resp.status_code == 200 and (check_resp.json().get("messages") or []):
                    existing_id = check_resp.json()["messages"][0]["id"]
                    return ToolOutcome(
                        content=f"检测到同 action_id 邮件已在已发送中存在（id={existing_id}），幂等跳过重复发送。",
                        details={"card_type": "email_sent", "source": "gmail_api", "message_id": existing_id, "deduped": True, "to": to, "subject": subject},
                        provenance="private_email",
                    )

            raw = _build_rfc2822_raw(
                to=to, subject=subject, body=body, message_id=det_msgid, in_reply_to=in_reply_to
            )
            payload: dict[str, Any] = {"raw": raw}
            if thread_id:
                payload["threadId"] = thread_id
            resp = await google_oauth.request_google_api("POST", f"{GMAIL_BASE}/messages/send", json_body=payload)
            resp.raise_for_status()
            sent_id = str(resp.json().get("id") or "")
            source = "gmail_api"
        elif backend == "sandbox":
            ctx = get_tenant_context()
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                dup = (
                    await sess.execute(
                        select(LocalEmailRecord).where(
                            LocalEmailRecord.tenant_id == ctx.tenant_id,
                            LocalEmailRecord.user_id == ctx.user_id,
                            LocalEmailRecord.folder == "SENT",
                            LocalEmailRecord.rfc822_message_id == det_msgid,
                        )
                    )
                ).scalar_one_or_none()
                if dup is not None:
                    return ToolOutcome(
                        content=f"检测到同 action_id 邮件已发送（id={dup.id}），幂等跳过重复发送。",
                        details={"card_type": "email_sent", "source": "local_sandbox_mailbox", "message_id": dup.id, "deduped": True, "to": to, "subject": subject},
                        provenance="private_email",
                    )
                sent_id = f"sent_{action_id[:12]}"
                sess.add(
                    LocalEmailRecord(
                        id=sent_id,
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        thread_id=thread_id or f"thread_{action_id[:8]}",
                        folder="SENT",
                        sender="me@local",
                        recipient=to,
                        subject=subject,
                        body_text=body,
                        body_html=f"<pre>{body}</pre>",
                        rfc822_message_id=det_msgid,
                        is_unread=False,
                        received_at=datetime.now(timezone.utc),
                    )
                )
            source = "local_sandbox_mailbox"
        else:
            return ToolOutcome(content="尚未授权 Gmail 发送权限 (gmail.compose)。", ok=False)

        return ToolOutcome(
            content=f"邮件已正式发送成功（source={source}, message_id={sent_id}，收件人={to}，主题={subject}）。",
            details={
                "card_type": "email_sent",
                "source": source,
                "message_id": sent_id,
                "rfc822_message_id": det_msgid,
                "to": to,
                "subject": subject,
                "body": body,
                "action_id": action_id,
            },
            provenance="private_email",
            undo_ref=None,  # Sent emails cannot be undone
        )

    async def reconcile_email_send(action_id: str, args: dict[str, Any]) -> dict[str, Any]:
        """Crash-recovery outbox probe: check Sent folder by deterministic rfc822_message_id."""
        det_msgid = f"<aegis-{action_id[:32]}@aegis.local>"
        to = str(args.get("to") or "")
        subject = str(args.get("subject") or "")
        if await _use_real_gmail(need_write=False):
            try:
                resp = await google_oauth.request_google_api(
                    "GET",
                    f"{GMAIL_BASE}/messages",
                    params={"q": f"in:sent rfc822msgid:{det_msgid}", "maxResults": 1},
                )
                if resp.status_code == 200:
                    msgs = resp.json().get("messages") or []
                    if msgs:
                        mid = msgs[0]["id"]
                        return {
                            "state": "CONFIRMED_EXECUTED",
                            "content": f"崩溃后对账确认：邮件已在 Gmail 已发送箱存在（message_id={mid}，收件人={to}），无需重发。",
                            "details": {"card_type": "email_sent", "source": "gmail_api", "message_id": mid, "rfc822_message_id": det_msgid, "reconciled": True},
                            "undo_ref": None,
                        }
                    return {"state": "CONFIRMED_ABSENT", "reason": "gmail_sent_not_found"}
                return {"state": "UNKNOWN", "reason": f"http_{resp.status_code}"}
            except Exception as exc:
                return {"state": "UNKNOWN", "reason": str(exc)}
        if settings.enable_local_mail_cal_sandbox:
            ctx = get_tenant_context()
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                rec = (
                    await sess.execute(
                        select(LocalEmailRecord).where(
                            LocalEmailRecord.tenant_id == ctx.tenant_id,
                            LocalEmailRecord.user_id == ctx.user_id,
                            LocalEmailRecord.folder == "SENT",
                            LocalEmailRecord.rfc822_message_id == det_msgid,
                        )
                    )
                ).scalar_one_or_none()
            if rec is not None:
                return {
                    "state": "CONFIRMED_EXECUTED",
                    "content": f"崩溃后对账确认：邮件已在本地已发送箱存在（message_id={rec.id}，收件人={to}，主题={subject}），严禁重发。",
                    "details": {"card_type": "email_sent", "source": "local_sandbox_mailbox", "message_id": rec.id, "rfc822_message_id": det_msgid, "reconciled": True},
                    "undo_ref": None,
                }
            return {"state": "CONFIRMED_ABSENT", "reason": "local_sent_not_found"}
        return {"state": "UNKNOWN", "reason": "no_email_backend"}

    registry.register(
        ToolSpec(
            name="email_search",
            description="检索授权邮箱中的邮件列表（支持关键词、发件人、文件夹筛选，优先 metadata 模式防耗尽配额）。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词，如 '航班 确认单' 或发件人邮箱"},
                    "folder": {"type": "string", "enum": ["INBOX", "SENT", "DRAFTS"], "description": "文件夹，默认 INBOX"},
                    "received_after": {"type": "string", "description": "含起始时刻 ISO8601，带时区"},
                    "received_before": {"type": "string", "description": "不含结束时刻 ISO8601，带时区"},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最大返回数，默认 8"},
                },
            },
            risk_level="R0",
            provenance="private_email",
            category="email",
            required_google_capability="gmail_read",
            handler=email_search,
        )
    )

    registry.register(
        ToolSpec(
            name="email_read",
            description="读取指定 message_id 的完整邮件内容（内置 HTML 隐写清洗，陌生发件人自动走零工具 Q-LLM 隔离抽取防注入）。",
            parameters={
                "type": "object",
                "properties": {
                    "message_id": {"type": "string", "description": "由 email_search 返回的邮件 ID"},
                },
                "required": ["message_id"],
            },
            risk_level="R0",
            provenance="private_email",
            category="email",
            required_google_capability="gmail_read",
            handler=email_read,
        )
    )

    registry.register(
        ToolSpec(
            name="email_draft",
            description="撰写邮件并保存到邮箱草稿箱（W1 可逆写，自动执行，不正式外发；用户可在操作历史撤销删除草稿）。",
            parameters={
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "收件人邮箱地址"},
                    "subject": {"type": "string", "description": "邮件主题"},
                    "body": {"type": "string", "description": "邮件纯文本正文"},
                    "thread_id": {"type": "string", "description": "可选，回复原会话串时的 thread_id"},
                    "in_reply_to": {"type": "string", "description": "可选，原邮件的 RFC822 Message-ID"},
                },
                "required": ["to", "subject", "body"],
            },
            risk_level="W1",
            provenance="private_email",
            category="email",
            reversible=True,
            required_google_capability="gmail_write",
            handler=email_draft,
            undo_handler=undo_email_draft,
        )
    )

    registry.register(
        ToolSpec(
            name="email_send",
            description="正式对外发送邮件（W2 高风险不可逆操作：必须经过前端 HITL 审批卡片由用户确认后幂等发送）。",
            parameters={
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "收件人邮箱地址"},
                    "subject": {"type": "string", "description": "邮件主题"},
                    "body": {"type": "string", "description": "邮件正文"},
                    "thread_id": {"type": "string", "description": "可选，原会话 thread_id"},
                    "in_reply_to": {"type": "string", "description": "可选，原邮件 RFC822 Message-ID"},
                },
                "required": ["to", "subject", "body"],
            },
            risk_level="W2",
            provenance="private_email",
            category="email",
            reversible=False,
            required_google_capability="gmail_write",
            handler=email_send,
            preview_builder=preview_email_send,
            reconcile_handler=reconcile_email_send,
        )
    )
