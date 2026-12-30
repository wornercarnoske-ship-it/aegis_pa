"""天气地点派发和摘要地点名，不调用外部服务。"""
import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest


from aegis_pa.qa.capabilities.timeweather import time_weather as weather
from aegis_pa.qa.capabilities.timeweather.weather_render import weather_summary_data


@pytest.mark.parametrize("scenario,expected", [
    ("ok", "JSON解析成功"), ("422", "HTTP=422"),
    ("timeout", "原因=超时"), ("network", "原因=网络错误"),
    ("invalid_json", "解析失败=非JSON响应"), ("missing_user", "未调用第三方"),
    ("missing_url", "未配置第三方天气地址"),
])
def test_第三方日志区分请求响应与本地拦截(monkeypatch, caplog, scenario, expected):
    monkeypatch.setattr(weather.settings, "THIRD_PARTY_WEATHER_URL", "" if scenario == "missing_url" else "http://provider.test/query")
    caplog.set_level("INFO", logger=weather.logger.name)
    calls = []
    def handler(request):
        calls.append(request)
        if scenario == "timeout":
            raise httpx.ReadTimeout("private-url", request=request)
        if scenario == "network":
            raise httpx.ConnectError("private-url", request=request)
        if scenario == "invalid_json":
            return httpx.Response(200, content=b"private-response")
        if scenario == "422":
            return httpx.Response(422, json={"error": {"code": "USER_LOCATION_UNAVAILABLE",
                "message": "User location is unavailable user-123456 api_key=hidden-key authorization=Bearer hidden-bearer https://private.test/?token=hidden-url\n"}})
        return httpx.Response(200, json={"weather": "private-weather-body"})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await weather._query_weather_provider(client, "" if scenario == "missing_user" else "user-123456",
                                                         "", "daily_weather", "en-US", "log-test")
    if scenario == "ok":
        assert asyncio.run(run()) == {"weather": "private-weather-body"}
    else:
        with pytest.raises(weather.TimeWeatherError):
            asyncio.run(run())
    assert expected in caplog.text
    assert len(calls) == (0 if scenario in {"missing_user", "missing_url"} else 1)
    assert "body=" not in caplog.text and "headers=" not in caplog.text
    assert "user-123456" not in caplog.text and "private-weather-body" not in caplog.text
    if calls:
        assert "第三方天气请求 →" in caplog.text
        assert "定位方式=userId" in caplog.text
        assert "耗时=" in caplog.text
        assert calls[0].method == "POST"
        assert calls[0].headers["X-Request-Id"] == "log-test"
    else:
        assert "第三方天气请求 →" not in caplog.text
    if scenario == "422":
        assert "code=USER_LOCATION_UNAVAILABLE" in caplog.text
    for secret in ("hidden-key", "hidden-bearer", "hidden-url", "private-response", "private-url"):
        assert secret not in caplog.text




