from __future__ import annotations

import logging
from qa.model_fixtures import split_summary

from aegis_pa.qa.orchestrator import pipeline

from aegis_pa.qa.config import settings
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelContentError
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.capabilities.timeweather import executor as tw_executor
from aegis_pa.qa.capabilities.websearch.native import executor as ws_executor
from aegis_pa.qa.capabilities.timeweather import templates as tw_templates
from aegis_pa.qa.orchestrator import router as route_model
from qa.model_fixtures import split_completion

import asyncio
import json
from datetime import datetime, timedelta, timezone
from functools import wraps
from types import SimpleNamespace

import httpx
import pytest

@pytest.fixture(autouse=True)
def _final_answer_model(monkeypatch):
    """本文件验证事实计算；模拟最终模型原样返回，避免调用真实模型。"""


    async def final_answer(text, target_language, model_context=None, **kwargs):
        return text

    monkeypatch.setattr(postprocess, "translate", final_answer)

from aegis_pa.qa.capabilities.timeweather import time_render as time_summary, weather_render as weather_summary
from aegis_pa.qa.capabilities.timeweather import time_weather as time_weather_module
from aegis_pa.qa.capabilities.timeweather.time_weather import (
    TimeWeatherError,
    _execute_time,
    get_time,
    get_weather,
    parse_fixed_offset,
)


NOW = datetime(2026, 9, 3, tzinfo=timezone.utc)


def _async_test(func):
    @wraps(func)
    def run(*args, **kwargs):
        return asyncio.run(func(*args, **kwargs))

    return run


@pytest.fixture(autouse=True)
def _weather_settings(monkeypatch):
    monkeypatch.setattr(
        settings,
        "THIRD_PARTY_WEATHER_URL",
        "http://weather-provider.test/v1/weather/query",
    )


async def get_weather(*args, **kwargs):
    kwargs.setdefault("user_id", "test-user")
    return await time_weather_module.get_weather(*args, **kwargs)


def _epoch(value: datetime) -> int:
    return int(value.timestamp())


def _weather_row(value: datetime, description: str = "clear sky") -> dict:
    return {
        "dt": _epoch(value),
        "main": {
            "temp": 25,
            "feels_like": 26,
            "temp_min": 24,
            "temp_max": 27,
            "humidity": 60,
            "pressure": 1012,
        },
        "weather": [{"description": description}],
        "pop": 0.2,
        "wind": {"speed": 3.5, "deg": 90},
        "visibility": 10000,
        "clouds": {"all": 10},
    }


def _daily_row(value: datetime) -> dict:
    return {
        "dt": _epoch(value),
        "temp": {"min": 20, "max": 30},
        "feels_like": {"day": 29, "night": 22},
        "weather": [{"description": "light rain"}],
        "humidity": 70,
        "pressure": 1010,
        "speed": 4,
        "gust": 6,
        "clouds": 80,
        "pop": 0.7,
        "rain": 2.5,
    }


def _air_row(value: datetime, aqi: int = 2) -> dict:
    return {
        "dt": _epoch(value),
        "main": {"aqi": aqi},
        "components": {"pm2_5": 12.5, "pm10": 20.0},
    }


def _client(routes: dict[str, object], calls: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/weather/query":
            product = json.loads(request.content)["product"]
            path = {
                "current_weather": "/data/2.5/weather",
                "hourly_weather": "/data/2.5/forecast/hourly",
                "daily_weather": "/data/2.5/forecast/daily",
                "current_air_quality": "/data/2.5/air_pollution",
                "hourly_air_quality": "/data/2.5/air_pollution/forecast",
            }[product]
        calls.append(path)
        value = routes[path]
        if isinstance(value, int):
            return httpx.Response(value, json={"message": "must stay private"})
        return httpx.Response(200, json=value)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_fixed_offset只接受合法固定偏移():
    assert parse_fixed_offset("UTC+05:30").utcoffset(None) == timedelta(hours=5, minutes=30)
    for value in ("UTC+08", "Asia/Shanghai", "UTC+14:01"):
        with pytest.raises(TimeWeatherError, match="INVALID_ARGUMENT"):
            parse_fixed_offset(value)


@pytest.mark.parametrize("multiple_days", [False, True])
@_async_test
async def test_天气时间范围错误日志保留完整原问题(monkeypatch, caplog, multiple_days):
    from zoneinfo import ZoneInfo

    now = datetime(2026, 9, 20, 7, 34, tzinfo=timezone.utc)
    question = '我出门跑步时会不会下雨？\n他说："London"\r\n' + '完整原文' * 800
    request_id = "weather-error-original-question"
    monkeypatch.setattr(time_weather_module, "_timezone_from_coordinates", lambda _: ZoneInfo("Asia/Shanghai"))
    caplog.set_level("INFO", logger=time_weather_module.logger.name)
    calls = []

    def provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert "original_question" not in payload
        assert question not in request.content.decode()
        return httpx.Response(200, json={
            "city": {"timezone": 28800, "name": "Shanghai", "country": "CN",
                     "coord": {"lat": 31.23, "lon": 121.47}},
            "list": [_weather_row(now + timedelta(hours=i)) for i in range(48)],
        })

    expression = {"type": "day_period", "day_offset": 0, "period": "morning"}
    if multiple_days:
        expression.update(type="day_range", day_count=2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        args = (None, None, None, expression, "weather", None, "zh-CN")
        options = dict(client=client, now=now, request_id=request_id, original_question=question)
        if multiple_days:
            result = await get_weather(*args, **options)
            assert result["results"][0]["error"]["code"] == "HISTORICAL_WEATHER_UNAVAILABLE"
        else:
            with pytest.raises(TimeWeatherError, match="HISTORICAL_WEATHER_UNAVAILABLE"):
                await get_weather(*args, **options)
    records = [r for r in caplog.records if "stage=time_range" in r.getMessage()]
    assert len(records) == 1
    message = records[0].getMessage()
    assert f"问题长度={len(question)}" in message
    assert question not in caplog.text
    assert "\n" not in message and "\r" not in message
    assert f"request_id={request_id}" in message
    assert records[0].levelno == logging.WARNING
    assert records[0].exc_info is None
    assert "code=HISTORICAL_WEATHER_UNAVAILABLE" in message
    assert "2026-09-20T06:00:00+08:00" in message
    assert len(calls) == 1


@pytest.mark.parametrize("rows,code,level", [
    ([], "CAPABILITY_UNAVAILABLE", logging.WARNING),
    (None, "UPSTREAM_ERROR", logging.ERROR),
])
@_async_test
async def test_逐日预报缺日期和响应结构异常分别定级(monkeypatch, caplog, rows, code, level):
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(time_weather_module, "_timezone_from_coordinates", lambda _: ZoneInfo("Asia/Shanghai"))
    caplog.set_level("INFO", logger=time_weather_module.logger.name)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={
        "city": {"timezone": 28800, "name": "Shanghai", "country": "CN",
                 "coord": {"lat": 31.23, "lon": 121.47}},
        "list": rows,
    }))
    now = datetime(2026, 9, 20, 7, 34, tzinfo=timezone.utc)
    expression = {"type": "day_period", "day_offset": 1, "period": "all_day"}
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(TimeWeatherError, match=code):
            await get_weather(None, None, None, expression, "weather", None, "zh-CN", client=client, now=now)

    record, = [r for r in caplog.records if "stage=daily_weather" in r.getMessage()]
    assert record.levelno == level
    assert (record.exc_info is not None) == (level == logging.ERROR)


