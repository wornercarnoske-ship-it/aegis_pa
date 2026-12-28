from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

READ_TOOLS = frozenset({"email_search", "email_read", "calendar_list", "calendar_check_conflicts"})
_MAIL = re.compile(r"gmail|邮箱|邮件|收件箱|e-?mail|inbox", re.IGNORECASE)
_CAL = re.compile(r"日历|日程|时段|冲突|calendar|schedule", re.IGNORECASE)
_LIMITED = re.compile(
    r"(?:只|仅)(?:需|要|用)?(?:回答|回复|告诉我|说|报|统计|返回|显示|给出|输出|确认|看)"
    r".{0,50}?(?:有无|是否|有没有|找到|多少|几封|数量|总数|条数|封数|数字|是或否|有或没有|冲突)"
    r"|(?:不|勿|禁止|避免)(?:要|得)?(?:展示|泄露|列出|提供|显示|返回|透露|包含|输出|打开|读取)"
    r".{0,22}(?:发件人|地址|详情|标题|标识|邮件内容|主题|摘要|正文|链接|明细|隐私)"
    r"|(?:只|仅)(?:需|要)?(?:回答|回复|告诉我|返回|给出|说).{0,8}(?:有或无|有还是没有|有没有|是否|有无|是或否|能否找到)"
    r"|(?:只|仅)(?:要|看|需|给)(?:数量|个数|条数|封数|数字)"
    r"|(?:只|仅)?(?:回答|回复).{0,10}(?:有|是)[或/、](?:没有|无|否)"
    r"|(?:只|仅)(?:要|需)?(?:回复|回答|返回|输出|告诉我).{0,12}(?:有|是|否|几条|几场|几件|数字|数量)"
    r"|(?:只|仅)查日历.{0,80}(?:有没有冲突|是否冲突|有无冲突).{0,35}(?:一句话|时间和结果)"
    r"|\b(?:only|just)\b.{0,35}\b(?:yes|no|count|whether)\b|\b(?:count|yes/no)\s+only\b|\bno\s+(?:details|subjects?|senders?)\b",
    re.IGNORECASE,
)
_COUNT = re.compile(
    r"数量|数字|封数|个数|多少|几封|总数|统计|条数|[xX]\s*[封条]|\bcount\b|\bhow\s+many\b", re.IGNORECASE
)


def limited_request(prompt: str, *, reading: bool = False) -> bool:
    return bool(
        _LIMITED.search(prompt) and (reading or _MAIL.search(prompt) or _CAL.search(prompt))
    )


@dataclass(frozen=True, slots=True)
class ReadFact:
    name: str
    count: int
    more: bool = False
    start: str = ""
    end: str = ""
    primary: bool = False

    @classmethod
    def parse(cls, name: str, data: dict[str, Any]) -> ReadFact | None:
        key = {
            "email_search": "items",
            "calendar_list": "events",
            "calendar_check_conflicts": "conflicts",
        }.get(name)
        if not key or not isinstance(data.get(key), list):
            return None
        size = len(data[key])
        if name == "calendar_check_conflicts":
            if data.get("has_conflict") is not bool(size):
                return None
            try:
                start = datetime.fromisoformat(data["requested_start"])
                end = datetime.fromisoformat(data["requested_end"])
            except (KeyError, TypeError, ValueError):
                return None
            if not start.tzinfo or not end.tzinfo or end <= start:
                return None
            return cls(name, size, start=start.isoformat(), end=end.isoformat())
        if not size and data.get("has_more"):
            return None
        return cls(
            name, size, bool(data.get("has_more")), primary=data.get("calendar_scope") == "primary"
        )

    def describe(self, *, count: bool, times: bool = False) -> str:
        n = ("至少" if self.more else "") + str(self.count)
        if self.name == "email_search":
            return (
                f"匹配邮件 {n} 封"
                if count
                else ("已找到匹配邮件" if self.count else "未找到匹配邮件")
            )
        if self.name == "calendar_list":
            if count:
                return f"{'主日历' if self.primary else '日历'} {n} 条"
            return "有日程" if self.count else "暂无日程"
        prefix = (
            f"北京时间 {self.start[:10]} {self.start[11:16]} 至 {self.end[:10]} {self.end[11:16]} "
            if times
            else ""
        )
        return prefix + ("有冲突" if self.count else "无冲突")


def concise_answer(prompt: str, facts: list[ReadFact]) -> str | None:
    """Only render aggregates grounded in successful structured connector receipts."""
    if not facts:
        return None
    names = {fact.name for fact in facts}
    if _MAIL.search(prompt) and "email_search" not in names:
        return None
    if _CAL.search(prompt) and not names.intersection(
        {"calendar_list", "calendar_check_conflicts"}
    ):
        return None
    if (
        re.search(r"是否冲突|有无冲突|有没有冲突|检查冲突|冲突检查", prompt)
        and "calendar_check_conflicts" not in names
    ):
        return None
    if "主日历" in prompt and any(f.name == "calendar_list" and not f.primary for f in facts):
        return None
    counts = bool(_COUNT.search(prompt))
    times = bool(re.search(r"给出.{0,18}(?:日期|时间)|列出.{0,8}时段|起止时间", prompt))
    if len(facts) != len(names):
        # Allow multiple non-overlapping conflict checks across distinct time intervals.
        if all(f.name == "calendar_check_conflicts" for f in facts) and len({(f.start, f.end) for f in facts}) == len(facts):
            return "；".join(f.describe(count=counts, times=True) for f in facts) + "。"
        # Different filters can overlap. Do not add their counts or confuse their scopes.
        return None
    return "，".join(f.describe(count=counts, times=times) for f in facts) + "。"
