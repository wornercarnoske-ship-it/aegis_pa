"""Calculate comparisons from dated weather observations on the active conversation branch."""

import math
import re


def comparison_context(prompt: str, path: list[dict]) -> str:
    if not re.search(r"温差|差几度|差多少度|哪个更暖|哪[边里]更[冷热]", prompt):
        return ""
    if "最低" in prompt or "体感" in prompt or "实时" in prompt:
        return ""
    series = {}
    for node in reversed(path[-32:]):
        if (
            node.get("role") != "tool"
            or node.get("tool_name") != "weather_forecast"
            or not (node.get("meta") or {}).get("ok")
            or node.get("provenance") != "trusted_api"
        ):
            continue
        facts = node.get("details") or {}
        city = facts.get("city", "")
        if facts.get("source") != "Open-Meteo" or not re.fullmatch(r"[\w .()'-]{1,64}", city or ""):
            continue
        if city in series:
            continue
        values = {}
        for row in facts.get("forecast") or []:
            if not isinstance(row, dict):
                continue
            day, value = row.get("date"), row.get("temp_max_c")
            if (
                isinstance(day, str)
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)
                and type(value) in (int, float)
                and math.isfinite(value)
            ):
                values[day] = value
        series[city] = values
    if len(series) != 2:
        return ""
    (a, left), (b, right) = series.items()
    overlap = sorted(left.keys() & right.keys())
    if not overlap:
        return ""
    notes = ["以下仅用于核对这两地、对应日期的最高温。若地点或日期不同请另查。"]
    gaps = {}
    for day in overlap:
        gap = abs(round(left[day] - right[day], 2))
        gaps[day] = gap
        notes.append(f"{day} {a} {left[day]}°C，{b} {right[day]}°C，两地最高温差 {gap:g}°C。")
    if len(gaps) > 1 and len(set(gaps.values())) == 1:
        notes.append("这些日期的两地最高温差相同。注意区分温度的变化和温差的变化。")
    return "\n".join(notes) + "\n"
