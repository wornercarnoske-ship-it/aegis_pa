from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import statistics
import sys
from pathlib import Path
from typing import Any

from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec


class IsolatedFileAnalyzer:
    """L3 isolated CSV/JSON data analyzer: runs in clean-env subprocess with zero secrets & read-only path jail."""

    def __init__(self, workspace_dir: Path) -> None:
        self.uploads_dir = (workspace_dir / "uploads").resolve()
        self.uploads_dir.mkdir(parents=True, exist_ok=True)

    def _safe_resolve_file(self, filename: str) -> Path:
        candidate = (self.uploads_dir / Path(filename).name).resolve()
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

    async def analyze_csv_isolated(self, filename: str, group_by: str = "", value_col: str = "") -> dict[str, Any]:
        """Run deterministic CSV analysis in a stripped-environment child process (zero secret env vars)."""
        target = self._safe_resolve_file(filename)
        script = r"""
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
        # Stripped environment: ZERO API keys, ZERO vault keys, ZERO database URIs!
        clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONNOUSERSITE": "1"}
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",  # Isolated Python mode
            "-c",
            script,
            str(target),
            group_by,
            value_col,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=clean_env,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise TimeoutError("L3 file analysis timed out (10s)")
        if proc.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", errors="replace")[:400])
        return json.loads(stdout.decode("utf-8"))


def register_file_analysis_tools(registry: ToolRegistry, analyzer: IsolatedFileAnalyzer) -> None:
    async def analyze_uploaded_csv(args: dict[str, Any]) -> ToolOutcome:
        filename = str(args.get("filename") or "").strip()
        if not filename:
            files = analyzer.list_uploads()
            return ToolOutcome(
                content=f"当前 workspace/uploads 可分析文件：{json.dumps(files, ensure_ascii=False)}",
                details={"card_type": "file_list", "files": files},
                provenance="trusted_local",
            )
        stats = await analyzer.analyze_csv_isolated(
            filename,
            group_by=str(args.get("group_by") or ""),
            value_col=str(args.get("value_col") or ""),
        )
        content = (
            f"L3 隔离沙箱 CSV 分析完成（{filename}，共 {stats['rows']} 行，列：{stats['columns']}）：\n"
            f"数值统计：{json.dumps(stats['numeric_stats'], ensure_ascii=False)}\n"
            + (f"分组汇总：{json.dumps(stats['grouped'], ensure_ascii=False)}\n" if stats["grouped"] else "")
        )
        return ToolOutcome(
            content=content,
            details={"card_type": "csv_analysis", "filename": filename, **stats},
            provenance="trusted_local",
        )

    registry.register(
        ToolSpec(
            name="analyze_uploaded_csv",
            description="在 L3 零密钥隔离进程中统计分析用户上传的 CSV 账单或数据表（支持数值汇总与分组求和）。",
            parameters={
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "uploads 目录中的 CSV 文件名（留空则列出已上传文件）"},
                    "group_by": {"type": "string", "description": "可选，按某列分组统计"},
                    "value_col": {"type": "string", "description": "可选，配合 group_by 求和的数值列名"},
                },
            },
            risk_level="R0",
            provenance="trusted_local",
            category="sandbox",
            handler=analyze_uploaded_csv,
        )
    )
