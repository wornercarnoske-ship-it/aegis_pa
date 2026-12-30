# ③执行天气、时间和组合题，业务错误转原 data.error。原位置：service/router.py；保留原分支和失败行为。

import logging
from datetime import datetime, timezone as utc_timezone
from aegis_pa.qa.capabilities.base import ExecutionResult
from .time_weather import get_weather, _execute_time, TimeWeatherError, WeatherRangeError, error_message, request_zone
from .weather_render import evaluate_weather_conditions
logger = logging.getLogger(__name__)
_TIME_WEATHER_FACT_LANGUAGE = 'en-US'
def roll_past_weekday(weather_time: dict, today: int) -> dict:
    """用户只说星期几（week_offset=0）而本周这天已经过去，问天气指的是下一个这天。
    例：今天周四（today=4）问“周一呢”→ 改成下周一；问“周日呢”→ 本周日不变。
    today 是用户所在时区的星期（1=周一…7=周日）。只改模型填的这一层；
    “这周末”拆出的周六周日不经过这里，过去的那天照旧跳过。"""
    if weather_time["type"] in {"weekday_period", "weekday_time"} and weather_time["week_offset"] == 0 \
            and weather_time["weekday"] < today:
        return {**weather_time, "week_offset": 1}
    return weather_time


# 根据所问指标选择天气、空气质量或时间任务，整理查询需要的参数。
def to_execution_params(decision, processing_language):
    if decision.intent == "weather":
        weather_fields = decision.requested_weather_fields
        product_fields = set(weather_fields) - {"uv", "alerts", "pollen"}
        if "alerts" in weather_fields:
            product_fields.add("condition")  # Keep alert intent, but fetch ordinary weather as a fallback.
        if "air_quality" in product_fields:
            weather_data_type = (
                "weather_and_air_quality"
                if len(product_fields) > 1
                else "air_quality"
            )
        elif product_fields:
            weather_data_type = "weather"
        else:
            weather_data_type = "pollen" if "pollen" in weather_fields else "uv" if "uv" in weather_fields else "alerts"
        return (
            "weather",
            {
                **({"weather_queries": [item.model_dump() for item in decision.weather_queries]}
                   if decision.weather_queries is not None else {
                       **({"locations": [ref.model_dump() for ref in decision.locations]}
                          if decision.locations is not None else {"location": decision.location.model_dump()}),
                       "time": decision.weather_time.model_dump(),
                   }),
                "weather_data_type": weather_data_type,
                "requested_weather_fields": weather_fields,
                **({"weather_conditions": decision.weather_conditions.model_dump()}
                   if decision.weather_conditions is not None else {}),
            },
        )
    if decision.intent == "time":
        return (
            "time",
            {
                "operation": decision.operation,
                "source_location": (
                    decision.source_location.model_dump()
                    if decision.source_location is not None
                    else {"type": "request_timezone"}
                ),
                "target_location": decision.target_location.model_dump() if decision.target_location else None,
                **({"target_locations": [ref.model_dump() for ref in decision.target_locations]}
                   if decision.target_locations is not None else {}),
                "source_time": (
                    decision.source_time.model_dump()
                    if decision.source_time is not None
                    else {"type": "current"}
                ),
                "requested_fields": decision.requested_fields,
                **({"date_expressions": [ref.model_dump() for ref in decision.date_expressions]}
                   if decision.date_expressions is not None else {}),
                **({"calendar_period": decision.calendar_period.model_dump()}
                   if decision.calendar_period is not None else {}),
                **{
                    key: getattr(decision, key)
                    for key in ("duration_source", "duration_minutes", "week_offset", "weather_at", "requested_weather_fields", "offset_hours", "reminder_time")
                    if getattr(decision, key) is not None
                },
            },
        )
    raise ValueError('天气时间能力收到其它 intent')