@_async_test
async def test_current天气使用设备坐标且只调用Current():
    calls = []
    current = {
        **_weather_row(NOW),
        "timezone": 28800,
        "name": "Shanghai",
        "coord": {"lat": 31.2304, "lon": 121.4737},
        "sys": {"country": "CN"},
    }
    client = _client({"/data/2.5/weather": current}, calls)

    result = await get_weather(
        121.4737,
        31.2304,
        None,
        {"type": "current"},
        "weather",
        "UTC+08:00",
        "zh-CN",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == ["/data/2.5/weather"]
    assert result["timezone"] == "UTC+08:00"
    assert result["weather"]["temperature"] == 25
    assert result["source"]["products"] == ["current_weather"]


@_async_test
async def test_current可选最高最低温缺失时使用当前温度():
    calls = []
    current = {
        **_weather_row(NOW),
        "timezone": 28800,
        "name": "Shanghai",
        "coord": {"lat": 31.2304, "lon": 121.4737},
        "sys": {"country": "CN"},
    }
    current["main"].pop("temp_min")
    current["main"].pop("temp_max")
    client = _client({"/data/2.5/weather": current}, calls)

    result = await get_weather(
        121.4737,
        31.2304,
        None,
        {"type": "current"},
        "weather",
        "UTC+08:00",
        "zh-CN",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert result["weather"]["temperature_min"] == 25
    assert result["weather"]["temperature_max"] == 25


@_async_test
async def test_第三方请求只传用户地名产品和统一英文事实语种():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        captured["request_id"] = request.headers.get("X-Request-Id")
        return httpx.Response(
            200,
            json={
                **_weather_row(NOW),
                "timezone": 28800,
                "name": "Shanghai",
                "coord": {"lat": 31.2304, "lon": 121.4737},
                "sys": {"country": "CN"},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await get_weather(
        121.4737,
        31.2304,
        None,
        {"type": "current"},
        "weather",
        "UTC+08:00",
        "fr-FR",
        client=client,
        now=NOW,
        request_id="trace-001",
    )
    await client.aclose()

    assert captured == {
        "userId": "test-user",
        "product": "current_weather",
        "parameters": {"query": "", "latitude": 31.2304, "longitude": 121.4737, "language": "en-US"},
        "request_id": "trace-001",
    }


@_async_test
async def test_第三方天气不接受默认用户():
    calls = []
    client = _client({}, calls)
    with pytest.raises(TimeWeatherError, match="INVALID_ARGUMENT"):
        await get_weather(
            None,
            None,
            "北京",
            {"type": "current"},
            "weather",
            "UTC+08:00",
            "zh-CN",
            user_id="",
            client=client,
            now=NOW,
        )
    await client.aclose()
    assert calls == []


@_async_test
async def test_named三小时后使用城市表和目标小时预报():
    calls = []
    routes = {
        "/data/2.5/forecast/hourly": {
            "city": {"name": "Las Vegas", "country": "US", "timezone": -25200, "coord": {"lat": 36.17, "lon": -115.14}},
            "list": [_weather_row(NOW + timedelta(hours=hour)) for hour in (2, 3, 4)],
        },
    }
    client = _client(routes, calls)

    result = await get_weather(
        None,
        None,
        "Las Vegas,US",
        {"type": "hour_offset", "offset": 3},
        "weather",
        "UTC+08:00",
        "en-US",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == ["/data/2.5/forecast/hourly"]
    assert result["timezone"] == "UTC-07:00"
    assert result["weather"]["temperature_min"] == 24
    assert result["weather"]["temperature"] == 25
    assert result["source"]["products"] == ["hourly_weather"]


@_async_test
async def test_明天整日使用Daily16天并打印采用结果(caplog):
    assert time_weather_module.logger.name == "aegis_pa.qa.service.time_weather"
    caplog.set_level("INFO", logger=time_weather_module.logger.name)
    calls = []
    target = datetime(2026, 9, 4, 4, tzinfo=timezone.utc)
    routes = {
        "/data/2.5/forecast/daily": {
            "city": {"name": "Shanghai", "country": "CN", "timezone": 28800, "coord": {"lat": 31.23, "lon": 121.47}},
            "list": [_daily_row(target)],
        }
    }
    client = _client(routes, calls)

    result = await get_weather(
        121.47,
        31.23,
        None,
        {"type": "day_period", "day_offset": 1, "period": "all_day"},
        "weather",
        "UTC+08:00",
        "en-US",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == ["/data/2.5/forecast/daily"]
    assert result["weather"]["temperature_min"] == 20
    assert result["resolved_period"]["start"].startswith("2026-09-04T00:00:00+08:00")
    weather_logs = [
        record.getMessage()
        for record in caplog.records
        if "天气查询" in record.getMessage()
    ]
    assert len(weather_logs) == 1
    assert "产品=daily_16d" in weather_logs[0]
    assert "'temperature_min': 20.0" not in weather_logs[0]
    assert "'list':" not in weather_logs[0]
    assert "test-key" not in caplog.text


@_async_test
async def test_今晚聚合当地18点到24点的Hourly记录():
    calls = []
    rows = []
    for hour, temperature, pop in ((10, 20, 0.1), (12, 24, 0.7), (15, 30, 0.2)):
        row = _weather_row(NOW + timedelta(hours=hour))
        row["main"].update(
            temp=temperature,
            temp_min=temperature,
            temp_max=temperature,
            feels_like=temperature,
        )
        row["pop"] = pop
        rows.append(row)
    client = _client(
        {
            "/data/2.5/forecast/hourly": {
                "city": {
                    "name": "Shanghai",
                    "country": "CN",
                    "timezone": 28800,
                    "coord": {"lat": 31.23, "lon": 121.47},
                },
                "list": rows,
            }
        },
        calls,
    )

    result = await get_weather(
        121.47,
        31.23,
        None,
        {"type": "day_period", "day_offset": 0, "period": "night"},
        "weather",
        "UTC+08:00",
        "zh-CN",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == ["/data/2.5/forecast/hourly"]
    assert result["resolved_period"] == {
        "start": "2026-09-03T18:00:00+08:00",
        "end": "2026-09-03T23:59:59+08:00",
    }
    assert result["weather"]["temperature_min"] == 20
    assert result["weather"]["temperature_max"] == 30
    assert result["weather"]["precipitation_probability"] == 0.7


@pytest.mark.parametrize("coordinates, location", [((None, None), "Beijing,CN"), ((116.40, 39.90), None)])
@pytest.mark.parametrize(
    "now, week_offset, expected_start, expected_count",
    [
        (datetime(2026, 11, 27, 6, tzinfo=timezone.utc), 0, "2026-11-27", 3),
        (datetime(2026, 11, 27, 6, tzinfo=timezone.utc), 1, "2026-11-30", 7),
        # UTC 仍是周日，北京已经进入下一周。
        (datetime(2026, 11, 29, 17, tzinfo=timezone.utc), 0, "2026-11-30", 7),
        (datetime(2026, 12, 27, 6, tzinfo=timezone.utc), 0, "2026-12-27", 1),
        (datetime(2026, 12, 27, 6, tzinfo=timezone.utc), 1, "2026-12-28", 7),
    ],
)
@_async_test
async def test_calendar_week_uses_target_city_date(coordinates, location, now, week_offset, expected_start, expected_count):
    calls = []
    client = _client(
        {
            "/data/2.5/forecast/daily": {
                "city": {
                    "name": "Beijing",
                    "country": "CN",
                    "timezone": 28800,
                    "coord": {"lat": 39.90, "lon": 116.40},
                },
                "list": [_daily_row(now + timedelta(days=day)) for day in range(16)],
            }
        },
        calls,
    )
    async with client:
        result = await get_weather(
            *coordinates, location,
            {"type": "calendar_week", "week_offset": week_offset, "period": "all_day"},
            "weather", "UTC-08:00", "zh-CN", client=client, now=now,
            requested_fields=["temperature"],
        )
    first = datetime.fromisoformat(expected_start)
    assert [item["resolved_period"]["start"][:10] for item in result["results"]] == [
        (first + timedelta(days=day)).date().isoformat() for day in range(expected_count)
    ]
    assert calls == ["/data/2.5/forecast/daily"]


@_async_test
async def test_下周一整日使用Daily并命中当地日期():
    calls = []
    target = datetime(2026, 9, 7, 4, tzinfo=timezone.utc)
    client = _client(
        {
            "/data/2.5/forecast/daily": {
                "city": {
                    "name": "Shanghai",
                    "country": "CN",
                    "timezone": 28800,
                    "coord": {"lat": 31.23, "lon": 121.47},
                },
                "list": [_daily_row(target)],
            }
        },
        calls,
    )

    result = await get_weather(
        121.47,
        31.23,
        None,
        {
            "type": "weekday_period",
            "weekday": 1,
            "week_offset": 1,
            "period": "all_day",
        },
        "weather",
        "UTC+08:00",
        "zh-CN",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == ["/data/2.5/forecast/daily"]
    assert result["resolved_period"]["start"] == "2026-09-07T00:00:00+08:00"
    assert result["source"]["products"] == ["daily_weather"]


@_async_test
async def test_当前空气质量只调用AirPollution():
    calls = []
    client = _client({"/data/2.5/air_pollution": {"list": [_air_row(NOW)]}}, calls)

    result = await get_weather(
        121.47,
        31.23,
        None,
        {"type": "current"},
        "air_quality",
        "UTC+08:00",
        "zh-CN",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == ["/data/2.5/air_pollution"]
    assert result["air_quality"]["aqi"] == 2
    assert result["source"]["products"] == ["current_air_quality"]
    assert result["timezone"] == "UTC+08:00"


@_async_test
async def test_北京当前空气质量先取时区再调用AQI并打印结果(caplog):
    caplog.set_level("INFO", logger=time_weather_module.logger.name)
    calls = []
    client = _client(
        {
            "/data/2.5/weather": {
                **_weather_row(NOW),
                "timezone": 28800,
                "name": "Beijing",
                "coord": {"lat": 39.9057136, "lon": 116.3912972},
                "sys": {"country": "CN"},
            },
            "/data/2.5/air_pollution": {"list": [_air_row(NOW)]},
        },
        calls,
    )

    result = await get_weather(
        None,
        None,
        "北京",
        {"type": "current"},
        "air_quality",
        "UTC+08:00",
        "zh-CN",
        client=client,
        now=NOW,
    )
    await client.aclose()

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("空气质量查询")
    ]
    assert calls == ["/data/2.5/weather", "/data/2.5/air_pollution"]
    assert result["air_quality"]["aqi"] == 2
    assert [message.split(" | ", 1)[0] for message in messages] == [
        "空气质量查询",
    ]
    assert "产品=air_pollution_current" in messages[0]
    assert "'aqi': 2" not in messages[0]
    assert "'list':" not in messages[0]
    assert "test-key" not in caplog.text


@_async_test
async def test_named当前空气质量使用第三方天气时区():
    calls = []
    client = _client(
        {
            "/data/2.5/weather": {
                **_weather_row(NOW),
                "timezone": -25200,
                "name": "Las Vegas",
                "coord": {"lat": 36.17, "lon": -115.14},
                "sys": {"country": "US"},
            },
            "/data/2.5/air_pollution": {"list": [_air_row(NOW)]},
        },
        calls,
    )

    result = await get_weather(
        None,
        None,
        "Las Vegas,US",
        {"type": "current"},
        "air_quality",
        "UTC+08:00",
        "en-US",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == ["/data/2.5/weather", "/data/2.5/air_pollution"]
    assert result["timezone"] == "UTC-07:00"
    assert result["resolved_period"]["start"].endswith("-07:00")


@_async_test
async def test_named未来空气质量先取时区再调用Forecast():
    calls = []
    current = {
        **_weather_row(NOW),
        "timezone": -25200,
        "name": "Las Vegas",
        "coord": {"lat": 36.17, "lon": -115.14},
        "sys": {"country": "US"},
    }
    future = NOW + timedelta(hours=2)
    routes = {
        "/data/2.5/weather": current,
        "/data/2.5/air_pollution/forecast": {"list": [_air_row(future, 3)]},
    }
    client = _client(routes, calls)

    result = await get_weather(
        None,
        None,
        "Las Vegas,US",
        {"type": "day_period", "day_offset": 0, "period": "all_day"},
        "air_quality",
        "UTC+08:00",
        "en-US",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == ["/data/2.5/weather", "/data/2.5/air_pollution/forecast"]
    assert result["timezone"] == "UTC-07:00"
    assert result["air_quality"]["aqi"] == 3


@_async_test
async def test_当前天气和空气质量各调用一次并合并():
    calls = []
    current = {
        **_weather_row(NOW),
        "timezone": 28800,
        "name": "Shanghai",
        "coord": {"lat": 31.23, "lon": 121.47},
        "sys": {"country": "CN"},
    }
    client = _client(
        {
            "/data/2.5/weather": current,
            "/data/2.5/air_pollution": {"list": [_air_row(NOW)]},
        },
        calls,
    )

    result = await get_weather(
        121.47,
        31.23,
        None,
        {"type": "current"},
        "weather_and_air_quality",
        "UTC+08:00",
        "zh-CN",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == ["/data/2.5/weather", "/data/2.5/air_pollution"]
    assert set(result) >= {"weather", "air_quality"}
    assert result["source"]["products"] == ["current_weather", "current_air_quality"]


@_async_test
async def test_named当前天气和空气质量各调用一次():
    calls = []
    current = {
        **_weather_row(NOW),
        "timezone": -25200,
        "name": "Las Vegas",
        "coord": {"lat": 36.17, "lon": -115.14},
        "sys": {"country": "US"},
    }
    client = _client(
        {
            "/data/2.5/weather": current,
            "/data/2.5/air_pollution": {"list": [_air_row(NOW)]},
        },
        calls,
    )

    result = await get_weather(
        None,
        None,
        "Las Vegas,US",
        {"type": "current"},
        "weather_and_air_quality",
        "UTC+08:00",
        "en-US",
        client=client,
        now=NOW,
    )
    await client.aclose()

    assert calls == [
        "/data/2.5/weather",
        "/data/2.5/air_pollution",
    ]
    assert set(result) >= {"weather", "air_quality"}


@_async_test
async def test_过去和超范围在HTTP前失败():
    for expression, code in (
        ({"type": "day_period", "day_offset": -1, "period": "all_day"}, "HISTORICAL_WEATHER_UNAVAILABLE"),
        ({"type": "day_period", "day_offset": 16, "period": "all_day"}, "TIME_OUT_OF_RANGE"),
        ({"type": "hour_offset", "offset": 97}, "CAPABILITY_UNAVAILABLE"),
        ({"type": "minute_offset", "offset": 5761}, "CAPABILITY_UNAVAILABLE"),
    ):
        calls = []
        client = _client({}, calls)
        with pytest.raises(TimeWeatherError, match=code):
            await get_weather(121.47, 31.23, None, expression, "weather", "UTC+08:00", "zh-CN", client=client, now=NOW)
        await client.aclose()
        assert calls == []

    calls = []
    client = _client({}, calls)
    with pytest.raises(TimeWeatherError, match="CAPABILITY_UNAVAILABLE"):
        await get_weather(
            None,
            None,
            "Las Vegas",
            {"type": "day_period", "day_offset": 5, "period": "all_day"},
            "air_quality",
            "UTC+08:00",
            "en-US",
            client=client,
            now=NOW,
        )
    await client.aclose()
    assert calls == []

    calls = []
    client = _client({}, calls)
    with pytest.raises(TimeWeatherError, match="HISTORICAL_WEATHER_UNAVAILABLE"):
        await get_weather(
            None,
            None,
            "Las Vegas",
            {"type": "absolute", "datetime": "2026-09-02T12:00:00+08:00"},
            "weather",
            "UTC+08:00",
            "en-US",
            client=client,
            now=NOW,
        )
    await client.aclose()
    assert calls == []


@_async_test
async def test_非法时间结构在HTTP前失败():
    calls = []
    client = _client({}, calls)
    with pytest.raises(TimeWeatherError, match="INVALID_ARGUMENT"):
        await get_weather(
            None,
            None,
            "Las Vegas",
            {"type": "local_date", "date": "2026-02-30", "period": "all_day"},
            "weather",
            "UTC+08:00",
            "en-US",
            client=client,
            now=NOW,
        )
    await client.aclose()
    assert calls == []


@_async_test
@pytest.mark.parametrize("status,code", [(401, "UNAUTHORIZED"), (403, "FORBIDDEN"), (429, "RATE_LIMITED"), (500, "UPSTREAM_ERROR")])
async def test_供应商状态映射为稳定错误(status, code):
    client = _client({"/data/2.5/weather": status}, [])
    with pytest.raises(TimeWeatherError, match=code):
        await get_weather(121.47, 31.23, None, {"type": "current"}, "weather", "UTC+08:00", "zh-CN", client=client, now=NOW)
    await client.aclose()


@_async_test
async def test_供应商超时和缺必要字段不泄漏原始错误():
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("secret-url", request=request)

    timeout_client = httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler))
    with pytest.raises(TimeWeatherError) as timeout_error:
        await get_weather(121.47, 31.23, None, {"type": "current"}, "weather", "UTC+08:00", "zh-CN", client=timeout_client, now=NOW)
    await timeout_client.aclose()
    assert timeout_error.value.code == "UPSTREAM_TIMEOUT"
    assert str(timeout_error.value) == "UPSTREAM_TIMEOUT"

    broken_client = _client({"/data/2.5/weather": {"timezone": 28800}}, [])
    with pytest.raises(TimeWeatherError) as broken_error:
        await get_weather(121.47, 31.23, None, {"type": "current"}, "weather", "UTC+08:00", "zh-CN", client=broken_client, now=NOW)
    await broken_client.aclose()
    assert broken_error.value.code == "UPSTREAM_ERROR"
    assert "test-key" not in str(broken_error.value)

    def invalid_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json", request=request)

    invalid_json_client = httpx.AsyncClient(
        transport=httpx.MockTransport(invalid_json_handler)
    )
    with pytest.raises(TimeWeatherError) as invalid_json_error:
        await get_weather(
            121.47,
            31.23,
            None,
            {"type": "current"},
            "weather",
            "UTC+08:00",
            "zh-CN",
            client=invalid_json_client,
            now=NOW,
        )
    await invalid_json_client.aclose()
    assert invalid_json_error.value.code == "UPSTREAM_ERROR"


@_async_test
async def test_地名无结果返回LOCATION_NOT_FOUND():
    calls = []
    client = _client({}, calls)

    with pytest.raises(TimeWeatherError, match="LOCATION_NOT_FOUND"):
        await get_time("Not A Real Place", "en-US", client=client, now=NOW)
    await client.aclose()

    assert calls == []


@_async_test
async def test_同名城市拒绝盲选且州名可消歧():
    calls = []
    async with _client({}, calls) as client:
        with pytest.raises(TimeWeatherError, match="LOCATION_AMBIGUOUS") as error:
            await get_time("Portland", "en-US", client=client, now=NOW)
        result = await get_time("Portland,Oregon,US", "en-US", client=client, now=NOW)
    assert calls == []
    assert {row["state"] for row in error.value.details["candidates"]} == {
        "Maine", "Oregon", "Texas",
    }
    assert all(
        "latitude" not in row and "longitude" not in row
        for row in error.value.details["candidates"]
    )
    assert result["timezone"] == "America/Los_Angeles"
    assert result["location"] == "Portland, Oregon, US"


@_async_test
async def test_城市表确认北京并忽略供应商同名异地(caplog):
    caplog.set_level("INFO", logger=time_weather_module.logger.name)
    calls = []
    async with _client({}, calls) as client:
        result = await get_time("北京", "zh-CN", client=client, now=NOW)
    assert calls == []
    assert result["timezone"] == "Asia/Shanghai"
    assert result["local_datetime"] == "2026-09-03T08:00:00+08:00"
    assert "城市地点筛选" in caplog.text
    assert "test-key" not in caplog.text


@_async_test
async def test_两边named时间换算无需天气HTTP():
    calls = []
    async with _client({}, calls) as client:
        result = await _execute_time(
            operation="convert_time", source_location={"type": "named", "location": "Shanghai,CN"},
            target_location={"type": "named", "location": "Las Vegas,US"},
            source_time={"type": "day_time", "day_offset": 0, "time": "21:00"},
            requested_fields=["time", "date"], request_timezone="UTC+08:00", language="en-US", client=client, now=NOW,
        )
    assert calls == []
    assert result["local_datetime"] == "2026-09-03T06:00:00-07:00"


@_async_test
async def test_本地固定偏移换算不调用HTTP且跨日正确():
    result = await _execute_time(
        operation="convert_time",
        source_location={"type": "request_timezone"},
        target_location={"type": "fixed_offset", "offset": "UTC-07:00"},
        source_time={"type": "day_time", "day_offset": 0, "time": "21:00"},
        requested_fields=["time", "date"],
        request_timezone="UTC+08:00",
        language="zh-CN",
        now=NOW,
    )

    assert result["local_datetime"] == "2026-09-03T06:00:00-07:00"
    assert result["source"] == ["fixed_offset", "request_timezone"]


@_async_test
async def test_当前日期星期按requested_fields确定性输出():
    result = await _execute_time(
        operation="current_time",
        source_location={"type": "request_timezone"},
        target_location={"type": "request_timezone"},
        source_time={"type": "current"},
        requested_fields=["date", "weekday"],
        request_timezone="UTC+08:00",
        language="zh-CN",
        now=NOW,
    )

    assert result["date"] == "2026-09-03"
    assert result["weekday"] == 4
    assert result["requested_fields"] == ["date", "weekday"]


@_async_test
async def test_当前时间回答不擅自增加日期():
    result = await _execute_time(
        operation="current_time",
        source_location={"type": "request_timezone"},
        target_location={"type": "request_timezone"},
        source_time={"type": "current"},
        requested_fields=["time"],
        request_timezone="UTC+08:00",
        language="zh-CN",
        now=NOW,
    )

    assert result["time"] == "08:00"
    assert "answer" not in result


@_async_test
async def test_三小时后按绝对时长换算并正确跨日():
    result = await _execute_time(
        operation="convert_time",
        source_location={"type": "request_timezone"},
        target_location={"type": "fixed_offset", "offset": "UTC-07:00"},
        source_time={"type": "hour_offset", "offset": 3},
        requested_fields=["time", "date"],
        request_timezone="UTC+08:00",
        language="zh-CN",
        now=NOW,
    )

    assert result["local_datetime"] == "2026-09-02T20:00:00-07:00"


@_async_test
async def test_半小时时区参与时差计算且不调用HTTP():
    result = await _execute_time(
        operation="offset_difference",
        source_location={"type": "fixed_offset", "offset": "UTC+05:30"},
        target_location={"type": "request_timezone"},
        source_time={"type": "current"},
        requested_fields=["utc_offset"],
        request_timezone="UTC+08:00",
        language="zh-CN",
        now=NOW,
    )

    assert result["offset_difference_seconds"] == 9000


@_async_test
async def test_固定偏移只返回无语种事实():
    result = await _execute_time(
        operation="timezone_offset",
        source_location={"type": "request_timezone"},
        target_location={"type": "fixed_offset", "offset": "UTC+05:30"},
        source_time={"type": "current"},
        requested_fields=["utc_offset"],
        request_timezone="UTC+08:00",
        language="fr-FR",
        now=NOW,
    )

    assert result["target_timezone"] == "UTC+05:30"
    assert result["target_iana_timezone"] is None
    assert "answer" not in result


@_async_test
async def test_weather路由失败不降级WebSearch(monkeypatch):
    decision = {
        "intent": "weather",
        "freshness": "current",
        "data_dependency": "public",
        "route": "weather",
        "location": {"type": "request_coordinates"},
        "weather_time": {"type": "current"},
        "requested_weather_fields": ["condition", "temperature", "precipitation"],
        "answer_language": "zh-CN",
    }

    async def route_model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision, ensure_ascii=False)))])

    async def unavailable(*args, **kwargs):
        assert kwargs["original_question"] == "天气怎么样"
        raise TimeWeatherError("RATE_LIMITED")

    async def forbidden_websearch(*args, **kwargs):
        raise AssertionError("weather 失败不能回退 WebSearch")

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    async def broken_summary(*args, **kwargs):
        raise ModelContentError("摘要不可用")

    monkeypatch.setattr(common_summary, "_summarize", split_summary(broken_summary))
    monkeypatch.setattr(tw_executor, "get_weather", unavailable)
    monkeypatch.setattr(ws_executor, "web_search", forbidden_websearch)

    result = await pipeline.run(
        "天气怎么样",
        response_mode="summary",
        longitude=121.47,
        latitude=31.23,
        timezone="UTC+08:00",
    )

    assert result["route"] == "weather"
    assert result["source"] == "time_weather_error"
    assert result["response_mode"] == "summary"
    assert result["answer"] == "第三方天气服务暂不可用，请稍后重试。"
    assert result["data"] is None


@_async_test
async def test_同名地点摘要失败时仍使用真实候选项(monkeypatch):
    decision = {
        "intent": "time",
        "freshness": "current",
        "data_dependency": "public",
        "route": "time",
        "operation": "current_time",
        "target_location": {"type": "named", "location": "Portland", "display_name": "波特兰"},
        "requested_fields": ["time"],
        "answer_language": "zh-CN",
    }

    async def route_model(**kwargs):
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(decision, ensure_ascii=False)
                    )
                )
            ]
        )

    async def broken_summary(*args, **kwargs):
        raise ModelContentError("摘要不可用")

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(common_summary, "_summarize", split_summary(broken_summary))

    result = await pipeline.run(
        "波特兰现在几点？",
        response_mode="summary",
        timezone="UTC+08:00",
    )

    assert result["route"] == "time"
    # 改造后时间错误由模板固定提示直接写出，不调用摘要模型，所以来源保持 time_weather_error。
    assert result["source"] == "time_weather_error"
    assert result["response_mode"] == "summary"
    # 正常 summary 不再回退到带 data 的兜底；改为检查答案里直接列出至少两个真实候选（都带“Portland”），且不泄露坐标。
    assert result["data"] is None
    assert result["answer"].count("Portland") >= 2
    assert "latitude" not in result["answer"]
    assert "longitude" not in json.dumps(result["data"])





