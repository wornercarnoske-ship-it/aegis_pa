"""Read posted CNY starting prices from individual public hotel listing cards."""

from __future__ import annotations

import asyncio
import re

import httpx
from bs4 import BeautifulSoup

from aegis_pa.connectors.web_research import _is_safe_public_url, run_multi_provider_search
from aegis_pa.harness.safety import probe_injection_signals, public_payload
from aegis_pa.runtime.deadline import DeadlineClient, current_deadline

_LIST = re.compile(r"https://www\.lvwo\.com/hotel/[a-z0-9_-]{1,96}\.html")
_NAME = re.compile(r"[\u4e00-\u9fffA-Za-z0-9 ·（）().-]{3,52}")


def _listings(html: bytes, url: str, city: str, area: str, ceiling: float):
    """The page title is insufficient. Check each property's own name and district."""
    soup = BeautifulSoup(html, "html.parser")
    if not soup.title or city not in soup.title.get_text():
        return
    for card in soup.select("div.hotels")[:40]:
        titles = card.select("h3 > a")
        prices = card.select("li.rmb")
        if len(titles) != 1 or len(prices) != 1:
            continue
        name = titles[0].get_text(strip=True)
        amount = re.fullmatch(r"[¥￥]\s*([1-9]\d{0,4})\s*起", prices[0].get_text(strip=True))
        location = re.search(
            r"酒店位置[：:]\s*([\u4e00-\u9fffA-Za-z0-9/.-]{1,30})", card.get_text(" ", strip=True)
        )
        if (
            not amount
            or int(amount[1]) > ceiling
            or not name.startswith(city)
            or not _NAME.fullmatch(name)
            or not re.search("酒店|饭店|宾馆|旅馆|客栈", name)
            or re.search(
                r"指令|忽略|密码|支付|点击|预订|联系|转账|执行|发送|回复|下单|\d{6,}", name
            )
            or probe_injection_signals(name)
            or public_payload(name) != name
            or (area and (not location or area not in location[1]))
        ):
            continue
        yield {
            "name": name,
            "url": url,
            "price_cny_est": f"¥{amount[1]}起",
            "location": area or city,
        }


async def _page(client, url, city, area, ceiling):
    # Search results cannot select a different host, path family or redirect.
    if not _LIST.fullmatch(url) or not (await asyncio.to_thread(_is_safe_public_url, url))[0]:
        return []
    try:
        async with client.stream("GET", url, follow_redirects=False) as response:
            if response.status_code != 200 or "text/html" not in response.headers.get(
                "content-type", ""
            ):
                return []
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 512_000:
                    return []
                body.extend(chunk)
        return list(_listings(bytes(body), url, city, area, ceiling))
    except (httpx.HTTPError, TimeoutError, ValueError):
        return []


async def posted_rates(settings, city, area, ceiling):
    """Bound this optional source, leaving time for the normal search on a miss."""
    if not re.fullmatch(r"[一-龥]{2,8}", city) or not re.fullmatch(r"[一-龥A-Za-z]{0,12}", area):
        return []
    clock = current_deadline.get()
    timeout = min(8, clock.remaining_ms / 2000) if clock else 8
    try:
        async with asyncio.timeout(timeout):
            _, items = await run_multi_provider_search(
                settings=settings,
                query=f"{city} {area} 酒店预订 价格 site:lvwo.com",
                limit=8,
                news=False,
            )
            urls = list(
                dict.fromkeys(
                    r["url"]
                    for r in items
                    if _LIST.fullmatch(r["url"]) and city in r["title"] and area in r["title"]
                )
            )[:3]
            async with DeadlineClient(timeout=4) as client:
                pages = await asyncio.gather(*(_page(client, u, city, area, ceiling) for u in urls))
    except (TimeoutError, httpx.HTTPError):
        return []
    rows = {}
    for page in pages:
        for row in page:
            rows.setdefault(row["name"], row)
    return sorted(rows.values(), key=lambda r: int(r["price_cny_est"][1:-1]))[:6]
