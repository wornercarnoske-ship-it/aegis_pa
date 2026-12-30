"""Brave Search API。"""


from aegis_pa.qa.config import settings
from ...http_client import request_json
from aegis_pa.qa.language import normalize_language

ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
_SEARCH_LANGS = frozenset(
    "ar eu bn bg ca zh-hans zh-hant hr cs da nl en en-gb et fi fr gl de gu "
    "he hi hu is it jp kn ko lv lt ms ml mr nb pl pt-br pt-pt pa ro ru sr "
    "sk sl es sv ta te th tr uk vi".split()
)
_LOCALE_MAP = {
    "zh-CN": "zh-hans",
    "zh-SG": "zh-hans",
    "zh-TW": "zh-hant",
    "zh-HK": "zh-hant",
    "zh-MO": "zh-hant",
    "en-GB": "en-gb",
    "ja-JP": "jp",
    "pt-BR": "pt-br",
    "pt-PT": "pt-pt",
}


def _search_language(language: str) -> str:
    language = normalize_language(language)
    code = _LOCALE_MAP.get(language, language.split("-", 1)[0])
    if code not in _SEARCH_LANGS:
        raise ValueError(f"Brave 不支持搜索语种 {language}")
    return code


# 向 Brave 查询指定语种和时间范围的网页，并提取标题与正文摘录。
async def search(
    query: str,
    num: int = 5,
    language: str = "zh-CN",
    search_period: dict | None = None,
    timeout: float | None = None,
) -> dict:
    if not settings.BRAVE_API_KEY:
        raise RuntimeError("缺少 BRAVE_API_KEY")

    headers = {
        "X-Subscription-Token": settings.BRAVE_API_KEY,
        "Accept": "application/json",
    }
    params = {
        "q": query,
        "count": max(1, min(num, 20)),
        "country": settings.BRAVE_COUNTRY,
        "search_lang": _search_language(language),
        # 让 Brave 多返回几段正文摘录，比单条 description 信息量大
        "extra_snippets": 1,
    }
    if search_period and "start_date" in search_period:
        params["freshness"] = f'{search_period["start_date"]}to{search_period["end_date"]}'
    payload = await request_json(
        "brave", "GET", ENDPOINT, timeout=min(settings.BRAVE_TIMEOUT, timeout) if timeout is not None else settings.BRAVE_TIMEOUT, headers=headers, params=params
    )

    results = []
    for item in payload.get("web", {}).get("results", []):
        # 有正文摘录就拼起来用，没有就退回一句话描述
        extra = item.get("extra_snippets") or []
        snippet = " ".join(extra[:5]) if extra else item.get("description", "")
        results.append(
            {
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "snippet": snippet,
                "source": (item.get("profile") or {}).get("long_name"),
                "published_date": item.get("page_age"),
            }
        )
    return {"answer": None, "results": results}