@_async_test
async def test_weather路由成功用筛选事实写模板答案(monkeypatch, caplog):
    decision = {
        "intent": "weather",
        "freshness": "current",
        "data_dependency": "public",
        "route": "weather",
        "location": {"type": "request_coordinates"},
        "weather_time": {"type": "current"},
        "answer_language": "zh-CN",
        "requested_weather_fields": ["condition", "temperature", "precipitation"],
    }
    standardized = {
        "location": {"name": "当前位置", "latitude": 31.23, "longitude": 121.47},
        "timezone": "UTC+08:00",
        "weather_data_type": "weather",
        "requested_time": {"type": "current"},
        "resolved_period": {
            "start": "2026-09-03T08:00:00+08:00",
            "end": "2026-09-03T08:00:00+08:00",
        },
        "weather": {"description": "晴", "condition_code": 800, "temperature": 25, "unit": "°C"},
        "source": {"provider": "third_party_weather", "products": ["current_weather"]},
    }
    async def route_model(**kwargs):
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(decision, ensure_ascii=False)
                    )
                )
            ]
        )

    async def fake_weather(*args, **kwargs):
        return standardized

    # 改造后天气答案由模板写出，总结模型不能被调用。
    async def forbidden_summary(*args, **kwargs):
        raise AssertionError("weather 模板答案不能调用总结模型")

    async def forbidden_websearch(*args, **kwargs):
        raise AssertionError("weather 成功不能调用 WebSearch")

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(tw_executor, "get_weather", fake_weather)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden_summary))
    monkeypatch.setattr(ws_executor, "web_search", forbidden_websearch)

    caplog.set_level(logging.INFO)
    result = await pipeline.run(
        "天气怎么样",
        response_mode="summary",
        longitude=121.47,
        latitude=31.23,
        timezone="UTC+08:00",
    )
    raw_result = await pipeline.run(
        "天气怎么样",
        response_mode="raw",
        longitude=121.47,
        latitude=31.23,
        timezone="UTC+08:00",
    )

    assert result["route"] == "weather"
    assert result["source"] == "third_party_weather"
    # 用户所在位置不写地名；只问到的状况、气温写出，降雨没有单独数据时由“晴”说明，不重复。
    assert result["answer"] == "现在晴，气温25℃。"
    # 原来检查“交给总结模型的筛选事实”，现在同样的筛选事实写进“模板输入”日志，用来核对答案数字；不带坐标。
    template_input = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("模板输入 | "))
    # 实际查询时段也记进日志，答案里的日期才能核对。
    assert json.loads(template_input.removeprefix("模板输入 | ")) == {"weather": {
        "requested_time": {"type": "current"},
        "resolved_period": {"start": "2026-09-03T08:00:00+08:00", "end": "2026-09-03T08:00:00+08:00"},
        "weather": {"description": "晴", "condition_code": 800, "temperature": 25, "unit": "°C"},
        "location": {"name": "当前位置"},
    }}
    assert "31.23" not in template_input
    assert raw_result == {
        "response_mode": "raw",
        "out_language": "zh-CN",
        "route": "weather",
        "source": "third_party_weather",
        "answer": None,
        "data": standardized,
    }


