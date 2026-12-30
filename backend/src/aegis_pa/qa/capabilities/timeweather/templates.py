"""天气、时间的全部语种文字与格式；事实只使用已查询或已计算的数据。"""

import logging
from importlib import import_module
from datetime import date
from string import Formatter

from babel.dates import format_date, format_skeleton, get_day_names
from babel.units import format_unit
from babel.numbers import format_decimal

from aegis_pa.qa.capabilities.common.answer_text import answer_char_limit
from .weather_render import _weather_facts, select_weather_period

logger = logging.getLogger(__name__)
LANGUAGES = ("zh-CN", "en-US", "es-US", "ja-JP", "ko-KR", "fr-FR", "de-DE", "pt-BR", "ru-RU", "ar-SA")

CONDITION_GROUP = {
    **dict.fromkeys(range(200, 233), "rain"),
    **dict.fromkeys(range(300, 322), "drizzle"),
    **dict.fromkeys(range(500, 532), "rain"),
    500: "light_rain", 501: "moderate_rain", 502: "heavy_rain", 503: "heavy_rain", 504: "heavy_rain", 511: "freezing_rain",
    **dict.fromkeys(range(600, 623), "snow"), 600: "light_snow", 602: "heavy_snow", 611: "sleet", 612: "sleet", 613: "sleet",
    **dict.fromkeys(range(701, 782), "mist"), 711: "smoke", 731: "dust", 751: "dust", 761: "dust", 762: "ash", 771: "squall", 781: "tornado",
    800: "clear", 801: "few_clouds", 802: "scattered_clouds", 803: "cloudy", 804: "overcast",
}
# 本身就表示有雨雪的天气状况组（雷暴 200～232 也归在 rain 里，统一写“有雨”）。
_WET_GROUPS = {"rain", "drizzle", "light_rain", "moderate_rain", "heavy_rain", "freezing_rain", "snow", "light_snow", "heavy_snow", "sleet"}
# ---------- 各语言文字：每种语言一个文件，见 languages/<语言>.py ----------
# 这里只按语言把它们收拢成“表名 → {语言: 内容}”，下面的拼句、检查逻辑 10 种语言共用。
# 例：FIELD_TEXT["ja-JP"]["temperature"] 就是 languages/ja_JP.py 里 FIELD_TEXT 的 "temperature" 条目。
_LANGUAGE_FILES = {language: import_module(f".languages.{language.replace('-', '_')}", __package__) for language in LANGUAGES}
_TABLE_NAMES = ("CONDITION_TEXT", "TIME_PHRASE", "FIELD_TEXT", "FIELD_LABEL", "WIND_DIRECTION", "CONDITION_CHECK", "NOTICE",
                "DATE_FORMAT", "JOINER", "TIME_WORDS", "TIME_STYLE", "TIME_DAYLIGHT", "TIME_TEXT", "NUMBER_WORDS", "NUMBER_IDIOMS",
                "RAIN_DENY", "RAIN_CLAIM", "NEGATION", "HEAT_DENY", "ALERT_DENY", "ALERT_MENTION", "HEAVY_CLAIM", "UNSUPPORTED_MENTION", "ADVICE_CUES", "SCRIPT", "CHAR_CLASS")
# 语言文件缺了某张表时先记成 None，由 check_templates() 报出“缺少条目”，服务启动失败。
(CONDITION_TEXT, TIME_PHRASE, FIELD_TEXT, FIELD_LABEL, WIND_DIRECTION, CONDITION_CHECK, NOTICE,
 DATE_FORMAT, JOINER, TIME_WORDS, TIME_STYLE, TIME_DAYLIGHT, TIME_TEXT, NUMBER_WORDS, NUMBER_IDIOMS,
 RAIN_DENY, RAIN_CLAIM, NEGATION, HEAT_DENY, ALERT_DENY, ALERT_MENTION, HEAVY_CLAIM, UNSUPPORTED_MENTION,
 ADVICE_CUES, SCRIPT, CHAR_CLASS) = (
    {language: getattr(module, name, None) for language, module in _LANGUAGE_FILES.items()}
    for name in _TABLE_NAMES
)


def number(value, language):
    # 小数点按各语言习惯（德、法、葡、俄写逗号）；不加千位分隔符。
    return format_decimal(value, format="0.##########", locale=language.replace("-", "_"), group_separator=False)


