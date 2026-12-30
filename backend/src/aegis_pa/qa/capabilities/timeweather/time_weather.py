"""确定性天气、空气质量和 IANA 时区时间能力。"""

from __future__ import annotations

import logging
import math
from itertools import groupby
import re
from collections import Counter, defaultdict
from functools import lru_cache
from time import perf_counter
from zoneinfo import ZoneInfo

import calendar
import geonamescache
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from lunardate import LunarDate
from typing import Any

import httpx
from pydantic import TypeAdapter, ValidationError

from aegis_pa.qa.config import settings
from aegis_pa.qa.service.model_gateway import remaining_budget_ms
from aegis_pa.qa.capabilities.timeweather.schema import TemporalExpression, WeatherTemporalExpression


# 目录整理不改变现有日志查询条件。
logger = logging.getLogger("aegis_pa.qa.service.time_weather")


_OFFSET_RE = re.compile(r"^UTC([+-])(\d{2}):(\d{2})$")
_PROVIDER_LANGUAGE = "en-US"
_CURRENT_LOCATION = "current location"
_THIRD_PARTY_PRODUCTS = {
    "current": "current_weather",
    "hourly_4d": "hourly_weather",
    "daily_16d": "daily_weather",
    "air_pollution_current": "current_air_quality",
    "air_pollution_forecast": "hourly_air_quality",
}
_PERIODS = {
    "all_day": (time(0), time(23, 59, 59)),
    "early_morning": (time(0), time(5, 59, 59)),
    "morning": (time(6), time(11, 59, 59)),
    "afternoon": (time(12), time(17, 59, 59)),
    "night": (time(18), time(23, 59, 59)),
}
_STATUS_ERRORS = {
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    429: "RATE_LIMITED",
}
_TEMPORAL_ADAPTER = TypeAdapter(TemporalExpression)
_WEATHER_TEMPORAL_ADAPTER = TypeAdapter(WeatherTemporalExpression)


class TimeWeatherError(ValueError):
    """不携带供应商正文和请求 URL 的稳定错误。"""

    def __init__(self, code: str, details: dict[str, Any] | None = None):
        self.code = code
        self.details = details or {}
        super().__init__(code)


class WeatherRangeError(TimeWeatherError):
    """请求落在预报范围之外，响应可以是正常的。"""

    def __init__(self, code: str, period: tuple[datetime, datetime] | None = None):
        super().__init__(code)
        self.period = period


def parse_fixed_offset(value: str) -> dt_timezone:
    """把 UTC±HH:MM 转为标准库固定偏移时区。"""
    if not isinstance(value, str):
        raise TimeWeatherError("INVALID_ARGUMENT")
    match = _OFFSET_RE.fullmatch(value)
    if not match:
        raise TimeWeatherError("INVALID_ARGUMENT")
    hours, minutes = int(match.group(2)), int(match.group(3))
    if hours > 14 or minutes > 59 or (hours == 14 and minutes):
        raise TimeWeatherError("INVALID_ARGUMENT")
    seconds = (hours * 60 + minutes) * 60
    if match.group(1) == "-":
        seconds = -seconds
    return dt_timezone(timedelta(seconds=seconds))


def request_zone(value: str):
    """Orch supplies IANA names. Explicit UTC offsets remain valid QA inputs."""
    if isinstance(value, str) and not _OFFSET_RE.fullmatch(value):
        try:
            return ZoneInfo(value)
        except (KeyError, ValueError):
            raise TimeWeatherError("INVALID_ARGUMENT") from None
    return parse_fixed_offset(value)


def _format_offset(seconds: int) -> str:
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds % 60:
        raise TimeWeatherError("UPSTREAM_ERROR")
    sign = "+" if seconds >= 0 else "-"
    minutes = abs(seconds) // 60
    hours, minutes = divmod(minutes, 60)
    if hours > 14 or (hours == 14 and minutes):
        raise TimeWeatherError("UPSTREAM_ERROR")
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _now_utc(value: datetime | None) -> datetime:
    value = value or datetime.now(dt_timezone.utc)
    if value.tzinfo is None:
        raise TimeWeatherError("INVALID_ARGUMENT")
    return value.astimezone(dt_timezone.utc)


def _number(value: Any) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TimeWeatherError("UPSTREAM_ERROR")
    if not math.isfinite(value):
        raise TimeWeatherError("UPSTREAM_ERROR")
    return float(value)


