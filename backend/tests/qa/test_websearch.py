"""验证搜索结果压缩和 Tavily 短答案透传。"""

import asyncio
import json
from datetime import date, datetime, timedelta
from aegis_pa.qa.capabilities.websearch.native.search_time import resolve_search_time

import httpx
import pytest

from aegis_pa.qa.capabilities.websearch import PROVIDERS, web_search
from aegis_pa.qa.capabilities.websearch.native.brave import service as brave
from aegis_pa.qa.capabilities.websearch.native.google import service as google
from aegis_pa.qa.capabilities.websearch.native.tavily import service as tavily
from aegis_pa.qa.capabilities.websearch.native.brave.service import _search_language
from aegis_pa.qa.capabilities.websearch.native.service import settings as websearch_settings
from aegis_pa.qa.capabilities.websearch.native.result_filter import WebSearchValidation


RECENT_PERIOD = resolve_search_time({"type":"relative_days","day_offset":-2,"day_count":3}, datetime.now().astimezone())


@pytest.fixture(autouse=True)
def _isolated_search_connection_pool(monkeypatch):
    from aegis_pa.qa.capabilities.websearch import http_client
    monkeypatch.setattr(http_client, '_clients', {})
    yield
    asyncio.run(http_client.close_clients())


def test_公共入口限制单条和总字符数并保留答案(monkeypatch, caplog):
    caplog.set_level("INFO", logger="aegis_pa.qa.websearch")
    async def fake_search(query, num, language):
        assert language == "es-US"
        return {
            "answer": "短答案",
            "results": [
                {"title": "一", "url": "u1", "snippet": "abcdef"},
                {"title": "二", "url": "u2", "snippet": "ghijkl"},
            ],
        }

    monkeypatch.setitem(PROVIDERS, "fake", fake_search)
    monkeypatch.setattr(websearch_settings, "WEBSEARCH_SNIPPET_CHARS", 3)
    monkeypatch.setattr(websearch_settings, "WEBSEARCH_TOTAL_CHARS", 5)

    result = asyncio.run(web_search("问题", provider="fake", language="es-US"))

    assert result["answer"] == "短答案"
    assert result["results"] == [
        {"title": "一", "url": "u1", "snippet": "abc", "source_id":"S1", "source":"", "published_date":None},
        {"title": "二", "url": "u2", "snippet": "gh", "source_id":"S2", "source":"", "published_date":None},
    ]
    assert "abcdef" not in caplog.text and "短答案" not in caplog.text
    assert "原始候选" not in caplog.text and "最终搜索结果" not in caplog.text


@pytest.mark.parametrize(
    ("locale", "expected"),
    [
        ("zh-CN", "zh-hans"),
        ("zh-TW", "zh-hant"),
        ("ja-JP", "jp"),
        ("pt-BR", "pt-br"),
        ("pt-PT", "pt-pt"),
        ("es-US", "es"),
    ],
)
def test_Brave语种映射只生成供应商接受值(locale, expected):
    assert _search_language(locale) == expected


def test_Brave拒绝不支持的搜索语种():
    with pytest.raises(ValueError, match="Brave 不支持"):
        _search_language("id-ID")


def test_近三天搜索跳过空结果并保留新闻字段(monkeypatch):
    calls = []

    async def empty_search(query, num, language, search_period):
        calls.append(("empty", search_period))
        return {"answer": "旧概况", "results": []}

    async def hit_search(query, num, language, search_period):
        calls.append(("hit", search_period))
        return {
            "answer": "不应透传",
            "results": [
                {
                    "title": "新发布",
                    "url": "https://example.com/news",
                    "snippet": "具体新闻",
                    "published_date": "2026-08-17",
                    "score": 0.91,
                },
                {
                    "title": "第二条",
                    "url": "https://example.org/news",
                    "snippet": "第二条具体新闻",
                    "published_date": "2026-08-16",
                    "score": 0.8,
                },
                {
                    "title": "第三条",
                    "url": "https://example.net/news",
                    "snippet": "不再传给摘要器",
                    "published_date": "2026-08-15",
                    "score": 0.7,
                },
            ],
        }

    monkeypatch.setitem(PROVIDERS, "empty", empty_search)
    monkeypatch.setitem(PROVIDERS, "hit", hit_search)
    monkeypatch.setattr(websearch_settings, "WEBSEARCH_PROVIDERS", "empty,hit")
    monkeypatch.setattr(websearch_settings, "WEBSEARCH_RECENT_RESULT_LIMIT", 1)

    result = asyncio.run(web_search("最新发布", search_period=RECENT_PERIOD, news=True))

    assert calls == [("empty", RECENT_PERIOD), ("hit", RECENT_PERIOD)]
    assert result["answer"] is None
    assert result["source"] == "hit"
    assert result["results"][0]["source"] == "example.com"
    assert result["results"][0]["published_date"] == "2026-08-17"
    assert result["results"][0]["score"] == 0.91
    assert [item["title"] for item in result["results"]] == ["新发布"]


