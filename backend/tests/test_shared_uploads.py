import asyncio
from pathlib import Path

import httpx
import pytest
from workbench import auth, workbench

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.sandbox.code_container import (
    MAX_UPLOAD_BYTES,
    IsolatedFileAnalyzer,
    register_file_analysis_tools,
)
from aegis_pa.tenancy import tenant_scope


def test_incomplete_s3_settings_cannot_silently_fall_back_to_db() -> None:
    with pytest.raises(ValueError, match="AEGIS_S3_BUCKET"):
        Settings(_env_file=None, AEGIS_ARTIFACT_BACKEND="s3", AEGIS_S3_BUCKET="")


async def test_gateway_uploads_are_visible_to_an_independent_worker(tmp_path: Path) -> None:
    gateway_dir = tmp_path / "gateway"
    worker_dir = tmp_path / "worker"
    gateway_dir.mkdir()
    app = workbench(gateway_dir)
    first = "出差费用 #1.csv"
    header = b"\xef\xbb\xbfcategory,amount\r\n"
    a = header + b"Hotel,105\r\nHotel,225\r\n"
    b = header + b"Hotel,440\r\n"
    binary = b"\x00\xff\xfe\x01\x80"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local/api/"
        ) as client,
    ):
        for tenant, name, content in [
            ("alpha", first, a),
            ("alpha", "merged.csv", b),
            ("alpha", "00.bin", binary),
            ("beta", first, b),
        ]:
            response = await client.post(
                "uploads", headers=auth(app, tenant), files={"file": (name, content)}
            )
            assert response.status_code == 200, response.text
            assert response.json()["file"] == {
                "filename": name,
                "bytes": len(content),
                "path": f"uploads/{name}",
            }
        listing = await client.get("uploads", headers=auth(app, "beta"))
        assert listing.json()["files"] == [{"filename": first, "bytes": len(b)}]
        assert not (gateway_dir / "uploads").exists()
        db_url = app.state.settings.database_url

    # The gateway and its DB pool have been shut down. No workspace directory is shared.
    worker_db = DatabaseManager(db_url)
    artifacts = DatabaseArtifactStore(db=worker_db)
    analyzer = IsolatedFileAnalyzer(worker_dir, artifact_store=artifacts, prefer_docker=False)
    registry = ToolRegistry(ContextProjector(workspace_dir=worker_dir))
    register_file_analysis_tools(registry, analyzer)
    analyze = registry.get_spec("analyze_uploaded_csv").handler
    try:
        with tenant_scope(tenant_id="alpha", user_id="owner"):
            assert await artifacts.get_bytes("uploads/00.bin") == binary
            assert await artifacts.get_bytes("uploads/" + first) == a
            binary_read = await analyzer.run_isolated_python(
                "import sys\nprint(open(sys.argv[1], 'rb').read().hex())", filename="00.bin"
            )
            assert binary_read["stdout"].strip() == binary.hex()
            assert binary_read["artifacts"] == []
            listing = await analyzer.list_uploads_async()
            assert {entry["filename"]: entry["bytes"] for entry in listing} == {
                "00.bin": len(binary),
                first: len(a),
                "merged.csv": len(b),
            }
            merged = await analyze(
                {"filenames": [first, "merged.csv"], "group_by": "category", "value_col": "amount"}
            )
            assert merged.ok and merged.details["source_files"] == [first, "merged.csv"]
            assert merged.details["grouped"]["Hotel"] == {"count": 3, "sum": 770.0}
            with pytest.raises(ValueError, match="重复"):
                await analyzer.analyze_csv_isolated(first, filenames=[first, first])
            inferred = await analyze({})
            assert inferred.ok and inferred.details["filename"] == "merged.csv"
            with pytest.raises(FileNotFoundError):
                await analyzer.analyze_csv_isolated(first, filenames=[first, "missing.csv"])
            assert not list(analyzer.outputs_dir.iterdir())
            assert not (worker_dir / "uploads").exists()
        with tenant_scope(tenant_id="beta", user_id="owner"):
            other = await analyze({"filename": first})
            assert other.ok and other.details["numeric_stats"]["amount"]["sum"] == 440.0
            assert not (await analyze({"filename": "merged.csv"})).ok
        with tenant_scope(tenant_id="alpha", user_id="colleague"):
            assert not await analyzer.list_uploads_async()
            assert not (await analyze({"filename": first})).ok
    finally:
        await analyzer.close()
        await worker_db.close()


async def test_upload_limits_and_parallel_replacement(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/",
            headers=auth(app, "alpha"),
        ) as client,
    ):
        for name in ("../outside.csv", "a" * 193, "  "):
            response = await client.post("uploads", files={"file": (name, b"amount\n1\n")})
            assert response.status_code == 400
        response = await client.post(
            "uploads", files={"file": ("large.csv", b"x" * (MAX_UPLOAD_BYTES + 1))}
        )
        assert response.status_code == 413
        assert (await client.get("uploads")).json()["files"] == []
        payloads = [b"\x00\xff", b"payload\x01\x02", b"", b"amount\n1\n2\n"]
        responses = await asyncio.gather(
            *(client.post("uploads", files={"file": ("same.bin", content)}) for content in payloads)
        )
        assert all(response.is_success for response in responses)
        with tenant_scope(tenant_id="alpha", user_id="owner"):
            content = await app.state.artifact_store.get_bytes("uploads/same.bin")
        assert content in payloads
        assert (await client.get("uploads")).json()["files"] == [
            {"filename": "same.bin", "bytes": len(content)}
        ]


async def test_warm_worker_streams_full_10mib_upload_via_stdin(tmp_path: Path) -> None:
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        worker = IsolatedFileAnalyzer(
            tmp_path / "worker",
            artifact_store=DatabaseArtifactStore(app.state.db),
            l3_backend_mode="docker_warm",
            warm_pool_size=1,
        )
        try:
            pool = worker.warm_pool_backend
            assert pool is not None
            if not await pool.is_available():
                pytest.skip("Requires the local python:3.12-slim Docker image")
            assert await pool.warmup() == 1
            header = b"kind,amount,note\n"
            row = b"Hotel,5," + b"x" * (8192 - len(b"Hotel,5,\n")) + b"\n"
            rows = MAX_UPLOAD_BYTES // len(row)
            contents = header + row * (rows - 1) + row[: -len(header) - 1] + b"\n"
            assert len(contents) == MAX_UPLOAD_BYTES
            with tenant_scope(tenant_id="large", user_id="owner"):
                await app.state.file_analyzer.save_upload_async("expenses.csv", contents)
                stats = await worker.analyze_csv_isolated(
                    "expenses.csv", group_by="kind", value_col="amount"
                )
                assert stats["sandbox_backend"] == "docker_warm"
                assert stats["rows"] == rows
                assert stats["grouped"]["Hotel"]["sum"] == 5 * rows
                assert not list(worker.outputs_dir.iterdir())
        finally:
            await worker.close()
