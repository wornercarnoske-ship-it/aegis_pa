from __future__ import annotations

import logging
import re
from datetime import datetime, time as dtime, timezone
from typing import Any
from urllib.parse import quote as url_quote
from zoneinfo import ZoneInfo

import httpx

from aegis_pa.runtime.deadline import DeadlineClient, DeadlineExceeded, current_deadline

from aegis_pa.config import Settings
from aegis_pa.connectors.web_research import run_multi_provider_search
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

logger = logging.getLogger(__name__)

# Common Chinese stock name aliases for ergonomic queries
_NAME_ALIAS: dict[str, str] = {
    "茅台": "600519",
    "贵州茅台": "600519",
    "宁德时代": "300750",
    "比亚迪": "002594",
    "腾讯": "0700.HK",
    "腾讯控股": "0700.HK",
    "阿里巴巴": "9988.HK",
    "美团": "3690.HK",
    "小米": "1810.HK",
    "苹果": "AAPL",
    "英伟达": "NVDA",
    "特斯拉": "TSLA",
    "微软": "MSFT",
    "谷歌": "GOOGL",
    "亚马逊": "AMZN",
}


_CURRENCY_ALIAS: dict[str, str] = {
    "RMB": "CNY", "人民币": "CNY", "元": "CNY", "美元": "USD", "美金": "USD",
    "日元": "JPY", "日圆": "JPY", "欧元": "EUR", "英镑": "GBP", "港币": "HKD",
    "港元": "HKD", "新元": "SGD", "新加坡元": "SGD", "台币": "TWD", "新台币": "TWD",
    "韩元": "KRW", "澳元": "AUD", "加元": "CAD", "瑞郎": "CHF",
}


def stock_symbol(name: str) -> str:
    return _NAME_ALIAS.get(name, name).upper()


def stock_display_name(symbol: str) -> str:
    """Use only the local symbol directory for labels on verified receipts."""
    aliases = (name for name, code in _NAME_ALIAS.items() if code == symbol)
    return max(aliases, key=len, default="")


def _should_abort_deadline(exc: DeadlineExceeded) -> bool:
    clock = current_deadline.get()
    return exc.outcome == "caller_exhausted" or (clock is not None and clock.remaining_ms <= 2000)


def _determine_cn_market_status() -> str:
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    if now.weekday() >= 5:
        return "CLOSED（周末休市）"
    t = now.time()
    if (dtime(9, 30) <= t <= dtime(11, 30)) or (dtime(13, 0) <= t <= dtime(15, 0)):
        return "TRADING（A股盘中交易）"
    return "CLOSED（A股非交易时段/已收盘）"


def _determine_us_market_status(market_state: str | None) -> str:
    if market_state:
        ms = market_state.upper()
        if ms == "REGULAR":
            return "TRADING（美股常规盘中）"
        if ms == "PRE":
            return "PRE_MARKET（美股盘前）"
        if ms == "POST":
            return "POST_MARKET（美股盘后）"
        return f"CLOSED（美股休市 / {ms}）"
    now = datetime.now(ZoneInfo("America/New_York"))
    if now.weekday() >= 5:
        return "CLOSED（周末休市）"
    if dtime(9, 30) <= now.time() <= dtime(16, 0):
        return "TRADING（美股常规盘中）"
    return "CLOSED（美股休市）"


def _cn_secid(code: str) -> str:
    # Shanghai: 6xxxx -> 1.code; Shenzhen/ChiNext/BJ: 0/3/8/4 -> 0.code
    prefix = "1" if code.startswith(("5", "6", "9")) else "0"
    return f"{prefix}.{code}"


