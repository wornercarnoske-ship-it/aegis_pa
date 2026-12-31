"""Project a few bounded facts from successful, typed connector receipts.

This is a separate answer, never a way to approve the model's original prose.
Only allowlisted fields can cross this boundary. In particular no tool error,
mail body, calendar title, HTML, search snippet, link or arbitrary tool text.
"""

from __future__ import annotations

import math
import re
from datetime import date
from decimal import Decimal
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from aegis_pa.harness.safety import probe_injection_signals, public_payload


class PriceFact(NamedTuple):
    subject: str
    amount: Decimal
    currency: str
    source: str
    kind: str


_CURRENCIES = {
    "元": "CNY",
    "人民币": "CNY",
    "￥": "CNY",
    "¥": "CNY",
    "美元": "USD",
    "$": "USD",
    "港元": "HKD",
    "港币": "HKD",
    "欧元": "EUR",
    "€": "EUR",
}
_MONEY = re.compile(
    r"(?P<before>USD|CNY|HKD|EUR|[$￥¥€])\s*(?P<amount>\d[\d,]*(?:\.\d+)?)|"
    r"(?P<value>\d[\d,]*(?:\.\d+)?)\s*(?P<after>USD|CNY|HKD|EUR|美元|港元|港币|人民币|欧元|元)",
    re.IGNORECASE,
)


def conflicting_prices(text: str, facts: list[PriceFact]) -> bool:
    """Check comparisons against individual connector records before model review."""
    subjects = {fact.subject.casefold() for fact in facts}
    if len(subjects) < 2:
        return False
    last = 0
    for match in _MONEY.finditer(text):
        prefix = text[last : match.start()].casefold()
        last = match.end()
        names = [subject for subject in subjects if subject in prefix]
        if len(names) != 1:
            return True
        unit = (match["before"] or match["after"]).upper()
        currency = _CURRENCIES.get(unit, unit)
        amount = Decimal((match["amount"] or match["value"]).replace(",", ""))
        if not any(
            f.subject.casefold() == names[0] and f.amount == amount and f.currency == currency
            for f in facts
        ):
            return True
    return False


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


def _hotel(data: dict, prices: list[PriceFact] | None) -> str:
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
        source = next((s for s in sources if isinstance(s, dict) and s.get("url") == url
                       and name in f"{s.get('title', '')} {s.get('snippet', '')}"), None)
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
            price = rf"(?:[¥￥]\s*{re.escape(num)}(?![\d.,~-])|{re.escape(num)}\s*元)"
            if re.search(
                re.escape(name)
                + rf"[ ，、,：:|·-]{{0,8}}(?:每晚|房价|参考价)?[ ：:]{{0,3}}{price}",
                text,
            ):
                if prices is not None:
                    prices.append(PriceFact(name, Decimal(num), "CNY", url, "hotel_search"))
                suffix = "起" if value.endswith("起") else ""
                name += f"（参考价 {num} 元{suffix}）"
        if name not in rows:
            rows.append(name)
        if len(rows) == 3:
            break
    if not rows:
        return ""
    # The area is a search filter, never a claim about distance or availability.
    city, area = _label(data.get("city")), _label(data.get("area"))
    location = " ".join(dict.fromkeys(s for s in (city, area) if s))
    scope = f"以「{location}」为范围" if location else ""
    return scope + "检索到的候选有" + "、".join(rows) + "。是否符合全部条件、实时房价与余房仍需核实。"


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


def receipt_line(
    name: str,
    provenance: str,
    data: dict[str, Any],
    *,
    prices: list[PriceFact] | None = None,
    source_id: str = "",
    forecast_date: str = "",
) -> str:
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
        if data.get("source") != "Open-Meteo" or not city:
            return ""
        if forecast_date:
            rows = [r for r in data.get("forecast") or [] if isinstance(r, dict) and r.get("date") == forecast_date]
            if len(rows) != 1:
                return ""
            row = rows[0]
            low, high = row.get("temp_min_c"), row.get("temp_max_c")
            condition = _label(row.get("condition"))
            if not (condition and _number(low) and _number(high) and -100 <= low <= high <= 70):
                return ""
            return f"{city} {forecast_date} 天气预报为{condition}，{low} 至 {high}℃。"
        if not isinstance(current, dict):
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
            if prices is not None:
                prices.append(
                    PriceFact(symbol, Decimal(str(price)), currency, source_id, "stock_quote")
                )
            from aegis_pa.connectors.finance import stock_display_name

            label = stock_display_name(symbol)
            subject = f"{label}（{symbol}）" if label else symbol
            return f"{subject} 返回的行情报价为 {price} {currency}，可能有延迟。"
    if name == "hotel_search" and kind == "hotel_search" and provenance == "public_web":
        return _hotel(data, prices)
    return ""