def date_text(value, language, *, compact=False):
    parsed = date.fromisoformat(value[:10]) if isinstance(value, str) else value
    return format_date(parsed, format=DATE_FORMAT[language][1 if compact else 0], locale=language.replace("-", "_"))


def clock_text(value, language):
    # 天气和时间共用同一套钟点写法（中文“晚上9点”、日文“21時”、其他语言 24 小时制“21:00”），同一句里不会出现两种写法。
    return _time_clock_text((value.split("T")[1] if "T" in value else value)[:5], language)


def notice(code, language, error=None, default="service_unavailable"):
    candidates = (error or {}).get("candidates", [])
    names = [", ".join(str(item[key]) for key in ("name", "state", "country") if item.get(key)) for item in candidates if isinstance(item, dict)]
    return NOTICE[language].get(code, NOTICE[language][default]).format(candidates="; ".join(names))


def _period_label(data, language, compact=False):
    expression = data.get("requested_time") or {}
    phrase = TIME_PHRASE[language]
    kind = expression.get("type")
    if kind == "current":
        return phrase["current"]
    period = data.get("resolved_period") or {}
    stamp = period.get("start", "")
    relative = {0: "today", 1: "tomorrow", 2: "day_after"}.get(expression.get("day_offset"))
    day = phrase[relative] if relative and kind in {"day_period", "day_time", "day_time_range"} else date_text(stamp, language, compact=True) if stamp else ""
    if kind in {"weekday_period", "weekday_time"} and stamp:
        day += JOINER[language]["space"] + get_day_names(locale=language.replace("-", "_"))[date.fromisoformat(stamp[:10]).weekday()]
    if kind == "day_time_range":
        return phrase["range"].format(date=day, start=clock_text(expression["start_time"], language), end=clock_text(expression["end_time"], language))
    if kind in {"day_time", "weekday_time", "local_datetime", "absolute", "hour_offset", "minute_offset"} and stamp:
        return phrase["at"].format(date=day, time=clock_text(stamp, language))
    period_text = phrase.get(expression.get("period"), "")
    # “今天＋时段”按各语言习惯说：中文“今天下午 / 今晚”，英文 “this afternoon / tonight”。
    if relative == "today" and kind == "day_period" and period_text:
        return phrase["today_night"] if expression.get("period") == "night" else phrase["today_with_period"].format(period=period_text)
    return JOINER[language]["space"].join(filter(None, (day, period_text)))


def _field_value(raw, facts, field, language):
    table, joiner = FIELD_TEXT[language], JOINER[language]
    n = lambda value: number(value, language)
    def missing():
        return table["missing"].format(field=FIELD_LABEL[language][field])
    def value_range(key, scale=1):
        if facts.get(key) is not None:
            return n(facts[key] / scale)
        low, high = facts.get(key + "_min"), facts.get(key + "_max")
        if low is not None and high is not None:
            return n(low / scale) if low == high else table["range"].format(min=n(low / scale), max=n(high / scale))
        if low is not None or high is not None:
            return table["minimum" if low is not None else "maximum"].format(value=n((low if low is not None else high) / scale))
        return None
    if field in {"condition", "precipitation"}:
        if field == "condition":
            return CONDITION_TEXT[language][CONDITION_GROUP.get(raw.get("condition_code"), "unknown")]
        likelihood = facts.get("precipitation_likelihood")
        if likelihood:
            return table["rain_" + likelihood]
        # 实况看过去1小时雨量，预报看预报雨量，两种说法分开，避免把预报说成“已经下了”。
        # 只读整理好的事实（和“模板输入”日志是同一份），不绕过去读原始数据。
        if facts.get("rain_1h") is not None:
            return table["rain_past_yes" if facts["rain_1h"] > 0 else "rain_past_no"]
        if facts.get("rain") is not None:
            return table["rain_forecast_yes" if facts["rain"] > 0 else "rain_forecast_no"]
        return CONDITION_TEXT[language][CONDITION_GROUP[raw["condition_code"]]] if raw.get("condition_code") in CONDITION_GROUP else missing()
    if field in {"wind", "wind_direction"}:
        directions = facts.get("wind_directions", [])
        direction = joiner["direction"].join(WIND_DIRECTION[language][item] for item in directions)
        direction = table["wind_direction"].format(value=direction) if direction else ""
        if field == "wind_direction":
            return direction or missing()
        return joiner["item"].join(filter(None, (direction, _field_value(raw, facts, "wind_speed", language))))
    if field == "wind_speed":
        key = "wind_speed" if facts.get("wind_speed") is not None else "wind_speed_max"
        parts = [table[key].format(value=n(facts[key]))] if facts.get(key) is not None else [missing()]
        if facts.get("wind_gust") is not None:
            parts.append(table["wind_gust"].format(value=n(facts["wind_gust"])))
        return joiner["item"].join(parts)
    if field == "feels_like" and facts.get("feels_like_at_times"):
        # 分时段体感温度每段各带单位，写成“体感温度中午26℃，夜间14℃”。
        return table["feels_like_times"].format(value=joiner["item"].join(
            table[key].format(value=n(value)) for key, value in facts["feels_like_at_times"].items()))
    if field == "visibility" and (facts.get("visibility") or facts.get("visibility_min") or 0) >= 10000:
        # 天气接口能见度最多只报到 10 公里，到顶时要写“10公里或以上”，不能当成正好 10 公里。
        return table["visibility_cap"].format(value=n(10))
    elif field in {"temperature", "feels_like", "humidity", "visibility"}:
        value = value_range(field, 1000 if field == "visibility" else 1)
    elif field in {"sunrise", "sunset"}:
        value = clock_text(facts[field], language) if facts.get(field) else None
    else:
        key = {"precipitation_probability": "precipitation_probability_percent", "precipitation_amount": "precipitation_amount_mm"}.get(field, field)
        value = n(facts[key]) if facts.get(key) is not None else None
        # 一段时间的降水概率是逐小时里的最大值，要说清楚，不能当成整段的累计概率。
        if field == "precipitation_probability" and value is not None and "coverage" in raw:
            return table["precipitation_probability_max"].format(value=value)
    if value is None:
        return missing()
    return table[field].format(value=value, hours=n(facts.get("precipitation_hours", 1)))


