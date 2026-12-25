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


def validate_report(text, schema, progress, evidence):
    if not text or not evidence:
        return "缺少可核验的证据。"
    if schema:
        try:
            data = json.loads(text)
        except ValueError:
            return "未返回约定的 JSON。"
        if not Draft202012Validator(schema).is_valid(data):
            return "结果未通过输出契约校验。"
    if progress["unverified_gaps"]:
        return "仍有未核实的查询。"
    if any(url not in evidence for url in _URL.findall(text)):
        return "存在没有证据的链接。"
    # 日期的中文自然写法只在对应的公历日期完整存在时才视为同一条证据。
    def iso_date(match):
        return f"{match[1]}-{int(match[2]):02d}-{int(match[3]):02d}"

    for day in re.findall(r"星期[一二三四五六日天]", text):
        if day.replace("天", "日") not in evidence.replace("星期天", "星期日"):
            return "星期与日历证据不符。"
    dates = re.compile(r"(\d{4})[-年/](\d{1,2})[-月/](\d{1,2})日?")
    text = dates.sub(iso_date, text)
    evidence = dates.sub(iso_date, evidence)
    if any(m[0] not in evidence for m in dates.finditer(text)):
        return "没有日期依据。"
    numbers = set(_NUMBERS.findall(evidence))
    # 只认可可复算的汇率换算，不把任意模型自述当作依据。
    if {"stock_quote", "fx_convert"} <= set(progress["tools_called"]):
        prices = re.findall(r"(\d+(?:\.\d+)?)\s*USD", evidence)
        rates = re.findall(r"1\s*USD\s*=\s*(\d+(?:\.\d+)?)\s*CNY", evidence)
        numbers.update(f"{Decimal(p) * Decimal(rate):.2f}" for p in prices for rate in rates)
    if not set(_NUMBERS.findall(text)) <= numbers:
        return "结果中的数字没有原始依据。"
    return ""
