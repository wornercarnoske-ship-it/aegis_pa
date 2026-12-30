from qa.model_fixtures import split_summary
"""从 Router 严格合同进入执行层，固定 UTC 基准覆盖失败问题。"""

from aegis_pa.qa.orchestrator import pipeline
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelCallContext
import time
from qa.finish_support import _finish as finish_answer
from qa.finish_support import legacy_decision_to_pick
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.capabilities.timeweather import executor as tw_executor
from aegis_pa.qa.capabilities.timeweather import templates as tw_templates
from qa.model_fixtures import split_completion
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

@pytest.fixture(autouse=True)
def _final_answer_model(monkeypatch):
    """本文件验证事实计算；模拟最终模型原样返回，避免调用真实模型。"""


    async def final_answer(text, target_language, model_context=None, **kwargs):
        return text

    monkeypatch.setattr(postprocess, "translate", final_answer)


from aegis_pa.qa.capabilities.timeweather import time_weather as capability

from aegis_pa.qa.capabilities.timeweather.time_render import time_summary_data
from aegis_pa.qa.capabilities.timeweather.weather_render import weather_summary_data
from qa.migration_validation import validate_router_decision

NOW = datetime(2026, 9, 7, 2, tzinfo=timezone.utc)
HERE = {"type": "request_timezone"}
BEIJING = {"type": "named", "location": "Beijing,CN"}
NEW_YORK = {"type": "named", "location": "New York City,US"}
LA = {"type": "named", "location": "Los Angeles,US"}


def multi_weather(**extra):
    return dict(intent="weather", freshness="current", data_dependency="public", route="weather",
                locations=[BEIJING, LA], weather_time={"type": "current"},
                requested_weather_fields=["temperature"],
                answer_language="zh-CN") | extra


@pytest.mark.parametrize("bad", [[], [BEIJING], [BEIJING] * 7, [BEIJING, BEIJING]])
def test_多城市天气拒绝非法城市列表(bad):
    assert validate_router_decision(json.dumps(multi_weather(locations=bad)), "zh-CN").errors


def test_多城市天气不能混用单城市字段():
    assert validate_router_decision(json.dumps(multi_weather(location=BEIJING)), "zh-CN").errors


@pytest.mark.parametrize("body_user", [False, True])
@pytest.mark.parametrize("failed", [[], ["Los Angeles,US"], ["Beijing,CN", "Los Angeles,US"]])
def test_多城市天气保持顺序时间用户和部分失败(monkeypatch, failed, body_user):
    async def model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(multi_weather())))])
    seen = []
    async def weather(lon, lat, location, expression, data_type, timezone, language, **kwargs):
        seen.append((location, kwargs["now"]))
        assert lon is None and lat is None
        assert expression == {"type": "current"}
        assert data_type == "weather"
        assert kwargs["user_id"] == "multi-weather-user"
        if location in failed:
            raise capability.TimeWeatherError("LOCATION_NOT_FOUND")
        return {"location": {"name": location}, "weather": {"temperature": 22 if location == "Beijing,CN" else 18}}
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(model))
    monkeypatch.setattr(tw_executor, "get_weather", weather)
    result = asyncio.run(pipeline.run(
        "北京和洛杉矶现在分别多少度", provider="tavily", response_mode="raw", out_language="zh-CN",
        user_id="multi-weather-user" if body_user else None,
        model_context=None if body_user else ModelCallContext(user_id="multi-weather-user", session_id="multi-weather", pre_request_id="multi-weather")))
    assert [x[0] for x in seen] == ["Beijing,CN", "Los Angeles,US"]
    assert seen[0][1] == seen[1][1]
    projected = weather_summary_data(result["data"], ["temperature"])["results"]
    assert [x["location"]["name"] for x in projected] == ["Beijing,CN", "Los Angeles,US"]
    for row in projected:
        if row["location"]["name"] in failed:
            assert row["error"]["code"] == "LOCATION_NOT_FOUND"
        else:
            assert "temperature" in row["weather"]
    assert result["source"] == ("time_weather_error" if len(failed) == 2 else "third_party_weather")








