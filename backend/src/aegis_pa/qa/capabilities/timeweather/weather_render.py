"""天气事实投影、严格条件核对与候选时段选择，不包含语种文字。"""

from aegis_pa.qa.capabilities.timeweather.time_weather import compass_direction, alert_weather_fields
from decimal import Decimal


_FIELD_KEYS = {
    "condition": {"description", "condition_code"},
    "temperature": {"temperature", "temperature_min", "temperature_max"},
    "feels_like": {
        "feels_like",
        "feels_like_min",
        "feels_like_max",
        "feels_like_day",
        "feels_like_night",
        "feels_like_morning",
        "feels_like_evening",
    },
    # 降雨句会用到原始雨量（过去1小时/预报雨量），一并带上，日志才能核对“有没有雨”。
    "precipitation": {"rain", "rain_1h"},
    "precipitation_probability": set(),
    "precipitation_amount": set(),
    "wind": {"wind_speed", "wind_speed_max", "wind_gust", "wind_direction", "wind_directions", "wind_direction_degrees"},
    "wind_speed": {"wind_speed", "wind_speed_max", "wind_gust"},
    "wind_direction": {"wind_direction", "wind_directions", "wind_direction_degrees"},
    "humidity": {"humidity", "humidity_min", "humidity_max"},
    "pressure": {"pressure"},
    "visibility": {"visibility", "visibility_min", "visibility_max"},
    "cloudiness": {"cloudiness"},
    "sunrise": {"sunrise"},
    "sunset": {"sunset"},
    "uv": {"uv", "uv_index"},
    "alerts": {"alerts"},
}

_RELATIVE_TIME_TYPES = {
    "current",
    "hour_offset",
    "minute_offset",
    "day_period",
    "day_time",
    "day_time_range",
    "weekday_period",
    "weekday_time",
}

_TEMPERATURE_FIELDS = {
    "temperature",
    "temperature_min",
    "temperature_max",
    "feels_like",
    "feels_like_min",
    "feels_like_max",
    "feels_like_day",
    "feels_like_night",
    "feels_like_morning",
    "feels_like_evening",
}


def _public_error(error) -> dict:
    """只保留用户能理解并能继续操作的天气错误信息。"""
    if not isinstance(error, dict):
        return {}
    return {
        key: error[key]
        for key in ("code", "message", "candidates")
        if error.get(key) not in (None, "", [])
    }


def _weather_facts(weather, requested_fields=None):
    """从单条天气事实中筛字段，并把专业降水数值变成通用等级。"""
    if not isinstance(weather, dict):
        return weather
    rounded = {
        key: (
            round(value)
            if key in _TEMPERATURE_FIELDS
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            else value
        )
        for key, value in weather.items()
    }
    if not requested_fields:
        return rounded

    selected = set(requested_fields)
    keys = set().union(*(_FIELD_KEYS.get(field, set()) for field in selected))
    probability = rounded.get("precipitation_probability")
    has_probability = isinstance(probability, (int, float)) and not isinstance(
        probability, bool
    )
    amounts = [
        value
        for key in ("rain", "rain_1h")
        if isinstance((value := rounded.get(key)), (int, float))
        and not isinstance(value, bool)
    ]
    # 只有天气状况本身是雨雪（编号 200～699，或没有编号时描述里有 rain/snow 等）才算“状况已经说明了降雨”。
    # 否则即使有少量雨量，也照样给降雨可能性等级，避免出现“晴，预报有降雨”。
    code = rounded.get("condition_code")
    wet = (200 <= code < 700) if isinstance(code, int) else any(
        word in str(rounded.get("description", "")).lower() for word in ("rain", "drizzle", "snow", "shower", "thunder", "sleet", "雨", "雪"))
    condition_already_describes_precipitation = "condition" in selected and wet
    if "precipitation" in selected:
        keys.add("description")

    result = {
        key: value
        for key, value in rounded.items()
        if key in keys and value is not None
    }
    if has_probability:
        if "precipitation" in selected and not condition_already_describes_precipitation:
            result["precipitation_likelihood"] = (
                "low"
                if probability < 0.3
                else "moderate"
                if probability < 0.7
                else "high"
                if probability < 0.95
                else "near_certain"
            )
        if "precipitation_probability" in selected:
            result["precipitation_probability_percent"] = round(probability * 100)
    if amounts:
        amount = sum(amounts)
        if (
            "precipitation" in selected
            and amount > 0
            and not condition_already_describes_precipitation
            and ("rain_1h" in rounded or rounded.get("precipitation_hours") == 1)
        ):
            result["precipitation_intensity"] = (
                "light"
                if amount <= 2
                else "noticeable"
                if amount <= 10
                else "heavy"
                if amount <= 25
                else "very_heavy"
            )
        if "precipitation_amount" in selected:
            result["precipitation_amount_mm"] = round(amount, 2)
            result["precipitation_hours"] = rounded.get("precipitation_hours", 1 if "rain_1h" in rounded else 24)
    if "feels_like" in selected:
        samples = {period: result.pop(key) for key, period in (
            ("feels_like_day", "noon"), ("feels_like_morning", "morning"),
            ("feels_like_evening", "evening"), ("feels_like_night", "night"),
        ) if key in result}
        if samples:
            result["feels_like_at_times"] = samples
    if selected & {"temperature", "feels_like"} and rounded.get("unit") is not None:
        result["unit"] = rounded["unit"]
    units = rounded.get("units")
    if isinstance(units, dict) and selected & {"wind", "wind_speed"} and units.get("wind_speed") is not None:
        result["units"] = {"wind_speed": units["wind_speed"]}
    if selected & {"wind", "wind_direction"}:
        directions = ([compass_direction(rounded["wind_direction"])]
                      if rounded.get("wind_direction") is not None else rounded.get("wind_directions", []))
        if directions:
            result["wind_directions"] = directions
    for key in ("coverage",):
        if key in rounded:
            result[key] = rounded[key]
    if rounded.get("field_periods"):
        periods = {k: v for k, v in rounded["field_periods"].items()
                   if k in selected or k == "wind_direction" and "wind" in selected}
        if periods:
            result["field_periods"] = periods
    missing = {}
    for field in requested_fields:
        if field not in _FIELD_KEYS:
            continue
        available = any(rounded.get(k) not in (None, [], {}) for k in _FIELD_KEYS[field])
        if field == "precipitation":
            available = bool(rounded.get("description")) or has_probability or bool(amounts)
        elif field == "precipitation_probability":
            available = has_probability
        elif field == "precipitation_amount":
            available = bool(amounts)
        if not available:
            missing[field] = rounded.get("missing_fields", {}).get(field, "DATA_UNAVAILABLE")
    if missing:
        result["missing_fields"] = missing
    return result


