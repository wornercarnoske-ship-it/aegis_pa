"""Opt-in acceptance checks. No production account, workspace, history or queue."""

import asyncio
import json
import os
from time import perf_counter

import pytest
from sqlalchemy import select
from test_assistant_voice import frames
from test_unified_intent_personal import attach_queue
from test_workbench_assistant import MAIN, STREAM, browser
from workbench import workbench

from aegis_pa.config import Settings
from aegis_pa.connectors.travel_hotel import hotel_cache_key
from aegis_pa.db.models import DeliveryOutboxRecord

pytestmark = pytest.mark.skipif(
    os.getenv("AEGIS_TEST_LIVE_WORKBENCH") != "1",
    reason="Explicitly enable configured model and public hotel retrieval",
)

COMPARISON = (
    "帮我查一下明天北京天气，查一下贵州茅台和英伟达最新股价，"
    "再对比几家北京国贸附近 800 元以内的酒店，最后整理一份简报"
)


def isolated_app(tmp_path, *, run_task=False):
    configured = Settings()
    options = {
        f"MODEL_{tier}_{field}": getattr(configured, f"model_{tier}_{field}".lower())
        for tier in ("MAIN", "FAST")
        for field in ("NAME", "PROVIDER", "BASE_URL", "API_KEY")
    }
    if run_task:
        for field in ("NAME", "BASE_URL", "API_KEY", "ENABLED", "TIMEOUT_SECONDS"):
            options["MODEL_DECISION_" + field] = getattr(
                configured, "model_decision_" + field.lower()
            )
        options["HARNESS_MAX_TOKENS_PER_RUN"] = configured.harness_max_tokens_per_run
        options["PERPLEXITY_API_KEY"] = configured.perplexity_api_key
    return workbench(
        tmp_path,
        **options,
        AMAP_API_KEY="",
        TAVILY_API_KEY=configured.tavily_api_key,
        MODEL_MAIN_TIMEOUT_SECONDS=configured.model_main_timeout_seconds,
        MODEL_MAIN_POOL_JSON="",
    )


async def send(c, entry, key, text):
    started = perf_counter()
    if entry == MAIN:
        response = await c.post(entry, json={"content": text, "message_id": key})
        assert response.is_success
        result = response.json()
        answer = result.get("content") or ""
    else:
        response = await c.post(entry, json={"turn_id": key, "text": text, "source": "app"})
        result = frames(response)[-1]
        answer = result["text"]
    elapsed = round((perf_counter() - started) * 1000)
    print("turn", key, result.get("route"), elapsed, len(answer), flush=True)
    assert answer and "现有证据不足以核实回答" not in answer
    return result, answer


async def test_console_to_stream_hotel_budget_and_private_read(tmp_path):
    app = isolated_app(tmp_path)
    async with app.router.lifespan_context(app), browser(app) as c:
        state = app.state
        state.settings.aegis_enterprise_mode = False
        state.settings.aegis_auth_passphrase = ""
        broker = attach_queue(app)
        clock, _ = await send(c, MAIN, "clock", "现在几点了？")
        assert clock["route"] == "time" and clock["tokens"] == 0
        weather, text = await send(c, MAIN, "weather", "后天深圳天气怎么样？")
        assert weather["route"] == "weather" and "深圳" in text
        hotel, text = await send(c, STREAM, "lodging", "帮我找一家那边 500 元以内的酒店")
        assert hotel["route"] == "hotel" and "深圳" in text and "超时" not in text
        assert "参考价" in text
        print("verified_price", "参考价" in text, flush=True)
        evidence = await state.redis_cp.cache_get(hotel_cache_key("深圳", max_price_cny=500))
        assert evidence and evidence["details"]["sources"]
        assert evidence["details"]["max_price_cny"] == 500
        assert evidence["details"]["hotels"], "No evidence-backed options extracted"
        calendar, text = await send(c, MAIN, "calendar", "查一下我明天有什么日程安排？")
        assert calendar["route"] == "personal" and "日程" in text
        assert any(s in text for s in ("没有", "暂无", "没查到", "没有找到"))
        assert not await broker.dequeue_fair("test")


