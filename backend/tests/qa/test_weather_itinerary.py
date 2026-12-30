from qa.model_fixtures import split_summary
"""Each weather stop retains its own place and local clock time."""

from aegis_pa.qa.orchestrator import pipeline
from aegis_pa.qa.service import model_gateway
from qa.finish_support import _finish as finish_answer
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.capabilities.timeweather import executor as tw_executor
from qa.model_fixtures import split_completion
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from aegis_pa.qa.capabilities.timeweather import time_weather as weather

from qa.migration_validation import validate_router_decision
from aegis_pa.qa.capabilities.timeweather.weather_render import weather_summary_data

NOW = datetime(2026, 9, 15, 3, tzinfo=timezone.utc)
QUERY = "我明天8点从广州出发，12点到深圳，18点到香港。请按各地当地时段比较天气，并提示交通可能受影响的环节。"
COMMUTE_QUERY = "北京明天早上7点到9点和晚上6点到8点的天气分别怎样？给我通勤提醒。"
PLACES = [("Guangzhou,CN", "08:00", "Asia/Shanghai"),
          ("Shenzhen,CN", "12:00", "Asia/Shanghai"),
          ("Hong Kong,HK", "18:00", "Asia/Hong_Kong")]


def decision(places=PLACES):
    return {"intent": "weather", "route": "weather", "freshness": "current", "data_dependency": "public",
            "answer_language": "zh-CN", "requested_weather_fields": ["temperature", "precipitation_probability"],
            "weather_queries": [{"location": {"type": "named", "location": name},
                                 "weather_time": {"type": "day_time", "day_offset": 1, "time": clock}}
                                for name, clock, _ in places]}


@pytest.mark.parametrize("places,failed", [(PLACES, None), (PLACES, "Shenzhen,CN"),
    ([("Tokyo,JP", "08:00", "Asia/Tokyo"), ("Los Angeles,US", "18:00", "America/Los_Angeles")], None)])
def test_stop_times_reach_hourly_provider_and_summary(monkeypatch, places, failed):
    payload = decision(places)
    candidates = {name: {"name": name.split(",")[0], "country": name.split(",")[1],
                        "latitude": 20 + i, "longitude": 100 + i, "iana_timezone": zone}
                  for i, (name, _, zone) in enumerate(places)}
    monkeypatch.setattr(weather, "_city_candidates", lambda name: [candidates[name]])
    calls, clocks = [], []

    async def model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])

    async def provider(client, user_id, query, product, language, request_id, latitude, longitude):
        index = int(latitude - 20)
        name, clock, zone = places[index]
        calls.append((name, product))
        assert user_id == "itinerary-test" and longitude == 100 + index
        if name == failed:
            raise weather.TimeWeatherError("UPSTREAM_ERROR")
        local = NOW.astimezone(ZoneInfo(zone)) + timedelta(days=1)
        hour, minute = map(int, clock.split(":"))
        local = local.replace(hour=hour, minute=minute, second=0)
        return {"city": {"timezone": int(local.utcoffset().total_seconds()),
                         "coord": {"lat": latitude, "lon": longitude}},
                "list": [{"dt": int(local.timestamp()), "main": {"temp": 20 + index},
                          "weather": [{"description": "light rain"}], "pop": 0.1 * (index + 1),
                          "wind": {"speed": 2}}]}

    async def fetch(*args, **kwargs):
        clocks.append(kwargs["now"])
        return await weather.get_weather(*args, **{**kwargs, "now": NOW})

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(model))
    monkeypatch.setattr(weather, "_query_weather_provider", provider)
    monkeypatch.setattr(tw_executor, "get_weather", fetch)
    response = asyncio.run(pipeline.run(QUERY, response_mode="raw", user_id="itinerary-test"))
    assert response["route"] == "weather"
    assert calls == [(name, "hourly_weather") for name, _, _ in places]
    assert len(set(clocks)) == 1
    projected = weather_summary_data(response["data"], payload["requested_weather_fields"])["results"]
    for index, (row, (name, clock, zone)) in enumerate(zip(projected, places)):
        assert row["location"]["name"].split(",")[0] == name.split(",")[0]
        assert row["requested_time"]["time"] == clock
        if name == failed:
            assert row["error"]["code"] == "UPSTREAM_ERROR"
            assert "weather" not in row
        else:
            start = datetime.fromisoformat(row["resolved_period"]["start"])
            assert start.date() == (NOW.astimezone(ZoneInfo(zone)) + timedelta(days=1)).date()
            assert start.strftime("%H:%M") == clock
            assert row["weather"]["temperature"] == 20 + index


