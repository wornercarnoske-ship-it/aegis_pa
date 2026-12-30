from qa.model_fixtures import split_summary
"""固定本轮日期验证合同→执行→最终输出，不调用外部服务。"""

from aegis_pa.qa.orchestrator import pipeline
from qa.finish_support import _finish as finish_answer
from qa.finish_support import legacy_decision_to_pick
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.capabilities.timeweather import executor as tw_executor
from qa.model_fixtures import split_route
import asyncio
import json
from datetime import datetime, timezone

import pytest

from aegis_pa.qa.capabilities.timeweather.time_weather import _execute_time, TimeWeatherError
from aegis_pa.qa.capabilities.timeweather import time_weather

from aegis_pa.qa.service.model_gateway import ModelContentError
from qa.migration_validation import validate_router_decision
from aegis_pa.qa.capabilities.timeweather.templates import render_time
from aegis_pa.qa.capabilities.timeweather.time_render import time_summary_data


@pytest.fixture(autouse=True)
def identity_final_translation(monkeypatch):
    async def gate(text, language, *args, **kwargs):
        return text
    monkeypatch.setattr(postprocess, "translate", gate)


NOW = datetime(2026, 9, 14, 10, 50, tzinfo=timezone.utc)
LOCAL = {"type": "request_timezone"}
BEIJING = {"type": "named", "location": "Beijing,CN", "display_name": "北京"}


def payload(operation, **fields):
    value = dict(intent="time", freshness="current", data_dependency="none", route="time",
                 operation=operation, target_location=LOCAL, requested_fields=["date", "weekday"],
                 answer_language="zh-CN")
    value.update(fields)
    return value


def execute(value):
    validation = validate_router_decision(json.dumps(value), "zh-CN")
    assert not validation.errors, validation
    args = legacy_decision_to_pick(validation.decision, "zh-CN")[1]
    return asyncio.run(_execute_time(**args, request_timezone="UTC+08:00", language="zh-CN", now=NOW))


@pytest.mark.parametrize("operation,fields,expected", [
    ("calendar_dates", {"date_expressions": [{"type":"day_period","day_offset":35,"period":"all_day"}]}, ["2026年10月19日", "周一"]),
    ("calendar_dates", {"date_expressions": [{"type":"local_date","date":"2026-12-25","period":"all_day"}]}, ["2026年12月25日", "周五"]),
    ("calendar_dates", {"date_expressions": [{"type":"weekday_period","weekday":i,"week_offset":1,"period":"all_day"} for i in (1,5)]}, ["下周一是2026年9月21日", "下周五是2026年9月25日"]),
    ("calendar_dates", {"date_expressions": [{"type":"day_period","day_offset":1,"period":"all_day"}], "reminder_time":"08:10"}, ["2026年9月15日", "周二", "无法设置08:10"]),
    ("date_difference", {"date_expressions": [{"type":"current"},{"type":"local_date","date":"2026-10-01","period":"all_day"}], "requested_fields":["difference_days","date","weekday"]}, ["17天", "2026年10月1日", "周四"]),
])
def test_calendar_contract_to_answer(operation, fields, expected):
    answer = render_time(execute(payload(operation, **fields)), "zh-CN")
    assert all(part in answer for part in expected)


def test_过去日期差按距离输出正数():
    value = payload(
        "date_difference",
        date_expressions=[
            {"type": "current"},
            {"type": "local_date", "date": "2025-09-14", "period": "all_day"},
        ],
    )
    value["requested_fields"] = ["difference_days"]

    answer = render_time(execute(value), "zh-CN")

    # 2026-10-26 用户确认：目标日已经过去时直接说“已经过去N天”，天数仍写正数。
    assert answer == "2025年9月14日已经过去365天。"
    assert "-365" not in answer


@pytest.mark.parametrize("fields", [
    ["difference_days"],
    ["difference_days", "date"],
    ["difference_days", "weekday"],
    ["difference_days", "date", "weekday"],
])
def test_日期差字段支持天数日期星期任意组合(fields):
    value = payload(
        "date_difference",
        date_expressions=[
            {"type": "current"},
            {"type": "local_date", "date": "2026-10-01", "period": "all_day"},
        ],
        requested_fields=fields,
    )

    answer = render_time(execute(value), "zh-CN")

    assert "相差17天" in answer
    assert ("周四" in answer) == ("weekday" in fields)


