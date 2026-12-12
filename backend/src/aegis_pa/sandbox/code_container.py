from __future__ import annotations

import asyncio
import base64
import csv
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import uuid
from abc import ABC, abstractmethod
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from aegis_pa.infra.artifact_store import ArtifactStore
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_UPLOAD_PREFIX = "uploads/"

_CSV_ANALYSIS_SCRIPT = r"""
import csv, json, statistics, sys
path, group_col, val_col = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
    reader = csv.DictReader(f)
    rows = list(reader)
cols = list(reader.fieldnames or [])
numeric_stats = {}
for c in cols:
    nums = []
    for r in rows:
        try:
            v = float(str(r.get(c, "")).replace(",", "").strip())
            nums.append(v)
        except Exception:
            pass
    if len(nums) >= max(1, len(rows) // 2):
        numeric_stats[c] = {
            "count": len(nums),
            "sum": round(sum(nums), 2),
            "mean": round(statistics.mean(nums), 2),
            "min": round(min(nums), 2),
            "max": round(max(nums), 2),
        }
grouped = {}
if group_col and group_col in cols:
    for r in rows:
        k = str(r.get(group_col) or "(空)")
        grouped.setdefault(k, {"count": 0, "sum": 0.0})
        grouped[k]["count"] += 1
        if val_col and val_col in cols:
            try:
                grouped[k]["sum"] = round(grouped[k]["sum"] + float(str(r.get(val_col, "0")).replace(",", "")), 2)
            except Exception:
                pass
print(json.dumps({
    "rows": len(rows),
    "columns": cols,
    "numeric_stats": numeric_stats,
    "grouped": grouped,
    "sample": rows[:5],
}, ensure_ascii=False))
"""


@dataclass
class SandboxExecResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    backend: str  # docker | subprocess
    elapsed_ms: float
    timed_out: bool = False


class L3ExecutionBackend(ABC):
    """Pluggable L3 OS/container execution backend."""

    name: str = "base"

    @abstractmethod
    async def run_python(
        self,
        *,
        script: str,
        args: list[str] | None = None,
        input_file: Path | None = None,
        output_dir: Path | None = None,
        timeout_seconds: float = 15.0,
    ) -> SandboxExecResult:
        raise NotImplementedError