@pytest.mark.parametrize("invalid", ["single", "too_many", "duplicate", "mixed", "bad_clock"])
def test_invalid_itinerary_contract(invalid):
    payload = decision()
    if invalid == "single":
        payload["weather_queries"] = payload["weather_queries"][:1]
    elif invalid == "too_many":
        payload["weather_queries"] *= 3
    elif invalid == "duplicate":
        payload["weather_queries"][1] = payload["weather_queries"][0]
    elif invalid == "mixed":
        payload["weather_time"] = {"type": "current"}
    else:
        payload["weather_queries"][0]["weather_time"]["time"] = "25:00"
    assert validate_router_decision(json.dumps(payload), "zh-CN").errors


def test_same_city_at_different_times_is_valid():
    payload = decision([
        ("Guangzhou,CN", "08:00", "Asia/Shanghai"), ("Guangzhou,CN", "18:00", "Asia/Shanghai")])
    assert not validate_router_decision(json.dumps(payload), "zh-CN").errors


def commute_decision():
    return {
        "intent": "weather",
        "route": "weather",
        "freshness": "current",
        "data_dependency": "public",
        "answer_language": "zh-CN",
        "requested_weather_fields": [
            "condition", "temperature", "feels_like",
            "precipitation_probability", "wind_speed", "visibility",
        ],
        "weather_queries": [
            {
                "location": {"type": "named", "location": "Beijing,CN"},
                "weather_time": {
                    "type": "day_time_range", "day_offset": 1,
                    "start_time": "07:00", "end_time": "09:00",
                },
            },
            {
                "location": {"type": "named", "location": "Beijing,CN"},
                "weather_time": {
                    "type": "day_time_range", "day_offset": 1,
                    "start_time": "18:00", "end_time": "20:00",
                },
            },
        ],
    }


def test_same_city_time_ranges_reach_hourly_provider_and_preserve_boundaries(monkeypatch):
    payload = commute_decision()
    assert not validate_router_decision(json.dumps(payload), "zh-CN").errors
    zone = ZoneInfo("Asia/Shanghai")
    target = (NOW.astimezone(zone) + timedelta(days=1)).date()
    probabilities = {7: 0.2, 8: 0.4, 9: 0.9, 18: 0.1, 19: 0.3, 20: 0.8}
    rows = []
    for hour, probability in probabilities.items():
        local = datetime.combine(target, datetime.min.time(), zone).replace(hour=hour)
        rows.append({
            "dt": int(local.timestamp()),
            "main": {"temp": 20 + hour / 10, "feels_like": 19 + hour / 10, "humidity": 60},
            "weather": [{"description": "light rain"}],
            "pop": probability,
            "wind": {"speed": hour / 10, "gust": hour / 10 + 1},
            "visibility": 9000,
        })
    calls = []

    async def model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])

    async def provider(client, user_id, query, product, *args):
        calls.append(product)
        return {"city": {"timezone": 28800, "coord": {"lat": 39.9042, "lon": 116.4074}}, "list": rows}

    async def fetch(*args, **kwargs):
        return await weather.get_weather(*args, **{**kwargs, "now": NOW})

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(model))
    monkeypatch.setattr(weather, "_city_candidates", lambda name: [{
        "name": "Beijing", "country": "CN", "state": "", "state_code": "",
        "latitude": 39.9042, "longitude": 116.4074, "iana_timezone": "Asia/Shanghai",
    }])
    monkeypatch.setattr(weather, "_query_weather_provider", provider)
    monkeypatch.setattr(tw_executor, "get_weather", fetch)

    response = asyncio.run(pipeline.run(COMMUTE_QUERY, response_mode="raw", user_id="commute-test"))
    assert calls == ["hourly_weather", "hourly_weather"]
    projected = weather_summary_data(response["data"], payload["requested_weather_fields"])["results"]
    assert [row["requested_time"] for row in projected] == [
        item["weather_time"] for item in payload["weather_queries"]
    ]
    assert [row["weather"]["precipitation_probability_percent"] for row in projected] == [40, 30]
    assert projected[0]["resolved_period"]["start"].endswith("T07:00:00+08:00")
    assert projected[0]["resolved_period"]["end"].endswith("T08:59:59+08:00")
    assert projected[1]["resolved_period"]["start"].endswith("T18:00:00+08:00")
    assert projected[1]["resolved_period"]["end"].endswith("T19:59:59+08:00")