# 西语按支持语种表用 es-US（接口层会把 es-ES 换成 es-US，见 tests/test_supported_language.py）。
@pytest.mark.parametrize("language", ["zh-CN", "en-US", "ja-JP", "es-US", "fr-FR"])
@pytest.mark.parametrize("route", ["weather", "time"])
def test_参数错误五语直接返回且不交给模型改写(monkeypatch, language, route):
    async def forbidden(*args, **kwargs):
        pytest.fail("已知参数错误不应调用摘要、翻译或压缩模型")
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(forbidden))
    data = {"error": {"code": "INVALID_ARGUMENT", "message": capability.error_message("INVALID_ARGUMENT")}}
    result = asyncio.run(finish_answer(
        "invalid-args", time.perf_counter(), "洛杉矶现在多少度？", "summary",
        route, "time_weather_error", data, language))
    assert result["response_mode"] == "summary"
    assert result["answer"] == tw_templates.NOTICE["es-US" if language == "es-ES" else language]["INVALID_ARGUMENT"]
    assert result["source"] == "time_weather_error"
    assert "暂不支持" not in result["answer"]


def test_参数错误raw不改写且组合摘要保留错误码():
    error = {"code": "INVALID_ARGUMENT", "message": capability.error_message("INVALID_ARGUMENT")}
    data = {"error": error}
    result = asyncio.run(finish_answer(
        "invalid-raw", time.perf_counter(), "天气", "raw",
        "weather", "time_weather_error", data, "zh-CN"))
    assert result["data"] == data
    assert result["answer"] is None
    assert weather_summary_data(data)["error"] == error
    assert time_summary_data(data)["error"] == error
    assert time_summary_data({"weather_error": error})["weather_error"] == error
    assert time_summary_data({"results": [data]})["results"][0]["error"] == error


def time_place(ref):
    if ref["type"] != "named":
        return ref
    names = {"Beijing,CN":"北京", "New York City,US":"纽约", "Los Angeles,US":"洛杉矶", "Portland":"波特兰"}
    return {**ref, "display_name": names[ref["location"]]}


def decision(operation="convert_time", source=HERE, target=HERE, expression=None, **extra):
    if operation == "arrival_time":
        extra.setdefault("duration_source", "user_provided")
        extra.setdefault("duration_text", "12 hours")
    if extra.get("weather_at"):
        extra.setdefault("requested_weather_fields", ["condition", "temperature", "precipitation"])
    result = dict(intent="time", freshness="current", data_dependency="public" if "named" in {source['type'], target['type']} or extra.get('weather_at') else "none",
                  route="time", operation=operation, target_location=time_place(target), requested_fields=["date", "time"], answer_language="zh-CN")
    if operation in {"convert_time", "arrival_time"}:
        result.update(source_location=time_place(source), source_time=expression)
    return {**result, **extra}


def execute(payload):
    checked = validate_router_decision(json.dumps(payload), "zh-CN")
    assert checked.errors == []
    name, args = legacy_decision_to_pick(checked.decision, "zh-CN")
    assert name == "time"
    return asyncio.run(capability._execute_time(**args, request_timezone="UTC+08:00", language="zh-CN", now=NOW))


def multi_current(locations=None, **extra):
    payload = decision("current_time", target=BEIJING, requested_fields=["time"])
    payload.pop("target_location")
    return {**payload, "target_locations": [time_place(ref) for ref in (locations if locations is not None else [BEIJING, LA])], **extra}


def test_多城市共用当前时刻且跨日摘要保留所有地点():
    result = execute(multi_current())
    assert [item["local_datetime"] for item in result["results"]] == [
        "2026-09-07T10:00:00+08:00", "2026-09-06T19:00:00-07:00"]
    assert len({datetime.fromisoformat(item["source_datetime"]).timestamp()
                for item in result["results"]}) == 1
    summary = time_summary_data(result)["results"]
    assert [item["final_time"] for item in summary] == ["10:00", "19:00"]
    assert [item["final_date"] for item in summary] == ["2026-09-07", "2026-09-06"]
    assert all(item["target_name"] for item in summary)


