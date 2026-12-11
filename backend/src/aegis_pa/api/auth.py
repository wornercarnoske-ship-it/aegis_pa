from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import Cookie, HTTPException, Request, Response

from aegis_pa.config import Settings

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


def require_local_auth(
    request: Request,
    aegis_session: str | None = Cookie(default=None),
) -> None:
    settings: Settings = request.app.state.settings
    if not settings.aegis_auth_passphrase:
        return
    # Allow explicit header for CLI/automated E2E tests while preserving cookie auth for browser
    header_pass = request.headers.get("X-Aegis-Passphrase")
    if header_pass and hmac.compare_digest(header_pass, settings.aegis_auth_passphrase):
        return
    if verify_session_token(aegis_session, settings.aegis_session_secret):
        return
    raise HTTPException(status_code=401, detail="Authentication required")
