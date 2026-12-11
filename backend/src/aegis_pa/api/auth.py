from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import AsyncIterator

from fastapi import Cookie, Depends, HTTPException, Request, Response

from aegis_pa.config import Settings
from aegis_pa.tenancy import (
    DEFAULT_TENANT_ID,
    DEFAULT_TIER,
    DEFAULT_USER_ID,
    TenantContext,
    tenant_scope,
)

COOKIE_NAME = "aegis_session"
SESSION_TTL_SECONDS = 7 * 86400


def create_session_token(secret: str) -> str:
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode("utf-8"), ts.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{ts}.{sig}"


def verify_session_token(token: str | None, secret: str) -> bool:
    if not token or "." not in token:
        return False
    ts_str, sig = token.split(".", 1)
    if not ts_str.isdigit():
        return False
    if int(time.time()) - int(ts_str) > SESSION_TTL_SECONDS:
        return False
    expected = hmac.new(secret.encode("utf-8"), ts_str.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def create_tenant_token(
    secret: str,
    *,
    tenant_id: str,
    user_id: str,
    device_id: str = "",
    tier: str = DEFAULT_TIER,
    ttl_seconds: int = 86400,
) -> str:
    """Create a compact HMAC-SHA256 signed multi-tenant bearer token (stateless JWT-equivalent)."""
    ctx = TenantContext(tenant_id=tenant_id, user_id=user_id, device_id=device_id, tier=tier)
    payload = {
        "tid": ctx.tenant_id,
        "uid": ctx.user_id,
        "did": ctx.device_id,
        "tier": ctx.tier,
        "exp": int(time.time()) + max(60, ttl_seconds),
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"tg1.{b64}.{sig}"


def verify_tenant_token(token: str | None, secret: str) -> TenantContext | None:
    if not token or not token.startswith("tg1."):
        return None
    parts = token.split(".", 2)
    if len(parts) != 3:
        return None
    _, b64, sig = parts
    expected = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        padded = b64 + "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return TenantContext(
            tenant_id=str(data.get("tid") or DEFAULT_TENANT_ID),
            user_id=str(data.get("uid") or DEFAULT_USER_ID),
            device_id=str(data.get("did") or ""),
            tier=str(data.get("tier") or DEFAULT_TIER),
        )
    except Exception:
        return None


def set_auth_cookie(response: Response, settings: Settings) -> None:
    token = create_session_token(settings.aegis_session_secret)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=False,  # Local 127.0.0.1 HTTP console
        path="/",
    )


def clear_auth_cookie(response: Response) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/")


def _extract_header_tenant(request: Request) -> TenantContext:
    tid = request.headers.get("X-Tenant-Id") or DEFAULT_TENANT_ID
    uid = request.headers.get("X-User-Id") or DEFAULT_USER_ID
    did = request.headers.get("X-Device-Id") or ""
    tier = request.headers.get("X-Tenant-Tier") or DEFAULT_TIER
    try:
        return TenantContext(tenant_id=tid, user_id=uid, device_id=did, tier=tier)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


async def resolve_authenticated_tenant(
    request: Request,
    aegis_session: str | None = Cookie(default=None),
) -> TenantContext:
    settings: Settings = request.app.state.settings

    # 1. Signed multi-tenant bearer token (enterprise gateway auth)
    auth_hdr = request.headers.get("Authorization") or ""
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        tctx = verify_tenant_token(tok, settings.aegis_session_secret)
        if tctx is not None:
            request.state.tenant = tctx
            return tctx
        raise HTTPException(status_code=401, detail="Invalid or expired tenant bearer token")

    # 2. Local console passphrase / cookie auth (with optional explicit tenant headers)
    if not settings.aegis_auth_passphrase:
        if settings.aegis_enterprise_mode:
            raise HTTPException(status_code=401, detail="Bearer tenant token required in enterprise mode")
        tctx = _extract_header_tenant(request)
        request.state.tenant = tctx
        return tctx

    header_pass = request.headers.get("X-Aegis-Passphrase")
    if header_pass and hmac.compare_digest(header_pass, settings.aegis_auth_passphrase):
        tctx = _extract_header_tenant(request)
        request.state.tenant = tctx
        return tctx

    if verify_session_token(aegis_session, settings.aegis_session_secret):
        tctx = _extract_header_tenant(request)
        request.state.tenant = tctx
        return tctx

    raise HTTPException(status_code=401, detail="Authentication required")


async def require_local_auth(
    ctx: TenantContext = Depends(resolve_authenticated_tenant),
) -> AsyncIterator[TenantContext]:
    """Async FastAPI dependency binding verified TenantContext into ContextVar on the same event-loop Context."""
    with tenant_scope(ctx) as scoped:
        yield scoped
