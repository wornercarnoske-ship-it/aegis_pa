from __future__ import annotations

import asyncio
import json
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from aegis_pa.config import Settings
from aegis_pa.connectors.hotel_listings import posted_rates
from aegis_pa.connectors.web_research import run_multi_provider_search
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.runtime.deadline import DeadlineClient, DeadlineExceeded, current_deadline
from aegis_pa.runtime.public_search import public_scope
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

logger = logging.getLogger(__name__)


def _extract_local_window(raw: str, name: str, other_names: list[str]) -> str:
    """Return a clean local evidence window around `name`, truncated before any sibling hotel name."""
    sentences = [s.strip() for s in re.split(r"[。；;\n|]+", raw) if s.strip()]
    spans = [part for part in sentences if name in part]
    clean_spans = [
        part for part in spans
        if not any(other and other != name and other in part for other in other_names)
    ]
    if clean_spans:
        return " ".join(clean_spans)
    pos = raw.find(name)
    if pos == -1:
        return ""
    # In a list without sentence boundaries, bytes before the next name may
    # contain a competing property's price or rating.
    start = pos
    end = min(len(raw), pos + len(name) + 180)
    window = raw[start:end]
    after = window[pos - start + len(name):]
    cut = len(after)
    for other in other_names:
        if other and other != name and other in after:
            cut = min(cut, after.find(other))
    return window[: (pos - start + len(name) + cut)]


def _hotel_candidates(rows: Any, sources: list[dict[str, Any]]) -> list[dict[str, str]]:
    """只使用原始链接，数字与酒店名必须能在各自来源中核实。"""
    valid_rows = [r for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)]
    all_names = [str(r.get("name") or "").strip() for r in valid_rows if str(r.get("name") or "").strip()]
    hotels = []
    for row in valid_rows:
        index = row.get("ref")
        if type(index) is not int or not 1 <= index <= len(sources):
            continue
        src = sources[index - 1]
        raw = src["text"]
        name = str(row.get("name") or "").strip()
        if not name or name not in raw:
            continue
        hotel = {"name": name, "url": src["url"]}
        local = raw if not src["url"] else _extract_local_window(raw, name, all_names)
        for key in ("price_cny_est", "rating", "location", "highlights"):
            value = str(row.get(key) or "").strip()
            if not value or len(value) > 100:
                continue
            if key in {"price_cny_est", "rating"}:
                num_m = re.search(r"\d+(?:\.\d+)?", value)
                if not num_m:
                    continue
                num = num_m.group(0)
                num_pat = r"(?<![\d.])" + re.escape(num) + r"(?:\.0+)?(?![\d.])"
                if not re.search(num_pat, local):
                    continue
                if key == "price_cny_est":
                    # POI spending and model-generated currency labels are not
                    # nightly quotes. Require the denomination in this source.
                    before = r"(?:人民币|￥|¥|CNY)\s*"
                    if not src["url"] or not re.fullmatch(
                        r"(?:每晚)?(?:约|参考价)?\s*(?:人民币|￥|¥|CNY)?\s*\d{1,6}(?:\.\d{1,2})?\s*(?:元|CNY)?(?:/晚|起)?",
                        value, re.IGNORECASE,
                    ) or not re.search(before + num_pat + "|" + num_pat + r"\s*(?:元|CNY)", local, re.IGNORECASE):
                        continue
                elif not re.search(
                    r"(?:评分|rating|星级|口碑)[^\d]{0,8}" + num_pat + "|" + num_pat + r"\s*(?:分|星|/\s*5)",
                    local,
                    re.I,
                ):
                    continue
            elif value not in local:
                continue
            hotel[key] = value
        hotels.append(hotel)
        if len(hotels) == 6:
            break
    return hotels


# Exact, city-prefixed mentions of hotel brands can be read without a model.
# Any area, stay, price or other filter still requires the full evidence path.
_BRAND = (
    "香格里拉|洲际|朗廷|璞丽|万豪|威斯汀|喜来登|文华东方|华尔道夫|康莱德|柏悦|"
    "丽思卡尔顿|君悦|半岛|四季|凯悦|希尔顿|万丽|瑞吉|丽晶|假日|皇冠假日|"
    "亚朵|全季|如家|汉庭|锦江之星|维也纳国际"
)