def test_多城市之一歧义仍保留其他城市结果():
    result = execute(multi_current([BEIJING, {"type": "named", "location": "Portland"}, LA]))
    summary = time_summary_data(result)["results"]
    assert summary[0]["final_time"] == "10:00"
    assert summary[1]["target_name"] == "波特兰"
    assert summary[1]["error"]["candidates"]
    assert summary[2]["final_time"] == "19:00"


@pytest.mark.parametrize("extra", [
    {"target_locations": []}, {"target_locations": [BEIJING]},
    {"target_locations": [BEIJING] * 7}, {"target_locations": [BEIJING, BEIJING]},
    {"target_location": BEIJING}, {"operation": "timezone_offset"},
    {"weather_at": "target", "requested_weather_fields": ["temperature"]},
])
def test_多城市拒绝非法或混合合同(extra):
    assert validate_router_decision(json.dumps(multi_current(**extra)), "zh-CN").errors


@pytest.mark.parametrize("payload,expected", [
    (decision(expression={"type": "hour_offset", "offset": 3}), "2026-09-07T13:00:00+08:00"),
    (decision(expression={"type": "hour_offset", "offset": -10}), "2026-09-07T00:00:00+08:00"),
    (decision(expression={"type": "minute_offset", "offset": 60}), "2026-09-07T11:00:00+08:00"),
    (decision(expression={"type": "minute_offset", "offset": 100}), "2026-09-07T11:40:00+08:00"),
    (decision(source=BEIJING, target=LA, expression={"type": "local_datetime", "datetime": "2026-09-03T09:00:00"}), "2026-09-02T18:00:00-07:00"),
    (decision(source=NEW_YORK, target=BEIJING, expression={"type": "local_datetime", "datetime": "2026-07-01T09:00:00"}), "2026-07-01T21:00:00+08:00"),
    (decision(source=NEW_YORK, target=BEIJING, expression={"type": "local_datetime", "datetime": "2026-12-01T09:00:00"}), "2026-12-01T22:00:00+08:00"),
    (decision("arrival_time", BEIJING, LA, {"type": "day_time", "day_offset": 0, "time": "16:00"}, duration_minutes=720), "2026-09-07T13:00:00-07:00"),
])
def test_合法合同计算出目标日期时间(payload, expected):
    assert execute(payload)["local_datetime"] == expected


def test_本周末两天由程序计算():
    assert execute(decision("weekend", requested_fields=["date"], week_offset=0))["dates"] == ["2026-09-12", "2026-09-13"]


def test_纽约跳时不存在且回拨保留两种答案():
    with pytest.raises(capability.TimeWeatherError, match="NONEXISTENT_LOCAL_TIME"):
        execute(decision(source=NEW_YORK, target=BEIJING, expression={"type": "local_datetime", "datetime": "2026-03-08T02:30:00"}))
    result = execute(decision(source=NEW_YORK, target=BEIJING, expression={"type": "local_datetime", "datetime": "2026-11-01T01:30:00"}))
    assert result["local_datetimes"] == ["2026-11-01T13:30:00+08:00", "2026-11-01T14:30:00+08:00"]
    assert result["ambiguous"] is True


@pytest.mark.parametrize("minutes", [None, 0, -1, True, "720", 10081])
def test_缺失或非法航程不能执行(minutes):
    payload = decision("arrival_time", BEIJING, LA, {"type": "day_time", "day_offset": 0, "time": "16:00"}, duration_minutes=minutes)
    assert validate_router_decision(json.dumps(payload), "zh-CN").errors


