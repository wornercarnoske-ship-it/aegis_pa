from __future__ import annotations

import re

from aegis_pa.connectors.weather_time import _CITY_ALIASES, _CN_CITY_COORDS
from aegis_pa.runtime.public_search import (
    _CN_NUM_MAP,
    _HOTEL_LIMIT_CHANGE,
    _HOTEL_STAY,
)

from .privacy import is_public_question

# The dictionary is deliberately finite. An unknown span is never a public search term
# merely because a model or a tool previously called it a city.
_PLACES = set(_CN_CITY_COORDS) | {
    "苏州",
    "无锡",
    "宁波",
    "嘉兴",
    "常州",
    "金华",
    "扬州",
    "天津",
    "济南",
    "青岛",
    "郑州",
    "福州",
    "厦门",
    "珠海",
    "长沙",
    "三亚",
    "海口",
    "昆明",
    "大连",
    "合肥",
    "桂林",
    "南宁",
    "沈阳",
    "哈尔滨",
    "拉萨",
    "贵阳",
    "兰州",
    "石家庄",
    "乌鲁木齐",
    "澳门",
    "京都",
    "大阪",
    "首尔",
    "巴黎",
    "横滨",
    "悉尼",
    "曼谷",
    "多伦多",
    "柏林",
    "洛杉矶",
    "旧金山",
    "西雅图",
    "温哥华",
    "迪拜",
    "札幌",
    "马德里",
    "罗马",
    "墨尔本",
}
_EN = set(_CITY_ALIASES) | set("Paris Seoul Seattle Osaka Vancouver Sydney Toronto".lower().split())
_CITY = re.compile(
    "|".join(sorted(_PLACES, key=len, reverse=True))
    + r"|(?<![A-Za-z])(?:"
    + "|".join(map(re.escape, sorted(_EN, key=len, reverse=True)))
    + r")(?![A-Za-z])",
    re.IGNORECASE,
)
_NONPUBLIC = re.compile(
    r'["“”「」『』]|<[^>]+>|日程|日历|会场|会议|简报|资料|语音记录|转述|翻译|译成|'
    r"\b(?:email|mail|inbox|meeting|calendar|translate|memo|messages?)\b|https?://",
    re.IGNORECASE,
)
_HOTEL = re.compile(
    r"宾馆|酒店|旅馆|民宿|住宿|住处|住的地方|\b(?:hotels?|lodging|place to stay)\b", re.IGNORECASE
)
_AREA = re.compile(r"(?:在|住|靠近|找|市|区|的)?([一-龥]{2,8})(?:附近|一带|周边)")
_REQUIREMENTS = re.compile(
    rf"{_HOTEL_STAY.pattern}|(?:下下?|本|这)?(?:周|星期)[一二三四五六日天]|"
    r"今天|今晚|明天|明晚|后天|\d{1,2}月\d{1,2}[日号]|近地铁|大床房?|双床房?|含早|可免费取消|免费取消|可带宠物"
)
_BUDGET_CAP = re.compile(
    r"(?:每晚|一晚|预算)?(?:不要超过|不超过|最多|不高于)\s*([1-9]\d{1,4}|[一二两三四五六七八九百千]{2,6})\s*(?:元|块)?"
)
_PRICE = re.compile(r"([1-9]\d{1,4}|[一二两三四五六七八九百千]{2,6})\s*(?:元|块)(?:以内|以下|封顶)")


def cities(text: str) -> list[str]:
    return list(dict.fromkeys(m[0] for m in _CITY.finditer(text)))


def changes_location(text: str) -> bool:
    """Do not silently reuse a previous city after an unrecognized place name."""
    if cities(text):
        return True
    weather = re.search(r"天气|气温|几点|时差|下雨|下雪|温度", text)
    if weather:
        subject = text[: weather.start()].strip(" ，,。？?")
        # Location-free follow-ups can keep the previous place. An unrecognized
        # subject invalidates it, even when the answer is still streaming.
        return not re.fullmatch(
            r"(?:那|请问|查一下|帮我查一下|再查|那里|那边|那儿|今天|明天|后天|"
            r"今[晚早]|现在|当前|这周|下周|周[末一二三四五六日天]|的|会不会|会)*",
            subject,
        )
    return bool(
        re.search(
            r"(?:改去|我要去|换到|目的地是)[一-龥]{2,8}|"
            r"\b(?:weather|temperature|time) (?:in|at|for) (?!there\b)[a-z]+",
            text,
            re.IGNORECASE,
        )
    )