def converted_difference(prompt: str, path: list[dict]) -> str:
    """Reuse a verified FX rate only for a uniquely grounded preceding comparison."""
    if not ("差额" in prompt and "人民币" in prompt and ("换" in prompt or "折" in prompt)):
        return ""
    if not re.search(r"只(?:返回|给|要|报|说|输出)", prompt) or re.search(
        r"\d|最新|实时|发送|支付", prompt
    ):
        return ""
    prior = next(
        (
            node
            for node in reversed(path)
            if node.get("role") == "assistant" and not node.get("tool_calls")
        ),
        {},
    )
    answer = prior.get("content") or ""
    if prior.get("tainted") or not re.search("差|贵|便宜", answer):
        return ""
    data = [
        node["details"]
        for node in path
        if node.get("role") == "tool"
        and node.get("provenance") == "trusted_api"
        and (node.get("meta") or {}).get("ok")
        and node.get("tool_name") in ("stock_quote", "fx_convert")
        and node.get("details")
    ]
    fx = next((item for item in reversed(data) if item.get("card_type") == "fx"), {})
    base, rate = fx.get("from_currency"), fx.get("rate")
    if not (
        _number(rate)
        and rate > 0
        and base in ("USD", "HKD", "EUR")
        and fx.get("to_currency") == "CNY"
        and _number(fx.get("amount"))
    ):
        return ""
    values = set()
    # Exclude the rate illustration (1 base = rate target), not the
    # independently checked comparison in the source currency.
    comparison = "\n".join(line for line in answer.splitlines() if "汇率" not in line)
    for match in _MONEY.finditer(comparison):
        code = (match["before"] or match["after"]).upper()
        if _CURRENCIES.get(code, code) != base:
            return ""
        values.add(Decimal((match["amount"] or match["value"]).replace(",", "")))
    # Verify both operands against independent receipts; never recycle the
    # converted principal or use an unverified model-supplied difference.
    principal = Decimal(str(fx["amount"]))
    pairs = set()
    for item in data:
        if (
            item.get("card_type") == "stock"
            and item.get("currency") == base
            and _number(item.get("price"))
            and item.get("symbol")
            and item["symbol"] in answer
        ):
            price = Decimal(str(item["price"]))
            difference = abs(principal - price)
            if {principal, price, difference} == values:
                pairs.add(difference)
    if len(pairs) == 1:
        return f"{pairs.pop() * Decimal(str(rate)):.2f} CNY"
    return ""


def weather_range(prompt: str, data: dict) -> str:
    """A displayed forecast requires both bounds and the observed local day."""
    if data.get("source") != "Open-Meteo" or not re.search("高低温|最高.*最低|最低.*最高", prompt):
        return ""
    if "今天" not in prompt or any(
        v in prompt for v in ("明天", "昨天", "后天", "降水", "下雨", "穿什么")
    ):
        return ""
    observed = str(data.get("observed_at") or "")[:10]
    city = _label(data.get("city"))
    if not city or city not in prompt or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", observed):
        return ""
    for row in data.get("forecast") or []:
        lo, hi = row.get("temp_min_c"), row.get("temp_max_c")
        if row.get("date") == observed and _number(lo) and _number(hi) and -100 <= lo <= hi <= 70:
            return f"{city}今天（{observed}）预报最低 {lo}℃，最高 {hi}℃。来源为 Open-Meteo。"
    return ""