async def _fetch_tencent_cn(client: httpx.AsyncClient, code: str) -> dict[str, Any]:
    prefix = "sh" if code.startswith(("5", "6", "9")) else "sz"
    resp = await client.get(
        f"https://qt.gtimg.cn/q={prefix}{code}",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    resp.raise_for_status()
    text = resp.content.decode("gbk", errors="ignore")
    m = re.search(r'"([^"]+)"', text)
    if not m:
        raise ValueError(f"腾讯财经未返回 A 股 {code} 行情")
    parts = m.group(1).split("~")
    if len(parts) < 35 or not parts[3]:
        raise ValueError(f"腾讯财经返回字段不完整: {code}")

    def _f(idx: int) -> float | None:
        try:
            return round(float(parts[idx]), 2) if parts[idx] else None
        except DeadlineExceeded:
            raise
        except Exception:
            return None

    raw_ts = parts[30] if len(parts) > 30 else ""
    if len(raw_ts) == 14 and raw_ts.isdigit():
        quote_time = (
            f"{raw_ts[0:4]}-{raw_ts[4:6]}-{raw_ts[6:8]} "
            f"{raw_ts[8:10]}:{raw_ts[10:12]}:{raw_ts[12:14]} CST"
        )
    else:
        quote_time = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S CST")

    return {
        "symbol": parts[2] or code,
        "name": parts[1] or code,
        "market": "CN_A",
        "currency": "CNY",
        "price": _f(3),
        "prev_close": _f(4),
        "open": _f(5),
        "change": _f(31),
        "change_pct": _f(32),
        "high": _f(33),
        "low": _f(34),
        "market_status": _determine_cn_market_status(),
        "quote_time": quote_time,
        "source": "Tencent Finance",
    }


async def _fetch_eastmoney_cn(client: httpx.AsyncClient, code: str) -> dict[str, Any]:
    resp = await client.get(
        "https://push2.eastmoney.com/api/qt/stock/get",
        params={
            "secid": _cn_secid(code),
            "fields": "f43,f44,f45,f46,f47,f57,f58,f60,f169,f170",
        },
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
            "Referer": "https://quote.eastmoney.com/",
            "Accept": "*/*",
        },
    )
    resp.raise_for_status()
    data = resp.json().get("data")
    if not data or data.get("f43") in (None, "-"):
        raise ValueError(f"未查到 A 股代码 {code} 的行情")

    # Eastmoney returns prices multiplied by 100
    def _scaled(val: Any) -> float | None:
        if val is None or val == "-":
            return None
        return round(float(val) / 100.0, 2)

    price = _scaled(data.get("f43"))
    prev_close = _scaled(data.get("f60"))
    change = _scaled(data.get("f169"))
    change_pct = _scaled(data.get("f170"))
    if change is None and price is not None and prev_close is not None:
        change = round(price - prev_close, 2)
    if change_pct is None and change is not None and prev_close:
        change_pct = round(change / prev_close * 100, 2)

    return {
        "symbol": str(data.get("f57") or code),
        "name": str(data.get("f58") or code),
        "market": "CN_A",
        "currency": "CNY",
        "price": price,
        "prev_close": prev_close,
        "open": _scaled(data.get("f46")),
        "high": _scaled(data.get("f44")),
        "low": _scaled(data.get("f45")),
        "change": change,
        "change_pct": change_pct,
        "market_status": _determine_cn_market_status(),
        "quote_time": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S CST"),
        "source": "Eastmoney",
    }


