from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

_WEEKDAY_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


_LOCAL_DAYS = {
    -1: ("昨天", "昨日", "어제", "yesterday", "ayer", "hier"),
    0: ("今天", "今日", "오늘", "today", "hoy", "aujourd'hui", "aujourd’hui"),
    1: ("明天", "明日", "내일", "tomorrow", "mañana", "demain"),
    2: ("后天", "明後日", "모레", "day after tomorrow", "pasado mañana", "après-demain"),
}
_OFFSETS = {word: offset for offset, words in _LOCAL_DAYS.items() for word in words}
# Spanish "por la mañana" describes a time of day. It does not move the date.
_DAY_WORDS = "|".join(
    re.escape(word)
    if not word[0].isascii()
    else ((r"(?<!la )" if word == "mañana" else "") + r"\b" + re.escape(word) + r"\b")
    for word in sorted(_OFFSETS, key=len, reverse=True)
)


def resolve_relative_zh_date(expr: str, base_date: date) -> date | None:
    expr = expr.strip()
    if (offset := _OFFSETS.get(expr.casefold())) is not None:
        return base_date + timedelta(days=offset)

    m = re.match(r"^(这周|本周|下周|下下周)(?:星期|周)?([一二三四五六日天])$", expr)
    if m:
        prefix, wd_char = m.groups()
        target_wd = _WEEKDAY_MAP[wd_char]
        monday = base_date - timedelta(days=base_date.weekday())
        week_offset = 0 if prefix in ("这周", "本周") else (1 if prefix == "下周" else 2)
        return monday + timedelta(days=week_offset * 7 + target_wd)

    m_days = re.match(r"^(\d+)\s*天后$", expr)
    if m_days:
        return base_date + timedelta(days=int(m_days.group(1)))

    try:
        return date.fromisoformat(expr)
    except ValueError:
        return None


# In a read request the colloquial suffix 下 can sit directly next to 下周.
_WEEK_REFERENCE = re.compile(
    r"(?P<verb>(?:查|看|问|算|确认|核对)(?:一下|下))?"
    r"(?P<weekday>(?:这周|本周|下下周|下周)[一二三四五六日天])"
)


def weekday_context(text: str, base_date: date, zone: str = "Asia/Shanghai") -> str:
    """Anchor weekday references in the current request without changing the transcript."""
    hints = []
    for match in _WEEK_REFERENCE.finditer(text):
        label = match["weekday"]
        resolved = resolve_relative_zh_date(label, base_date)
        if resolved is None:
            continue
        hint = f"{label} = {resolved.isoformat()}"
        verb = match["verb"]
        if verb and not verb.endswith("一下") and label.startswith("下周"):
            hint = (
                f"“{match[0]}”有歧义。只读查询先按“{verb} + {label}”处理（{hint}），"
                "答复中写明日期。如需写入日程，先确认用户指哪一周。"
            )
        if hint not in hints:
            hints.append(hint)
        if len(hints) >= 8:
            break
    label = "上海" if zone == "Asia/Shanghai" else zone
    return label + "本地日期换算 " + "。".join(hints) + "\n" if hints else ""


DATE = re.compile(
    r"\d{4}-\d\d-\d\d|(?:下下|[下上本这])周[一二三四五六日天]|"
    r"上个月|[上本]月|[上下这本]周|\b(?:last week|last month)\b|" + _DAY_WORDS,
    re.IGNORECASE,
)
_RANGE = re.compile(r"\s*(?:到|至|から|부터|~|～|—|–|-|to|through|au|al)\s*", re.IGNORECASE)


def _single_period(label: str, local: datetime) -> tuple[datetime, datetime]:
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if label in ("上个月", "本月", "上月", "last month"):
        month = start.replace(day=1)
        if label == "本月":
            return month, (month + timedelta(days=32)).replace(day=1)
        return (month - timedelta(days=1)).replace(day=1), month
    if label in ("本周", "这周", "上周", "下周", "last week"):
        shift = {"下周": 7, "上周": -7, "last week": -7}.get(label, 0)
        monday = start + timedelta(days=shift - local.weekday())
        return monday, monday + timedelta(days=7)
    base = local.date()
    if label.startswith("上周"):
        label = "本周" + label[2:]
        base -= timedelta(days=7)
    day = resolve_relative_zh_date(label, base)
    if not day:
        raise ValueError("无效日期")
    start = datetime.combine(day, datetime.min.time(), local.tzinfo)
    return start, start + timedelta(days=1)