@pytest.mark.parametrize("start,end", [
    ("7:00", "09:00"), ("07:00", "9:00"), ("09:00", "09:00"),
    ("20:00", "18:00"), ("22:00", "02:00"),
])
def test_time_range_contract_rejects_invalid_or_cross_day_windows(start, end):
    payload = commute_decision()
    payload["weather_queries"][0]["weather_time"].update(start_time=start, end_time=end)
    result = validate_router_decision(json.dumps(payload), "zh-CN")
    assert "schema_validation_error" in result.errors
    assert "time_expression_conflict" in result.errors


def test_second_attempt_drops_redundant_top_level_location_for_weather_queries():
    payload = {**commute_decision(), "location": {"type": "named", "location": "Beijing,CN"}}
    assert "field_set_conflict" in validate_router_decision(json.dumps(payload), "zh-CN").errors
    repaired = validate_router_decision(
        json.dumps(payload), "zh-CN", allow_weather_query_extra_fields=True,
    )
    assert not repaired.errors
    assert repaired.corrections == ["ignored:location"]
    assert repaired.decision.location is None


# 改造前：模型把“明天”写成错误的日历日期（Sept 18）时要拦下重写。改造后时段说法由模板按 requested_time 写（tomorrow），
# 不经过模型，不可能写出错误日期。
def test_relative_weather_date_is_written_by_template(monkeypatch):
    data = {
        "results": [
            {
                "location": {"name": "Beijing", "country": "CN"},
                "requested_time": {
                    "type": "day_time_range", "day_offset": 1,
                    "start_time": "07:00", "end_time": "09:00",
                },
                "resolved_period": {
                    "start": "2026-09-17T07:00:00+08:00",
                    "end": "2026-09-17T08:59:59+08:00",
                },
                "weather": {"temperature_min": 21, "temperature_max": 22},
            },
            {
                "location": {"name": "Beijing", "country": "CN"},
                "requested_time": {
                    "type": "day_time_range", "day_offset": 1,
                    "start_time": "18:00", "end_time": "20:00",
                },
                "resolved_period": {
                    "start": "2026-09-17T18:00:00+08:00",
                    "end": "2026-09-17T19:59:59+08:00",
                },
                "weather": {"temperature_min": 27, "temperature_max": 29},
            },
        ]
    }
    async def forbidden(*args, **kwargs):
        pytest.fail("天气模板答案不能调用模型")

    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    monkeypatch.setattr(postprocess, "translate", forbidden)
    result = asyncio.run(finish_answer(
        "commute", 0, COMMUTE_QUERY, "summary", "weather", "third_party_weather",
        data, "en-US", summary_options={"requested_weather_fields": ["temperature"]},
    ))
    assert result["answer"] == ("Beijing tomorrow 07:00–09:00: temperature 21–22°C; "
                                "Beijing tomorrow 18:00–20:00: temperature 27–29°C.")
    assert "Sept" not in result["answer"]
