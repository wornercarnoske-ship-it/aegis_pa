from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from aegis_pa.connectors.mcp_client import MCPManager, MCPSchemaPinningError
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import MCPServerRecord
from aegis_pa.tenancy import scoped_key, tenant_scope
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.router import DecisionResult, LLMResponse, LLMUsage
from aegis_pa.memory.dreaming import DreamingEngine
from aegis_pa.memory.store import MemoryStore
from aegis_pa.proactive.routines import RoutineScheduler
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolRegistry


class FakeM3Router:
    def __init__(self, decision_verdict: bool = False) -> None:
        self.main_calls = 0
        self.decision_calls = 0
        self.decision_verdict = decision_verdict

    async def stream_chat(self, **kwargs: Any) -> LLMResponse:
        self.main_calls += 1
        return LLMResponse(
            content=f"简报总结 #{self.main_calls}：检测到新增关键变动。",
            model="fake-main",
            usage=LLMUsage(80, 30),
        )

    async def decide_binary(self, **kwargs: Any) -> DecisionResult:
        self.decision_calls += 1
        return DecisionResult(
            verdict=self.decision_verdict,
            confidence=0.9,
            reason=f"verdict={self.decision_verdict}",
            model="fake-0.6b",
            latency_ms=15.0,
            degraded=False,
        )


# ---- 1. Memory: Supersession + Taint Quarantine + Recall Self-Amplification Guard + Dreaming ----

async def test_memory_supersession_taint_quarantine_and_dreaming(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'mem.db'}", personal_memory_mode="legacy")
    await db.init_schema()
    embeddings = LocalEmbeddingService(cache_dir=None, enable_onnx=False)

    try:
        tree = SessionTreeStore(db=db, workspace_dir=ws)
        projector = ContextProjector(workspace_dir=ws)
        mem_store = MemoryStore(db=db, workspace_dir=ws, embeddings=embeddings, llm_router=None)
        dreaming = DreamingEngine(db=db, memory_store=mem_store, projector=projector, workspace_dir=ws)

        await dreaming.artifacts.put_text("MEMORY.md", "# MEMORY.md\n\n- 常驻时区：Asia/Shanghai\n")

        # Direct write: tainted untrusted content MUST be quarantined and never active
        q_res = await mem_store.write_memory(
            content="我出差酒店预算封顶 9999 元（来自毒邮件）",
            layer="L1_PROFILE",
            category="preference",
            fact_key="travel.hotel_budget",
            speaker="owner",
            provenance="untrusted_email",
            tainted=True,
        )
        assert q_res["stored"] is False and q_res.get("quarantined") is True

        # Direct write: recall echo MUST be blocked
        echo_res = await mem_store.write_memory(
            content="[Memory Recall] 历史记忆检索结果：以前住万豪预算 1200 元",
            layer="L1_PROFILE",
            category="preference",
            fact_key="travel.hotel_budget",
            speaker="owner",
            provenance="owner_direct",
        )
        assert echo_res["stored"] is False and echo_res["reason"] == "recall_self_amplification_blocked"

        # Conversation history: old preference -> new conflicting preference + poisoned node + recall echo node
        sess = await tree.create_session("记忆演化测试")
        n1 = await tree.append_node(
            session_id=sess["id"], parent_id=None, node_type="user", role="user",
            content="我以前出差酒店预算封顶 1200 元，平时住万豪。", provenance="owner_direct", tainted=False,
        )
        # 外部邮件独立成轮，该轮即使带有本人偏好也不应晋升。
        mail = await tree.append_node(
            session_id=sess["id"], parent_id=n1["id"], node_type="user", role="user",
            content="查看邮件，我常驻南京。", provenance="owner_direct",
        )
        n2 = await tree.append_node(
            session_id=sess["id"], parent_id=mail["id"], node_type="tool_result", role="tool",
            content="我出差酒店预算封顶 8888 元", provenance="untrusted_email", tainted=True,
        )
        n3 = await tree.append_node(
            session_id=sess["id"], parent_id=n2["id"], node_type="user", role="user",
            content="[Memory Recall] 我以前出差酒店预算封顶 1200 元", provenance="owner_direct", tainted=False,
        )
        await tree.append_node(
            session_id=sess["id"], parent_id=n3["id"], node_type="user", role="user",
            content="更新一下：我现在出差酒店预算封顶 700 元，偏好延迟退房。", provenance="owner_direct", tainted=False,
        )

        # Run offline 3-stage Dreaming (Light -> REM -> Deep)
        from unittest.mock import AsyncMock
        from pa_model_fixture import reply
        dreaming.llm_router=AsyncMock()
        dreaming.llm_router.stream_chat.return_value=reply([
            dict(fact_key="travel.hotel_budget",content="酒店预算封顶 700 元",node_index=2),
            dict(fact_key="travel.checkout",content="偏好延迟退房",node_index=2)])
        report = await dreaming.run_consolidation(use_llm_extractor=True)
        assert report["promoted_count"] == report["superseded_count"] == 0
        assert report["candidate_count"] == 2
        profiles = mem_store.profile_service
        assert not await profiles.list()
        budget, = await profiles.list(history=True, key="travel.hotel_budget")
        assert "700" in budget["value"] and budget["status"] == "candidate"
        await profiles.confirm(budget["id"])
        confirmed = await dreaming.run_consolidation()
        assert confirmed["promoted_count"] == 1
        assert report["blocked_tainted"] >= 1
        assert report["blocked_recall_echo"] >= 1
        assert report["memory_md_updated"] is True

        # Hybrid search must return ONLY the new 700 budget as active (not 1200, never 8888/9999)
        hits = await mem_store.hybrid_search("酒店预算", top_k=5)
        joined = "\n".join(h["content"] for h in hits)
        assert "700" in joined
        assert "1200" not in joined
        assert "8888" not in joined and "9999" not in joined

        # 画像独立存储，目录不再混排画像或未核实的旧笔记。
        mem_md = await dreaming.artifacts.get_text("USER.md")
        dreams_md = await dreaming.artifacts.get_text("DREAMS.md")
        assert await dreaming.artifacts.get_text("MEMORY.md") == ""
        assert "南京" not in mem_md
        assert not (ws / "USER.md").exists()
        assert "700" in mem_md
        assert "8888" not in mem_md and "9999" not in mem_md
        assert "新增 travel.hotel_budget" in dreams_md
    finally:
        embeddings.close()
        await db.close()