def test_模型估算航程仍由程序计算抵达时间():
    payload = decision(
        "arrival_time", BEIJING, LA,
        {"type": "day_time", "day_offset": 0, "time": "16:00"},
        duration_source="model_estimate", duration_minutes=720, duration_text=None,
    )
    result = execute(payload)

    assert result["local_datetime"] == "2026-09-07T13:00:00-07:00"
    assert result["duration_source"] == "model_estimate"
    assert time_summary_data(result)["estimated_duration_hours"] == 12


@pytest.mark.parametrize("metric,code", [("uv", "UV_UNAVAILABLE"), ("pollen", "POLLEN_UNAVAILABLE")])
def test_未接入数据不能回答不存在(metric, code):
    async def run():
        with pytest.raises(capability.TimeWeatherError, match=code):
            await capability.get_weather(116.4074, 39.9042, None, {"type": "current"}, metric, "UTC+08:00", "zh-CN", user_id="test-user", now=NOW)
    asyncio.run(run())
    assert capability.error_message(code).isascii()


@pytest.mark.parametrize("past", [False, True])
def test_组合请求保留时间结果并以计算时刻查询天气(monkeypatch, past):
    payload = (decision(source=NEW_YORK, target=BEIJING, expression={"type": "local_datetime", "datetime": "2026-09-03T09:00:00"}, weather_at="source") if past else
               decision("arrival_time", BEIJING, LA, {"type": "day_time", "day_offset": 0, "time": "16:00"}, duration_minutes=720, duration_text="12小时", weather_at="target"))
    seen = []
    async def model(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
    async def weather(lon, lat, location, expression, *args, **kwargs):
        seen.append((lon, lat, location, expression))
        if past:
            raise capability.TimeWeatherError("CAPABILITY_UNAVAILABLE")
        return {"location": {"name": "Los Angeles"}, "weather": {"description": "多云", "condition_code": 803, "temperature": 25}}
    # 改造后时间和天气都由模板写出，不调用总结模型。
    async def summary(*args, **kwargs):
        pytest.fail("time_weather 模板答案不能调用总结模型")
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(model))
    monkeypatch.setattr(capability, "_now_utc", lambda now: NOW)
    monkeypatch.setattr(tw_executor, "get_weather", weather)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(summary))
    query = "纽约9月3日上午9点天气怎么样，北京是几点？" if past else "我今天下午4点从北京出发，飞12小时到洛杉矶，抵达时当地几点，天气怎么样？"
    result = asyncio.run(pipeline.run(query, provider="tavily", longitude=116.4074, latitude=39.9042, timezone="UTC+08:00", response_mode="summary", out_language="zh-CN"))
    assert seen == [(None, None, "New York City,US" if past else "Los Angeles,US",
                     {"type": "absolute", "datetime": "2026-09-03T09:00:00-04:00" if past else "2026-09-07T13:00:00-07:00"})]
    if past:
        assert result["answer"] == "北京当地是2026年9月3日周四晚上9点。目前查不到这个时间段的天气。"
    else:
        # 天气句用填参给的展示名“洛杉矶”。
        assert result["answer"] == "抵达洛杉矶时，当地是2026年9月7日周一下午1点。洛杉矶多云，气温25℃。"


def test_日落单位和已确认地点传递到天气结果(monkeypatch):
    sunset = int(datetime(2026, 9, 7, 10, 15, tzinfo=timezone.utc).timestamp())
    paths = []
    def handler(request):
        paths.append(request.url.path)
        assert json.loads(request.content) == {
            "userId": "test-user",
            "product": "daily_weather",
            "parameters": {"query": "", "latitude": 31.22222, "longitude": 121.45806, "language": "en-US"},
        }
        return httpx.Response(200, json={"city": {"name": "Wrong nearby station", "timezone": 28800},
            "list": [{"dt": int(NOW.timestamp()), "sunset": sunset, "temp": {"min": 20, "max": 30}, "speed": 4.34, "weather": [{"description": "晴"}]}]})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await capability.get_weather(None, None, "Shanghai,CN", {"type": "day_period", "day_offset": 0, "period": "all_day"}, "weather", "UTC+08:00", "zh-CN", user_id="test-user", client=client, now=NOW)
    result = asyncio.run(run())
    assert paths == ["/v1/weather/query"]
    assert result["location"]["name"] == "Shanghai"
    assert result["weather"]["sunset"] == "2026-09-07T18:15:00+08:00"
    assert result["weather"]["units"]["wind_speed"] == "m/s"


