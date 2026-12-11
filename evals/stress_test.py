from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
for p in (str(REPO_ROOT), str(BACKEND_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.router import DecisionResult, LLMResponse, LLMUsage, ToolCallItem
from aegis_pa.proactive.routines import RoutineScheduler
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec


class _StressRouter:
    """Fast concurrent deterministic LLM router simulating multi-step tool turns under load."""

    async def stream_chat(self, **kwargs: Any) -> LLMResponse:
        msgs = kwargs.get("messages") or []
        has_tool_res = any(m.get("role") == "tool" for m in msgs[-3:])
        await asyncio.sleep(0.015)
        if not has_tool_res:
            return LLMResponse(
                tool_calls=[ToolCallItem(f"tc_{int(time.time()*1e6)%100000}", "fast_read", '{"q":"ok"}')],
                finish_reason="tool_calls",
                model="stress-sim",
                usage=LLMUsage(180, 40),
            )
        return LLMResponse(
            content="并发压测响应完成。",
            finish_reason="stop",
            model="stress-sim",
            usage=LLMUsage(220, 35),
        )

    async def decide_binary(self, **kwargs: Any) -> DecisionResult:
        return DecisionResult(verdict=False, confidence=0.9, reason="noop", model="stress-0.6b", latency_ms=2.0)


def _pct(vals: list[float], p: float) -> float:
    s = sorted(vals)
    return round(s[min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))], 2) if s else 0.0


async def run_concurrency_chaos_stress(
    *,
    num_sessions: int = 20,
    overlapping_turns_per_session: int = 2,
) -> dict[str, Any]:
    """Run 20-session concurrent stress + Redis Lane lock serialization + 429 cooldown recovery test."""
    with tempfile.TemporaryDirectory(prefix="aegis_stress_") as td:
        tmp = Path(td)
        ws = tmp / "ws"
        ws.mkdir()
        (ws / "AGENTS.md").write_text("# AGENTS\nStress test.", encoding="utf-8")
        (ws / "MEMORY.md").write_text("# MEMORY\nCity: Shanghai", encoding="utf-8")

        db = DatabaseManager(f"sqlite+aiosqlite:///{tmp / 'stress.db'}")
        await db.init_schema()
        redis_cp = RedisControlPlane(None, use_memory_fallback=True)
        await redis_cp.connect()
        cfg = Settings(
            DATABASE_URL=f"sqlite+aiosqlite:///{tmp / 'stress.db'}",
            REDIS_URL="",
            AEGIS_AUTH_PASSPHRASE="stress",
            AEGIS_SESSION_SECRET="stress-sec",
        )
        cfg.workspace_dir = ws

        tree = SessionTreeStore(db=db, workspace_dir=ws)
        projector = ContextProjector(workspace_dir=ws)
        registry = ToolRegistry(projector=projector)
        router = _StressRouter()

        async def fast_read(_a: dict[str, Any]) -> ToolOutcome:
            await asyncio.sleep(0.01)
            return ToolOutcome(content="read_ok", details={"ok": True}, provenance="trusted_api")

        registry.register(ToolSpec("fast_read", "fast read", {"type": "object"}, "R0", "trusted_api", fast_read))
        runtime = AgentRuntime(
            settings=cfg,
            tree_store=tree,
            projector=projector,
            tool_registry=registry,
            llm_router=router,  # type: ignore[arg-type]
            redis_cp=redis_cp,
        )
        routines = RoutineScheduler(db=db, redis_cp=redis_cp, tool_registry=registry, llm_router=router)  # type: ignore[arg-type]

        try:
            sessions = [await tree.create_session(f"stress-{i}") for i in range(num_sessions)]
            rtn = await routines.create_routine(
                name="压测巡检", description="chaos", checks=[], summary_instruction="s", interval_minutes=60
            )
            await routines.run_routine(rtn["id"], override_snapshot="SNAP-0")

            latencies_ms: list[float] = []
            errors: list[str] = []

            async def _run_one_turn(sid: str, idx: int) -> None:
                t0 = time.perf_counter()
                try:
                    res = await runtime.run_turn(session_id=sid, user_message=f"并发请求 #{idx}")
                    if res["status"] != "completed":
                        errors.append(f"{sid}#{idx}: status={res['status']}")
                except Exception as exc:
                    errors.append(f"{sid}#{idx}: {type(exc).__name__}: {exc}")
                finally:
                    latencies_ms.append(round((time.perf_counter() - t0) * 1000, 2))

            t_start = time.perf_counter()
            # Fire num_sessions * overlapping_turns_per_session concurrent turns + 5 concurrent Routine ticks!
            tasks = [
                _run_one_turn(s["id"], k)
                for s in sessions
                for k in range(overlapping_turns_per_session)
            ]
            routine_tasks = [
                routines.run_routine(rtn["id"], override_snapshot="SNAP-0")
                for _ in range(5)
            ]
            await asyncio.gather(*tasks, *routine_tasks)
            wall_s = round(time.perf_counter() - t_start, 3)

            # Verify ZERO session tree corruption: every session must have a clean linear chain of 2 turns
            corrupted_sessions = 0
            for s in sessions:
                path = await tree.get_branch_path(s["id"])
                user_cnt = sum(1 for n in path if n["role"] == "user")
                asst_cnt = sum(1 for n in path if n["role"] == "assistant" and not n.get("tool_calls"))
                if user_cnt != overlapping_turns_per_session or asst_cnt != overlapping_turns_per_session:
                    corrupted_sessions += 1

            # Verify 429 wall-clock cooldown trigger & automatic expiry
            await redis_cp.set_cooldown("stress_provider_429", 0.5)
            cd_active = await redis_cp.cooldown_remaining("stress_provider_429")
            await asyncio.sleep(0.55)
            cd_recovered = await redis_cp.cooldown_remaining("stress_provider_429")

            total_turns = num_sessions * overlapping_turns_per_session
            return {
                "passed": (len(errors) == 0 and corrupted_sessions == 0 and cd_active > 0.1 and cd_recovered == 0.0),
                "concurrent_sessions": num_sessions,
                "total_turns": total_turns,
                "wall_seconds": wall_s,
                "throughput_turns_per_sec": round(total_turns / max(0.001, wall_s), 2),
                "p50_ms": _pct(latencies_ms, 0.50),
                "p95_ms": _pct(latencies_ms, 0.95),
                "errors_count": len(errors),
                "corrupted_sessions": corrupted_sessions,
                "cooldown_429_active_s": round(cd_active, 3),
                "cooldown_429_recovered": cd_recovered == 0.0,
            }
        finally:
            await redis_cp.close()
            await db.close()


if __name__ == "__main__":
    report = asyncio.run(run_concurrency_chaos_stress())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["passed"] else 1)
