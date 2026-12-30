"""Conditional, minute-accurate calculations for follow-ups about an existing calendar interval."""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_POINT = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")
_REMAINING = re.compile(r"还剩多久|还剩几分钟|剩下多少分钟|重叠|撞了|冲突.{0,3}(?:多久|几分钟)")


def _journey_point(prompt: str, text: str) -> tuple[str, str] | None:
    """Resolve a single labelled time, never guess from the order of two train times."""
    arrive = r"到站|到达|抵达|落地|抵京"
    depart = r"出站发车|发车|出发|开车|起飞|始发"
    if bool(re.search(arrive, prompt)) == bool(re.search(depart, prompt)):
        return None
    target = arrive if re.search(arrive, prompt) else depart
    other = depart if target == arrive else arrive
    matches = set()
    for part in re.split(r"[，,。；;、\n]", text):
        if not re.search(target, part) or re.search(other, part):
            continue
        matches.update(_POINT.findall(part))
    return next(iter(matches)) if len(matches) == 1 else None


def remaining_time_context(prompt: str, path: list[dict]) -> str:
    conflict = bool(re.search(r"那一刻|那个时候|那时|发车时|到站时|有冲突|还有冲突", prompt))
    if not conflict and not _REMAINING.search(prompt):
        return ""
    # Times in speech may be hypothetical. Never treat them as bookings or copy raw event text.
    points = set(_POINT.findall(prompt))
    primary = None
    entries = []
    for node in reversed(path[-20:]):
        if not points and node.get("role") == "assistant" and not node.get("tool_calls"):
            previous = str(node.get("content") or "")[:1000]
            points.update(_POINT.findall(previous))
            if conflict and points:
                primary = _journey_point(prompt, previous)
    for node in reversed(path[-20:]):
        if node.get("role") != "tool" or node.get("tool_name") != "calendar_list":
            continue
        if node.get("provenance") != "private_calendar" or not (node.get("meta") or {}).get("ok"):
            return ""
        entries = (node.get("details") or {}).get("events", [])
        break
    if not points or not isinstance(entries, list):
        return ""
    hints = []
    for item in entries[:32]:
        if not isinstance(item, dict):
            continue
        try:
            start, end = (datetime.fromisoformat(item[key]) for key in ("start", "end"))
        except (KeyError, TypeError, ValueError):
            continue
        if not start.tzinfo or not end.tzinfo:
            continue
        start, end = start.astimezone(_SHANGHAI), end.astimezone(_SHANGHAI)
        if (
            start.date() != end.date()
            or start.second
            or end.second
            or start.microsecond
            or end.microsecond
        ):
            continue
        for h, m in sorted(points):
            at = start.replace(hour=int(h), minute=int(m))
            if conflict:
                inside = start <= at < end
                hints.append(
                    f"{start:%Y-%m-%d %H:%M} 至 {end:%H:%M} 的日程，"
                    f"{at:%H:%M} {'在日程内' if inside else '在日程外，与这条日程不冲突'}。"
                )
                if len(hints) > 8:
                    return ""
            elif start < at < end:
                minutes = (end - at) // timedelta(minutes=1)
                hints.append(
                    f"{start:%Y-%m-%d %H:%M} 至 {end:%H:%M} 的日程，若从 {at:%H:%M} 起算，"
                    f"到 {end:%H:%M} 还剩 {minutes} 分钟。"
                )
                if len(hints) > 4:
                    return ""
    if not hints:
        return ""
    if primary and len(points) > 1:
        clock = f"{int(primary[0]):02d}:{primary[1]}"
        relevant = [h for h in hints if f"，{clock} " in h]
        if relevant:
            return (
                f"上文标明用户问的时刻是 {clock}，核对日期无误后，首句只答这个时刻是否冲突。"
                "其他时刻不影响这个结论，不要展开。\n" + "\n".join(relevant)
                + "\n以下为其他时刻，仅用来区分，不能计入本次判断。\n"
                + "\n".join(h for h in hints if h not in relevant) + "\n"
            )
    return (
        "内部核对用，先将用户问的那个时点与对应日期、时区的日程比对。"
        "只针对所问时点给出一致结论，不能把不同时间的冲突也算上。\n" + "\n".join(hints) + "\n"
    )