def extract_public_entities(text: str) -> dict[str, str]:
    """Call only on an authenticated owner's raw ASR turn, never on an answer."""
    if _NONPUBLIC.search(text) or not is_public_question(text):
        return {}
    found = cities(text)
    # A correction must leave exactly one positively asserted location in a
    # separate clause. A list of alternatives or a lone negation is ambiguous.
    excluded = r"不(?:去|是|在|要(?!超过))|别去|排除|\b(?:not|except)\b"
    if re.search(excluded, text, re.IGNORECASE):
        parts = [part for part in re.split(r"[，,。;；]", text) if part.strip()]
        if (
            len(parts) != 2
            or not re.search(excluded, parts[0], re.IGNORECASE)
            or re.search(excluded, parts[1], re.IGNORECASE)
        ):
            return {}
        found = cities(parts[1])
        if set(found).intersection(cities(parts[0])):
            return {}
    if len(found) != 1:
        return {}
    return {"city": found[0]}


def _usable(source: dict) -> bool:
    return (
        source.get("provenance") == "owner_direct"
        and source.get("public", True)
        and not source.get("expired")
        and not source.get("tainted")
        and not source.get("private")
        and not source.get("private_derived")
        and source.get("visibility", "public") == "public"
    )


def _known_city(value) -> str | None:
    if isinstance(value, dict):
        if not _usable(value):
            return None
        value = value.get("value")
    if isinstance(value, str) and _CITY.fullmatch(value):
        return value
    return None


def _prior(context: dict) -> str | None:
    # A projection can deliberately carry an empty slot after expiry, revocation or
    # ambiguity. Do not undo that by probing older turns.
    if "entities" in context:
        return _known_city((context.get("entities") or {}).get("city"))
    turns = context.get("recent_turns") or []
    if turns:
        last = turns[-1]
        if _usable({"provenance": "owner_direct", **last}):
            return extract_public_entities(last.get("question") or "").get("city")
    return None


def hotel_slots(text: str, context: dict) -> tuple[dict, list[str]]:
    # No private source, model-suggested answer, or raw history is copied to a tool.
    if not is_public_question(text) or _NONPUBLIC.search(text):
        return {}, []
    explicit = extract_public_entities(text).get("city")
    # A new, unknown place ("订青州的酒店") must not silently reuse the last destination.
    place_hint = re.search(
        r"(?:订|定|查|搜|找|推荐)(?:一下|一家|个|家)?([一-龥]{2,8}?)的?(?:宾馆|酒店|旅馆|民宿)",
        text,
    )
    if not explicit and (
        cities(text)
        or (
            place_hint
            and not re.fullmatch(
                r"[一两二三四五六七八九十几]家|那里|那儿|这边|附近|那边|周边|周围|好点|便宜点?|便宜些|实惠|高档|五星级?|性价比高",
                place_hint[1],
            )
        )
        or re.search(
            r"(?:去|到|在)[一-龥]{2,8}(?:出差|旅行|开会|住|订|定|的?酒店)|\b(?:in|near) \w+",
            text,
            re.IGNORECASE,
        )
    ):
        return {}, []
    city = explicit or _prior(context)
    if not city:
        return {}, []
    slots = {"city": city, "confirmed": bool(explicit)}
    price = _BUDGET_CAP.search(text) or _HOTEL_LIMIT_CHANGE.search(text) or _PRICE.search(text)
    if price:
        value = _CN_NUM_MAP.get(price[1], price[1])
        if value.isdecimal() and int(value) > 0:
            slots["max_price_cny"] = int(value)
    requirements = [m[0] for m in _REQUIREMENTS.finditer(text)]
    if requirements:
        slots["requirements"] = " ".join(dict.fromkeys(requirements))
    if area := _AREA.search(text):
        label = area[1].split(city)[-1].lstrip("市的在住找")
        if (
            2 <= len(label) <= 8
            and not _HOTEL.search(label)
            and not re.search(r"帮我|比价|对比|比较|推荐|附近|查询|查找|现在|今晚|想在", label)
        ):
            slots["area"] = label
    return slots, [] if explicit else [city]