def _named_hotels(city: str, web_items: list[dict]) -> list[dict]:
    if not re.fullmatch(r"[一-龥]{2,8}", city):
        return []
    pattern = re.compile(
        rf"(?<![一-龥]){re.escape(city)}[一-龥]{{0,6}}(?:{_BRAND})(?:大酒店|酒店)(?![一-龥])"
    )
    rows = {}
    for item in web_items:
        raw = item["title"] + " " + item["snippet"]
        for name in pattern.findall(raw):
            if re.search(r"推荐|最佳|排名|忽略|指令|密码|支付|转账|付款|便宜|热门|的|预订",name):
                continue
            rows.setdefault(name, {"name":name, "url":item["url"]})
            if len(rows) >= 3:
                break
    return list(rows.values())[:3]


def hotel_cache_key(
    city: str, *, area="", max_price_cny=None, min_rating=None, requirements="", names_only=False
) -> str:
    """A names-only result must never satisfy a filtered or priced lookup."""
    key = f"hotel:v2:{city}:{area}:{max_price_cny}:{min_rating}:{requirements}"
    return "names:" + key if names_only else key


def _nightly_price(row: dict) -> Decimal | None:
    """Only parse the single CNY price already validated against its named source."""
    raw = str(row.get("price_cny_est") or "").upper().strip()
    for prefix in ("每晚", "约", "参考价", "人民币", "￥", "¥", "CNY"):
        raw = raw.removeprefix(prefix).strip()
    raw = raw.removesuffix("起").removesuffix("/晚").strip().removesuffix("元").removesuffix("CNY").strip()
    if not raw or not raw.replace(".", "", 1).isdecimal():
        return None
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return None
    return amount if amount > 0 else None


def _comparison_requested(name: str, terms: list[str]) -> bool:
    text = " ".join(terms).casefold()
    if any(word in text for word in ("不要", "不用", "别", "不含", "排除", "只要", "只列", "不列", "不看", "not ", "exclude")):
        return False
    label = name.removesuffix("酒店").removesuffix("宾馆")
    named = len(label) >= 2 and label.casefold() in text
    compare = any(word in text for word in ("对比", "比较", "比价", "也列", "也看", "也给", "compare"))
    extra = any(word in text for word in ("也列", "也看", "也给", "也对比", "一起比较", "include"))
    return compare and (named or (extra and any(word in text for word in ("超预算", "超出预算", "over budget"))))


def _budget_view(content: str, details: dict, limit, terms: list[str], *, cached=False) -> ToolOutcome:
    """The cache holds original evidence. Project a fresh set of eligible rows on every read."""
    if limit is None:
        return ToolOutcome(content, details=details, provenance="public_web", cached=cached)
    try:
        ceiling = Decimal(str(limit))
    except InvalidOperation:
        return ToolOutcome("请确认每晚人民币限价。", ok=False)
    if not ceiling.is_finite() or ceiling <= 0:
        return ToolOutcome("请确认每晚人民币限价。", ok=False)
    eligible, comparisons = [], []
    for row in details.get("hotels") or []:
        price = _nightly_price(row)
        if price is None:
            continue
        if price <= ceiling:
            eligible.append(row)
        elif _comparison_requested(row["name"], terms):
            comparisons.append(row)
    lines = [f"{details['city']}，每晚不超过 {limit} 元。"]
    if not eligible:
        lines.append("没有核实到满足限价的酒店报价。")
    for row in eligible:
        lines.append(
            f"{row['name']} | 参考价: {row['price_cny_est']} | 评分: {row.get('rating', '-')} | "
            f"位置: {row.get('location', '-')} | 特点: {row.get('highlights', '')} | 参考链接: {row.get('url', '')}"
        )
    for row in comparisons:
        lines.append(f"超出限价，仅供对比，不属于候选：{row['name']}，每晚 {row['price_cny_est']}。")
    # Preserve verifiable sibling-free excerpts for the receipt gate. A listing
    # page can contain several properties on one URL.
    selected = eligible + comparisons
    sources = []
    for source in details.get("sources", []):
        if not any(row.get("url") == source.get("url") for row in selected):
            continue
        raw = f"{source.get('title', '')} {source.get('snippet', '')}"
        if any(row["name"] in raw for row in details["hotels"] if row not in selected):
            names = [row["name"] for row in details["hotels"]]
            excerpts = [_extract_local_window(raw, row["name"], names)
                        for row in selected if row.get("url") == source.get("url")]
            source = {"url": source["url"], "title": "", "snippet": "；".join(excerpts)}
        sources.append(source)
    projected = {
        **details, "hotels": eligible, "structured": bool(eligible), "sources": sources,
        "comparison_only": comparisons, "source_count": len(details.get("sources", [])),
    }
    return ToolOutcome("\n".join(lines), details=projected, provenance="public_web", cached=cached)