def test_实体过滤早于近期新闻截取(monkeypatch):
    async def fake_search(query, num, language, search_period):
        return {
            "answer": None,
            "results": [
                {"title": "Meta 一", "url": "u1", "snippet": "Meta"},
                {"title": "Meta 二", "url": "u2", "snippet": "Ray-Ban Meta"},
                {
                    "title": "Halliday 新发布",
                    "url": "u3",
                    "snippet": "Halliday AI glasses",
                },
            ],
        }

    validator = WebSearchValidation(["Halliday"])
    monkeypatch.setitem(PROVIDERS, "fake", fake_search)

    result = asyncio.run(
        web_search(
            "Halliday 最新新闻",
            provider="fake",
            search_period=RECENT_PERIOD, news=True,
            result_filter=validator.filter_results,
        )
    )

    assert [item["title"] for item in result["results"]] == ["Halliday 新发布"]


def test_Tavily近三天使用新闻主题和开始日期(monkeypatch):
    captured = {}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "answer": "旧概况",
                "results": [
                    {
                        "title": "新闻",
                        "url": "https://example.com/news",
                        "content": "正文",
                        "published_date": "2026-08-17",
                        "score": 0.91,
                    }
                ],
            },
        )

    monkeypatch.setattr(tavily.settings, "TAVILY_API_KEY", "test-key")
    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler)),
    )

    result = asyncio.run(tavily.search("OpenAI最新动态", search_period=RECENT_PERIOD, news=True))

    assert captured["topic"] == "news"
    assert captured["start_date"] == RECENT_PERIOD["start_date"]
    assert captured["include_answer"] is False
    assert result["answer"] is None
    assert result["results"][0]["published_date"] == "2026-08-17"
    assert result["results"][0]["score"] == 0.91


def test_Brave和Google近三天使用各自时间过滤(monkeypatch):
    captured = {}

    def brave_handler(request):
        captured["brave"] = dict(request.url.params)
        return httpx.Response(200, json={"web": {"results": []}})

    def google_handler(request):
        captured["google"] = dict(request.url.params)
        return httpx.Response(200, json={"items": []})

    monkeypatch.setattr(brave.settings, "BRAVE_API_KEY", "test-key")
    monkeypatch.setattr(google.settings, "GOOGLE_API_KEY", "test-key")
    monkeypatch.setattr(google.settings, "GOOGLE_CX", "test-cx")
    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(brave_handler)),
    )
    asyncio.run(brave.search("最新动态", search_period=RECENT_PERIOD))
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(google_handler)),
    )
    asyncio.run(google.search("最新动态", search_period=RECENT_PERIOD))

    start = date.fromisoformat(RECENT_PERIOD["start_date"])
    assert captured["brave"]["freshness"] == (
        f"{start.isoformat()}to{date.today().isoformat()}"
    )
    assert captured["google"]["sort"] == f'date:r:{start:%Y%m%d}:{date.today():%Y%m%d}'


@pytest.mark.parametrize("first_state", ["unmatched", "empty", "error"])
def test_P1保留候选且实际空结果和异常仍切换服务(monkeypatch, first_state):
    calls = []

    async def first(query, num, language):
        calls.append("first")
        if first_state == "error":
            raise RuntimeError("provider failed")
        return {"answer": "未经核验的短答案", "results": [] if first_state == "empty" else [
            {"title": "Other", "url": "https://example.com", "snippet": "abcdef"},
            {"title": "Other two", "url": "https://example.org", "snippet": "ghijkl"},
        ]}

    async def second(query, num, language):
        calls.append("second")
        return {"answer": "也不应透传", "results": [
            {"title": "Halliday", "url": "https://example.com", "snippet": "abcdef"},
        ]}

    monkeypatch.setitem(PROVIDERS, "first", first)
    monkeypatch.setitem(PROVIDERS, "second", second)
    monkeypatch.setattr(websearch_settings, "WEBSEARCH_PROVIDERS", "first,second")
    monkeypatch.setattr(websearch_settings, "WEBSEARCH_SNIPPET_CHARS", 3)
    monkeypatch.setattr(websearch_settings, "WEBSEARCH_TOTAL_CHARS", 5)
    validator = WebSearchValidation(["Halliday"])
    result = asyncio.run(web_search("Halliday", result_filter=validator.validate_results))
    assert calls == (["first"] if first_state == "unmatched" else ["first", "second"])
    assert result["source"] == calls[-1]
    assert result["answer"] is None
    assert [r["snippet"] for r in result["results"]] == (["abc", "gh"] if first_state == "unmatched" else ["abc"])
    assert all(set(r) == {"title", "url", "snippet", "source_id", "source", "published_date"} for r in result["results"])
    assert all("url" not in r for r in validator.prepare_results(result["results"]))