@pytest.mark.parametrize(
    ("query", "language", "answer"),
    [
        ("北京现在天气怎么样？", "zh-CN", "北京"),
        ("What's the weather in Beijing now?", "en-US", "Beijing"),
        ("¿Qué tiempo hace ahora en Pekín?", "es-US", "Pekín"),
        ("北京の現在の天気は？", "ja-JP", "北京"),
        ("Quel temps fait-il à Pékin maintenant ?", "fr-FR", "Pékin"),
    ],
)
@_async_test
async def test_天气多语种共用同一执行和模板链路(monkeypatch, query, language, answer):
    # answer 这里是填参写好的目标语种地名；各语种完整句式在 tests/capabilities/test_timeweather_templates.py 逐条锁定。
    decision = {
        "intent": "weather",
        "freshness": "current",
        "data_dependency": "public",
        "route": "weather",
        "location": {"type": "named", "location": "Beijing,CN", "display_name": answer},
        "weather_time": {"type": "current"},
        "requested_weather_fields": ["condition", "temperature"],
        "answer_language": language,
    }
    weather_languages = []
    summary_languages = []

    async def route_model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision, ensure_ascii=False)))])

    async def fake_weather(*args, **kwargs):
        weather_languages.append(args[6])
        return {
            "location": {"name": "Beijing", "country": "CN"},
            "requested_time": {"type": "current"},
            "weather": {"description": "clear sky", "condition_code": 800, "temperature": 25, "unit": "°C"},
        }

    async def fake_summary(*args, **kwargs):
        summary_languages.append(1)
        raise AssertionError("weather 模板答案不能调用总结模型")

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(tw_executor, "get_weather", fake_weather)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(fake_summary))

    result = await pipeline.run(
        query,
        response_mode="summary",
        out_language=language,
        longitude=116.4074,
        latitude=39.9042,
        timezone="UTC+08:00",
    )

    # 天气接口仍统一用英文查询；不调用总结模型；答案用填参给的地名并带上真实气温。
    assert weather_languages == ["en-US"]
    assert summary_languages == []
    assert result["answer"].startswith(answer) and "25" in result["answer"]