def _feels_difference(facts, language):
    """体感温度减气温：两者都是区间时按“低对低、高对高”算，如气温34至35、体感39至41 → 高5至6。数据不全返回空串。"""
    def bounds(key):
        if facts.get(key) is not None:
            return facts[key], facts[key]
        return facts.get(key + "_min"), facts.get(key + "_max")
    air, feels = bounds("temperature"), bounds("feels_like")
    if None in (*air, *feels):
        return ""
    low, high = sorted((feels[0] - air[0], feels[1] - air[1]))
    table, joiner = FIELD_TEXT[language], JOINER[language]
    if abs(low) < 1 and abs(high) < 1:
        return joiner["item"] + table["feels_same"]
    key = "feels_higher" if low + high > 0 else "feels_lower"
    low, high = sorted((abs(low), abs(high)))
    value = number(low, language) if low == high else table["range"].format(min=number(low, language), max=number(high, language))
    return joiner["item"] + table[key].format(value=value)


def _to_fahrenheit(facts):
    """把气温、体感温度（含分时段体感）从摄氏度换算成华氏度并取整：°F = °C × 9/5 + 32。"""
    convert = lambda value: round(value * 9 / 5 + 32) if isinstance(value, (int, float)) and not isinstance(value, bool) else value
    keys = {"temperature", "temperature_min", "temperature_max", "feels_like", "feels_like_min", "feels_like_max"}
    converted = {key: convert(value) if key in keys else value for key, value in facts.items()}
    if isinstance(facts.get("feels_like_at_times"), dict):
        converted["feels_like_at_times"] = {key: convert(value) for key, value in facts["feels_like_at_times"].items()}
    return converted


def _render_checks(result, language):
    """活动条件核对：先写总结论，再按地点/时段逐条写“数值、阈值、是否满足”；结论由程序判断，不调用模型。"""
    table, joiner = CONDITION_CHECK[language], JOINER[language]
    rows = []
    for row in result["results"]:
        clauses = []
        for check in row["checks"]:
            field = check["field"]
            if field == "no_active_alerts":
                clauses.append(table[field] + joiner["colon"] + table["unknown"])
                continue
            label = table["hourly_probability" if field == "precipitation_probability" and row["probability_statistic"] == "maximum_hourly" else field]
            text = table["check_missing" if check["status"] == "unknown" else "check"].format(field=label, value=number(check["value"], language) if check["value"] is not None else "", limit=number(check["limit"], language), unit=table[check["unit"]], status=table[check["status"]])
            clauses.append(text + (table["reference"] if check.get("reference") else ""))
        # 多个地点时每行前面带地名，否则分不清哪条是哪个城市；时段名为空时不拼冒号。
        location = row.get("location") or {}
        name = (location.get("display_name") or location.get("name", "")) if len(result["results"]) > 1 else ""
        label = joiner["place"].join(filter(None, (name, _period_label(row, language))))
        rows.append((label + joiner["colon"] if label else "") + joiner["day"].join(clauses))
    return _sentences([table["overall_" + result["status"]], *rows], language)


