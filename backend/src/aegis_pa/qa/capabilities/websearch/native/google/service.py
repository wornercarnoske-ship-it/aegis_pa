"""Google Custom Search（可编程搜索引擎）。"""


from aegis_pa.qa.config import settings
from ...http_client import request_json

ENDPOINT = "https://www.googleapis.com/customsearch/v1"


# 向 Google 查询网页，带上用户要求的时间范围并提取搜索结果。
async def search(
    query: str,
    num: int = 5,
    language: str = "zh-CN",
    search_period: dict | None = None,
    timeout: float | None = None,
) -> dict:
    if not settings.GOOGLE_API_KEY or not settings.GOOGLE_CX:
        raise RuntimeError("缺少 GOOGLE_API_KEY / GOOGLE_CX")

    # Google 单次最多返回 10 条
    params = {
        "key": settings.GOOGLE_API_KEY,
        "cx": settings.GOOGLE_CX,
        "q": query,
        "num": max(1, min(num, 10)),
    }
    if search_period and "start_date" in search_period:
        params.pop("dateRestrict", None)
        params["sort"] = "date:r:" + search_period["start_date"].replace("-", "") + ":" + search_period["end_date"].replace("-", "")
    payload = await request_json(
        "google", "GET", ENDPOINT, timeout=min(settings.GOOGLE_TIMEOUT, timeout) if timeout is not None else settings.GOOGLE_TIMEOUT, params=params
    )

    return {
        "answer": None,
        "results": [
            {
                "title": item.get("title", ""),
                "url": item.get("link", ""),
                "snippet": item.get("snippet", ""),
                "source": item.get("displayLink"),
                "published_date": None,
            }
            for item in payload.get("items", [])
        ],
    }
