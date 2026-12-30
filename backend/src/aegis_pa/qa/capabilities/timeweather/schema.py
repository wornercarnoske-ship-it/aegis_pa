# timeweather 模块；六步职责见同目录 README，原位置：service/router.py 的天气时间分支及原校验/渲染模块。
"""天气时间能力的严格参数与第三方适配共用时间类型。"""

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_FIXED_OFFSET_PATTERN = re.compile(r"^UTC([+-])(\d{2}):(\d{2})$")
_CLOCK_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_LOCAL_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LOCAL_DATETIME_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d$"
)
_ABSOLUTE_DATETIME_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d[+-]\d{2}:\d{2}$"
)


def _validate_fixed_offset(value: str) -> str:
    match = _FIXED_OFFSET_PATTERN.fullmatch(value)
    if not match:
        raise ValueError("fixed offset 必须是 UTC±HH:MM")
    hours, minutes = int(match.group(2)), int(match.group(3))
    if hours > 14 or minutes > 59 or (hours == 14 and minutes):
        raise ValueError("fixed offset 超出合法范围")
    return value


def _location_ref_key(ref) -> tuple:
    if isinstance(ref, NamedLocationRef):
        return ("named", ref.location.casefold())
    if isinstance(ref, FixedOffsetRef):
        match = _FIXED_OFFSET_PATTERN.fullmatch(ref.offset)
        minutes = int(match.group(2)) * 60 + int(match.group(3))
        return ("fixed_offset", -minutes if match.group(1) == "-" else minutes)
    return (getattr(ref, "type", None),)


class _StrictObject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _CurrentPlaceRef(_StrictObject):
    # “用户所在地”由定位决定，不需要展示名。模型偶尔会多写 display_name（如“Deutschland”“Aqui”），
    # 这里直接丢掉再校验，避免整次填参因为一个没用的字段失败（2026-10-25 真实测试中导致过 502）。
    @model_validator(mode="before")
    @classmethod
    def _drop_display_name(cls, value):
        if isinstance(value, dict) and "display_name" in value:
            value = {key: item for key, item in value.items() if key != "display_name"}
        return value


class RequestCoordinatesRef(_CurrentPlaceRef):
    type: Literal["request_coordinates"]


class RequestTimezoneRef(_CurrentPlaceRef):
    type: Literal["request_timezone"]