@pytest.mark.parametrize("fields", [["date"], ["weekday"], ["date", "weekday"]])
def test_日历字段支持日期星期任意组合(fields):
    value = payload(
        "calendar_dates",
        date_expressions=[
            {"type": "local_date", "date": "2026-10-01", "period": "all_day"}
        ],
        requested_fields=fields,
    )

    answer = render_time(execute(value), "zh-CN")

    assert "2026年10月1日" in answer
    assert ("周四" in answer) == ("weekday" in fields)


@pytest.mark.parametrize("operation,fields,error", [
    ("date_difference", ["date"], "date_semantic_confirmation_required"),
    ("date_difference", ["difference_days", "utc_offset"], "operation_conflict"),
    ("calendar_dates", ["difference_days"], "date_semantic_confirmation_required"),
])
def test_日期操作拒绝不属于自己的字段组合(operation, fields, error):
    expressions = [{"type": "local_date", "date": "2026-10-01", "period": "all_day"}]
    if operation == "date_difference":
        expressions.insert(0, {"type": "current"})
    value = payload(operation, date_expressions=expressions, requested_fields=fields)

    assert error in validate_router_decision(
        json.dumps(value), "zh-CN").errors


def test_router重判current多余period后补全local_date缺失period(monkeypatch):
    outputs = [
        payload(
            "calendar_dates",
            date_expressions=[{"type": "current", "period": "all_day"}],
        ),
        payload(
            "calendar_dates",
            date_expressions=[{"type": "local_date", "date": "2025-09-14"}],
        ),
    ]
    calls = 0

    async def pick(*args, **kwargs):
        nonlocal calls
        result = outputs[calls]
        calls += 1
        return json.dumps(result)

    monkeypatch.setattr(time_weather, "_now_utc", lambda now: NOW)
    monkeypatch.setattr(pipeline, "_pick_route", split_route(pick))

    result = asyncio.run(
        pipeline.run(
            "去年今天是星期几？",
            response_mode="summary",
            timezone="UTC+08:00",
        )
    )

    assert calls == 2
    assert "2025年9月14日" in result["answer"]
    assert "周日" in result["answer"]


def _mock_router_outputs(monkeypatch, outputs):
    outputs = iter(outputs)
    repair_contexts = []

    async def pick(query, language, model_context, history, repair_context, request_now):
        repair_contexts.append(repair_context)
        output = next(outputs)
        return output if isinstance(output, str) else json.dumps(output)

    monkeypatch.setattr(time_weather, "_now_utc", lambda now: NOW)
    monkeypatch.setattr(pipeline, "_pick_route", split_route(pick))
    return repair_contexts


def test_router语义重判把英文周几从日期差改回日历(monkeypatch):
    wrong = payload(
        "date_difference",
        date_expressions=[
            {"type": "current"},
            {"type": "day_period", "day_offset": -365, "period": "all_day"},
        ],
    )
    wrong["requested_fields"] = ["difference_days"]
    correct = payload(
        "calendar_dates",
        date_expressions=[
            {"type": "local_date", "date": "2025-09-14", "period": "all_day"}
        ],
    )
    correct["requested_fields"] = ["weekday"]
    repair_contexts = _mock_router_outputs(monkeypatch, [wrong, correct])

    result = asyncio.run(
        pipeline.run(
            "what day of the week was it on this day last year",
            response_mode="summary",
            out_language="zh-CN",
            timezone="UTC+08:00",
        )
    )

    assert len(repair_contexts) == 2
    assert repair_contexts[0] is None
    assert repair_contexts[1]["errors"] == ["date_semantic_confirmation_required"]
    assert "2025年9月14日" in result["answer"]
    assert "周日" in result["answer"]
    assert "相差" not in result["answer"]


def test_正确calendar_dates不增加模型调用(monkeypatch):
    correct = payload(
        "calendar_dates",
        date_expressions=[
            {"type": "local_date", "date": "2025-09-14", "period": "all_day"}
        ],
    )
    correct["requested_fields"] = ["weekday"]
    repair_contexts = _mock_router_outputs(monkeypatch, [correct])

    result = asyncio.run(
        pipeline.run(
            "去年今天是星期几？",
            response_mode="summary",
            timezone="UTC+08:00",
        )
    )

    assert repair_contexts == [None]
    assert "周日" in result["answer"]


def test_真正日期差经过确认后仍然执行(monkeypatch):
    decision = payload(
        "date_difference",
        date_expressions=[
            {"type": "current"},
            {"type": "local_date", "date": "2026-10-01", "period": "all_day"},
        ],
    )
    decision["requested_fields"] = ["difference_days"]
    repair_contexts = _mock_router_outputs(monkeypatch, [decision, decision])

    result = asyncio.run(
        pipeline.run(
            "2026年10月1日距今天还有多少天？",
            response_mode="summary",
            timezone="UTC+08:00",
        )
    )

    assert len(repair_contexts) == 2
    assert "17天" in result["answer"]