async def _fetch_tencent_us(client: httpx.AsyncClient, symbol: str) -> dict[str, Any]:
    sym = symbol.upper().replace("-", ".")
    resp = await client.get(
        f"https://qt.gtimg.cn/q=us{url_quote(sym, safe='.')}",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    resp.raise_for_status()
    text = resp.content.decode("gbk", errors="ignore")
    m = re.search(r'"([^"]+)"', text)
    if not m:
        raise ValueError(f"腾讯财经未返回美股 {sym} 行情")
    parts = m.group(1).split("~")
    if len(parts) < 35 or not parts[3]:
        raise ValueError(f"腾讯财经美股返回字段不完整: {sym}")

    def _f(idx: int) -> float | None:
        try:
            return round(float(parts[idx]), 3) if parts[idx] else None
        except Exception:
            return None

    return {
        "symbol": sym,
        "name": parts[1] or sym,
        "market": "US",
        "currency": "USD",
        "price": _f(3),
        "prev_close": _f(4),
        "open": _f(5),
        "change": _f(31),
        "change_pct": _f(32),
        "high": _f(33),
        "low": _f(34),
        "market_status": _determine_us_market_status(None),
        "quote_time": f"{parts[30]} EST" if len(parts) > 30 and parts[30] else datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S CST"),
        "source": "Tencent Finance (US)",
    }


async def _fetch_tencent_hk(client: httpx.AsyncClient, hk_num: str) -> dict[str, Any]:
    code5 = hk_num.zfill(5)
    resp = await client.get(
        f"https://qt.gtimg.cn/q=hk{code5}",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    resp.raise_for_status()
    text = resp.content.decode("gbk", errors="ignore")
    m = re.search(r'"([^"]+)"', text)
    if not m:
        raise ValueError(f"腾讯财经未返回港股 {code5} 行情")
    parts = m.group(1).split("~")
    if len(parts) < 35 or not parts[3]:
        raise ValueError(f"腾讯财经港股返回字段不完整: {code5}")

    def _f(idx: int) -> float | None:
        try:
            return round(float(parts[idx]), 3) if parts[idx] else None
        except Exception:
            return None

    return {
        "symbol": f"{hk_num.lstrip('0').zfill(4)}.HK",
        "name": parts[1] or code5,
        "market": "HK",
        "currency": "HKD",
        "price": _f(3),
        "prev_close": _f(4),
        "open": _f(5),
        "change": _f(31),
        "change_pct": _f(32),
        "high": _f(33),
        "low": _f(34),
        "market_status": "HKEX",
        "quote_time": f"{parts[30]} HKT" if len(parts) > 30 and parts[30] else datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S CST"),
        "source": "Tencent Finance (HK)",
    }


async def _fetch_yahoo(client: httpx.AsyncClient, symbol: str) -> dict[str, Any]:
    last_exc: Exception | None = None
    encoded = url_quote(symbol, safe=".-^")
    resp: httpx.Response | None = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            r = await client.get(
                f"https://{host}/v8/finance/chart/{encoded}",
                params={"interval": "1d", "range": "5d"},
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
            )
            r.raise_for_status()
            resp = r
            break
        except DeadlineExceeded:
            raise
        except Exception as exc:
            last_exc = exc
    if resp is None:
        raise last_exc or ValueError(f"Yahoo Finance 无法连接: {symbol}")
    result = (resp.json().get("chart") or {}).get("result") or []
    if not result:
        raise ValueError(f"Yahoo Finance 未返回 {symbol} 的行情")

    meta = result[0].get("meta") or {}
    price = meta.get("regularMarketPrice")
    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
    change = round(float(price) - float(prev_close), 4) if (price is not None and prev_close) else None
    change_pct = round(change / float(prev_close) * 100, 2) if (change is not None and prev_close) else None

    ts = meta.get("regularMarketTime")
    quote_time = (
        datetime.fromtimestamp(int(ts), tz=timezone.utc)
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .strftime("%Y-%m-%d %H:%M:%S CST")
        if ts
        else datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S CST")
    )

    is_hk = symbol.upper().endswith(".HK")
    market_status = (
        f"MARKET_STATE: {meta.get('marketState', 'UNKNOWN')}"
        if is_hk
        else _determine_us_market_status(meta.get("marketState"))
    )

    return {
        "symbol": str(meta.get("symbol") or symbol).upper(),
        "name": str(meta.get("shortName") or meta.get("longName") or symbol),
        "market": "HK" if is_hk else str(meta.get("exchangeName") or "US"),
        "currency": str(meta.get("currency") or "USD"),
        "price": round(float(price), 3) if price is not None else None,
        "prev_close": round(float(prev_close), 3) if prev_close is not None else None,
        "high": round(float(meta["regularMarketDayHigh"]), 3) if meta.get("regularMarketDayHigh") else None,
        "low": round(float(meta["regularMarketDayLow"]), 3) if meta.get("regularMarketDayLow") else None,
        "change": round(change, 3) if change is not None else None,
        "change_pct": change_pct,
        "market_status": market_status,
        "quote_time": quote_time,
        "source": "Yahoo Finance",
    }


def register_finance_tools(
    registry: ToolRegistry,
    settings: Settings,
    redis_cp: RedisControlPlane,
) -> None:
    async def stock_quote(args: dict[str, Any]) -> ToolOutcome:
        raw_sym = str(args.get("symbol") or "").strip()
        if not raw_sym:
            return ToolOutcome(content="请提供股票代码或常见中文名称（如 AAPL、NVDA、600519、0700.HK、茅台）。", ok=False)

        norm = stock_symbol(raw_sym)
        # Normalize SH600519 / SZ000001 / 600519.SS / 000001.SZ -> 600519; bare 0700/00700 -> 0700.HK
        prefixed_cn = re.match(r"^(?:SH|SZ|BJ)(\d{6})$", norm)
        if prefixed_cn:
            norm = prefixed_cn.group(1)
        cn_match = re.match(r"^(\d{6})(?:\.(?:SS|SH|SZ|BJ))?$", norm)
        hk_match = re.match(r"^(\d{4,5})(?:\.HK)?$", norm) if not cn_match else None
        if hk_match and "." not in norm and len(hk_match.group(1)) not in (4, 5):
            hk_match = None
        yahoo_sym = norm.replace(".", "-") if (not cn_match and not hk_match and re.fullmatch(r"[A-Z]{1,5}\.[A-Z]", norm)) else norm

        cache_key = f"stock:{norm}"
        cached = await redis_cp.cache_get(cache_key)
        if cached is not None:
            return ToolOutcome(
                content=cached["content"],
                details=cached["details"],
                provenance="trusted_api",
                cached=True,
            )

        quote: dict[str, Any] | None = None
        async with DeadlineClient(timeout=10.0) as client:
            if cn_match:
                code = cn_match.group(1)
                try:
                    quote = await _fetch_tencent_cn(client, code)
                except DeadlineExceeded as exc:
                    if _should_abort_deadline(exc):
                        raise
                    quote = None
                except Exception as exc1:
                    logger.warning("Tencent CN quote failed (%s), falling back to Yahoo/Eastmoney", exc1)
                if quote is None:
                    suffix = ".SS" if code.startswith(("5", "6", "9")) else ".SZ"
                    try:
                        quote = await _fetch_yahoo(client, f"{code}{suffix}")
                        quote["market"] = "CN_A"
                        quote["market_status"] = _determine_cn_market_status()
                    except DeadlineExceeded as exc:
                        if _should_abort_deadline(exc):
                            raise
                        quote = None
                    except Exception:
                        quote = None
                if quote is None:
                    try:
                        quote = await _fetch_eastmoney_cn(client, code)
                    except DeadlineExceeded as exc:
                        if _should_abort_deadline(exc):
                            raise
                        quote = None
                    except Exception:
                        quote = None
            elif hk_match:
                hk_num = hk_match.group(1).lstrip("0").zfill(4)
                try:
                    quote = await _fetch_yahoo(client, f"{hk_num}.HK")
                except DeadlineExceeded as exc:
                    if _should_abort_deadline(exc):
                        raise
                    quote = None
                except Exception:
                    quote = None
                if quote is None:
                    try:
                        quote = await _fetch_tencent_hk(client, hk_num)
                    except DeadlineExceeded as exc:
                        if _should_abort_deadline(exc):
                            raise
                        quote = None
                    except Exception:
                        quote = None
            else:
                try:
                    quote = await _fetch_yahoo(client, yahoo_sym)
                except DeadlineExceeded as exc:
                    if _should_abort_deadline(exc):
                        raise
                    quote = None
                except Exception as exc:
                    logger.warning("Yahoo US quote failed for %s (%s), falling back to Tencent US", yahoo_sym, exc)
                    quote = None
                if quote is None:
                    try:
                        quote = await _fetch_tencent_us(client, yahoo_sym)
                    except DeadlineExceeded as exc:
                        if _should_abort_deadline(exc):
                            raise
                        quote = None
                    except Exception:
                        quote = None

        if quote is None:
            # Fallback to authoritative financial web search (Tavily/Brave/Google with stock_quote domain boost)
            provider, items = await run_multi_provider_search(
                settings=settings,
                query=f"{raw_sym} stock price latest quote",
                limit=4,
                topic="stock_quote",
                time_range="day",
            )
            if not items:
                return ToolOutcome(
                    content=f"未能通过直连行情或财经搜索获取到 '{raw_sym}' 的有效报价，请核对股票代码。",
                    ok=False,
                    provenance="public_web",
                )
            lines = [f"直连行情未命中 '{raw_sym}'，已通过权威财经域名检索（provider={provider}）："]
            for i, it in enumerate(items, 1):
                lines.append(f"{i}. {it['title']}\n   URL: {it['url']}\n   摘要: {it['snippet']}")
            return ToolOutcome(
                content="\n".join(lines),
                details={"card_type": "web_search", "query": raw_sym, "provider": provider, "results": items},
                provenance="public_web",
            )

        sign = "+" if (quote.get("change") or 0) >= 0 else ""
        content = (
            f"【市场状态：{quote['market_status']}】\n"
            f"标的：{quote['name']} ({quote['symbol']}) | 交易所/市场：{quote['market']}\n"
            f"最新/收盘价：{quote['price']} {quote['currency']} "
            f"（涨跌：{sign}{quote['change']} / {sign}{quote['change_pct']}%，昨收：{quote['prev_close']}）\n"
            f"区间：最低 {quote.get('low')} ~ 最高 {quote.get('high')}\n"
            f"数据时间：{quote['quote_time']} | 来源：{quote['source']}（仅只读查询，不支持下单交易）"
        )
        details = {"card_type": "stock", **quote}
        await redis_cp.cache_set(cache_key, {"content": content, "details": details}, ttl_seconds=30)
        return ToolOutcome(content=content, details=details, provenance="trusted_api")

    async def fx_convert(args: dict[str, Any]) -> ToolOutcome:
        raw_base = str(args.get("from_currency") or "USD").strip()
        raw_target = str(args.get("to_currency") or "CNY").strip()
        base = _CURRENCY_ALIAS.get(raw_base, _CURRENCY_ALIAS.get(raw_base.upper(), raw_base.upper()))
        target = _CURRENCY_ALIAS.get(raw_target, _CURRENCY_ALIAS.get(raw_target.upper(), raw_target.upper()))
        if not re.fullmatch(r"[A-Z]{3}", base) or not re.fullmatch(r"[A-Z]{3}", target):
            return ToolOutcome(content=f"货币代码格式无效：{raw_base} -> {raw_target}", ok=False)
        amount = float(args.get("amount") if args.get("amount") is not None else 1.0)
        if amount < 0:
            return ToolOutcome(content="换算金额不能为负数。", ok=False)

        cache_key = f"fx:{base}:{target}"
        cached = await redis_cp.cache_get(cache_key)
        rate: float | None = None
        updated_at = ""
        source = "open.er-api.com"
        was_cached = False

        if cached is not None:
            rate = float(cached["rate"])
            updated_at = str(cached["updated_at"])
            was_cached = True
        else:
            async with DeadlineClient(timeout=10.0) as client:
                resp = await client.get(f"https://open.er-api.com/v6/latest/{base}")
                resp.raise_for_status()
                body = resp.json()
                rates = body.get("rates") or {}
                if target not in rates:
                    return ToolOutcome(content=f"不支持的货币代码：{base} -> {target}", ok=False)
                rate = float(rates[target])
                updated_at = str(body.get("time_last_update_utc") or "")
            await redis_cp.cache_set(cache_key, {"rate": rate, "updated_at": updated_at}, ttl_seconds=3600)

        converted = round(amount * rate, 4)
        conv_str = f"{converted:.4f}" if 0 < abs(converted) < 1 else f"{converted:.2f}"
        content = (
            f"实时参考汇率（{source}，更新时间：{updated_at}）：\n"
            f"1 {base} = {rate:.4f} {target}\n"
            f"换算结果：{amount:g} {base} = {conv_str} {target}"
        )
        details = {
            "card_type": "fx",
            "from_currency": base,
            "to_currency": target,
            "amount": amount,
            "rate": rate,
            "converted": converted,
            "updated_at": updated_at,
            "source": source,
        }
        return ToolOutcome(content=content, details=details, provenance="trusted_api", cached=was_cached)

    registry.register(
        ToolSpec(
            name="stock_quote",
            description="查询 A 股（如 600519/茅台）、美股（如 AAPL/NVDA）、港股（如 0700.HK/腾讯）的真实行情价格与市场开休市状态。仅只读查询。",
            parameters={
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "股票代码或常见名称，如 AAPL、NVDA、600519、0700.HK、茅台、腾讯"},
                },
                "required": ["symbol"],
            },
            risk_level="R0",
            provenance="trusted_api",
            category="finance",
            handler=stock_quote,
        )
    )

    registry.register(
        ToolSpec(
            name="fx_convert",
            description="查询真实国际参考汇率并换算金额。答复时保留源币种与目标币种的 ISO 代码、汇率方向和对应金额，区分参考汇率和实际成交价。",
            parameters={
                "type": "object",
                "properties": {
                    "from_currency": {"type": "string", "description": "源币种 ISO 代码，如 USD、JPY、EUR、HKD"},
                    "to_currency": {"type": "string", "description": "目标币种 ISO 代码，如 CNY、USD"},
                    "amount": {"type": "number", "description": "换算金额，默认 1"},
                },
                "required": ["from_currency", "to_currency"],
            },
            risk_level="R0",
            provenance="trusted_api",
            category="finance",
            handler=fx_convert,
        )
    )
