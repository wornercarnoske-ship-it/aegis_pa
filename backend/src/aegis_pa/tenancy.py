from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator

DEFAULT_TENANT_ID = "default"
DEFAULT_USER_ID = "default"
DEFAULT_TIER = "standard"

_VALID_IDENT_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,64}$")

ctx_tenant_id: ContextVar[str] = ContextVar("aegis_tenant_id", default=DEFAULT_TENANT_ID)
ctx_user_id: ContextVar[str] = ContextVar("aegis_user_id", default=DEFAULT_USER_ID)
ctx_device_id: ContextVar[str] = ContextVar("aegis_device_id", default="")
ctx_tenant_tier: ContextVar[str] = ContextVar("aegis_tenant_tier", default=DEFAULT_TIER)


def validate_tenant_identifier(value: str, *, field_name: str = "identifier", allow_empty: bool = False) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError(f"{field_name} cannot be empty")
    if cleaned in (".", "..") or not _VALID_IDENT_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid {field_name}: '{cleaned[:32]}' (must match ^[A-Za-z0-9._:@-]{{1,64}}$)")
    return cleaned


@dataclass(frozen=True)
class TenantContext:
    """Immutable multi-tenant identity propagated across HTTP, Worker queues, DB RLS, Redis, and Audit logs."""

    tenant_id: str = DEFAULT_TENANT_ID
    user_id: str = DEFAULT_USER_ID
    device_id: str = ""
    tier: str = DEFAULT_TIER

    def __post_init__(self) -> None:
        tid = validate_tenant_identifier(self.tenant_id or DEFAULT_TENANT_ID, field_name="tenant_id")
        uid = validate_tenant_identifier(self.user_id or DEFAULT_USER_ID, field_name="user_id")
        did = validate_tenant_identifier(self.device_id, field_name="device_id", allow_empty=True)
        tr = (self.tier or DEFAULT_TIER).strip().lower()
        if tr not in ("free", "standard", "vip", "enterprise"):
            tr = DEFAULT_TIER
        object.__setattr__(self, "tenant_id", tid)
        object.__setattr__(self, "user_id", uid)
        object.__setattr__(self, "device_id", did)
        object.__setattr__(self, "tier", tr)

    @property
    def is_default(self) -> bool:
        return self.tenant_id == DEFAULT_TENANT_ID and self.user_id == DEFAULT_USER_ID

    @property
    def namespace(self) -> str:
        # Escape separators so different (tenant, user) tuples cannot alias one another.
        return f"{self.tenant_id.replace(':', '%3A')}:{self.user_id.replace(':', '%3A')}"

    @property
    def priority_weight(self) -> int:
        if self.tier == "enterprise":
            return 5
        if self.tier == "vip":
            return 3
        return 1

    def to_dict(self) -> dict[str, str]:
        return {
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "device_id": self.device_id,
            "tier": self.tier,
        }


def get_tenant_context() -> TenantContext:
    return TenantContext(
        tenant_id=ctx_tenant_id.get(DEFAULT_TENANT_ID),
        user_id=ctx_user_id.get(DEFAULT_USER_ID),
        device_id=ctx_device_id.get(""),
        tier=ctx_tenant_tier.get(DEFAULT_TIER),
    )


def scoped_key(base_key: str, ctx: TenantContext | None = None, *, limit: int = 256) -> str:
    """Preserve default IDs and bound the encoded key for its database column."""
    effective = ctx or get_tenant_context()
    raw = base_key if effective.is_default else f"{effective.namespace}:{base_key}"
    if len(raw) <= limit:
        return raw
    return "sha_" + hashlib.sha256(raw.encode()).hexdigest()[:limit - 4]


@contextmanager
def tenant_scope(
    ctx: TenantContext | None = None,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
    device_id: str | None = None,
    tier: str | None = None,
) -> Iterator[TenantContext]:
    """Bind a validated TenantContext to the current async/sync execution context safely."""
    current = get_tenant_context()
    resolved = ctx or TenantContext(
        tenant_id=tenant_id if tenant_id is not None else current.tenant_id,
        user_id=user_id if user_id is not None else current.user_id,
        device_id=device_id if device_id is not None else current.device_id,
        tier=tier if tier is not None else current.tier,
    )
    tok_t = ctx_tenant_id.set(resolved.tenant_id)
    tok_u = ctx_user_id.set(resolved.user_id)
    tok_d = ctx_device_id.set(resolved.device_id)
    tok_r = ctx_tenant_tier.set(resolved.tier)
    try:
        yield resolved
    finally:
        ctx_tenant_tier.reset(tok_r)
        ctx_device_id.reset(tok_d)
        ctx_user_id.reset(tok_u)
        ctx_tenant_id.reset(tok_t)
