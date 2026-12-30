"""天气时间能力的真实参数合同；模型步骤使用本地固定响应。"""
import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from aegis_pa.qa.capabilities.base import CapabilityRequest
from aegis_pa.qa.capabilities.common.model_steps import fill_params
from aegis_pa.qa.capabilities.timeweather.capability import TimeWeatherCapability
from aegis_pa.qa.capabilities.timeweather.executor import to_execution_params
from aegis_pa.qa.capabilities.timeweather.schema import TimeWeatherParams
from aegis_pa.qa.capabilities.timeweather.validation import check
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelContentError


WEATHER = {
    'intent': 'weather', 'location': {'type': 'request_coordinates'},
    'weather_time': {'type': 'current'},
    'requested_weather_fields': ['temperature'], 'answer_language': 'zh-CN',
}
DATE_DIFFERENCE = {
    'intent': 'time', 'operation': 'date_difference',
    'target_location': {'type': 'request_timezone'},
    'date_expressions': [{'type': 'current'}, {'type': 'day_period', 'day_offset': 1, 'period': 'all_day'}],
    'requested_fields': ['difference_days'], 'answer_language': 'zh-CN',
}


def request(question='这里现在多少度？', **changes):
    value = CapabilityRequest(question=question, history=[], processing_language='zh-CN',
        response_mode='raw', provider=None, websearch_need_url=False,
        now=datetime(2026, 10, 21, 9, tzinfo=timezone.utc), user_id='contract-local',
        longitude=None, latitude=None, timezone='UTC+08:00', model_context=None,
        rid='contract-timeweather')
    return replace(value, **changes)


def model_outputs(monkeypatch, outputs):
    calls = []
    async def completion(**kwargs):
        calls.append(kwargs)
        value = outputs[len(calls)-1]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)))])
    monkeypatch.setattr(model_gateway, 'acompletion', completion)
    return calls


def test_参数模型拒绝其他能力和未知字段():
    for field in ('freshness', 'route', 'unknown'):
        with pytest.raises(ValidationError):
            TimeWeatherParams.model_validate({**WEATHER, field: 'current'})


def test_结构合法但混入其他时间操作字段仍拒绝():
    params = TimeWeatherParams.model_validate({**WEATHER, 'operation': 'current_time'})
    assert check(params, request()) == ['field_set_conflict']


def test_日期差必须独立确认一次且第二次保留天数差():
    params = TimeWeatherParams.model_validate(DATE_DIFFERENCE)
    assert check(params, request()) == ['date_semantic_confirmation_required']
    assert check(params, request(), semantic_confirmed=True) == []
    assert TimeWeatherCapability().validate(params, request(params_attempt=2)) == []


def test_原文时长证据必须来自本轮问题():
    params = TimeWeatherParams.model_validate({
        'intent': 'time', 'operation': 'arrival_time',
        'source_location': {'type': 'request_timezone'}, 'target_location': {'type': 'request_timezone'},
        'source_time': {'type': 'day_time', 'day_offset': 0, 'time': '16:00'},
        'duration_source': 'user_provided', 'duration_minutes': 720, 'duration_text': '12小时',
        'requested_fields': ['date', 'time'], 'answer_language': 'zh-CN',
    })
    assert check(params, request('16点出发，抵达几点')) == ['duration_evidence_conflict']
    assert check(params, request('16点出发，飞12小时，抵达几点')) == []


def test_当前问题明确州名会保留到第三方查询参数():
    params = TimeWeatherParams.model_validate({**WEATHER, 'location': {'type': 'named', 'location': 'Portland,US'}})
    assert check(params, request('What is the weather in Portland, Maine now?')) == []
    assert params.location.location == 'Portland,ME,US'
    route, args = to_execution_params(params, 'zh-CN')
    assert route == 'weather'
    # 天气地点新增可选的展示名 display_name（目标语种地名），填参没给时为 None。
    assert args['location'] == {'type': 'named', 'location': 'Portland,ME,US', 'display_name': None}
    assert args['requested_weather_fields'] == ['temperature']


def test_首次参数错误只重填一次(monkeypatch):
    invalid = {key: value for key, value in WEATHER.items() if key != 'location'}
    calls = model_outputs(monkeypatch, [{'result': 'params', 'params': invalid}, {'result': 'params', 'params': WEATHER}])
    result = asyncio.run(fill_params(TimeWeatherCapability(), request()))
    assert result.kind == 'params'
    assert isinstance(result.params, TimeWeatherParams)
    assert len(calls) == 2
    assert 'validation_errors' in calls[1]['messages'][1]['content']
    assert calls[0]['extra_headers']['X-Halliday-Scene'] == 'timeweather.params'