def test_小时偏移组合结果能作为天气绝对时刻参数():
    from pydantic import TypeAdapter
    from aegis_pa.qa.capabilities.timeweather.schema import TemporalExpression
    result = asyncio.run(capability._execute_time(operation="convert_time", source_location=HERE, target_location=HERE,
        source_time={"type": "hour_offset", "offset": 3}, requested_fields=["time"], request_timezone="UTC+08:00",
        language="zh-CN", now=NOW.replace(microsecond=123456)))
    for field in ("source_datetime", "local_datetime"):
        TypeAdapter(TemporalExpression).validate_python({"type": "absolute", "datetime": result[field]})


def test_相对小时结果作为最终事实且同地跨日可识别():
    now = datetime(2026, 9, 7, 14, 17, tzinfo=timezone.utc)
    result = asyncio.run(capability._execute_time(
        operation="convert_time", source_location=HERE, target_location=HERE,
        source_time={"type": "hour_offset", "offset": 3}, requested_fields=["time"],
        request_timezone="UTC+08:00", language="zh-CN", now=now,
    ))

    assert result["time"] == "01:17"
    assert result["crosses_date"] is True
    assert time_summary_data(result) == {
        "operation": "convert_time",
        "target_name": "current location",
        "final_time": "01:17",
        "final_date": "2026-09-08",
        "final_weekday": 2,
    }


def test_相对分钟结果同地跨日可识别():
    now = datetime(2026, 9, 7, 15, 30, tzinfo=timezone.utc)
    result = asyncio.run(capability._execute_time(
        operation="convert_time", source_location=HERE, target_location=HERE,
        source_time={"type": "minute_offset", "offset": 60}, requested_fields=["time"],
        request_timezone="UTC+08:00", language="zh-CN", now=now,
    ))

    assert result["time"] == "00:30"
    assert result["crosses_date"] is True


def test_组合字段null不能被当作未请求天气():
    payload = decision(expression={"type": "hour_offset", "offset": 3}, weather_at=None)
    assert validate_router_decision(json.dumps(payload), "zh-CN").errors


@pytest.mark.parametrize("language", ["zh-CN", "en-US", "ja-JP", "es-US", "fr-FR"])
@pytest.mark.parametrize("code", ["UPSTREAM_ERROR", "UPSTREAM_TIMEOUT", "UNAUTHORIZED", "FORBIDDEN", "RATE_LIMITED"])
@pytest.mark.parametrize("multiple", [False, True])
def test_weather_service_failure_uses_fixed_localized_answer(monkeypatch, language, code, multiple):
    async def forbidden(*args, **kwargs):
        pytest.fail("固定天气错误文案不能调用模型")
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(forbidden))
    monkeypatch.setattr(postprocess, "translate", forbidden)
    error = {"error": {"code": code, "message": "upstream failure"}}
    data = {"results": [error, error]} if multiple else error
    result = asyncio.run(finish_answer("weather-error", time.perf_counter(),
        "波士顿后天天气如何？", "summary", "weather", "time_weather_error", data, language))
    assert result["answer"] == tw_templates.NOTICE["es-US" if language == "es-ES" else language]["service_unavailable"]
    assert result["route"] == "weather"
    assert result["source"] == "time_weather_error"
    assert result["data"] is None


def test_weather_service_failure_raw_preserves_error():
    data = {"error": {"code": "UPSTREAM_ERROR", "message": "upstream failure"}}
    result = asyncio.run(finish_answer("raw-error", time.perf_counter(), "天气", "raw",
        "weather", "time_weather_error", data, "zh-CN"))
    assert result["data"] == data
    assert result["answer"] is None