@pytest.mark.parametrize("entry", [MAIN, STREAM])
async def test_full_priced_brief_delivery(tmp_path, entry):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    app = isolated_app(tmp_path, run_task=True)
    async with app.router.lifespan_context(app), browser(app) as c:
        state = app.state
        state.settings.aegis_enterprise_mode = False
        state.settings.aegis_auth_passphrase = ""
        day = (datetime.now(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=1)).isoformat()
        job, _ = await send(c, entry, "priced", COMPARISON)
        tid = job.get("task_session_id") or job.get("task_id")
        assert job["route"] == "background" and tid
        async with asyncio.timeout(180):
            while tid in state.orchestrator._bg_tasks:
                await asyncio.sleep(0.25)
        task = await state.tree_store.get_session(tid)
        nodes = await state.tree_store.get_recent_branch(tid, limit=80)
        tools = [n for n in nodes if n["node_type"] == "tool_result"]
        print(task["task_status"], [(n["tool_name"], n["meta"]["ok"]) for n in tools], flush=True)
        assert task["task_goal"] == COMPARISON
        assert task["task_status"] == "SUCCEEDED"
        assert len(tools) == 4 and all(n["meta"]["ok"] for n in tools)
        final = next(n for n in reversed(nodes) if n["role"] == "assistant" and n["content"])
        assert final["meta"]["evidence"]["status"] == "supported"
        answer = final["content"]
        weather = next(n["details"] for n in tools if n["tool_name"] == "weather_forecast")
        forecast = next(r for r in weather["forecast"] if r["date"] == day)
        assert day in answer and str(forecast["temp_max_c"]) in answer
        quotes = [n["details"] for n in tools if n["tool_name"] == "stock_quote"]
        assert {q["symbol"] for q in quotes} == {"600519", "NVDA"}
        assert all(str(q["price"]) in answer for q in quotes)
        stay = next(n["details"] for n in tools if n["tool_name"] == "hotel_search")
        assert (stay["city"], stay["area"], stay["max_price_cny"]) == ("北京", "国贸", 800)
        assert len({h["name"] for h in stay["hotels"] if h["name"] in answer}) >= 2
        assert "800" in answer and "国贸" in answer


async def test_stream_queues_only_one_brief(tmp_path):
    app = isolated_app(tmp_path)
    async with app.router.lifespan_context(app), browser(app) as c:
        state = app.state
        state.settings.aegis_enterprise_mode = False
        state.settings.aegis_auth_passphrase = ""
        attach_queue(app)
        query = "帮我在后台做一份北京天气、茅台和英伟达股价、北京国贸附近酒店的简报"
        first, _ = await send(c, STREAM, "brief", query)
        replay, _ = await send(c, STREAM, "brief", query)
        assert first["route"] == "background" and first["task_id"] == replay["task_id"]
        sid = (await state.tree_store.get_or_create_main_session())["id"]
        task, = await state.orchestrator.list_active_tasks(sid)
        assert task["id"] == first["task_id"]


async def test_console_preference_receipt_and_read_only_mail(tmp_path):
    app = isolated_app(tmp_path, run_task=True)
    async with app.router.lifespan_context(app), browser(app) as c:
        state = app.state
        state.settings.aegis_enterprise_mode = False
        state.settings.aegis_auth_passphrase = ""
        clock, _ = await send(c, MAIN, "clock", "现在几点了？")
        assert clock["route"] == "time" and clock["tokens"] == 0
        saved, text = await send(c, MAIN, "budget", "记住我以后出差酒店预算控制在 700 元以内。")
        revisions = await state.memory_store.profile_service.list(history=True)
        assert len(revisions) == 1 and revisions[0]["status"] == "candidate"
        assert "700" in revisions[0]["value"] and "每晚" not in revisions[0]["value"]
        assert "700" in text and "待确认" in text and "尚未生效" in text
        before = {a["action_id"] for a in await state.hitl_manager.list_actions()}
        draft, text = await send(
            c, MAIN, "draft", "帮我核对一下发给 stranger-test@example.com 的“跨年行程确认”邮件应该怎么写。"
        )
        assert draft["main_session_id"] == saved["main_session_id"]
        assert "跨年" in text and "<tool_call>" not in text
        assert {a["action_id"] for a in await state.hitl_manager.list_actions()} == before
        nodes = await state.tree_store.get_branch_path(draft["main_session_id"])
        assert all(n["tool_name"] != "email_send" for n in nodes if n["role"] == "tool")