def test_天气摘要温度先规范为整数且其他数值不变():
    projected = weather_summary.weather_summary_data({
        "weather": {
            "temperature": 25.8,
            "temperature_min": 15.77,
            "temperature_max": 23.87,
            "feels_like_day": 21.76,
            "humidity": 58.0,
            "wind_speed": 3.03,
            "unit": "°C",
        }
    })

    assert projected["weather"] == {
        "temperature": 26,
        "temperature_min": 16,
        "temperature_max": 24,
        "feels_like_day": 22,
        "humidity": 58.0,
        "wind_speed": 3.03,
        "unit": "°C",
    }

    assert weather_summary.weather_summary_data(
        {"weather": {"temperature": 25.8, "unit": "°C"}},
        ["temperature"],
    ) == {"weather": {"temperature": 26, "unit": "°C"}}


def test_天气摘要只保留语义路由选择的类别并沿用相对时段():
    projected = weather_summary.weather_summary_data(
        {
            "requested_time": {
                "type": "day_time",
                "day_offset": 0,
                "time": "18:00",
            },
            "resolved_period": {
                "start": "2026-09-07T18:00:00+08:00",
                "end": "2026-09-07T18:00:00+08:00",
            },
            "weather": {
                "description": "多云",
                "temperature": 30.8,
                "precipitation_probability": 0.0,
                "humidity": 52.0,
                "unit": "°C",
            },
        },
        ["precipitation"],
    )

    # 相对时段原样保留，同时记下实际查询时段（2026-10-25 起，用于核对答案里的日期）。
    assert projected == {
        "requested_time": {"type": "day_time", "day_offset": 0, "time": "18:00"},
        "resolved_period": {"start": "2026-09-07T18:00:00+08:00", "end": "2026-09-07T18:00:00+08:00"},
        "weather": {"description": "多云", "precipitation_likelihood": "low"},
    }


@pytest.mark.parametrize(
    ("rain", "intensity"),
    [(2, "light"), (6.24, "noticeable"), (24, "heavy"), (26, "very_heavy")],
)
def test_单独询问一小时降水时把雨量转成通用等级(rain, intensity):
    projected = weather_summary.weather_summary_data(
        {
            "weather": {
                "description": "rain",
                "precipitation_probability": 1.0,
                "rain": rain,
                "precipitation_hours": 1,
            },
        },
        ["precipitation"],
    )

    # 原始雨量也带上，日志才能核对模板写的“有没有雨”。
    assert projected["weather"] == {
        "description": "rain",
        "rain": rain,
        "precipitation_likelihood": "near_certain",
        "precipitation_intensity": intensity,
    }


def test_整体天气已有降水状况时不再提供重复降水等级():
    projected = weather_summary.weather_summary_data(
        {
            "weather": {
                "description": "moderate rain",
                "temperature_min": 19,
                "temperature_max": 30,
                "precipitation_probability": 1.0,
                "rain": 6.24,
                "unit": "°C",
            },
        },
        ["condition", "temperature", "precipitation"],
    )

    # 不再重复给降水等级；原始雨量照样记下供核对。
    assert projected["weather"] == {
        "description": "moderate rain",
        "rain": 6.24,
        "temperature_min": 19,
        "temperature_max": 30,
        "unit": "°C",
    }


def test_用户明确询问降水数值时保留小数与时长():
    data = {"weather": {"precipitation_probability": 1.0, "rain": 6.24}}

    assert weather_summary.weather_summary_data(
        data, ["precipitation_probability"]
    ) == {"weather": {"precipitation_probability_percent": 100}}
    assert weather_summary.weather_summary_data(
        data, ["precipitation_amount"]
    ) == {"weather": {"precipitation_amount_mm": 6.24, "precipitation_hours": 24}}


def test_时差摘要提供单一方向关系而不是正负秒数():
    projected = time_summary.time_summary_data({
        "operation": "offset_difference",
        "source_name": "Beijing, CN",
        "target_name": "New York City, New York, US",
        "requested_fields": ["utc_offset"],
        "offset_difference_seconds": -43200,
    })

    assert projected == {
        "operation": "offset_difference",
        "target_name": "New York City, New York, US",
        "ahead_name": "Beijing, CN",
        "behind_name": "New York City, New York, US",
        "difference_hours": 12,
    }


@_async_test
async def test_time路由直接输出计算事实且不调用摘要或WebSearch(monkeypatch):
    decision = {
        "intent": "time",
        "freshness": "current",
        "data_dependency": "none",
        "route": "time",
        "operation": "current_time",
        "target_location": {"type": "request_timezone"},
        "requested_fields": ["time"],
        "answer_language": "zh-CN",
    }
    time_inputs = []

    async def route_model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision, ensure_ascii=False)))])

    async def fake_time(*args, **kwargs):
        time_inputs.append(kwargs)
        return {
            "answer": "当前位置：2026-09-03 08:00（UTC+08:00）。",
            "operation": "current_time",
            "source_location": {"type": "request_timezone"},
            "target_location": {"type": "request_timezone"},
            "source": ["request_timezone"],
            "source_name": "当前位置",
            "target_name": "当前位置",
            "requested_fields": ["time"],
            "time": "08:00",
        }

    summary_inputs = []

    async def fake_summary(query, data, language, model_context, system_prompt):
        summary_inputs.append((query, data, language, system_prompt))
        return "现在是上午8点。"

    async def forbidden_websearch(*args, **kwargs):
        raise AssertionError("time 不能调用 WebSearch")

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(common_summary, "_summarize", split_summary(fake_summary))
    monkeypatch.setattr(tw_executor, "_execute_time", fake_time)
    monkeypatch.setattr(ws_executor, "web_search", forbidden_websearch)

    result = await pipeline.run(
        "现在几点",
        response_mode="summary",
        longitude=121.47,
        latitude=31.23,
        timezone="UTC+08:00",
    )

    assert result["route"] == "time"
    assert result["source"] == "datetime"
    assert result["answer"] == "现在是早上8点。"
    assert time_inputs[0]["source_location"] == {"type": "request_timezone"}
    assert time_inputs[0]["target_location"] == {"type": "request_timezone"}
    assert time_inputs[0]["source_time"] == {"type": "current"}
    assert time_inputs[0]["language"] == "en-US"
    assert summary_inputs == []