def timed_receipt(prompt: str, history: list[dict], completed: set[str]) -> str:
    """Use only a single read result or a unique bound ticket and calendar pair."""
    if not prompt or any(
        word in prompt for word in ("发送", "转发", "取消", "修改", "创建", "删除", "翻译", "预订")
    ):
        return ""
    tools = [
        node
        for node in history
        if node.get("role") == "tool"
        and (node.get("meta") or {}).get("ok")
        and not node.get("tainted")
    ]
    if not tools or tools[-1].get("tool_name") not in completed:
        return ""
    latest = tools[-1].get("details") or {}
    if completed == {"weather_forecast"} and tools[-1].get("provenance") == "trusted_api":
        return weather_range(prompt, latest)
    if completed not in ({"datetime_calc"}, {"email_read"}):
        return ""
    # Parse the date and the two *labelled* times in one trusted itinerary.
    # No subject, prose, links or ticket identifiers may appear in the answer.
    tickets = set()
    for node in tools:
        if node.get("provenance") != "private_email":
            continue
        data = node.get("details") or {}
        entries = data.get("items", []) if node.get("tool_name") == "email_search" else [data]
        for item in entries:
            if not item.get("trusted_sender") or item.get("q_llm_quarantined"):
                continue
            body = item.get("body_preview") or item.get("snippet") or ""
            if probe_injection_signals(body) or not re.search(
                "车票|列车", (item.get("subject") or "") + body
            ):
                continue
            stamps = re.findall(r"(\d{4})年(\d{1,2})月(\d{1,2})日", body)
            clocks = re.findall(r"([01]\d|2[0-3]):([0-5]\d)", body)
            if len(stamps) != 1 or len(clocks) != 2 or not re.search("出发|开出|发车", body):
                continue
            arrival = re.search(r"(?:抵达|到达)([\u4e00-\u9fff]{2,8})", body)
            if not arrival or clocks[0] >= clocks[1] or "次日" in body:
                continue
            try:
                day = date(*map(int, stamps[0])).isoformat()
            except ValueError:
                continue
            tickets.add(
                (item.get("id") or item.get("message_id"), day, ":".join(clocks[0]), arrival[1])
            )
    if completed == {"datetime_calc"} and "哪天" in prompt and "到" in prompt:
        days = {d for _, d, _, city in tickets if city in prompt}
        if len(days) == 1 and latest.get("resolved_date") in days:
            return f"车票显示到达日期是 {days.pop()}。"
    if completed == {"email_read"} and "发车" in prompt and "之前" in prompt:
        matches = {(d, t) for key, d, t, _ in tickets if key and key == latest.get("message_id")}
        if len(matches) != 1:
            return ""
        day, departure = matches.pop()
        for node in reversed(tools):
            if (
                node.get("tool_name") != "calendar_list"
                or node.get("provenance") != "private_calendar"
            ):
                continue
            events = (node.get("details") or {}).get("events") or []
            starts = {
                e["start"][11:16]
                for e in events
                if str(e.get("start", "")).startswith(day + "T")
                and any(
                    prompt[i : i + 2] in str(e.get("summary") or "") for i in range(len(prompt) - 1)
                )
            }
            if (
                len(starts) == 1
                and re.fullmatch(r"\d\d:\d\d", start := starts.pop())
                and start < departure
            ):
                return f"是的，日程 {start} 开始，列车 {departure} 发车，日程先开始。"
            break
    return ""


async def previous_comparison(run, prompt: str) -> str:
    """Read the same public snapshot without repeating or authorizing the blocked search."""
    from aegis_pa.connectors.travel_hotel import _comparison_requested, _nightly_price, hotel_cache_key
    from aegis_pa.intent.privacy import is_public_question

    if run.is_task or not is_public_question(prompt) or any(
        mark in prompt for mark in ("下单", "付款", "支付", "发送", "预订", "翻译", "修改预算")
    ):
        return ""
    path = await run.tree.get_recent_branch(run.session_id, run.head, limit=32)
    for i in range(len(path) - 1, -1, -1):
        node = path[i]
        if node.get("tool_name") != "hotel_search" or not (node.get("meta") or {}).get("ok"):
            continue
        if node.get("session_id") != run.session_id or node.get("provenance") != "public_web":
            return ""
        data = node.get("details") or {}
        args = data.get("args") or {}
        snapshot, city = data.get("quote_snapshot"), data.get("city")
        if not snapshot or not city or city != args.get("city") or city not in prompt:
            return ""
        limit = args.get("max_price_cny")
        if type(limit) not in (float, int) or limit != data.get("max_price_cny"):
            return ""
        key = hotel_cache_key(
            city, area=args.get("area") or "", max_price_cny=limit,
            min_rating=args.get("min_rating"), requirements=args.get("requirements") or "",
        )
        cached = (await run.redis.cache_get(key) or {}).get("details") or {}
        if cached.get("quote_snapshot") != snapshot or cached.get("city") != city:
            return ""
        matches = []
        for row in cached.get("hotels", []):
            name, price = _label(row.get("name")), _nightly_price(row)
            short = name.removesuffix("酒店").removesuffix("宾馆")
            if (len(short) >= 2 and short in prompt and _comparison_requested(name, [prompt])
                    and price is not None and price > Decimal(str(limit))):
                matches.append((name, price))
        if len(matches) != 1:
            return ""
        name, price = matches[0]
        for prior in reversed(path[i+1:]):
            if prior.get("role") != "assistant" or prior.get("tool_calls"):
                continue
            rows = [r for r in data.get("hotels", []) if r["name"] in (prior.get("content") or "")]
            if not rows:
                continue
            if len(rows) != 1 or rows[0] not in cached["hotels"]:
                return ""
            other, base = _label(rows[0]["name"]), _nightly_price(rows[0])
            if not other or not base or base > Decimal(str(limit)):
                return ""
            return (
                f"按上次参考价，{name}每晚 {price} 元，在{other}的 {base} 元基础上"
                f"每晚多花 {price - base} 元就够。仅供比较，原预算未改，实时余房尚未确认。"
            )
        return ""
    return ""
