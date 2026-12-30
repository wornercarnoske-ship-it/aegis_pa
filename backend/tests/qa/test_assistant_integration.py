"""Aegis public QA integration. No model, network or external service required."""

import asyncio
from datetime import UTC, datetime

import pytest

from aegis_pa.qa import _history, qa_scope, run, select_route
from aegis_pa.qa.capabilities.base import CapabilityRequest
from aegis_pa.qa.capabilities.knowledge_base.store import BASIC_TOPICS, search_knowledge
from aegis_pa.qa.capabilities.timeweather.direct import explicit_request
from aegis_pa.qa.capabilities.timeweather.schema import TimeWeatherParams
from aegis_pa.qa.capabilities.websearch.native.service import web_search
from aegis_pa.qa.capabilities.websearch.perplexity.answerer import _messages
from aegis_pa.qa.config import _current, defaults
from aegis_pa.qa.service import model_gateway, stream_events


@pytest.mark.parametrize("text,zone,city", [
    ("上海现在几点？", None, "上海"),
    ("请问北京几点钟了？", "Europe/London", "北京"),
    ("现在几点？", "Asia/Shanghai", ""),
    ("当前几点？", "UTC+08:00", ""),
])
async def test_direct_current_time_without_model_or_redis(text, zone, city):
    history = [{"question": "杭州天气如何", "answer": "雨。"}]
    with qa_scope(llm_router=None, turn_id="local-clock", timeout_ms=3000) as usage:
        decision = await select_route(text, history)
        assert decision.intent == "time"
        assert decision.decision.context_dependency == "standalone"
        result = await run(text, history, timezone=zone, decision=decision)
        assert result["route"] == "time"
        assert result["source"] == "datetime"
        assert city in result["answer"] and "点" in result["answer"]
        assert usage.tokens == 0
        with pytest.raises(ValueError, match="exact history"):
            await run(text, [], timezone=zone, decision=decision)


@pytest.mark.parametrize("text,when,offset", [
    ("上海天气怎么样？", "current", None),
    ("北京今天的天气如何", "day_period", 0),
    ("杭州明天天气", "day_period", 1),
    ("上海后天天气预报", "day_period", 2),
])
async def test_direct_weather_still_uses_the_timeweather_contract(text, when, offset):
    with qa_scope(llm_router=None, turn_id="local-weather") as usage:
        selection = await select_route(text)
        assert selection.intent == "weather"
        parsed = TimeWeatherParams.model_validate(selection.picked[1])
        assert parsed.weather_time.type == when
        assert getattr(parsed.weather_time, "day_offset", None) == offset
        assert parsed.location.display_name in text
        assert usage.tokens == 0


@pytest.mark.parametrize("text", [
    "上海天气怎么样，我想订宾馆", "上海天气怎么样这句怎么翻译？", "上海和北京天气",
    "明天天气如何", "那边天气呢", "现在几点了？帮我发给家人", "上海今天要带伞吗",
    "从明天开始上海天气怎么样", "上次我问你上海天气怎么样", "上海天气和股价",
])
def test_fast_path_cannot_claim_mixed_or_implicit_requests(text):
    assert explicit_request(text, "zh-CN") is None


def test_private_or_partial_material_is_not_reused_by_public_steps():
    turns = [
        {"question": "我今天的会议安排", "answer": "未公开"},
        {"question": "上海天气", "answer": "内部资料"},
        {"question": "北京天气", "answer": "晴", "private_derived": True},
        {"question": "广州天气", "answer": "晴", "provenance": "delegated"},
        {"question": "武汉天气", "answer": "晴", "tainted": True},
        {"question": "南京天气", "answer": "晴", "visibility": "private"},
        {"question": "伦敦天气", "answer": "还没说完", "interrupted": True},
        {"question": "杭州天气", "answer": "晴"},
    ]
    assert _history(turns) == [
        {"question": "伦敦天气", "answer": "", "interrupted": True},
        {"question": "杭州天气", "answer": "晴"},
    ]


@pytest.mark.parametrize("query,resolved,expected", [
    ("那苹果呢", "苹果公司股票当前价格", "苹果公司股票当前价格"),
    ("那苹果呢", None, None),
    ("我的日历", "公开天气", None),
    ("再查一次", "我的会议纪要", None),
])
def test_only_a_public_self_contained_question_goes_to_perplexity(query, resolved, expected):
    request = CapabilityRequest(
        question=query, history=[{"question": "内部资料", "answer": "私信"}],
        processing_language="zh-CN", provider=None, response_mode="summary",
        websearch_need_url=False, now=datetime.now(UTC), user_id=None, longitude=None,
        latitude=None, timezone=None, model_context=None, rid="test",
        context_dependency="follow_up", resolved_question=resolved,
    )
    assert _messages(request) == ([{"role": "user", "content": expected}] if expected else [])


async def test_native_search_rejects_private_follow_up_before_choosing_provider():
    with pytest.raises(ValueError, match="Private context"):
        await web_search("请搜索我的会议纪要", provider="unconfigured")


async def test_audited_answers_from_configuration_have_no_database_dependency():
    answers = {topic: {"en-US": "Reviewed answer", "zh-CN": "审核答复"} for topic in BASIC_TOPICS}
    configured = defaults.model_copy(update={"KB_ANSWERS": answers})
    token = _current.set(configured)
    try:
        assert len(BASIC_TOPICS) == 4
        for topic in BASIC_TOPICS:
            cn = await search_knowledge("basic", topic, "zh-CN")
            assert cn["answer"] == "审核答复" and cn["answer_lang"] == "zh-CN"
            fallback = await search_knowledge("basic", topic, "fr-FR")
            assert fallback["answer"] == "Reviewed answer" and fallback["answer_lang"] == "en-US"
        assert not (await search_knowledge("basic", "unknown"))["hit"]
    finally:
        _current.reset(token)


async def test_stream_callback_is_scoped_and_cumulative():
    async def stream(turn_id):
        received = []

        async def send(text):
            received.append(text)

        with qa_scope(llm_router=None, turn_id=turn_id, on_partial=send) as usage:
            await stream_events.publish_partial(turn_id)
            stream_events.add_external_tokens(len(turn_id))
            await asyncio.sleep(0)
            assert received == [turn_id]
            assert model_gateway.bindings.get().turn_id == turn_id
            assert usage.tokens == len(turn_id)
        assert model_gateway.bindings.get() is None

    await asyncio.gather(stream("first"), stream("second"))


def test_nested_budget_cannot_extend_a_turn_deadline():
    with qa_scope(llm_router=None, turn_id="deadline", timeout_ms=5):
        with model_gateway.request_budget(9000):
            assert model_gateway.remaining_budget_ms() <= 5
        with model_gateway.request_budget(0):
            with pytest.raises(model_gateway.ModelServiceError) as raised:
                model_gateway.remaining_budget_ms()
            assert raised.value.status_code == 504