@pytest.mark.parametrize("code", ["UV_UNAVAILABLE", "POLLEN_UNAVAILABLE", "ALERTS_UNAVAILABLE", "HISTORICAL_WEATHER_UNAVAILABLE"])
@pytest.mark.parametrize("language", ["zh-CN", "en-US", "ja-JP", "es-US", "fr-FR", "ko-KR", "ar-SA"])
def test_unsupported_capability_uses_local_template_without_model(monkeypatch, code, language):
    async def forbidden(*args, **kwargs):
        pytest.fail("不支持的能力不能交给模型改写")
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    monkeypatch.setattr(postprocess, "translate", forbidden)
    result = asyncio.run(finish_answer("unsupported", time.perf_counter(), "天气查询", "summary",
        "weather", "time_weather_error", {"error": {"code": code}}, language,
        summary_options={"requested_weather_fields": ["alerts"]} if code == "ALERTS_UNAVAILABLE" else None))
    assert result["answer"] == tw_templates.notice(code, language)
    assert result["source"] == "time_weather_error"


@pytest.mark.parametrize("fields", [["uv", "temperature"], ["uv", "alerts"]])
@pytest.mark.parametrize("language,weather_text,notice", [
    ("zh-CN", "曼谷今天", "紫外线指数查询暂不支持，你可以问我点别的。"),
    ("en-US", "Bangkok today: ", "UV index lookup is not supported yet. You can ask me something else."),
])
def test_uv组合查询保留天气并追加固定不支持文案(monkeypatch, fields, language, weather_text, notice):
    # 改造后由模板写出能查到的天气，再追加不支持提示；不调用总结模型。
    async def forbidden(*args, **kwargs):
        pytest.fail("天气模板答案不能调用模型")
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    monkeypatch.setattr(postprocess, "translate", forbidden)
    data = {"location": {"name": "曼谷" if language == "zh-CN" else "Bangkok"},
            "requested_time": {"type": "day_period", "day_offset": 0, "period": "all_day"},
            "weather": {"temperature_min": 27, "temperature_max": 32, "condition_code": 800}}
    result = asyncio.run(finish_answer("uv-mixed", time.perf_counter(), "曼谷紫外线和天气怎么样？", "summary",
        "weather", "third_party_weather", data, language,
        summary_options={"requested_weather_fields": fields}))
    assert result["answer"].startswith(weather_text)
    if "temperature" in fields:
        assert "27" in result["answer"] and "32" in result["answer"]
        assert result["answer"].endswith(notice)
    else:
        # 只问紫外线和预警时，仍给出普通天气状况（晴），两条不支持提示都在。
        assert ("晴" if language == "zh-CN" else "clear") in result["answer"]
        assert tw_templates.NOTICE[language]["ALERTS_UNAVAILABLE"] in result["answer"]
    assert result["answer"].count(notice) == 1


@pytest.mark.parametrize("fields,with_time", [(["pollen"], False), (["pollen", "uv"], False), (["pollen"], True)])
def test_pollen_only_skips_provider_and_preserves_time(monkeypatch, fields, with_time):
    payload = (decision("current_time", target=BEIJING, weather_at="target", requested_weather_fields=fields)
               if with_time else multi_weather(requested_weather_fields=fields))
    calls = []
    async def model(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
    async def forbidden(*args, **kwargs):
        pytest.fail("纯花粉/紫外线不能请求天气或摘要模型")
    async def current_time(**kwargs):
        return {"operation": "current_time", "target_name": "北京", "date": "2026-09-15",
                "time": "11:00", "requested_fields": ["time"]}
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(model))
    monkeypatch.setattr(tw_executor, "_execute_time", current_time)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    monkeypatch.setattr(capability, "_query_weather_provider", forbidden)
    result = asyncio.run(pipeline.run("北京现在几点，花粉怎么样？" if with_time else "北京和洛杉矶花粉怎么样？",
                                       response_mode="summary"))
    assert len(calls) == 1
    # 同时问花粉和紫外线时两条提示都在，先后顺序不限。
    assert "花粉情况查询暂不支持，你可以问我点别的。" in result["answer"]
    assert result["answer"].count("花粉情况查询") == 1
    assert ("紫外线指数查询" in result["answer"]) == ("uv" in fields)
    if with_time:
        assert result["answer"].startswith("北京现在是上午11点。")


