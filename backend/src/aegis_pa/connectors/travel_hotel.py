from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from aegis_pa.config import Settings
from aegis_pa.connectors.web_research import run_multi_provider_search
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.runtime.deadline import DeadlineClient, DeadlineExceeded
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

logger = logging.getLogger(__name__)


def _hotel_candidates(rows: Any, sources: list[dict[str, Any]]) -> list[dict[str, str]]:
    """只使用原始链接，数字与酒店名必须能在各自来源中核实。"""
    hotels = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        index = row.get("ref")
        if type(index) is not int or not 1 <= index <= len(sources):
            continue
        src = sources[index - 1]
        raw = src["text"]
        name = str(row.get("name") or "").strip()
        if not name or name not in raw:
            continue
        hotel = {"name": name, "url": src["url"]}
        sentences = re.split(r"[。；;\n|]+", raw)
        spans = [part for part in sentences if name in part]
        spans = [part for part in spans if not re.search(
            r"酒店|宾馆|旅馆|度假村|hotel\b|resort\b", part.replace(name, ""), re.I
        )]
        local = spans[0] if len(spans) == 1 else ""
        if not src["url"]:
            local = raw  # 每个 POI 是一条独立实体记录。
        for key in ("price_cny_est", "rating", "location", "highlights"):
            value = str(row.get(key) or "").strip()
            if not value or len(value) > 100 or value not in local:
                continue
            if key in {"price_cny_est", "rating"}:
                pattern = r"(?<![\d.])" + re.escape(value) + r"(?![\d.])"
                if not re.search(pattern, local):
                    continue
                if key == "price_cny_est":
                    before = r"(?:人民币|￥|¥|CNY|cost_cny|房价|每晚)[^\d]{0,6}"
                    money = r"(?:(?:¥|￥|CNY)\s*\d+|\d+\s*(?:元|CNY))"
                    if not (re.search(before + pattern + "|" + pattern + r"\s*(?:元|CNY)", local, re.I)
                            or re.search(money, value, re.I)):
                        continue
                elif not re.search(r"(?:评分|rating|星级)[^\d]{0,6}" + pattern + "|" + pattern + r"\s*(?:分|星)", local, re.I):
                    continue
            hotel[key] = value
        hotels.append(hotel)
        if len(hotels) == 6:
            break
    return hotels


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
            except DeadlineExceeded:
                raise
            except Exception as exc:
                logger.warning("Amap POI hotel search failed: %s", exc)
        return amap_pois

    async def hotel_search(args: dict[str, Any]) -> ToolOutcome:
        city = str(args.get("city") or "").strip()
        area = str(args.get("area") or "").strip()
        max_price = args.get("max_price_cny")
        min_rating = args.get("min_rating")
        requirements = str(args.get("requirements") or "").strip()
        if not city:
            return ToolOutcome(content="请提供要查询酒店的城市名称（如 上海、东京）。", ok=False)

        cache_key = f"hotel:{city}:{area}:{max_price}:{min_rating}:{requirements}"
        cached = await redis_cp.cache_get(cache_key)
        if cached is not None:
            return ToolOutcome(
                content=cached["content"],
                details=cached["details"],
                provenance="public_web",
                cached=True,
            )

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
        # 模型仅抽取原句和来源编号，链接由宿主按编号回填，避免每轮重复生成长 URL。
        sources = [{"text": json.dumps(poi, ensure_ascii=False), "url": ""} for poi in amap_pois]
        sources.extend({"text": f"{it['title']} {it['snippet']}", "url": it["url"]} for it in web_items)
        if not sources:
            return ToolOutcome("没有可核实的酒店来源。", ok=False, provenance="public_web")
        raw = "\n".join(f"[{n}] {src['text']}" for n, src in enumerate(sources, 1))
        q_res = await q_llm.extract_structured(
            raw_text=raw,
            schema_description=(
                '{"hotels":[{"ref":1,"name":"酒店原名","price_cny_est":"每晚人民币原价",'
                '"rating":"原文评分","location":"原文位置","highlights":"特点短语"}]}。'
                "按相关性选至多六家。ref 是来源编号。逐字复制短语，缺失的字段省略，不要链接或说明。"
            ),
            source_type="hotel_web_search",
            max_tokens=380,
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
            "严格约束：若上方条目未给出具体每晚价格或评分，回答中必须原样标明「需核实时价 / 暂无评分」，严禁凭记忆估算价格区间、距离或评分数字。"
        )

        content = "\n".join(lines)
        details = {
            "card_type": "hotel_search",
            "city": city,
            "area": area,
            "max_price_cny": max_price,
            "provider": f"{'amap+' if amap_pois else ''}{provider}",
            "structured": bool(hotels),
            "hotels": hotels[:6],
            "sources": web_items[:5],
        }
        await redis_cp.cache_set(cache_key, {"content": content, "details": details}, ttl_seconds=600)
        return ToolOutcome(content=content, details=details, provenance="public_web")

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
