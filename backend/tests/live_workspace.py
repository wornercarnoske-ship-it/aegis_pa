"""Live connector tests must never seed or reset the configured personal workspace."""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from sqlalchemy.engine import make_url

from aegis_pa.config import Settings


def live_settings(tmp_path: Path) -> Settings:
    db = os.environ.get("PA_LIVE_TEST_DATABASE_URL")
    redis = os.environ.get("PA_LIVE_TEST_REDIS_URL")
    if not db or not redis:
        pytest.skip("Requires disposable PA_LIVE_TEST_DATABASE_URL and PA_LIVE_TEST_REDIS_URL")
    url = make_url(db)
    cache = urlsplit(redis)
    if not (
        url.drivername == "postgresql+asyncpg"
        and re.fullmatch(r"pa_live_[a-z0-9_]+", url.database or "")
        and url.host == cache.hostname == "127.0.0.1"
        and not url.query
        and cache.scheme == "redis"
        and not cache.query
    ):
        pytest.fail("Use a disposable local pa_live_* PostgreSQL database and local Redis")
    return Settings(
        DATABASE_URL=db,
        REDIS_URL=redis,
        workspace_dir=tmp_path,
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=True,
        AEGIS_EXECUTION_MODE="inline",
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        GOOGLE_OAUTH_CLIENT_ID="",
        GOOGLE_OAUTH_CLIENT_SECRET="",
        AEGIS_ASSISTANT_NOTIFY_URL="",
        AEGIS_MEETING_HISTORY_URL="",
    )