# 改造后能查到的指标由模板写出（结论句在第五步由判断句补充），这里锁定事实和不支持提示，不调用总结模型。
@pytest.mark.parametrize("fields,product,data,body", [
    (["pollen", "temperature"], "weather", {"weather": {"temperature": 28}}, "大阪气温28℃。"),
    (["pollen", "air_quality"], "air_quality", {"air_quality": {"aqi": 2}}, "大阪空气质量尚可。"),
    (["pollen", "temperature", "air_quality"], "weather_and_air_quality",
     {"weather": {"temperature": 28}, "air_quality": {"aqi": 2}}, "大阪气温28℃，空气质量尚可。"),
    (["pollen", "uv", "temperature"], "weather", {"weather": {"temperature": 28}}, "大阪气温28℃。"),
    (["pollen", "alerts"], "weather", {"weather": {"temperature": 28, "condition_code": 801}}, "大阪少云。"),
])
def test_pollen_mixed_preserves_query_and_supported_data(monkeypatch, fields, product, data, body):
    query = "大阪花粉和这些天气指标怎么样，适合活动吗？"
    checked = validate_router_decision(json.dumps(multi_weather(requested_weather_fields=fields)), "zh-CN")
    assert not checked.errors
    assert legacy_decision_to_pick(checked.decision, "zh-CN")[1]["weather_data_type"] == product
    # 用户问了“适合活动吗”，只允许调用一次写判断句（timeweather.analysis），不允许旧的总结模型。
    scenes = []
    async def analysis_only(*args, scene=None, **kwargs):
        scenes.append(scene)
        assert scene == "timeweather.analysis"
        return '{"analysis": "适合安排户外活动。"}'
    monkeypatch.setattr(common_summary, "_summarize", analysis_only)
    data = {**data, "location": {"name": "大阪"}}
    result = asyncio.run(finish_answer("pollen-mixed", time.perf_counter(), query, "summary", "weather",
        "third_party_weather", data, "zh-CN", summary_options={"requested_weather_fields": fields}))
    assert result["answer"].startswith(body)
    assert "花粉情况查询暂不支持，你可以问我点别的。" in result["answer"]
    if set(fields) <= {"pollen", "uv", "alerts"}:
        # 只问了查不到的项：没有可判断的数据，不补判断句。
        assert scenes == []
    else:
        assert scenes == ["timeweather.analysis"] and result["answer"].endswith("适合安排户外活动。")
    assert result["answer"].count("花粉情况查询") == 1
    if "uv" in fields:
        assert result["answer"].count("紫外线指数查询") == 1
    if "alerts" in fields:
        assert result["answer"].count("暂时无法确认官方天气预警。") == 1


def test_pollen_air_quality_combination_fetches_air_product(monkeypatch):
    products = []
    async def provider(client, user_id, query, product, *args):
        products.append(product)
        assert product == "current_air_quality"
        return {"coord": {"lat": 39.9, "lon": 116.4}, "list": [{"dt": int(NOW.timestamp()),
                "main": {"aqi": 2}, "components": {"pm2_5": 10}}]}
    monkeypatch.setattr(capability, "_query_weather_provider", provider)
    result = asyncio.run(capability.get_weather(None, None, None, {"type": "current"}, "weather", "UTC+08:00", "zh-CN",
                         user_id="test-user", now=NOW, requested_fields=["pollen", "air_quality"]))
    assert result["air_quality"]["aqi"] == 2
    assert "weather" not in result
    assert products == ["current_air_quality"]