class NamedLocationRef(_StrictObject):
    type: Literal["named"]
    location: str = Field(min_length=1, max_length=128)

    @field_validator("location")
    @classmethod
    def _strip_location(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("location 不能为空")
        return value


class FixedOffsetRef(_StrictObject):
    type: Literal["fixed_offset"]
    offset: str

    @field_validator("offset")
    @classmethod
    def _validate_offset(cls, value: str) -> str:
        return _validate_fixed_offset(value)


class TimeNamedLocationRef(NamedLocationRef):
    # 查找标识与展示名分离；展示名不参与城市匹配和时间计算。
    display_name: str = Field(min_length=1, max_length=128)

    @field_validator("display_name")
    @classmethod
    def _strip_display_name(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("display_name 必须是非空的单行地点名称")
        return value


class CurrentTimeExpression(_StrictObject):
    type: Literal["current"]


class HourOffsetExpression(_StrictObject):
    type: Literal["hour_offset"]
    offset: int | float = Field(allow_inf_nan=False, ge=-876000, le=876000)


class MinuteOffsetExpression(_StrictObject):
    type: Literal["minute_offset"]
    offset: int | float = Field(allow_inf_nan=False, ge=-52560000, le=52560000)


class DayPeriodExpression(_StrictObject):
    type: Literal["day_period"]
    day_offset: int
    period: Literal["all_day", "early_morning", "morning", "afternoon", "night"]


class DayTimeExpression(_StrictObject):
    type: Literal["day_time"]
    day_offset: int
    time: str

    @field_validator("time")
    @classmethod
    def _validate_time(cls, value: str) -> str:
        if not _CLOCK_PATTERN.fullmatch(value):
            raise ValueError("time 必须是 HH:MM")
        return value


class DayTimeRangeExpression(_StrictObject):
    type: Literal["day_time_range"]
    day_offset: int
    start_time: str
    end_time: str

    @field_validator("start_time", "end_time")
    @classmethod
    def _validate_time(cls, value: str) -> str:
        if not _CLOCK_PATTERN.fullmatch(value):
            raise ValueError("time 必须是 HH:MM")
        return value

    @model_validator(mode="after")
    def _validate_order(self):
        if self.start_time >= self.end_time:
            raise ValueError("start_time 必须早于 end_time")
        return self


class WeatherSelection(_StrictObject):
    precipitation_probability_below: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    wind_speed_below_mps: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    prefer_light_wind: bool = False


class WeatherConditions(WeatherSelection):
    wind_gust_below: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    wind_gust_unit: Literal["m/s", "km/h"] = "km/h"
    require_no_alerts: bool = False


class DayRangeExpression(_StrictObject):
    type: Literal["day_range"]
    day_offset: int = Field(ge=0, le=15)
    day_count: int = Field(ge=2, le=16)
    period: Literal["all_day", "early_morning", "morning", "afternoon", "night"]
    selection: WeatherSelection | None = None


class WeekendExpression(_StrictObject):
    # “这周末/下周末”：模型只说是哪个周末，周六、周日是哪天由程序按当地日期算，已经过去的那天自动跳过。
    # 例：周日问“这周末”，周六已过，只查周日；周一问“这周末”，查这周六、周日。
    type: Literal["weekend"]
    week_offset: int = Field(ge=0, le=2)
    period: Literal["all_day", "early_morning", "morning", "afternoon", "night"]


class CalendarWeekExpression(_StrictObject):
    type: Literal["calendar_week"]
    week_offset: Literal[0, 1]
    period: Literal["all_day", "early_morning", "morning", "afternoon", "night"]


# 模型填英文星期名（如 "wednesday"），程序换算成编号 1=周一…7=周日，不让模型自己数。
# 2026-10-28 回归：“纽约周三下午4点”被模型填成 weekday=4（周四），英日韩三种语言全错。
# 内部计算和已有测试仍用编号，所以编号照样接受。
WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class _WeekdayExpression(_StrictObject):
    @model_validator(mode="before")
    @classmethod
    def _weekday_name_to_number(cls, value):
        if isinstance(value, dict) and isinstance(value.get("weekday"), str):
            name = value["weekday"].strip().lower()
            if name in WEEKDAY_NAMES:
                value = {**value, "weekday": WEEKDAY_NAMES.index(name) + 1}
        return value


class WeekdayPeriodExpression(_WeekdayExpression):
    type: Literal["weekday_period"]
    weekday: int = Field(ge=1, le=7)
    week_offset: int
    period: Literal["all_day", "early_morning", "morning", "afternoon", "night"]


class WeekdayTimeExpression(_WeekdayExpression):
    type: Literal["weekday_time"]
    weekday: int = Field(ge=1, le=7)
    week_offset: int
    time: str

    @field_validator("time")
    @classmethod
    def _validate_time(cls, value: str) -> str:
        if not _CLOCK_PATTERN.fullmatch(value):
            raise ValueError("time 必须是 HH:MM")
        return value


class LocalDateExpression(_StrictObject):
    type: Literal["local_date"]
    date: str
    period: Literal["all_day", "early_morning", "morning", "afternoon", "night"]

    @field_validator("date")
    @classmethod
    def _validate_date(cls, value: str) -> str:
        if not _LOCAL_DATE_PATTERN.fullmatch(value):
            raise ValueError("date 必须是 YYYY-MM-DD")
        datetime.strptime(value, "%Y-%m-%d")
        return value


class MonthOffsetExpression(_StrictObject):
    # “下个月的今天/三个月后的今天”：只说往后（负数往前）推几个月，日期由程序按月份推算。
    # 目标月份没有这一天（如1月31日的下个月）时取该月最后一天，并在答案里说明。
    type: Literal["month_offset"]
    month_offset: int = Field(ge=-120, le=120)


class CalendarMonthExpression(_StrictObject):
    type: Literal["month"]
    month: int = Field(ge=1, le=12)
    year: int | None = Field(default=None, ge=1, le=9999)


class CalendarWeekPeriod(_StrictObject):
    type: Literal["week"]
    week_offset: Literal[-1, 0, 1]


CalendarPeriod = Annotated[
    MonthOffsetExpression | CalendarMonthExpression | CalendarWeekPeriod,
    Field(discriminator="type"),
]


# 程序能算日期的节日清单；清单外的节日模型不能自己编日期。
HOLIDAY_NAMES = (
    "new_year", "valentines_day", "labor_day", "national_day", "halloween", "christmas",
    "thanksgiving_us", "mothers_day", "fathers_day",
    "chinese_new_years_eve", "spring_festival", "lantern_festival", "dragon_boat_festival",
    "qixi_festival", "mid_autumn_festival", "double_ninth_festival", "qingming",
)


class HolidayExpression(_StrictObject):
    # 节日：模型只选节日名和年份（没说年份填 null，程序取今天或之后最近的一次），日期由程序算。
    # 2026-10-28 回归：“2027年春节”被模型猜成2月12日、16日、17日（实际2月6日），“元旦”被填成12月31日。
    type: Literal["holiday"]
    name: Literal[HOLIDAY_NAMES]
    year: int | None = Field(default=None, ge=1901, le=2099)


class LocalDateTimeExpression(_StrictObject):
    type: Literal["local_datetime"]
    datetime: str

    @field_validator("datetime")
    @classmethod
    def _validate_datetime(cls, value: str) -> str:
        if not _LOCAL_DATETIME_PATTERN.fullmatch(value):
            raise ValueError("local datetime 必须不带时区")
        datetime.fromisoformat(value)
        return value


class AbsoluteDateTimeExpression(_StrictObject):
    type: Literal["absolute"]
    datetime: str

    @field_validator("datetime")
    @classmethod
    def _validate_datetime(cls, value: str) -> str:
        if not _ABSOLUTE_DATETIME_PATTERN.fullmatch(value):
            raise ValueError("absolute datetime 必须带固定偏移")
        _validate_fixed_offset(f"UTC{value[-6:]}")
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError("absolute datetime 必须带固定偏移")
        return value


class WeatherNamedLocationRef(NamedLocationRef):
    # 天气答案由模板直接写成目标语种，不再经过翻译，所以地点要带一个目标语种的展示名。
    # 例：location="Beijing,CN" 用来查询，display_name="北京" 用来写进中文答案。
    # 可选：模型漏写时答案退回用查询名，不因为少一个展示名让整次填参失败。
    display_name: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("display_name")
    @classmethod
    def _strip_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("display_name 必须是非空的单行地点名称")
        return value


WeatherLocationRef = Annotated[
    RequestCoordinatesRef | WeatherNamedLocationRef,
    Field(discriminator="type"),
]
TimeLocationRef = Annotated[
    RequestTimezoneRef | TimeNamedLocationRef | FixedOffsetRef,
    Field(discriminator="type"),
]
TemporalExpression = Annotated[
    CurrentTimeExpression
    | HourOffsetExpression
    | MinuteOffsetExpression
    | DayPeriodExpression
    | DayTimeExpression
    | WeekdayPeriodExpression
    | WeekdayTimeExpression
    | LocalDateExpression
    | LocalDateTimeExpression
    | AbsoluteDateTimeExpression,
    Field(discriminator="type"),
]


# 日期题（calendar_dates、date_difference）专用：比共用时间对象多了“几个月后”和“节日”，天气不用这两种。
DateExpression = Annotated[
    CurrentTimeExpression
    | HourOffsetExpression
    | MinuteOffsetExpression
    | DayPeriodExpression
    | DayTimeExpression
    | WeekdayPeriodExpression
    | WeekdayTimeExpression
    | LocalDateExpression
    | LocalDateTimeExpression
    | AbsoluteDateTimeExpression
    | MonthOffsetExpression
    | HolidayExpression,
    Field(discriminator="type"),
]


WeatherQueryTemporalExpression = Annotated[
    TemporalExpression | DayTimeRangeExpression | CalendarWeekExpression,
    Field(discriminator="type"),
]
WeatherTemporalExpression = Annotated[
    TemporalExpression | DayTimeRangeExpression | DayRangeExpression | WeekendExpression | CalendarWeekExpression,
    Field(discriminator="type"),
]


class WeatherQuery(_StrictObject):
    location: WeatherLocationRef
    weather_time: WeatherQueryTemporalExpression


class TimeWeatherParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    intent: Literal["weather", "time"]
    answer_language: str | None = None
    location: WeatherLocationRef | None = None
    locations: list[WeatherLocationRef] | None = Field(default=None, min_length=2, max_length=6)
    weather_queries: list[WeatherQuery] | None = Field(default=None, min_length=2, max_length=6)
    weather_time: WeatherTemporalExpression | None = None
    weather_conditions: WeatherConditions | None = None
    requested_weather_fields: list[
        Literal[
            "condition",
            "temperature",
            "feels_like",
            "precipitation",
            "precipitation_probability",
            "precipitation_amount",
            "wind",
            "wind_speed",
            "wind_direction",
            "humidity",
            "pressure",
            "visibility",
            "cloudiness",
            "sunrise",
            "sunset",
            "uv",
            "pollen",
            "alerts",
            "air_quality",
        ]
    ] | None = None
    operation: Literal[
        "current_time", "timezone_offset", "convert_time", "offset_difference", "weekend", "arrival_time",
        "calendar_dates", "date_difference", "shift_utc_offset", "time_until", "calendar_period_days"
    ] | None = None
    source_location: TimeLocationRef | None = None
    target_location: TimeLocationRef | None = None
    target_locations: list[TimeLocationRef] | None = Field(default=None, min_length=2, max_length=6)
    source_time: TemporalExpression | None = None
    requested_fields: list[
        # day_of_year=今年第几天，days_left_in_year=今年还剩几天，duration=距离某时刻还有多久（time_until 用）
        Literal["time", "date", "weekday", "difference_days", "utc_offset", "daylight",
                "day_of_year", "days_left_in_year", "duration", "total_days", "remaining_days"]
    ] | None = None
    week_offset: int | None = Field(default=None, ge=-5200, le=5200)
    date_expressions: list[DateExpression] | None = Field(default=None, min_length=1, max_length=6)
    calendar_period: CalendarPeriod | None = None
    offset_hours: int | float | None = Field(default=None, allow_inf_nan=False, ge=-28, le=28)
    reminder_time: str | None = None

    @field_validator("reminder_time")
    @classmethod
    def _validate_reminder_time(cls, value):
        if value is not None and not _CLOCK_PATTERN.fullmatch(value):
            raise ValueError("reminder_time 必须是 HH:MM")
        return value
    duration_source: Literal["user_provided", "model_estimate"] | None = None
    duration_minutes: int | None = Field(default=None, gt=0, le=10080)
    duration_text: str | None = Field(default=None, min_length=1, max_length=64)
    weather_at: Literal["source", "target"] | None = None
    # 是否要在模板事实后补一句判断/建议：天气如“适合出门吗”“要带伞吗”，时间如“是不是要迟到了”“现在打电话会不会太晚”。
    # 只问指标或只问几点时为 False。
    needs_analysis: bool = False
    # 用户明确要求12小时制（“别用24小时制”“带AM/PM”）时填 "12h"，答案写成 11:32 AM、午前11時32分；平时不填。
    clock_format: Literal["12h"] | None = None
    # 用户明确要求华氏度时填 fahrenheit，答案里的气温和体感温度换算成 °F；平时都是摄氏度。
    temperature_unit: Literal["celsius", "fahrenheit"] = "celsius"

    @model_validator(mode="before")
    @classmethod
    def normalize_expressions(cls, value):
        if not isinstance(value, dict):
            return value
        value = dict(value)
        if value.get("intent") == "weather":
            value.pop("weather_data_type", None)
            expression = value.get("weather_time")
            if (isinstance(expression, dict) and expression.get("type") == "day_range"
                    and expression.get("day_count") == 1 and "selection" not in expression):
                value["weather_time"] = {"type": "day_period",
                    "day_offset": expression.get("day_offset"), "period": expression.get("period")}
        # 模型有时把“他那边现在几点”填成 convert_time + source_time=current，意思和 current_time 完全一样，
        # 程序直接改成 current_time，不再判不合法（2026-10-28 回归中因此连续两次校验失败、报 502）。
        source_time = value.get("source_time")
        if (value.get("intent") == "time" and value.get("operation") == "convert_time"
                and isinstance(source_time, dict) and source_time.get("type") == "current"):
            value["operation"] = "current_time"
            value.pop("source_time", None)
            value.pop("source_location", None)
        if value.get("intent") == "time" and value.get("operation") == "calendar_dates":
            expressions = value.get("date_expressions")
            if isinstance(expressions, list):
                value["date_expressions"] = [
                    {**expression, "period": "all_day"}
                    if isinstance(expression, dict) and set(expression) == {"type", "date"}
                    and expression.get("type") == "local_date" else expression
                    for expression in expressions
                ]
        return value
