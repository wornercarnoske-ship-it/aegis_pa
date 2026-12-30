# timeweather 模块；六步职责见同目录 README，原位置：service/router.py 的天气时间分支及原校验/渲染模块。
"""天气时间的字段合同和原文证据校验；不负责重新判断用户语义。"""

import logging
import re

from aegis_pa.qa.language import normalize_language
from aegis_pa.qa.capabilities.timeweather.schema import (
    DayRangeExpression, TimeWeatherParams, _location_ref_key,
)
from aegis_pa.qa.capabilities.timeweather.time_weather import preserve_location_state
from aegis_pa.qa.capabilities.timeweather import templates

logger = logging.getLogger(__name__)


_TIME_BASE_FIELDS = frozenset({"intent"}) | {
    "operation",
    "target_location",
    "requested_fields",
    "answer_language",
}
TIME_OPERATION_FIELDS = {
    "current_time": _TIME_BASE_FIELDS,
    "timezone_offset": _TIME_BASE_FIELDS,
    "convert_time": _TIME_BASE_FIELDS | {"source_location", "source_time"},
    "offset_difference": _TIME_BASE_FIELDS | {"source_location"},
    "weekend": _TIME_BASE_FIELDS | {"week_offset"},
    "calendar_dates": _TIME_BASE_FIELDS | {"date_expressions"},
    "calendar_period_days": _TIME_BASE_FIELDS | {"calendar_period"},
    "date_difference": _TIME_BASE_FIELDS | {"date_expressions"},
    "shift_utc_offset": _TIME_BASE_FIELDS | {"offset_hours"},
    # 距离某时刻还有多久：source_time 放目标时刻（如今天24:00=明天00:00、明早7:20）
    "time_until": _TIME_BASE_FIELDS | {"source_time"},
    "arrival_time": _TIME_BASE_FIELDS
    | {
        "source_location", "source_time", "duration_source",
        "duration_minutes", "duration_text",
    },
}

FIXED_TIME_REQUESTED_FIELDS = {
    "timezone_offset": ("utc_offset",),
    "offset_difference": ("utc_offset",),
    "shift_utc_offset": ("utc_offset",),
    "weekend": ("date",),
    "time_until": ("duration",),
}


WEATHER_FIELDS = frozenset({
    "intent", "location", "weather_time", "requested_weather_fields", "answer_language",
})


def expected_fields(payload: dict) -> frozenset[str]:
    if payload.get("intent") == "weather":
        expected = WEATHER_FIELDS
        if "locations" in payload:
            expected = (expected - {"location"}) | {"locations"}
        if "weather_queries" in payload:
            expected = (WEATHER_FIELDS - {"location", "weather_time"}) | {"weather_queries"}
        if "weather_conditions" in payload:
            expected = expected | {"weather_conditions"}
        return expected
    expected = TIME_OPERATION_FIELDS.get(payload.get("operation"), _TIME_BASE_FIELDS)
    if payload.get("operation") == "current_time" and "target_locations" in payload:
        expected = (expected - {"target_location"}) | {"target_locations"}
    if "weather_at" in payload:
        expected = expected | {"weather_at", "requested_weather_fields"}
    if payload.get("operation") == "calendar_dates" and "reminder_time" in payload:
        expected = expected | {"reminder_time"}
    return expected


_LANGUAGE_ALIASES = {"zh": "zh-CN", "en": "en-US", "ja": "ja-JP", "ko": "ko-KR",
                     "es": "es-US", "fr": "fr-FR", "ar": "ar-SA"}


def _canonical_language(value):
    if not isinstance(value, str):
        return None
    if alias := _LANGUAGE_ALIASES.get(value.strip().lower()):
        return alias
    try:
        return normalize_language(value)
    except ValueError:
        return None