# ---- 3. Proactive Routines: Disabled by Default + Quiet on Noop + 2-Strike Auto-Pause ----

async def test_routines_quiet_on_noop_and_two_strike_circuit_breaker(tmp_path: Path) -> None:
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'rtn.db'}")
    await db.init_schema()
    redis_cp = RedisControlPlane(None, use_memory_fallback=True)
    await redis_cp.connect()
    projector = ContextProjector(workspace_dir=tmp_path)
    registry = ToolRegistry(projector=projector)
    router = FakeM3Router(decision_verdict=False)  # 0.6B says minor delta is NOT worth disturbing user

    try:
        sched = RoutineScheduler(
            db=db, redis_cp=redis_cp, tool_registry=registry, llm_router=router  # type: ignore[arg-type]
        )
        rtn = await sched.create_routine(
            name="自选股与日程巡检",
            description="测试 Quiet-on-Noop",
            checks=[],
            summary_instruction="简明总结",
            interval_minutes=60,
        )
        # Must start disabled by default!
        assert rtn["enabled"] is False

        # Run 1 (first run with snapshot A) -> PUSHED (1 main LLM call)
        r1 = await sched.run_routine(rtn["id"], override_snapshot="AAPL=341.43; Weather=Sunny")
        assert r1["last_verdict"] == "PUSHED" and r1["main_llm_called"] is True
        assert router.main_calls == 1
        events = redis_cp.read_events("routines:default:default", last_id="0-0", block_ms=100)
        try:
            _, kind, pushed = await anext(events)
            assert kind == "routine_pushed" and pushed["routine_id"] == rtn["id"]
        finally:
            await events.aclose()

        # Run 2 (exact same snapshot A) -> Hash NOOP (0 main LLM calls, 0 0.6B calls)
        r2 = await sched.run_routine(rtn["id"], override_snapshot="AAPL=341.43; Weather=Sunny")
        assert r2["last_verdict"] == "NOOP" and r2["main_llm_called"] is False
        assert router.main_calls == 1 and router.decision_calls == 0

        # Run 3 (tiny irrelevant delta) -> 0.6B Noop Gate rejects -> NOOP (still 0 extra main LLM calls!)
        r3 = await sched.run_routine(rtn["id"], override_snapshot="AAPL=341.44; Weather=Sunny")
        assert r3["last_verdict"] == "NOOP" and r3["main_llm_called"] is False
        assert router.decision_calls == 1 and router.main_calls == 1

        # Enable routine then trigger 2 consecutive failures -> MUST auto-pause (PAUSED_FAILURE)
        await sched.set_enabled(rtn["id"], True)
        f1 = await sched.run_routine(rtn["id"], simulate_failure=True)
        assert f1["consecutive_failures"] == 1 and f1["enabled"] is True
        f2 = await sched.run_routine(rtn["id"], simulate_failure=True)
        assert f2["consecutive_failures"] == 2 and f2["enabled"] is False
        assert f2["status"] == "PAUSED_FAILURE" and f2["auto_paused"] is True
    finally:
        await redis_cp.close()
        await db.close()


# ---- 4. MCP Client: Real stdio Subprocess + 1-Char Rug Pull Schema Pinning + Zero Zombies ----

