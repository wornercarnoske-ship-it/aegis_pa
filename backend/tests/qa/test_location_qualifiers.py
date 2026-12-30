"""州限定在路由、供应商坐标和最终回答中保持一致。"""

from aegis_pa.qa.orchestrator import pipeline
from qa.finish_support import _finish as finish_answer
from aegis_pa.qa.capabilities.common import postprocess
from qa.model_fixtures import split_route
import asyncio
import json
import time
from datetime import datetime, timezone

import pytest

from aegis_pa.qa.capabilities.timeweather.templates import render_weather_facts

from aegis_pa.qa.capabilities.timeweather import time_weather as weather



@pytest.mark.parametrize("query,city,code", [
    ("What's the weather in Portland, ME today?", "Portland", "ME"),
    ("Portland, Maine, USA today", "Portland", "ME"),
    ("Maine's Portland today", "Portland", "ME"),
    ("Portland in Oregon today", "Portland", "OR"),
    ("Springfield, Massachusetts today", "Springfield", "MA"),
    ("Richmond, California, US today", "Richmond", "CA"),
    ("Portland, ME and Boston, MA today", "Portland", "ME"),
    ("Portland, ME and Boston, MA today", "Boston", "MA"),
])
def test_explicit_state_survives_city_country_normalization(query, city, code):
    location = weather.preserve_location_state(f"{city},US", query)
    assert location == f"{city},{code},US"
    candidates = weather._city_candidates(location)
    assert len(candidates) == 1 and candidates[0]["state_code"] == code


@pytest.mark.parametrize("query", ["Tell me the weather in Portland", "Portland or Boston today",
                                         "Portland today; I will visit Maine later"])
def test_unrelated_words_do_not_supply_a_state(query):
    assert weather.preserve_location_state("Portland,US", query) == "Portland,US"


@pytest.mark.parametrize("location,query", [
    ("Richmond,BC,CA", "Richmond, BC, Canada today"),
    ("Perth,AU", "Perth, WA, Australia today"),
    ("Portland,OR,US", "俄勒冈州波特兰今天的天气"),
])
def test_current_destination_is_not_replaced_by_old_us_state(location, query):
    history = [{"question": "Portland, Maine and Richmond, California today", "answer": "OK"}]
    assert weather.preserve_location_state(location, query, history) == location


@pytest.mark.parametrize("location", ["Richmond,BC,CA", "Richmond,British Columbia,CA"])
def test_canadian_province_qualifier_matches_geonames_admin_code(location):
    candidates = weather._city_candidates(location)
    assert len(candidates) == 1
    assert candidates[0]["country"] == "CA"
    assert candidates[0]["state"] == "British Columbia"
    assert candidates[0]["state_code"] == "02"


@pytest.mark.parametrize("query,history,code", [
    ("What's the weather in Portland, ME now?", [], "ME"),
    ("How about the weather there now?", [{"question": "I'm going to Portland, Maine.", "answer": "OK"}], "ME"),
    ("Portland, OR now?", [{"question": "I'm going to Portland, Maine.", "answer": "OK"}], "OR"),
])
def test_router_dropped_state_cannot_send_other_city_coordinates(monkeypatch, query, history, code):
    async def pick(*args):
        return json.dumps({"intent": "weather", "route": "weather", "freshness": "current",
                           "data_dependency": "public", "location": {"type": "named", "location": "Portland,US"},
                           "weather_time": {"type": "current"}, "requested_weather_fields": ["temperature"],
                           "answer_language": "en-US"})

    calls = []
    async def provider(client, user_id, query, product, language, request_id, latitude, longitude):
        calls.append((query, latitude, longitude))
        return {"dt": int(datetime.now(timezone.utc).timestamp()), "timezone": -14400,
                "coord": {"lat": latitude, "lon": longitude}, "main": {"temp": 25},
                "weather": [{"description": "clear sky"}]}

    monkeypatch.setattr(pipeline, "_pick_route", split_route(pick))
    monkeypatch.setattr(weather, "_query_weather_provider", provider)
    result = asyncio.run(pipeline.run(query, response_mode="raw", out_language="en-US",
                                       history=history, user_id="123"))
    expected = weather._city_candidates(f"Portland,{code},US")[0]
    assert calls == [("", expected["latitude"], expected["longitude"])]
    assert result["data"]["location"]["state_code"] == code


def test_time_router_also_retains_explicit_state(monkeypatch):
    async def pick(*args):
        return json.dumps({"intent": "time", "route": "time", "freshness": "current",
                           "data_dependency": "public", "operation": "current_time",
                           "target_location": {"type": "named", "location": "Portland,US", "display_name": "Portland"},
                           "requested_fields": ["time"], "answer_language": "en-US"})
    monkeypatch.setattr(pipeline, "_pick_route", split_route(pick))
    monkeypatch.setattr(weather, "_now_utc", lambda _: datetime(2026, 10, 10, 12, tzinfo=timezone.utc))
    result = asyncio.run(pipeline.run("What time is it in Portland, ME now?", response_mode="raw", out_language="en-US"))
    assert "error" not in result["data"]
    assert result["data"]["time"] == "08:00"  # Maine is UTC-04; Texas would be 07:00.


def test_unknown_qualified_city_does_not_query_unqualified_name(monkeypatch):
    async def forbidden(*args):
        pytest.fail("must not query Portland after losing the explicit ZZ qualifier")
    monkeypatch.setattr(weather, "_query_weather_provider", forbidden)
    with pytest.raises(weather.TimeWeatherError, match="LOCATION_NOT_FOUND"):
        asyncio.run(weather.get_weather(None, None, "Portland,ZZ,US", {"type": "current"}, "weather",
                                       None, "en-US", user_id="123"))


WEATHER = {"location": {"name": "Portland", "state": "Texas", "country": "US"},
           "weather": {"temperature": 25}}


# 改造前：模型写错州名（问 ME、实际查到 TX）时要拦下重写。改造后答案由模板按真实查询结果写，
# 州名直接取自天气结果，问题里的州名、事先给的草稿都不会进入答案，也不调用翻译压缩。
def test_template_uses_actual_state_not_question_or_draft(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("天气模板答案不能调用模型")
    monkeypatch.setattr(postprocess, "translate", forbidden)
    result = asyncio.run(finish_answer("location", time.perf_counter(), "Portland, ME weather?", "summary",
                         "weather", "third_party_weather", WEATHER, "en-US",
                         ready_answer="Portland, ME: Clear, 25°C.",
                         summary_options={"requested_weather_fields": ["temperature"]}))
    assert result["answer"] == "Portland, Texas: temperature 25°C."
    assert "ME" not in result["answer"]


def test_state_is_written_per_city():
    # 多个同名城市各自带上自己的真实州名，不会串。
    facts = {"results": [WEATHER, {"location": {"name": "Boston", "state": "Massachusetts", "country": "US"},
                                   "weather": {"temperature": 18}}]}
    answer = render_weather_facts(facts, {"requested_weather_fields": ["temperature"]}, "en-US")
    assert answer == "Portland, Texas: temperature 25°C; Boston, Massachusetts: temperature 18°C."