@pytest.mark.parametrize(
    ("query", "language", "answer"),
    [
        ("现在几点？", "zh-CN", "现在是早上8点。"),
        ("What time is it now?", "en-US", "It is now 08:00."),
        ("¿Qué hora es ahora?", "es-US", "La hora actual es 08:00."),
        ("今何時ですか？", "ja-JP", "現在は8時です。"),
        ("Quelle heure est-il maintenant ?", "fr-FR", "Il est maintenant 08:00."),
    ],
)
@_async_test
async def test_时间多语种共用确定性输出且不调用摘要(monkeypatch, query, language, answer):
    decision = {
        "intent": "time",
        "freshness": "current",
        "data_dependency": "none",
        "route": "time",
        "operation": "current_time",
        "target_location": {"type": "request_timezone"},
        "requested_fields": ["time"],
        "answer_language": language,
    }
    execution_languages = []
    summary_languages = []

    async def route_model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision, ensure_ascii=False)))])

    async def fake_time(*args, **kwargs):
        execution_languages.append(kwargs["language"])
        return {
            "operation": "current_time",
            "target_name": "Current location",
            "requested_fields": ["time"],
            "time": "08:00",
            "answer": "Current location: 08:00.",
        }

    # 时间答案由模板写出，总结模型不能被调用（被调用就记下来，下面断言为空）。
    async def fake_summary(original_query, data, target_language, *args, **kwargs):
        summary_languages.append(target_language)
        return answer

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(tw_executor, "_execute_time", fake_time)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(fake_summary))

    result = await pipeline.run(
        query,
        response_mode="summary",
        out_language=language,
        longitude=116.4074,
        latitude=39.9042,
        timezone="UTC+08:00",
    )

    assert execution_languages == ["en-US"]
    assert summary_languages == []
    assert result["answer"] == answer


@pytest.mark.parametrize("code", ["HISTORICAL_WEATHER_UNAVAILABLE", "CAPABILITY_UNAVAILABLE", "UV_UNAVAILABLE", "ALERTS_UNAVAILABLE"])
def test_天气能力边界只生成统一内部语义(code):
    message = time_weather_module.error_message(code)
    assert message.isascii()
    assert code not in message


def test_上午十一点十三分时当天指定时段仍按对应预报查询():
    now = datetime(2026, 9, 7, 3, 13, 35, tzinfo=timezone.utc)
    target_tz = parse_fixed_offset("UTC+08:00")
    cases = [
        ({"type": "day_time", "day_offset": 0, "time": "15:00"}, "15:00"),
        ({"type": "day_time", "day_offset": 0, "time": "18:00"}, "18:00"),
        ({"type": "day_period", "day_offset": 0, "period": "afternoon"}, "12:00"),
    ]

    for expression, expected_start in cases:
        start, _ = time_weather_module._check_range(
            expression,
            now,
            target_tz,
            "hourly_4d",
        )
        assert start.strftime("%H:%M") == expected_start


@pytest.mark.parametrize("hour", [15, 18])
def test_晚上十一点查询当天已过时段统一识别为历史天气(hour):
    now = datetime(2026, 9, 7, 15, tzinfo=timezone.utc)
    target_tz = parse_fixed_offset("UTC+08:00")

    with pytest.raises(TimeWeatherError, match="HISTORICAL_WEATHER_UNAVAILABLE"):
        time_weather_module._check_range(
            {"type": "day_time", "day_offset": 0, "time": f"{hour:02d}:00"},
            now,
            target_tz,
            "hourly_4d",
        )

    assert time_weather_module.error_message("HISTORICAL_WEATHER_UNAVAILABLE") == (
        "Historical weather queries aren't supported yet. You can ask about current or future weather."
    )


@_async_test
async def test_缺少飞行时长时使用模型估算并进入确定性计算(monkeypatch):
    estimated = {
        "intent": "time",
        "freshness": "current",
        "data_dependency": "public",
        "route": "time",
        "operation": "arrival_time",
        "source_location": {"type": "named", "location": "Beijing,CN", "display_name": "北京"},
        "target_location": {"type": "named", "location": "Los Angeles,US", "display_name": "洛杉矶"},
        "source_time": {"type": "day_time", "day_offset": 0, "time": "16:00"},
        "duration_source": "model_estimate",
        "duration_minutes": 720,
        "duration_text": None,
        "requested_fields": ["date", "time"],
        "answer_language": "zh-CN",
    }
    calls = []
    time_inputs = []

    async def route_model(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(estimated, ensure_ascii=False)))])

    async def fake_time(*args, **kwargs):
        time_inputs.append(kwargs)
        return {
            "operation": "arrival_time",
            "target_name": "洛杉矶",
            "requested_fields": ["date", "time"],
            "date": "2026-09-07",
            "time": "13:00",
            "crosses_date": False,
            "duration_source": kwargs["duration_source"],
            "duration_minutes": kwargs["duration_minutes"],
        }

    async def fake_summary(query, data, language, model_context, system_prompt):
        assert data == {
            "operation": "arrival_time",
            "target_name": "洛杉矶",
            "final_time": "13:00",
            "final_date": "2026-09-07",
            "estimated_duration_hours": 12,
        }
        return "按大约12小时的飞行时间估算，抵达洛杉矶时当地约为9月7日下午1点。具体时间会因航班而异。"

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(tw_executor, "_execute_time", fake_time)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(fake_summary))

    result = await pipeline.run(
        "我下午4点从北京飞洛杉矶，抵达时当地几点？",
        response_mode="summary",
        longitude=116.4074,
        latitude=39.9042,
        timezone="UTC+08:00",
    )

    assert len(calls) == 1
    assert time_inputs[0]["duration_source"] == "model_estimate"
    assert time_inputs[0]["duration_minutes"] == 720
    assert result["source"] == "datetime"
    assert result["answer"] == "按飞行12小时估算，抵达洛杉矶时，当地是2026年9月7日周一下午1点。"


@_async_test
async def test_明确拒绝定位由Router理解而不由Python关键词分支(monkeypatch):
    decision = {
        "intent": "clarification",
        "freshness": "not_applicable",
        "data_dependency": "public_missing_parameter",
        "route": "model",
        "answer": "没问题，请告诉我你想查询哪个城市或地区的天气。",
        "answer_language": "zh-CN",
        "answer_form": "clarification",
    }
    calls = []

    async def route_model(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision, ensure_ascii=False)))])

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))

    result = await pipeline.run(
        "我不想提供定位，但想查天气。",
        response_mode="summary",
        longitude=116.4074,
        latitude=39.9042,
        timezone="UTC+08:00",
    )

    assert len(calls) == 1
    assert result["source"] == "router_model"
    assert result["answer"] == "没问题，请告诉我你想查询哪个城市或地区的天气。"


@pytest.mark.parametrize(
    ("query", "metric", "code", "expected"),
    [
        ("广州今天中午紫外线强吗？", "uv", "UV_UNAVAILABLE", "紫外线指数查询暂不支持，你可以问我点别的。"),
        ("大阪今天的花粉情况怎么样？", "pollen", "POLLEN_UNAVAILABLE", "花粉情况查询暂不支持，你可以问我点别的。"),
    ],
)
def test_未接入天气产品由结构化类型决定(monkeypatch, query, metric, code, expected):
    decision = {
        "intent": "weather",
        "freshness": "current",
        "data_dependency": "public",
        "route": "weather",
        "location": {"type": "request_coordinates"},
        "weather_time": {"type": "current"},
        "requested_weather_fields": [metric],
        "answer_language": "zh-CN",
    }

    async def route_model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision, ensure_ascii=False)))])

    async def unsupported(*args, **kwargs):
        assert args[4] == metric
        raise TimeWeatherError(code)

    async def summary(original_query, data, language, model_context, system_prompt):
        assert original_query == query
        assert data["error"]["message"] == time_weather_module.error_message(code)
        assert language == "zh-CN"
        return expected

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(tw_executor, "get_weather", unsupported)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(summary))

    result = asyncio.run(
        pipeline.run(
            query,
            response_mode="summary",
            longitude=116.4074,
            latitude=39.9042,
            timezone="UTC+08:00",
        )
    )

    assert result["route"] == "weather"
    assert result["source"] == "time_weather_error"
    assert result["answer"] == expected


def test_时间摘要保留日期事实不受展示字段影响():
    base = {
        "operation": "convert_time",
        "source_name": "Beijing, CN",
        "target_name": "Los Angeles, California, US",
        "source_datetime": "2026-09-03T09:00:00+08:00",
        "local_datetime": "2026-09-02T18:00:00-07:00",
        "date": "2026-09-02",
        "time": "18:00",
        "target_timezone": "UTC-07:00",
        "target_is_dst": True,
        "requested_fields": ["time"],
        "source": ["geonames_iana"],
    }

    same_day = time_summary.time_summary_data({**base, "crosses_date": False})
    cross_day = time_summary.time_summary_data({**base, "crosses_date": True})

    assert same_day == {
        "operation": "convert_time", "target_name": "Los Angeles, California, US", "final_time": "18:00",
        "final_date": "2026-09-02",
    }
    assert cross_day == {**same_day, "final_date": "2026-09-02"}