def test_日期差与星期经过确认后一次回答完整(monkeypatch):
    first = payload(
        "date_difference",
        date_expressions=[
            {"type": "current"},
            {"type": "local_date", "date": "2026-10-01", "period": "all_day"},
        ],
    )
    first["requested_fields"] = ["difference_days"]
    confirmed = {**first, "requested_fields": ["difference_days", "weekday"]}
    repair_contexts = _mock_router_outputs(monkeypatch, [first, confirmed])

    async def unexpected_translation(*args, **kwargs):
        pytest.fail("程序已按目标语种渲染日期差，不应再调用后置模型")

    monkeypatch.setattr(postprocess, "translate", unexpected_translation)

    result = asyncio.run(
        pipeline.run(
            "2026年10月1日还有多少天，那天星期几？",
            response_mode="summary",
            timezone="UTC+08:00",
        )
    )

    assert len(repair_contexts) == 2
    assert "17天" in result["answer"]
    assert "周四" in result["answer"]


def test_日历误带日期差字段时重判成日期差(monkeypatch):
    wrong = payload(
        "calendar_dates",
        date_expressions=[
            {"type": "local_date", "date": "2026-10-01", "period": "all_day"}
        ],
        requested_fields=["date", "weekday", "difference_days"],
    )
    correct = payload(
        "date_difference",
        date_expressions=[
            {"type": "current"},
            {"type": "local_date", "date": "2026-10-01", "period": "all_day"},
        ],
        requested_fields=["difference_days", "date", "weekday"],
    )
    repair_contexts = _mock_router_outputs(monkeypatch, [wrong, correct])

    result = asyncio.run(
        pipeline.run(
            "国庆节是几号，还有多少天，那天是周几？",
            response_mode="summary",
            timezone="UTC+08:00",
        )
    )

    assert repair_contexts[1]["errors"] == ["date_semantic_confirmation_required"]
    assert "17天" in result["answer"]
    assert "周四" in result["answer"]


def test_日期差语义确认失败不回退第一次结果(monkeypatch):
    decision = payload(
        "date_difference",
        date_expressions=[
            {"type": "current"},
            {"type": "local_date", "date": "2026-10-01", "period": "all_day"},
        ],
    )
    decision["requested_fields"] = ["difference_days"]
    repair_contexts = _mock_router_outputs(monkeypatch, [decision, "not json"])

    with pytest.raises(ModelContentError):
        asyncio.run(
            pipeline.run(
                "2026年10月1日距今天还有多少天？",
                response_mode="summary",
                timezone="UTC+08:00",
            )
        )

    assert len(repair_contexts) == 2


def test_fractional_hours_survive_and_dependency_is_derived():
    value = payload("convert_time", source_location=LOCAL,
                    source_time={"type":"hour_offset","offset":3.5})
    value["data_dependency"] = "public"
    validation = validate_router_decision(json.dumps(value), "zh-CN")
    assert not validation.errors
    assert validation.decision.data_dependency == "none"
    assert validation.corrections == ["normalized:data_dependency:public->none"]
    assert execute(value)["time"] == "22:20"


@pytest.mark.parametrize(("offset", "expected_time"), [(60, "19:50"), (100, "20:30")])
def test_minute_offset_preserves_user_unit(offset, expected_time):
    value = payload("convert_time", source_location=LOCAL,
                    source_time={"type":"minute_offset","offset":offset})
    value["requested_fields"] = ["time"]
    data = execute(value)

    assert data["time"] == expected_time
    assert render_time(data, "zh-CN").startswith(f"再过{offset}分钟是")


@pytest.mark.parametrize("offset", [True, "3.5", float("nan"), float("inf"), 10000000])
def test_invalid_offset_still_rejected(offset):
    value = payload("convert_time", source_location=LOCAL, source_time={"type":"hour_offset","offset":offset})
    assert validate_router_decision(json.dumps(value), "zh-CN").errors


