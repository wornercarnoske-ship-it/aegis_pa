"""Narrow fast path for complete voice requests with no interpretation to do."""

import re

_TIME = re.compile(r"(?P<city>[\u4e00-\u9fff]{2,5}?)?(?:现在|当前)?(?:几点(?:钟)?了?|时间是多少)")
_WEATHER = re.compile(
    r"(?P<before>现在|当前|今天|明天|后天)?(?P<city>[\u4e00-\u9fff]{2,5}?)"
    r"(?P<when>现在|当前|今天|明天|后天)?的?天气(?:怎么样|如何|怎样|预报)?"
)


def explicit_request(query: str, language: str) -> dict | None:
    """Only a full-string match and a known city may bypass the model."""
    from aegis_pa.connectors.weather_time import _CN_CITY_COORDS, _normalize_city

    text = re.sub(r"^(?:请问|帮我查(?:一?下)?|查一下)", "", query.strip()).strip(" ，。？?！!")
    weather = _WEATHER.fullmatch(text)
    clock = _TIME.fullmatch(text)
    if not weather and not clock:
        return None
    raw_city = (weather or clock)["city"] or ""
    if clock and raw_city in {"现在", "当前"}:
        raw_city = ""
    city = _normalize_city(raw_city)
    if raw_city and city not in _CN_CITY_COORDS:
        return None
    if raw_city and language != "zh-CN":
        # Let the model supply a localized display name.
        return None
    place = {"type": "named", "location": city, "display_name": city}
    if clock:
        return {
            "intent": "time", "operation": "current_time", "answer_language": language,
            "target_location": place if city else {"type": "request_timezone"},
            "requested_fields": ["time"],
        }
    if weather["when"] and weather["before"]:
        return None
    offset = {"今天": 0, "明天": 1, "后天": 2}.get(weather["when"] or weather["before"])
    return {
        "intent": "weather", "location": place, "answer_language": language,
        "weather_time": ({"type": "current"} if offset is None else
                         {"type": "day_period", "day_offset": offset, "period": "all_day"}),
        "requested_weather_fields": ["condition", "temperature", "precipitation"],
    }