def _render_selection(selection, language):
    """多日挑选：结论、筛选条件、统计口径说明，再逐个时段写数值和“符合/不符合/数据不足”；不拿缺失数据猜结论。"""
    table, joiner = CONDITION_CHECK[language], JOINER[language]
    n = lambda value: number(value, language)
    rows = selection["candidates"]
    best = selection["best_index"]
    if best is not None:
        head = table["best"].format(date=_period_label(rows[best], language))
        if selection["has_unknown"]:
            head += joiner["item"] + table["partial"]
    else:
        head = table["partial_none" if selection["has_unknown"] else "none"]
    criteria = []
    if selection["precipitation_probability_below"] is not None:
        criteria.append(table["criterion_rain"].format(value=n(selection["precipitation_probability_below"] * 100)))
    if selection["wind_speed_below_mps"] is not None:
        criteria.append(table["criterion_wind"].format(value=n(selection["wind_speed_below_mps"])))
    sentences = [head, table["criteria"].format(items=joiner["list"].join(criteria))]
    if selection["wind_threshold_is_reference"]:
        sentences.append(table["wind_reference"])
    if selection["probability_statistic"] == "maximum_hourly":
        sentences.append(table["hourly_notice"])
    for row in rows:
        values = []
        if row["precipitation_probability"] is not None:
            values.append(table["row_rain"].format(value=n(row["precipitation_probability"] * 100)))
        if row["wind_speed_max"] is not None:
            values.append(table["row_wind"].format(value=n(row["wind_speed_max"])))
        if row["wind_gust"] is not None:
            values.append(table["row_gust"].format(value=n(row["wind_gust"])) + ("" if row["gust_complete"] else table["gust_incomplete"]))
        state = table["unknown_row" if row["status"] == "unknown" else row["status"]]
        if not row["complete"] and row["status"] != "unknown":
            state += joiner["item"] + table["incomplete"]
        sentences.append(_period_label(row, language) + joiner["colon"] + joiner["item"].join([*values, state]))
    return _sentences(sentences, language)


def _sentences(parts, language):
    # 多句拼接：每句首字母大写（英文等），句与句之间用本语种句号分隔。
    joiner = JOINER[language]
    return joiner["sentence"].join(part[:1].upper() + part[1:] for part in parts) + joiner["end"]