def test_两次结构错误保留模型合同失败(monkeypatch):
    calls = model_outputs(monkeypatch, [{'result': 'params', 'params': {}}, {'result': 'params', 'params': {}}])
    with pytest.raises(ModelContentError):
        asyncio.run(fill_params(TimeWeatherCapability(), request()))
    assert len(calls) == 2


@pytest.mark.parametrize("model_params,question,intent,fields", [
    ({"intent": "time", "operation": "weekend", "target_location": {"type": "request_timezone"}, "week_offset": 1},
     "下周末是几号？", "time", ["date"]),
    ({"intent": "time", "operation": "time_until", "target_location": {"type": "request_timezone"},
      "source_time": {"type": "day_time", "day_offset": 0, "time": "21:00"}},
     "离今晚九点还有多久？", "time", ["duration"]),
    ({"intent": "weather", "location": {"type": "request_coordinates"},
      "weather_time": {"type": "current"}, "requested_weather_fields": ["temperature"]},
     "这里现在多少度？", "weather", ["temperature"]),
])
def test_简化填参按同一合同执行(monkeypatch, model_params, question, intent, fields):
    calls = model_outputs(monkeypatch, [{"result": "params", "params": model_params}])
    result = asyncio.run(fill_params(TimeWeatherCapability(), request(question)))
    assert result.params.intent == intent
    assert result.params.answer_language == "zh-CN"
    assert (result.params.requested_fields or result.params.requested_weather_fields) == fields
    assert len(calls) == 1


@pytest.mark.parametrize("重复地点", [False, True])
def test_同城多时段共享地点可一次通过填参(monkeypatch, 重复地点):
    beijing = {"type": "named", "location": "Beijing,CN", "display_name": "北京"}
    queries = [
        {"weather_time": {"type": "day_period", "day_offset": 1, "period": period}}
        for period in ("morning", "night")
    ]
    if 重复地点:
        queries = [{**query, "location": beijing} for query in queries]
    params = {"intent": "weather", "location": beijing, "weather_queries": queries,
              "requested_weather_fields": ["precipitation"]}
    calls = model_outputs(monkeypatch, [{"result": "params", "params": params}])

    result = asyncio.run(fill_params(TimeWeatherCapability(), request("北京明天上午晚上分别会不会下雨？")))
    route, args = to_execution_params(result.params, "zh-CN")

    assert route == "weather"
    assert args["weather_queries"] == [{**query, "location": beijing} for query in queries]
    assert len(calls) == 1


@pytest.mark.parametrize("question,with_threshold", [
    ("北京未来三天哪一天适合去野餐？", False),
    ("北京未来三天哪一天适合去野餐？降雨概率要低于30%。", True),
])
def test_野餐填参忽略多余字段并处理指标依赖(monkeypatch, question, with_threshold):
    params = {
        "intent": "weather", "location": {"type": "named", "location": "Beijing,CN", "display_name": "北京"},
        "weather_time": {"type": "day_range", "day_offset": 0, "day_count": 3, "period": "all_day",
                         "selection": {"precipitation_probability_below": 0.3, "prefer_light_wind": True}},
        "requested_weather_fields": ["condition", "temperature", "precipitation", "wind_speed", "wind_speed"],
        "explanation": "ignore this",
    }
    calls = model_outputs(monkeypatch, [{"result": "params", "params": params}])
    result = asyncio.run(fill_params(TimeWeatherCapability(), request(question)))
    assert len(calls) == 1
    assert result.params.weather_time.day_count == 3
    assert result.params.requested_weather_fields.count("wind_speed") == 1
    assert (result.params.weather_time.selection is not None) == with_threshold
    assert ("precipitation_probability" in result.params.requested_weather_fields) == with_threshold
    if not with_threshold:
        assert result.params.needs_analysis


def test_野餐追问明确给出概率上限时恢复模型漏填的条件(monkeypatch):
    params = {
        **WEATHER, "location": {"type": "named", "location": "Beijing,CN", "display_name": "北京"},
        "weather_time": {"type": "day_range", "day_offset": 0, "day_count": 3, "period": "all_day"},
    }
    question = "北京未来三天哪一天适合去野餐？降雨概率要低于20%。"
    calls = model_outputs(monkeypatch, [{"result": "params", "params": params}])
    result = asyncio.run(fill_params(TimeWeatherCapability(), request(question)))
    assert result.params.weather_time.selection.precipitation_probability_below == 0.2
    assert "precipitation_probability" in result.params.requested_weather_fields
    assert len(calls) == 1