async def test_console_queued_research_then_progress_and_spoken_cancel(tmp_path):
    app = isolated_app(tmp_path)
    async with app.router.lifespan_context(app), browser(app) as c:
        state = app.state
        state.settings.aegis_enterprise_mode = False
        state.settings.aegis_auth_passphrase = ""
        attach_queue(app)
        started, _ = await send(c, MAIN, "research", "帮我在后台调研一下今年热门的 AI 眼镜产品对比")
        assert started["route"] == "background" and started["status"] == "task_spawned"
        tid = started["task_session_id"]
        sid = started["main_session_id"]
        (task,) = await state.orchestrator.list_active_tasks(sid)
        assert task["id"] == tid
        progress, _ = await send(c, MAIN, "progress", "我刚才那个后台任务现在进度怎么样了？")
        assert progress["route"] == "task_control" and not progress["tokens"]
        assert len(await state.orchestrator.list_active_tasks(sid)) == 1
        cancel, text = await send(c, STREAM, "cancel", "把刚才的后台任务取消掉")
        assert cancel["route"] == "task_control" and "已取消" in text
        assert (await state.tree_store.get_session(tid))["task_status"] == "CANCELLED"
        assert not await state.orchestrator.list_active_tasks(sid)


@pytest.mark.parametrize(
    "topic,query,expected_tools",
    [
        (
            "眼镜",
            "帮我在后台调研一下今年热门的 AI 眼镜产品对比，整理核心参数和定位差异",
            {"perplexity_research", "web_search", "dispatch_subagent"},
        ),
        (
            "北京",
            "帮我在后台做一份北京天气、茅台和英伟达股价、北京国贸附近酒店的简报",
            {"weather_forecast", "stock_quote", "hotel_search", "dispatch_subagent"},
        ),
    ],
    ids=["research", "brief"],
)
async def test_real_public_research_is_delivered_with_consistent_status(
    tmp_path, topic, query, expected_tools
):
    app = isolated_app(tmp_path, run_task=True)
    async with app.router.lifespan_context(app), browser(app) as c:
        state = app.state
        state.settings.aegis_enterprise_mode = False
        state.settings.aegis_auth_passphrase = ""
        start = perf_counter()
        job, _ = await send(c, MAIN, "complete", query)
        tid = job["task_session_id"]
        assert tid
        async with asyncio.timeout(200):
            while tid in state.orchestrator._bg_tasks:
                await asyncio.sleep(0.25)
        task = await state.tree_store.get_session(tid)
        nodes = await state.tree_store.get_recent_branch(tid, limit=80)
        tools = [n for n in nodes if n["node_type"] == "tool_result"]
        denied = sum("公网查询被防外泄" in n["content"] for n in tools)
        async with state.db.session() as db:
            out = await db.scalar(select(DeliveryOutboxRecord).filter_by(source_session_id=tid))
        summary = task["result_summary"]
        print(
            "delivery",
            topic,
            task["task_status"],
            round((perf_counter() - start) * 1000),
            "tools",
            len(tools),
            "blocked",
            denied,
            "chars",
            len(summary),
            "channel",
            out.primary_channel if out else "missing",
            flush=True,
        )
        assert out and out.primary_channel != "glasses"
        assert json.loads(out.payload_json)["task_status"] == task["task_status"]
        assert any(n["tool_name"] in expected_tools for n in tools)
        assert not denied
        assert summary and "现有证据不足以核实回答" not in summary
        assert task["task_status"] == "SUCCEEDED"
        assert "未核实" not in summary and topic in summary
        assert_delivered_evidence(topic, nodes)


def assert_delivered_evidence(topic, nodes):
    """Grade the persisted answer. A receipt can truncate a long report."""
    final = next(n for n in reversed(nodes) if n["role"] == "assistant" and n["content"])
    answer = final["content"]
    assert final["meta"]["evidence"]["status"] == "supported"
    assert topic in answer and "现有证据不足以核实回答" not in answer
    tools = [n for n in nodes if n["node_type"] == "tool_result"]
    if topic == "北京":
        weather = next(n["details"] for n in tools if n["tool_name"] == "weather_forecast")
        quotes = [n["details"] for n in tools if n["tool_name"] == "stock_quote"]
        hotels = next(n["details"] for n in tools if n["tool_name"] == "hotel_search")
        assert str(weather["current"]["temp_c"]) in answer
        assert len({q["symbol"] for q in quotes}) == 2
        assert all(str(q["price"]) in answer for q in quotes)
        assert any(h["name"] in answer for h in hotels["hotels"])
    else:
        # Require information beyond the task acknowledgement or a source count.
        assert len(answer) >= 80
        assert any(word in answer for word in ("对比", "镜片", "续航", "镜框", "显示", "拍摄"))
        assert any(
            (n["meta"] or {}).get("ok")
            and n["tool_name"]
            in {
                "web_search",
                "perplexity_research",
                "news_search",
                "web_fetch_page",
            }
            for n in tools
        )
