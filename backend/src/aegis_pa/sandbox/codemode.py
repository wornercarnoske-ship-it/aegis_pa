from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from typing import Any

import pydantic_monty

from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

logger = logging.getLogger(__name__)


class ScriptSandbox(ABC):
    """Pluggable L1 orchestration sandbox interface (Monty default, QuickJS/other pluggable)."""

    @abstractmethod
    async def execute(
        self,
        code: str,
        *,
        external_lookup: dict[str, Any],
        max_memory_bytes: int = 16 * 1024 * 1024,
        max_duration_secs: float = 15.0,
    ) -> tuple[Any, list[str]]:
        raise NotImplementedError


class MontyScriptSandbox(ScriptSandbox):
    """L1 Pydantic Monty Rust-powered micro-sandbox: <10ms startup, zero OS/FS/network."""

    def __init__(self) -> None:
        self._monty: pydantic_monty.AsyncMonty | None = None

    async def start(self) -> None:
        if self._monty is None:
            self._monty = pydantic_monty.AsyncMonty()
            await self._monty.__aenter__()

    async def close(self) -> None:
        if self._monty is not None:
            await self._monty.__aexit__(None, None, None)
            self._monty = None

    async def execute(
        self,
        code: str,
        *,
        external_lookup: dict[str, Any],
        max_memory_bytes: int = 16 * 1024 * 1024,
        max_duration_secs: float = 15.0,
    ) -> tuple[Any, list[str]]:
        await self.start()
        assert self._monty is not None
        logs: list[str] = []
        limits: pydantic_monty.ResourceLimits = {
            "max_memory": max_memory_bytes,
            "max_turn_duration_secs": max_duration_secs,
            "max_recursion_depth": 64,
            "max_suspensions": 40,
        }
        async with self._monty.checkout(limits=limits) as session:
            result = await session.feed_run(
                code,
                external_lookup=external_lookup,
                print_callback=lambda _stream, txt: logs.append(str(txt)),
            )
        return result, logs