def render_weather_facts(data, params, language, *, compact=False):
    fields = params.get("requested_weather_fields", []) if isinstance(params, dict) else params.requested_weather_fields or []
    # 没指定要哪些指标时（如“时间+天气”组合题只说“天气怎么样”），默认写天气状况和气温，不能输出空答案。
    fields = fields or ["condition", "temperature"]
    joiner = JOINER[language]
    if data.get("condition_result"):
        answer = _render_checks(data["condition_result"], language)
    elif select_weather_period(data):
        answer = _render_selection(select_weather_period(data), language)
    elif "results" in data:
        parts = [render_weather_facts(item, params, language, compact=compact) for item in data["results"]]
        if all(item.get("error") for item in data["results"]) and len(set(parts)) == 1:
            return parts[0]
        answer = joiner["day"].join(part.removesuffix(joiner["end"]) for part in parts) + joiner["end"]
    elif data.get("error"):
        code = data["error"].get("code")
        # 天气查询失败时，问到的其他不支持项（紫外线、花粉、雷阵雨/预警）仍要逐项说明，不能被这一条提示盖掉。
        others = [notice(item, language) for item in ("UV_UNAVAILABLE", "POLLEN_UNAVAILABLE", "ALERTS_UNAVAILABLE")
                  if item != code and item.split("_")[0].lower() in fields]
        answer = joiner["space"].join([notice(code, language, data["error"]), *others])
    else:
        raw = data.get("weather", {})
        facts = _weather_facts(raw, fields)
        fahrenheit = (params.get("temperature_unit") if isinstance(params, dict) else getattr(params, "temperature_unit", None)) == "fahrenheit"
        if fahrenheit:
            facts = _to_fahrenheit(facts)
        clauses, notices = [], []
        for field in fields:
            code = {"uv": "UV_UNAVAILABLE", "pollen": "POLLEN_UNAVAILABLE", "alerts": "ALERTS_UNAVAILABLE"}.get(field)
            if code:
                notices.append(notice(code, language))
                if field != "alerts":
                    continue
                if "condition" not in fields:
                    clauses.append(_field_value(raw, facts, "condition", language))
                continue
            # 同时问了天气状况时，下面两种情况不再单写降雨句，避免“小雨，……，有降雨”这种重复：
            # 降雨没有单独数据；或天气状况本身就是雨雪（降雨可能性等级除外，它补充了“有多大可能”）。
            if field == "precipitation" and "condition" in fields and not facts.get("precipitation_likelihood") and (
                    facts.get("rain_1h", facts.get("rain")) is None or CONDITION_GROUP.get(raw.get("condition_code"), "") in _WET_GROUPS):
                continue
            if field == "air_quality":
                aqi = data.get("air_quality", {}).get("aqi")
                # 天气接口的空气质量是 1～5 级（1 最好），写成等级词，不写数字，免得被当成 0～500 的国标指数。
                clause = FIELD_TEXT[language][field].format(value=FIELD_TEXT[language][f"aqi_{aqi}"]) if aqi in {1, 2, 3, 4, 5} else FIELD_TEXT[language]["missing"].format(field=FIELD_LABEL[language][field])
            else:
                clause = _field_value(raw, facts, field, language)
            # 同时问了气温和体感温度时，程序补一句算好的差值（如“体感比气温高5至6℃”），判断句里不写数字。
            if field == "feels_like" and "temperature" in fields:
                clause += _feels_difference(facts, language)
            # 华氏度：数值已换算，这里把各语言的摄氏度符号（℃、°C、°م）统一换成 °F。
            if fahrenheit and field in {"temperature", "feels_like"}:
                clause = clause.replace("℃", "°F").replace("°C", "°F").replace("°م", "°F")
            coverage = raw.get("field_periods", {}).get(field, raw.get("coverage"))
            if coverage and not coverage.get("complete", True):
                clause += FIELD_TEXT[language]["coverage"].format(start=clock_text(coverage["start"], language), end=clock_text(coverage["end"], language))
            clauses.append(clause)
        location = data.get("location", {})
        # 优先用填参给的目标语种展示名（如“北京”）；没有时退回查询名，美国同名城市再补上州名。
        name = location.get("display_name") or location.get("name", "")
        # 用户所在位置不写地名（和时间答案一致），直接说“现在晴，气温25℃”。
        if name.casefold() == "current location" or name == "当前位置":
            name = ""
        if name and location.get("state") and not location.get("display_name"):
            name += ", " + location["state"]
        separator = joiner["compact"] if compact else joiner["item"]
        period = _period_label(data, language, compact)
        facts_text = separator.join(clauses)
        # 地名和时段都没有时只写事实，避免英文出现“: temperature …”这种开头。
        # 地名和时段之间的连接：中文直接连（北京明天），日文用“の”（東京の明日），其他语言空格。
        label = joiner["place"].join(filter(None, (name, period)))
        answer = (joiner["heading"].format(label=label, facts=facts_text) if label else facts_text) if clauses else ""
        # 没有地名时句子可能以小写开头（如英文 “now: …”），首字母改大写。
        answer = answer[:1].upper() + answer[1:] + joiner["end"] if answer else ""
        answer = joiner["space"].join(filter(None, [answer, *notices]))
    if not compact and len(answer) > answer_char_limit(language):
        answer = render_weather_facts(data, params, language, compact=True)
        if len(answer) > answer_char_limit(language):
            logger.info("天气模板超长 | language=%s length=%s 完整优先", language, len(answer))
    return answer


# ---------- 时间答案 ----------
# 句式沿用改造前已上线、并有测试锁定的写法；各语言的文字全部在 languages/<语言>.py 的 TIME_WORDS、TIME_STYLE、TIME_DAYLIGHT、TIME_TEXT。


def _time_date_text(value: str, language: str) -> str:
    # 中日韩写“2026年10月30日”这类，其他语言写 ISO 日期 2026-10-30（由各语言 TIME_TEXT["date"] 决定）。
    parsed = date.fromisoformat(value)
    return TIME_TEXT[language]["date"].format(y=parsed.year, m=parsed.month, d=parsed.day, iso=value)


