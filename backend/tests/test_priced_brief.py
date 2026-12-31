import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_workbench_assistant import MAIN, browser
from workbench import workbench

from aegis_pa.connectors.hotel_listings import _listings
from aegis_pa.connectors.travel_hotel import _nightly_price
from aegis_pa.intent import decide, local_decision
from aegis_pa.intent.goals import public_brief
from aegis_pa.runtime.public_review import brief_request, verified_travel_brief
from aegis_pa.runtime.receipt_evidence import PriceFact, receipt_line
from aegis_pa.runtime.run_state import TurnState
from aegis_pa.runtime.tools import ToolOutcome

BRIEF = (
    "帮我查一下明天北京天气，查一下贵州茅台和英伟达最新股价，"
    "再对比几家北京国贸附近 800 元以内的酒店，最后整理一份简报"
)
MIXED = "明天广州天气怎么样，顺便帮我在后台调研一下今年热门的 AI 眼镜产品对比"


async def test_explicit_goals_do_not_need_a_model_or_drop_constraints(monkeypatch):
    selector = AsyncMock(side_effect=AssertionError("must be locally bound"))
    monkeypatch.setattr("aegis_pa.intent.router.select_route", selector)
    plan = await decide(BRIEF, context={})
    assert plan["text"] == BRIEF and plan["background"] and plan["capability"] == "synthesis"
    active = {"active_tasks": [{"task_goal": BRIEF, "task_status": "RUNNING", "id": "job"}]}
    replay = await decide(BRIEF, context=active)
    assert replay["action"] == "status" and replay["target_task_id"] == "job"
    mixed = await decide(MIXED, context=active)
    assert mixed["kind"] == "mixed" and mixed["qa_text"] == "明天广州天气怎么样"
    assert mixed["text"] == "帮我在后台调研一下今年热门的 AI 眼镜产品对比"
    assert mixed["selection"].picked[1]["weather_time"]["day_offset"] == 1
    assert mixed["selection"].picked[1]["location"]["location"] == "广州"
    assert public_brief(BRIEF) == ("北京", "国贸", ("600519", "NVDA"), 1, 800, 2)
    other = (
        "查一下上海后天天气，查询苹果与腾讯股价，比较三家上海静安寺附近600元以下酒店，汇总成报告"
    )
    assert public_brief(other) == ("上海", "静安寺", ("AAPL", "0700.HK"), 2, 600, 3)
    selector.assert_not_awaited()


@pytest.mark.parametrize(
    "text",
    [
        BRIEF.replace("明天北京", "明天上海"),
        BRIEF.replace("英伟达", "未知标的"),
        BRIEF.replace("国贸", "我的日历"),
        BRIEF.replace("元以内", "美元以内"),
        BRIEF.replace("几家", "十家"),
        BRIEF.replace("附近", "附近可开发票"),
        BRIEF.replace("明天", "如果明天"),
        BRIEF + "，发送给同事",
        MIXED.replace("顺便", "如果下雨就"),
        MIXED.replace("广州", "上海和北京"),
        MIXED.replace("产品对比", "产品对比，再查我的日历"),
        MIXED + "，发给他",
        MIXED + "，别查了",
    ],
)
def test_unbound_or_extra_conditions_do_not_authorize_a_local_dispatch(text):
    plan = local_decision(text, {})
    assert not plan or not plan["background"]


def test_price_is_scoped_to_one_listing_and_district():
    def card(name, area, price):
        return (
            f'<div class="hotels"><h3><a>{name}</a></h3>酒店位置：{area}'
            f'<li class="rmb">{price}</li></div>'
        )

    text = "<title>杭州酒店</title>" + "".join(
        [
            card("杭州甲宾馆", "西湖", "¥650 起"),
            card("杭州乙饭店", "西湖", "¥410起"),
            card("杭州丙酒店", "西湖", "人均¥220起"),
            card("杭州丁酒店", "武林", "¥230起"),
            card("杭州戊酒店", "西湖", "¥299-799"),
            card("杭州己酒店", "西湖", "未定"),
            card("上海酒店", "西湖", "¥127起"),
            card("杭州点击支付酒店", "西湖", "¥100起"),
            card("杭州庚酒店", "西湖", "¥490起</li><li class='rmb'>¥90起"),
        ]
    )
    url = "https://www.lvwo.com/hotel/hangzhou.html"
    rows = list(_listings(text.encode(), url, "杭州", "西湖", 500))
    assert [r["name"] for r in rows] == ["杭州乙饭店"]
    assert _nightly_price(rows[0]) == Decimal(410)
    assert _nightly_price({"price_cny_est": "¥300-800"}) is None
    facts = []
    receipt_line(
        "hotel_search",
        "public_web",
        {
            "card_type": "hotel_search",
            "hotels": rows,
            "sources": [{"url": url, "snippet": "杭州乙饭店 ；杭州丙酒店 ¥410起"}],
        },
        prices=facts,
    )
    assert not facts