def test_多城市各查时段仍保留逐项地点且拒绝冲突的共享地点(monkeypatch):
    beijing = {"type": "named", "location": "Beijing,CN", "display_name": "北京"}
    shanghai = {"type": "named", "location": "Shanghai,CN", "display_name": "上海"}
    queries = [
        {"location": beijing, "weather_time": {"type": "day_period", "day_offset": 1, "period": "morning"}},
        {"location": shanghai, "weather_time": {"type": "day_period", "day_offset": 1, "period": "night"}},
    ]
    params = {"intent": "weather", "weather_queries": queries, "requested_weather_fields": ["precipitation"]}
    calls = model_outputs(monkeypatch, [
        {"result": "params", "params": {**params, "location": beijing}},
        {"result": "params", "params": params},
    ])

    result = asyncio.run(fill_params(TimeWeatherCapability(), request("北京明天上午和上海明天晚上分别会不会下雨？")))
    route, args = to_execution_params(result.params, "zh-CN")

    assert route == "weather"
    assert args["weather_queries"] == queries
    assert len(calls) == 2
    assert "field_set_conflict" in calls[1]["messages"][1]["content"]


@pytest.mark.parametrize("weather_fields", [["daylight"], ["daylight", "time"], None])
def test_当前昼夜可以纠正误选天气的追问(monkeypatch, weather_fields):
    sydney = {"type": "named", "location": "Sydney,AU", "display_name": "悉尼"}
    time = {"intent": "time", "operation": "current_time", "target_location": sydney,
            "requested_fields": ["daylight", "time"]}
    model_params = time if weather_fields is None else {
        "intent": "weather", "location": sydney, "weather_time": {"type": "current"},
        "requested_weather_fields": weather_fields, "needs_analysis": True,
    }
    calls = model_outputs(monkeypatch, [{"result": "params", "params": model_params}])
    lookup = request("悉尼现在天黑了吗？", router_intent="weather", context_dependency="follow_up")

    result = asyncio.run(fill_params(TimeWeatherCapability(), lookup))
    route, args = to_execution_params(result.params, "zh-CN")

    assert route == "time"
    assert args["target_location"] == sydney
    assert args["requested_fields"] == ["daylight", "time"]
    assert not result.params.needs_analysis
    assert len(calls) == 1


def test_昼夜修正不丢弃其他天气指标且普通时间仍保留追问校验():
    capability = TimeWeatherCapability()
    paris = {"type": "named", "location": "Paris,FR", "display_name": "巴黎"}
    lookup = request("巴黎现在天黑了吗，气温多少？", router_intent="weather", context_dependency="follow_up")
    mixed_weather = {**WEATHER, "location": paris, "requested_weather_fields": ["daylight", "temperature"]}
    with pytest.raises(ValidationError):
        TimeWeatherParams.model_validate(capability.prepare_model_params(mixed_weather, lookup))

    clock = TimeWeatherParams.model_validate({
        "intent": "time", "operation": "current_time", "target_location": paris,
        "requested_fields": ["time"], "answer_language": "zh-CN",
    })
    assert capability.validate(clock, lookup) == ["selected_intent_conflict"]


def test_明确提供的错误参数仍要求重填(monkeypatch):
    params = {"intent": "time", "operation": "weekend", "target_location": {"type": "request_timezone"},
              "week_offset": 1, "requested_fields": ["weekday"]}
    calls = model_outputs(monkeypatch, [{"result": "params", "params": item} for item in (
        params, {key: value for key, value in params.items() if key != "requested_fields"},
    )])
    result = asyncio.run(fill_params(TimeWeatherCapability(), request("下周末是几号？")))
    assert result.params.requested_fields == ["date"]
    assert len(calls) == 2


def test_月份剩余天数承接最近用户的周期而不是更早天气(monkeypatch):
    history = [
        {"question": "这周北京天气怎么样？", "answer": "本周北京晴。"},
        {"question": "这个月一共有几天？", "answer": "这个月一共30天。"},
    ]
    params = {"intent": "time", "operation": "calendar_period_days",
              "target_location": {"type": "request_timezone"},
              "calendar_period": {"type": "week", "week_offset": 0},
              "requested_fields": ["remaining_days"]}
    calls = model_outputs(monkeypatch, [{"result": "params", "params": params}])
    lookup = request("那还剩几天？", history=history, router_intent="time", context_dependency="follow_up")

    result = asyncio.run(fill_params(TimeWeatherCapability(), lookup))

    assert result.params.calendar_period.model_dump() == {"type": "month_offset", "month_offset": 0}
    assert result.params.requested_fields == ["remaining_days"]
    assert len(calls) == 1


