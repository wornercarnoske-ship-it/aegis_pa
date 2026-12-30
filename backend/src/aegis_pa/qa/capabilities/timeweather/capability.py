# timeweather 能力的六步总装；参数、执行、总结分别由同目录模块负责。
from pathlib import Path
from aegis_pa.qa.capabilities.base import Capability, Postprocess
from .relative_follow_up import cumulative_minutes, previous_period
from .schema import TimeWeatherParams
from .weather_params import normalize_weather_params
from . import validation, executor, summarizer

class TimeWeatherCapability(Capability):
    name = 'timeweather'
    description = 'timeweather' + '问答能力'
    intents = frozenset({'weather', 'time'})
    params_repair_hints = validation.REPAIR_ERROR_HINTS
    params_schema = TimeWeatherParams
    params_prompt_file = Path(__file__).parent / "prompts/params.md"
    summary_prompt_file = Path(__file__).parent / "prompts/analysis.md"
    # 公共收尾只翻译明确异语；固定答案与显式译文直出，超长保留全文。
    postprocess = Postprocess(translate=True, protected_terms=())

    def prepare_model_params(self, data, request):
        """整理模型填写的字段，再交给原有合同校验。"""
        data = dict(data)
        data.setdefault("answer_language", request.processing_language)
        if data.get("intent") == "weather":
            data = normalize_weather_params(data, request.question)
            daylight_fields = data.get("requested_weather_fields")
            location = data.get("location")
            # 模型可能把当前昼夜误填为天气属性；有其他天气指标或时段时仍按原合同校验。
            if (daylight_fields in (["daylight"], ["daylight", "time"], ["time", "daylight"])
                    and data.get("weather_time") == {"type": "current"}
                    and data.keys() <= validation.WEATHER_FIELDS | {"needs_analysis"}
                    and isinstance(location, dict)):
                target = {"type": "request_timezone"} if location == {"type": "request_coordinates"} else location
                return {
                    "intent": "time", "operation": "current_time", "target_location": target,
                    "requested_fields": ["daylight", "time"], "answer_language": data["answer_language"],
                }
        operation = data.get("operation")
        if data.get("intent") == "time" and isinstance(operation, str):
            if fields := validation.FIXED_TIME_REQUESTED_FIELDS.get(operation):
                data.setdefault("requested_fields", list(fields))
            if operation == "calendar_period_days":
                if period := previous_period(request.question, request.history):
                    data["calendar_period"] = period
                    data["requested_fields"] = ["remaining_days"]
                    data["target_location"] = {"type": "request_timezone"}
            if operation == "convert_time":
                minutes = cumulative_minutes(request.question, request.history)
                if minutes is not None:
                    data["source_time"] = {"type": "minute_offset", "offset": minutes}
                    data["source_location"] = data["target_location"] = {"type": "request_timezone"}
        if data.get("intent") == "weather" and "locations" not in data and "weather_time" not in data:
            location = data.get("location")
            queries = data.get("weather_queries")
            # 同城查询可共享地点。显式不同的地点交给原有互斥校验处理。
            if isinstance(location, dict) and isinstance(queries, list) and all(
                isinstance(query, dict) and query.get("location", location) == location for query in queries
            ):
                data.pop("location")
                data["weather_queries"] = [{**query, "location": location} for query in queries]
        return data

    # 检查地点、时间和指标的填写规则，并核对原话中的行程时长。
    def validate(self, params, request):
        return validation.check(params, request, semantic_confirmed=request.params_attempt > 1)

    # 按已确认的参数查询天气或计算时间，并保留可向用户说明的错误。
    async def execute(self, params, request):
        return await executor.run(params, request)

    # 将查询结果写成答案，并标出后续翻译时不能改动的事实。
    async def summarize(self, result, request):
        return await summarizer.summarize(result, request)