def weather_summary_data(data, requested_fields=None, *, include_alert_status=True):
    """整理一次天气查询结果，只留下回答当前问题需要的数据。"""
    if not isinstance(data, dict):
        return data
    if "results" in data:
        result = {"results": [weather_summary_data(item, requested_fields, include_alert_status=include_alert_status)
                              for item in data["results"]]}
        for projected, original in zip(result["results"], data["results"]):
            if original.get("resolved_period"):
                projected["resolved_period"] = original["resolved_period"]
        if data.get("requested_time", {}).get("type") == "day_range":
            result["requested_time"] = data["requested_time"]
            selection = select_weather_period(data)
            if selection:
                result["selection_result"] = selection
        if data.get("condition_result"):
            result["condition_result"] = data["condition_result"]
        return result
    result = {}
    if data.get("condition_result"):
        result["condition_result"] = data["condition_result"]
    if data.get("alert_status") or "alerts" in (requested_fields or []):
        if include_alert_status:
            result["alert_status"] = data.get("alert_status") or {"available": False, "fallback": "ordinary_weather"}
        requested_fields = alert_weather_fields(requested_fields or ["alerts"])
    requested_time = data.get("requested_time")
    if (
        isinstance(requested_time, dict)
        and requested_time.get("type") in _RELATIVE_TIME_TYPES
    ):
        result["requested_time"] = requested_time
    # 实际查询的起止时间也记下：答案里的日期（如“10月31日”）就来自这里，日志里没有就核对不了。
    if data.get("resolved_period") is not None:
        result["resolved_period"] = data["resolved_period"]
    if data.get("air_quality") is not None and (
        not requested_fields or "air_quality" in requested_fields
    ):
        result["air_quality"] = data["air_quality"]
    if data.get("weather") is not None:
        result["weather"] = _weather_facts(data["weather"], requested_fields)
    location = data.get("location")
    if isinstance(location, dict):
        result["location"] = {
            key: location[key]
            for key in ("name", "state", "country")
            if location.get(key) not in (None, "")
        }
    if "error" in data:
        result["error"] = _public_error(data["error"])
    return result


