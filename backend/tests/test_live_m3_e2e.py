from __future__ import annotations

import pytest

from aegis_pa.config import get_settings
from aegis_pa.connectors import register_all_connectors
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.llm.router import LLMRouter
from aegis_pa.memory.dreaming import DreamingEngine
from aegis_pa.memory.store import MemoryStore, register_memory_tools
from aegis_pa.proactive.routines import DEFAULT_MORNING_ROUTINE_ID, RoutineScheduler
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.sandbox.codemode import MontyScriptSandbox, register_codemode_tool
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.security.vault import CredentialVault


@pytest.mark.asyncio
async def test_live_m3_pgvector_onnx_monty_and_routine_noop() -> None:
    """Live M3 acceptance against real PG pgvector, Granite-311m ONNX, Monty Codemode, Qwen4, and 0.6B."""
    settings = get_settings()
    db = DatabaseManager(settings.database_url)
    await db.init_schema()
    redis_cp = RedisControlPlane(settings.redis_url, use_memory_fallback=False)
    assert await redis_cp.connect()

    embeddings = LocalEmbeddingService(cache_dir=settings.embeddings_cache_dir, enable_onnx=True)
    monty = MontyScriptSandbox()

    try:
        # 1. Verify real Granite-311m ONNX embedding in isolated ProcessPoolExecutor + PG pgvector RRF
        print("\n[M3 LIVE EMBEDDINGS]", embeddings.backend_name)
        assert embeddings.backend_name == "granite-embedding-311m-onnx"

        llm_router = LLMRouter(settings=settings, redis_cp=redis_cp, db=db)
        q_llm = QuarantineExtractor(llm_router=llm_router)
        vault = CredentialVault(settings.aegis_vault_master_key or settings.aegis_session_secret)
        oauth = GoogleOAuthManager(settings=settings, db=db, redis_cp=redis_cp, vault=vault)
        projector = ContextProjector(workspace_dir=settings.workspace_dir)
        tree = SessionTreeStore(db=db, workspace_dir=settings.workspace_dir)

        mem_store = MemoryStore(
            db=db, workspace_dir=settings.workspace_dir, embeddings=embeddings, llm_router=llm_router
        )
        dreaming = DreamingEngine(
            db=db, memory_store=mem_store, projector=projector, workspace_dir=settings.workspace_dir
        )

        # Write preference -> supersede preference -> verify PG pgvector + BM25 RRF returns only latest!
        r_old = await mem_store.write_memory(
            content="出差酒店以前预算 1200 元",
            layer="L1_PROFILE",
            category="preference",
            fact_key="live.test.hotel_budget",
        )
        r_new = await mem_store.write_memory(
            content="出差酒店最新预算封顶 700 元，偏好静安寺无烟大床房",
            layer="L1_PROFILE",
            category="preference",
            fact_key="live.test.hotel_budget",
        )
        assert r_new["stored"] and r_old["id"] in r_new["superseded_ids"]

        hits = await mem_store.hybrid_search("上海静安寺住宿预算多少", top_k=3)
        print("[M3 LIVE PGVECTOR+BM25 RRF]", [(h["content"], h["rrf_score"]) for h in hits])
        assert any("700" in h["content"] for h in hits)
        assert not any("1200" in h["content"] for h in hits)

        # 2. Live L1 Monty Codemode orchestrated by real Qwen4 across 3 real stocks + FX in 1 tool turn!
        registry = ToolRegistry(projector=projector)
        register_all_connectors(
            registry, settings=settings, db=db, redis_cp=redis_cp, google_oauth=oauth, q_llm=q_llm
        )
        register_memory_tools(registry, mem_store)
        register_codemode_tool(registry, monty)

        runtime = AgentRuntime(
            settings=settings,
            tree_store=tree,
            projector=projector,
            tool_registry=registry,
            llm_router=llm_router,
            redis_cp=redis_cp,
            google_oauth=oauth,
        )
        sess = await tree.create_session("M3_Monty并发编排验收")
        res = await runtime.run_turn(
            session_id=sess["id"],
            user_message=(
                "请务必使用 codemode_run 工具写一段短 Python 代码，用 asyncio.gather 并发调用 "
                "stock_quote(AAPL)、stock_quote(NVDA)、fx_convert(USD->CNY, 1)，"
                "在沙箱里直接算好苹果和英伟达折合人民币的单股价格并输出简明对比表。"
            ),
        )
        assert res["status"] == "completed"
        path = await tree.get_branch_path(sess["id"])
        cm_nodes = [n for n in path if n.get("tool_name") == "codemode_run"]
        print("[M3 LIVE MONTY SUBCALLS]", len(cm_nodes), [n.get("details", {}).get("token_reduction_pct") for n in cm_nodes])
        print("[M3 LIVE MONTY ANSWER]", (res["assistant_node"] or {}).get("content", "")[:280])
        assert len(cm_nodes) >= 1 and cm_nodes[0]["details"]["subcalls_count"] >= 2
        # A recovered attempt must actually perform both lookups and conversion.
        successful_batches = [
            [call["tool"] for call in node["details"]["subcalls"] if call["ok"]]
            for node in cm_nodes if node["meta"]["ok"]
        ]
        assert any(
            tools.count("stock_quote") >= 2 and "fx_convert" in tools
            for tools in successful_batches
        ), successful_batches

        # 3. Live Proactive Morning Routine: first push -> second run identical snapshot NOOP (0 main LLM calls!)
        routines = RoutineScheduler(
            db=db, redis_cp=redis_cp, tool_registry=registry, llm_router=llm_router
        )
        await routines.ensure_default_routines()
        p1 = await routines.run_routine(DEFAULT_MORNING_ROUTINE_ID, force_push=True)
        print("[M3 LIVE ROUTINE RUN 1]", p1["last_verdict"], "main_llm:", p1["main_llm_called"], p1["last_output"][:160])
        assert p1["last_verdict"] == "PUSHED" and p1["main_llm_called"] is True

        p2 = await routines.run_routine(DEFAULT_MORNING_ROUTINE_ID, force_push=False)
        print("[M3 LIVE ROUTINE RUN 2]", p2["last_verdict"], "main_llm:", p2["main_llm_called"], "reason:", p2["reason"])
        assert p2["last_verdict"] == "NOOP" and p2["main_llm_called"] is False

        await dreaming.run_consolidation(lookback_nodes=20)
        await llm_router.close()
    finally:
        await monty.close()
        embeddings.close()
        await redis_cp.close()
        await db.close()