def test_report_requires_target_date_and_distinct_budget_quotes():
    turn = TurnState(BRIEF, None, [])
    turn.bind_voice_search(BRIEF, [])
    turn.request_id = "owner"
    turn.deferred = {"hotel_search", "stock_quote", "weather_forecast"}
    spec = SimpleNamespace(risk_level="R0")
    registry = SimpleNamespace(builtin=lambda _: spec, get_spec=lambda _: spec)
    plan = SimpleNamespace(
        reference_time=datetime(2026, 12, 30, 18, tzinfo=UTC).isoformat(),
        request_timezone="Asia/Shanghai",
        advice_only=False,
        resident_action=None,
        hotel_refinement=None,
        team=None,
        time_conversion=None,
        should_spawn_task=True,
    )
    run = SimpleNamespace(is_task=True, session={"task_goal": BRIEF}, plan=plan, run_id="test")
    assert len(brief_request(run, turn, registry).tool_calls) == 4
    assert turn.forecast_date == "2027-01-01"
    weather = {
        "card_type": "weather",
        "source": "Open-Meteo",
        "city": "北京",
        "current": {"temp_c": 25},
        "forecast": [],
    }
    assert not receipt_line(
        "weather_forecast", "trusted_api", weather, forecast_date=turn.forecast_date
    )
    weather["forecast"] = [
        {
            "date": "2027-01-01",
            "condition": "多云",
            "temp_min_c": -4,
            "temp_max_c": 6,
        }
    ]
    line = receipt_line(
        "weather_forecast", "trusted_api", weather, forecast_date=turn.forecast_date
    )
    assert "2027-01-01" in line and "-4 至 6℃" in line and "25" not in line
    turn.successful = set(turn.deferred)
    turn.forecasts = {"北京": {turn.forecast_date: 6}}
    turn.hotel_lookup = ("北京", "国贸")
    turn.hotel_ceiling = 800
    turn.receipt_lines = [
        ("weather_forecast", line),
        ("stock_quote", "贵州茅台"),
        ("stock_quote", "英伟达"),
        ("hotel_search", "候选"),
    ]
    turn.prices = [
        PriceFact("600519", Decimal(1350), "CNY", "s1", "stock_quote"),
        PriceFact("NVDA", Decimal(120), "USD", "s2", "stock_quote"),
        PriceFact("甲酒店", Decimal(430), "CNY", "a", "hotel_search"),
    ]
    assert not verified_travel_brief(turn)
    turn.prices.append(PriceFact("乙酒店", Decimal(801), "CNY", "b", "hotel_search"))
    assert not verified_travel_brief(turn)
    turn.prices[-1] = turn.prices[-1]._replace(amount=Decimal(800))
    report = verified_travel_brief(turn)
    assert "甲酒店 430 元" in report and "乙酒店 800 元" in report and line in report
    turn.hotel_lookup = ("北京", "其他")
    assert not verified_travel_brief(turn)


async def test_workbench_inline_replay_and_progress_during_and_after_completion(tmp_path):
    app = workbench(tmp_path, HARNESS_MAX_TOKENS_PER_RUN=50000)
    started = asyncio.Event()
    release = asyncio.Event()

    async def hotels(args):
        started.set()
        await release.wait()
        rows = [
            {"name": "北京甲酒店", "price_cny_est": "¥350起", "url": "a"},
            {"name": "北京乙酒店", "price_cny_est": "¥420起", "url": "a"},
        ]
        return ToolOutcome(
            "酒店公开起价",
            details={
                **args,
                "card_type": "hotel_search",
                "hotels": rows,
                "sources": [{"url": "a", "snippet": "北京甲酒店 ¥350起；北京乙酒店 ¥420起"}],
            },
            provenance="public_web",
        )

    async def quotes(args):
        return ToolOutcome(
            "行情",
            details={
                **args,
                "card_type": "stock",
                "price": 100,
                "currency": "CNY" if args["symbol"] == "600519" else "USD",
            },
            provenance="trusted_api",
        )

    async def weather(args):
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        day = datetime.now(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=1)
        return ToolOutcome(
            "天气",
            details={
                **args,
                "card_type": "weather",
                "source": "Open-Meteo",
                "forecast": [
                    {"date": day.isoformat(), "condition": "晴", "temp_min_c": 1, "temp_max_c": 9}
                ],
            },
            provenance="trusted_api",
        )

    async with app.router.lifespan_context(app), browser(app) as client:
        state = app.state
        state.settings.aegis_enterprise_mode = False
        state.settings.aegis_auth_passphrase = ""
        state.tool_registry.builtin("hotel_search").handler = hotels
        state.tool_registry.builtin("weather_forecast").handler = weather
        state.tool_registry.builtin("stock_quote").handler = quotes
        state.llm_router.stream_chat = AsyncMock(side_effect=AssertionError("unexpected model"))

        async def post(text, mid):
            res = await client.post(MAIN, json={"content": text, "message_id": mid})
            res.raise_for_status()
            return res.json()

        progress = "我刚才那个后台任务现在进度怎么样了？"
        first = await post(BRIEF, "first")
        assert first["route"] == "background"
        tid = first["task_session_id"]
        try:
            await asyncio.wait_for(started.wait(), 5)
            replay = await post(BRIEF, "repeated")
            assert replay["route"] == "task_control" and "正在执行" in replay["content"]
            assert "正在执行" in (await post(progress, "progress"))["content"]
        finally:
            release.set()
        done = await state.orchestrator.wait_for_task(tid, timeout=8)
        assert done["task_status"] == "SUCCEEDED"
        assert "已完成" in (await post(progress, "completed"))["content"]
        assert [t["id"] for t in await state.orchestrator.list_all_tasks()] == [tid]
        state.llm_router.stream_chat.assert_not_awaited()
