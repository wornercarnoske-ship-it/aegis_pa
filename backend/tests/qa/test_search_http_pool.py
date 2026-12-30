"""搜索只复用连接，不能复用用户身份、查询或结果；总预算仍覆盖完整响应体。"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from aegis_pa.qa.capabilities.websearch import http_client
from aegis_pa.qa.capabilities.websearch.native.tavily import service as tavily
from aegis_pa.qa.service.model_gateway import request_budget, ModelServiceError


def test_provider_reuses_connections_without_leaking_cookies_or_query(monkeypatch):
    async def run():
        created = []
        queries = []
        real_client = httpx.AsyncClient
        def handler(request):
            assert 'cookie' not in request.headers
            queries.append(json.loads(request.content)['query'])
            return httpx.Response(200, headers={'set-cookie': 'tracking=first-user'},
                                  json={'answer': '对应答案', 'results': []})
        def factory(**kwargs):
            client = real_client(transport=httpx.MockTransport(handler), **kwargs)
            created.append(client)
            return client
        monkeypatch.setattr(http_client, '_clients', {})
        monkeypatch.setattr(http_client.httpx, 'AsyncClient', factory)
        monkeypatch.setattr(tavily.settings, 'TAVILY_API_KEY', 'fixture-key')
        monkeypatch.setattr(tavily.settings, 'TAVILY_INCLUDE_ANSWER', 'basic')
        first = await tavily.search('用户甲的完整问题')
        second = await tavily.search('用户乙的完整问题')
        assert first == second == {'answer': '对应答案', 'results': []}
        assert queries == ['用户甲的完整问题', '用户乙的完整问题']
        assert len(created) == 1
        await http_client.close_clients()
        assert created[0].is_closed
    asyncio.run(run())


def test_exhausted_budget_never_starts_provider(monkeypatch):
    async def run():
        monkeypatch.setattr(http_client, '_clients', {})
        with request_budget(0):
            with pytest.raises(ModelServiceError):
                await http_client.request_json('test', 'GET', 'http://mock', timeout=10)
        assert not http_client._clients
    asyncio.run(run())


def test_provider_call_cannot_run_past_remaining_request(monkeypatch, caplog):
    caplog.set_level('INFO', logger='aegis_pa.qa.websearch')
    async def run():
        cancelled = []
        async def handler(request):
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.append(True)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(http_client, '_clients', {'test': client})
            with request_budget(25):
                with pytest.raises(TimeoutError):
                    await http_client.request_json('test', 'GET', 'http://mock', timeout=10)
        assert cancelled == [True]
    asyncio.run(run())
    assert '搜索HTTP耗时' in caplog.text
    assert 'error=TimeoutError' in caplog.text


@pytest.mark.parametrize('new_connection', [True, False])
def test_http_stage_timings_preserve_payload_without_logging_secrets(monkeypatch, caplog, new_connection):
    caplog.set_level('INFO', logger='aegis_pa.qa.websearch')
    payload = {'response_time': '0.7', 'results': [{'content': 'private-result'}]}
    ticks = iter([0, 1, 1.2, 2, 2.3, 3, 3.8, 4, 4.1, 5] if new_connection else [0, 3, 3.8, 4, 4.1, 5])
    monkeypatch.setattr(http_client.time, 'perf_counter', lambda: next(ticks))

    async def request(method, url, **kwargs):
        assert kwargs['json'] == {'api_key': 'private-key'}
        callback = kwargs['extensions']['trace']
        phases = ['connection.connect_tcp', 'connection.start_tls'] if new_connection else []
        phases += ['http11.receive_response_headers', 'http11.receive_response_body']
        for phase in phases:
            await callback(phase + '.started', {'secret': 'private-info'})
            await callback(phase + '.complete', {})
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr(http_client, 'get_client', lambda _: SimpleNamespace(request=request))
    result = asyncio.run(http_client.request_json('tavily', 'POST', 'https://mock/?token=private-token', timeout=20, json={'api_key': 'private-key'}))
    assert result == payload
    message = next(r.getMessage() for r in caplog.records if '搜索HTTP耗时' in r.getMessage())
    assert f'status=200 | new_connection={new_connection} | total_ms=5000.0' in message
    assert ('tcp_ms=200.0 | tls_ms=300.0' if new_connection else 'tcp_ms=0.0 | tls_ms=0.0') in message
    assert 'wait_headers_ms=800.0 | read_body_ms=100.0 | provider_response_time_s=0.7 | error=None' in message
    assert 'private-' not in message
