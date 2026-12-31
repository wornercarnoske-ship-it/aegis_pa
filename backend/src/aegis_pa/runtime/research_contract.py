from __future__ import annotations

import json
import re
from decimal import Decimal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

_NUMBERS = re.compile(r"\d+(?:\.\d+)?")
_URL = re.compile(r"https?://[^\s)<>，。；]+")


def output_schema(schema):
    if not schema or isinstance(schema, str):
        return {}
    if not isinstance(schema, dict):
        raise ValueError("无效子任务输出契约")
    if "type" not in schema and "properties" not in schema:
        schema = {"type": "object", "properties": {
            key: {"type": value} if isinstance(value, str) else value
            for key, value in schema.items()
        }, "required": list(schema)}
    if re.search(r'"(?:\$ref|\$dynamicRef|pattern|patternProperties)"\s*:', json.dumps(schema)):
        raise ValueError("不允许外部引用或可执行正则")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError("无效子任务输出契约") from exc
    return schema


def _norm_number(val: str) -> str:
    try:
        d = Decimal(val).normalize()
        # Avoid scientific notation like 1E+2 for 100
        s = format(d, "f")
        return s.rstrip("0").rstrip(".") if "." in s else s
    except Exception:
        return val


def validate_report(text, schema, progress, evidence, *, required_evidence=None):
    if not text or not evidence:
        return "缺少可核验的证据。"
    low_text = text.lstrip().casefold()
    if (
        low_text.startswith(("<tool_call>", "<function="))
        or "</tool_call>" in low_text
        or ("<tool_call>" in low_text and "<function=" in low_text)
    ):
        return "输出包含未执行的工具调用标记。"
    if schema:
        try:
            data = json.loads(text)
        except ValueError:
            return "未返回约定的 JSON。"
        if not Draft202012Validator(schema).is_valid(data):
            return "结果未通过输出契约校验。"
    if progress["unverified_gaps"]:
        return "仍有未核实的查询。"
    if required_evidence:
        sources = progress.get("sources") or []
        tools_called = {str(t).casefold() for t in (progress.get("tools_called") or [])}
        req_items = [str(item).strip() for item in required_evidence if str(item).strip()]
        if req_items and not sources:
            return "缺少必交证据来源。"
        ev_blob = f"{evidence}\n{' '.join(str(s) for s in sources)}".casefold()
        for item in req_items:
            low = item.casefold()
            if low in {"url", "link", "source_url", "来源链接", "原始链接", "链接"}:
                if not _URL.search(text) and not _URL.search(ev_blob):
                    return "缺少原始来源链接。"
            elif low in {"source", "sources", "来源", "价格来源"}:
                if not sources:
                    return "缺少必交证据来源。"
            elif low in {"price", "价格", "含税总价"}:
                if not re.search(r"\d+(?:\.\d+)?\s*(?:元|cny|usd|hkd|eur|jpy|¥|￥|\$)", text, re.I):
                    return "缺少必交价格信息。"
            elif low in {"date", "日期"}:
                if not re.search(r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}日?", text):
                    return "缺少必交日期信息。"
            elif any(
                t and re.search(rf"(?<![a-z0-9_]){re.escape(t)}(?![a-z0-9_])", low)
                for t in tools_called
            ) and sources:
                continue
            elif low not in text.casefold() and low not in ev_blob:
                return f"缺少必交证据：{item[:40]}"
    if any(url not in evidence for url in _URL.findall(text)):
        return "存在没有证据的链接。"
    # 日期的中文自然写法只在对应的公历日期完整存在时才视为同一条证据。
    def iso_date(match):
        return f"{match[1]}-{int(match[2]):02d}-{int(match[3]):02d}"

    dates = re.compile(r"(\d{4})\s*[-年/]\s*(\d{1,2})\s*[-月/]\s*(\d{1,2})\s*日?")
    text_iso = dates.sub(iso_date, text)
    evidence_iso = dates.sub(iso_date, evidence)
    ev_dates = {m[0] for m in dates.finditer(evidence_iso)}
    if any(m[0] not in ev_dates for m in dates.finditer(text_iso)):
        return "没有日期依据。"

    # Weekday mentions match either explicit weekday in evidence or the real weekday of an evidence ISO date.
    from datetime import date as _date

    weekdays_cn = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
    weekday_idx = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
    ev_weekdays = set(re.findall(r"星期[一二三四五六日]", evidence.replace("星期天", "星期日")))
    for d_str in ev_dates:
        try:
            ev_weekdays.add(weekdays_cn[_date.fromisoformat(d_str).weekday()])
        except ValueError:
            pass
    for segment in re.split(r"[。！？；;\n]+", text_iso):
        local_dates = list(dates.finditer(segment))
        for idx, dm in enumerate(local_dates):
            try:
                expected_wd = _date.fromisoformat(dm.group(0)).weekday()
            except ValueError:
                continue
            end_pos = local_dates[idx + 1].start() if idx + 1 < len(local_dates) else len(segment)
            span = segment[dm.end() : end_pos]
            for wm in re.finditer(r"(?:星期|周)([一二三四五六日天])", span):
                if weekday_idx[wm.group(1)] != expected_wd:
                    return "星期与日历证据不符。"
    for day in re.findall(r"(?:星期|周)([一二三四五六日天])", text):
        norm_wd = "星期" + day.replace("天", "日")
        if norm_wd not in ev_weekdays:
            return "星期与日历证据不符。"

    numbers = {_norm_number(n) for n in _NUMBERS.findall(evidence_iso)}
    # 只认可可复算的汇率换算，不把任意模型自述当作依据。
    if {"stock_quote", "fx_convert"} <= set(progress["tools_called"]):
        prices = re.findall(r"(\d+(?:\.\d+)?)\s*USD", evidence)
        rates = re.findall(r"1\s*USD\s*=\s*(\d+(?:\.\d+)?)\s*CNY", evidence)
        numbers.update(_norm_number(f"{Decimal(p) * Decimal(rate):.2f}") for p in prices for rate in rates)
    # Strip leading Markdown heading/list numbering (e.g. "### 1. ", "**1.** ", "(1) ") and Asia/Shanghai UTC+8 alias.
    text_no_list = re.sub(
        r"(?m)^\s*(?:#{1,6}\s+|[-*]\s+)?\*{0,2}(?:\(\d{1,2}\)|\d{1,2}[.、)])\*{0,2}\s+",
        "",
        text_iso,
    )
    if "Asia/Shanghai" in evidence:
        text_no_list = re.sub(
            r"\b(?:UTC|GMT)\s*\+\s*0?8(?::00)?\b",
            "Asia/Shanghai",
            text_no_list,
            flags=re.I,
        )
    if not {_norm_number(n) for n in _NUMBERS.findall(text_no_list)} <= numbers:
        return "结果中的数字没有原始依据。"
    return ""