def _time_clock_text(value: str, language: str, clock_format: str | None = None) -> str:
    # 中文按“早上6点50分”（12 小时制加时段词），日文“6時50分”，韩文“6시 50분”，其他语言 24 小时制 HH:MM。
    # 用户明确要求12小时制（clock_format="12h"）时：英文 11:32 AM，日文 午前11時32分，韩文 오전 11시 32분；中文本来就是12小时制，不变。
    text = TIME_TEXT[language]
    hour, minute = map(int, value.split(":"))
    if clock_format == "12h" and not text["twelve_hour"]:
        pattern = text["clock_12h_with_minute" if minute else "clock_12h_whole"]
        return pattern.format(ampm=text["am_pm"][hour >= 12], hour=hour % 12 or 12, minute=minute, mm=f"{minute:02d}")
    period = next((word for bound, word in text["clock_periods"] if hour < bound), "")
    shown = hour - 12 if text["twelve_hour"] and hour > 12 else hour
    pattern = text["clock_with_minute" if minute else "clock_whole"]
    return pattern.format(period=period, hour=shown, minute=minute, hh=f"{hour:02d}", mm=f"{minute:02d}")


def _time_date_label(expression: dict, language: str) -> str:
    # 相对日期做主语（只有中文配了“今天、明天、下周五”，其他语言为空，直接写完整日期和星期）。
    text = TIME_TEXT[language]
    kind = expression.get("type")
    if kind == "current":
        return text["today"]
    if kind == "day_period" and text["relative_days"]:
        offset = expression["day_offset"]
        return text["relative_days"].get(str(offset)) or text["days_after" if offset > 0 else "days_before"].format(n=abs(offset))
    if kind == "weekday_period" and str(expression["week_offset"]) in text["week_prefix"]:
        return text["week_prefix"][str(expression["week_offset"])] + TIME_WORDS[language][0].split()[expression["weekday"] - 1]
    return ""


def _duration_text(minutes: int, language: str) -> str:
    """时长写成“9小时27分钟 / 27分钟 / 2小时”。"""
    text = TIME_TEXT[language]
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return text["duration_hm"].format(h=hours, m=rest)
    return text["duration_h"].format(h=hours) if hours else text["duration_m"].format(m=rest)