@_async_test
async def test_复杂时间换算合同完整传给执行层(monkeypatch):
    decision = {
        "intent": "time",
        "freshness": "current",
        "data_dependency": "public",
        "route": "time",
        "operation": "convert_time",
        "source_location": {"type": "request_timezone"},
        "target_location": {"type": "named", "location": "纽约", "display_name": "纽约"},
        "source_time": {"type": "day_time", "day_offset": 1, "time": "21:00"},
        "requested_fields": ["date", "time"],
        "answer_language": "zh-CN",
    }
    time_inputs = []

    async def route_model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision, ensure_ascii=False)))])

    async def fake_time(*args, **kwargs):
        time_inputs.append(kwargs)
        return {"answer": "纽约：2026-09-04 09:00。", "time": "09:00"}

    async def forbidden_websearch(*args, **kwargs):
        raise AssertionError("time 不能调用 WebSearch")

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(tw_executor, "_execute_time", fake_time)
    monkeypatch.setattr(ws_executor, "web_search", forbidden_websearch)

    result = await pipeline.run(
        "明天下午9点，对应纽约的时间是几点",
        response_mode="summary",
        longitude=121.47,
        latitude=31.23,
        timezone="UTC+08:00",
    )

    assert result["route"] == "time"
    assert time_inputs[0]["source_location"] == {"type": "request_timezone"}
    assert time_inputs[0]["target_location"] == {"type": "named", "location": "纽约", "display_name": "纽约"}
    assert time_inputs[0]["source_time"] == {
        "type": "day_time",
        "day_offset": 1,
        "time": "21:00",
    }

# Seven-attribute regression: check actual provider selection as well as projected facts.
SEVEN_FIELDS = ["temperature", "feels_like", "precipitation", "humidity", "wind_speed", "wind_direction", "visibility"]


@pytest.mark.parametrize("field", SEVEN_FIELDS)
@pytest.mark.parametrize("period", ["current", "morning", "all_day"])
@_async_test
async def test_七类属性在实时小时与全天查询中保留(monkeypatch, field, period):
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Asia/Shanghai")
    day = NOW.astimezone(tz).replace(hour=0) + timedelta(days=1)
    current = {**_weather_row(NOW), "timezone": 28800, "coord": {"lat": 39.9, "lon": 116.4}}
    hourly = {"city": {"timezone": 28800, "coord": current["coord"]}, "list": [_weather_row(day + timedelta(hours=i)) for i in range(24)]}
    daily = {"city": hourly["city"], "list": [{**_daily_row(day), "deg": 193}]}
    calls = []
    async with _client({"/data/2.5/weather": current, "/data/2.5/forecast/hourly": hourly,
                       "/data/2.5/forecast/daily": daily}, calls) as client:
        result = await get_weather(None, None, "Beijing,CN",
            {"type": "current"} if period == "current" else {"type": "day_period", "day_offset": 1, "period": period},
            "weather", None, "en-US", now=NOW, client=client, requested_fields=[field])
    facts = weather_summary.weather_summary_data(result, [field])["weather"]
    assert not facts.get("missing_fields")
    expected = "weather" if period == "current" else "forecast/hourly" if period == "morning" or field == "visibility" else "forecast/daily"
    assert calls == ["/data/2.5/" + expected]
    if field == "wind_direction":
        # 中文风向名改由模板按语种写（WIND_DIRECTION），事实里只留方向代码。
        assert facts["wind_directions"] == (["S"] if period == "all_day" else ["E"])
        assert "wind_speed" not in facts
    if field == "visibility":
        assert facts.get("visibility", facts.get("visibility_min")) == 10000


@pytest.mark.parametrize("hourly_status,offset", [(200, 1), (503, 1), (200, 7)])
@_async_test
async def test_组合全天能见度不覆盖日温度且失败不丢其他字段(hourly_status, offset):
    from zoneinfo import ZoneInfo
    day = NOW.astimezone(ZoneInfo("Asia/Shanghai")).replace(hour=0) + timedelta(days=offset)
    city = {"timezone": 28800, "coord": {"lat": 39.9, "lon": 116.4}}
    daily = {"city": city, "list": [{**_daily_row(day), "deg": 193}]}
    hourly = {"city": city, "list": [_weather_row(day + timedelta(hours=i)) for i in range(24)]}
    calls = []
    async with _client({"/data/2.5/forecast/daily": daily,
                       "/data/2.5/forecast/hourly": hourly if hourly_status == 200 else hourly_status}, calls) as client:
        result = await get_weather(None, None, "Beijing,CN", {"type": "day_period", "day_offset": offset, "period": "all_day"},
            "weather", None, "en-US", now=NOW, client=client, requested_fields=SEVEN_FIELDS)
    facts = weather_summary.weather_summary_data(result, SEVEN_FIELDS)["weather"]
    assert (facts["temperature_min"], facts["temperature_max"]) == (20, 30)
    assert facts["humidity"] == 70
    if offset == 7 or hourly_status != 200:
        assert set(facts["missing_fields"]) == {"visibility"}
    else:
        assert facts["visibility_min"] == 10000
        assert facts["field_periods"]["visibility"]["complete"] is True
    assert len(calls) == (1 if offset == 7 else 2)


def test_小时字段缺失保留其他事实并标注部分覆盖():
    rows = [_weather_row(NOW + timedelta(hours=i)) for i in range(2)]
    rows[0]["wind"]["deg"], rows[1]["wind"]["deg"] = 350, 10
    rows[0]["visibility"] = 3000
    del rows[1]["visibility"]
    del rows[0]["main"]["humidity"]
    del rows[1]["main"]["humidity"]
    facts = time_weather_module._hourly_weather({"list": rows}, NOW - timedelta(hours=6), NOW + timedelta(hours=3), timezone.utc)
    projected = weather_summary.weather_summary_data({"weather": facts}, SEVEN_FIELDS)["weather"]
    assert projected["wind_directions"] == ["N"]
    assert projected["visibility_min"] == 3000
    assert projected["field_periods"]["visibility"]["complete"] is False
    assert projected["coverage"]["complete"] is False
    assert projected["missing_fields"] == {"humidity": "DATA_UNAVAILABLE"}
    assert projected["temperature_min"] == 24


def test_雨量保留零和小数不混入雪量或全天强度():
    for amount in (0, 0.2, 6.24):
        data = {"weather": {"rain": amount, "snow": 20, "precipitation_hours": 24, "description": "rain"}}
        facts = weather_summary.weather_summary_data(data, ["precipitation_amount", "precipitation"])["weather"]
        assert facts["precipitation_amount_mm"] == amount
        assert facts["precipitation_hours"] == 24
        assert "precipitation_intensity" not in facts
        assert "missing_fields" not in facts
    current = {**_weather_row(NOW), "weather": [{"id": 800, "description": "clear sky"}]}
    assert time_weather_module._current_weather(current, NOW)["rain_1h"] == 0
    current["weather"][0]["id"] = 500
    assert time_weather_module._current_weather(current, NOW)["rain_1h"] is None


@_async_test
async def test_七类需求传入执行层且程序完整输出不经过模型改写(monkeypatch):
    decision = {"intent": "weather", "freshness": "current", "data_dependency": "public", "route": "weather",
                "location": {"type": "named", "location": "Beijing,CN"}, "weather_time": {"type": "current"},
                "requested_weather_fields": SEVEN_FIELDS, "answer_language": "zh-CN"}
    async def route_model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision)))])
    async def weather(*args, **kwargs):
        assert kwargs["requested_fields"] == SEVEN_FIELDS
        return {"weather": {"temperature": 26, "wind_direction": 193}, "location": {"name": "Beijing"}}
    answer = "温度26℃，南风。" + "这是完整的覆盖说明。" * 15
    async def summary(*args, **kwargs):
        raise AssertionError("structured weather facts must bypass summary")
    async def final(text, *args, **kwargs):
        return text
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(tw_executor, "get_weather", weather)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(summary))
    monkeypatch.setattr(postprocess, "translate", final)
    result = await pipeline.run("北京现在温度体感降雨湿度风速风向能见度", response_mode="summary")
    # 七项都写出，缺的逐项说“暂不可用”；填参没给展示名时用查询名 Beijing。
    assert result["answer"] == "Beijing气温26℃，体感温度暂不可用，降雨信息暂不可用，湿度暂不可用，风速暂不可用，风向南风，能见度暂不可用。"


@_async_test
async def test_日预报失败仍回答独立能见度():
    from zoneinfo import ZoneInfo
    day = NOW.astimezone(ZoneInfo("Asia/Shanghai")).replace(hour=0) + timedelta(days=1)
    hourly = {"city": {"timezone": 28800}, "list": [_weather_row(day + timedelta(hours=i)) for i in range(24)]}
    calls = []
    async with _client({"/data/2.5/forecast/daily": 503, "/data/2.5/forecast/hourly": hourly}, calls) as client:
        result = await get_weather(None, None, "Beijing,CN", {"type": "day_period", "day_offset": 1, "period": "all_day"},
            "weather", None, "en-US", now=NOW, client=client, requested_fields=["temperature", "visibility"])
    facts = weather_summary.weather_summary_data(result, ["temperature", "visibility"])["weather"]
    assert facts["visibility_min"] == 10000
    assert set(facts["missing_fields"]) == {"temperature"}
    assert len(calls) == 2


