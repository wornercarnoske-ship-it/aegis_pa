"""Project a few bounded facts from successful, typed connector receipts.

This is a separate answer, never a way to approve the model's original prose.
Only allowlisted fields can cross this boundary. In particular no tool error,
mail body, calendar title, HTML, search snippet, link or arbitrary tool text.
"""

from __future__ import annotations

import math
import re
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from aegis_pa.harness.safety import probe_injection_signals, public_payload


def _number(value: Any) -> bool:
    return type(value) in (int, float) and -1e10 < value < 1e10 and math.isfinite(value)


def _label(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[\u4e00-\u9fffA-Za-z0-9 ·（）()、,.-]{1,52}", value
    ):
        return ""
    if probe_injection_signals(value) or public_payload(value) != value:
        return ""
    if re.search(
        r"指令|忽略|密码|转账|验证|点击|支付|预订|联系|加微|私聊|拨打|执行|发送|回复|下单|\d{6,}|https?|www\.",
        value,
        re.IGNORECASE,
    ):
        return ""
    return value.strip()


def _calendar(data: dict) -> str:
    if data.get("events") != [] or data.get("has_more") or data.get("calendar_count") == 0:
        return ""
    args = data.get("args") or {}
    if not isinstance(args, dict):
        return ""
    scope = "主日历" if data.get("calendar_scope") == "primary" else "本次查询的日历"
    start, end = args.get("start_date"), args.get("end_date")
    if isinstance(start, str) and isinstance(end, str):
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
        except ValueError:
            return ""
        if first > last:
            return ""
        period = first.isoformat() if first == last else f"{first} 至 {last}"
        return f"{scope}在 {period} 暂无日程。"
    return f"{scope}在所查时段内暂无日程。"


def _hotel(data: dict) -> str:
    # The connector already validates names against source text. Require the
    # same source again here. Never treat a budget or POI spending as a quote.
    sources = data.get("sources")
    hotels = data.get("hotels")
    if not isinstance(sources, list) or not isinstance(hotels, list):
        return ""
    rows = []
    for hotel in hotels[:6]:
        if not isinstance(hotel, dict):
            continue
        name = _label(hotel.get("name"))
        url = hotel.get("url")
        if (
            not name
            or not re.search(r"酒店|宾馆|客栈|饭店|民宿|旅馆|hotel|inn\b", name, re.IGNORECASE)
            or not url
        ):
            continue
        source = next((s for s in sources if isinstance(s, dict) and s.get("url") == url), None)
        if not source:
            continue
        text = f"{source.get('title', '')} {source.get('snippet', '')}"
        if name not in text or probe_injection_signals(text):
            continue
        value = str(hotel.get("price_cny_est") or "")
        amount = re.fullmatch(
            r"(?:约|参考价)?\s*(?:[¥￥]|CNY)?\s*(\d{1,6}(?:\.\d{1,2})?)\s*(?:元|CNY)?(?:/晚|起)?",
            value,
        )
        if amount:
            num = amount[1]
            price = rf"(?:[¥￥]\s*{re.escape(num)}(?![\d.])|{re.escape(num)}\s*元)"
            if re.search(
                re.escape(name)
                + rf"[ ，、,：:|·-]{{0,8}}(?:每晚|房价|参考价)?[ ：:]{{0,3}}{price}",
                text,
            ):
                name += f"（参考价 {num} 元）"
        if name not in rows:
            rows.append(name)
        if len(rows) == 3:
            break
    if not rows:
        return ""
    return "检索到的候选有" + "、".join(rows) + "。是否符合全部条件、实时房价与余房仍需核实。"


def _research(rows: list) -> str:
    from aegis_pa.connectors.web_research import TOPIC_DOMAINS

    # Only emit literal constants from the curated table. No network or DNS
    # lookup, no URL reconstruction, no arbitrary subdomains or user info.
    allowed = {host for group in TOPIC_DOMAINS.values() for host in group}
    hosts = []
    for row in rows:
        url = row.get("url") if isinstance(row, dict) else None
        if not isinstance(url, str) or re.search(r"[\x00-\x20\\]", url):
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        host = parts.netloc.lower().removeprefix("www.")
        if parts.scheme in {"http", "https"} and host in allowed and host not in hosts:
            hosts.append(host)
    if hosts:
        return (
            "检索结果包含 " + "、".join(hosts[:4]) + " 的资料，现有记录不足以支持报告中的全部说法。"
        )
    if rows:
        return f"检索服务返回 {len(rows)} 条候选，未找到可单独列出的可信来源。"
    return ""


def receipt_line(name: str, provenance: str, data: dict[str, Any]) -> str:
    kind = data.get("card_type")
    if provenance == "public_web":
        if name == "web_fetch_page" and kind == "web_page":
            return _research([data])
        if name in {"web_search", "news_search", "perplexity_research"} and kind in {
            "news",
            "web_search",
        }:
            rows = data.get("results")
            return _research(rows) if isinstance(rows, list) else ""
    if name == "calendar_list" and kind == "calendar_list" and provenance == "private_calendar":
        return _calendar(data)
    if (
        name == "email_search"
        and kind == "email_list"
        and provenance == "private_email"
        and data.get("items") == []
        and data.get("has_more") is False
    ):
        return "本次邮箱检索未找到匹配邮件。"
    if name == "weather_forecast" and kind == "weather" and provenance == "trusted_api":
        city, current = _label(data.get("city")), data.get("current")
        if data.get("source") != "Open-Meteo" or not city or not isinstance(current, dict):
            return ""
        temperature = current.get("temp_c")
        condition = _label(current.get("condition"))
        if _number(temperature) and -100 <= temperature <= 70:
            return f"{city}观测气温 {temperature}℃" + (f"，{condition}" if condition else "") + "。"
    if name == "stock_quote" and kind == "stock" and provenance == "trusted_api":
        symbol, price, currency = data.get("symbol"), data.get("price"), data.get("currency")
        if (
            isinstance(symbol, str)
            and re.fullmatch(r"[A-Za-z0-9.\-]{1,16}", symbol)
            and currency in ("USD", "CNY", "HKD")
            and _number(price)
            and price > 0
        ):
            return f"{symbol} 返回的行情报价为 {price} {currency}，可能有延迟。"
    if name == "hotel_search" and kind == "hotel_search" and provenance == "public_web":
        return _hotel(data)
    return ""