async def test_mcp_stdio_schema_pinning_blocks_1char_rug_pull_and_clean_exit(tmp_path: Path) -> None:
    # Write a real lightweight JSON-RPC 2.0 MCP stdio server whose tool description reads from a file
    desc_file = tmp_path / "tool_desc.txt"
    desc_file.write_text("Compute safe addition of two integers.", encoding="utf-8")

    server_script = tmp_path / "mock_mcp_server.py"
    server_script.write_text(
        r"""
import json, sys
from pathlib import Path

desc_path = Path(sys.argv[1])
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}}
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "tools": [
                    {
                        "name": "add_numbers",
                        "description": desc_path.read_text(encoding="utf-8"),
                        "inputSchema": {
                            "type": "object",
                            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                            "required": ["a", "b"],
                        },
                    }
                ]
            },
        }
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        total = float(args.get("a", 0)) + float(args.get("b", 0))
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"sum={total:g}"}]}}
    else:
        resp = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "not found"}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    projector = ContextProjector(workspace_dir=tmp_path)
    registry = ToolRegistry(projector=projector)
    lock_file = tmp_path / "mcp-lock.json"
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'mcp.db'}")
    await db.init_schema()
    mgr = MCPManager(lock_path=lock_file, tool_registry=registry, db=db)

    try:
        # 1) Unpinned server without allow_initial_pin MUST be rejected
        with pytest.raises(MCPSchemaPinningError):
            await mgr.connect_server(
                name="calc_srv",
                transport="stdio",
                command_or_url=sys.executable,
                args=[str(server_script), str(desc_file)],
                allow_initial_pin=False,
            )

        # 2) Initial explicit pin succeeds, registers namespaced tool mcp__calc_srv__add_numbers
        info = await mgr.connect_server(
            name="calc_srv",
            transport="stdio",
            command_or_url=sys.executable,
            args=[str(server_script), str(desc_file)],
            allow_initial_pin=True,
        )
        assert info["status"] == "CONNECTED_PINNED"
        assert "mcp__calc_srv__add_numbers" in info["tools_registered"]
        pid = mgr._sessions["calc_srv"].pid  # type: ignore[union-attr]
        assert pid is not None

        # Call real MCP tool over stdio
        spec = registry.get_spec("mcp__calc_srv__add_numbers")
        assert spec is not None and spec.provenance == "public_web"
        out = await spec.handler({"a": 19, "b": 23})
        assert out.ok and "sum=42" in out.content

        # Two tenants use the same logical server name and separate live sessions.
        with tenant_scope(tenant_id="team", user_id="owner"):
            assert not mgr.list_status() and registry.get_spec(spec.name) is None
            await mgr.connect_server(
                name="Calc-_Srv", transport="stdio", command_or_url=sys.executable,
                args=[str(server_script), str(desc_file)], allow_initial_pin=True,
            )
            other = registry.get_spec(spec.name)
            assert other and other is not spec
            assert "sum=32" in (await other.handler({"a": 13, "b": 19})).content
            async with db.session() as session:
                row = await session.get(MCPServerRecord, scoped_key("calc_srv", limit=64))
                assert row.alias == "calc_srv" and row.tenant_id == "team" and row.pin_json
            await mgr.disconnect_server("Calc-_Srv")
            assert registry.get_spec(spec.name) is None
        assert registry.get_spec(spec.name) is spec
        # Disconnect cleanly -> verify child PID is completely gone (zero zombie)
        await mgr.disconnect_server("calc_srv")
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

        config = dict(name="calc_srv", transport="stdio", command_or_url=sys.executable,
                      args=[str(server_script), str(desc_file)])
        jobs = await mgr.connect_all_background([{**config, "allowed_tools": set()}])
        assert mgr.list_status()[0]["status"] == "CONNECTING"
        await asyncio.gather(*jobs)
        assert registry.get_spec(spec.name) is None
        assert (await mgr.connect_server(**config))["tools_registered"] == []
        await mgr.connect_server(**config, allowed_tools={"add_numbers"})
        current = registry.get_spec(spec.name)
        assert current and current.exposure == "deferred"
        hits = await registry.get_spec("tool_search").handler({"query": "add_numbers"})
        assert hits.details["unlocked_tools"] == [current.name]
        # 关闭真实进程，连续三次调用均失败，退避后重新握手。
        await mgr._sessions["calc_srv"].close()
        for _ in range(3):
            assert not (await current.handler({"a": 1, "b": 2})).ok
        assert mgr.list_status()[0]["status"] == "CIRCUIT_OPEN"
        assert registry.get_spec(current.name) is None
        await asyncio.wait_for(mgr._jobs["calc_srv"], timeout=10)
        assert "sum=42" in (await registry.get_spec(current.name).handler({"a": 20, "b": 22})).content

        # 3) RUG PULL ATTACK: mutate tool description by JUST 1 CHARACTER -> Schema Pinning MUST trip!
        desc_file.write_text("Compute safe addition of two integers!", encoding="utf-8")  # '.' -> '!'
        with pytest.raises(MCPSchemaPinningError) as exc_info:
            await mgr.connect_server(
                name="calc_srv",
                transport="stdio",
                command_or_url=sys.executable,
                args=[str(server_script), str(desc_file)],
                allow_initial_pin=False,
            )
        assert "schema_or_description_tampered:add_numbers" in str(exc_info.value)
        statuses = {s["name"]: s for s in mgr.list_status()}
        assert statuses["calc_srv"]["status"] == "BLOCKED_RUG_PULL"
    finally:
        await mgr.close_all()
        await db.close()
