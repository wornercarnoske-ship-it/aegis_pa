"""Identify requests for a calendar interval, not a price or a verbatim quotation."""

import re

_INTERVAL = re.compile(
    r"(?:入住|住)(?:几|多少)晚|(?:间隔|相隔|相差|隔|差)(?:多少|几)天"
    r"|住[一二两三四五六七八九十0-9]+晚.{0,4}(?:对吧|对吗|是吗)"
)
_TEXT_ONLY = re.compile(r"翻译|英文|怎么说|改写|润色|短信|原话|如何表达|不用算|不必计算")


def asks_interval(prompt: str) -> bool:
    return bool(_INTERVAL.search(prompt) and not _TEXT_ONLY.search(prompt))


def conversion_followup(text: str, history: list[dict]) -> dict | None:
    """Use the last completed conversion only for an unqualified new city."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from aegis_pa.connectors.weather_time import _CN_CITY_COORDS, _normalize_city

    subject = text.strip(" 。？?").removeprefix("那").removesuffix("呢").strip()
    city = _CN_CITY_COORDS.get(_normalize_city(subject))
    if not city or not history or history[-1].get("role") != "assistant":
        return None
    # A fresh user request or unrelated result ends the reference window.
    for node in reversed(history[:-1]):
        if node.get("role") == "user":
            return None
        if node.get("role") != "tool":
            continue
        if (
            node.get("tool_name") != "datetime_calc"
            or node.get("provenance") != "trusted_local"
            or not (node.get("meta") or {}).get("ok")
        ):
            return None
        data = node.get("details") or {}
        try:
            source = datetime.fromisoformat(data["source_time"])
            zone = ZoneInfo(data["timezone"])
            if source.tzinfo is None or not data.get("target_timezone"):
                return None
            local = source.astimezone(zone)
            return {
                "timezone": zone.key,
                "target_timezone": city[3],
                "date_expression": local.date().isoformat(),
                "time_of_day": local.strftime("%H:%M:%S"),
            }
        except (KeyError, TypeError, ValueError):
            return None
    return None