def _integer(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TimeWeatherError("UPSTREAM_ERROR")
    return value


def _mapping(value: Any) -> dict:
    if not isinstance(value, dict):
        raise TimeWeatherError("UPSTREAM_ERROR")
    return value


def _items(value: Any) -> list:
    if not isinstance(value, list):
        raise TimeWeatherError("UPSTREAM_ERROR")
    return value


# 调试记录：第三方响应解析失败时记下响应形状与原文，仅用于排查，业务逻辑不读取。
def _log_weather_processing_failure(
    product: str, stage: str, request_id: str, response: Any, exc: Exception, original_question: str = ""
) -> None:
    if isinstance(exc, WeatherRangeError):
        logger.warning(
            "天气预报范围受限 | product=%s | stage=%s | request_id=%s | code=%s"
            " | resolved_period=%s | 问题长度=%s",
            product, stage, request_id, exc.code,
            tuple(value.isoformat() for value in exc.period) if exc.period else None,
            len(original_question or ''),
        )
        return
    if isinstance(exc, TimeWeatherError) and exc.code in {"CAPABILITY_UNAVAILABLE", "TIMEZONE_UNAVAILABLE"}:
        logger.warning("天气响应缺少所需数据 | product=%s | stage=%s | request_id=%s | code=%s",
                       product, stage, request_id, exc.code)
        return
    shape = list(response) if isinstance(response, dict) else type(response).__name__
    logger.exception(
        "🐞 调试日志 | Weather | 第三方响应处理失败 | product=%s | stage=%s"
        " | request_id=%s | response_shape=%s | 问题长度=%s",
        product,
        stage,
        request_id,
        shape,
        len(original_question or ''),
    )


# 在请求剩余时间内向天气服务查询指定产品，并把网络或服务错误转成明确原因。
async def _query_weather_provider(
    client: httpx.AsyncClient,
    user_id: str,
    query: str,
    product: str,
    language: str,
    request_id: str,
    latitude: float | None = None,
    longitude: float | None = None,
) -> Any:
    if not settings.THIRD_PARTY_WEATHER_URL:
        from .open_meteo import query_weather

        if not query and (latitude is None or longitude is None):
            logger.warning("未配置第三方天气地址且缺少地点，无法获取当前天气")
            raise TimeWeatherError("USER_LOCATION_UNAVAILABLE")
        return await query_weather(
            client, query=query, latitude=latitude, longitude=longitude, product=product,
            timeout=min(settings.THIRD_PARTY_WEATHER_TIMEOUT_SECONDS, remaining_budget_ms() / 1000),
        )
    if not isinstance(user_id, str) or not user_id.strip():
        logger.warning("本地参数校验失败 | 缺少userId | 未调用第三方")
        raise TimeWeatherError("INVALID_ARGUMENT")
    parameters = {"query": query, "latitude": latitude, "longitude": longitude}
    if product.endswith("_weather"):
        parameters["language"] = language
    payload = {"userId": user_id.strip(), "product": product, "parameters": parameters}
    headers = {"X-Request-Id": request_id} if request_id else {}
    mode = "coordinates" if latitude is not None and longitude is not None else "city" if query else "userId"
    logger.info("第三方天气请求 → | product=%s | 定位方式=%s", product, mode)
    started = perf_counter()
    # 每次调用重新取剩余预算：client 是跨多次调用复用的（day_range 会逐日串行请求），
    # 用构造时的快照会让后面几天各自再拿一份完整上限，累计超出整个请求预算。
    # 剩余不足 1ms 时 remaining_budget_ms() 直接抛出 504，这一次请求就不会发出。
    timeout = min(float(settings.THIRD_PARTY_WEATHER_TIMEOUT_SECONDS), remaining_budget_ms() / 1000)
    try:
        response = await client.post(
            settings.THIRD_PARTY_WEATHER_URL,
            headers=headers,
            json=payload,
            timeout=timeout,
        )
    except httpx.TimeoutException as exc:
        logger.warning("第三方天气调用失败 | product=%s | 原因=超时 | 未取得HTTP响应 | 耗时=%.1fms", product, (perf_counter() - started) * 1000)
        raise TimeWeatherError("UPSTREAM_TIMEOUT") from exc
    except httpx.HTTPError as exc:
        logger.warning("第三方天气调用失败 | product=%s | 原因=网络错误 | 未取得HTTP响应 | 耗时=%.1fms", product, (perf_counter() - started) * 1000)
        raise TimeWeatherError("UPSTREAM_ERROR") from exc
    elapsed_ms = (perf_counter() - started) * 1000
    if response.status_code >= 400:
        try:
            error = _mapping(response.json().get("error"))
            code = error.get("code")
        except (AttributeError, TimeWeatherError, ValueError):
            code = None
        code = code if isinstance(code, str) and re.fullmatch(r"[A-Z_]{1,64}", code) else None
        logger.warning("第三方天气响应 ← | product=%s | HTTP=%s | code=%s | 耗时=%.1fms", product, response.status_code, code or "UNKNOWN", elapsed_ms)
        mapped = {
            "INVALID_ARGUMENT": "INVALID_ARGUMENT",
            "UNAUTHORIZED": "UNAUTHORIZED",
            "FORBIDDEN": "FORBIDDEN",
            "LOCATION_NOT_FOUND": "LOCATION_NOT_FOUND",
            "LOCATION_AMBIGUOUS": "LOCATION_AMBIGUOUS",
            "USER_LOCATION_UNAVAILABLE": "USER_LOCATION_UNAVAILABLE",
            "LOCATION_SERVICE_TIMEOUT": "UPSTREAM_TIMEOUT",
            "OPENWEATHER_TIMEOUT": "UPSTREAM_TIMEOUT",
        }.get(code)
        raise TimeWeatherError(
            mapped or _STATUS_ERRORS.get(response.status_code, "UPSTREAM_ERROR")
        )
    try:
        data = response.json()
    except ValueError as exc:
        logger.warning("第三方天气响应 ← | product=%s | HTTP=%s | 解析失败=非JSON响应 | 耗时=%.1fms", product, response.status_code, elapsed_ms)
        raise TimeWeatherError("UPSTREAM_ERROR") from exc
    logger.info("第三方天气响应 ← | product=%s | HTTP=%s | JSON解析成功 | 耗时=%.1fms", product, response.status_code, elapsed_ms)
    return data


def _candidate_for_log(candidate: Any) -> Any:
    if not isinstance(candidate, dict):
        return candidate
    summary = {
        key: candidate[key]
        for key in ("name", "state", "country", "lat", "lon", "latitude", "longitude")
        if candidate.get(key) not in (None, "")
    }
    local_names = candidate.get("local_names")
    if isinstance(local_names, dict):
        supported_names = {
            key: local_names[key]
            for key in ("zh", "en", "es", "ja")
            if local_names.get(key)
        }
        if supported_names:
            summary["local_names"] = supported_names
    return summary


def _candidate_for_answer(candidate: dict) -> dict[str, Any]:
    """只保留地名消歧需要的公开信息，不把坐标交给表达层。"""
    return {
        key: candidate[key]
        for key in ("name", "state", "country")
        if candidate.get(key) not in (None, "")
    }

@lru_cache(maxsize=1)
def _city_index() -> dict[str, list[dict]]:
    """GeoNames 的城市、别名、行政区和 IANA 时区；不从模型取得偏移。"""
    database = geonamescache.GeonamesCache()
    states = database.get_us_states()
    index = defaultdict(list)
    for city in database.get_cities().values():
        state_code = city["admin1code"]
        state = states.get(state_code, {}).get("name", state_code) if city["countrycode"] == "US" else ""
        if city["countrycode"] == "CA":
            state = next((name for code, name in _CA_PROVINCES.values() if code == state_code), "")
        place = {
            "name": city["name"], "state": state, "state_code": state_code,
            "country": city["countrycode"], "latitude": city["latitude"],
            "longitude": city["longitude"], "iana_timezone": city["timezone"],
        }
        for alias in {city["name"].casefold(), *(name.casefold() for name in city["alternatenames"])}:
            index[alias].append(place)
    return dict(index)


_CA_PROVINCES = {  # ISO abbreviation -> GeoNames admin1 code and name.
    # https://www.geonames.org/CA/administrative-division-canada.html
    "AB": ("01", "Alberta"), "BC": ("02", "British Columbia"),
    "MB": ("03", "Manitoba"), "NB": ("04", "New Brunswick"),
    "NL": ("05", "Newfoundland and Labrador"), "NS": ("07", "Nova Scotia"),
    "ON": ("08", "Ontario"), "PE": ("09", "Prince Edward Island"),
    "QC": ("10", "Quebec"), "SK": ("11", "Saskatchewan"),
    "YT": ("12", "Yukon"), "NT": ("13", "Northwest Territories"), "NU": ("14", "Nunavut"),
}


# 按城市名及州、国家限定筛选本地城市，避免把同名地点混在一起。
def _city_candidates(location: str) -> list[dict]:
    from aegis_pa.connectors.weather_time import _CN_CITY_COORDS
    if location in _CN_CITY_COORDS:
        name, latitude, longitude, timezone = _CN_CITY_COORDS[location]
        return [{"name": name, "country": "", "state": "", "state_code": "",
                 "latitude": latitude, "longitude": longitude, "iana_timezone": timezone}]
    parts = [part.strip().casefold() for part in location.split(",") if part.strip()]
    if len(parts) >= 3 and parts[-1] == "ca":
        aliases = {alias.casefold(): code for abbreviation, (code, name) in _CA_PROVINCES.items()
                   for alias in (abbreviation, name)}
        parts[1:-1] = [aliases.get(part, part) for part in parts[1:-1]]
    index = _city_index()
    matches = index.get(parts[0], []) if parts else []
    exact = [row for row in matches if row["name"].casefold() == parts[0]]
    matches = exact or matches
    # 一个语种的别名可能只收录一个同名城市；补齐该标准名的其他候选再消歧。
    canonical_names = {match["name"].casefold() for match in matches}
    candidates = { (row["latitude"], row["longitude"]): row
        for canonical_name in canonical_names
        for row in index.get(canonical_name, [])
        if row["name"].casefold() == canonical_name
    }
    return [row for row in candidates.values() if all(
        part in {row["country"].casefold(), row["state"].casefold(), row["state_code"].casefold()}
        for part in parts[1:]
    )]


# 为时间查询确定唯一城市，找不到或有多个候选时要求补充地点。
def _geocode(location: str) -> dict[str, Any]:
    candidates = _city_candidates(location)
    if candidates:
        logger.info("城市地点筛选 | 候选数=%d", len(candidates))
        if len(candidates) != 1:
            raise TimeWeatherError(
                "LOCATION_AMBIGUOUS",
                {"candidates": [_candidate_for_answer(row) for row in candidates[:5]]},
            )
        return dict(candidates[0])
    raise TimeWeatherError("LOCATION_NOT_FOUND")


@lru_cache(maxsize=1)
def _us_state_names() -> dict[str, str]:
    return {state["name"].casefold(): code
            for code, state in geonamescache.GeonamesCache().get_us_states().items()}


@lru_cache(maxsize=128)
def _city_aliases(city: str) -> frozenset[str]:
    index = _city_index()
    names = {city.casefold(), *[row["name"].casefold() for row in index.get(city.casefold(), [])]}
    return frozenset({city.casefold(), *[alias for alias, rows in index.items()
                     if len(alias) > 2 and any(row["name"].casefold() in names for row in rows)]})


def explicit_location_states(text: str, city: str) -> set[str]:
    """只识别紧邻城市的美国州名/大写州码，避免把 me/or 等普通单词当成州。"""
    names = _us_state_names()
    aliases = {city, *[row["name"] for row in _city_index().get(city.casefold(), [])]}
    city_pattern = "|".join(re.escape(alias) for alias in sorted(aliases, key=len, reverse=True))
    state_pattern = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    codes = "|".join(sorted(set(names.values())))
    suffix = rf"(?i:(?<!\w)(?:{city_pattern}))(?:\s*[,，(（]\s*|\s+(?i:in)\s+)((?i:{state_pattern})|{codes})(?!\w)"
    prefix = rf"(?i:(?<!\w)({state_pattern})(?:'s)?\s+(?:{city_pattern})(?!\w))"
    regions = [match.group(1) for pattern in (suffix, prefix) for match in re.finditer(pattern, text)]
    return {names.get(region.casefold(), region.upper()) for region in regions}


# 保留用户已明确的美国州名，指代追问时也不丢掉历史中的州限定。
def preserve_location_state(location: str, text: str, history: list[dict] | None = None) -> str:
    """保留原文明确给出的州；不根据城市热度或候选顺序猜州。"""
    city = location.split(",", 1)[0].strip()
    parts = [part.strip().upper() for part in location.split(",")]
    if len(parts) >= 2 and parts[-1] in _country_codes() - {"US"}:
        return location
    states = explicit_location_states(text, city)
    # 只有指代追问才从历史取限定，当前明确城市不能被旧目的地覆盖。
    if not states and not any(alias in text.casefold() for alias in _city_aliases(city)):
        for turn in reversed((history or [])[-5:]):
            states = explicit_location_states(turn.get("question", ""), city)
            if states:
                break
    if len(states) == 1:
        return f"{city},{next(iter(states))},US"
    return location


@lru_cache(maxsize=1)
def _country_codes() -> set[str]:
    return set(geonamescache.GeonamesCache().get_countries())


def _coordinates(longitude: Any, latitude: Any, location: Any) -> tuple[float | None, float | None, str | None]:
    named = str(location).strip() if isinstance(location, str) else ""
    if named:
        if longitude is not None or latitude is not None or len(named) > 128:
            raise TimeWeatherError("INVALID_ARGUMENT")
        return None, None, named
    if longitude is None and latitude is None:
        return None, None, None
    if (
        not isinstance(longitude, (int, float))
        or isinstance(longitude, bool)
        or not isinstance(latitude, (int, float))
        or isinstance(latitude, bool)
        or not -180 <= longitude <= 180
        or not -90 <= latitude <= 90
    ):
        raise TimeWeatherError("INVALID_ARGUMENT")
    return float(longitude), float(latitude), None


def _period_for(expression: dict, now: datetime, target_tz: dt_timezone) -> tuple[datetime, datetime]:
    local_now = now.astimezone(target_tz)
    kind = expression.get("type")
    if kind == "current":
        return local_now, local_now
    if kind == "hour_offset":
        target = (now + timedelta(hours=expression["offset"])).astimezone(target_tz)
        return target, target
    if kind == "minute_offset":
        target = (now + timedelta(minutes=expression["offset"])).astimezone(target_tz)
        return target, target
    if kind in {"day_period", "day_time", "day_time_range"}:
        target_date = local_now.date() + timedelta(days=expression["day_offset"])
    elif kind in {"weekday_period", "weekday_time"}:
        monday = local_now.date() - timedelta(days=local_now.weekday())
        target_date = monday + timedelta(
            weeks=expression["week_offset"], days=expression["weekday"] - 1
        )
    elif kind == "local_date":
        target_date = date.fromisoformat(expression["date"])
    elif kind == "local_datetime":
        target = datetime.fromisoformat(expression["datetime"]).replace(tzinfo=target_tz)
        return target, target
    elif kind == "absolute":
        target = datetime.fromisoformat(expression["datetime"]).astimezone(target_tz)
        return target, target
    else:
        raise TimeWeatherError("INVALID_ARGUMENT")

    if kind in {"day_time", "weekday_time"}:
        target = datetime.combine(
            target_date,
            time.fromisoformat(expression["time"]),
            target_tz,
        )
        return target, target
    if kind == "day_time_range":
        start = datetime.combine(target_date, time.fromisoformat(expression["start_time"]), target_tz)
        end = datetime.combine(target_date, time.fromisoformat(expression["end_time"]), target_tz)
        return start, end - timedelta(seconds=1)
    start_time, end_time = _PERIODS[expression["period"]]
    return (
        datetime.combine(target_date, start_time, target_tz),
        datetime.combine(target_date, end_time, target_tz),
    )


# 公历固定日期的节日：(月, 日)
_FIXED_HOLIDAYS = {"new_year": (1, 1), "valentines_day": (2, 14), "labor_day": (5, 1),
                   "national_day": (10, 1), "halloween": (10, 31), "christmas": (12, 25)}
# 农历节日：(农历月, 农历日)，由 lunardate 换算成公历
_LUNAR_HOLIDAYS = {"spring_festival": (1, 1), "lantern_festival": (1, 15), "dragon_boat_festival": (5, 5),
                   "qixi_festival": (7, 7), "mid_autumn_festival": (8, 15), "double_ninth_festival": (9, 9)}


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """某月第 n 个星期几（weekday：0=周一…6=周日），如感恩节=11月第4个周四。"""
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def holiday_date(name: str, year: int) -> date:
    """节日在某一公历年里的日期，全部由程序算，不让模型猜。"""
    if name in _FIXED_HOLIDAYS:
        return date(year, *_FIXED_HOLIDAYS[name])
    if name in _LUNAR_HOLIDAYS:
        return LunarDate(year, *_LUNAR_HOLIDAYS[name]).to_solar_date()
    if name == "chinese_new_years_eve":
        # 除夕是春节前一天（可能在1月，也可能在2月）
        return LunarDate(year, 1, 1).to_solar_date() - timedelta(days=1)
    if name == "qingming":
        # 清明是节气不是农历节日：21世纪通用公式 日=[Y×0.2422+4.81]−[Y/4]，Y 为年份后两位，结果是4月4日或5日。
        short = year % 100
        return date(year, 4, int(short * 0.2422 + 4.81) - short // 4)
    if name == "thanksgiving_us":
        return _nth_weekday(year, 11, 3, 4)
    if name == "mothers_day":
        return _nth_weekday(year, 5, 6, 2)
    if name == "fathers_day":
        return _nth_weekday(year, 6, 6, 3)
    raise TimeWeatherError("INVALID_ARGUMENT")


def _expression_date(expression: dict, now: datetime, target_tz: dt_timezone) -> tuple[date, dict]:
    """日期题的一个日期对象换成当地日期；第二项是答案需要说明的补充事实（如月底取整、节日名）。"""
    today = now.astimezone(target_tz).date()
    kind = expression.get("type")
    if kind == "month_offset":
        # 按月份推算、日期保持同一天；目标月没有这一天（如1月31日的下个月）就取该月最后一天并说明。
        months = today.year * 12 + today.month - 1 + expression["month_offset"]
        year, month = divmod(months, 12)
        last_day = calendar.monthrange(year, month + 1)[1]
        target = date(year, month + 1, min(today.day, last_day))
        return target, ({"month_end_from_day": today.day} if today.day > last_day else {})
    if kind == "holiday":
        # 没说年份：取今天或之后最近的一次；说了年份就按那一年。
        year = expression.get("year") or today.year
        target = holiday_date(expression["name"], year)
        if expression.get("year") is None and target < today:
            target = holiday_date(expression["name"], year + 1)
        return target, {"holiday": expression["name"]}
    return _period_for(expression, now, target_tz)[0].date(), {}


def _calendar_period_days(period: dict, today: date, fields: list[str]) -> dict:
    if period["type"] == "week":
        monday = today - timedelta(days=today.weekday())
        start = monday + timedelta(weeks=period["week_offset"])
        end = start + timedelta(days=6)
    else:
        if period["type"] == "month_offset":
            year, month_index = divmod(today.year * 12 + today.month - 1 + period["month_offset"], 12)
            month = month_index + 1
        else:
            year, month = period.get("year") or today.year, period["month"]
        start = date(year, month, 1)
        end = start.replace(day=calendar.monthrange(year, month)[1])
    total = (end - start).days + 1
    metrics = {"total_days": total, "remaining_days": max(0, min(total, (end - today).days))}
    return {"period_start": start.isoformat(), "period_end": end.isoformat(),
            **{field: metrics[field] for field in fields}}


# 按查询时段和指标选择实时、逐小时或逐日天气数据。
def _product_for(expression: dict, requested_fields: list[str] | None = None) -> str:
    kind = expression.get("type")
    if kind == "current":
        return "current"
    if kind in {"day_period", "weekday_period", "local_date"} and expression.get(
        "period"
    ) == "all_day":
        return "hourly_4d" if requested_fields and set(requested_fields) == {"visibility"} else "daily_16d"
    return "hourly_4d"


# 按目标城市的当地时间检查预报范围，拒绝过去或超出可查时段的天气请求。
def _check_range(
    expression: dict,
    now: datetime,
    target_tz: dt_timezone,
    product: str,
) -> tuple[datetime, datetime]:
    start, end = _period_for(expression, now, target_tz)
    local_now = now.astimezone(target_tz)
    if end < local_now or end.date() < local_now.date():
        raise WeatherRangeError("HISTORICAL_WEATHER_UNAVAILABLE", (start, end))
    if product == "daily_16d" and start.date() > local_now.date() + timedelta(days=15):
        raise WeatherRangeError("TIME_OUT_OF_RANGE", (start, end))
    if product in {"hourly_4d", "air_pollution_forecast"} and start > local_now + timedelta(hours=96):
        raise WeatherRangeError("CAPABILITY_UNAVAILABLE", (start, end))
    return start, end


# 发出网络请求前先挡住已能确定的过去日期或超范围查询，避免白查。
def _precheck_range(
    expression: dict,
    now: datetime,
    request_tz: dt_timezone,
    weather_data_type: str,
    target_timezone_known: bool,
) -> None:
    """在任何 HTTP 前拦住结构上已能确定的过去和超范围请求。"""
    kind = expression.get("type")
    if kind == "hour_offset":
        if expression.get("offset", 0) < 0:
            raise WeatherRangeError("HISTORICAL_WEATHER_UNAVAILABLE")
        if expression.get("offset", 0) > 96:
            raise WeatherRangeError("CAPABILITY_UNAVAILABLE")
    if kind == "minute_offset":
        if expression.get("offset", 0) < 0:
            raise WeatherRangeError("HISTORICAL_WEATHER_UNAVAILABLE")
        if expression.get("offset", 0) > 96 * 60:
            raise WeatherRangeError("CAPABILITY_UNAVAILABLE")
    if kind in {"day_period", "day_time"}:
        offset = expression.get("day_offset")
        if not isinstance(offset, int):
            raise TimeWeatherError("INVALID_ARGUMENT")
        if offset < 0:
            raise WeatherRangeError("HISTORICAL_WEATHER_UNAVAILABLE")
        if offset > 15:
            raise WeatherRangeError("TIME_OUT_OF_RANGE")
    if weather_data_type in {"air_quality", "weather_and_air_quality"} and kind != "current":
        if kind in {"day_period", "day_time"} and expression.get("day_offset", 0) >= 5:
            raise WeatherRangeError("CAPABILITY_UNAVAILABLE")
    if target_timezone_known or kind == "absolute":
        product = _product_for(expression)
        _check_range(expression, now, request_tz, product)
        if weather_data_type in {"air_quality", "weather_and_air_quality"} and kind != "current":
            _check_range(expression, now, request_tz, "air_pollution_forecast")


def _offset_from(data: dict) -> int:
    raw = data.get("timezone")
    if raw is None and isinstance(data.get("city"), dict):
        raw = data["city"].get("timezone")
    seconds = _integer(raw)
    _format_offset(seconds)
    return seconds


@lru_cache(maxsize=1)
def _timezone_finder():
    from timezonefinder import TimezoneFinder

    return TimezoneFinder()


def _timezone_from_coordinates(data: dict) -> ZoneInfo:
    """按时区地理边界查 IANA 名称，不用最近城市或当前偏移猜测。"""
    city = data.get("city") if isinstance(data.get("city"), dict) else data
    coord = _mapping(city.get("coord"))
    lat, lon = _number(coord.get("lat")), _number(coord.get("lon"))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise TimeWeatherError("UPSTREAM_ERROR")
    name = _timezone_finder().timezone_at(lat=lat, lng=lon)
    if not name:
        raise TimeWeatherError("TIMEZONE_UNAVAILABLE")
    return ZoneInfo(name)


def _description(item: dict) -> str:
    weather = _items(item.get("weather"))
    if not weather or not isinstance(weather[0], dict):
        raise TimeWeatherError("UPSTREAM_ERROR")
    value = str(weather[0].get("description") or "").strip()
    if not value:
        raise TimeWeatherError("UPSTREAM_ERROR")
    return value


def _condition_code(item: dict) -> int | None:
    """保留供应商天气编号；缺失时由模板明确显示未知，不猜测描述。"""
    rows = item.get("weather") or []
    code = rows[0].get("id") if rows and isinstance(rows[0], dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _precipitation(item: dict, name: str, field: str) -> float | None:
    value = item.get(name)
    if value is None:
        return None
    value = _mapping(value).get(field)
    return None if value is None else _number(value)


def _sun_times(data: dict, target_tz) -> dict:
    return {key: datetime.fromtimestamp(_integer(data[key]), dt_timezone.utc).astimezone(target_tz).isoformat()
            for key in ("sunrise", "sunset") if data.get(key) is not None}


def _optional_number(value: Any) -> float | None:
    return None if value is None else _number(value)


def _extreme(rows: list[dict], key: str, operation=min) -> float | None:
    return operation((_number(row[key]) for row in rows if row.get(key) is not None), default=None)


def _rain_amount(row: dict, hourly: bool = False) -> float | None:
    value = _precipitation(row, "rain", "1h") if hourly else _optional_number(row.get("rain"))
    if value is not None:
        return value
    # OpenWeather omits absent phenomena. Only infer zero for a valid non-rain condition code.
    weather = row.get("weather") or []
    codes = [item.get("id") for item in weather if isinstance(item, dict)]
    if codes and all(isinstance(code, int) and (600 <= code < 900) for code in codes):
        return 0.0
    return None


def compass_direction(degrees: float) -> str:
    return ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[int((degrees % 360 + 22.5) // 45) % 8]


def _current_weather(data: dict, local_time: datetime) -> dict[str, Any]:
    main = _mapping(data.get("main"))
    wind = _mapping(data.get("wind") or {})
    clouds = _mapping(data.get("clouds") or {})
    temperature = _optional_number(main.get("temp"))
    return {
        "description": _description(data),
        "condition_code": _condition_code(data),
        "temperature": temperature,
        "feels_like": _optional_number(main.get("feels_like")),
        "temperature_min": (
            _number(main["temp_min"])
            if main.get("temp_min") is not None
            else temperature
        ),
        "temperature_max": (
            _number(main["temp_max"])
            if main.get("temp_max") is not None
            else temperature
        ),
        "humidity": _optional_number(main.get("humidity")),
        "pressure": _optional_number(main.get("pressure")),
        "visibility": _number(data["visibility"]) if data.get("visibility") is not None else None,
        "wind_speed": _number(wind["speed"]) if wind.get("speed") is not None else None,
        "wind_direction": _number(wind["deg"]) if wind.get("deg") is not None else None,
        "cloudiness": _number(clouds["all"]) if clouds.get("all") is not None else None,
        "rain_1h": _rain_amount(data, hourly=True),
        "snow_1h": _precipitation(data, "snow", "1h"),
        "observed_at": local_time.isoformat(),
        **_sun_times(data.get("sys") or {}, local_time.tzinfo),
        "unit": "°C",
        "units": {"temperature": "°C", "wind_speed": "m/s", "precipitation": "mm", "precipitation_probability": "0-1"},
    }


def _hourly_weather(
    data: dict,
    start: datetime,
    end: datetime,
    target_tz: dt_timezone,
) -> dict[str, Any]:
    rows = [row for row in _items(data.get("list")) if isinstance(row, dict)]
    selected = []
    for row in rows:
        local = datetime.fromtimestamp(_integer(row.get("dt")), dt_timezone.utc).astimezone(target_tz)
        if start == end:
            if start <= local < start + timedelta(hours=1):
                selected = [(row, local)]
                break
        elif start <= local <= end:
            selected.append((row, local))
    if not selected:
        raise TimeWeatherError("CAPABILITY_UNAVAILABLE")
    selected.sort(key=lambda item: item[1])
    descriptions = [_description(row) for row, _ in selected]
    mains = [_mapping(row.get("main")) for row, _ in selected]
    pops = [_number(row["pop"]) for row, _ in selected if row.get("pop") is not None]
    winds = [_mapping(row.get("wind") or {}) for row, _ in selected]
    gusts = [_number(wind["gust"]) for wind in winds if wind.get("gust") is not None]
    rain = [value for row, _ in selected if (value := _rain_amount(row, hourly=True)) is not None]
    snow = [value for row, _ in selected if (value := _precipitation(row, "snow", "1h")) is not None]
    visibility = [_number(row["visibility"]) for row, _ in selected if row.get("visibility") is not None]
    directions = [_number(wind["deg"]) for wind in winds if wind.get("deg") is not None]
    covered_start = selected[0][1]
    covered_end = selected[-1][1] + timedelta(hours=1) - timedelta(seconds=1)
    complete = (covered_start <= start and covered_end >= end
                and all(b[1] - a[1] == timedelta(hours=1) for a, b in zip(selected, selected[1:])))
    coverage = {"start": covered_start.isoformat(), "end": covered_end.isoformat(), "complete": complete}
    return {
        "description": Counter(descriptions).most_common(1)[0][0],
        "condition_code": Counter(_condition_code(row) for row, _ in selected).most_common(1)[0][0],
        "temperature": _optional_number(mains[0].get("temp")) if len(mains) == 1 else None,
        "temperature_min": _extreme([{"value": main.get("temp_min", main.get("temp"))} for main in mains], "value", min),
        "temperature_max": _extreme([{"value": main.get("temp_max", main.get("temp"))} for main in mains], "value", max),
        "feels_like_min": _extreme(mains, "feels_like", min),
        "feels_like_max": _extreme(mains, "feels_like", max),
        "visibility_min": min(visibility) if visibility else None,
        "visibility_max": max(visibility) if visibility else None,
        "wind_direction": directions[0] if directions and len(set(directions)) == 1 else None,
        "wind_directions": [direction for direction, _ in groupby(compass_direction(value) for value in directions)],
        "wind_direction_degrees": list(dict.fromkeys(directions)),
        "field_periods": {key: {**coverage, "complete": complete and count == len(selected)}
                          for key, count in (("visibility", len(visibility)), ("wind_direction", len(directions)),
                                             ("humidity", sum(m.get("humidity") is not None for m in mains)),
                                             ("feels_like", sum(m.get("feels_like") is not None for m in mains)),
                                             ("temperature", sum(m.get("temp") is not None for m in mains)),
                                             ("wind_speed", sum(w.get("speed") is not None for w in winds)),
                                             ("wind_gust", len(gusts)),
                                             ("precipitation_amount", len(rain)),
                                             ("precipitation_probability", len(pops)))},
        "coverage": coverage,
        "precipitation_hours": len(selected),
        "humidity_min": _extreme(mains, "humidity", min),
        "humidity_max": _extreme(mains, "humidity", max),
        "precipitation_probability": max(pops) if pops else None,
        "rain": sum(rain) if rain else None,
        "snow": sum(snow) if snow else None,
        "wind_speed_max": max(
            (_number(wind["speed"]) for wind in winds if wind.get("speed") is not None),
            default=None,
        ),
        "wind_gust": max(gusts) if gusts else None,
        "unit": "°C",
        "units": {"temperature": "°C", "wind_speed": "m/s", "precipitation": "mm", "precipitation_probability": "0-1"},
    }


def _daily_weather(data: dict, target_date: date, target_tz: dt_timezone) -> dict[str, Any]:
    for row in _items(data.get("list")):
        if not isinstance(row, dict):
            continue
        local_date = datetime.fromtimestamp(
            _integer(row.get("dt")), dt_timezone.utc
        ).astimezone(target_tz).date()
        if local_date != target_date:
            continue
        temperatures = _mapping(row.get("temp"))
        feels = _mapping(row.get("feels_like") or {})
        return {
            "description": _description(row),
            "condition_code": _condition_code(row),
            **_sun_times(row, target_tz),
            "temperature_min": _optional_number(temperatures.get("min")),
            "temperature_max": _optional_number(temperatures.get("max")),
            "feels_like_day": _number(feels["day"]) if feels.get("day") is not None else None,
            "feels_like_night": _number(feels["night"]) if feels.get("night") is not None else None,
            "feels_like_morning": _number(feels["morn"]) if feels.get("morn") is not None else None,
            "feels_like_evening": _number(feels["eve"]) if feels.get("eve") is not None else None,
            "humidity": _number(row["humidity"]) if row.get("humidity") is not None else None,
            "pressure": _number(row["pressure"]) if row.get("pressure") is not None else None,
            "wind_speed": _number(row["speed"]) if row.get("speed") is not None else None,
            "wind_direction": _number(row["deg"]) if row.get("deg") is not None else None,
            "wind_gust": _number(row["gust"]) if row.get("gust") is not None else None,
            "cloudiness": _number(row["clouds"]) if row.get("clouds") is not None else None,
            "precipitation_probability": _number(row["pop"]) if row.get("pop") is not None else None,
            "rain": _rain_amount(row),
            "snow": _number(row["snow"]) if row.get("snow") is not None else None,
            "unit": "°C",
        "units": {"temperature": "°C", "wind_speed": "m/s", "precipitation": "mm", "precipitation_probability": "0-1"},
        }
    raise TimeWeatherError("CAPABILITY_UNAVAILABLE")


def _air_quality(
    data: dict,
    start: datetime,
    end: datetime,
    target_tz: dt_timezone,
) -> dict[str, Any]:
    rows = [row for row in _items(data.get("list")) if isinstance(row, dict)]
    selected = []
    if start == end and len(rows) == 1:
        row = rows[0]
        selected = [
            (
                row,
                datetime.fromtimestamp(_integer(row.get("dt")), dt_timezone.utc).astimezone(target_tz),
            )
        ]
    for row in rows if not selected else []:
        local = datetime.fromtimestamp(_integer(row.get("dt")), dt_timezone.utc).astimezone(target_tz)
        if start == end:
            if start <= local < start + timedelta(hours=1):
                selected = [(row, local)]
                break
        elif start <= local <= end:
            selected.append((row, local))
    if not selected:
        raise TimeWeatherError("CAPABILITY_UNAVAILABLE")
    aqis = [_integer(_mapping(row.get("main")).get("aqi")) for row, _ in selected]
    components = [_mapping(row.get("components")) for row, _ in selected]
    keys = set().union(*(component.keys() for component in components))
    return {
        "aqi": max(aqis),
        "components": {
            key: max(_number(component[key]) for component in components if key in component)
            for key in sorted(keys)
        },
        "observed_at": selected[0][1].isoformat() if len(selected) == 1 else None,
        "unit": "μg/m³",
    }


def _location_from_weather(data: dict, fallback: dict[str, Any]) -> dict[str, Any]:
    """补全坐标和国家，展示地点沿用请求，不采用附近站点的名称。"""
    city = data.get("city") if isinstance(data.get("city"), dict) else data
    sys = data.get("sys") if isinstance(data.get("sys"), dict) else {}
    coord = (
        city.get("coord")
        if isinstance(city.get("coord"), dict)
        else data.get("coord")
    )
    result = dict(fallback)
    if isinstance(coord, dict):
        result.update(
            latitude=_number(coord.get("lat")), longitude=_number(coord.get("lon"))
        )
    result["country"] = str(
        city.get("country") or sys.get("country") or fallback.get("country") or ""
    )
    return result


def alert_weather_fields(fields: list[str] | None) -> list[str] | None:
    if not fields or "alerts" not in fields:
        return fields
    return list(dict.fromkeys([*(field for field in fields if field != "alerts"),
                               "condition", "temperature", "precipitation", "wind_speed"]))


# 查询所需城市和时段的天气或空气质量，多日查询复用同一份数据并逐项保留失败。
async def get_weather(
    longitude: float | None,
    latitude: float | None,
    location: str | None,
    time: dict,
    weather_data_type: str,
    timezone: str,
    language: str,
    *,
    user_id: str,
    request_id: str = "",
    original_question: str = "",
    location_alias: str | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    requested_fields: list[str] | None = None,
    _response_cache: dict | None = None,
) -> dict[str, Any]:
    """通过第三方取得 OpenWeather 原始数据，并在本服务完成筛选和标准化。"""
    requested_type = weather_data_type
    if weather_data_type == "pollen" or (requested_fields and set(requested_fields) <= {"pollen", "uv"}
                                        and "pollen" in requested_fields):
        raise TimeWeatherError("POLLEN_UNAVAILABLE")
    if "pollen" in (requested_fields or []):
        requested_fields = [field for field in requested_fields if field != "pollen"]
        if "air_quality" in requested_fields:
            weather_data_type = ("weather_and_air_quality" if set(requested_fields) - {"air_quality", "uv"}
                                 else "air_quality")
    alerts_requested = weather_data_type == "alerts" or "alerts" in (requested_fields or [])
    if alerts_requested:
        requested_fields = alert_weather_fields([*(requested_fields or []), "alerts"])
        weather_data_type = "weather_and_air_quality" if weather_data_type in {"air_quality", "weather_and_air_quality"} else "weather"
    elif weather_data_type == "uv":
        raise TimeWeatherError("UV_UNAVAILABLE")
    # 未来1小时以内（“十分钟后”“半小时后”）按“现在”查当前天气：逐小时预报从下一个整点开始，
    # 7点40分会被拿8点那一格来答（2026-10-28 回归第40题因此编造了分钟级结论）。
    # 结果带 minute_precision_unavailable，答案前说明给不了分钟级数据。
    near_term = isinstance(time, dict) and (
        (time.get("type") == "minute_offset" and 0 <= time.get("offset", -1) <= 60)
        or (time.get("type") == "hour_offset" and 0 <= time.get("offset", -1) <= 1))
    if near_term:
        time = {"type": "current"}
    if location and original_question:
        location = preserve_location_state(location, original_question)
    longitude, latitude, named = _coordinates(longitude, latitude, location)
    if weather_data_type not in {
        "weather",
        "air_quality",
        "weather_and_air_quality",
    }:
        raise TimeWeatherError("INVALID_ARGUMENT")
    try:
        time = _WEATHER_TEMPORAL_ADAPTER.validate_python(time).model_dump()
    except ValidationError as exc:
        raise TimeWeatherError("INVALID_ARGUMENT") from exc
    request_tz = request_zone(timezone) if timezone is not None else dt_timezone.utc
    now = _now_utc(now)
    if time["type"] in {"day_range", "weekend", "calendar_week"}:
        # 多天查询逐日复用单时段逻辑，同一次请求共用一份供应商数据。
        # 自然周和周末均按目标城市当地日期计算，跳过该周已经过去的日期。
        if time["type"] in {"weekend", "calendar_week"}:
            weekdays = (6, 7) if time["type"] == "weekend" else range(1, 8)
            expressions = [{"type": "weekday_period", "weekday": day, "week_offset": time["week_offset"], "period": time["period"]}
                           for day in weekdays]
        else:
            expressions = [{"type": "day_period", "day_offset": offset, "period": time["period"]}
                           for offset in range(time["day_offset"], time["day_offset"] + time["day_count"])]
        # 坐标查自然周时，先取得查询地点的时区，避免用请求时区提前跳过日期。
        day_timezone = None if time["type"] == "calendar_week" and named is None else timezone
        owns_client = client is None
        client = client or httpx.AsyncClient(timeout=settings.THIRD_PARTY_WEATHER_TIMEOUT_SECONDS)
        cache = {} if _response_cache is None else _response_cache
        results = []
        skipped = False
        try:
            for expression in expressions:
                try:
                    item = await get_weather(longitude, latitude, location, expression, weather_data_type, day_timezone,
                                             language, user_id=user_id, request_id=request_id, client=client,
                                             now=now, requested_fields=requested_fields, _response_cache=cache,
                                             original_question=original_question, location_alias=location_alias)
                except TimeWeatherError as exc:
                    if time["type"] in {"weekend", "calendar_week"} and exc.code == "HISTORICAL_WEATHER_UNAVAILABLE":
                        skipped = True
                        continue
                    item = {"requested_time": expression, "location": {"name": location or _CURRENT_LOCATION},
                            "error": {"code": exc.code, "message": error_message(exc.code), **exc.details}}
                results.append(item)
            if not results:
                raise WeatherRangeError("HISTORICAL_WEATHER_UNAVAILABLE")
            # 记下“周末里跳过了已过去的那天”，答案里会补一句固定提示。
            return {"results": results, "requested_time": time,
                    **({"weekend_past_skipped": True} if skipped and time["type"] == "weekend" else {})}
        finally:
            if owns_client:
                await client.aclose()

    async def query_provider(*args):
        if _response_cache is None:
            return await _query_weather_provider(*args)
        key = args[1:]
        if key not in _response_cache:
            try:
                _response_cache[key] = await _query_weather_provider(*args)
            except TimeWeatherError as exc:
                _response_cache[key] = exc
        cached = _response_cache[key]
        if isinstance(cached, TimeWeatherError):
            raise cached
        return cached

    try:
        _precheck_range(time, now, request_tz, weather_data_type, named is None and timezone is not None)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        if isinstance(exc, TimeWeatherError):
            raise
        raise TimeWeatherError("INVALID_ARGUMENT") from exc

    owns_client = client is None
    client = client or httpx.AsyncClient(
        timeout=settings.THIRD_PARTY_WEATHER_TIMEOUT_SECONDS
    )
    try:
        place = {
            "name": named.split(",", 1)[0].strip() if named else _CURRENT_LOCATION,
            "state": "",
            "country": "",
            "latitude": latitude,
            "longitude": longitude,
        }
        # 天气查询按用户约定取首个本地候选；时间能力仍保留原有消歧规则。
        candidates = _city_candidates(named) if named else []
        # 明确限定了州的请求不能退回另一个同名城市或丢掉限定查供应商。
        parts = [part.strip() for part in named.split(",")] if named else []
        qualified = len(parts) >= 3 and parts[-1].casefold() == "us"
        if qualified and not candidates:
            raise TimeWeatherError("LOCATION_NOT_FOUND")
        if qualified and len(candidates) > 1:
            raise TimeWeatherError("LOCATION_AMBIGUOUS", {
                "candidates": [_candidate_for_answer(row) for row in candidates[:5]]})
        # A localized city name actually supplied by the user may distinguish
        # locations that share an English transliteration.
        if location_alias and len(candidates) > 1:
            alias_matches = _city_index().get(location_alias.casefold(), [])
            narrowed = [candidate for candidate in candidates if candidate in alias_matches]
            if len(narrowed) == 1:
                candidates = narrowed
        selected = candidates[0] if candidates else None
        latitude = selected["latitude"] if selected else latitude
        longitude = selected["longitude"] if selected else longitude
        query = named if named and not selected else ""
        if selected:
            place = {**selected, "name": place["name"]}
        weather_result = None
        air_result = None
        products: list[str] = []
        offset_seconds = (
            int(now.astimezone(request_tz).utcoffset().total_seconds()) if named is None and timezone is not None else None
        )
        resolved_start = resolved_end = None

        if weather_data_type in {"weather", "weather_and_air_quality"}:
            product = _product_for(time, requested_fields)
            provider_product = _THIRD_PARTY_PRODUCTS[product]
            daily_error = None
            if selected:
                _check_range(time, now, ZoneInfo(selected["iana_timezone"]), product)
            try:
                raw_response = await query_provider(
                    client,
                    user_id,
                    query,
                    provider_product,
                    _PROVIDER_LANGUAGE,
                    request_id,
                    latitude,
                    longitude,
                )
            except TimeWeatherError as exc:
                if product != "daily_16d" or not requested_fields or "visibility" not in requested_fields:
                    raise
                # A failed daily query must not prevent an independent visibility answer.
                daily_error = exc.code
                products.append(provider_product)
                product, provider_product = "hourly_4d", "hourly_weather"
                if selected:
                    _check_range(time, now, ZoneInfo(selected["iana_timezone"]), product)
                raw_response = await query_provider(
                    client, user_id, query, provider_product, _PROVIDER_LANGUAGE,
                    request_id, latitude, longitude,
                )
            parse_stage = "response_root"
            try:
                weather_raw = _mapping(raw_response)
                parse_stage = "timezone"
                offset_seconds = _offset_from(weather_raw)
                parse_stage = "target_timezone"
                target_tz = ZoneInfo(selected["iana_timezone"]) if selected else _timezone_from_coordinates(weather_raw)
                parse_stage = "time_range"
                resolved_start, resolved_end = _check_range(time, now, target_tz, product)
                parse_stage = "location"
                place = _location_from_weather(weather_raw, place)
                place["iana_timezone"] = target_tz.key
                if product == "current":
                    parse_stage = "current_weather"
                    observed = datetime.fromtimestamp(
                        _integer(weather_raw.get("dt")), dt_timezone.utc
                    ).astimezone(target_tz)
                    weather_result = _current_weather(weather_raw, observed)
                    resolved_start = resolved_end = observed
                elif product == "hourly_4d":
                    parse_stage = "hourly_weather"
                    weather_result = _hourly_weather(
                        weather_raw, resolved_start, resolved_end, target_tz
                    )
                else:
                    parse_stage = "daily_weather"
                    weather_result = _daily_weather(
                        weather_raw, resolved_start.date(), target_tz
                    )
            except Exception as exc:
                _log_weather_processing_failure(
                    provider_product, parse_stage, request_id, raw_response, exc, original_question
                )
                raise
            if daily_error:
                weather_result = {
                    "visibility_min": weather_result.get("visibility_min"),
                    "visibility_max": weather_result.get("visibility_max"),
                    "field_periods": {"visibility": weather_result["field_periods"]["visibility"]},
                    "missing_fields": {field: daily_error for field in requested_fields if field != "visibility"},
                }
            products.append(provider_product)
            if product == "daily_16d" and requested_fields and "visibility" in requested_fields:
                try:
                    _check_range(time, now, target_tz, "hourly_4d")
                    products.append("hourly_weather")
                    hourly_raw = _mapping(await query_provider(
                        client, user_id, query, "hourly_weather", _PROVIDER_LANGUAGE,
                        request_id, latitude, longitude,
                    ))
                    hourly = _hourly_weather(hourly_raw, resolved_start, resolved_end, target_tz)
                    for key in ("visibility_min", "visibility_max"):
                        weather_result[key] = hourly[key]
                    weather_result.setdefault("field_periods", {})["visibility"] = hourly["field_periods"]["visibility"]
                except TimeWeatherError as exc:
                    weather_result.setdefault("missing_fields", {})["visibility"] = exc.code
            logger.info("天气查询 | 产品=%s", product)
        if weather_data_type in {"air_quality", "weather_and_air_quality"}:
            air_current = time.get("type") == "current"
            if offset_seconds is None:
                raw_response = await query_provider(
                    client,
                    user_id,
                    query,
                    "current_weather",
                    _PROVIDER_LANGUAGE,
                    request_id,
                    latitude,
                    longitude,
                )
                parse_stage = "response_root"
                try:
                    current_raw = _mapping(raw_response)
                    parse_stage = "timezone"
                    offset_seconds = _offset_from(current_raw)
                    parse_stage = "location"
                    place = _location_from_weather(current_raw, place)
                    if not selected:
                        parse_stage = "target_timezone"
                        place["iana_timezone"] = _timezone_from_coordinates(current_raw).key
                except Exception as exc:
                    _log_weather_processing_failure(
                        "current_weather", parse_stage, request_id, raw_response, exc, original_question
                    )
                    raise
                products.append("current_weather")
            target_tz = ZoneInfo(place["iana_timezone"]) if place.get("iana_timezone") else dt_timezone(timedelta(seconds=offset_seconds))
            air_product = (
                "air_pollution_current" if air_current else "air_pollution_forecast"
            )
            resolved_start, resolved_end = _check_range(
                time, now, target_tz, air_product
            )
            provider_product = _THIRD_PARTY_PRODUCTS[air_product]
            raw_response = await query_provider(
                client,
                user_id,
                query,
                provider_product,
                _PROVIDER_LANGUAGE,
                request_id,
                latitude,
                longitude,
            )
            parse_stage = "response_root"
            try:
                air_raw = _mapping(raw_response)
                parse_stage = "location"
                place = _location_from_weather(air_raw, place)
                parse_stage = "air_quality"
                air_result = _air_quality(air_raw, resolved_start, resolved_end, target_tz)
            except Exception as exc:
                _log_weather_processing_failure(
                    provider_product, parse_stage, request_id, raw_response, exc, original_question
                )
                raise
            if air_current and air_result.get("observed_at"):
                resolved_start = resolved_end = datetime.fromisoformat(
                    air_result["observed_at"]
                )
            products.append(provider_product)
            logger.info("空气质量查询 | 产品=%s", air_product)

        result = {
            "location": place,
            "timezone": _format_offset(int(resolved_start.utcoffset().total_seconds())),
            "weather_data_type": requested_type,
            "requested_time": time,
            "resolved_period": {
                "start": resolved_start.isoformat(),
                "end": resolved_end.isoformat(),
            },
            "source": {"provider": "third_party_weather", "products": products},
        }
        if alerts_requested:
            result["alert_status"] = {"available": False, "fallback": "ordinary_weather"}
        if near_term:
            result["minute_precision_unavailable"] = True
        if weather_result is not None:
            result["weather"] = weather_result
        if air_result is not None:
            result["air_quality"] = air_result
        return result
    finally:
        if owns_client:
            await client.aclose()


# 使用本地城市资料和时区规则取得当地时间，不为此额外查询天气。
async def get_time(
    location: str,
    language: str,
    *,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """从 GeoNames 城市时区和 IANA 规则计算当前时刻，不消耗天气调用。"""
    if not isinstance(location, str) or not location.strip() or len(location) > 128:
        raise TimeWeatherError("INVALID_ARGUMENT")
    now = _now_utc(now)
    place = _geocode(location)
    if not place.get("iana_timezone"):
        raise TimeWeatherError("TIMEZONE_UNAVAILABLE")
    zone = ZoneInfo(place["iana_timezone"])
    local = now.astimezone(zone)
    seconds = int(local.utcoffset().total_seconds())
    return {"location": ", ".join(filter(None, [place["name"], place["state"], place["country"]])),
            "timezone": zone.key, "offset_seconds": seconds, "local_datetime": local.isoformat(),
            "is_dst": bool(local.dst()), "source": "geonames_iana"}




# 根据指定城市、固定时差或用户当前时区，确定时间计算应采用的时区。
async def _resolve_timezone(
    ref: dict,
    request_timezone: str,
    language: str,
    client: httpx.AsyncClient | None,
    now: datetime,
) -> tuple[dt_timezone, str, str]:
    kind = ref.get("type")
    if kind == "request_timezone":
        if isinstance(request_timezone, ZoneInfo):
            return request_timezone, _CURRENT_LOCATION, "user_location_iana"
        return request_zone(request_timezone), _CURRENT_LOCATION, "request_timezone"
    if kind == "fixed_offset":
        return parse_fixed_offset(ref.get("offset")), ref["offset"], "fixed_offset"
    if kind == "named":
        resolved = await get_time(ref.get("location"), language, client=client, now=now)
        return (
            ZoneInfo(resolved["timezone"]),
            ref.get("display_name", resolved["location"]),
            resolved["source"],
        )
    raise TimeWeatherError("INVALID_ARGUMENT")


def _daylight_at(target: datetime, weather: dict) -> dict:
    """日出含边界、日落不含边界；缺失、过期或极昼极夜数据不猜测。"""
    try:
        sunrise, sunset = [datetime.fromisoformat(weather[key]) for key in ("sunrise", "sunset")]
        if sunrise.tzinfo is None or sunset.tzinfo is None:
            raise ValueError("missing timezone")
        sunrise, sunset = sunrise.astimezone(target.tzinfo), sunset.astimezone(target.tzinfo)
        if not sunrise < sunset or not sunrise.date() == sunset.date() == target.date():
            raise ValueError("invalid solar day")
    except (KeyError, TypeError, ValueError):
        return {"status": "unknown", "reason": "solar_times_unavailable"}
    return {"status": "day" if sunrise <= target < sunset else "night",
            "sunrise": sunrise.isoformat(), "sunset": sunset.isoformat()}


# 计算当地时间、日期差或抵达时刻，遇到夏令时重复时刻时保留所有可能答案。
async def _execute_time(
    operation: str,
    source_location: dict,
    target_location: dict,
    source_time: dict,
    requested_fields: list[str],
    request_timezone: str,
    language: str,
    *,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    user_id: str = "",
    request_id: str = "",
    original_question: str = "",
    duration_source: str = "user_provided",
    duration_minutes: int = 0,
    week_offset: int = 0,
    target_locations: list[dict] | None = None,
    date_expressions: list[dict] | None = None,
    calendar_period: dict | None = None,
    offset_hours: int | float | None = None,
    reminder_time: str | None = None,
) -> dict[str, Any]:
    """Router 已校验后的确定性时间执行；不把计算交给模型。"""
    now = _now_utc(now)
    if "daylight" in requested_fields and operation != "current_time":
        raise TimeWeatherError("INVALID_ARGUMENT")
    location_weather = None
    if target_locations is not None:
        if operation != "current_time" or not 2 <= len(target_locations) <= 6:
            raise TimeWeatherError("INVALID_ARGUMENT")
        results = []
        for location in target_locations:
            try:
                result = await _execute_time(
                    operation=operation, source_location=location, target_location=location,
                    source_time=source_time, requested_fields=requested_fields,
                    request_timezone=request_timezone, language=language, client=client,
                    now=now, user_id=user_id, request_id=request_id,
                    original_question=original_question,
                )
            except TimeWeatherError as exc:
                result = {"target_name": location.get("display_name", location.get("location", location.get("offset", "current location"))),
                          "error": {"code": exc.code, "message": error_message(exc.code), **exc.details}}
            results.append(result)
        # 城市之间跨日期时，各结果都保留日期，不让摘要自行推算。
        if len({item.get("date") for item in results if item.get("date")}) > 1:
            for item in results:
                item["crosses_date"] = True
        return {"operation": operation, "results": results}
    # 只有单目标操作才忽略合同内未使用的默认源地点。
    if (operation in {"current_time", "timezone_offset", "weekend", "calendar_dates", "date_difference",
                      "shift_utc_offset", "time_until", "calendar_period_days"}
            and not (operation == "calendar_dates" and "utc_offset" in requested_fields)):
        source_location = target_location
    if request_timezone is None and any(
        ref.get("type") == "request_timezone" for ref in (source_location, target_location)
    ):
        owns_client = client is None
        timezone_client = client or httpx.AsyncClient(timeout=settings.THIRD_PARTY_WEATHER_TIMEOUT_SECONDS)
        try:
            raw = _mapping(await _query_weather_provider(
                timezone_client, user_id, "", "current_weather", _PROVIDER_LANGUAGE, request_id
            ))
            request_timezone = _timezone_from_coordinates(raw)
            location_weather = raw
        finally:
            if owns_client:
                await timezone_client.aclose()
    source_tz, source_name, source_source = await _resolve_timezone(
        source_location, request_timezone, language, client, now
    )
    target_tz, target_name, target_source = await _resolve_timezone(
        target_location, request_timezone, language, client, now
    )
    if operation == "calendar_period_days":
        if calendar_period is None or not requested_fields or set(requested_fields) - {"total_days", "remaining_days"}:
            raise TimeWeatherError("INVALID_ARGUMENT")
        try:
            facts = _calendar_period_days(calendar_period, now.astimezone(target_tz).date(), requested_fields)
        except (ValueError, OverflowError) as exc:
            raise TimeWeatherError("INVALID_ARGUMENT") from exc
        return {"operation": operation, "target_name": target_name, "calendar_period": calendar_period, **facts}
    if operation in {"calendar_dates", "date_difference"}:
        if not date_expressions or not 1 <= len(date_expressions) <= 6:
            raise TimeWeatherError("INVALID_ARGUMENT")
        resolved = [_expression_date(expression, now, target_tz) for expression in date_expressions]
        dates = [value for value, _ in resolved]
        result = {"operation": operation, "target_name": target_name,
                  "dates": [value.isoformat() for value in dates],
                  "date_expressions": date_expressions, "requested_fields": requested_fields,
                  "weekdays": [value.isoweekday() for value in dates]}
        # 每个日期的补充事实（月底取整、节日名），没有就不带
        if any(extra for _, extra in resolved):
            result["date_notes"] = [extra for _, extra in resolved]
        # “今年第几天/还剩几天”按第一个日期算（通常就是今天）
        if "day_of_year" in requested_fields:
            result["day_of_year"] = dates[0].timetuple().tm_yday
        if "days_left_in_year" in requested_fields:
            result["days_left_in_year"] = (date(dates[0].year, 12, 31) - dates[0]).days
        if operation == "date_difference":
            if len(dates) != 2:
                raise TimeWeatherError("INVALID_ARGUMENT")
            result["difference_days"] = (dates[1] - dates[0]).days
        if reminder_time:
            result["reminder_time"] = reminder_time
        if operation == "calendar_dates" and "utc_offset" in requested_fields:
            target_date = datetime.combine(dates[0], time.min, target_tz)
            result.update(source_name=source_name, offset_difference_seconds=int(
                (target_date.utcoffset() - target_date.astimezone(source_tz).utcoffset()).total_seconds()))
        logger.info("日期执行 | operation=%s | result=%s", operation, result)
        return result
    if operation == "shift_utc_offset":
        if isinstance(offset_hours, bool) or not isinstance(offset_hours, (int, float)):
            raise TimeWeatherError("INVALID_ARGUMENT")
        seconds = now.astimezone(target_tz).utcoffset().total_seconds() + offset_hours * 3600
        if not -50400 <= seconds <= 50400 or seconds % 60:
            raise TimeWeatherError("INVALID_ARGUMENT")
        return {"operation": operation, "target_timezone": _format_offset(int(seconds))}
    if operation == "weekend":
        local = now.astimezone(target_tz)
        saturday = local.date() + timedelta(days=5-local.weekday(), weeks=week_offset)
        sunday = saturday + timedelta(days=1)
        return {"operation": operation, "target_name": target_name,
                "dates": [saturday.isoformat(), sunday.isoformat()]}
    if operation == "time_until":
        return _time_until(source_time, now, target_tz, target_name)
    kind = source_time.get("type")
    reference_source_date = now.astimezone(source_tz).date()
    alternatives = []
    if operation in {"current_time", "timezone_offset", "offset_difference"}:
        source_utc = now
    elif kind == "hour_offset":
        source_utc = now + timedelta(hours=source_time["offset"])
    elif kind == "minute_offset":
        source_utc = now + timedelta(minutes=source_time["offset"])
    elif kind in {"day_time", "weekday_time", "local_datetime"}:
        source_local, _ = _period_for(source_time, now, source_tz)
        # 同一墙上时刻在 DST 回拨时出现两次，跳时则一次也不存在。
        wall = source_local.replace(tzinfo=None)
        instants = {wall.replace(tzinfo=source_tz, fold=fold).astimezone(dt_timezone.utc)
                    for fold in (0, 1)}
        alternatives = sorted(instant for instant in instants
                              if instant.astimezone(source_tz).replace(tzinfo=None) == wall)
        if not alternatives:
            raise TimeWeatherError("NONEXISTENT_LOCAL_TIME")
        source_utc = alternatives[0]
    elif kind == "absolute":
        source_utc = datetime.fromisoformat(source_time["datetime"]).astimezone(dt_timezone.utc)
    else:
        raise TimeWeatherError("INVALID_ARGUMENT")
    if operation == "arrival_time" and (
        duration_source not in {"user_provided", "model_estimate"}
        or isinstance(duration_minutes, bool)
        or not isinstance(duration_minutes, int)
        or not 0 < duration_minutes <= 10080
    ):
        raise TimeWeatherError("INVALID_ARGUMENT")
    target = (source_utc + timedelta(minutes=duration_minutes)).astimezone(target_tz)
    if len(alternatives) > 1:
        targets = [(instant + timedelta(minutes=duration_minutes)).astimezone(target_tz) for instant in alternatives]
        return {"operation": operation, "source_name": source_name,
                "target_name": target_name, "requested_fields": requested_fields,
                "ambiguous": True,
                "local_datetimes": [value.isoformat() for value in targets]}
    source_local = source_utc.astimezone(source_tz)
    source_offset_seconds = int(source_local.utcoffset().total_seconds())
    target_offset_seconds = int(target.utcoffset().total_seconds())
    offset_difference_seconds = target_offset_seconds - source_offset_seconds
    crosses_date = target.date() != (
        reference_source_date if kind in {"hour_offset", "minute_offset"} else source_local.date()
    )

    logger.info("时间执行 | operation=%s | source_time=%s | source_zone=%s | target_zone=%s | source_utc=%s | result=%s | duration_minutes=%s", operation, source_time, source_tz, target_tz, source_utc, target, duration_minutes)
    result = {
        "source_name": source_name,
        "target_name": target_name,
        "operation": operation,
        "source_time": source_time,
        "source_location": source_location,
        "target_location": target_location,
        "source_timezone": _format_offset(source_offset_seconds),
        "source_datetime": source_local.isoformat(timespec="seconds"),
        "source_iana_timezone": getattr(source_tz, "key", None),
        "target_iana_timezone": getattr(target_tz, "key", None),
        "target_timezone": _format_offset(target_offset_seconds),
        "target_is_dst": bool(target.dst()),
        "offset_difference_seconds": offset_difference_seconds,
        "crosses_date": crosses_date,
        "local_datetime": target.isoformat(timespec="seconds"),
        "date": target.date().isoformat(),
        "time": target.strftime("%H:%M"),
        "weekday": target.isoweekday(),
        "requested_fields": requested_fields,
        **(
            {
                "duration_source": duration_source,
                "duration_minutes": duration_minutes,
            }
            if operation == "arrival_time"
            else {}
        ),
        "source": sorted({source_source, target_source}),
    }
    if "daylight" in requested_fields:
        daylight = {"status": "unknown", "reason": "location_required"}
        if target_location.get("type") != "fixed_offset":
            try:
                if location_weather is not None and target_location.get("type") == "request_timezone":
                    solar = _sun_times(location_weather.get("sys") or {}, target_tz)
                else:
                    weather = await get_weather(
                        None, None, target_location.get("location"), {"type": "current"},
                        "weather", None, language, user_id=user_id, request_id=request_id,
                        client=client, now=now, original_question=original_question,
                    )
                    solar = weather["weather"]
                daylight = _daylight_at(target, solar)
            except (TimeWeatherError, TypeError, ValueError, OverflowError) as exc:
                daylight = {"status": "unknown", "reason": getattr(exc, "code", "solar_times_unavailable")}
        result["daylight"] = daylight
        logger.info("昼夜执行 | target=%s | local_datetime=%s | result=%s", target_name, target.isoformat(), daylight)
    return result


def _time_until(target_time: dict, now: datetime, target_tz, target_name: str) -> dict[str, Any]:
    """距离某个时刻还有多久（如“到午夜还有多久”“离明早7点20还有几小时”）。
    目标时刻今天/本周已经过了时，按下一次算（明天/下周同一时刻），并标出 rolled 让答案说明。"""
    kind = target_time.get("type")
    if kind not in {"day_time", "weekday_time", "local_datetime", "absolute"}:
        raise TimeWeatherError("INVALID_ARGUMENT")
    local_now = now.astimezone(target_tz)
    target, _ = _period_for(target_time, now, target_tz)
    rolled = False
    # “今天午夜/今晚12点”填成今天 00:00 时，指的是今晚结束的那个午夜，直接算到明天 00:00，不提示“已过”
    if kind == "day_time" and target_time["day_offset"] == 0 and target_time["time"] == "00:00":
        target += timedelta(days=1)
    if target <= local_now:
        if kind == "day_time" and target_time["day_offset"] == 0:
            target, rolled = target + timedelta(days=1), True
        elif kind == "weekday_time" and target_time["week_offset"] == 0:
            target, rolled = target + timedelta(days=7), True
        else:
            raise TimeWeatherError("INVALID_ARGUMENT")
    minutes = math.ceil((target - local_now).total_seconds() / 60)
    result = {"operation": "time_until", "target_name": target_name,
              "now_time": local_now.strftime("%H:%M"), "time": target.strftime("%H:%M"),
              "date": target.date().isoformat(), "weekday": target.isoweekday(),
              "crosses_date": target.date() != local_now.date(),
              "duration_minutes": minutes, "rolled": rolled, "requested_fields": ["duration"]}
    logger.info("时间执行 | operation=time_until | target=%s | now=%s | minutes=%s | rolled=%s",
                target.isoformat(), local_now.isoformat(), minutes, rolled)
    return result


def error_message(code: str) -> str:
    """Return one canonical fact message; the summary model localizes it."""
    return {
        "INVALID_ARGUMENT": "The weather or time parameters are invalid. Please rephrase your request.",
        "LOCATION_NOT_FOUND": "I couldn't find that location. Please provide a more specific city or region.",
        "LOCATION_AMBIGUOUS": "That location has multiple matches. Please add the city, state, or country.",
        "USER_LOCATION_UNAVAILABLE": "Your current location is unavailable. Please provide a city or enable location access.",
        "TIME_OUT_OF_RANGE": "The selected date is outside the available forecast range.",
        "HISTORICAL_WEATHER_UNAVAILABLE": "Historical weather queries aren't supported yet. You can ask about current or future weather.",
        "CAPABILITY_UNAVAILABLE": "The current weather service doesn't support that time range.",
        "NONEXISTENT_LOCAL_TIME": "That local time does not exist due to the DST clock change.",
        "TIMEZONE_UNAVAILABLE": "The location's time zone is unavailable. Specify a city.",
        "UV_UNAVAILABLE": "UV index data is unavailable.",
        "POLLEN_UNAVAILABLE": "Pollen data is unavailable.",
        "ALERTS_UNAVAILABLE": "Weather alert data is unavailable; I cannot confirm whether alerts exist.",
    }.get(code, "The weather or time service is temporarily unavailable. Please try again later.")


__all__ = ["get_time", "get_weather"]
