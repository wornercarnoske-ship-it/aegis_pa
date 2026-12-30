import re

from .schema import TimeWeatherParams


_OPEN_ACTIVITY_RECOMMENDATION = re.compile(
    r"未来[一二两三四五六七八九十\d]{1,3}天"
    r"(?:里|中)?哪(?:一)?天(?:最|更|比较)?适合(?:去)?"
    r"(?:野餐|露营|跑步|徒步|骑车|出游|户外活动)[？?。]?"
)
_ACTIVITY_RAIN_LIMIT = re.compile(
    r"(?P<activity>.+?)[，,。？?]?(?:降雨|下雨|降水)概率(?:要|必须)?"
    r"(?:低于|小于)(?P<percent>\d{1,3}(?:\.\d+)?)[%％][？?。]?"
)


def normalize_weather_params(data, question):
    data = {key: value for key, value in data.items() if key in TimeWeatherParams.model_fields}
    weather_time = data.get("weather_time")
    selection = weather_time.get("selection") if isinstance(weather_time, dict) else None
    conditions = data.get("weather_conditions")
    location = data.get("location")
    display_name = location.get("display_name") if isinstance(location, dict) else None
    original = "".join(question.split())
    if isinstance(display_name, str) and display_name:
        original = original.removeprefix(display_name)

    # 普通活动推荐按实际预报比较，不能把示例里的阈值当成用户条件。
    if isinstance(weather_time, dict) and weather_time.get("type") == "day_range":
        if _OPEN_ACTIVITY_RECOMMENDATION.fullmatch(original):
            data["weather_time"] = {key: value for key, value in weather_time.items() if key != "selection"}
            data.pop("weather_conditions", None)
            data["needs_analysis"] = True
            selection = conditions = None
        elif (limit := _ACTIVITY_RAIN_LIMIT.fullmatch(original)) and _OPEN_ACTIVITY_RECOMMENDATION.fullmatch(
                limit["activity"].rstrip("，,")):
            percent = float(limit["percent"])
            if percent <= 100:
                selection = {"precipitation_probability_below": percent / 100}
                data["weather_time"] = {**weather_time, "selection": selection}
                data.pop("weather_conditions", None)
                data["needs_analysis"] = False
                conditions = None

    fields = data.get("requested_weather_fields")
    if not isinstance(fields, list) or not fields or not all(isinstance(field, str) for field in fields):
        return data
    fields = list(dict.fromkeys(fields))
    for criteria in (selection, conditions):
        if not isinstance(criteria, dict):
            continue
        if criteria.get("precipitation_probability_below") is not None and "precipitation_probability" not in fields:
            fields.append("precipitation_probability")
        if (criteria.get("wind_speed_below_mps") is not None or criteria.get("prefer_light_wind") is True
                or criteria.get("wind_gust_below") is not None):
            if "wind" not in fields and "wind_speed" not in fields:
                fields.append("wind_speed")
        if criteria.get("require_no_alerts") is True and "alerts" not in fields:
            fields.append("alerts")
    data["requested_weather_fields"] = fields
    return data
