import asyncio
from pathlib import Path

import pytest

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.tenancy import tenant_scope


def test_incomplete_s3_settings_cannot_silently_fall_back_to_db() -> None:
    with pytest.raises(ValueError, match="AEGIS_S3_BUCKET"):
        Settings(_env_file=None, AEGIS_ARTIFACT_BACKEND="s3", AEGIS_S3_BUCKET="")


async def test_shared_binary_artifacts_are_isolated_across_workers(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}"
    gateway, worker = DatabaseManager(url), DatabaseManager(url)
    try:
        await gateway.init_schema()
        source = DatabaseArtifactStore(db=gateway)
        target = DatabaseArtifactStore(db=worker)
        key = "spill/出差费用 #1.bin"
        with tenant_scope(tenant_id="alpha", user_id="u1"):
            await source.put_bytes(key, b"\x00\xff\x01")
        with tenant_scope(tenant_id="beta", user_id="u1"):
            assert await target.get_bytes(key) is None
            await asyncio.gather(*(source.put_bytes(key, bytes([i])) for i in range(5)))
            assert await target.get_bytes(key) in {bytes([i]) for i in range(5)}
        with tenant_scope(tenant_id="alpha", user_id="u1"):
            assert await target.get_bytes(key) == b"\x00\xff\x01"
    finally:
        await gateway.close()
        await worker.close()
