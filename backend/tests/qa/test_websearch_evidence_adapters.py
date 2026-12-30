import asyncio
import time

import pytest

from aegis_pa.qa.capabilities.websearch.native import service
from aegis_pa.qa.capabilities.websearch.native.tavily import service as tavily


@pytest.mark.parametrize("news", [False, True])
def test_A01_A02_A04_tavily_evidence_payload(monkeypatch, news):
    monkeypatch.setattr(tavily.settings, "TAVILY_API_KEY", "test-placeholder")
    calls = []
    async def request_json(*args, **kwargs):
        calls.append((args, kwargs))
        return {"answer": "99 hours", "results": [{"url": "https://specs.example/x", "content": "2 hours", "score": .2}]}
    monkeypatch.setattr(tavily, "request_json", request_json)
    period = {"start_date": "2020-01-02", "end_date": "2020-01-04"}
    result = asyncio.run(tavily.search("Aero X", news=news, include_domains=["ignored.example"],
                                       search_period=period, evidence_mode=True, timeout=2.0))
    body = calls[0][1]["json"]
    assert len(calls) == 1
    assert body == {"api_key": "test-placeholder", "query": "Aero X", "max_results": 5,
                    "search_depth": "basic", "include_answer": False,
                    "topic": "news" if news else "general", "chunks_per_source": 3,
                    "include_raw_content": False, "include_published_date": True, "auto_parameters": False,
                    "start_date": "2020-01-02", "end_date": "2020-01-05"}
    assert calls[0][1]["timeout"] <= 2 and result["answer"] is None
    assert result["results"][0]["score"] == .2


def test_A11_extract_batch_matches_urls_and_drops_failed_or_empty(monkeypatch):
    monkeypatch.setattr(tavily.settings, "TAVILY_API_KEY", "test-placeholder")
    urls = [f"https://specs.example/{i}" for i in range(3)]
    calls = []
    async def request_json(*args, **kwargs):
        calls.append((args, kwargs))
        return {"results": [{"url": urls[2], "raw_content": "third"}, {"url": urls[0], "raw_content": "first"},
                            {"url": urls[1], "raw_content": "failed"}, {"url": "https://outside.example", "raw_content": "ignore"}],
                "failed_results": [{"url": urls[1], "error": "test failure"}]}
    monkeypatch.setattr(tavily, "request_json", request_json)
    result = asyncio.run(tavily.extract(urls, "Aero X display endurance", timeout=2.8))
    assert len(calls) == 1
    body = calls[0][1]["json"]
    assert body["query"] == "Aero X display endurance" and body["urls"] == urls
    assert body["extract_depth"] == "advanced" and body["format"] == "markdown"
    assert body["chunks_per_source"] == 3 and body["include_images"] is False and 1 <= body["timeout"] <= 60
    assert {r["url"]: r["snippet"] for r in result["results"]} == {urls[0]: "first", urls[2]: "third"}
    assert result["failed_count"] == 1


def test_C07_provider_fallback_uses_one_absolute_cap(monkeypatch):
    monkeypatch.setattr(service.settings, "WEBSEARCH_PROVIDERS", "tavily,brave,google")
    calls = []
    async def failure(*args, **kwargs):
        calls.append(kwargs["timeout"])
        raise RuntimeError("fake failure")
    async def success(*args, **kwargs):
        calls.append(kwargs["timeout"])
        return {"results": []}
    for name in ("tavily", "brave"):
        monkeypatch.setitem(service.PROVIDERS, name, failure)
    monkeypatch.setitem(service.PROVIDERS, "google", success)
    deadline = time.monotonic() + 2
    result = asyncio.run(service.web_search("q", evidence_mode=True, deadline=deadline))
    assert len(calls) == 3 and 0 < calls[2] <= calls[1] <= calls[0] <= 2
    assert result["source"] == "google"


def test_C12_external_exception_body_not_logged_or_returned(monkeypatch, caplog):
    sentinel = "NOT_A_REAL_KEY_123456"
    async def fail(*args, **kwargs):
        raise RuntimeError(f"https://upstream.example/?api_key={sentinel}")
    monkeypatch.setitem(service.PROVIDERS, "tavily", fail)
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(service.web_search("q", provider="tavily", evidence_mode=True))
    assert sentinel not in caplog.text and sentinel not in str(caught.value)


def test_C10_two_search_rounds_maximum_six_provider_attempts(monkeypatch):
    monkeypatch.setattr(service.settings,'WEBSEARCH_PROVIDERS','tavily,brave,google')
    calls=[]
    def provider(name):
        async def search(*args,**kwargs):
            calls.append(name)
            if name=='tavily':
                raise RuntimeError('fake outage')
            return {'results':[] if name=='brave' else [{'url':'https://specs.example/x','snippet':'Aero X display: 2 hours.'}]}
        return search
    for name in ('tavily','brave','google'):
        monkeypatch.setitem(service.PROVIDERS,name,provider(name))
    async def run():
        return [await service.web_search(query,evidence_mode=True,deadline=time.monotonic()+2)
                for query in ('initial','missing display')]
    results=asyncio.run(run())
    assert calls==['tavily','brave','google']*2 and all(r['source']=='google' for r in results)


def test_C11_legal_empty_is_distinct_from_all_errors(monkeypatch):
    monkeypatch.setattr(service.settings,'WEBSEARCH_PROVIDERS','tavily,brave')
    async def fail(*args,**kwargs):
        raise RuntimeError('fake outage')
    async def empty(*args,**kwargs):
        return {'results':[]}
    monkeypatch.setitem(service.PROVIDERS,'tavily',fail)
    monkeypatch.setitem(service.PROVIDERS,'brave',empty)
    assert asyncio.run(service.web_search('q',evidence_mode=True))['results']==[]
    monkeypatch.setitem(service.PROVIDERS,'brave',fail)
    with pytest.raises(RuntimeError,match='所有搜索源'):
        asyncio.run(service.web_search('q',evidence_mode=True))


def test_C07_supplement_cap_includes_slow_response_body(monkeypatch):
    import httpx
    from aegis_pa.qa.capabilities.websearch import http_client
    from aegis_pa.qa.service.model_gateway import request_budget,remaining_budget_ms
    cancelled=[]
    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"results":'
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.append(True)
    async def run():
        def handler(request):
            return httpx.Response(200,stream=SlowBody())
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(http_client,'get_client',lambda provider:client)
            with request_budget(1000):
                with pytest.raises(TimeoutError):
                    await http_client.request_json('tavily','POST','https://api.tavily.com/extract',timeout=.02,json={})
                assert remaining_budget_ms()>100
    asyncio.run(run())
    assert cancelled==[True]