def render_time(data: dict, language: str, clock_format: str | None = None) -> str:
    """用程序已经算好的时间事实写出目标语种答案，跨日和重复时刻也说清楚；不读问题、不调用模型。"""
    words, style, text = TIME_WORDS[language], TIME_STYLE[language], TIME_TEXT[language]
    end = text["end"]
    weekdays = words[0].split()
    name = data.get("target_name", "")
    name = "" if name.casefold() == "current location" or name == "当前位置" else name
    prefix = text["prefix"].format(name=name) if name else ""
    if "results" in data:
        return " ".join(render_time(item, language, clock_format) for item in data["results"])
    if data.get("error"):
        # 地点有歧义、找不到等有专门提示（会列出候选地点）；其他错误统一说“暂时无法获取该地点的时间”。
        return notice(data["error"].get("code"), language, data["error"], default="time_unavailable")
    if data.get("ambiguous"):
        # 两个可能时刻都保留偏移，不能在夏令时回拨时擅自选一个。
        return prefix + words[8] + ": " + "; ".join(data["local_datetimes"]) + end
    operation = data.get("operation")
    if operation == "calendar_period_days":
        period = data["calendar_period"]
        locale = language.replace("-", "_")
        unit_length = "short" if language in {"zh-CN", "ja-JP", "ko-KR", "pt-BR", "ar-SA"} else "long"
        if period["type"] == "week":
            week_keys = {-1: "period_last_week", 0: "period_this_week", 1: "period_next_week"}
            label = text[week_keys[period["week_offset"]]]
        else:
            label = format_skeleton("yMMMM", date.fromisoformat(data["period_start"]), locale=locale)
        return " ".join(
            text[f"period_{field}"].format(
                period=label, days=format_unit(data[field], "duration-day", length=unit_length, locale=locale)) + end
            for field in ("total_days", "remaining_days") if field in data
        )
    if operation == "offset_difference":
        difference = data["offset_difference_seconds"]
        if not difference:
            return words[4] + end
        ahead, behind = [style[0] if value.casefold() == "current location" or value == "当前位置" else value
                         for value in (data["target_name"], data["source_name"])]
        if difference < 0:
            ahead, behind = behind, ahead
        return words[3].format(ahead=ahead, behind=behind, hours=f"{abs(difference)/3600:g}") + end
    if operation in {"timezone_offset", "shift_utc_offset"}:
        return prefix + data["target_timezone"] + end
    if operation == "time_until":
        # “现在是23:33，距离0:00还有27分钟。”跨日时目标写上日期；目标已过、按下一次算时补一句说明。
        target = _time_clock_text(data["time"], language, clock_format)
        if data.get("crosses_date"):
            target = _time_date_text(data["date"], language) + text["facts_join"] + target
        answer = prefix + text["until"].format(
            now=_time_clock_text(data["now_time"], language, clock_format), target=target,
            duration=_duration_text(data["duration_minutes"], language)) + end
        if data.get("rolled"):
            answer += " " + text["until_rolled"].format(time=_time_clock_text(data["time"], language, clock_format)) + end
        return answer
    fields = set(data.get("requested_fields", ["date", "weekday"] if "dates" in data else []))
    if "difference_days" in data:
        start, target = [_time_date_text(value, language) for value in data["dates"]]
        days = abs(data["difference_days"])
        weekday = weekdays[date.fromisoformat(data["dates"][-1]).weekday()]
        # 从今天算起、目标日已经过去（差值为负）：直接说“已经过去N天”，免得“相差24天”被听成“还有24天”。
        expressions = data.get("date_expressions") or []
        past = data["difference_days"] < 0 and bool(expressions) and expressions[0].get("type") == "current"
        answer = text["difference_past" if past else "difference"].format(start=start, target=target, days=days)
        weekday_text = text["difference_past_weekday" if past else "difference_weekday"]
        return answer + (weekday_text.format(target=target, weekday=weekday) if "weekday" in fields else "") + end
    if "dates" in data:
        expressions = data.get("date_expressions", [])
        parts = []
        for i, value in enumerate(data["dates"]):
            formatted = _time_date_text(value, language)
            weekday = weekdays[date.fromisoformat(value).weekday()]
            label = _time_date_label(expressions[i], language) if i < len(expressions) else ""
            if label:
                # 有相对日期（如“下周一”）时：下周一是2026年9月21日；星期已在标签里就不再重复。
                parts.append(text["date_labeled"].format(label=label, date=formatted)
                             + (weekday if "weekday" in fields and weekday not in label else ""))
            else:
                parts.append(text["date_weekday"].format(date=formatted, weekday=weekday) if "weekday" in fields else formatted)
        answer = prefix + text["dates_join"].join(parts) + end
        # 今年第几天、还剩几天（按第一个日期算）；下个月同一天落到月底时说明一句
        first = _time_date_text(data["dates"][0], language)
        year = date.fromisoformat(data["dates"][0]).year
        if "day_of_year" in data:
            answer += " " + text["day_of_year"].format(date=first, year=year, n=data["day_of_year"]) + end
        if "days_left_in_year" in data:
            answer += " " + text["days_left_in_year"].format(date=first, year=year, n=data["days_left_in_year"]) + end
        for note in data.get("date_notes") or []:
            if note.get("month_end_from_day"):
                answer += " " + text["month_end_note"].format(day=note["month_end_from_day"]) + end
    else:
        # 抵达必须说清日期；普通换算按所问字段回答，实际跨日时补上日期和星期。
        complete_date = operation == "arrival_time" or data.get("crosses_date")
        parts = []
        if "date" in fields or complete_date:
            parts.append(_time_date_text(data["date"], language))
        if "weekday" in fields or complete_date or (operation == "convert_time" and "date" in fields):
            parts.append(weekdays[date.fromisoformat(data["date"]).weekday()])
        if "time" in fields or "daylight" in fields or operation == "arrival_time":
            parts.append(_time_clock_text(data["time"], language, clock_format))
        if "utc_offset" in fields:
            parts.append(data["target_timezone"])
        if not parts:
            return prefix + words[7] + end
        facts = text["facts_join"].join(parts)
        index = 1 if operation == "current_time" else 3 if operation == "arrival_time" else 2
        answer = style[index if name else index + 3].format(name=name, facts=facts) + end
        if "daylight" in fields:
            daylight = TIME_DAYLIGHT[language]
            status = (data.get("daylight") or {}).get("status")
            answer = daylight[2 if status in {"day", "night"} else 3].format(
                name=name or style[0], time=facts, period=daylight[0 if status == "day" else 1],
            ) + end
        # 只问日期、星期时的特殊句式（目前只有西语配了，其他语言为空串不生效）。
        if text["date_only"] and not fields.intersection({"time", "daylight"}) and operation != "arrival_time":
            answer = (text["date_only_named"].format(name=name, facts=facts) if name else text["date_only"].format(facts=facts)) + end
        expression = data.get("source_time", {})
        # “再过3小时是…/3小时前是…”，10 种语言各自写在 TIME_TEXT 的 later/earlier。
        unit = text.get(expression.get("type"), "") if expression.get("type") in {"hour_offset", "minute_offset"} else ""
        offset = expression.get("offset")
        if text["later"] and unit and operation == "convert_time" and not name and isinstance(offset, (int, float)) and not isinstance(offset, bool):
            answer = text["later" if offset >= 0 else "earlier"].format(offset=f"{abs(offset):g}", unit=unit, facts=facts) + end
    if data.get("duration_source") == "model_estimate":
        answer = words[5].format(hours=f"{data['duration_minutes']/60:g}", answer=answer)
    if data.get("reminder_time"):
        answer += " " + words[6].format(time=data["reminder_time"]) + end
    if operation == "calendar_dates" and "offset_difference_seconds" in data:
        answer += " " + render_time({**data, "operation": "offset_difference"}, language, clock_format)
    if len(answer) > answer_char_limit(language):
        logger.info("时间模板超长 | language=%s length=%s 完整优先", language, len(answer))
    return answer