@pytest.mark.parametrize("operation,source_time,target,extra,expected", [
    ("convert_time", {"type":"weekday_time","weekday":5,"week_offset":0,"time":"21:00"}, "Los Angeles,US", {}, ["2026年9月18日", "周五", "早上6点"]),
    ("arrival_time", {"type":"day_time","day_offset":0,"time":"23:00"}, "New York City,US", {"duration_minutes":780,"duration_source":"user_provided","duration_text":"13小时"}, ["2026年9月15日", "周二", "凌晨0点"]),
])
def test_weekday_cannot_be_lost_or_rewritten(monkeypatch, operation, source_time, target, extra, expected):
    value = payload(operation, source_location=BEIJING, source_time=source_time, **extra)
    value.update(target_location={"type":"named","location":target,"display_name":{"Los Angeles,US":"洛杉矶","New York City,US":"纽约"}[target]}, requested_fields=["date","time"])
    data = execute(value)
    assert time_summary_data(data)["final_weekday"] == data["weekday"]

    async def forbidden(*args, **kwargs):
        raise AssertionError("computed time must not go through an LLM")

    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    result = asyncio.run(finish_answer("test", 0, "周几几点", "summary", "time", "datetime", data, "zh-CN"))
    assert all(part in result["answer"] for part in expected)
    assert result["route"] == "time" and result["data"] is None


def test_offset_arithmetic_and_range():
    value = payload("shift_utc_offset", offset_hours=6)
    value.update(target_location={"type":"fixed_offset","offset":"UTC+08:00"}, requested_fields=["utc_offset"])
    assert render_time(execute(value), "zh-CN") == "UTC+14:00。"
    value["offset_hours"] = 7
    with pytest.raises(TimeWeatherError, match="INVALID_ARGUMENT"):
        execute(value)


@pytest.mark.parametrize("language,weekday", [("zh-CN","周五"),("en-US","Friday"),("es-US","viernes"),("ja-JP","金曜日"),("fr-FR","vendredi")])
def test_localized_weekdays(language, weekday):
    data = execute(payload("calendar_dates", date_expressions=[{"type":"local_date","date":"2026-12-25","period":"all_day"}]))
    assert weekday in render_time(data, language)


@pytest.mark.parametrize("fields", [
    {"date_expressions":[]}, {"date_expressions":[{"type":"hour_offset","offset":3}]},
    {"date_expressions":[{"type":"current"}],"reminder_time":"25:10"},
    {"date_expressions":[{"type":"current"}],"weather_at":"source","requested_weather_fields":["temperature"]},
])
def test_calendar_rejects_invalid_shapes(fields):
    assert validate_router_decision(json.dumps(payload("calendar_dates", **fields)), "zh-CN").errors


def test_calendar_weather_uses_target_date_and_keeps_time_out_of_models(monkeypatch):
    value = payload("calendar_dates", date_expressions=[
        {"type":"weekday_period","weekday":1,"week_offset":1,"period":"all_day"}],
        weather_at="target", requested_weather_fields=["temperature"])
    value.update(target_location={"type":"named","location":"London,GB","display_name":"伦敦"},
                 requested_fields=["date","weekday","utc_offset"])
    seen = []

    async def pick(*args, **kwargs):
        return json.dumps(value)

    async def weather(lon, lat, location, expression, *args, **kwargs):
        seen.append(expression)
        return {"location":{"name":"London"},"weather":{"temperature":20,"unit":"°C"}}

    # 改造后时间和天气都由模板写出，总结和翻译压缩模型都不能被调用。
    async def forbidden(*args, **kwargs):
        raise AssertionError("time_weather template answer must not call models")

    monkeypatch.setattr(time_weather, "_now_utc", lambda now: NOW)
    monkeypatch.setattr(pipeline, "_pick_route", split_route(pick))
    monkeypatch.setattr(tw_executor, "get_weather", weather)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    monkeypatch.setattr(postprocess, "translate", forbidden)
    result = asyncio.run(pipeline.run("下周一去伦敦，天气和时差？", response_mode="summary", timezone="UTC+08:00"))
    assert seen == [{"type":"local_date","date":"2026-09-21","period":"all_day"}]
    assert "下周一是2026年9月21日" in result["answer"]
    assert "快7小时" in result["answer"]
    # 天气句用填参给的中文地名“伦敦”，气温来自天气数据。
    assert result["answer"].endswith("伦敦气温20℃。")