def _weather_condition_checks(item, criteria):
    weather = item.get("weather", {})
    wind_limit = criteria.get("wind_speed_below_mps")
    if wind_limit is None and criteria.get("prefer_light_wind"):
        wind_limit = 5.0
    checks = []
    for field, value, limit, unit in (
        ("precipitation_probability", weather.get("precipitation_probability"), criteria.get("precipitation_probability_below"), "%"),
        ("wind_speed", weather.get("wind_speed_max", weather.get("wind_speed")), wind_limit, "m/s"),
        ("wind_gust", weather.get("wind_gust"), criteria.get("wind_gust_below"), criteria.get("wind_gust_unit", "km/h")),
    ):
        if limit is None:
            continue
        complete = (not item.get("error") and weather.get("coverage", {}).get("complete", True)
                    and weather.get("field_periods", {}).get(field, {}).get("complete", True))
        factor = Decimal("3.6") if field == "wind_gust" and unit == "km/h" else Decimal(1)
        measured = Decimal(str(value)) * factor if value is not None else None
        threshold = Decimal(str(limit))
        status = "unknown" if not complete or measured is None else "met" if measured < threshold else "not_met"
        if field == "precipitation_probability":
            measured = measured * 100 if measured is not None else None
            threshold *= 100
        checks.append({"field": field, "value": float(measured) if measured is not None else None,
                       "limit": float(threshold), "unit": unit, "status": status,
                       "reference": field == "wind_speed" and criteria.get("wind_speed_below_mps") is None})
    if criteria.get("require_no_alerts"):
        # Current provider integration cannot verify official alerts for the activity period.
        checks.append({"field": "no_active_alerts", "status": "unknown"})
    return checks


# 逐项检查预报是否满足用户的活动条件，缺数据时明确返回无法确认。
def evaluate_weather_conditions(data, criteria):
    rows = []
    for item in data.get("results", [data]):
        if "results" in item:
            rows.extend(evaluate_weather_conditions(item, criteria)["results"])
            continue
        checks = _weather_condition_checks(item, criteria)
        status = ("not_met" if any(c["status"] == "not_met" for c in checks)
                  else "unknown" if not checks or any(c["status"] == "unknown" for c in checks) else "met")
        rows.append({"location": item.get("location"), "resolved_period": item.get("resolved_period"),
                     "requested_time": item.get("requested_time"), "checks": checks, "status": status,
                     "probability_statistic": "maximum_hourly" if "coverage" in item.get("weather", {}) else "daily"})
    status = ("not_met" if any(r["status"] == "not_met" for r in rows)
              else "unknown" if not rows or any(r["status"] == "unknown" for r in rows) else "met")
    return {"status": status, "results": rows}


def select_weather_period(data):
    """Evaluate supplied thresholds on complete periods; never infer missing weather."""
    request = data.get("requested_time", {})
    criteria = request.get("selection")
    if request.get("type") != "day_range" or not criteria:
        return None
    rain_limit = criteria.get("precipitation_probability_below")
    wind_limit = criteria.get("wind_speed_below_mps")
    default_wind = wind_limit is None and criteria.get("prefer_light_wind", False)
    if default_wind:
        wind_limit = 5.0  # A disclosed comparison preference, not a safety standard.
    if rain_limit is None and wind_limit is None:
        return None
    candidates = []
    for item in data["results"]:
        weather = item.get("weather", {})
        rain = weather.get("precipitation_probability")
        wind = weather.get("wind_speed_max", weather.get("wind_speed"))
        complete = not item.get("error") and weather.get("coverage", {}).get("complete", True)
        checks = [{"met": True, "not_met": False, "unknown": None}[check["status"]]
                  for check in _weather_condition_checks(item, criteria)]
        status = "excluded" if False in checks else "unknown" if not checks or None in checks else "eligible"
        candidates.append({"resolved_period": item.get("resolved_period"), "requested_time": item.get("requested_time"),
                           "precipitation_probability": rain, "wind_speed_max": wind,
                           "wind_gust": weather.get("wind_gust"),
                           "gust_complete": weather.get("field_periods", {}).get("wind_gust", {}).get("complete", True),
                           "complete": bool(complete), "status": status})
    eligible = [i for i, item in enumerate(candidates) if item["status"] == "eligible"]
    # Among eligible periods prefer lower wind, then lower rain; ties keep date order.
    best = min(eligible, key=lambda i: (candidates[i]["wind_speed_max"] if wind_limit is not None else 0,
                                      candidates[i]["precipitation_probability"] if rain_limit is not None else 0)) if eligible else None
    return {"precipitation_probability_below": rain_limit, "wind_speed_below_mps": wind_limit,
            "wind_threshold_is_reference": default_wind, "candidates": candidates, "best_index": best,
            "has_unknown": any(item["status"] == "unknown" for item in candidates),
            "probability_statistic": "daily" if request["period"] == "all_day" else "maximum_hourly"}