def test_第三方天气字段解析失败记录阶段和调用栈(monkeypatch, caplog):
    monkeypatch.setattr(weather.settings, "THIRD_PARTY_WEATHER_URL", "http://provider.test/query")
    monkeypatch.setattr(weather, "_city_candidates", lambda name: [{
        "name": "Toronto", "state": "Ontario", "country": "CA",
        "latitude": 43.6532, "longitude": -79.3832,
        "iana_timezone": "America/Toronto",
    }])
    caplog.set_level("INFO", logger=weather.logger.name)
    now = datetime(2026, 9, 13, 16, tzinfo=timezone.utc)

    def handler(request):
        return httpx.Response(200, json={
            "city": {"timezone": -14400},
            "list": [{
                "dt": int(now.timestamp()),
                "temp": {"min": "invalid", "max": 20},
                "weather": [{"description": "light rain"}],
            }],
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await weather.get_weather(
                None, None, "Toronto,CA",
                {"type": "day_period", "day_offset": 0, "period": "all_day"},
                "weather", None, "zh-CN", user_id="test-user",
                request_id="parse-debug", client=client, now=now,
            )

    with pytest.raises(weather.TimeWeatherError, match="UPSTREAM_ERROR"):
        asyncio.run(run())
    records = [record for record in caplog.records
               if "🐞 调试日志 | Weather | 第三方响应处理失败" in record.getMessage()]
    assert len(records) == 1
    assert "product=daily_weather | stage=daily_weather | request_id=parse-debug" in records[0].getMessage()
    assert "response_shape=['city', 'list']" in records[0].getMessage()
    assert records[0].exc_info is not None


@pytest.mark.parametrize("scenario", ["current", "daily", "air_quality", "weather_and_air_quality"])
@pytest.mark.parametrize("location", ["Beijing,CN", None, "泗阳县,CN", "Portland", "Peking,CN"])
def test_location_dispatch(location, scenario, monkeypatch, caplog):
    monkeypatch.setattr(weather.settings, "THIRD_PARTY_WEATHER_URL", "http://provider.test/query")
    caplog.set_level("INFO", logger=weather.logger.name)
    candidates = weather._city_candidates(location) if location else []
    if location == "泗阳县,CN":
        # 固定制造本地未命中，不依赖城市数据包今后的覆盖范围。
        monkeypatch.setattr(weather, "_city_candidates", lambda name: [])
        candidates = []
    if location == "Peking,CN":
        # 固定制造别名匹配，候选标准名不能覆盖请求中的地点名。
        candidates = weather._city_candidates("Beijing,CN")
        monkeypatch.setattr(weather, "_city_candidates", lambda name: candidates)
    if location == "Portland":
        assert len(candidates) > 1
    captured = []
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    products = {
        "current": ["current_weather"],
        "daily": ["daily_weather"],
        "air_quality": ["current_weather", "current_air_quality"],
        "weather_and_air_quality": ["current_weather", "current_air_quality"],
    }[scenario]
    expression = {"type": "day_period", "day_offset": 0, "period": "all_day"} if scenario == "daily" else {"type": "current"}
    data_type = scenario if "air_quality" in scenario else "weather"

    def handler(request):
        captured.append(json.loads(request.content))
        place = {"name": "Unfamiliar nearby village", "country": "CN",
                 "coord": {"lat": 39.9075, "lon": 116.39723}, "timezone": 28800}
        if captured[-1]["product"] == "daily_weather":
            return httpx.Response(200, json={"city": place, "list": [{
                "dt": int(now.timestamp()), "temp": {"min": 20, "max": 30},
                "weather": [{"description": "clear sky"}],
            }]})
        if captured[-1]["product"] == "current_air_quality":
            return httpx.Response(200, json={**place, "list": [{
                "dt": int(now.timestamp()), "main": {"aqi": 2}, "components": {"pm2_5": 12.5},
            }]})
        return httpx.Response(200, json={
            **place, "dt": int(now.timestamp()),
            "main": {"temp": 25, "feels_like": 25, "humidity": 50, "pressure": 1010},
            "weather": [{"description": "clear sky"}],
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await weather.get_weather(
                None if location else 116.0, None if location else 39.0,
                location, expression, data_type, None, "en-US",
                user_id="test-user", client=client,
                now=now,
            )
    result = asyncio.run(run())
    selected = candidates[0] if candidates else {} if location else {"latitude": 39.0, "longitude": 116.0}
    assert captured == [{
        "userId": "test-user", "product": product,
        "parameters": {
            "query": location if location and not candidates else "",
            "latitude": selected.get("latitude"),
            "longitude": selected.get("longitude"),
            **({"language": "en-US"} if product != "current_air_quality" else {}),
        },
    } for product in products]
    logged_bodies = [json.loads(record.getMessage().split("body=", 1)[1]) for record in caplog.records
                     if "🐞 调试日志 | Weather | 第三方请求" in record.getMessage()]
    assert not logged_bodies and "test-user" not in caplog.text
    expected_name = location.split(",")[0] if location else "current location"
    assert result["location"]["name"] == expected_name
    summary = weather_summary_data(result)
    assert summary["location"]["name"] == expected_name
    assert "Unfamiliar nearby village" not in json.dumps(summary)
    if data_type != "air_quality":
        if scenario == "daily":
            assert summary["weather"]["temperature_min"] == 20
            assert summary["weather"]["temperature_max"] == 30
        else:
            assert summary["weather"]["temperature"] == 25
    if "air_quality" in data_type:
        assert summary["air_quality"]["aqi"] == 2


def test_user_current_time_without_request_timezone():
    async def run():
        def handler(request):
            assert json.loads(request.content)["parameters"]["latitude"] is None
            return httpx.Response(200, json={"timezone": 28800, "coord": {"lat": 39.9075, "lon": 116.39723}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            args = dict(source_location={"type": "request_timezone"},
                        target_location={"type": "request_timezone"}, source_time={"type": "current"},
                        requested_fields=["time"], request_timezone=None, language="en-US",
                        user_id="test-user", client=client, now=datetime(2026, 9, 8, tzinfo=timezone.utc))
            result = await weather._execute_time(operation="current_time", **args)
            assert result["time"] == "08:00"
            weekend = await weather._execute_time(operation="weekend", **args)
            assert weekend["dates"] == ["2026-09-12", "2026-09-13"]
    asyncio.run(run())


def test_named_current_time_needs_no_user_timezone():
    result = asyncio.run(weather._execute_time(
        operation="current_time", source_location={"type": "request_timezone"},
        target_location={"type": "named", "location": "New York City,US"},
        source_time={"type": "current"}, requested_fields=["time"], request_timezone=None,
        language="en-US", now=datetime(2026, 7, 1, 13, tzinfo=timezone.utc),
    ))
    assert result["time"] == "09:00"


@pytest.mark.parametrize("wall,expected", [
    ("2026-07-01T09:00:00", ["2026-07-01T21:00:00+08:00"]),
    ("2026-12-01T09:00:00", ["2026-12-01T22:00:00+08:00"]),
    ("2026-11-01T01:30:00", ["2026-11-01T13:30:00+08:00", "2026-11-01T14:30:00+08:00"]),
    ("2026-03-08T02:30:00", []),
])
def test_user_location_dst(wall, expected):
    async def run():
        calls = []
        def handler(request):
            calls.append(json.loads(request.content))
            # 当前是冬季偏移，目标夏季必须仍按 UTC-4 计算。
            return httpx.Response(200, json={"timezone": -18000, "coord": {"lat": 40.7128, "lon": -74.0060}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            args = dict(operation="convert_time", source_location={"type": "request_timezone"},
                        target_location={"type": "named", "location": "Beijing,CN"},
                        source_time={"type": "local_datetime", "datetime": wall},
                        requested_fields=["date", "time"], request_timezone=None, language="en-US",
                        user_id="ny-user", client=client)
            if expected:
                result = await weather._execute_time(**args)
                assert result.get("local_datetimes", [result.get("local_datetime")]) == expected
            else:
                with pytest.raises(weather.TimeWeatherError, match="NONEXISTENT_LOCAL_TIME"):
                    await weather._execute_time(**args)
            assert len(calls) == 1
            assert calls[0]["userId"] == "ny-user"
    asyncio.run(run())


@pytest.mark.parametrize("coord", [None, {"lat": 91, "lon": 0}, {"lat": float("nan"), "lon": 0}])
def test_invalid_upstream_coordinates_fail_closed(coord):
    with pytest.raises(weather.TimeWeatherError, match="UPSTREAM_ERROR"):
        weather._timezone_from_coordinates({"coord": coord})
