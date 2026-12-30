from aegis_pa.qa.config import settings
from qa.model_fixtures import split_summary
"""Multi-day weather selection uses one provider snapshot and exact thresholds."""

from aegis_pa.qa.orchestrator import pipeline
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.timeweather import executor as tw_executor
from qa.model_fixtures import split_completion
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from aegis_pa.qa.capabilities.timeweather import time_weather as weather

from qa.migration_validation import validate_router_decision
from aegis_pa.qa.capabilities.timeweather.weather_render import select_weather_period, weather_summary_data
from aegis_pa.qa.capabilities.timeweather.templates import render_weather_facts

NOW = datetime(2026, 9, 15, 3, tzinfo=timezone.utc)
QUERY = "未来三天在厦门选一个下午野餐，要求降雨概率低于30%、风力不大，请推荐最合适的一天并列出数据。"
FIELDS = ["precipitation_probability", "wind_speed"]
RANGE = {"type": "day_range", "day_offset": 0, "day_count": 3, "period": "afternoon",
         "selection": {"precipitation_probability_below": 0.3, "prefer_light_wind": True}}


def forecast(probs=(0.15, 0.3, 0.2), speeds=(10.3, 2, 3), gap=False):
    rows = []
    for day in range(3):
        for hour in range(6):
            if gap and day == 1 and hour == 2:
                continue
            dt = NOW.replace(hour=4) + timedelta(days=day, hours=hour)  # 12:00—17:00 China time
            rows.append({"dt": int(dt.timestamp()), "main": {"temp": 25, "humidity": 60, "feels_like": 26},
                         "weather": [{"description": "clear sky"}], "pop": probs[day],
                         "wind": {"speed": speeds[day], "gust": speeds[day] + 2}})
    return {"city": {"timezone": 28800, "coord": {"lat": 24.4798, "lon": 118.0819}}, "list": rows}


def install_provider(monkeypatch, data=None, error=None):
    calls = []
    async def provider(client, user_id, query, product, *args):
        calls.append(product)
        if error:
            raise weather.TimeWeatherError(error)
        return data
    monkeypatch.setattr(weather, "_query_weather_provider", provider)
    return calls


def fetch(expression=None):
    return asyncio.run(weather.get_weather(None, None, "Xiamen,CN", expression or RANGE, "weather", None,
                       "zh-CN", user_id="range-test", now=NOW, requested_fields=FIELDS))


def test_three_afternoons_share_snapshot_and_strict_threshold(monkeypatch):
    calls = install_provider(monkeypatch, forecast())
    data = fetch()
    assert calls == ["hourly_weather"]
    assert [r["resolved_period"]["start"] for r in data["results"]] == [f"2026-09-{d}T12:00:00+08:00" for d in (15, 16, 17)]
    result = select_weather_period(data)
    assert [r["status"] for r in result["candidates"]] == ["excluded", "excluded", "eligible"]
    assert result["best_index"] == 2
    assert result["candidates"][2]["wind_gust"] == 5
    projected = weather_summary_data(data, FIELDS)
    assert projected["selection_result"] == result
    assert len(projected["results"]) == 3
    assert projected["results"][2]["resolved_period"]["start"].startswith("2026-09-17")
    fetch()
    assert calls == ["hourly_weather", "hourly_weather"]  # No cache shared between user requests.


def test_no_matching_day_does_not_force_recommendation(monkeypatch):
    install_provider(monkeypatch, forecast(probs=(0.15, 0, 0), speeds=(10.3, 9.95, 7.56)))
    data = fetch()
    assert select_weather_period(data)["best_index"] is None
    text = render_weather_facts(data, {"requested_weather_fields": FIELDS}, "zh-CN")
    assert text.startswith("没有符合筛选条件的日期。")
    assert "不是通用安全标准" in text
    # 三个下午逐个列出，并标明不符合。
    assert all(f"{day}下午：" in text for day in ("今天", "明天", "后天"))
    assert text.count("不符合") == 3