LATEST_PERIOD = resolve_search_time({"type": "latest"}, datetime.now().astimezone())


def _latest_stub(news_results, plain_results):
    """造一个假的 tavily：news=True 时返回新闻结果，否则返回普通结果。"""
    calls = []

    async def fake_tavily(query, num, language, **kwargs):
        calls.append(kwargs.get("news", False))
        if kwargs.get("news"):
            if isinstance(news_results, Exception):
                raise news_results
            return {"answer": "供应商短答案", "results": news_results}
        if isinstance(plain_results, Exception):
            raise plain_results
        return {"answer": "供应商短答案", "results": plain_results}

    return fake_tavily, calls


def test_问最新时同时搜news和普通并按url去重(monkeypatch):
    """news 结果排前面（带发布时间），重复 URL 只保留一条。"""
    news = [{"title": "新闻", "url": "https://a.com/x", "snippet": "n1", "published_date": "2026-09-20"}]
    # 普通结果里第一条和 news 重复（只差结尾斜杠），第二条是 news 搜不到的文档页
    plain = [{"title": "新闻重复", "url": "https://a.com/x/", "snippet": "p1"},
             {"title": "文档页", "url": "https://docs.com/models", "snippet": "p2"}]
    fake, calls = _latest_stub(news, plain)
    monkeypatch.setitem(PROVIDERS, "tavily", fake)

    hit = asyncio.run(web_search("q", provider="tavily", search_period=LATEST_PERIOD))

    assert sorted(calls) == [False, True], "应当同时发起 news 和普通两次搜索"
    urls = [r["url"] for r in hit["results"]]
    assert urls == ["https://a.com/x", "https://docs.com/models"], "重复URL应去掉，news排前面"
    assert hit["results"][0]["published_date"] == "2026-09-20"
    assert hit["answer"] is None, "合并后不得透传供应商短答案"


def test_问最新时单边失败仍返回另一边结果(monkeypatch):
    """news 挂了不能拖垮整个搜索，普通结果照常返回。"""
    plain = [{"title": "文档页", "url": "https://docs.com/models", "snippet": "p"}]
    fake, _ = _latest_stub(RuntimeError("news 超时"), plain)
    monkeypatch.setitem(PROVIDERS, "tavily", fake)

    hit = asyncio.run(web_search("q", provider="tavily", search_period=LATEST_PERIOD))

    assert [r["url"] for r in hit["results"]] == ["https://docs.com/models"]


def test_非最新类型不触发双搜索(monkeypatch):
    """unrestricted / 指定时间段仍然只搜一次，避免无谓翻倍调用。"""
    fake, calls = _latest_stub([], [{"title": "普通", "url": "https://a.com/1", "snippet": "s"}])
    monkeypatch.setitem(PROVIDERS, "tavily", fake)
    period = resolve_search_time({"type": "unrestricted"}, datetime.now().astimezone())

    asyncio.run(web_search("q", provider="tavily", search_period=period))

    assert calls == [False], "非 latest 只应搜一次普通搜索"


def test_问最新时合并结果按发布时间从新到旧排序():
    """链路 0226f1：4 月那篇“Opus 4.7 是最新”排在前面最容易带偏摘要模型。
    有日期的从新到旧，没日期的排最后并保持原顺序，同一 URL 只留一条。"""
    from aegis_pa.qa.capabilities.websearch.native.service import _merge_latest

    news = {"results": [
        {"url": "https://a.com/old", "published_date": "Tue, 01 Sep 2026 18:20:08 GMT"},
        {"url": "https://b.com/newest", "published_date": "Thu, 17 Sep 2026 20:00:00 GMT"},
    ]}
    plain = {"results": [
        {"url": "https://c.com/doc", "published_date": None},
        {"url": "https://d.com/iso", "published_date": "2026-09-06"},
        {"url": "https://e.com/bad", "published_date": "not a date"},
        {"url": "https://a.com/old/", "published_date": None},
    ]}

    merged = _merge_latest(news, plain)

    assert [item["url"] for item in merged["results"]] == [
        "https://b.com/newest", "https://d.com/iso", "https://a.com/old",
        "https://c.com/doc", "https://e.com/bad",
    ]
    assert merged["answer"] is None
