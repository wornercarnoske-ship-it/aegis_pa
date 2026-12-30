"""从本轮和紧邻的用户原话恢复省略的周期或累计时长。"""

import re


_PERIODS = {
    "上个月": ("month_offset", -1), "上月": ("month_offset", -1),
    "这个月": ("month_offset", 0), "本月": ("month_offset", 0), "这月": ("month_offset", 0),
    "下个月": ("month_offset", 1), "下月": ("month_offset", 1),
    "上周": ("week", -1), "这周": ("week", 0), "本周": ("week", 0), "下周": ("week", 1),
}
_DAY_COUNT = re.compile(
    r"那?(?P<period>" + "|".join(_PERIODS) + r"|(?:[0-9]{4}年)?(?:1[0-2]|[1-9])月)"
    r"(?:一共有?|总共有?|有|还剩|还有|剩)?(?:几|多少)天(?:呢)?"
)
_REMAINING = re.compile(r"那?(?:还剩|还有|剩)(?:几|多少)天(?:呢)?")
_DURATION = r"(?P<amount>[0-9]{1,6})(?P<unit>分钟|小时)"
_BASE_OFFSET = re.compile(r"(?:从现在(?:起|开始)|现在起)?" + _DURATION + r"后(?:是)?几点")
_ADDED_OFFSET = re.compile(r"那?再(?:往后|加|推迟)" + _DURATION + r"(?:呢|(?:是|到)?几点)?")


def _question(text):
    return "".join(text.split()).rstrip("？?。")


def previous_period(question, history):
    if not history or not _REMAINING.fullmatch(_question(question)):
        return None
    previous = _DAY_COUNT.fullmatch(_question(history[-1]["question"]))
    if not previous:
        return None
    period = previous["period"]
    if period in _PERIODS:
        kind, offset = _PERIODS[period]
        field = "week_offset" if kind == "week" else "month_offset"
        return {"type": kind, field: offset}
    year, separator, month = period.removesuffix("月").partition("年")
    if separator:
        return {"type": "month", "year": int(year), "month": int(month)}
    return {"type": "month", "month": int(year)}


def _minutes(match):
    return int(match["amount"]) * (60 if match["unit"] == "小时" else 1)


def cumulative_minutes(question, history):
    added = _ADDED_OFFSET.fullmatch(_question(question))
    if not added:
        return None
    total = _minutes(added)
    for turn in reversed(history):
        previous = _question(turn["question"])
        if base := _BASE_OFFSET.fullmatch(previous):
            return total + _minutes(base)
        if extra := _ADDED_OFFSET.fullmatch(previous):
            total += _minutes(extra)
        else:
            break
    return None
