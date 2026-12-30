from qa.model_fixtures import split_summary
"""Weather thresholds use exact units and preserve unknown alert requirements."""

from aegis_pa.qa.orchestrator import pipeline
from aegis_pa.qa.service import model_gateway
import time
from qa.finish_support import _finish as finish_answer
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.capabilities.timeweather import executor as tw_executor
from qa.model_fixtures import split_completion
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from qa.migration_validation import validate_router_decision
from aegis_pa.qa.capabilities.timeweather.weather_render import evaluate_weather_conditions, weather_summary_data
from aegis_pa.qa.capabilities.timeweather.templates import render_weather_facts

QUERY = "我们准备明天下午在深圳办户外活动，只有在降雨概率低于20%、阵风低于30公里/小时且无生效预警时才举行。请逐项核对并给出结论。"
CRITERIA = {"precipitation_probability_below": 0.2, "wind_gust_below": 30,
            "wind_gust_unit": "km/h", "require_no_alerts": True}
DATA = {"location": {"name": "Shenzhen"},
        "requested_time": {"type": "day_period", "day_offset": 1, "period": "afternoon"},
        "resolved_period": {"start": "2026-09-16T12:00:00+08:00", "end": "2026-09-16T17:59:59+08:00"},
        "weather": {"precipitation_probability": 0, "wind_speed_max": 100, "wind_gust": 3.14,
                    "coverage": {"complete": True}}}


@pytest.mark.parametrize("weather_changes,criteria_changes,expected", [
    ({}, {}, ["met", "met", "unknown"]),
    ({"precipitation_probability": 0.2}, {}, ["not_met", "met", "unknown"]),
    ({"wind_gust": 10}, {"wind_gust_below": 36}, ["met", "not_met", "unknown"]),
    ({"wind_gust": 3.14}, {"wind_gust_below": 3.14, "wind_gust_unit": "m/s"}, ["met", "not_met", "unknown"]),
    ({"wind_gust": None}, {}, ["met", "unknown", "unknown"]),
    ({"field_periods": {"wind_gust": {"complete": False}}}, {}, ["met", "unknown", "unknown"]),
    ({"wind_gust": 0}, {"require_no_alerts": False}, ["met", "met"]),
])
def test_condition_boundaries_and_missing_data(weather_changes, criteria_changes, expected):
    data = copy.deepcopy(DATA)
    data["weather"].update(weather_changes)
    result = evaluate_weather_conditions(data, {**CRITERIA, **criteria_changes})
    assert [c["status"] for c in result["results"][0]["checks"]] == expected
    assert result["status"] == ("not_met" if "not_met" in expected else "unknown" if "unknown" in expected else "met")


def payload():
    return {"intent": "weather", "route": "weather", "freshness": "current", "data_dependency": "public",
            "location": {"type": "named", "location": "Shenzhen,CN"}, "weather_time": DATA["requested_time"],
            "weather_conditions": dict(CRITERIA), "requested_weather_fields": ["precipitation_probability", "wind_speed", "alerts"],
            "answer_language": "zh-CN"}


@pytest.mark.parametrize("change", ["empty", "null", "missing_alerts", "bad_unit", "percent", "mixed_selection"])
def test_invalid_conditions_are_rejected(change):
    request = payload()
    if change == "empty": request["weather_conditions"] = {}
    elif change == "null": request["weather_conditions"] = None
    elif change == "missing_alerts": request["requested_weather_fields"].remove("alerts")
    elif change == "bad_unit": request["weather_conditions"]["wind_gust_unit"] = "mph"
    elif change == "percent": request["weather_conditions"]["precipitation_probability_below"] = 20
    else:
        request["weather_time"] = {"type": "day_range", "day_offset": 1, "day_count": 2, "period": "afternoon",
                                   "selection": {"precipitation_probability_below": 0.2}}
    assert validate_router_decision(json.dumps(request), "zh-CN").errors


def test_router_returns_three_checks_and_verdict_without_extra_model_calls(monkeypatch):
    calls = []
    async def model(**kwargs):
        calls.append("routing")
        assert len(calls) == 1
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload())))])
    async def weather(lon, lat, location, expression, *args, **kwargs):
        assert location == "Shenzhen,CN" and expression == DATA["requested_time"]
        return copy.deepcopy(DATA)
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(model))
    monkeypatch.setattr(tw_executor, "get_weather", weather)
    # 改造后条件核对由模板直接写出，只有路由一次模型调用，不再经过翻译压缩。
    async def gate(text, *args, **kwargs):
        calls.append("final_translation")
        return text
    monkeypatch.setattr(postprocess, "translate", gate)
    response = asyncio.run(pipeline.run(QUERY, response_mode="summary", user_id="conditions-test"))
    answer = response["answer"]
    assert calls == ["routing"]
    assert answer.startswith("暂不能确认满足全部举办条件")
    assert "11.304公里/小时" in answer and "<30公里/小时" in answer
    assert "0%" in answer and "<20%" in answer
    assert answer.count("无生效预警：无法确认") == 1
    assert "100米/秒" not in answer and len(answer) <= 130


def test_grouped_condition_results_preserve_failed_item_and_projection():
    group = {"results": [copy.deepcopy(DATA), {"error": {"code": "UPSTREAM_ERROR"},
                                              "location": {"name": "Hong Kong"}}]}
    result = evaluate_weather_conditions(group, CRITERIA)
    group["condition_result"] = result
    assert result["status"] == "unknown"
    assert result["results"][0]["checks"][1]["value"] == 11.304
    assert all(c["status"] == "unknown" for c in result["results"][1]["checks"])
    assert weather_summary_data(group)["condition_result"] == result
    # 改造前多地点条件核对交给模型写；现在由模板逐个地点写出，失败的地点逐条标“数据不足，无法确认”，不丢。
    answer = render_weather_facts(group, {"requested_weather_fields": []}, "zh-CN")
    assert answer.startswith("暂不能确认满足全部举办条件。")
    assert "Shenzhen明天下午：" in answer and "11.304公里/小时" in answer
    assert "Hong Kong：" in answer and answer.count("数据不足，无法确认") == 2
    assert answer.count("无生效预警：无法确认") == 2


def test_english_conditions_use_template_without_models(monkeypatch):
    # 改造前英文条件核对由模型总结再翻译；现在模板直接写出，结论仍是“无法确认”，逐项数值和阈值都在。
    data = copy.deepcopy(DATA)
    data["condition_result"] = evaluate_weather_conditions(data, CRITERIA)
    async def forbidden(*args, **kwargs):
        pytest.fail("条件核对模板答案不能调用模型")
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    monkeypatch.setattr(postprocess, "translate", forbidden)
    response = asyncio.run(finish_answer("conditions", time.perf_counter(), QUERY, "summary", "weather",
        "third_party_weather", data, "en-US", summary_options={"requested_weather_fields": payload()["requested_weather_fields"]}))
    assert response["answer"] == ("Cannot confirm all activity conditions. Tomorrow afternoon: maximum hourly rain probability 0%, <20%, met; "
                                  "maximum gust 11.304 km/h, <30 km/h, met; no active alerts: cannot confirm.")