def resolve_interval(
    query: str, reference: datetime, zone: str
) -> tuple[datetime | None, datetime | None]:
    """Freeze the local reference before resolving dates. Always return [start, end)."""
    if reference.tzinfo is None:
        raise ValueError("缺少参考时区")
    local = reference.astimezone(ZoneInfo(zone))
    text = re.sub(r"(查|看|问|算)(?:一下|下)(?=下周)", "", query)
    first = DATE.search(text)
    if not first:
        return None, None
    start, end = _single_period(first[0].lower(), local)
    separator = _RANGE.match(text, first.end())
    if separator and (last := DATE.match(text, separator.end())):
        _, end = _single_period(last[0].lower(), local)
        if end <= start:
            raise ValueError("结束日期早于开始日期")
    return start, end


def local_wall(value: datetime, zone: ZoneInfo) -> datetime:
    """Reject nonexistent or ambiguous wall times before sending an approval."""
    if value.tzinfo is not None:
        return value.astimezone(zone)
    choices = {}
    for fold in (0, 1):
        candidate = value.replace(tzinfo=zone, fold=fold)
        back = candidate.astimezone(UTC).astimezone(zone)
        if back.replace(tzinfo=None) == value:
            choices[back.utcoffset()] = back
    if not choices:
        raise ValueError("当地夏令时切换使该时间不存在，请改选时间。")
    if len(choices) > 1:
        raise ValueError("当地夏令时切换使该时间重复，请明确 UTC 偏移量。")
    return next(iter(choices.values()))


_CLOCK = re.compile(
    r"(?<!\d)(?P<period>上午|早上|下午|晚上|中午|午前|午後|오전|오후)?\s*(?P<hour>\d{1,2})"
    r"(?:[:：](?P<minute>\d{2})(?!\d)|(?:点|時|시)\s*(?P<cnminute>半|반|\d{1,2}\s*[分분]?)?"
    r"|\s*h\b(?:\s*(?P<frminute>\d{2}))?|\s*h(?P<frcompact>\d{2})\b|(?=\s*[AP]\.?M\b))"
    r"\s*(?P<ampm>[AP]\.?M\.?(?![a-z]))?",
    re.IGNORECASE,
)


def clock_interval(query: str, day: datetime) -> tuple[datetime, datetime] | None:
    matches = list(_CLOCK.finditer(query))
    if not matches:
        return None
    if len(matches) != 2:
        if re.search(
            r"有空|冲突|空闲|空い|空き|비어|가능|\bfree\b|available|libre|disponible",
            query,
            re.IGNORECASE,
        ):
            raise ValueError("请明确要检查的起止时间。")
        return None
    periods = [(m["period"] or m["ampm"] or "").lower().replace(".", "") for m in matches]
    stamps = []
    for i, m in enumerate(matches):
        hour = int(m["hour"])
        minute = m["minute"] or m["cnminute"] or m["frminute"] or m["frcompact"] or "0"
        minute = 30 if minute in {"半", "반"} else int(minute.rstrip("分분"))
        period = periods[i] or periods[1 - i]
        if period:
            pm = period in {"下午", "晚上", "中午", "午後", "오후", "pm"}
            suffix = (m["ampm"] or "").lower().replace(".", "")
            if suffix and (suffix == "pm") != pm:
                raise ValueError("请确认上午或下午的时间。")
            # A regional day period can accompany an already absolute clock
            # (下午13:30). Only convert a 12-hour value once.
            if 1 <= hour <= 12:
                hour = hour % 12 + (12 if pm else 0)
            elif not (pm and 13 <= hour < 24 and not suffix):
                raise ValueError("请确认上午或下午的时间。")
        wall = datetime(day.year, day.month, day.day, hour, minute)
        stamps.append(local_wall(wall, day.tzinfo))
    if stamps[0] >= stamps[1]:
        raise ValueError("请确认起止时间和日期。")
    return stamps[0], stamps[1]


def event_span(args: dict) -> tuple[datetime, datetime]:
    try:
        zone = ZoneInfo(args.get("timezone") or "Asia/Shanghai")
    except (KeyError, ValueError) as exc:
        raise ValueError("请提供有效时区。") from exc
    start, end = (
        local_wall(datetime.fromisoformat(args[key].strip()), zone)
        for key in ("start_time", "end_time")
    )
    if end.timestamp() <= start.timestamp():
        raise ValueError("结束时间必须晚于开始时间。")
    return start, end


def scheduled_count(text: str, reference: datetime, zone: str) -> bool:
    """Completed meeting statistics cannot answer a planned count.
    Restrict normalization to unqualified counts, leaving duration and
    explicit retrospective requests on their original reader.
    """
    if not any(unit in text for unit in ("几场", "多少场", "几个会", "多少会")):
        return False
    if any(marker in text for marker in ("已", "开了", "开过", "结束", "参加过", "时长", "小时")):
        return False
    try:
        start, end = resolve_interval(text, reference, zone)
    except ValueError:
        return False
    return start is not None and end is not None and end > reference