# 检查所问任务的地点、时段和指标是否匹配，并核对原话中的行程时长证据。
def check(params: TimeWeatherParams, request, semantic_confirmed: bool = False) -> list[str]:
    errors = []

    def add_error(code):
        if code not in errors:
            errors.append(code)

    payload = params.model_dump(exclude_unset=True)
    # needs_analysis、temperature_unit、clock_format 是可选标记，填不填都不影响字段组合检查。
    payload.pop("needs_analysis", None)
    payload.pop("temperature_unit", None)
    payload.pop("clock_format", None)
    if frozenset(payload) != expected_fields(payload):
        add_error("field_set_conflict")
    if params.intent == "weather":
        if params.weather_queries is not None:
            if params.location is not None or params.locations is not None or params.weather_time is not None:
                add_error("location_conflict")
            if len({item.model_dump_json() for item in params.weather_queries}) != len(params.weather_queries):
                add_error("time_expression_conflict")
        elif params.locations is not None:
            if (params.location is not None
                    or len({_location_ref_key(ref) for ref in params.locations}) != len(params.locations)):
                add_error("location_conflict")
        elif params.location is None:
            add_error("location_conflict")
        if params.weather_time is None and params.weather_queries is None:
            add_error("time_expression_conflict")
        weather_fields = params.requested_weather_fields or []
        if not weather_fields or len(weather_fields) != len(set(weather_fields)):
            add_error("requested_weather_fields_conflict")
        if "weather_conditions" in payload and params.weather_conditions is None:
            add_error("requested_weather_fields_conflict")
        selection = params.weather_time.selection if isinstance(params.weather_time, DayRangeExpression) else None
        if selection and params.weather_conditions:
            add_error("requested_weather_fields_conflict")
        for selection in [item for item in (selection, params.weather_conditions) if item is not None]:
            if selection.precipitation_probability_below is not None and "precipitation_probability" not in weather_fields:
                add_error("requested_weather_fields_conflict")
            if (selection.wind_speed_below_mps is not None or selection.prefer_light_wind) and not set(weather_fields) & {"wind", "wind_speed"}:
                add_error("requested_weather_fields_conflict")
        if params.weather_conditions:
            conditions = params.weather_conditions
            if not any((conditions.precipitation_probability_below is not None,
                        conditions.wind_speed_below_mps is not None, conditions.prefer_light_wind,
                        conditions.wind_gust_below is not None, conditions.require_no_alerts)):
                add_error("requested_weather_fields_conflict")
            if conditions.wind_gust_below is not None and not set(weather_fields) & {"wind", "wind_speed"}:
                add_error("requested_weather_fields_conflict")
            if conditions.require_no_alerts and "alerts" not in weather_fields:
                add_error("requested_weather_fields_conflict")
        if _canonical_language(params.answer_language) is None:
            add_error("answer_language_conflict")

    else:
        if params.operation is None:
            add_error("operation_conflict")
        if params.target_locations is not None:
            if (params.operation != "current_time" or params.target_location is not None
                    or params.weather_at is not None
                    or len({_location_ref_key(ref) for ref in params.target_locations}) != len(params.target_locations)):
                add_error("location_conflict")
        elif params.target_location is None:
            add_error("location_conflict")
        if _canonical_language(params.answer_language) is None:
            add_error("answer_language_conflict")
        fields = params.requested_fields or []
        if not 1 <= len(fields) <= 5 or len(fields) != len(set(fields)):
            add_error("requested_fields_conflict")
        if "daylight" in fields and params.operation != "current_time":
            add_error("requested_fields_conflict")
        # duration 只给 time_until；“今年第几天/还剩几天”只给单个日期的 calendar_dates
        if ("duration" in fields) != (params.operation == "time_until"):
            add_error("requested_fields_conflict")
        if set(fields) & {"day_of_year", "days_left_in_year"} and (
                params.operation != "calendar_dates" or len(params.date_expressions or []) != 1):
            add_error("requested_fields_conflict")
        source_type = getattr(params.source_time, "type", None)
        same_location = (
            params.source_location is not None
            and _location_ref_key(params.source_location)
            == _location_ref_key(params.target_location)
        )
        if params.operation == "timezone_offset":
            if tuple(fields) != FIXED_TIME_REQUESTED_FIELDS["timezone_offset"]:
                add_error("operation_conflict")
        elif params.operation in {"convert_time", "arrival_time"}:
            if params.source_location is None:
                add_error("location_conflict")
            if params.source_time is None:
                add_error("time_expression_conflict")
            elif source_type not in {
                "hour_offset",
                "minute_offset",
                "day_time",
                "weekday_time",
                "local_datetime",
                "absolute",
            }:
                add_error("operation_conflict")
        elif params.operation == "time_until":
            if (tuple(fields) != FIXED_TIME_REQUESTED_FIELDS["time_until"]
                    or source_type not in {"day_time", "weekday_time", "local_datetime", "absolute"}):
                add_error("operation_conflict")
        elif params.operation == "calendar_period_days":
            if params.calendar_period is None or not set(fields) <= {"total_days", "remaining_days"}:
                add_error("operation_conflict")
        elif set(fields) & {"total_days", "remaining_days"}:
            add_error("requested_fields_conflict")
        elif params.operation == "weekend":
            if params.week_offset is None or tuple(fields) != FIXED_TIME_REQUESTED_FIELDS["weekend"]:
                add_error("operation_conflict")
        elif params.operation in {"calendar_dates", "date_difference"}:
            expressions = params.date_expressions or []
            if (not expressions or any(
                ref.type not in {"current", "day_period", "weekday_period", "local_date", "month_offset", "holiday"}
                or getattr(ref, "period", "all_day") != "all_day" for ref in expressions
            )):
                add_error("operation_conflict")
            elif params.operation == "calendar_dates":
                if "difference_days" in fields:
                    add_error("date_semantic_confirmation_required")
                elif (not set(fields) <= {"date", "weekday", "utc_offset", "day_of_year", "days_left_in_year"}
                        or ("utc_offset" in fields and len(expressions) != 1)):
                    add_error("operation_conflict")
            elif params.operation == "date_difference":
                if "difference_days" not in fields:
                    add_error("date_semantic_confirmation_required")
                elif (len(expressions) != 2
                        or not set(fields) <= {"difference_days", "date", "weekday"}):
                    add_error("operation_conflict")
        elif params.operation == "shift_utc_offset":
            if params.offset_hours is None or tuple(fields) != FIXED_TIME_REQUESTED_FIELDS["shift_utc_offset"]:
                add_error("operation_conflict")
        if params.operation in {"calendar_dates", "date_difference", "shift_utc_offset"} and params.weather_at:
            if (params.operation != "calendar_dates" or params.weather_at != "target"
                    or len(params.date_expressions or []) != 1):
                add_error("operation_conflict")
        if params.operation == "arrival_time":
            if params.duration_minutes is None or params.duration_source is None:
                add_error("operation_conflict")
            elif params.duration_source == "user_provided":
                if not isinstance(params.duration_text, str) or not params.duration_text.strip():
                    add_error("operation_conflict")
            elif params.duration_text is not None:
                add_error("operation_conflict")
        if params.weather_at:
            weather_fields = params.requested_weather_fields or []
            if not weather_fields or len(weather_fields) != len(set(weather_fields)):
                add_error("requested_weather_fields_conflict")
            if set(weather_fields) & {"uv", "air_quality"}:
                add_error("requested_weather_fields_conflict")
        if "weather_at" in payload and params.weather_at is None:
            add_error("operation_conflict")
        if params.weather_at and (
            params.operation not in {"current_time", "convert_time", "arrival_time", "calendar_dates"}
            or (params.weather_at == "source" and params.source_location is None)
        ):
            add_error("operation_conflict")
        if params.operation == "offset_difference":
            if params.source_location is None:
                add_error("location_conflict")
            elif same_location or tuple(fields) != FIXED_TIME_REQUESTED_FIELDS["offset_difference"]:
                add_error("operation_conflict")

    if (request.context_dependency == "follow_up" and request.router_intent in {"time", "weather"}
            and params.intent != request.router_intent
            and not (params.intent == "time" and params.operation == "current_time"
                     and "daylight" in (params.requested_fields or []))):
        add_error("selected_intent_conflict")
    if not errors and _weekday_conflict(params, request.question):
        add_error("weekday_conflict")
    if not errors and not semantic_confirmed:
        add_error_code = _location_evidence_conflict(params, request)
        if add_error_code:
            add_error(add_error_code)
    if semantic_confirmed and any(
        ref is not None and ref.type == "named" and ref.location.casefold().strip() in {"utc", "gmt"}
        for ref in [params.source_location, params.target_location, *(params.target_locations or [])]
    ):
        add_error("named_zero_zone_conflict")
    if errors:
        return errors
    params.answer_language = request.processing_language
    refs = [params.location, params.source_location, params.target_location,
            *(params.locations or []), *(params.target_locations or []),
            *[item.location for item in params.weather_queries or []]]
    for ref in refs:
        if ref is not None and ref.type == "named":
            ref.location = preserve_location_state(ref.location, request.question, request.history)
    if (params.intent == "time" and params.operation == "arrival_time"
            and params.duration_source == "user_provided"
            and params.duration_text not in request.question):
        return ["duration_evidence_conflict"]
    # 日期差会决定是否回答天数差，合法结构也要在首次填参后独立确认。
    if (params.intent == "time" and params.operation == "date_difference"
            and not semantic_confirmed):
        return ["date_semantic_confirmation_required"]
    return errors


