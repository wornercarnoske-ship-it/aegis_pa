from __future__ import annotations

import ipaddress
import logging
import re
import socket
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import httpx

from aegis_pa.runtime.deadline import DeadlineClient, DeadlineExceeded, current_deadline
from bs4 import BeautifulSoup

from aegis_pa.config import Settings
from aegis_pa.harness.safety import sanitize_html_to_text
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Curated authoritative domain boost table by search topic category
TOPIC_DOMAINS: dict[str, list[str]] = {
    "stock_quote": [
        "finance.yahoo.com",
        "nasdaq.com",
        "marketwatch.com",
        "investing.com",
        "tradingview.com",
    ],
    "exchange_rate": [
        "xe.com",
        "oanda.com",
        "ecb.europa.eu",
        "federalreserve.gov",
    ],
    "crypto_price": [
        "coinmarketcap.com",
        "coingecko.com",
        "binance.com",
    ],
    "international_news": [
        "reuters.com",
        "apnews.com",
        "bbc.com",
        "cnn.com",
    ],
    "technology_news": [
        "techcrunch.com",
        "theverge.com",
        "arstechnica.com",
        "technologyreview.com",
        "wired.com",
    ],
    "finance_news": [
        "reuters.com",
        "bloomberg.com",
        "wsj.com",
        "cnbc.com",
        "marketwatch.com",
        "ft.com",
    ],
    "government_policy": [
        "congress.gov",
        "europa.eu",
        "whitehouse.gov",
        "gov.uk",
    ],
    "scientific_research": [
        "arxiv.org",
        "nature.com",
        "science.org",
        "ieee.org",
        "acm.org",
    ],
    "company_info": [
        "crunchbase.com",
        "sec.gov",
    ],
}


