from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

logger = logging.getLogger(__name__)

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
    ) -> None:
        self.image = image
        self.memory_limit = memory_limit
        self.cpus = cpus
        self.pids_limit = pids_limit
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
    ) -> None:
        self.workspace_dir = workspace_dir.resolve()
        self.uploads_dir = (self.workspace_dir / "uploads").resolve()
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.outputs_dir = (self.workspace_dir / "sandbox_outputs").resolve()
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        self.prefer_docker = prefer_docker
        self.docker_backend = DockerSandboxBackend(image=docker_image)
        self.subprocess_backend = SubprocessFallbackBackend()

    async def _pick_backend(self, *, require_docker: bool = False) -> L3ExecutionBackend:
        if self.prefer_docker and await self.docker_backend.is_available():
            return self.docker_backend
        if require_docker:
            raise RuntimeError(f"Hardened Docker L3 backend required but image '{self.docker_backend.image}' is unavailable")
        return self.subprocess_backend

    def _safe_resolve_file(self, filename: str) -> Path:
        raw_path = Path(filename)
        if ".." in raw_path.parts or raw_path.is_absolute():
            raise PermissionError("Path traversal blocked outside workspace/uploads")
        candidate = (self.uploads_dir / raw_path.name).resolve()
        if not str(candidate).startswith(str(self.uploads_dir)):
            raise PermissionError("Path traversal blocked outside workspace/uploads")
        if not candidate.is_file():
            raise FileNotFoundError(f"Uploaded file not found: {filename}")
        return candidate

    def save_upload(self, filename: str, data: bytes) -> dict[str, Any]:
        safe_name = Path(filename).name.replace("..", "_")
        target = (self.uploads_dir / safe_name).resolve()
        target.write_bytes(data)
        return {"filename": safe_name, "bytes": len(data), "path": str(target)}

    def list_uploads(self) -> list[dict[str, Any]]:
        out = []
        for p in sorted(self.uploads_dir.iterdir()):
            if p.is_file():
                out.append({"filename": p.name, "bytes": p.stat().st_size})
        return out

    async def analyze_csv_isolated(
        self,
        filename: str,
        group_by: str = "",
        value_col: str = "",
        *,
        use_docker: bool | None = None,
    ) -> dict[str, Any]:
        """Run deterministic CSV analysis in Docker container (when available) or clean-env subprocess."""
        target = self._safe_resolve_file(filename)
        if use_docker is False:
            backend: L3ExecutionBackend = self.subprocess_backend
        elif use_docker is True:
            backend = await self._pick_backend(require_docker=True)
        else:
            backend = await self._pick_backend(require_docker=False)

        res = await backend.run_python(
            script=_CSV_ANALYSIS_SCRIPT,
            args=[str(target), group_by, value_col],
            input_file=target,
            timeout_seconds=12.0,
        )
        if not res.ok:
            raise RuntimeError(res.stderr[:400] or f"L3 analysis failed (rc={res.returncode})")
        data = json.loads(res.stdout)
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
        input_file = self._safe_resolve_file(filename) if filename else None
        backend = await self._pick_backend(require_docker=require_docker)

        with tempfile.TemporaryDirectory(prefix="l3_out_", dir=str(self.outputs_dir)) as td:
            out_dir = Path(td)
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
        if not filename:
            files = analyzer.list_uploads()
            if not files:
                return ToolOutcome(content="工作区尚未上传任何 CSV 文件，请先在前端上传文件后再分析。", ok=False)
            filename = files[0]["filename"]
        group_by = str(args.get("group_by") or "").strip()
        value_col = str(args.get("value_col") or "").strip()
        try:
            stats = await analyzer.analyze_csv_isolated(filename, group_by=group_by, value_col=value_col)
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
                    "filename": {"type": "string", "description": "已上传文件名，如 expenses.csv"},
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