_DURATION_ONLY = re.compile(
    r"(?:那|如果|假如|改成|换成|需要|想|安排|是|要|留|开|约|满|整|用|连续|足|大概|至少|共|时长|为|[，, ])*"
    r"(?:半个?小时|[一二两三四五六七八九十0-9]+个?半?小时|[一二两三四五六七八九十0-9]+分钟)"
    r"(?:的话|怎么样|可以吗|行吗|行不行|呢|吗|[，,？?。 ])*"
)


def duration_context(prompt: str, path: list[dict]) -> str:
    """A follow-up specifying only a length inherits the requested start, not the next gap."""
    if not _DURATION_ONLY.fullmatch(prompt.strip()):
        return ""
    # Require a calendar lookup on the preceding user turn. Do not use an
    # unrelated calendar further back, or recommend a time without evidence.
    users = [i for i, node in enumerate(path) if node.get("role") == "user"]
    if users and path[users[-1]].get("content", "").strip() == prompt.strip():
        users.pop()
    if not users or not any(
        node.get("role") == "tool"
        and node.get("tool_name") in {"calendar_list", "calendar_check_conflicts"}
        and (node.get("meta") or {}).get("ok")
        for node in path[users[-1] + 1 :]
    ):
        return ""
    return (
        "用户只改变了所需时长。沿用用户上一次询问的日期和开始时刻，"
        "先调用 calendar_check_conflicts 检查从原起点开始的完整时段。"
        "答复第一句写清原时段是否能安排，以及与哪场日程在什么时间重叠。"
        "原时段说清楚后才可推荐其他空档。不要把最近一场会议的结束时间当作用户要求的起点。"
        "如果原起点不明确，先澄清。\n"
    )


def clock_comparison_context(prompt: str, path: list[dict]) -> str:
    """Compare target wall clocks for the same recurring source time, including midnight shifts."""
    if not re.search(r"早.{0,10}晚|晚.{0,10}早|提前|推迟|延后|夏令时|冬令时", prompt):
        return ""
    readings = []
    for node in reversed(path[-28:]):
        if node.get("role") != "tool" or node.get("tool_name") != "datetime_calc":
            continue
        if node.get("provenance") != "trusted_local" or not (node.get("meta") or {}).get("ok"):
            return ""
        data = node.get("details") or {}
        if not data.get("target_timezone"):
            continue
        try:
            source = datetime.fromisoformat(data["source_time"])
            target = datetime.fromisoformat(data["target_time"])
            pair = (data["timezone"], data["target_timezone"])
        except (KeyError, TypeError, ValueError):
            return ""
        if not source.tzinfo or target.tzinfo or source.second or target.second:
            return ""
        reading = (pair, source, target)
        if reading in readings:
            continue
        readings.append(reading)
        if len(readings) == 2:
            break
    if len(readings) != 2:
        return ""
    (p, b, second), (q, a, first) = readings
    if p != q or a.time() != b.time() or a.date() == b.date():
        return ""
    # Strip the source UTC offset. The comparison is between local meeting times
    # on their respective dates, not the elapsed time between the two meetings.
    delta = (second - b.replace(tzinfo=None)) - (first - a.replace(tzinfo=None))
    mins = delta // timedelta(minutes=1)
    comparison = "相同" if not mins else f"{'早' if mins < 0 else '晚'} {abs(mins)} 分钟"
    return (
        f"按两次换算的目标当地钟点比较，源时区同为 {a:%H:%M} 开始。"
        f"{a:%Y-%m-%d} 对应 {first:%Y-%m-%d %H:%M}，{b:%Y-%m-%d} 对应 {second:%Y-%m-%d %H:%M}。"
        f"第二次比第一次的当地参会时刻{comparison}。先回答参会时间的变化，"
        "不要把时差缩小理解成开会变晚。核对首句方向与列出的时间一致。\n"
    )