# 执行单地、多地或时间加天气查询，将各项结果和失败原因交给答案处理。
async def run(params, request):
    rid, query = request.rid, request.question
    out_language, model_context = request.processing_language, request.model_context
    longitude, latitude, timezone, user_id = request.longitude, request.latitude, request.timezone, request.user_id
    picked = to_execution_params(params, out_language)
    if picked[0] == "weather":
        locations = picked[1].get("locations")
        weather_queries = picked[1].get("weather_queries")
        grouped = bool(locations or weather_queries)
        queries = weather_queries or [
            {"location": location, "weather_time": picked[1]["time"]}
            for location in locations or [picked[1]["location"]]
        ]
        now = datetime.now(utc_timezone.utc)
        today = now.astimezone(request_zone(timezone) if timezone is not None else utc_timezone.utc).isoweekday()
        original_text = " ".join([query, *(turn.get("question", "") for turn in request.history)]).casefold()
        results = []
        for item in queries:
            location = item["location"]
            display_name = location.get("display_name")
            alias = display_name if display_name and display_name.casefold() in original_text else None
            item = {**item, "weather_time": roll_past_weekday(item["weather_time"], today)}
            try:
                data = await get_weather(
                    longitude if location["type"] == "request_coordinates" else None,
                    latitude if location["type"] == "request_coordinates" else None,
                    location.get("location"),
                    item["weather_time"],
                    picked[1]["weather_data_type"],
                    timezone,
                    _TIME_WEATHER_FACT_LANGUAGE,
                    user_id=user_id if user_id is not None else model_context.user_id,
                    request_id=model_context.trace_id,
                    original_question=query,
                    **({"location_alias": alias} if alias else {}),
                    requested_fields=picked[1]["requested_weather_fields"],
                    **({"now": now} if grouped else {}),
                )
            except TimeWeatherError as exc:
                if isinstance(exc, WeatherRangeError) or exc.code in {"UV_UNAVAILABLE", "POLLEN_UNAVAILABLE"}:
                    logger.info("链路 %s | weather 查询受限 | code=%s", rid, exc.code)
                else:
                    logger.warning("链路 %s | weather 失败 | code=%s", rid, exc.code)
                data = {"error": {"code": exc.code, "message": error_message(exc.code), **exc.details}}
                if grouped:
                    data["location"] = {"name": location.get("location", "current location")}
                    data["requested_time"] = item["weather_time"]
            # 填参给了目标语种的地点展示名时，带进结果，模板写答案时优先用它（如“北京”，而不是查询名 Beijing）。
            if location.get("display_name"):
                for entry in data.get("results", [data]):
                    if isinstance(entry.get("location"), dict):
                        entry["location"] = {**entry["location"], "display_name": location["display_name"]}
            results.append(data)
        items = [entry for item in results for entry in item.get("results", [item])]
        source = "time_weather_error" if all("error" in item for item in items) else "third_party_weather"
        data = {"results": results} if grouped else results[0]
        if picked[1].get("weather_conditions"):
            data["condition_result"] = evaluate_weather_conditions(data, picked[1]["weather_conditions"])
        return ExecutionResult(route="weather", source=source, data=data, summary_options={"requested_weather_fields": picked[1]["requested_weather_fields"], "needs_analysis": params.needs_analysis, "temperature_unit": params.temperature_unit, 'finish_question': query})

    if picked[0] == "time":
        time_args = dict(picked[1])
        weather_at = time_args.pop("weather_at", None)
        requested_weather_fields = time_args.pop("requested_weather_fields", None)
        try:
            data = await _execute_time(
                **time_args,
                request_timezone=timezone,
                language=_TIME_WEATHER_FACT_LANGUAGE,
                user_id=user_id if user_id is not None else model_context.user_id,
                request_id=model_context.trace_id,
                original_question=query,
            )
        except TimeWeatherError as exc:
            logger.warning("链路 %s | time 失败 | code=%s", rid, exc.code)
            message = error_message(exc.code)
            return ExecutionResult(route="time", source="time_weather_error", data={"error": {"code": exc.code, "message": message, **exc.details}}, summary_options={'finish_question': query})
        if weather_at and not data.get("ambiguous"):
            location = time_args[f"{weather_at}_location"]
            weather_time = (
                {"type": "local_date", "date": data["dates"][0], "period": "all_day"}
                if time_args["operation"] == "calendar_dates"
                else {"type": "current"} if time_args["operation"] == "current_time"
                else {"type": "absolute", "datetime": data["source_datetime" if weather_at == "source" else "local_datetime"]}
            )
            try:
                if location["type"] == "fixed_offset":
                    raise TimeWeatherError("LOCATION_NOT_FOUND")
                weather = await get_weather(
                    longitude if location["type"] == "request_timezone" else None,
                    latitude if location["type"] == "request_timezone" else None,
                    location.get("location"), weather_time, "weather", timezone, _TIME_WEATHER_FACT_LANGUAGE,
                    user_id=user_id if user_id is not None else model_context.user_id, request_id=model_context.trace_id,
                    original_question=query,
                    requested_fields=requested_weather_fields,
                )
            except TimeWeatherError as exc:
                data["weather_error"] = {
                    "code": exc.code,
                    "message": error_message(exc.code),
                    **exc.details,
                }
            else:
                # 和单独问天气一样：地点带了目标语种展示名（如“伦敦”）就带进天气结果，模板优先用它。
                if location.get("display_name") and isinstance(weather.get("location"), dict):
                    weather["location"] = {**weather["location"], "display_name": location["display_name"]}
                return ExecutionResult(route="time_weather", source="datetime_third_party_weather", data={"time": data, "weather": weather}, summary_options={"requested_weather_fields": requested_weather_fields, "temperature_unit": params.temperature_unit, 'finish_question': query, "clock_format": params.clock_format})
        # 12小时制和“要不要写判断句”交给答案环节：模板按 clock_format 写钟点，needs_analysis 决定是否补判断句。
        return ExecutionResult(route="time", source="datetime", data=data, summary_options={
            "requested_weather_fields": requested_weather_fields or [], 'finish_question': query,
            "clock_format": params.clock_format, "needs_analysis": params.needs_analysis})
