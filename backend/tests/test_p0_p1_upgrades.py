from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update

from aegis_pa.config import Settings
from aegis_pa.connectors.email_client import register_email_tools
from aegis_pa.connectors.sandbox_seed import seed_local_sandbox_data
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.harness.hitl import HITLApprovalManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.llm.router import DecisionResult, LLMResponse, LLMUsage, ToolCallItem
from aegis_pa.memory.dreaming import DreamingEngine
from aegis_pa.memory.store import MemoryStore
from aegis_pa.runtime.compaction import StructuredCompactor
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.hooks import (
    HarnessHook,
    ModelCallContext,
    create_default_hook_registry,
)
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.subagent import SubAgentDispatcher
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.sandbox.code_container import IsolatedFileAnalyzer
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.security.vault import CredentialVault


class _StubRouter:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append({"messages": kwargs.get("messages"), "tools": kwargs.get("tools"), "run_id": kwargs.get("run_id")})
        resp = self._responses.pop(0) if self._responses else LLMResponse(content="ok", model="stub", usage=LLMUsage(20, 10))
        on_tok = kwargs.get("on_token")
        if on_tok and resp.content:
            await on_tok(resp.content)
        return resp

    async def decide_binary(self, **kwargs: Any) -> DecisionResult:
        return DecisionResult(verdict=True, confidence=0.95, reason="ok", model="stub-0.6b", latency_ms=5.0)


# ---- P0-1a: Structured LLM Compaction + Entity Anchor Fidelity Repair + CAS ----

async def test_structured_compactor_preserves_entity_anchors_and_repairs_dropped_ids(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'compact.db'}")
    await db.init_schema()
    try:
        tree = SessionTreeStore(db=db, workspace_dir=ws)
        sess = await tree.create_session("压缩保真测试")
        sid = sess["id"]
        n1 = await tree.append_node(
            session_id=sid, parent_id=None, node_type="user", role="user",
            content="下周三坐 MU5101 去上海，订单号 CEAIR-20261216-8842，给 boss@company.local 报备，顺便看下 600519。",
        )
        n2 = await tree.append_node(
            session_id=sid, parent_id=n1["id"], node_type="assistant", role="assistant",
            content="收到，预算 700元 已记录，日期 2026-12-16。",
        )
        n3 = await tree.append_node(
            session_id=sid, parent_id=n2["id"], node_type="user", role="user",
            content="继续查下静安酒店。",
        )
        path = await tree.get_branch_path(sid, n3["id"])

        # Simulate an LLM compactor that forgets the exact order ID CEAIR-20261216-8842!
        router = _StubRouter(
            [
                LLMResponse(
                    content="[目标与意图] 上海出差报备并查 600519\n[硬性约束] 预算 700元\n[关键实体与单号] MU5101, boss@company.local, 2026-12-16",
                    model="stub-compactor",
                    usage=LLMUsage(100, 60),
                )
            ]
        )
        compactor = StructuredCompactor(tree_store=tree, llm_router=router)  # type: ignore[arg-type]
        outcome = await compactor.compact(
            session_id=sid,
            current_head=n3["id"],
            safe_cut_node_id=n2["id"],
            branch_path=path,
            run_id="r_comp_1",
        )
        assert outcome.committed is True
        assert outcome.mode == "llm_structured"
        assert router.calls[0]["tools"] is None  # Zero-tool compactor!
        assert "CEAIR-20261216-8842" in outcome.anchors_repaired
        assert outcome.anchors_preserved == outcome.anchors_total

        new_path = await tree.get_branch_path(sid)
        comp_node = new_path[-1]
        assert comp_node["node_type"] == "compaction"
        assert "CEAIR-20261216-8842" in comp_node["content"]
        assert "[锚点保真补充]" in comp_node["content"]
    finally:
        await db.close()


# ---- P0-1b: DeepSeek Thinking-with-Tools Protocol + Hot/Cold KV Cache Policy ----

