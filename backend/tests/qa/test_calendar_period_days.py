import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from aegis_pa.qa.capabilities.timeweather.executor import to_execution_params
from aegis_pa.qa.capabilities.timeweather.schema import TimeWeatherParams
from aegis_pa.qa.capabilities.timeweather.templates import TIME_TEXT, render_time
from aegis_pa.qa.capabilities.timeweather.time_weather import _execute_time
from aegis_pa.qa.capabilities.timeweather.validation import check


def make_params(period, fields, **extra):
    return TimeWeatherParams.model_validate({
        "intent": "time",
        "operation": "calendar_period_days",
        "target_location": {"type": "request_timezone"},
        "answer_language": "zh-CN",
        "calendar_period": period,
        "requested_fields": fields,
        **extra,
    })


REQUEST = SimpleNamespace(question="", history=[], processing_language="zh-CN",
                          context_dependency="standalone", router_intent="time")


@pytest.mark.parametrize("period, instant, start, end, total, remaining", [
    ({"type": "month_offset", "month_offset": 0}, "2026-11-27T07:00+00:00", "2026-11-01", "2026-11-30", 30, 3),
    ({"type": "month", "month": 11}, "2026-11-27T07:00+00:00", "2026-11-01", "2026-11-30", 30, 3),
    ({"type": "month", "month": 2, "year": 2024}, "2024-02-28T10:00+00:00", "2024-02-01", "2024-02-29", 29, 1),
    ({"type": "month", "month": 2, "year": 2025}, "2025-02-28T10:00+00:00", "2025-02-01", "2025-02-28", 28, 0),
    ({"type": "month", "month": 2, "year": 1900}, "2026-11-27T07:00+00:00", "1900-02-01", "1900-02-28", 28, 0),
    ({"type": "month", "month": 2, "year": 2000}, "2026-11-27T07:00+00:00", "2000-02-01", "2000-02-29", 29, 0),
    ({"type": "month_offset", "month_offset": 1}, "2026-12-31T07:00+00:00", "2027-01-01", "2027-01-31", 31, 31),
    ({"type": "week", "week_offset": 0}, "2026-11-27T07:00+00:00", "2026-11-23", "2026-11-29", 7, 2),
    ({"type": "week", "week_offset": 0}, "2026-11-29T08:00+00:00", "2026-11-23", "2026-11-29", 7, 0),
    ({"type": "week", "week_offset": 0}, "2026-11-29T17:00+00:00", "2026-11-30", "2026-12-06", 7, 6),
    ({"type": "week", "week_offset": 1}, "2026-12-31T07:00+00:00", "2027-01-04", "2027-01-10", 7, 7),
])
def test_period_uses_local_calendar(period, instant, start, end, total, remaining):
    params = make_params(period, ["total_days", "remaining_days"])
    assert not check(params, REQUEST)
    _, args = to_execution_params(params, "zh-CN")
    result = asyncio.run(_execute_time(**args, request_timezone="UTC+08:00", language="zh-CN",
                                       now=datetime.fromisoformat(instant)))
    assert (result["period_start"], result["period_end"]) == (start, end)
    assert (result["total_days"], result["remaining_days"]) == (total, remaining)


@pytest.mark.parametrize("language", TIME_TEXT)
def test_render_only_requested_metric_in_every_language(language):
    params = make_params({"type": "month", "month": 11, "year": 2026}, ["remaining_days"])
    _, args = to_execution_params(params, "zh-CN")
    result = asyncio.run(_execute_time(**args, request_timezone="UTC+08:00", language="zh-CN",
                                       now=datetime.fromisoformat("2026-11-29T09:00+00:00")))
    assert "total_days" not in result
    answer = render_time(result, language)
    assert answer and "30" not in answer and "duration-day" not in answer


def test_period_rejects_year_remaining_field():
    params = make_params({"type": "week", "week_offset": 0}, ["days_left_in_year"])
    assert "operation_conflict" in check(params, REQUEST)