# ①重填时沿用旧参数修正说明，模型只改本能力参数。
def _mentioned_weekday(question: str) -> int | None:
    """用户原话里只提到一个星期几时，返回它的编号（1=周一…7=周日）；没提到或提到多个返回 None。
    星期名直接用各语言文件 TIME_WORDS 里的那一组（如西语 sábado、日语 土曜日），不另写词表。"""
    lowered = (question or "").lower()
    found = {index + 1 for words in templates.TIME_WORDS.values()
             for index, name in enumerate(words[0].split()) if name.lower() in lowered}
    return found.pop() if len(found) == 1 else None


# 用户写时差的样子：UTC+8、GMT-5、UTC+05:30
_OFFSET_IN_TEXT = re.compile(r"(?:UTC|GMT)\s*[+\-−]\s*\d", re.IGNORECASE)
_ZERO_ZONE_IN_TEXT = re.compile(r"(?<![A-Za-z])(?:UTC|GMT)(?![A-Za-z]|\s*[+\-−]\s*\d)", re.IGNORECASE)


def _location_evidence_conflict(params: TimeWeatherParams, request) -> str:
    """地点要有原文依据，只在第一次填参时检查；第二次照常放行，不因此多出 502。
    2026-10-28 回归：日文“北京時間の午後8時”被填成 Tokyo,JP；“北京時間にすると何時”被填成固定时差 UTC+09:00。
    - 固定时差：只有原话或历史里写了 UTC±/GMT± 才能用，说“北京时间”就要填地点北京；
    - 具体地点：展示名或查询名里的城市，至少有一个出现在原话或历史里。"""
    history = " ".join(f"{turn.get('question', '')} {turn.get('answer', '')}" for turn in (request.history or []))
    text = f"{request.question} {history}".casefold()
    refs = [params.location, params.source_location, params.target_location,
            *(params.locations or []), *(params.target_locations or []),
            *[item.location for item in params.weather_queries or []]]
    for ref in refs:
        if ref is None:
            continue
        # shift_utc_offset（“比北京时间快6小时”）按合同用固定时差表示基准时区，不查
        if ref.type == "named" and ref.location.casefold().strip() in {"utc", "gmt"}:
            return "named_zero_zone_conflict"
        if (ref.type == "fixed_offset" and params.operation != "shift_utc_offset"
                and not _OFFSET_IN_TEXT.search(text)
                and not (ref.offset in {"UTC+00:00", "UTC-00:00"} and _ZERO_ZONE_IN_TEXT.search(text))):
            return "fixed_offset_evidence_conflict"
        if ref.type == "named":
            # 查询名常带 “City” 后缀（New York City），用户只说 New York，去掉后缀再比
            city = ref.location.split(",")[0].strip().casefold().removesuffix(" city")
            display = (getattr(ref, "display_name", None) or "").casefold()
            # 天气地点的展示名可以不填；没填展示名、查询名又是英文时无法核对，直接放行
            if display and city not in text and display not in text:
                return "location_evidence_conflict"
    return ""