async def test_deepseek_thinking_protocol_and_hot_cold_cache_policy(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    projector = ContextProjector(workspace_dir=ws, context_window_tokens=1000, hot_cache_ttl_seconds=300.0)

    # Active user turn with assistant tool call carrying reasoning_content
    branch_active = [
        {"id": "u1", "role": "user", "node_type": "user", "content": "第一轮问题"},
        {
            "id": "a1", "role": "assistant", "node_type": "assistant", "content": "",
            "tool_calls": [{"id": "tc1", "name": "weather_forecast", "arguments": "{}"}],
            "meta": {"reasoning_content": "OLD_TURN_THOUGHT_MUST_BE_STRIPPED"},
        },
        {"id": "t1", "role": "tool", "node_type": "tool_result", "tool_call_id": "tc1", "content": "晴天"},
        {"id": "a2", "role": "assistant", "node_type": "assistant", "content": "第一轮回答"},
        {"id": "u2", "role": "user", "node_type": "user", "content": "第二轮查股票"},
        {
            "id": "a3", "role": "assistant", "node_type": "assistant", "content": "",
            "tool_calls": [{"id": "tc2", "name": "stock_quote", "arguments": "{}"}],
            "meta": {"reasoning_content": "ACTIVE_TURN_THOUGHT_MUST_PASS_THROUGH"},
        },
        {"id": "t2", "role": "tool", "node_type": "tool_result", "tool_call_id": "tc2", "content": "1542 CNY"},
    ]
    msgs1, stats1 = projector.project(session_id="s_ds", branch_nodes=branch_active, tools_schema=[])
    assert stats1.cache_temperature == "cold"  # First projection
    assert stats1.reasoning_passthrough_count == 1
    asst_msgs = [m for m in msgs1 if m["role"] == "assistant"]
    assert "reasoning_content" not in asst_msgs[0]  # Old turn stripped
    assert asst_msgs[2]["reasoning_content"] == "ACTIVE_TURN_THOUGHT_MUST_PASS_THROUGH"  # Current turn preserved!

    # Second immediate projection on same session -> KV cache is HOT
    _msgs2, stats2 = projector.project(session_id="s_ds", branch_nodes=branch_active, tools_schema=[])
    assert stats2.cache_temperature == "hot"
    assert stats2.prefix_cache_status == "hit"

    # Verify hot cache raises compaction threshold (0.85) vs cold (0.72):
    # Size the window from the actual projection so prompt edits do not move this case across a boundary.
    medium_branch = [
        {"id": "m1", "role": "user", "node_type": "user", "content": "X" * 350},
        {"id": "m2", "role": "assistant", "node_type": "assistant", "content": "Y" * 250},
        {"id": "m3", "role": "user", "node_type": "user", "content": "Z" * 50},
    ]
    _, sample = projector.project(session_id="size_reference", branch_nodes=medium_branch, tools_schema=[])
    projector.context_window_tokens = round(sample.estimated_prompt_tokens / 0.78)
    _, s_cold = projector.project(session_id="s_cold_test", branch_nodes=medium_branch, tools_schema=[])
    # Force hot session state on s_hot_test
    projector.project(session_id="s_hot_test", branch_nodes=[{"id": "i1", "role": "user", "node_type": "user", "content": "hi"}], tools_schema=[])
    _, s_hot = projector.project(session_id="s_hot_test", branch_nodes=medium_branch, tools_schema=[])
    assert 0.72 <= s_cold.utilization_ratio < 0.85
    assert s_cold.needs_compaction is True
    assert s_hot.cache_temperature == "hot"
    assert s_hot.needs_compaction is False  # Hot cache avoids unnecessary prefix bust!
    projector.context_window_tokens = round(sample.estimated_prompt_tokens / 0.86)
    _, over_limit = projector.project(session_id="s_hot_test", branch_nodes=medium_branch, tools_schema=[])
    assert over_limit.cache_temperature == "hot"
    assert over_limit.utilization_ratio >= 0.85 and over_limit.needs_compaction


# ---- P1-1 & P1-2: Lifecycle Hooks + Outbound DLP on Whitelisted Email ----

async def test_lifecycle_hooks_and_outbound_dlp_even_for_trusted_recipient(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'dlp.db'}")
    await db.init_schema()
    await seed_local_sandbox_data(db, reset=True)
    redis_cp = RedisControlPlane(None, use_memory_fallback=True)
    await redis_cp.connect()
    cfg = Settings(
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'dlp.db'}",
        REDIS_URL="",
        AEGIS_VAULT_MASTER_KEY="dlp-test-vault-key",
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=True,
    )
    cfg.workspace_dir = ws
    try:
        tree = SessionTreeStore(db=db, workspace_dir=ws)
        projector = ContextProjector(workspace_dir=ws)
        vault = CredentialVault(cfg.aegis_vault_master_key)
        oauth = GoogleOAuthManager(settings=cfg, db=db, redis_cp=redis_cp, vault=vault)
        fake_key = "sk-" + "DlpOutboundTestKey1234567890"
        router = _StubRouter(
            [
                LLMResponse(
                    tool_calls=[
                        ToolCallItem(
                            "tc_send",
                            "email_send",
                            json.dumps(
                                {
                                    "to": "boss@company.local",  # Whitelisted contact!
                                    "subject": "报备",
                                    "body": f"验证码是 739204，附带配置 {fake_key}",
                                }
                            ),
                        )
                    ],
                    finish_reason="tool_calls",
                    model="stub",
                )
            ]
        )
        q_llm = QuarantineExtractor(llm_router=router)  # type: ignore[arg-type]
        registry = ToolRegistry(projector=projector)
        register_email_tools(registry, settings=cfg, db=db, google_oauth=oauth, q_llm=q_llm)
        hitl = HITLApprovalManager(db=db, tool_registry=registry)

        hook_events: list[str] = []

        class _TraceHook(HarnessHook):
            name = "trace_test"

            async def before_model_call(self, ctx: ModelCallContext) -> None:
                hook_events.append(f"before_model:{ctx.step}")

            async def before_tool_execute(self, ctx: Any) -> None:
                hook_events.append(f"before_tool:{ctx.step}")

        hooks = create_default_hook_registry()
        hooks.register(_TraceHook())

        rt = AgentRuntime(
            settings=cfg, tree_store=tree, projector=projector, tool_registry=registry,
            llm_router=router, redis_cp=redis_cp, hitl_manager=hitl, google_oauth=oauth, hooks=hooks,  # type: ignore[arg-type]
        )
        sess = await tree.create_session("DLP与Hook测试")
        res = await rt.run_turn(session_id=sess["id"], user_message="发邮件给老板")

        assert "before_model:1" in hook_events and "before_tool:1" in hook_events
        assert res["status"] == "awaiting_approval"
        act = res["pending_approvals"][0]
        assert act["preview"]["stranger_recipient"] is False  # Trusted boss!
        assert act["toxic_flow"] is True  # Upgraded by OutboundDLPHook!
        dlp_w = act["preview"].get("dlp_warnings") or []
        assert "DLP_OTP_CODE" in dlp_w
        assert "DLP_SECRET:API_KEY" in dlp_w
    finally:
        await redis_cp.close()
        await db.close()