def test_missing_hour_is_not_eligible_or_silently_ignored(monkeypatch):
    install_provider(monkeypatch, forecast(probs=(0.1, 0.1, 0.1), speeds=(8, 1, 3), gap=True))
    data = fetch()
    result = select_weather_period(data)
    assert result["candidates"][1]["status"] == "unknown"
    assert result["best_index"] == 2 and result["has_unknown"]
    assert "无法确定全部时段中的最优" in render_weather_facts(data, {"requested_weather_fields": FIELDS}, "zh-CN")


def test_provider_error_cached_without_fabricating_days(monkeypatch):
    calls = install_provider(monkeypatch, error="UPSTREAM_ERROR")
    data = fetch()
    assert calls == ["hourly_weather"]
    assert len(data["results"]) == 3
    assert all(r["error"]["code"] == "UPSTREAM_ERROR" for r in data["results"])
    assert select_weather_period(data)["best_index"] is None


@pytest.mark.parametrize("speeds, best_index, conclusion", [
    ((10.3, 2, 3), 2, "后天下午更合适"),
    ((10.3, 9.95, 7.56), None, "没有符合筛选条件的日期"),
])
def test_router_selection_rendered_without_model_compression(monkeypatch, speeds, best_index, conclusion):
    # 本用例检查开关关闭时“超长完整交付”；开关打开时的截短见 test_answer_truncate.py。
    monkeypatch.setattr(settings, "ANSWER_TRUNCATE_ENABLED", False)
    # 改造前挑选结果超长会交给模型压缩；现在模板直接交付，超长时完整优先（记“超长”日志，眼镜端后续做滚动）。
    calls = install_provider(monkeypatch, forecast(speeds=speeds))
    payload = {"intent": "weather", "route": "weather", "freshness": "current", "data_dependency": "public",
               "location": {"type": "named", "location": "Xiamen,CN"}, "weather_time": RANGE,
               "requested_weather_fields": FIELDS, "answer_language": "zh-CN"}
    model_calls = []
    async def model(**kwargs):
        model_calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
    async def fetch_at_fixed_time(*args, **kwargs):
        return await weather.get_weather(*args, **{**kwargs, "now": NOW})
    async def forbidden(*args, **kwargs):
        pytest.fail("selection is rendered locally without model calls")
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(model))
    monkeypatch.setattr(tw_executor, "get_weather", fetch_at_fixed_time)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    result = asyncio.run(pipeline.run(QUERY, response_mode="summary"))
    assert len(model_calls) == 1 and calls == ["hourly_weather"]
    assert result["answer"].startswith(conclusion + "。")
    assert "降雨概率低于30%" in result["answer"] and "风速低于5米/秒" in result["answer"]
    for prob, speed in zip((15, 30, 20), speeds):
        assert f"降雨概率{prob}%，风速{speed:g}米/秒" in result["answer"]


@pytest.mark.parametrize("changes", [{"day_count": 1}, {"day_count": 17}, {"day_offset": -1},
                                    {"selection": {"precipitation_probability_below": 30}},
                                    {"selection": {"wind_speed_below_mps": -2}}])
def test_range_contract_rejects_invalid_inputs(changes):
    payload = {"intent": "weather", "route": "weather", "freshness": "current", "data_dependency": "public",
               "location": {"type": "named", "location": "Xiamen,CN"}, "weather_time": {**RANGE, **changes},
               "requested_weather_fields": FIELDS, "answer_language": "zh-CN"}
    assert validate_router_decision(json.dumps(payload), "zh-CN").errors


def test_multiple_whole_days_reuse_daily_product(monkeypatch):
    data = forecast()
    data["list"] = [{"dt": int((NOW + timedelta(days=day)).timestamp()), "temp": {"min": 20 + day, "max": 25 + day},
                     "weather": [{"description": "clear sky"}], "speed": 2, "pop": 0.1} for day in range(3)]
    calls = install_provider(monkeypatch, data)
    result = fetch({"type": "day_range", "day_offset": 0, "day_count": 3, "period": "all_day"})
    assert calls == ["daily_weather"]
    assert [r["weather"]["temperature_max"] for r in result["results"]] == [25, 26, 27]