# TIME_TEXT 里这几项各语言写法本来就不同（中文“{period}{hour}点”、英文“{hh}:{mm}”），只要求占位符在允许范围内。
_FLEXIBLE_TIME_TEXT = {"date": {"y", "m", "d", "iso"}, "clock_with_minute": {"period", "hour", "minute", "hh", "mm"},
                       "clock_whole": {"period", "hour", "minute", "hh", "mm"},
                       "clock_12h_with_minute": {"ampm", "hour", "minute", "mm"},
                       "clock_12h_whole": {"ampm", "hour", "minute", "mm"}}
# 词表（判断句检查、问法提示）各语言条数可以不同；含数字字的常用词可以没有。
_WORD_TABLES = {"NUMBER_WORDS", "RAIN_DENY", "RAIN_CLAIM", "NEGATION", "HEAT_DENY", "ALERT_DENY", "ALERT_MENTION", "HEAVY_CLAIM", "UNSUPPORTED_MENTION", "ADVICE_CUES"}


def check_templates():
    """语言文件缺表、缺条目、占位符不一致时阻止服务启动。本地模板逐条对照中文。"""
    def fields(text):
        return {field for _, field, _, _ in Formatter().parse(text) if field is not None} if isinstance(text, str) else set()
    for name in _TABLE_NAMES:
        table = globals()[name]
        if set(table) != set(LANGUAGES):
            raise ValueError(f"天气时间模板语种不完整：{name}")
        reference = table["zh-CN"]
        for language, entries in table.items():
            if entries is None or (name in _WORD_TABLES and not entries):
                raise ValueError(f"天气时间模板缺少条目：{name}/{language}")
            if name in _WORD_TABLES or name == "NUMBER_IDIOMS":
                continue
            if name == "CHAR_CLASS":
                if entries not in {"cjk", "other"}:
                    raise ValueError(f"天气时间模板缺少条目：{name}/{language}")
                continue
            if isinstance(reference, dict):
                if set(entries) != set(reference):
                    raise ValueError(f"天气时间模板缺少条目：{name}/{language}")
                pairs = entries.items()
            else:
                if len(entries) != len(reference):
                    raise ValueError(f"天气时间模板缺少条目：{name}/{language}")
                pairs = enumerate(entries)
            for key, value in pairs:
                if name == "TIME_TEXT" and key in _FLEXIBLE_TIME_TEXT:
                    ok = fields(value) <= _FLEXIBLE_TIME_TEXT[key]
                elif name == "TIME_TEXT" and (value == "" or reference[key] == ""):
                    ok = True  # 某语言不用的特殊句式写空串
                else:
                    ok = fields(value) == fields(reference[key])
                if not ok:
                    raise ValueError(f"天气时间模板占位符不一致：{name}/{language}/{key}")


# 模块被导入时立即检查（registry 加载天气能力时就会导入到这里）：模板不全就让服务启动失败，不等到第一个用户请求才发现。
check_templates()