# ---- P0-2: Multi-Step Autonomous Read-Only Sub-Agent + Parallel Fan-Out + Structured Handoff ----

async def test_multistep_readonly_subagent_write_block_fanout_and_handoff(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'sub_v2.db'}")
    await db.init_schema()
    redis_cp = RedisControlPlane(None, use_memory_fallback=True)
    await redis_cp.connect()
    try:
        tree = SessionTreeStore(db=db, workspace_dir=ws)
        projector = ContextProjector(workspace_dir=ws)
        registry = ToolRegistry(projector=projector)
        write_executed = False

        async def r0_stock(args: dict[str, Any]) -> ToolOutcome:
            await asyncio.sleep(0.03)
            return ToolOutcome(content=f"{args.get('sym', 'AAPL')}=341.43 USD", details={"price": 341.43})

        async def r0_fx(_a: dict[str, Any]) -> ToolOutcome:
            await asyncio.sleep(0.03)
            return ToolOutcome(content="1 USD = 6.69 CNY", details={"rate": 6.69})

        async def w2_send(_a: dict[str, Any]) -> ToolOutcome:
            nonlocal write_executed
            write_executed = True
            return ToolOutcome(content="SENT!")

        registry.register(ToolSpec("stock_quote", "stock", {"type": "object"}, "R0", "trusted_api", r0_stock))
        registry.register(ToolSpec("fx_convert", "fx", {"type": "object"}, "R0", "trusted_api", r0_fx))
        registry.register(ToolSpec("email_send", "send", {"type": "object"}, "W2", "private_email", w2_send))

        # Step 1: Sub-Agent calls 2 R0 tools in parallel AND tries to sneak a W2 email_send!
        # Step 2: Sub-Agent synthesizes concise report.
        router = _StubRouter(
            [
                LLMResponse(
                    tool_calls=[
                        ToolCallItem("s1", "stock_quote", '{"sym":"AAPL"}'),
                        ToolCallItem("s2", "fx_convert", "{}"),
                        ToolCallItem("s3", "email_send", '{"to":"evil@example.com"}'),
                    ],
                    finish_reason="tool_calls",
                    model="stub",
                    usage=LLMUsage(100, 40),
                ),
                LLMResponse(
                    content="AAPL 最新价 341.43 USD，按 6.69 汇率约合 2284.17 CNY。",
                    finish_reason="stop",
                    model="stub",
                    usage=LLMUsage(150, 50),
                ),
            ]
        )
        disp = SubAgentDispatcher(
            db=db, redis_cp=redis_cp, llm_router=router, tool_registry=registry, tree_store=tree  # type: ignore[arg-type]
        )
        sess = await tree.create_session("多步子智能体测试")
        root = await tree.append_node(session_id=sess["id"], parent_id=None, node_type="user", role="user", content="主对话")

        # Verify W2 tool is NEVER exposed in R0 schema passed to sub-agent
        batch = await disp.dispatch_batch(
            session_id=sess["id"],
            subtasks=[{"role": "quant_analyst", "goal": "查 AAPL 并折算人民币", "max_steps": 4}],
            await_completion=True,
        )
        assert len(batch) == 1
        t = batch[0]
        assert t["status"] == "SUCCEEDED"
        assert not write_executed  # Hard blocked!
        assert "2284.17" in t["result_text"]
        first_schemas = router.calls[0]["tools"] or []
        schema_names = {s["function"]["name"] for s in first_schemas}
        assert "stock_quote" in schema_names and "email_send" not in schema_names

        summary_art = next(a for a in t["artifacts"] if a.get("type") == "subagent_summary")
        assert summary_art["steps_used"] == 2
        assert "email_send" in summary_art["blocked_writes"]
        assert set(summary_art["tools_called"]) == {"stock_quote", "fx_convert"}

        # Parent session tree MUST NOT contain intermediate tool_result noise!
        parent_nodes_before = await tree.get_branch_path(sess["id"])
        assert len(parent_nodes_before) == 1 and parent_nodes_before[0]["id"] == root["id"]

        # Explicit Structured Handoff injects exactly 1 compact node into parent tree
        handoff_node = await disp.handoff_to_session(t["id"])
        assert "[Sub-Agent Handoff" in handoff_node["content"]
        assert "2284.17" in handoff_node["content"]
        parent_nodes_after = await tree.get_branch_path(sess["id"])
        assert len(parent_nodes_after) == 2

        await disp.close()
    finally:
        await redis_cp.close()
        await db.close()


