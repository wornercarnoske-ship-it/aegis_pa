"""Identify requests for a calendar interval, not a price or a verbatim quotation."""

import re

_INTERVAL = re.compile(
    r"(?:入住|住)(?:几|多少)晚|(?:间隔|相隔|相差|隔|差)(?:多少|几)天"
    r"|住[一二两三四五六七八九十0-9]+晚.{0,4}(?:对吧|对吗|是吗)"
)
_TEXT_ONLY = re.compile(r"翻译|英文|怎么说|改写|润色|短信|原话|如何表达|不用算|不必计算")


def asks_interval(prompt: str) -> bool:
    return bool(_INTERVAL.search(prompt) and not _TEXT_ONLY.search(prompt))
