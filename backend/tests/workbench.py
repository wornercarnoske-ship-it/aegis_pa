from __future__ import annotations

import secrets
from pathlib import Path

from aegis_pa.api.auth import create_tenant_token
from aegis_pa.app import create_app
from aegis_pa.config import Settings


def workbench(tmp_path: Path, redis_url: str = "", *, vector_backend: str | None = None, **options):
    options.setdefault("HARNESS_MAX_TOKENS_PER_RUN", 0)
    options.setdefault("MODEL_DECISION_ENABLED", False)
    cfg = Settings(
        _env_file=None,
        **options,
        **({"AEGIS_VECTOR_BACKEND": vector_backend} if vector_backend else {}),
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'app.db'}",
        REDIS_URL=redis_url,
        AEGIS_EXECUTION_MODE="distributed" if redis_url else "inline",
        AEGIS_SESSION_SECRET=secrets.token_urlsafe(32),
        AEGIS_AUTH_PASSPHRASE=secrets.token_hex(16),
        AEGIS_ENTERPRISE_MODE=True,
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=True,
    )
    cfg.workspace_dir = tmp_path
    cfg.mcp_lock_path = tmp_path / "mcp-lock.json"
    return create_app(cfg)


def auth(app, tenant: str) -> dict[str, str]:
    token = create_tenant_token(
        app.state.settings.aegis_session_secret, tenant_id=tenant, user_id="owner"
    )
    return {"Authorization": f"Bearer {token}"}
