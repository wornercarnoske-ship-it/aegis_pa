"""只投影已计算时间事实，供脱敏模板证据日志使用。"""

def _public_error(error) -> dict:
    """只保留用户能理解并能继续操作的时间错误信息。"""
    if not isinstance(error, dict):
        return {}
    return {
        key: error[key]
        for key in ("code", "message", "candidates")
        if error.get(key) not in (None, "", [])
    }


def time_summary_data(data):
    """整理一次时间计算结果，只留下程序已经算好的最终事实。"""
    if not isinstance(data, dict):
        return data
    if "results" in data:
        return {"results": [time_summary_data(item) for item in data["results"]]}
    operation = data.get("operation")
    result = {
        key: data[key]
        for key in (
            "operation",
            "target_name",
            "dates",
            "ambiguous",
            "local_datetimes",
            "daylight",
            "calendar_period",
            "period_start",
            "period_end",
            "total_days",
            "remaining_days",
        )
        if data.get(key) is not None
    }
    requested_fields = data.get("requested_fields") or []
    if "time" in requested_fields and data.get("time") is not None:
        result["final_time"] = data["time"]
    if data.get("date") is not None:
        result["final_date"] = data["date"]
    if data.get("weekday") is not None:
        result["final_weekday"] = data["weekday"]
    for key in ("difference_days", "reminder_time"):
        if key in data:
            result[key] = data[key]
    if operation == "arrival_time" and data.get("duration_source") == "model_estimate":
        duration_minutes = data.get("duration_minutes")
        if isinstance(duration_minutes, int) and not isinstance(duration_minutes, bool):
            duration_hours = duration_minutes / 60
            result["estimated_duration_hours"] = (
                int(duration_hours) if duration_hours.is_integer() else duration_hours
            )
    if operation in {"timezone_offset", "shift_utc_offset"}:
        for key in ("target_timezone", "target_iana_timezone", "target_is_dst"):
            if data.get(key) is not None:
                result[key] = data[key]
    if operation == "offset_difference":
        source_name = data.get("source_name")
        target_name = data.get("target_name")
        difference_seconds = data.get("offset_difference_seconds")
        if source_name and target_name and isinstance(difference_seconds, int):
            if difference_seconds == 0:
                result["same_utc_offset"] = True
            else:
                result["ahead_name"] = (
                    target_name if difference_seconds > 0 else source_name
                )
                result["behind_name"] = (
                    source_name if difference_seconds > 0 else target_name
                )
                difference_hours = abs(difference_seconds) / 3600
                result["difference_hours"] = (
                    int(difference_hours)
                    if difference_hours.is_integer()
                    else difference_hours
                )
    if "error" in data:
        result["error"] = _public_error(data["error"])
    if "weather_error" in data:
        result["weather_error"] = _public_error(data["weather_error"])
    return result