@pytest.mark.parametrize("previous,question,expected", [
    (["从现在起 75 分钟后是几点？"], "再往后 20 分钟呢？", 95),
    (["从现在起1小时后是几点？", "再加10分钟呢？"], "再往后 20 分钟呢？", 90),
    (["从现在起 75 分钟后是几点？"], "改成从现在起20分钟，是几点？", 20),
    (["从现在起 75 分钟后是几点？", "今天几号？"], "再往后 20 分钟呢？", 20),
])
def test_明确追加才使用连续用户问题累计时长(monkeypatch, previous, question, expected):
    params = {"intent": "time", "operation": "convert_time",
              "source_location": {"type": "request_timezone"}, "target_location": {"type": "request_timezone"},
              "source_time": {"type": "minute_offset", "offset": 20}, "requested_fields": ["time"]}
    calls = model_outputs(monkeypatch, [{"result": "params", "params": params}])
    lookup = request(question, history=[{"question": item, "answer": ""} for item in previous],
                     context_dependency="follow_up", router_intent="time",
                     resolved_question="从现在起20分钟后是几点？")

    result = asyncio.run(fill_params(TimeWeatherCapability(), lookup))

    assert result.params.source_time.offset == expected
    assert len(calls) == 1


@pytest.mark.parametrize('output,kind', [
    ({'result': 'clarification', 'answer': '想查哪个城市？'}, 'clarification'),
    ({'result': 'not_mine'}, 'not_mine'),
])
def test_反问和不归本能力出口不执行天气(monkeypatch, output, kind):
    calls = model_outputs(monkeypatch, [output])
    assert asyncio.run(fill_params(TimeWeatherCapability(), request())).kind == kind
    assert len(calls) == 1


def test_工具合同只描述能力不自动注册MCP():
    from aegis_pa.qa.capabilities.timeweather.tool import tool_spec
    capability = TimeWeatherCapability()
    assert tool_spec(capability) == {'name': 'timeweather', 'description': capability.description,
                                    'inputSchema': TimeWeatherParams.model_json_schema()}


def test_needs_analysis不影响字段组合_时间题保留判断标记():
    # 天气题带 needs_analysis 仍是合法字段组合，并原样保留。
    weather = TimeWeatherParams.model_validate({**WEATHER, 'needs_analysis': True})
    assert check(weather, request('北京现在适合出门吗')) == []
    assert weather.needs_analysis is True
    # 时间题填了 true（如“是不是要迟到了”）：合法并保留，答案环节据此补一句判断（2026-10-29 起）。
    time_params = TimeWeatherParams.model_validate({
        'intent': 'time', 'operation': 'current_time',
        'target_location': {'type': 'named', 'location': 'Tokyo,JP', 'display_name': '东京'},
        'requested_fields': ['time'], 'answer_language': 'zh-CN', 'needs_analysis': True,
    })
    assert check(time_params, request('东京现在几点，我九点上班会不会迟到')) == []
    assert time_params.needs_analysis is True


@pytest.mark.parametrize("question,weekday,expected", [
    ("¿Qué tiempo hará en Tokio el próximo sábado?", 7, ["weekday_conflict"]),   # 第六轮实测：sábado 被填成 7
    ("¿Qué tiempo hará en Tokio el próximo sábado?", 6, []),
    ("东京下周六天气怎么样？", 6, []),
    ("Wie wird das Wetter in Tokio nächsten Samstag?", 7, ["weekday_conflict"]),
    ("周一到周五哪天适合跑步？", 3, []),   # 原话提到多个星期几时不核对
])
def test_星期编号和原话里的星期几必须一致(question, weekday, expected):
    params = TimeWeatherParams.model_validate({**WEATHER, 'location': {'type': 'named', 'location': 'Tokyo,JP', 'display_name': 'Tokio'},
                                               'weather_time': {'type': 'weekday_period', 'weekday': weekday, 'week_offset': 1, 'period': 'all_day'}})
    # 这里只测星期核对；地点来源检查（地点要在原话里出现）另有测试，用重填时的放行状态跳过它
    assert check(params, request(question), semantic_confirmed=True) == expected
