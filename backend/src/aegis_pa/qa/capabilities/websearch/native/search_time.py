"""WebSearch 唯一时间合同；程序解析区间，供应商仅转换日期参数。"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _Time(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    timezone: str | None = None

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value):
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("timezone 必须是 IANA 时区") from exc
        return value


class UnrestrictedTime(_Time):
    type: Literal["unrestricted", "latest"]


class RelativeDays(_Time):
    type: Literal["relative_days"]
    day_offset: int = Field(ge=-36500, le=36500)
    day_count: int = Field(ge=1, le=3660)


class RelativeHours(_Time):
    type: Literal["relative_hours"]
    hours: int = Field(ge=1, le=8784)


class CalendarWeek(_Time):
    type: Literal["calendar_week"]
    week_offset: int = Field(ge=-5200, le=5200)


class DateRange(_Time):
    type: Literal["date_range"]
    start_date: str
    end_date: str

    @field_validator("start_date", "end_date")
    @classmethod
    def valid_date(cls, value):
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError("日期必须为 YYYY-MM-DD")
        return value

    @model_validator(mode="after")
    def ordered(self):
        if self.end_date < self.start_date:
            raise ValueError("结束日期不能早于开始日期")
        if self.end_date == "9999-12-31":
            raise ValueError("结束日期超出可计算边界")
        return self


SearchTime = Annotated[UnrestrictedTime | RelativeDays | RelativeHours | CalendarWeek | DateRange,
                       Field(discriminator="type")]


def resolve_search_time(spec: dict, now: datetime) -> dict:
    """返回左闭右开的时区明确区间；latest 只限定截至时间，不过滤旧公告。"""
    if spec.get("timezone"):
        now = now.astimezone(ZoneInfo(spec["timezone"]))
    kind = spec["type"]
    result = {"type": kind, "as_of": now.isoformat()}
    if kind in {"unrestricted", "latest"}:
        return result
    if kind == "relative_hours":
        start = (now.astimezone(timezone.utc) - timedelta(hours=spec["hours"])).astimezone(now.tzinfo)
        end = now
    else:
        if kind == "calendar_week":
            start_date = now.date() + timedelta(weeks=spec["week_offset"], days=-now.weekday())
            end_date = start_date + timedelta(days=7)
        elif kind == "relative_days":
            start_date = now.date() + timedelta(days=spec["day_offset"])
            end_date = start_date + timedelta(days=spec["day_count"])
        else:
            start_date = date.fromisoformat(spec["start_date"])
            end_date = date.fromisoformat(spec["end_date"]) + timedelta(days=1)
        start = datetime.combine(start_date, time.min, tzinfo=now.tzinfo)
        end = datetime.combine(end_date, time.min, tzinfo=now.tzinfo)
    return {**result, "start": start.isoformat(), "end_exclusive": end.isoformat(),
            "start_date": start.date().isoformat(),
            "end_date": (end - timedelta(microseconds=1)).date().isoformat()}