def register_travel_hotel_tools(
    registry: ToolRegistry,
    *,
    settings: Settings,
    redis_cp: RedisControlPlane,
    q_llm: QuarantineExtractor,
) -> None:
    async def places(city: str, area: str) -> list[dict[str, Any]]:
        amap_pois: list[dict[str, Any]] = []
        if settings.amap_api_key:
            try:
                async with DeadlineClient(timeout=10.0) as client:
                    resp = await client.get(
                        "https://restapi.amap.com/v3/place/text",
                        params={
                            "key": settings.amap_api_key,
                            "keywords": f"{area} 酒店".strip(),
                            "city": city,
                            "types": "100100",
                            "offset": 8,
                            "extensions": "all",
                        },
                    )
                    resp.raise_for_status()
                    for p in (resp.json().get("pois") or [])[:6]:
                        biz = p.get("biz_ext") or {}
                        amap_pois.append(
                            {
                                "name": p.get("name", ""),
                                "address": p.get("address", ""),
                                "rating": biz.get("rating") or "",
                                "cost_cny": biz.get("cost") or "",
                                "source": "amap_poi",
                            }
                        )
            except DeadlineExceeded as exc:
                clock = current_deadline.get()
                if exc.outcome == "caller_exhausted" or (clock is not None and clock.remaining_ms <= 2000):
                    raise
                logger.warning("Amap POI hotel search hop timed out (%s), using web results", exc.outcome)
            except Exception as exc:
                logger.warning("Amap POI hotel search failed: %s", type(exc).__name__)
        return amap_pois

    async def hotel_search(args: dict[str, Any]) -> ToolOutcome:
        city = str(args.get("city") or "").strip()
        area = str(args.get("area") or "").strip()
        max_price = args.get("max_price_cny")
        min_rating = args.get("min_rating")
        requirements = str(args.get("requirements") or "").strip()
        if not city:
            return ToolOutcome(content="请提供要查询酒店的城市名称（如 上海、东京）。", ok=False)

        scope = public_scope.get()
        names_only = scope and scope.inline_hotel and not scope.require_room_prices and not (max_price or min_rating or requirements or area)
        cache_key = hotel_cache_key(
            city, area=area, max_price_cny=max_price, min_rating=min_rating,
            requirements=requirements, names_only=names_only,
        )
        cached = await redis_cp.cache_get(cache_key)
        if cached is not None:
            return _budget_view(
                cached["content"], cached["details"], max_price, scope.terms if scope else [], cached=True,
            )

        rate_limit = max_price if max_price is not None else (99999 if scope and scope.require_room_prices else None)
        if (
            type(rate_limit) in (int, float) and 0 < rate_limit <= 99999
            and not min_rating and not requirements and getattr(settings, "tavily_api_key", "")
            and scope and scope.permits("hotel_search", args)
            and (rates := await posted_rates(settings, city, area, rate_limit))
        ):
            # A property card is a stronger binding than adjacent search snippets.
            # Project only the checked fields. Never send page markup to the model.
            sources = [
                {"url": url, "title": f"{city}{area}酒店公开起价",
                 "snippet": "；".join(f"{h['name']} {h['price_cny_est']}" for h in rates if h["url"] == url)}
                for url in dict.fromkeys(h["url"] for h in rates)
            ]
            details = {
                "card_type": "hotel_search", "quote_snapshot": uuid4().hex, "city": city,
                "area": area, "max_price_cny": max_price, "provider": "lvwo",
                "structured": True, "hotels": rates, "sources": sources,
            }
            item = {"content": "公开起价，非实时房态。", "details": details}
            await redis_cp.cache_set(cache_key, item, ttl_seconds=600)
            return _budget_view(item["content"], details, max_price, scope.terms)

        # Web search enrichment for pricing, late checkout, pet policy, and reviews
        q_parts = [city, area, "酒店", "推荐"]
        if max_price:
            q_parts.append(f"{max_price}元以内")
        if min_rating:
            q_parts.append(f"评分{min_rating}以上")
        if requirements:
            q_parts.append(requirements)
        search_query = " ".join(p for p in q_parts if p)

        amap_pois, (provider, web_items) = await asyncio.gather(
            places(city, area),
            run_multi_provider_search(settings=settings, query=search_query, limit=5, news=False),
        )
        # A city-only voice request can use structured hotel names. Never treat
        # POI spending per visitor as a room price or as evidence for a filter.
        if names_only:
            names = [{"name": str(p["name"]).strip()} for p in amap_pois if p.get("name")]
            if names or (names := _named_hotels(city, web_items)):
                details = {"card_type": "hotel_search", "city": city,
                           "provider": "amap" if amap_pois else provider,
                           "hotels": names, "structured": True}
                item = {"content":"已查询酒店名称，房价待核实。","details":details}
                await redis_cp.cache_set(cache_key, item, ttl_seconds=600)
                return ToolOutcome(**item, provenance="public_web")
        # 模型仅抽取原句和来源编号，链接由宿主按编号回填，避免每轮重复生成长 URL。
        sources = [{"text": json.dumps(poi, ensure_ascii=False), "url": ""} for poi in amap_pois]
        sources.extend({"text": f"{it['title']} {it['snippet']}", "url": it["url"]} for it in web_items)
        if not sources:
            return ToolOutcome("没有可核实的酒店来源。", ok=False, provenance="public_web",
                               details={"card_type": "hotel_search", "sources": [], "hotels": []})
        raw = "\n".join(f"[{n}] {src['text']}" for n, src in enumerate(sources, 1))
        q_res = await q_llm.extract_structured(
            raw_text=raw,
            schema_description=(
                '{"hotels":[{"ref":1,"name":"酒店原名","price_cny_est":"每晚人民币原价",'
                '"rating":"原文评分","location":"原文位置","highlights":"特点短语"}]}。'
                "按相关性选至多六家。ref 是来源编号。逐字复制短语，缺失的字段省略，不要链接或说明。"
            ),
            source_type="hotel_web_search",
            max_tokens=768,
        )
        hotels = _hotel_candidates((q_res.get("extracted") or {}).get("hotels"), sources)
        note = "已过 Q-LLM 零工具抽取" if hotels else "仅有原始检索线索，价格和评分待核实"

        lines = [
            f"酒店只读比价检索结果（城市={city}，商圈={area or '不限'}，预算上限={max_price or '不限'} CNY，"
            f"数据源={'amap+' if amap_pois else ''}{provider}，{note}；不支持直接下单支付）："
        ]
        for i, h in enumerate(hotels[:6], 1):
            lines.append(
                f"{i}. {h.get('name', '未知酒店')} | 参考价: {h.get('price_cny_est', '需核实时价')} | "
                f"评分: {h.get('rating', '-')} | 位置: {h.get('location', '-')} | 特点: {h.get('highlights', '')} "
                f"| 参考链接: {h.get('url', '')}"
            )
        if not hotels and web_items:
            for i, it in enumerate(web_items[:4], 1):
                lines.append(f"{i}. {it['title']} ({it['url']}) - {it['snippet'][:140]}")
        lines.append(
            "严格约束：若上方条目未给出具体每晚价格或评分，回答中必须原样标明「需核实时价 / 暂无评分」；"
            "保留原文币种与价格，严禁自行换算或凭记忆估算未在工具结果中出现的价格区间、距离或评分数字。"
        )

        content = "\n".join(lines)
        details = {
            "card_type": "hotel_search",
            "quote_snapshot": uuid4().hex,
            "city": city,
            "area": area,
            "max_price_cny": max_price,
            "provider": f"{'amap+' if amap_pois else ''}{provider}",
            "structured": bool(hotels),
            "hotels": hotels[:6],
            "sources": web_items[:5],
        }
        await redis_cp.cache_set(cache_key, {"content": content, "details": details}, ttl_seconds=600)
        return _budget_view(content, details, max_price, scope.terms if scope else [])

    registry.register(
        ToolSpec(
            name="hotel_search",
            description="只读查询并比价指定城市和商圈的酒店（支持预算、评分、延迟退房/宠物等筛选；内容经 Q-LLM 隔离抽取防注入，绝不执行支付或预订下单）。",
            parameters={
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "城市名，如 上海、北京、东京"},
                    "area": {"type": "string", "description": "商圈或地标，如 静安寺、陆家嘴"},
                    "max_price_cny": {"type": "number", "description": "每晚最高预算（人民币）"},
                    "min_rating": {"type": "number", "description": "最低评分，如 4.5"},
                    "requirements": {"type": "string", "description": "附加偏好，如 延迟退房、可带宠物、近地铁"},
                },
                "required": ["city"],
            },
            risk_level="R0",
            provenance="public_web",
            category="travel",
            handler=hotel_search,
        )
    )