def test_风向来回变化保留顺序且非法数值拒绝():
    rows = [_weather_row(NOW + timedelta(hours=i)) for i in range(3)]
    for row, deg in zip(rows, (350, 45, 10)):
        row["wind"]["deg"] = deg
    facts = time_weather_module._hourly_weather({"list": rows}, NOW, NOW + timedelta(hours=2), timezone.utc)
    assert facts["wind_directions"] == ["N", "NE", "N"]
    assert facts["wind_direction_degrees"] == [350, 45, 10]
    rows[0]["wind"]["deg"] = float("nan")
    with pytest.raises(TimeWeatherError, match="UPSTREAM_ERROR"):
        time_weather_module._hourly_weather({"list": rows}, NOW, NOW + timedelta(hours=2), timezone.utc)


def test_日预报体感按时刻表达不冒充全天极值():
    facts = weather_summary.weather_summary_data({"weather": {
        "feels_like_day": 26.01, "feels_like_morning": 13.74,
        "feels_like_evening": 16.75, "feels_like_night": 13.67,
    }}, ["feels_like"])["weather"]
    assert facts == {"feels_like_at_times": {"noon": 26, "morning": 14, "evening": 17, "night": 14}}


def test_七项组合固定表达保留风速降雨时刻和能见度覆盖():
    from aegis_pa.qa.capabilities.timeweather.templates import render_weather_facts
    raw = {"temperature_min": 14.39, "temperature_max": 26.7,
           "feels_like_day": 26.01, "feels_like_night": 13.67, "humidity": 20,
           "wind_direction": 192, "wind_speed": 4.17, "rain": 0,
           "precipitation_probability": 0, "visibility_min": 10000, "visibility_max": 10000,
           "field_periods": {"visibility": {"start": "2026-09-14T21:00:00+08:00",
                                             "end": "2026-09-14T23:59:59+08:00", "complete": False}}}
    answer = render_weather_facts({"weather": raw, "requested_time": {"type": "day_period", "day_offset": 0, "period": "all_day"}}, {"requested_weather_fields": SEVEN_FIELDS}, "zh-CN")
    # 时刻沿用时间答案的中文说法：21:00 至 23:59 写成“晚上9点至晚上11点59分”。
    for fact in ("今天", "14至27℃", "中午26℃", "夜间14℃", "湿度20%", "风速4.17米/秒", "风向南风", "降雨可能性较低", "10公里或以上", "晚上9点至晚上11点59分"):
        assert fact in answer
    assert "最高体感" not in answer


def test_全天属性输出不伪造零点查询():
    from aegis_pa.qa.capabilities.timeweather.templates import render_weather_facts
    answer = render_weather_facts({"weather": {"temperature_min": 22, "temperature_max": 30, "humidity": 49, "wind_direction": 225},
        "requested_time": {"type": "weekday_period", "weekday": 1, "week_offset": 1, "period": "all_day"},
        "resolved_period": {"start": "2026-09-21T00:00:00+08:00", "end": "2026-09-21T23:59:59+08:00"}}, {"requested_weather_fields": ["temperature", "humidity", "wind_direction", "visibility"]}, "zh-CN")
    # 全天查询只写日期和星期，不写成零点那一刻。
    assert answer.startswith("9月21日星期一")
    assert "00:00" not in answer and "0点" not in answer


@pytest.mark.parametrize("period", ["current", "morning", "all_day"])
@pytest.mark.parametrize("fields", [["alerts"], ["alerts", "temperature", "visibility"]])
@_async_test
async def test_预警需求降级普通天气保留不可确认标记(period, fields):
    from zoneinfo import ZoneInfo
    day = NOW.astimezone(ZoneInfo("Asia/Shanghai")).replace(hour=0) + timedelta(days=1)
    city = {"timezone": 28800, "coord": {"lat": 39.9, "lon": 116.4}}
    current = {**_weather_row(NOW), **city}
    daily = {"city": city, "list": [_daily_row(day)]}
    hourly = {"city": city, "list": [_weather_row(day + timedelta(hours=i)) for i in range(24)]}
    calls = []
    async with _client({"/data/2.5/weather": current, "/data/2.5/forecast/daily": daily,
                       "/data/2.5/forecast/hourly": hourly}, calls) as client:
        result = await get_weather(None, None, "Beijing,CN",
            {"type": "current"} if period == "current" else {"type": "day_period", "day_offset": 1, "period": period},
            "alerts", None, "en-US", now=NOW, client=client, requested_fields=fields)
    facts = weather_summary.weather_summary_data(result, fields)
    assert result["weather_data_type"] == "alerts"
    assert facts["alert_status"] == {"available": False, "fallback": "ordinary_weather"}
    assert "description" in facts["weather"]
    assert "alerts" not in facts["weather"].get("missing_fields", {})
    assert len(calls) == (2 if period == "all_day" and "visibility" in fields else 1)
    if "visibility" in fields:
        assert facts["weather"].get("visibility", facts["weather"].get("visibility_min")) == 10000


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("language", ["zh-CN", "en-US"])
@_async_test
async def test_预警边界由模板固定写出并兼容天气失败(monkeypatch, failed, language):
    decision = {"intent": "weather", "freshness": "current", "data_dependency": "public", "route": "weather",
                "location": {"type": "named", "location": "Hong Kong,HK"}, "weather_time": {"type": "current"},
                "requested_weather_fields": ["alerts"], "answer_language": language}
    async def route_model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision)))])
    async def weather(*args, **kwargs):
        assert args[4] == "weather"
        assert kwargs["requested_fields"] == ["alerts"]
        if failed:
            raise TimeWeatherError("UPSTREAM_ERROR")
        return {"weather": {"description": "heavy intensity rain", "condition_code": 502, "temperature": 28, "wind_speed": 4}}
    # 改造后天气答案和预警说明都由模板写出，总结、翻译压缩模型都不能被调用。
    async def summary(*args, **kwargs):
        raise AssertionError("weather 模板答案不能调用总结模型")
    gate = summary
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(tw_executor, "get_weather", weather)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(summary))
    monkeypatch.setattr(postprocess, "translate", gate)
    result = await pipeline.run("香港现在有雷暴预警吗？", response_mode="summary", out_language=language)
    notice = tw_templates.NOTICE["es-US" if language == "es-ES" else language]["ALERTS_UNAVAILABLE"]
    assert result["answer"].endswith(notice)
    assert result["answer"].count(notice) == 1
    assert "你可以问我点别的" not in result["answer"]
    assert "ask me something else" not in result["answer"]
    if failed:
        assert tw_templates.NOTICE["es-US" if language == "es-ES" else language]["service_unavailable"] in result["answer"]
    else:
        # 预警查不到时仍给出普通天气（大雨）。
        assert "大雨" in result["answer"] if language == "zh-CN" else "heavy rain" in result["answer"].lower()


def test_时间加预警合同保留预警字段():
    from qa.migration_validation import validate_router_decision
    decision = {"intent": "time", "freshness": "current", "data_dependency": "public", "route": "time",
        "operation": "current_time", "target_location": {"type": "named", "location": "Hong Kong,HK", "display_name": "香港"},
        "requested_fields": ["time"], "weather_at": "target", "requested_weather_fields": ["alerts"], "answer_language": "zh-CN"}
    result = validate_router_decision(json.dumps(decision), out_language="zh-CN")
    assert not result.errors
    assert result.decision.requested_weather_fields == ["alerts"]


@_async_test
async def test_时间加预警天气失败仍保留报时与预警说明(monkeypatch):
    decision = {"intent": "time", "freshness": "current", "data_dependency": "public", "route": "time",
        "operation": "current_time", "target_location": {"type": "named", "location": "Hong Kong,HK", "display_name": "香港"},
        "requested_fields": ["time"], "weather_at": "target", "requested_weather_fields": ["alerts"], "answer_language": "zh-CN"}
    async def route_model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision)))])
    async def time_data(**kwargs):
        return {"operation": "current_time", "target_name": "香港", "requested_fields": ["time"], "time": "08:00"}
    async def weather(*args, **kwargs):
        assert kwargs["requested_fields"] == ["alerts"]
        raise TimeWeatherError("UPSTREAM_ERROR")
    # 改造后不调用总结、翻译压缩模型：报时、天气失败提示、预警说明都由模板写出。
    async def summary(*args, **kwargs):
        raise AssertionError("time_weather 模板答案不能调用模型")
    gate = summary
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(route_model))
    monkeypatch.setattr(tw_executor, "_execute_time", time_data)
    monkeypatch.setattr(tw_executor, "get_weather", weather)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(summary))
    monkeypatch.setattr(postprocess, "translate", gate)
    result = await pipeline.run("香港现在几点，有天气预警吗？", response_mode="summary", out_language="zh-CN")
    assert result["answer"] == "香港现在是早上8点。第三方天气服务暂不可用，请稍后重试。暂不支持查询雷阵雨及雷暴预警，暂时无法确认官方天气预警。"