def _is_safe_public_url(url: str) -> tuple[bool, str]:
    """Deterministic SSRF protection blocking loopback, RFC1918 intranet, link-local, and non-HTTP schemes."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False, f"Unsupported URL scheme: {parsed.scheme}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "Missing hostname"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
        return False, f"Blocked local/internal host: {host}"

    try:
        ip_obj = ipaddress.ip_address(host)
        ips = [ip_obj]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
            ips = [ipaddress.ip_address(info[4][0]) for info in infos]
        except DeadlineExceeded:
            raise
        except Exception as exc:
            return False, f"DNS resolution failed for {host}: {exc}"

    for ip in ips:
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False, f"SSRF guard blocked non-public IP {ip} for host {host}"
    return True, "ok"


async def _search_tavily(
    client: httpx.AsyncClient,
    api_key: str,
    query: str,
    limit: int,
    *,
    news: bool = False,
    include_domains: list[str] | None = None,
    time_range: str | None = None,
) -> list[dict[str, str]]:
    body: dict[str, Any] = {
        "api_key": api_key,
        "query": query,
        "max_results": limit,
        "search_depth": "basic",
        "include_answer": False,
    }
    if news:
        body["topic"] = "news"
    if include_domains:
        body["include_domains"] = include_domains
    if time_range in ("day", "week", "month", "year"):
        body["time_range"] = time_range

    resp = await client.post("https://api.tavily.com/search", json=body)
    resp.raise_for_status()
    items = resp.json().get("results") or []
    return [
        {
            "title": str(it.get("title") or ""),
            "url": str(it.get("url") or ""),
            "snippet": str(it.get("content") or "")[:500],
            "published_date": str(it.get("published_date") or ""),
        }
        for it in items[:limit]
    ]


async def _search_brave(
    client: httpx.AsyncClient,
    api_key: str,
    query: str,
    limit: int,
    *,
    news: bool = False,
    time_range: str | None = None,
) -> list[dict[str, str]]:
    params: dict[str, Any] = {"q": query, "count": limit}
    freshness_map = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}
    if time_range in freshness_map:
        params["freshness"] = freshness_map[time_range]

    url = (
        "https://api.search.brave.com/res/v1/news/search"
        if news
        else "https://api.search.brave.com/res/v1/web/search"
    )
    resp = await client.get(
        url,
        params=params,
        headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
    )
    resp.raise_for_status()
    data = resp.json()
    items = (data.get("results") if news else (data.get("web") or {}).get("results")) or []
    return [
        {
            "title": str(it.get("title") or ""),
            "url": str(it.get("url") or ""),
            "snippet": str(it.get("description") or "")[:500],
            "published_date": str(it.get("age") or it.get("page_age") or ""),
        }
        for it in items[:limit]
    ]


async def _search_google_cse(
    client: httpx.AsyncClient,
    api_key: str,
    cx: str,
    query: str,
    limit: int,
    *,
    time_range: str | None = None,
) -> list[dict[str, str]]:
    params: dict[str, Any] = {"key": api_key, "cx": cx, "q": query, "num": min(10, limit)}
    restrict_map = {"day": "d1", "week": "w1", "month": "m1", "year": "y1"}
    if time_range in restrict_map:
        params["dateRestrict"] = restrict_map[time_range]

    resp = await client.get("https://www.googleapis.com/customsearch/v1", params=params)
    resp.raise_for_status()
    items = resp.json().get("items") or []
    return [
        {
            "title": str(it.get("title") or ""),
            "url": str(it.get("link") or ""),
            "snippet": str(it.get("snippet") or "")[:500],
            "published_date": "",
        }
        for it in items[:limit]
    ]


async def _search_duckduckgo_html(client: httpx.AsyncClient, query: str, limit: int) -> list[dict[str, str]]:
    resp = await client.post(
        "https://html.duckduckgo.com/html/",
        data={"q": query},
        headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        follow_redirects=True,
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")
    results: list[dict[str, str]] = []
    for div in soup.select(".result"):
        a = div.select_one("a.result__a")
        if not a:
            continue
        href = str(a.get("href") or "")
        if "uddg=" in href:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            if qs.get("uddg"):
                href = qs["uddg"][0]
        if not href.startswith(("http://", "https://")):
            continue
        title = a.get_text(" ", strip=True)
        snip_el = div.select_one(".result__snippet")
        snippet = snip_el.get_text(" ", strip=True) if snip_el else ""
        results.append({"title": title, "url": href, "snippet": snippet[:500], "published_date": ""})
        if len(results) >= limit:
            break
    return results


async def _search_bing_rss(client: httpx.AsyncClient, query: str, limit: int) -> list[dict[str, str]]:
    resp = await client.get(
        "https://www.bing.com/search",
        params={"q": query, "format": "rss"},
        headers={"User-Agent": _UA},
        follow_redirects=True,
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "xml")
    results: list[dict[str, str]] = []
    for item in soup.find_all("item")[:limit]:
        title = item.title.get_text(strip=True) if item.title else ""
        link = item.link.get_text(strip=True) if item.link else ""
        desc = item.description.get_text(strip=True) if item.description else ""
        pub = item.pubDate.get_text(strip=True) if item.pubDate else ""
        if link.startswith(("http://", "https://")):
            results.append({"title": title, "url": link, "snippet": desc[:500], "published_date": pub})
    return results


async def _query_perplexity_agent(
    client: httpx.AsyncClient,
    api_key: str,
    query: str,
    *,
    preset: str = "fast-search",
) -> tuple[str, list[dict[str, str]]]:
    """Call Perplexity Agent API (/v1/agent) for multi-hop grounded web research."""
    now_utc = datetime.now(timezone.utc).isoformat(timespec="minutes")
    body = {
        "preset": preset,
        "instructions": (
            f"Current UTC time: {now_utc}. Answer accurately and concisely based on live web search. "
            "Include exact figures, dates/timestamps, and market/event status when relevant."
        ),
        "input": [{"role": "user", "content": query}],
    }
    resp = await client.post(
        "https://api.perplexity.ai/v1/agent",
        json=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("status") != "completed":
        raise RuntimeError(f"Perplexity status={payload.get('status')}")
    answer = ""
    sources: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in payload.get("output") or []:
        if item.get("type") == "message":
            answer += "".join(part.get("text", "") for part in item.get("content") or [])
        elif item.get("type") == "search_results":
            for row in item.get("results") or []:
                url = str(row.get("url") or "")
                if url and url not in seen:
                    seen.add(url)
                    sources.append(
                        {
                            "title": str(row.get("title") or url),
                            "url": url,
                            "snippet": str(row.get("snippet") or "")[:300],
                            "published_date": str(row.get("date") or ""),
                        }
                    )
    return answer.strip(), sources[:8]


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _hop_timeout_can_fallback(exc: DeadlineExceeded) -> bool:
    """Allow provider fallback on per-hop timeout when overall run still has >2s budget."""
    if exc.outcome == "caller_exhausted":
        return False
    clock = current_deadline.get()
    return clock is None or clock.remaining_ms > 2000


async def run_multi_provider_search(
    *,
    settings: Settings,
    query: str,
    limit: int = 5,
    news: bool = False,
    topic: str | None = None,
    time_range: str | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """Deterministic fallback chain: Tavily -> Brave -> Google CSE -> DuckDuckGo -> Bing RSS."""
    # English-only domain allowlists starve Chinese queries; skip domain boost for CJK queries.
    domains = None if _CJK_RE.search(query) else (TOPIC_DOMAINS.get(topic or "", []) or None)
    async with DeadlineClient(timeout=14.0) as client:
        # 1. Tavily (supports native topic="news" + include_domains domain boost)
        if settings.tavily_api_key:
            try:
                items = await _search_tavily(
                    client,
                    settings.tavily_api_key,
                    query,
                    limit,
                    news=news,
                    include_domains=domains,
                    time_range=time_range,
                )
                # If domain-boosted search returned empty, retry open-web Tavily once
                if not items and domains:
                    items = await _search_tavily(
                        client,
                        settings.tavily_api_key,
                        query,
                        limit,
                        news=news,
                        include_domains=None,
                        time_range=time_range,
                    )
                if items:
                    return "tavily", items
            except DeadlineExceeded as exc:
                if not _hop_timeout_can_fallback(exc):
                    raise
                logger.warning("Tavily hop timed out (%s), falling back", exc.outcome)
            except Exception as exc:
                logger.warning("Tavily search failed, falling back: %s", type(exc).__name__)

        # 2. Brave Search (web & dedicated news endpoint)
        if settings.brave_api_key:
            try:
                items = await _search_brave(
                    client,
                    settings.brave_api_key,
                    query,
                    limit,
                    news=news,
                    time_range=time_range,
                )
                if items:
                    return "brave", items
            except DeadlineExceeded as exc:
                if not _hop_timeout_can_fallback(exc):
                    raise
                logger.warning("Brave hop timed out (%s), falling back", exc.outcome)
            except Exception as exc:
                logger.warning("Brave search failed, falling back: %s", type(exc).__name__)

        # 3. Google Custom Search
        if settings.google_api_key and settings.google_cx:
            try:
                items = await _search_google_cse(
                    client,
                    settings.google_api_key,
                    settings.google_cx,
                    query,
                    limit,
                    time_range=time_range,
                )
                if items:
                    return "google_cse", items
            except DeadlineExceeded as exc:
                if not _hop_timeout_can_fallback(exc):
                    raise
                logger.warning("Google CSE hop timed out (%s), falling back", exc.outcome)
            except Exception as exc:
                logger.warning("Google CSE search failed, falling back: %s", type(exc).__name__)

        # 4. Zero-key public fallbacks
        try:
            items = await _search_duckduckgo_html(client, query, limit)
            if items:
                return "duckduckgo", items
        except DeadlineExceeded as exc:
            if not _hop_timeout_can_fallback(exc):
                raise
            logger.warning("DDG hop timed out (%s), falling back", exc.outcome)
        except Exception as exc:
            logger.warning("DDG fallback failed: %s", exc)

        try:
            items = await _search_bing_rss(client, query, limit)
            if items:
                return "bing_rss", items
        except DeadlineExceeded as exc:
            if not _hop_timeout_can_fallback(exc):
                raise
            logger.warning("Bing RSS hop timed out (%s)", exc.outcome)
        except Exception as exc:
            logger.warning("Bing RSS fallback failed: %s", exc)

    return "none", []


def register_web_research_tools(
    registry: ToolRegistry,
    settings: Settings,
    redis_cp: RedisControlPlane,
) -> None:
    async def web_search(args: dict[str, Any]) -> ToolOutcome:
        query = str(args.get("query") or "").strip()
        limit = max(1, min(8, int(args.get("max_results") or 5)))
        topic = str(args.get("topic") or "").strip() or None
        time_range = str(args.get("time_range") or "").strip() or None
        if not query:
            return ToolOutcome(content="请提供搜索关键词。", ok=False)

        cache_key = f"websearch:{topic or 'gen'}:{time_range or 'any'}:{query}:{limit}"
        cached = await redis_cp.cache_get(cache_key)
        if cached is not None:
            return ToolOutcome(
                content=cached["content"],
                details=cached["details"],
                provenance="public_web",
                cached=True,
            )

        provider, items = await run_multi_provider_search(
            settings=settings,
            query=query,
            limit=limit,
            news=False,
            topic=topic,
            time_range=time_range,
        )
        if not items:
            return ToolOutcome(
                content=f"联网搜索 '{query}' 未返回有效结果，请尝试更换关键词。",
                details={"card_type": "web_search", "query": query, "provider": provider, "results": []},
                provenance="public_web",
                ok=False,
            )

        lines = [f"联网搜索结果（query='{query}', provider={provider}, topic={topic or 'general'}, count={len(items)}）："]
        for i, it in enumerate(items, 1):
            pub = f" [{it['published_date']}]" if it.get("published_date") else ""
            lines.append(f"{i}. {it['title']}{pub}\n   URL: {it['url']}\n   摘要: {it['snippet']}")

        content = "\n".join(lines)
        details = {
            "card_type": "web_search",
            "query": query,
            "provider": provider,
            "topic": topic or "general",
            "results": items,
        }
        await redis_cp.cache_set(cache_key, {"content": content, "details": details}, ttl_seconds=300)
        return ToolOutcome(content=content, details=details, provenance="public_web")

    async def news_search(args: dict[str, Any]) -> ToolOutcome:
        query = str(args.get("query") or "").strip()
        category = str(args.get("category") or "international_news").strip()
        time_range = str(args.get("time_range") or "week").strip()
        limit = max(1, min(8, int(args.get("max_results") or 5)))
        if not query:
            return ToolOutcome(content="请提供新闻检索关键词或主题（如 AI 大模型、美联储、英伟达财报）。", ok=False)

        cache_key = f"news:{category}:{time_range}:{query}:{limit}"
        cached = await redis_cp.cache_get(cache_key)
        if cached is not None:
            return ToolOutcome(
                content=cached["content"],
                details=cached["details"],
                provenance="public_web",
                cached=True,
            )

        topic_key = category if category in TOPIC_DOMAINS else "international_news"
        provider, items = await run_multi_provider_search(
            settings=settings,
            query=query,
            limit=limit,
            news=True,
            topic=topic_key,
            time_range=time_range,
        )
        if not items:
            return ToolOutcome(
                content=f"近期新闻检索 '{query}' 未命中，请放宽时间范围或调整关键词。",
                details={"card_type": "news", "query": query, "provider": provider, "results": []},
                provenance="public_web",
                ok=False,
            )

        lines = [
            f"实时新闻结果（query='{query}', category={topic_key}, range={time_range}, provider={provider}, count={len(items)}）："
        ]
        for i, it in enumerate(items, 1):
            pub = f" ({it['published_date']})" if it.get("published_date") else ""
            lines.append(f"{i}. {it['title']}{pub}\n   URL: {it['url']}\n   摘要: {it['snippet']}")

        content = "\n".join(lines)
        details = {
            "card_type": "news",
            "query": query,
            "category": topic_key,
            "time_range": time_range,
            "provider": provider,
            "results": items,
        }
        await redis_cp.cache_set(cache_key, {"content": content, "details": details}, ttl_seconds=180)
        return ToolOutcome(content=content, details=details, provenance="public_web")

    async def perplexity_research(args: dict[str, Any]) -> ToolOutcome:
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolOutcome(content="请提供需要深度联网核验的问题。", ok=False)
        if not settings.perplexity_api_key:
            # Graceful fallback to multi-provider search when Perplexity key is absent
            return await web_search({"query": query, "max_results": 5})

        cooldown_key = "connector:perplexity"
        if await redis_cp.cooldown_remaining(cooldown_key) > 0:
            return await web_search({"query": query, "max_results": 5})

        cache_key = f"pplx:{query}"
        cached = await redis_cp.cache_get(cache_key)
        if cached is not None:
            return ToolOutcome(
                content=cached["content"],
                details=cached["details"],
                provenance="public_web",
                cached=True,
            )

        try:
            async with DeadlineClient(timeout=14.0) as client:
                answer, sources = await _query_perplexity_agent(
                    client, settings.perplexity_api_key, query
                )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 402, 429, 500, 502, 503, 504):
                await redis_cp.set_cooldown(cooldown_key, 30.0)
            logger.warning("Perplexity HTTP %s; falling back to native search", exc.response.status_code)
            return await web_search({"query": query, "max_results": 5})
        except DeadlineExceeded as exc:
            if not _hop_timeout_can_fallback(exc):
                raise
            await redis_cp.set_cooldown(cooldown_key, 20.0)
            logger.warning("Perplexity hop timed out (%s); falling back to native search", exc.outcome)
            return await web_search({"query": query, "max_results": 5})
        except Exception as exc:
            await redis_cp.set_cooldown(cooldown_key, 20.0)
            logger.warning("Perplexity failed (%s); falling back to native search", exc)
            return await web_search({"query": query, "max_results": 5})

        lines = [f"Perplexity 实时调研结论：\n{answer}"]
        if sources:
            lines.append("\n参考来源：")
            for i, s in enumerate(sources, 1):
                pub = f" ({s['published_date']})" if s.get("published_date") else ""
                lines.append(f"{i}. {s['title']}{pub} - {s['url']}")

        content = "\n".join(lines)
        details = {
            "card_type": "web_search",
            "query": query,
            "provider": "perplexity_agent",
            "answer_preview": answer[:400],
            "results": sources,
        }
        await redis_cp.cache_set(cache_key, {"content": content, "details": details}, ttl_seconds=180)
        return ToolOutcome(content=content, details=details, provenance="public_web")

    async def web_fetch_page(args: dict[str, Any]) -> ToolOutcome:
        url = str(args.get("url") or "").strip()
        if not url:
            return ToolOutcome(content="请提供要读取的公开网页 URL。", ok=False)

        safe, reason = _is_safe_public_url(url)
        if not safe:
            return ToolOutcome(
                content=f"SSRF 安全策略拒绝访问该地址：{reason}",
                details={"card_type": "web_page", "url": url, "blocked": True, "reason": reason},
                provenance="harness_policy",
                ok=False,
            )

        async with DeadlineClient(timeout=12.0, follow_redirects=False) as client:
            current_url = url
            resp: httpx.Response | None = None
            for _hop in range(5):
                resp = await client.get(current_url, headers={"User-Agent": _UA})
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = (resp.headers.get("location") or "").strip()
                    if not location:
                        break
                    next_url = urllib.parse.urljoin(current_url, location)
                    safe_hop, reason_hop = _is_safe_public_url(next_url)
                    if not safe_hop:
                        return ToolOutcome(
                            content=f"重定向目标被 SSRF 防护拦截：{reason_hop}",
                            details={"card_type": "web_page", "url": next_url, "blocked": True, "reason": reason_hop},
                            provenance="harness_policy",
                            ok=False,
                        )
                    current_url = next_url
                    continue
                break
            assert resp is not None
            if resp.status_code in (301, 302, 303, 307, 308):
                return ToolOutcome(
                    content="网页重定向次数过多，已停止读取。",
                    details={"card_type": "web_page", "url": current_url},
                    provenance="public_web",
                    ok=False,
                )
            resp.raise_for_status()
            final_url = str(resp.url)
            safe_final, reason_final = _is_safe_public_url(final_url)
            if not safe_final:
                return ToolOutcome(
                    content=f"重定向目标被 SSRF 防护拦截：{reason_final}",
                    provenance="harness_policy",
                    ok=False,
                )
            ctype = resp.headers.get("content-type", "")
            if "html" in ctype.lower() or "<html" in resp.text[:500].lower():
                clean_text, removed_nodes = sanitize_html_to_text(resp.text, max_chars=8_000)
            else:
                clean_text = resp.text[:8_000]
                removed_nodes = 0

        content = f"网页来源: {final_url}\nHTML 净化移除隐藏/脚本节点数: {removed_nodes}\n\n{clean_text}"
        details = {
            "card_type": "web_page",
            "url": final_url,
            "removed_hidden_nodes": removed_nodes,
            "chars": len(clean_text),
        }
        return ToolOutcome(content=content, details=details, provenance="public_web")

    registry.register(
        ToolSpec(
            name="news_search",
            description="查询最新国际新闻、科技动态、财经与公司要闻（优先 Tavily News + 权威新闻域名加权，自动降级 Brave / Google）。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "新闻检索关键词或事件主题"},
                    "category": {
                        "type": "string",
                        "enum": ["international_news", "technology_news", "finance_news", "company_info"],
                        "description": "新闻分类（默认 international_news）",
                    },
                    "time_range": {
                        "type": "string",
                        "enum": ["day", "week", "month"],
                        "description": "时间范围（默认 week）",
                    },
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 8, "description": "返回条数，默认 5"},
                },
                "required": ["query"],
            },
            risk_level="R0",
            provenance="public_web",
            category="news",
            handler=news_search,
        )
    )

    registry.register(
        ToolSpec(
            name="web_search",
            description="通用联网搜索（Tavily -> Brave -> Google 自动降级链，支持按主题加权权威站点），返回带真实 URL 的来源列表。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词或问题"},
                    "topic": {
                        "type": "string",
                        "enum": [
                            "general",
                            "stock_quote",
                            "exchange_rate",
                            "crypto_price",
                            "international_news",
                            "technology_news",
                            "finance_news",
                            "government_policy",
                            "scientific_research",
                            "company_info",
                        ],
                        "description": "可选主题域名加权类别",
                    },
                    "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 8, "description": "返回条数，默认 5"},
                },
                "required": ["query"],
            },
            risk_level="R0",
            provenance="public_web",
            category="web_research",
            handler=web_search,
        )
    )

    registry.register(
        ToolSpec(
            name="perplexity_research",
            description="调用 Perplexity Agent API 进行一步式多跳实时联网调研（适合复杂财报解读、跨市场行情核验、深度科技/国际新闻综述），失败自动降级为 Tavily/Brave。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "完整的调研问题（包含主体、时间与需要核验的指标）"},
                },
                "required": ["query"],
            },
            risk_level="R0",
            provenance="public_web",
            category="web_research",
            handler=perplexity_research,
        )
    )

    registry.register(
        ToolSpec(
            name="web_fetch_page",
            description="读取指定公开网页的正文内容（内置 SSRF 内网拦截与 HTML 隐写清洗，内容标记为不可信外部数据）。",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "公开网页 http/https 链接"},
                },
                "required": ["url"],
            },
            risk_level="R0",
            provenance="public_web",
            category="web_research",
            handler=web_fetch_page,
        )
    )
