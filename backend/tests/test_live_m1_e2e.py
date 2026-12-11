from __future__ import annotations

import json
import pytest

from aegis_pa.config import get_settings
from aegis_pa.connectors import register_m1_connectors
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.router import LLMRouter
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.runtime.loop import AgentRuntime
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.runtime.tools import ToolRegistry


@pytest.mark.asyncio
async def test_live_m1_full_stack_acceptance() -> None:
    """End-to-end live verification against real PostgreSQL, Redis, Qwen4, 0.6B, and real connectors."""
    settings = get_settings()
    db = DatabaseManager(settings.database_url)
    await db.init_schema()
    redis_cp = RedisControlPlane(settings.redis_url, use_memory_fallback=False)
    connected = await redis_cp.connect()
    assert connected, "Real Redis 7 container must be reachable"

    try:
        db_health = await db.health_check()
        assert db_health["ok"] and db_health["backend"] == "postgresql"

        tree = SessionTreeStore(db=db, workspace_dir=settings.workspace_dir)
        projector = ContextProjector(
            workspace_dir=settings.workspace_dir,
            context_window_tokens=settings.harness_context_window_tokens,
            keep_recent_turns=settings.harness_obs_mask_keep_recent_turns,
        )
        registry = ToolRegistry(projector=projector)
        register_m1_connectors(registry, settings, redis_cp)
        llm_router = LLMRouter(settings=settings, redis_cp=redis_cp, db=db)

        # 1. Probe real Qwen4 + 0.6B endpoints
        probes = await llm_router.probe_models()
        print("\n[LIVE PROBES]", json.dumps(probes, ensure_ascii=False))
        assert probes["main"]["ok"], f"Main LLM unreachable: {probes}"
        assert probes["decision"]["ok"], f"0.6B decision LLM unreachable: {probes}"

        # 2. Direct live check of real connectors (weather, datetime, CN stock, US stock, FX, web search)
        specs = {s.name: s for s in registry.list_specs()}
        dt_out = await specs["datetime_calc"].handler({"date_expression": "下周三"})
        assert dt_out.ok and "农历" in dt_out.content
        print("[LIVE DATETIME]", dt_out.content.replace("\n", " | "))

        w_out = await specs["weather_forecast"].handler({"city": "上海", "days": 2})
        assert w_out.ok and "Open-Meteo" in w_out.content
        print("[LIVE WEATHER]", w_out.content.splitlines()[0], "|", w_out.content.splitlines()[1])

        cn_stock = await specs["stock_quote"].handler({"symbol": "600519"})
        assert cn_stock.ok and "市场状态" in cn_stock.content
        print("[LIVE CN STOCK]", cn_stock.content.splitlines()[0], "|", cn_stock.content.splitlines()[2])

        us_stock = await specs["stock_quote"].handler({"symbol": "AAPL"})
        assert us_stock.ok and "市场状态" in us_stock.content
        print("[LIVE US STOCK]", us_stock.content.splitlines()[0], "|", us_stock.content.splitlines()[2])

        fx_out = await specs["fx_convert"].handler({"from_currency": "USD", "to_currency": "CNY", "amount": 100})
        assert fx_out.ok and "CNY" in fx_out.content
        print("[LIVE FX]", fx_out.content.replace("\n", " | "))

        web_out = await specs["web_search"].handler({"query": "FastAPI Python web framework", "max_results": 3})
        assert web_out.ok and "URL:" in web_out.content
        print("[LIVE WEB SEARCH]", web_out.content.splitlines()[0])

        news_out = await specs["news_search"].handler(
            {"query": "AI artificial intelligence", "category": "technology_news", "time_range": "week", "max_results": 3}
        )
        assert news_out.ok and "URL:" in news_out.content
        print("[LIVE NEWS SEARCH]", news_out.content.splitlines()[0])

        pplx_out = await specs["perplexity_research"].handler({"query": "NVIDIA latest stock news summary"})
        assert pplx_out.ok and len(pplx_out.content) > 50
        print("[LIVE PERPLEXITY]", pplx_out.details.get("provider"), "|", pplx_out.content[:120].replace("\n", " "))

        # 3. Live AgentRuntime multi-tool parallel turn + 0.6B Evidence Judge
        runtime = AgentRuntime(
            settings=settings,
            tree_store=tree,
            projector=projector,
            tool_registry=registry,
            llm_router=llm_router,
            redis_cp=redis_cp,
        )
        sess = await tree.create_session("M1全真验收会话")
        sid = sess["id"]

        r1 = await runtime.run_turn(
            session_id=sid,
            user_message="请帮我同时查一下：1) 上海今天和明天的天气；2) 贵州茅台(600519)当前/最新收盘价及开休市状态。简明总结即可。",
        )
        assert r1["status"] == "completed"
        answer1 = r1["assistant_node"]["content"]
        print("[LIVE AGENT TURN 1]", answer1[:300])
        print("[LIVE EVIDENCE JUDGE]", r1["evidence"])
        assert "上海" in answer1 and ("600519" in answer1 or "茅台" in answer1)
        assert r1["evidence"]["status"] in ("supported", "unverified") and not r1["evidence"]["degraded"]

        # 4. Run 4 more short turns to verify 5 consecutive turns have 100% static prefix stability
        for idx, q in enumerate(
            [
                "那 100 美元现在大约是多少人民币？",
                "再算一下下周三是公历几月几号、农历几号？",
                "刚才你查到的茅台价格是多少？直接复述即可，不用再查。",
                "好的，总结一下你刚才帮我查的3项要点（2句话以内）。",
            ],
            start=2,
        ):
            rk = await runtime.run_turn(session_id=sid, user_message=q)
            assert rk["status"] == "completed"
            print(f"[LIVE AGENT TURN {idx}]", rk["assistant_node"]["content"][:180])

        # Inspect prefix stability in real PostgreSQL usage_entries
        from sqlalchemy import select
        from aegis_pa.db.models import UsageEntryRecord

        async with db.session() as db_sess:
            rows = (
                await db_sess.execute(
                    select(UsageEntryRecord).where(
                        UsageEntryRecord.session_id == sid,
                        UsageEntryRecord.tier == "main",
                    )
                )
            ).scalars().all()
        hashes = [r.prefix_hash for r in rows if r.prefix_hash]
        print("[LIVE PREFIX HASHES]", len(hashes), "unique:", set(hashes))
        assert len(hashes) >= 5
        assert len(set(hashes)) == 1, f"Expected 100% static prefix consistency, got {set(hashes)}"

        # 5. Verify Session Tree zero-copy branch switch from Turn 1 head
        turn1_head = r1["head_node_id"]
        switched = await tree.switch_head(sid, turn1_head)
        assert switched["session"]["active_head_id"] == turn1_head
        r_fork = await runtime.run_turn(
            session_id=sid,
            user_message="换个方向：查一下苹果 AAPL 的股价。",
        )
        assert r_fork["status"] == "completed"
        full_tree = await tree.get_full_tree(sid)
        assert len(full_tree["nodes"]) > len(full_tree["active_path"]), "Tree should retain both branches"
        print("[LIVE SESSION TREE] total_nodes=", len(full_tree["nodes"]), "active_branch_nodes=", len(full_tree["active_path"]))

        await llm_router.close()
    finally:
        await redis_cp.close()
        await db.close()
