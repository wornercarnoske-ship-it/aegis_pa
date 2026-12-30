"""Tavily Search API。

直接打 HTTP 接口，不用官方 SDK——SDK 是同步的，还得额外丢线程池。
"""

from datetime import date, datetime, timedelta, timezone
import math


from aegis_pa.qa.config import settings
from ...http_client import request_json

ENDPOINT = "https://api.tavily.com/search"


# 向 Tavily 查询网页或新闻，并把返回内容整理为统一的搜索结果。
async def search(
    query: str,
    num: int = 5,
    language: str = "zh-CN",
    include_domains: list[str] | None = None,
    search_period: dict | None = None,
    news: bool = False,
    evidence_mode: bool = False,
    timeout: float | None = None,
) -> dict:
    if not settings.TAVILY_API_KEY:
        raise RuntimeError("缺少 TAVILY_API_KEY")

    body = {
        "api_key": settings.TAVILY_API_KEY,
        "query": query,
        "max_results": max(1, min(num, 20)),
        "search_depth": settings.TAVILY_SEARCH_DEPTH,
        "include_answer": settings.TAVILY_INCLUDE_ANSWER,
    }
    if evidence_mode:
        body.update(max_results=5, search_depth="basic",
                    topic="general", chunks_per_source=3, include_answer=False,
                    include_raw_content=False, include_published_date=True, auto_parameters=False)
    elif include_domains and settings.TAVILY_DOMAIN_BOOST_ENABLED:
        body.update(include_domains=include_domains, include_domains_mode="prefer")
    if search_period and "start_date" in search_period:
        # Tavily 按 UTC 日期判断，start_date 晚于 UTC 今天会直接返回 400（"start_date cannot be in the future"）。
        # 两种情况会碰到：用户问“未来五天/明天”时时间范围落在未来；本地已过零点而 UTC 还是前一天
        # （例：北京时间 10-22 00:30，UTC 仍是 10-21，按本地日期算出的 start_date=10-22 在 Tavily 看来是明天）。
        # 网页发布时间不可能在未来，所以起始日最晚取 UTC 今天；结束日保持原样（Tavily 接受未来的 end_date）。
        start_date = min(date.fromisoformat(search_period["start_date"]), datetime.now(timezone.utc).date())
        body.update(start_date=start_date.isoformat(),
                    end_date=(date.fromisoformat(search_period["end_date"]) + timedelta(days=1)).isoformat(),
                    include_answer=False)
    if news:
        body.update(topic="news", include_answer=False)
    payload = await request_json(
        "tavily", "POST", ENDPOINT, timeout=min(settings.TAVILY_TIMEOUT, timeout) if timeout is not None else settings.TAVILY_TIMEOUT, json=body
    )

    return {
        "answer": None if not body["include_answer"] else payload.get("answer") or None,
        "results": [
            {
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "snippet": item.get("content", ""),
                "published_date": item.get("published_date"),
                "score": item.get("score"),
            }
            for item in payload.get("results", [])
        ],
        **({"usage": payload["usage"]} if evidence_mode and "usage" in payload else {}),
    }


async def extract(urls: list[str], query: str, *, timeout: float) -> dict:
    """单批读已有候选；以 URL 对应结果，逐页失败不会覆盖原证据。"""
    from aegis_pa.intent import is_public_question
    from ..evidence import canonical_url, safe_extract_url

    if not is_public_question(query):
        raise ValueError("Private context cannot be sent to public search")

    if not settings.TAVILY_API_KEY:
        raise RuntimeError("缺少 TAVILY_API_KEY")
    if not 1 <= len(urls) <= 3 or any(not safe_extract_url(url) for url in urls):
        raise ValueError("不合法的读页目标")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("读页超时必须为正数")
    timeout = min(float(settings.TAVILY_TIMEOUT), timeout)
    payload = await request_json("tavily", "POST", "https://api.tavily.com/extract", timeout=timeout, json={
        "api_key": settings.TAVILY_API_KEY, "urls": urls, "query": query,
        "chunks_per_source": 3, "extract_depth": "advanced", "format": "markdown",
        "include_images": False, "timeout": max(1, min(60, math.floor(timeout))),
    })
    wanted = {canonical_url(url) for url in urls}
    failed = {canonical_url(str(row.get("url") or "")) for row in payload.get("failed_results", [])}
    results = []
    for item in payload.get("results", []):
        url = str(item.get("url") or "")
        text = item.get("raw_content")
        if canonical_url(url) in wanted and canonical_url(url) not in failed and isinstance(text, str) and text.strip():
            results.append({"url": url, "snippet": text})
    return {"results": results, "failed_count": len(failed), "usage": payload.get("usage")}
