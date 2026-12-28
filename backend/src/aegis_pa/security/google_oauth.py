from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

import httpx

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import ConnectorGrantRecord
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.runtime.deadline import DeadlineClient
from aegis_pa.security.vault import CredentialVault
from aegis_pa.tenancy import TenantContext, get_tenant_context, scoped_key, tenant_scope

logger = logging.getLogger(__name__)

# Minimal least-privilege Google scopes (Section 10.2 of design doc)
SCOPE_OPENID = "openid"
SCOPE_EMAIL = "email"
SCOPE_PROFILE = "profile"
SCOPE_GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"
SCOPE_GMAIL_COMPOSE = "https://www.googleapis.com/auth/gmail.compose"
SCOPE_CAL_READ = "https://www.googleapis.com/auth/calendar.readonly"
SCOPE_CAL_EVENTS_OWNED = "https://www.googleapis.com/auth/calendar.events.owned"
SCOPE_CAL_EVENTS = "https://www.googleapis.com/auth/calendar.events"
SCOPE_CONTACTS_READ = "https://www.googleapis.com/auth/contacts.readonly"

# Explicitly forbidden destructive scopes (never requested)
FORBIDDEN_SCOPES = frozenset(
    {
        "https://mail.google.com/",
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/calendar",
    }
)

SCOPE_PRESETS: dict[str, list[str]] = {
    "read": [SCOPE_OPENID, SCOPE_EMAIL, SCOPE_PROFILE, SCOPE_GMAIL_READ, SCOPE_CAL_READ],
    "read_write": [
        SCOPE_OPENID,
        SCOPE_EMAIL,
        SCOPE_PROFILE,
        SCOPE_GMAIL_READ,
        SCOPE_GMAIL_COMPOSE,
        SCOPE_CAL_READ,
        SCOPE_CAL_EVENTS,
    ],
    "gmail_write": [SCOPE_OPENID, SCOPE_EMAIL, SCOPE_GMAIL_COMPOSE],
    "calendar_write": [SCOPE_OPENID, SCOPE_EMAIL, SCOPE_CAL_EVENTS],
    "contacts": [SCOPE_OPENID, SCOPE_EMAIL, SCOPE_CONTACTS_READ],
}

_IDENTITY_ALIASES = {
    "https://www.googleapis.com/auth/userinfo.email": SCOPE_EMAIL,
    "https://www.googleapis.com/auth/userinfo.profile": SCOPE_PROFILE,
}
_ALLOWED_SCOPES = frozenset().union(*SCOPE_PRESETS.values(), {SCOPE_CAL_EVENTS_OWNED})


def partition_scopes(scopes: list[str], requested=None) -> tuple[list[str], list[str]]:
    """Limit local grants to both connector policy and the specific consent request."""
    allowed = _ALLOWED_SCOPES if requested is None else _ALLOWED_SCOPES.intersection(requested)
    effective, excluded = set(), set()
    for raw in scopes:
        scope = _IDENTITY_ALIASES.get(raw, raw)
        if scope in allowed:
            effective.add(scope)
        else:
            excluded.add(raw)
    return sorted(effective), sorted(excluded)


def required_capability(method: str, url: str) -> str:
    """Allow only the concrete REST operations implemented by the connectors."""
    CredentialVault.assert_allowed_target("google", url)
    parsed = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(parsed.path)
    if (parsed.query or parsed.fragment or "%" in path or "\\" in path
            or any(segment in {".", ".."} for segment in path.split("/"))):
        raise PermissionError("Google API 路径不允许")
    if parsed.netloc == "gmail.googleapis.com":
        base = "/gmail/v1/users/me/"
        if method == "GET" and re.fullmatch(base + r"(?:profile|messages(?:/[a-zA-Z0-9_-]+)?)", path):
            return "gmail_read"
        if (method == "POST" and path in {base + "drafts", base + "messages/send"}) or (
            method == "DELETE" and re.fullmatch(base + r"drafts/[a-zA-Z0-9_-]+", path)
        ):
            return "gmail_write"
    if parsed.netloc == "www.googleapis.com":
        base = "/calendar/v3/"
        if method == "GET" and (
            path in {base + "users/me/calendarList", base + "calendars/primary"}
            or re.fullmatch(base + r"calendars/[^/?]+/events(?:/[a-zA-Z0-9_-]+)?", path)
        ):
            return "calendar_read"
        if (method == "POST" and path == base + "calendars/primary/events") or (
            method == "DELETE" and re.fullmatch(base + r"calendars/primary/events/[a-zA-Z0-9_-]+", path)
        ):
            return "calendar_write"
    raise PermissionError("未授权的 Google API 操作")


GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


@dataclass
class GoogleGrantStatus:
    connected: bool
    status: str  # DISCONNECTED | CONNECTED | REAUTH_REQUIRED | NOT_CONFIGURED
    account_email: str
    granted_scopes: list[str]
    client_configured: bool
    redirect_uri: str
    capabilities: dict[str, bool]
    excluded_scopes: list[str] = field(default_factory=list)
    owner: TenantContext = field(default_factory=get_tenant_context, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "status": self.status,
            "account_email": self.account_email,
            "granted_scopes": self.granted_scopes,
            "excluded_scopes": self.excluded_scopes,
            "client_configured": self.client_configured,
            "redirect_uri": self.redirect_uri,
            "capabilities": self.capabilities,
        }


class GoogleOAuthManager:
    """Google OAuth 2.0 manager implementing PKCE, incremental auth, granular consent, and AES-GCM Vault storage."""

    PROVIDER = "google"

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        redis_cp: RedisControlPlane,
        vault: CredentialVault,
    ) -> None:
        self.settings = settings
        self.db = db
        self.redis_cp = redis_cp
        self.vault = vault
        # Access tokens are kept ONLY in memory, scoped by tenant:user namespace
        self._access_token_cache: dict[str, tuple[str, float, str]] = {}

    @property
    def is_client_configured(self) -> bool:
        return bool(self.settings.google_oauth_client_id and self.settings.google_oauth_client_secret)

    def _build_http_client(self, timeout: float = 15.0) -> httpx.AsyncClient:
        # Respect HTTPS_PROXY for Google APIs while keeping local intranet out of proxy
        proxy = self.settings.https_proxy.strip() or None
        return DeadlineClient(timeout=timeout, proxy=proxy, trust_env=True)

    @staticmethod
    def _pkce_pair() -> tuple[str, str]:
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        return verifier, challenge

    @staticmethod
    def capabilities_from_scopes(scopes: list[str]) -> dict[str, bool]:
        s = set(scopes)
        return {
            "gmail_read": SCOPE_GMAIL_READ in s,
            "gmail_write": SCOPE_GMAIL_COMPOSE in s,
            "calendar_read": SCOPE_CAL_READ in s or SCOPE_CAL_EVENTS in s or SCOPE_CAL_EVENTS_OWNED in s,
            "calendar_write": SCOPE_CAL_EVENTS in s or SCOPE_CAL_EVENTS_OWNED in s,
            "contacts_read": SCOPE_CONTACTS_READ in s,
        }

    async def get_status(self) -> GoogleGrantStatus:
        if not self.is_client_configured:
            return GoogleGrantStatus(
                connected=False,
                status="NOT_CONFIGURED",
                account_email="",
                granted_scopes=[],
                client_configured=False,
                redirect_uri=self.settings.google_oauth_redirect_uri,
                capabilities=self.capabilities_from_scopes([]),
            )
        ctx = get_tenant_context()
        pk = scoped_key(self.PROVIDER, ctx)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = await sess.get(ConnectorGrantRecord, pk)
            if rec is None or rec.status == "DISCONNECTED" or not rec.encrypted_token_blob:
                return GoogleGrantStatus(
                    connected=False,
                    status="DISCONNECTED",
                    account_email="",
                    granted_scopes=[],
                    client_configured=True,
                    redirect_uri=self.settings.google_oauth_redirect_uri,
                    capabilities=self.capabilities_from_scopes([]),
                )
            scopes, excluded = partition_scopes(json.loads(rec.granted_scopes_json or "[]"))
            return GoogleGrantStatus(
                connected=rec.status == "CONNECTED",
                status=rec.status,
                account_email=rec.account_email,
                granted_scopes=scopes,
                excluded_scopes=excluded,
                client_configured=True,
                redirect_uri=self.settings.google_oauth_redirect_uri,
                capabilities=self.capabilities_from_scopes(scopes),
            )

    async def _begin_authorization(self, preset: str, scopes: list[str] | None = None) -> tuple[str, str]:
        state = secrets.token_urlsafe(24)
        verifier, challenge = self._pkce_pair()
        ctx = get_tenant_context()
        await self.redis_cp.cache_set(
            f"oauth_state:{state}",
            {"verifier": verifier, "preset": preset, "scopes": scopes or SCOPE_PRESETS[preset],
             "ts": time.time(), **ctx.to_dict()},
            ttl_seconds=600,
        )

        return state, challenge

    async def _consume_authorization(self, state: str) -> tuple[TenantContext, str]:
        owner, verifier, _ = await self._take_consent(state)
        return owner, verifier

    async def _take_consent(self, state: str) -> tuple[TenantContext, str, list[str]]:
        saved = await self.redis_cp.cache_take(f"oauth_state:{state}")
        if not saved or not all(saved.get(key) for key in ("verifier", "tenant_id", "user_id")):
            raise ValueError("Invalid or expired OAuth state parameter")
        owner = TenantContext(
            tenant_id=saved["tenant_id"], user_id=saved["user_id"],
            device_id=saved.get("device_id", ""), tier=saved.get("tier", "standard"),
        )
        return owner, saved["verifier"], saved.get("scopes") or SCOPE_PRESETS[saved["preset"]]

    async def start_authorization(self, *, preset: str = "read_write", incremental: bool = False) -> dict[str, str]:
        if not self.is_client_configured:
            raise ValueError(
                "尚未配置 GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET，请按向导在 .env 中填入后重启。"
            )
        if preset not in SCOPE_PRESETS:
            raise ValueError("不支持的 Google 权限组合")
        scopes = list(SCOPE_PRESETS[preset])
        upgrading_scopes = False
        if incremental:
            previous = await self.get_status()
            if previous.connected:
                upgrading_scopes = bool(set(scopes) - set(previous.granted_scopes))
                scopes.extend(scope for scope in previous.granted_scopes if scope not in scopes)
        for sc in scopes:
            if sc in FORBIDDEN_SCOPES:
                raise ValueError(f"Scope '{sc}' is forbidden by least-privilege policy")

        state, challenge = await self._begin_authorization(preset, scopes)
        params = {
            "client_id": self.settings.google_oauth_client_id,
            "redirect_uri": self.settings.google_oauth_redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "include_granted_scopes": "false",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        # First connection or scope upgrade forces consent screen so Google issues a refresh_token.
        if not incremental or upgrading_scopes:
            params["prompt"] = "consent"

        auth_url = f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}"
        return {"auth_url": auth_url, "state": state, "scopes": " ".join(scopes)}

    async def handle_callback(self, *, code: str, state: str) -> GoogleGrantStatus:
        owner, verifier, requested = await self._take_consent(state)

        CredentialVault.assert_allowed_target(self.PROVIDER, GOOGLE_TOKEN_URL)
        async with self._build_http_client() as client:
            resp = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "client_id": self.settings.google_oauth_client_id,
                    "client_secret": self.settings.google_oauth_client_secret,
                    "code": code,
                    "code_verifier": verifier,
                    "grant_type": "authorization_code",
                    "redirect_uri": self.settings.google_oauth_redirect_uri,
                },
            )
            resp.raise_for_status()
            token_data = resp.json()

            access_token = str(token_data.get("access_token") or "")
            refresh_token = str(token_data.get("refresh_token") or "")
            expires_in = int(token_data.get("expires_in") or 3600)
            # Granular consent: record ONLY the scopes actually granted by user!
            granted_scopes, excluded = partition_scopes(
                str(token_data.get("scope") or "").split(), requested
            )
            if excluded or not granted_scopes or not access_token:
                raise ValueError("Google 返回的授权范围与本次请求不符，未替换现有凭据")

            account_email = ""
            if access_token:
                try:
                    CredentialVault.assert_allowed_target(self.PROVIDER, GOOGLE_USERINFO_URL)
                    ui_resp = await client.get(
                        GOOGLE_USERINFO_URL,
                        headers={"Authorization": f"Bearer {access_token}"},
                    )
                    if ui_resp.status_code == 200:
                        account_email = str(ui_resp.json().get("email") or "")
                except Exception as exc:
                    logger.warning("Failed to fetch Google userinfo: %s", exc)

        # Preserve existing refresh_token on incremental re-auth if Google omitted it
        with tenant_scope(owner) as ctx:
            pk = scoped_key(self.PROVIDER, ctx)
            async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                rec = await sess.get(ConnectorGrantRecord, pk)
                if (not refresh_token and rec and rec.encrypted_token_blob and account_email
                        and rec.account_email.casefold() == account_email.casefold()
                        and partition_scopes(json.loads(rec.granted_scopes_json or "[]")) == (granted_scopes, [])):
                    prev_blob = self.vault.decrypt_json(pk, rec.encrypted_token_blob)
                    refresh_token = str(prev_blob.get("refresh_token") or "")
                if not refresh_token:
                    raise ValueError("Google 未返回 refresh_token，请先在 Google 账号撤销旧授权后重试首次绑定。")

                encrypted_blob = self.vault.encrypt_json(
                    pk,
                    {"refresh_token": refresh_token, "issued_at": int(time.time())},
                )
                if rec is None:
                    rec = ConnectorGrantRecord(
                        provider=pk,
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        account_email=account_email,
                        granted_scopes_json=json.dumps(granted_scopes),
                        status="CONNECTED",
                        encrypted_token_blob=encrypted_blob,
                    )
                    sess.add(rec)
                else:
                    if account_email:
                        rec.account_email = account_email
                    rec.granted_scopes_json = json.dumps(granted_scopes)
                    rec.status = "CONNECTED"
                    rec.encrypted_token_blob = encrypted_blob

            if access_token:
                self._access_token_cache[ctx.namespace] = (access_token, time.time() + expires_in, encrypted_blob)
            return await self.get_status()

    async def get_valid_access_token(self) -> str:
        """Return valid access token from memory cache or refresh using AES-GCM vaulted refresh_token."""
        ctx = get_tenant_context()
        pk = scoped_key(self.PROVIDER, ctx)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = await sess.get(ConnectorGrantRecord, pk)
            if rec is None or rec.status != "CONNECTED" or not rec.encrypted_token_blob:
                self._access_token_cache.pop(ctx.namespace, None)
                raise PermissionError("Google 账号尚未绑定或授权已失效。")
            # A different gateway may have disconnected or replaced the grant.
            blob = rec.encrypted_token_blob
            cached = self._access_token_cache.get(ctx.namespace)
            if cached and cached[2] == blob and time.time() < cached[1] - 300:
                return cached[0]
            secret = self.vault.decrypt_json(pk, rec.encrypted_token_blob)
            refresh_token = str(secret.get("refresh_token") or "")

        CredentialVault.assert_allowed_target(self.PROVIDER, GOOGLE_TOKEN_URL)
        try:
            async with self._build_http_client() as client:
                resp = await client.post(
                    GOOGLE_TOKEN_URL,
                    data={
                        "client_id": self.settings.google_oauth_client_id,
                        "client_secret": self.settings.google_oauth_client_secret,
                        "refresh_token": refresh_token,
                        "grant_type": "refresh_token",
                    },
                )
                if resp.status_code in (400, 401):
                    body = resp.text
                    if "invalid_grant" in body:
                        await self._mark_reauth_required()
                        raise PermissionError(
                            "Google Refresh Token 已失效（invalid_grant，常见于 Testing 状态满 7 天）。请重新绑定并发布至 In Production。"
                        )
                resp.raise_for_status()
                data = resp.json()
        except (httpx.ConnectError, httpx.ProxyError, httpx.TimeoutException) as exc:
            raise ConnectionError(f"无法连接 Google OAuth（请检查 HTTPS_PROXY 代理配置）：{exc}") from exc

        access_token = str(data.get("access_token") or "")
        expires_in = int(data.get("expires_in") or 3600)
        if not access_token:
            raise PermissionError("刷新 Google access_token 失败。")
        self._access_token_cache[ctx.namespace] = (access_token, time.time() + expires_in, blob)
        return access_token

    async def _mark_reauth_required(self) -> None:
        ctx = get_tenant_context()
        pk = scoped_key(self.PROVIDER, ctx)
        self._access_token_cache.pop(ctx.namespace, None)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = await sess.get(ConnectorGrantRecord, pk)
            if rec is not None:
                rec.status = "REAUTH_REQUIRED"

    async def revoke_and_disconnect(self) -> dict[str, Any]:
        revoked_remote = False
        refresh_token = ""
        ctx = get_tenant_context()
        pk = scoped_key(self.PROVIDER, ctx)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            rec = await sess.get(ConnectorGrantRecord, pk)
            if rec and rec.encrypted_token_blob:
                try:
                    blob = self.vault.decrypt_json(pk, rec.encrypted_token_blob)
                    refresh_token = str(blob.get("refresh_token") or "")
                except Exception:
                    pass
                rec.status = "DISCONNECTED"
                rec.granted_scopes_json = "[]"
                rec.encrypted_token_blob = None
                rec.account_email = ""

        self._access_token_cache.pop(ctx.namespace, None)
        if refresh_token:
            try:
                CredentialVault.assert_allowed_target(self.PROVIDER, GOOGLE_REVOKE_URL)
                async with self._build_http_client(timeout=8.0) as client:
                    r = await client.post(GOOGLE_REVOKE_URL, params={"token": refresh_token})
                    revoked_remote = r.status_code == 200
            except Exception as exc:
                logger.warning("Remote Google token revoke failed (local cleared): %s", exc)
        return {"disconnected": True, "revoked_remote": revoked_remote}

    async def request_google_api(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> httpx.Response:
        """Host-side Credential Proxy: injects Bearer token ONLY to whitelisted Google domains."""
        capability = required_capability(method, url)
        status = await self.get_status()
        if not status.connected or not status.capabilities.get(capability):
            raise PermissionError("Google 账号未绑定或缺少对应权限")
        token = await self.get_valid_access_token()
        async with self._build_http_client(timeout=timeout) as client:
            resp = await client.request(
                method,
                url,
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
            if resp.status_code == 401:
                # Single retry after forced token refresh
                self._access_token_cache.pop(get_tenant_context().namespace, None)
                token = await self.get_valid_access_token()
                resp = await client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
            return resp

    async def diagnose_connectivity(self) -> dict[str, Any]:
        """Distinguish network/proxy errors from OAuth token expiration."""
        status = await self.get_status()
        diag: dict[str, Any] = {
            **status.to_dict(),
            "proxy_configured": bool(self.settings.https_proxy),
            "network_ok": False,
            "network_error": None,
        }
        try:
            async with self._build_http_client(timeout=5.0) as client:
                r = await client.get("https://accounts.google.com/.well-known/openid-configuration")
                diag["network_ok"] = r.status_code == 200
        except Exception as exc:
            diag["network_ok"] = False
            diag["network_error"] = f"代理或网络不可达：{type(exc).__name__}: {exc}"
        return diag