def _weekday_conflict(params: TimeWeatherParams, question: str) -> bool:
    """模型填的星期编号和原话里唯一的星期几对不上（如把 sábado 填成 7），就让它重填一次。"""
    mentioned = _mentioned_weekday(question)
    if mentioned is None:
        return False
    expressions = [params.weather_time, params.source_time, *(params.date_expressions or []),
                   *[item.weather_time for item in params.weather_queries or []]]
    weekdays = {expression.weekday for expression in expressions if getattr(expression, "weekday", None) is not None}
    return bool(weekdays) and weekdays != {mentioned}


REPAIR_ERROR_HINTS = {
    'named_zero_zone_conflict': "UTC 或 GMT 是固定时区，使用 fixed_offset 和 UTC+00:00，不作为城市查询。",
    'fixed_offset_evidence_conflict': "原话和历史里没有写 UTC/GMT 零偏移或 UTC±/GMT± 这样的时差，不能填 fixed_offset。用户说“北京时间/北京時間/베이징 시간/Beijing time”这类“某地时间”时，填该地的 named 地点（如 Beijing,CN）。",
    'location_evidence_conflict': "填写的地点在原话和历史里都找不到。地点只能来自用户原话或历史对话，不能按提问语言联想（日语提问不等于在东京）；用户没说地点时用 request_timezone/request_coordinates。请核对后重填。",
    'weekday_conflict': "填写的星期编号和用户原话里的星期几不一致。编号固定为：1=周一、2=周二、3=周三、4=周四、5=周五、6=周六、7=周日，所有语言相同（如 sábado/samedi/Samstag/土曜日 都是6）。请按原话重填。",
    'date_semantic_confirmation_required': "请独立确认并完整保留日期意图：询问相差/还有多少天时必须用date_difference且requested_fields含difference_days；另按原问题是否询问几号、星期几添加date、weekday，三者可组合，不能改成calendar_dates。未询问天数差、只问日期或星期才用calendar_dates。“last year/去年”本身不代表日期差。",
    'duration_evidence_conflict': "duration_source=user_provided 时，duration_text 必须原样引用 original_question 中的行程时长；原问题没有时长时改用 model_estimate，并令 duration_text=null。",
    'location_conflict': "location/source_location/target_location 必须使用当前 intent 允许的判别对象，不能为 null 或包含多余字段。time 的 named 地点必须同时有 location（标准查询名）和 display_name（answer_language 对应的地点显示名）；天气的 named 地点也要带 display_name。",
    'operation_conflict': "time operation、source_time 和源目标位置组合不符合合同；请按 System Prompt 对应场景重新输出。",
    'requested_fields_conflict': "requested_fields 必须包含 1-5 个不重复的 time、date、weekday、difference_days、utc_offset 或 daylight。",
    'requested_weather_fields_conflict': "requested_weather_fields 必须包含不重复的受支持天气信息类别，并且只保留回答原问题直接需要的类别。",
    'time_expression_conflict': "weather_time/source_time 必须使用 System Prompt 中定义的时间判别对象，并提供该类型的全部字段。day_range 只用于连续 2-16 天（day_count≥2），不能表达单日：单个时段用 day_period，日内起止区间用 day_time_range，同一天多个时段用 weather_queries 数组。",
}