@pytest.mark.parametrize("language,name,expected", [
    ("zh-CN", "纽约", "纽约现在是早上6点50分。"),
    ("en-US", "New York", "It is now 06:50 in New York."),
    ("es-US", "Nueva York", "La hora actual en Nueva York es 06:50."),
    ("ja-JP", "ニューヨーク", "ニューヨークは現在6時50分です。"),
])
def test_localized_place_names_are_display_only_and_time_stays_fixed(monkeypatch, language, name, expected):
    value = payload("current_time")
    value.update(target_location={"type":"named", "location":"New York City,US", "display_name":name},
                 requested_fields=["time"], answer_language=language)
    validation = validate_router_decision(json.dumps(value), language)
    assert not validation.errors
    args = legacy_decision_to_pick(validation.decision, language)[1]
    data = asyncio.run(_execute_time(**args, request_timezone="UTC+08:00", language=language, now=NOW))
    assert data["target_iana_timezone"] == "America/New_York"
    assert data["local_datetime"] == "2026-09-14T06:50:00-04:00"

    async def forbidden(*args, **kwargs):
        raise AssertionError("display localization must not add a model call")

    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    result = asyncio.run(finish_answer("display", 0, "now", "summary", "time", "datetime", data, language))
    assert result["answer"] == expected
    if language == "es-US":
        assert render_time({**data, "requested_fields":["weekday"]}, language) == "En Nueva York es lunes."


def test_question_fields_choose_weekday_only_but_arrival_keeps_full_date():
    value = payload("convert_time", source_location=BEIJING,
                    source_time={"type":"weekday_time","weekday":5,"week_offset":0,"time":"21:00"})
    value.update(target_location={"type":"named","location":"Los Angeles,US","display_name":"洛杉矶"},
                 requested_fields=["weekday"])
    assert render_time(execute(value), "zh-CN") == "洛杉矶当地是周五。"
    value.update(operation="arrival_time", source_time={"type":"day_time","day_offset":0,"time":"23:00"},
                 duration_minutes=780, duration_source="user_provided", duration_text="13小时",
                 target_location={"type":"named","location":"New York City,US","display_name":"纽约"},
                 requested_fields=["weekday","time"])
    assert render_time(execute(value), "zh-CN") == "抵达纽约时，当地是2026年9月15日周二凌晨0点。"


def test_cross_day_time_only_retains_date_and_multi_city_keeps_localized_names():
    value = payload("convert_time", source_location=BEIJING,
                    source_time={"type":"day_time","day_offset":0,"time":"10:00"})
    value.update(target_location={"type":"named","location":"New York City,US","display_name":"纽约"},
                 requested_fields=["time"])
    assert render_time(execute(value), "zh-CN") == "纽约当地是2026年9月13日周日晚上10点。"
    value = payload("current_time")
    value.pop("target_location")
    value.update(target_locations=[BEIJING, {"type":"named","location":"New York City,US","display_name":"纽约"}],
                 requested_fields=["time"])
    assert render_time(execute(value), "zh-CN") == "北京现在是晚上6点50分。 纽约现在是早上6点50分。"


@pytest.mark.parametrize("display", [None, "", "  ", "纽约\n周二", 123, "x"*129])
def test_invalid_or_missing_time_display_name_is_rejected(display):
    value = payload("current_time")
    ref = {"type":"named", "location":"New York City,US"}
    if display is not None:
        ref["display_name"] = display
    value.update(target_location=ref, requested_fields=["time"])
    result = validate_router_decision(json.dumps(value), "zh-CN")
    assert "location_conflict" in result.errors
    assert any("display_name" in item["path"] for item in result.field_errors)


def test_relative_dates_and_offset_use_natural_localized_sentences():
    value = payload("calendar_dates", date_expressions=[
        {"type":"weekday_period","weekday":i,"week_offset":1,"period":"all_day"} for i in (1,5)])
    assert render_time(execute(value), "zh-CN") == "下周一是2026年9月21日，下周五是2026年9月25日。"
    value = payload("offset_difference", source_location=BEIJING)
    value.update(target_location={"type":"named","location":"Chicago,US","display_name":"芝加哥"},
                 requested_fields=["utc_offset"])
    assert render_time(execute(value), "zh-CN") == "北京比芝加哥快13小时。"


def test_missing_display_name_uses_existing_router_repair_once(monkeypatch):
    value = payload("current_time")
    value.update(target_location={"type":"named","location":"New York City,US"}, requested_fields=["time"])
    calls = []

    async def pick(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            value["target_location"]["display_name"] = "纽约"
        return json.dumps(value)

    async def forbidden(*args, **kwargs):
        raise AssertionError("time answer must skip final LLM stages")

    monkeypatch.setattr(time_weather, "_now_utc", lambda now: NOW)
    monkeypatch.setattr(pipeline, "_pick_route", split_route(pick))
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    result = asyncio.run(pipeline.run("纽约现在几点", response_mode="summary", out_language="zh-CN"))
    assert len(calls) == 2
    assert result["answer"] == "纽约现在是早上6点50分。"