def register_codemode_tool(registry: ToolRegistry, sandbox: ScriptSandbox) -> None:
    """Register L1 Codemode orchestration tool (R0-only subcalls, hard write-bypass guard)."""

    async def codemode_run(args: dict[str, Any]) -> ToolOutcome:
        code = str(args.get("code") or "").strip()
        if not code or len(code) > 8_000:
            reason = ("请提供要在 L1 Monty 沙箱中执行的 Python 编排代码。" if not code
                      else "Codemode 代码超过 8000 字符上限，请精简编排逻辑。")
            return ToolOutcome(
                content=reason, ok=False,
                details={"card_type": "codemode", "ok": False, "error": reason,
                         "subcalls": [], "subcalls_count": 0, "elapsed_ms": 0.0, "raw_subcall_chars": 0},
            )

        subcall_logs: list[dict[str, Any]] = []
        raw_subcall_chars = 0
        saw_untrusted = False
        saw_private = False

        def list_readonly_tools() -> list[dict[str, str]]:
            return [
                {"name": s.name, "description": s.description[:120], "category": s.category}
                for s in registry.list_specs()
                if s.risk_level == "R0" and s.name != "codemode_run"
            ]

        async def call_tool(name: str, tool_args: dict[str, Any] | None = None) -> dict[str, Any]:
            nonlocal raw_subcall_chars, saw_untrusted, saw_private
            if len(subcall_logs) >= 16:
                raise RuntimeError("Codemode subcall limit (16) reached")
            spec = registry.get_spec(str(name))
            if spec is None:
                raise ValueError(f"Unknown tool: {name}")
            if spec.risk_level != "R0" or spec.name == "codemode_run":
                raise PermissionError(
                    f"Codemode L1 sandbox ONLY allows R0 read-only tools; blocked '{spec.name}' ({spec.risk_level})"
                )
            # Reserve the slot before yielding. Parallel calls must share the same limit.
            log = {"tool": spec.name, "ok": False, "provenance": spec.provenance}
            subcall_logs.append(log)
            st = time.perf_counter()
            try:
                outcome = await spec.handler(dict(tool_args or {}))
            finally:
                log["latency_ms"] = round((time.perf_counter() - st) * 1000, 1)
            raw_subcall_chars += len(outcome.content) + len(json.dumps(outcome.details, ensure_ascii=False, default=str))

            prov = outcome.provenance or spec.provenance
            if prov in TurnTaintState.UNTRUSTED_PROVENANCES:
                saw_untrusted = True
            if prov in TurnTaintState.PRIVATE_PROVENANCES:
                saw_private = True

            log.update(ok=outcome.ok, provenance=prov)
            return {
                "ok": outcome.ok,
                "content": outcome.content,
                "details": outcome.details,
                "cached": outcome.cached,
            }

        t0 = time.perf_counter()
        try:
            result, stdout_logs = await sandbox.execute(
                code,
                external_lookup={
                    "call_tool": call_tool,
                    "list_readonly_tools": list_readonly_tools,
                },
                max_memory_bytes=20 * 1024 * 1024,
                max_duration_secs=25.0,
            )
        except Exception as exc:
            return ToolOutcome(
                content=f"L1 Monty 沙箱拦截或执行失败 ({type(exc).__name__}): {exc}",
                details={
                    "card_type": "codemode",
                    "ok": False,
                    "error": str(exc),
                    "subcalls_count": len(subcall_logs),
                    "subcalls": subcall_logs,
                    "raw_subcall_chars": raw_subcall_chars,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                },
                provenance="public_web" if saw_untrusted else ("private_email" if saw_private else "harness_policy"),
                ok=False,
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        result_json = json.dumps(result, ensure_ascii=False, indent=2, default=str) if result is not None else ""
        stdout_text = "".join(stdout_logs).strip()
        filtered_chars = len(result_json) + len(stdout_text)
        reduction_pct = (
            round(max(0.0, (1.0 - filtered_chars / raw_subcall_chars) * 100.0), 1)
            if raw_subcall_chars > 0
            else 0.0
        )

        # Preserve strict provenance inheritance: if any subcall touched untrusted data, whole output is untrusted!
        out_prov = "public_web" if saw_untrusted else ("private_email" if saw_private else "trusted_local")

        parts = [
            f"L1 Monty Codemode 执行完成（耗时 {elapsed_ms}ms，子调用 {len(subcall_logs)} 次，"
            f"原始中间文本 {raw_subcall_chars} 字符 -> 精炼输出 {filtered_chars} 字符，压缩 {reduction_pct}%）："
        ]
        if stdout_text:
            parts.append(f"[stdout]\n{stdout_text[:2000]}")
        if result_json:
            parts.append(f"[return]\n{result_json[:4000]}")

        return ToolOutcome(
            content="\n\n".join(parts),
            details={
                "card_type": "codemode",
                "ok": True,
                "elapsed_ms": elapsed_ms,
                "subcalls_count": len(subcall_logs),
                "subcalls": subcall_logs,
                "raw_subcall_chars": raw_subcall_chars,
                "filtered_output_chars": filtered_chars,
                "token_reduction_pct": reduction_pct,
                "result": result,
            },
            provenance=out_prov,
        )

    registry.register(
        ToolSpec(
            name="codemode_run",
            description=(
                "在 L1 Pydantic Monty 零OS/零网络 Rust 微沙箱中执行短 Python 编排脚本，"
                "使用 `await asyncio.gather(call_tool(...), ...)` 一轮并发查询多个只读工具（如同时查多只股票+汇率+多家酒店）"
                "并在沙箱内过滤排序，极大减少中间 Token 消耗与多轮往返延迟。仅允许调用 R0 只读工具。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": (
                            "要在 Monty 沙箱运行的 Python 代码片段，最后一行表达式作为返回值。"
                            "用 import asyncio 和 await asyncio.gather 并发调用 await call_tool(name, args_dict)。"
                            "每次返回字典，顶层只有 ok、content、details、cached。先检查 r['ok']，"
                            "结构化字段在 r['details'] 中，例如 stock_quote 的 price，fx_convert 的 rate 和 converted。"
                            "值缺失时应报告缺失原因，避免对空值做计算或格式化。可用 list_readonly_tools() 查询只读工具。"
                        ),
                    }
                },
                "required": ["code"],
            },
            risk_level="R0",
            provenance="trusted_local",
            category="sandbox",
            handler=codemode_run,
        )
    )