class DockerSandboxBackend(L3ExecutionBackend):
    """Hardened ephemeral Docker container backend (--network=none --read-only --cap-drop=ALL --pids-limit=64)."""

    name = "docker"

    def __init__(
        self,
        *,
        image: str = "python:3.12-slim",
        memory_limit: str = "512m",
        cpus: str = "1.0",
        pids_limit: int = 64,
        runtime: str = "",
    ) -> None:
        self.image = image
        self.memory_limit = memory_limit
        self.cpus = cpus
        self.pids_limit = pids_limit
        self.runtime = runtime.strip()
        self._available_cache: bool | None = None

    async def is_available(self) -> bool:
        if self._available_cache is not None:
            return self._available_cache
        if not shutil.which("docker"):
            self._available_cache = False
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", "image", "inspect", self.image,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            rc = await asyncio.wait_for(proc.wait(), timeout=3.0)
            self._available_cache = rc == 0
            return self._available_cache
        except Exception:
            self._available_cache = False
            return False

    async def run_python(
        self,
        *,
        script: str,
        args: list[str] | None = None,
        input_file: Path | None = None,
        output_dir: Path | None = None,
        timeout_seconds: float = 15.0,
    ) -> SandboxExecResult:
        cname = f"aegis-l3-{uuid.uuid4().hex[:12]}"
        cmd: list[str] = [
            "docker", "run", "--rm",
            "--name", cname,
            *(["--runtime", self.runtime] if self.runtime else []),
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--pids-limit={self.pids_limit}",
            f"--memory={self.memory_limit}",
            f"--cpus={self.cpus}",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTHONNOUSERSITE=1",
        ]
        container_args = list(args or [])
        if input_file is not None:
            resolved_in = input_file.resolve()
            mount_target = f"/input/{resolved_in.name}"
            cmd.extend(["-v", f"{resolved_in}:{mount_target}:ro"])
            container_args = [mount_target if a == str(resolved_in) else a for a in container_args]
        if output_dir is not None:
            resolved_out = output_dir.resolve()
            resolved_out.mkdir(parents=True, exist_ok=True)
            cmd.extend(["-v", f"{resolved_out}:/output:rw"])

        cmd.extend([self.image, "python", "-I", "-c", script, *container_args])

        t0 = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        timed_out = False
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            timed_out = True
            proc.kill()
            await proc.wait()
            # Force-remove timed-out container so zero orphan containers remain
            rm = await asyncio.create_subprocess_exec(
                "docker", "rm", "-f", cname,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await rm.wait()
            elapsed = round((time.perf_counter() - t0) * 1000, 1)
            return SandboxExecResult(
                ok=False,
                returncode=124,
                stdout="",
                stderr=f"L3 Docker sandbox timed out after {timeout_seconds}s",
                backend="docker",
                elapsed_ms=elapsed,
                timed_out=True,
            )

        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        rc = proc.returncode if proc.returncode is not None else -1
        return SandboxExecResult(
            ok=rc == 0,
            returncode=rc,
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            backend="docker",
            elapsed_ms=elapsed,
            timed_out=timed_out,
        )


class DockerWarmPoolBackend(DockerSandboxBackend):
    """Pre-warmed ephemeral hardened Docker container pool with strict single-use burn-after-exec."""

    name = "docker_warm"

    def __init__(
        self,
        *,
        pool_size: int = 2,
        image: str = "python:3.12-slim",
        memory_limit: str = "512m",
        cpus: str = "1.0",
        pids_limit: int = 64,
        runtime: str = "",
    ) -> None:
        super().__init__(
            image=image,
            memory_limit=memory_limit,
            cpus=cpus,
            pids_limit=pids_limit,
            runtime=runtime,
        )
        self.pool_size = max(1, pool_size)
        self._warm_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=max(2, self.pool_size * 2))
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    async def _spawn_warm_container(self) -> str | None:
        if self._closed or not await self.is_available():
            return None
        cname = f"aegis-warm-{uuid.uuid4().hex[:12]}"
        cmd = [
            "docker", "run", "-d", "--rm",
            "--name", cname,
            *(["--runtime", self.runtime] if self.runtime else []),
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--pids-limit={self.pids_limit}",
            f"--memory={self.memory_limit}",
            f"--cpus={self.cpus}",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTHONNOUSERSITE=1",
            self.image,
            "sleep", "300",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        if proc.returncode != 0:
            return None
        return cname

    async def warmup(self) -> int:
        created = 0
        while self._warm_queue.qsize() < self.pool_size and not self._closed:
            cname = await self._spawn_warm_container()
            if not cname:
                break
            try:
                self._warm_queue.put_nowait(cname)
                created += 1
            except asyncio.QueueFull:
                await self._destroy_container(cname)
                break
        return created

    def _schedule_replenish(self) -> None:
        if self._closed:
            return

        async def _replenish() -> None:
            if self._warm_queue.qsize() < self.pool_size and not self._closed:
                cname = await self._spawn_warm_container()
                if cname:
                    try:
                        self._warm_queue.put_nowait(cname)
                    except asyncio.QueueFull:
                        await self._destroy_container(cname)

        t = asyncio.create_task(_replenish())
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)

    @staticmethod
    async def _destroy_container(cname: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            "docker", "rm", "-f", cname,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=5.0)

    async def run_python(
        self,
        *,
        script: str,
        args: list[str] | None = None,
        input_file: Path | None = None,
        output_dir: Path | None = None,
        timeout_seconds: float = 15.0,
    ) -> SandboxExecResult:
        if output_dir is not None:
            return await super().run_python(
                script=script,
                args=args,
                input_file=input_file,
                output_dir=output_dir,
                timeout_seconds=timeout_seconds,
            )

        cname: str | None = None
        try:
            cname = self._warm_queue.get_nowait()
        except asyncio.QueueEmpty:
            cname = await self._spawn_warm_container()

        if not cname:
            return await super().run_python(
                script=script, args=args, input_file=input_file, timeout_seconds=timeout_seconds
            )

        # Replenish warm pool asynchronously; NEVER reuse the checked-out container after execution!
        self._schedule_replenish()
        t0 = time.perf_counter()
        timed_out = False
        try:
            eff_args = list(args or [])
            preamble = ""
            if input_file is not None:
                in_target = f"/tmp/{input_file.name}"
                preamble = (
                    "import shutil as _shutil, sys as _sys\n"
                    f"with open({in_target!r}, 'wb') as _file:\n"
                    "    _shutil.copyfileobj(_sys.stdin.buffer, _file)\n"
                )
                eff_args = [in_target if a == str(input_file.resolve()) else a for a in eff_args]

            wrapped_script = preamble + script
            # Let docker stream the file descriptor directly. The process arguments
            # contain only the script and paths, independent of the upload size.
            with (input_file.open("rb") if input_file else nullcontext(asyncio.subprocess.DEVNULL)) as stdin:
                proc = await asyncio.create_subprocess_exec(
                    "docker", "exec", "-i", cname, "python", "-I", "-c", wrapped_script, *eff_args,
                    stdin=stdin,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                timed_out = True
                proc.kill()
                await proc.wait()
                stdout_b, stderr_b = b"", f"L3 warm container timed out after {timeout_seconds}s".encode("utf-8")
            rc = proc.returncode if proc.returncode is not None else (124 if timed_out else -1)
            elapsed = round((time.perf_counter() - t0) * 1000, 1)
            return SandboxExecResult(
                ok=(not timed_out) and rc == 0,
                returncode=rc,
                stdout=stdout_b.decode("utf-8", errors="replace"),
                stderr=stderr_b.decode("utf-8", errors="replace"),
                backend="docker_warm",
                elapsed_ms=elapsed,
                timed_out=timed_out,
            )
        finally:
            await self._destroy_container(cname)

    async def close(self) -> None:
        self._closed = True
        for t in list(self._bg_tasks):
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        while not self._warm_queue.empty():
            cname = self._warm_queue.get_nowait()
            await self._destroy_container(cname)


class RemoteMicroVMBackend(L3ExecutionBackend):
    """Remote MicroVM sandbox HTTP client (Firecracker / E2B / remote gVisor gateway)."""

    name = "microvm_http"

    def __init__(self, *, remote_url: str, bearer_token: str = "") -> None:
        if not remote_url:
            raise ValueError("RemoteMicroVMBackend requires non-empty remote_url")
        self.remote_url = remote_url.rstrip("/")
        self.bearer_token = bearer_token
        self._client = httpx.AsyncClient(timeout=20.0, trust_env=False)

    async def run_python(
        self,
        *,
        script: str,
        args: list[str] | None = None,
        input_file: Path | None = None,
        output_dir: Path | None = None,
        timeout_seconds: float = 15.0,
    ) -> SandboxExecResult:
        ctx = get_tenant_context()
        headers = {
            "Content-Type": "application/json",
            "X-Tenant-Id": ctx.tenant_id,
            "X-User-Id": ctx.user_id,
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"

        payload: dict[str, Any] = {
            "script": script,
            "args": list(args or []),
            "timeout_seconds": timeout_seconds,
        }
        if input_file is not None and input_file.is_file():
            payload["input_filename"] = input_file.name
            payload["input_b64"] = base64.b64encode(input_file.read_bytes()).decode("ascii")

        t0 = time.perf_counter()
        resp = await self._client.post(
            f"{self.remote_url}/v1/exec",
            json=payload,
            headers=headers,
            timeout=timeout_seconds + 5.0,
        )
        resp.raise_for_status()
        data = resp.json()
        elapsed = float(data.get("elapsed_ms") or round((time.perf_counter() - t0) * 1000, 1))
        return SandboxExecResult(
            ok=bool(data.get("ok")),
            returncode=int(data.get("returncode") if data.get("returncode") is not None else (0 if data.get("ok") else 1)),
            stdout=str(data.get("stdout") or ""),
            stderr=str(data.get("stderr") or ""),
            backend="microvm_http",
            elapsed_ms=elapsed,
            timed_out=bool(data.get("timed_out", False)),
        )

    async def close(self) -> None:
        await self._client.aclose()


class SubprocessFallbackBackend(L3ExecutionBackend):
    """Zero-secret stripped-environment isolated Python subprocess fallback (when Docker is unavailable)."""

    name = "subprocess"

    async def run_python(
        self,
        *,
        script: str,
        args: list[str] | None = None,
        input_file: Path | None = None,
        output_dir: Path | None = None,
        timeout_seconds: float = 15.0,
    ) -> SandboxExecResult:
        clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONNOUSERSITE": "1"}
        t0 = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            script,
            *(args or []),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=clean_env,
            start_new_session=True,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            elapsed = round((time.perf_counter() - t0) * 1000, 1)
            return SandboxExecResult(
                ok=False,
                returncode=124,
                stdout="",
                stderr=f"L3 subprocess timed out after {timeout_seconds}s",
                backend="subprocess",
                elapsed_ms=elapsed,
                timed_out=True,
            )
        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        rc = proc.returncode if proc.returncode is not None else -1
        return SandboxExecResult(
            ok=rc == 0,
            returncode=rc,
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            backend="subprocess",
            elapsed_ms=elapsed,
        )


class IsolatedFileAnalyzer:
    """L3 isolated data & Python analyzer: prefers hardened Docker container, falls back to clean-env subprocess."""

    def __init__(
        self,
        workspace_dir: Path,
        *,
        prefer_docker: bool = True,
        docker_image: str = "python:3.12-slim",
        l3_backend_mode: str = "docker",  # docker | docker_warm | gvisor | microvm_http | subprocess
        warm_pool_size: int = 0,
        docker_runtime: str = "",
        remote_sandbox_url: str = "",
        remote_sandbox_token: str = "",
        artifact_store: ArtifactStore | None = None,
    ) -> None:
        self.workspace_dir = workspace_dir.resolve()
        self.artifact_store = artifact_store
        self.uploads_dir = (self.workspace_dir / "uploads").resolve()
        if self.artifact_store is None:
            self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.outputs_dir = (self.workspace_dir / "sandbox_outputs").resolve()
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        self.prefer_docker = prefer_docker
        self.l3_backend_mode = l3_backend_mode
        eff_runtime = "runsc" if l3_backend_mode == "gvisor" else docker_runtime
        self.docker_backend = DockerSandboxBackend(image=docker_image, runtime=eff_runtime)
        self.warm_pool_backend: DockerWarmPoolBackend | None = (
            DockerWarmPoolBackend(
                pool_size=max(1, warm_pool_size or 2),
                image=docker_image,
                runtime=eff_runtime,
            )
            if l3_backend_mode == "docker_warm" or warm_pool_size > 0
            else None
        )
        self.remote_microvm_backend: RemoteMicroVMBackend | None = (
            RemoteMicroVMBackend(remote_url=remote_sandbox_url, bearer_token=remote_sandbox_token)
            if remote_sandbox_url and l3_backend_mode == "microvm_http"
            else None
        )
        self.subprocess_backend = SubprocessFallbackBackend()

    def _tenant_uploads_dir(self) -> Path:
        ctx = get_tenant_context()
        if ctx.is_default:
            return self.uploads_dir
        d = (self.uploads_dir / ctx.tenant_id / ctx.user_id).resolve()
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def _pick_backend(self, *, require_docker: bool = False) -> L3ExecutionBackend:
        if self.remote_microvm_backend is not None and not require_docker:
            return self.remote_microvm_backend
        if self.warm_pool_backend is not None and self.prefer_docker and await self.warm_pool_backend.is_available():
            return self.warm_pool_backend
        if self.prefer_docker and await self.docker_backend.is_available():
            return self.docker_backend
        if require_docker:
            raise RuntimeError(f"Hardened Docker L3 backend required but image '{self.docker_backend.image}' is unavailable")
        return self.subprocess_backend

    @staticmethod
    def _filename(filename: str) -> str:
        name = filename.strip()
        if name in ("", ".", "..") or any(c in name for c in ("/", "\\", ":", "\x00")):
            raise PermissionError("Path traversal blocked outside workspace/uploads")
        if len(_UPLOAD_PREFIX + name) > 200 or len(name.encode("utf-8")) > 255:
            raise ValueError("上传文件名过长")
        return name

    def _local_file(self, filename: str) -> Path:
        tdir = self._tenant_uploads_dir()
        candidate = tdir / self._filename(filename)
        if candidate.is_symlink() or candidate.resolve().parent != tdir:
            raise PermissionError("Path traversal blocked outside workspace/uploads")
        return candidate

    def _safe_resolve_file(self, filename: str) -> Path:
        candidate = self._local_file(filename)
        if not candidate.is_file():
            raise FileNotFoundError(f"Uploaded file not found: {filename}")
        return candidate

    def save_upload(self, filename: str, data: bytes) -> dict[str, Any]:
        if self.artifact_store is not None:
            raise RuntimeError("Shared storage requires await save_upload_async()")
        target = self._local_file(filename)
        target.write_bytes(data)
        return {"filename": target.name, "bytes": len(data), "path": str(target)}

    def list_uploads(self) -> list[dict[str, Any]]:
        if self.artifact_store is not None:
            raise RuntimeError("Shared storage requires await list_uploads_async()")
        out = []
        tdir = self._tenant_uploads_dir()
        for p in sorted(tdir.iterdir()):
            if p.is_file() and not p.is_symlink():
                out.append({"filename": p.name, "bytes": p.stat().st_size})
        return out

    async def save_upload_async(self, filename: str, data: bytes) -> dict[str, Any]:
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("文件超过 10MB 上限")
        if self.artifact_store is None:
            return await asyncio.to_thread(self.save_upload, filename, data)
        name = self._filename(filename)
        key = _UPLOAD_PREFIX + name
        await self.artifact_store.put_bytes(key, data)
        return {"filename": name, "bytes": len(data), "path": key}

    async def list_uploads_async(self) -> list[dict[str, Any]]:
        if self.artifact_store is None:
            return await asyncio.to_thread(self.list_uploads)
        sizes = await self.artifact_store.list_sizes(_UPLOAD_PREFIX)
        return [
            {"filename": key[len(_UPLOAD_PREFIX):], "bytes": sizes[key]}
            for key in sorted(sizes) if key.startswith(_UPLOAD_PREFIX) and key != _UPLOAD_PREFIX
            and "/" not in key[len(_UPLOAD_PREFIX):]
        ]

    async def _input_file(self, name: str, directory: Path) -> Path:
        if self.artifact_store is None:
            return self._safe_resolve_file(name)
        name = self._filename(name)
        data = await self.artifact_store.get_bytes(_UPLOAD_PREFIX + name)
        if data is None:
            raise FileNotFoundError(f"Uploaded file not found: {name}")
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("文件超过 10MB 上限")
        directory.mkdir()
        target = directory / name
        await asyncio.to_thread(target.write_bytes, data)
        return target

    async def close(self) -> None:
        if self.warm_pool_backend is not None:
            await self.warm_pool_backend.close()
        if self.remote_microvm_backend is not None:
            await self.remote_microvm_backend.close()

    @staticmethod
    def _merge_csv_files(sources: list[Path], target: Path) -> None:
        header = None
        with target.open("w", encoding="utf-8", newline="") as out:
            writer = csv.writer(out)
            for path in sources:
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    reader = csv.reader(stream, strict=True)
                    fields = next(reader, None)
                    if not fields or len(set(fields)) != len(fields):
                        raise ValueError(f"CSV 表头无效: {path.name}")
                    if header is None:
                        header = fields
                        writer.writerow(header)
                    elif fields != header:
                        raise ValueError(f"CSV 列名或顺序不一致: {path.name}")
                    for row in reader:
                        if not row:
                            continue
                        if len(row) != len(header):
                            raise ValueError(f"CSV 列数不一致: {path.name} 第 {reader.line_num} 行")
                        writer.writerow(row)

    async def analyze_csv_isolated(
        self,
        filename: str,
        group_by: str = "",
        value_col: str = "",
        *,
        use_docker: bool | None = None,
        filenames: list[str] | None = None,
    ) -> dict[str, Any]:
        """Analyze a single file or combine same-schema uploads in a private temporary directory."""
        names = filenames or [filename]
        if not 1 <= len(names) <= 20:
            raise ValueError("每次可合并 1 至 20 份 CSV")
        names = [self._filename(name) for name in names]
        if len(set(names)) != len(names):
            raise ValueError("请勿重复指定同一份 CSV")
        if use_docker is False:
            backend: L3ExecutionBackend = self.subprocess_backend
        elif use_docker is True:
            backend = await self._pick_backend(require_docker=True)
        else:
            backend = await self._pick_backend(require_docker=False)

        with tempfile.TemporaryDirectory(dir=self.outputs_dir, prefix="csv-") as td:
            # Private, per-execution files preserve filenames and avoid collisions
            # with the merge target (including a user upload named merged.csv).
            sources = [
                await self._input_file(name, Path(td) / str(i)) for i, name in enumerate(names)
            ]
            target = sources[0]
            if len(sources) > 1:
                target = Path(td) / "merged.csv"
                await asyncio.to_thread(self._merge_csv_files, sources, target)
            res = await backend.run_python(
                script=_CSV_ANALYSIS_SCRIPT,
                args=[str(target), group_by, value_col],
                input_file=target,
                timeout_seconds=12.0,
            )
        if not res.ok:
            raise RuntimeError(res.stderr[:400] or f"L3 analysis failed (rc={res.returncode})")
        data = json.loads(res.stdout)
        data["source_files"] = [p.name for p in sources]
        data["sandbox_backend"] = res.backend
        data["elapsed_ms"] = res.elapsed_ms
        return data

    async def run_isolated_python(
        self,
        code: str,
        *,
        filename: str = "",
        timeout_seconds: float = 12.0,
        require_docker: bool = False,
    ) -> dict[str, Any]:
        """Execute bounded analytical Python script inside L3 Docker container (no net, read-only rootfs, zero secrets)."""
        if len(code) > 10_000:
            raise ValueError("Script exceeds 10,000 char limit")
        backend = await self._pick_backend(require_docker=require_docker)

        with tempfile.TemporaryDirectory(prefix="l3_out_", dir=str(self.outputs_dir)) as td:
            input_file = await self._input_file(filename, Path(td) / "input") if filename else None
            out_dir = Path(td) / "output"
            out_dir.mkdir()
            args = [str(input_file)] if input_file else []
            res = await backend.run_python(
                script=code,
                args=args,
                input_file=input_file,
                output_dir=out_dir,
                timeout_seconds=timeout_seconds,
            )
            artifacts = [p.name for p in sorted(out_dir.iterdir()) if p.is_file()]
            return {
                "ok": res.ok,
                "returncode": res.returncode,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:1200],
                "backend": res.backend,
                "elapsed_ms": res.elapsed_ms,
                "timed_out": res.timed_out,
                "artifacts": artifacts,
            }


def register_file_analysis_tools(registry: ToolRegistry, analyzer: IsolatedFileAnalyzer) -> None:
    async def analyze_uploaded_csv(args: dict[str, Any]) -> ToolOutcome:
        filename = str(args.get("filename") or "").strip()
        names = args.get("filenames")
        if names is not None:
            if filename or not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
                return ToolOutcome(content="请提供单个 filename 或非空 filenames 列表。", ok=False)
            filename = ", ".join(names)
        group_by = str(args.get("group_by") or "").strip()
        value_col = str(args.get("value_col") or "").strip()
        try:
            if not filename:
                files = await analyzer.list_uploads_async()
                filename = next((f["filename"] for f in files if f["filename"].lower().endswith(".csv")), "")
                if not filename:
                    return ToolOutcome(content="工作区尚未上传任何 CSV 文件，请先在前端上传文件后再分析。", ok=False)
            stats = await analyzer.analyze_csv_isolated(filename, group_by=group_by, value_col=value_col, filenames=names)
        except Exception as exc:
            return ToolOutcome(content=f"L3 隔离分析失败：{exc}", ok=False)

        content = (
            f"L3 隔离分析完成（backend={stats.get('sandbox_backend')}, 文件={filename}, 共 {stats['rows']} 行，"
            f"耗时 {stats.get('elapsed_ms')}ms）：\n"
            f"列：{', '.join(stats['columns'])}\n"
            f"数值统计：{json.dumps(stats['numeric_stats'], ensure_ascii=False)}\n"
            + (f"分组汇总：{json.dumps(stats['grouped'], ensure_ascii=False)}" if stats.get("grouped") else "")
        )
        return ToolOutcome(
            content=content,
            details={"card_type": "csv_analysis", "filename": filename, **stats},
            provenance="trusted_local",
        )

    async def run_sandbox_python(args: dict[str, Any]) -> ToolOutcome:
        code = str(args.get("code") or "").strip()
        filename = str(args.get("filename") or "").strip()
        if not code:
            return ToolOutcome(content="请提供要在 L3 隔离容器执行的 Python 分析代码。", ok=False)
        try:
            res = await analyzer.run_isolated_python(code, filename=filename)
        except Exception as exc:
            return ToolOutcome(content=f"L3 容器分析执行被拦截或失败：{exc}", ok=False)
        status = "成功" if res["ok"] else f"失败(rc={res['returncode']})"
        content = (
            f"L3 容器分析{status}（backend={res['backend']}, 耗时 {res['elapsed_ms']}ms）：\n"
            + (f"[stdout]\n{res['stdout']}\n" if res["stdout"] else "")
            + (f"[stderr]\n{res['stderr']}" if res["stderr"] else "")
        ).strip()
        return ToolOutcome(
            content=content,
            details={"card_type": "l3_sandbox", **res},
            provenance="trusted_local",
            ok=bool(res["ok"]),
        )

    registry.register(
        ToolSpec(
            name="analyze_uploaded_csv",
            description="在 L3 无网只读隔离容器（或零密钥进程）中统计分析用户上传的 CSV 账单或数据表（支持数值汇总与分组求和）。",
            parameters={
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "单个已上传文件名，如 expenses.csv"},
                    "filenames": {
                        "type": "array", "items": {"type": "string"}, "maxItems": 20,
                        "description": "需合并统计的同列 CSV 文件名列表，与 filename 二选一",
                    },
                    "group_by": {"type": "string", "description": "可选，按哪一列分组汇总"},
                    "value_col": {"type": "string", "description": "可选，分组求和的数值列名"},
                },
            },
            risk_level="R0",
            provenance="trusted_local",
            category="sandbox",
            handler=analyze_uploaded_csv,
        )
    )

    registry.register(
        ToolSpec(
            name="run_sandbox_python",
            description=(
                "在 L3 无网只读 Docker 容器（--network=none --read-only --cap-drop=ALL --pids-limit=64，零宿主机密钥）"
                "中运行受控 Python 数据统计脚本，可选只读挂载单个已上传数据文件（sys.argv[1]）。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "要执行的 Python 统计分析脚本"},
                    "filename": {"type": "string", "description": "可选，只读挂载到 sys.argv[1] 的已上传文件名"},
                },
                "required": ["code"],
            },
            risk_level="R0",
            provenance="trusted_local",
            category="sandbox",
            handler=run_sandbox_python,
        )
    )
