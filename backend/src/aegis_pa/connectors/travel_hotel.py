from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from aegis_pa.config import Settings
from aegis_pa.connectors.web_research import run_multi_provider_search
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

logger = logging.getLogger(__name__)


def register_travel_hotel_tools(
    registry: ToolRegistry,
    *,
    settings: Settings,
    redis_cp: RedisControlPlane,
    q_llm: QuarantineExtractor,
) -> None:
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

        amap_pois: list[dict[str, Any]] = []
        if settings.amap_api_key:
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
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
            except Exception as exc:
                logger.warning("Amap POI hotel search failed: %s", exc)

        # Web search enrichment for pricing, late checkout, pet policy, and reviews
        q_parts = [city, area, "酒店", "推荐"]
        if max_price:
            q_parts.append(f"{max_price}元以内")
        if min_rating:
            q_parts.append(f"评分{min_rating}以上")
        if requirements:
            q_parts.append(requirements)
        search_query = " ".join(p for p in q_parts if p)

        provider, web_items = await run_multi_provider_search(
            settings=settings,
            query=search_query,
            limit=5,
            news=False,
        )

        # Combine untrusted public snippets and extract clean structured candidates via zero-tool Q-LLM
        raw_blob_parts = []
        if amap_pois:
            raw_blob_parts.append("高德 POI 数据:\n" + json.dumps(amap_pois, ensure_ascii=False))
        for it in web_items:
            raw_blob_parts.append(f"Title: {it['title']}\nURL: {it['url']}\nSnippet: {it['snippet']}")
        raw_blob = "\n\n".join(raw_blob_parts)

        q_res = await q_llm.extract_structured(
            raw_text=raw_blob or f"No results for {search_query}",
            schema_description=(
                '{"hotels": [{"name": str, "price_cny_est": str, "rating": str, '
                '"location": str, "highlights": str, "url": str}], '
                '"notes": str}'
            ),
            source_type="hotel_web_search",
        )
        hotels = (q_res.get("extracted") or {}).get("hotels") or []
        notes = str((q_res.get("extracted") or {}).get("notes") or "")

        lines = [
            f"酒店只读比价检索结果（城市={city}，商圈={area or '不限'}，预算上限={max_price or '不限'} CNY，"
            f"数据源={'amap+' if amap_pois else ''}{provider}，已过 Q-LLM 零工具抽取；不支持直接下单支付）："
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
        if notes:
            lines.append(f"说明：{notes}")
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