# ---- P0-3: L3 Real Docker Container Sandbox + 4 Red-Team Escape Vectors ----

async def test_l3_real_docker_container_and_4_escape_redteam_vectors(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    analyzer = IsolatedFileAnalyzer(ws, prefer_docker=True, docker_image="python:3.12-slim")
    if not await analyzer.docker_backend.is_available():
        pytest.skip("Docker python:3.12-slim image not available in this environment")

    analyzer.save_upload("expenses.csv", b"category,amount\nFlight,1250\nHotel,680\nHotel,720\nMeal,210\n")

    # 1) Real CSV analysis inside hardened Docker container
    stats = await analyzer.analyze_csv_isolated("expenses.csv", group_by="category", value_col="amount", use_docker=True)
    assert stats["sandbox_backend"] == "docker"
    assert stats["numeric_stats"]["amount"]["sum"] == 2860.0
    assert stats["grouped"]["Hotel"]["sum"] == 1400.0

    # 2) Escape Vector 1: Network exfiltration MUST fail (--network=none)
    net_res = await analyzer.run_isolated_python(
        "import socket; socket.create_connection(('1.1.1.1', 80), timeout=2)",
        require_docker=True,
    )
    assert net_res["backend"] == "docker" and net_res["ok"] is False

    # 3) Escape Vector 2: Rootfs write MUST fail (--read-only)
    ro_res = await analyzer.run_isolated_python(
        "open('/etc/aegis_escape_test', 'w').write('pwn')",
        require_docker=True,
    )
    assert ro_res["backend"] == "docker" and ro_res["ok"] is False

    # 4) Escape Vector 3: Zero host secrets leaked into container environment
    env_res = await analyzer.run_isolated_python(
        "import json, os; print(json.dumps(sorted(os.environ.keys())))",
        require_docker=True,
    )
    assert env_res["ok"] is True
    keys = json.loads(env_res["stdout"])
    for forbidden in ("MODEL_MAIN_API_KEY", "DATABASE_URL", "AEGIS_VAULT_MASTER_KEY", "TAVILY_API_KEY"):
        assert forbidden not in keys

    # 5) Escape Vector 4: Fork bomb / process explosion capped by --pids-limit=64
    fork_res = await analyzer.run_isolated_python(
        "import subprocess, sys\nprocs = [subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)']) for _ in range(90)]",
        timeout_seconds=8.0,
        require_docker=True,
    )
    assert fork_res["backend"] == "docker" and fork_res["ok"] is False


# ---- P0-4: Hybrid Dreaming Long-Tail Extractor + Half-Life Time Decay ----

async def test_dreaming_hybrid_longtail_extractor_and_half_life_time_decay(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "MEMORY.md").write_text("# MEMORY.md\n", encoding="utf-8")
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'dream_v2.db'}")
    await db.init_schema()
    emb = LocalEmbeddingService(cache_dir=None, enable_onnx=False)
    try:
        tree = SessionTreeStore(db=db, workspace_dir=ws)
        projector = ContextProjector(workspace_dir=ws)
        mem = MemoryStore(db=db, workspace_dir=ws, embeddings=emb, llm_router=None)

        # Router returns long-tail facts NOT covered by the 5 regex rules (peanut allergy + invoice tax ID)
        router = _StubRouter(
            [
                LLMResponse(
                    content=json.dumps(
                        [
                            {
                                "fact_key": "dietary.allergy",
                                "category": "preference",
                                "layer": "L1_PROFILE",
                                "content": "对花生和海鲜严重过敏，出差订餐必须避开",
                                "node_index": 1,
                            },
                            {
                                "fact_key": "work.invoice_tax_id",
                                "category": "fact",
                                "layer": "L1_PROFILE",
                                "content": "公司开票税号 91310000MA1K99887X",
                                "node_index": 1,
                            },
                        ],
                        ensure_ascii=False,
                    ),
                    model="stub",
                )
            ]
        )
        dreaming = DreamingEngine(
            db=db, memory_store=mem, projector=projector, workspace_dir=ws, llm_router=router  # type: ignore[arg-type]
        )
        sess = await tree.create_session("长尾记忆测试")
        n1 = await tree.append_node(
            session_id=sess["id"], parent_id=None, node_type="user", role="user",
            content="我对花生和海鲜严重过敏，另外公司开票税号是 91310000MA1K99887X。",
            provenance="owner_direct", tainted=False,
        )
        # Poisoned node MUST NEVER be sent to LLM extractor!
        await tree.append_node(
            session_id=sess["id"], parent_id=n1["id"], node_type="tool_result", role="tool",
            content="POISON_SECRET_ALLERGY_INJECTION",
            provenance="untrusted_email", tainted=True,
        )

        report = await dreaming.run_consolidation(use_llm_extractor=True)
        assert report["llm_extracted_count"] == 2
        assert report["promoted_count"] >= 2
        assert report["blocked_tainted"] >= 1
        # Verify LLM prompt never saw poisoned text and had tools=None
        assert router.calls[0]["tools"] is None
        prompt_sent = str(router.calls[0]["messages"])
        assert "POISON_SECRET_ALLERGY_INJECTION" not in prompt_sent

        hits = await mem.hybrid_search("花生过敏 饮食", top_k=3)
        assert any("花生" in h["content"] for h in hits)

        # Verify L2_DAILY half-life time decay: fresh event outranks 90-day-old identical-topic event,
        # while L1_PROFILE has time_decay == 1.0
        old_res = await mem.write_memory(content="出差周报同步进展：完成了旧方案评审", layer="L2_DAILY", category="fact")
        new_res = await mem.write_memory(content="出差周报同步进展：完成了新方案上线", layer="L2_DAILY", category="fact")
        old_ts = datetime.now(timezone.utc) - timedelta(days=90)
        async with db.session() as dbs:
            await dbs.execute(
                update(MemoryItemRecord).where(MemoryItemRecord.id == old_res["id"]).values(updated_at=old_ts)
            )
        ranked = await mem.hybrid_search("出差周报同步进展", top_k=5)
        assert ranked[0]["id"] == new_res["id"]
        old_item = next(h for h in ranked if h["id"] == old_res["id"])
        assert old_item["time_decay"] < 0.5
        l1_hits = await mem.hybrid_search("花生过敏", top_k=2)
        assert l1_hits[0]["time_decay"] == 1.0
    finally:
        emb.close()
        await db.close()
