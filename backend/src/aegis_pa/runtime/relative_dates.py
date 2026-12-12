from __future__ import annotations

import re
from datetime import date, timedelta

_WEEKDAY_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def resolve_relative_zh_date(expr: str, base_date: date) -> date | None:
    expr = expr.strip()
    if expr in ("今天", "today"):
        return base_date
    if expr in ("明天", "tomorrow"):
        return base_date + timedelta(days=1)
    if expr in ("后天",):
        return base_date + timedelta(days=2)
    if expr in ("昨天", "yesterday"):
        return base_date - timedelta(days=1)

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


def weekday_context(text: str, base_date: date) -> str:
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
    return "上海本地日期换算 " + "。".join(hints) + "\n" if hints else ""
