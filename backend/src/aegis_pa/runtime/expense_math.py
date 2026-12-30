"""Check a model's itemized CNY expense breakdown before returning it."""

import re
from decimal import Decimal

_AMOUNT = re.compile(
    r"(?:[¥￥]|人民币)?\s*(\d{1,10}(?:\.\d{1,2})?)\s*(?:CNY|人民币|元)[。.]?$", re.IGNORECASE
)
_ROW = re.compile(r"^(?P<label>[^:：=|]{1,12})[：:](?P<body>.+)$")
_SKIP = re.compile(
    "优惠|券|折扣|减免|折后|打折|抵扣|报销|退费|减去|另加|其他|其它|额外|待定|不含|未含|不计|未计"
)
_ITEM = re.compile(
    "住宿|酒店|房费|交通|车费|餐饮|餐费|门票|机票|车票|停车|油费|路费|保险|税费|服务费"
)


def expense_correction(prompt: str, text: str) -> str:
    """Check consecutive item rows followed by their total. Never infer missing amounts."""
    if not re.search("合计|总支出|总额|总计|一共|总共|剩余|结余|总花费", prompt):
        return ""
    if _SKIP.search(prompt + text):
        return ""
    items = {}
    for line in text.splitlines():
        line = line.replace("*", "").strip().lstrip("-• ").strip()
        if not line:
            continue
        row = _ROW.fullmatch(line)
        if not row:
            if items:
                return ""
            continue
        name = row["label"].strip()
        value = row["body"].split("=")[-1].strip()
        money = _AMOUNT.fullmatch(value)
        if not money:
            if items or _ITEM.fullmatch(name):
                return ""
            continue
        amount = Decimal(money[1])
        if name in ("合计", "总支出", "总额", "总计", "总花费") and len(items) >= 2:
            total = sum(items.values())
            if total != amount:
                expression = " + ".join(str(n) for n in items.values())
                return (
                    f"上次草稿的分项与合计不一致。草稿列出的金额为 {expression} = {total} 元。"
                    "先根据原始报价和用户最新修改核实分项是否完整，再重算总支出与结余，"
                    "更正首句和正文，只回答所问内容。"
                )
            return ""
        if not items and re.fullmatch("新的?总支出|总支出|预算|合计|总花费", name):
            continue
        if not _ITEM.fullmatch(name) or name in items:
            return ""
        items[name] = amount
    return ""


def asks_only_difference(prompt: str) -> bool:
    """A single price difference, without a breakdown or a request to show work."""
    return bool(
        re.search(
            r"(?:只|仅)(?:给|告诉|报|说|要|答|列|显示|回复|输出).{0,48}"
            r"(?:差价|价差|差额|差多少钱|(?:省|节省|节约|便宜|多花|少花).{0,8}(?:钱|金额|费用|多少|元))",
            prompt,
        )
        and not re.search(
            "分别|各自|明细|列出价格|单价和|过程|算式|步骤|解释|理由|怎么|怎么算|依据|来源", prompt
        )
    )


def trim_difference_formula(prompt: str, text: str) -> str:
    """Drop only trailing arithmetic after a quoted difference. Keep qualifying prose."""
    if not asks_only_difference(prompt):
        return text
    suffix = re.search(
        r"(?P<unit>\d\s*(?:元|块|CNY|USD|美元|欧元|人民币)\**)"
        r"[ \t]*[（(](?P<formula>[\d.，, \t()（）+−×÷*/=＝\-]{3,100})[）)](?P<stop>[。.]?)\s*$",
        text,
        re.IGNORECASE,
    )
    if not suffix or not re.search(r"\d\s*[-−+×÷*/]\s*\d", suffix["formula"]):
        return text
    return text[: suffix.end("unit")] + suffix["stop"]
