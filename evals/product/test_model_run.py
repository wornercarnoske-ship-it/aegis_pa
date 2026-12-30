"""Negative controls for evidence accounting and Gmail isolation. No live endpoints."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from aegis_pa.llm.router import LLMResponse, LLMRouter

from evals.product.__main__ import report
from evals.product.gmail_live import LIST_URL, ReadOnly
from evals.product.model_run import Meter, concurrency_limits


@pytest.mark.parametrize(
    "jobs,cap,expected",
    [(1, 6, (1, 3)), (2, 2, (2, 2)), (4, 6, (4, 4)), (6, 1, (1, 1))],
)
def test_single_case_may_still_run_parallel_readers_within_capacity(jobs, cap, expected):
    assert concurrency_limits(jobs, cap) == expected


@pytest.mark.asyncio
async def test_meter_requires_same_call_http_and_nonempty_response():
    meter = Meter()
    router = object.__new__(LLMRouter)
    transport = httpx.MockTransport(lambda req: httpx.Response(int(req.url.path[1:])))
    async with httpx.AsyncClient(transport=transport) as client:
        router._client = client

        async def stream(*, code=200, text="响应", finish="stop"):
            if code:
                r = await client.post(f"https://test.invalid/{code}")
                r.raise_for_status()
            await asyncio.sleep(0)
            return LLMResponse(content=text, finish_reason=finish)

        router.stream_chat = stream
        meter.watch(router)
        await asyncio.gather(
            router.stream_chat(),
            router.stream_chat(code=None),
            router.stream_chat(text=" "),
            router.stream_chat(finish="cancelled"),
        )
        with pytest.raises(httpx.HTTPStatusError):
            await router.stream_chat(code=500)
        with meter.supplement():
            await router.stream_chat()
        assert meter.product_calls == meter.supplement_calls == 1
        assert meter.http_ok == 4
        assert meter.http_errors == {500: 1}
        assert meter.metrics()["model_errors"] == 1
        assert len(meter.metrics()["post_headers_ms"]) == 5
        assert len(meter.metrics()["call_ms"]) == 6
        assert all(ms >= 0 for ms in meter.post_headers_ms + meter.call_ms)


def test_no_model_receipt_cannot_pass(tmp_path):
    group = {"assistant": [{"id": "A01", "turns": ["用户请求"]}]}
    result = {"passed": True, "product_calls": 0, "supplement_calls": 0, "http_ok": 1}
    with pytest.raises(ValueError, match="Missing model receipt"):
        report(tmp_path, group, {"A01": result}, live=True)
    result.update(product_calls=1, http_ok=0)
    with pytest.raises(ValueError, match="Missing model receipt"):
        report(tmp_path, group, {"A01": result}, live=True)


@pytest.mark.asyncio
async def test_gmail_scope_rejects_other_folders_writes_foreign_ids_and_content():
    class FakeGoogle:
        def __init__(self):
            self.calls = []

        async def get_status(self):
            return SimpleNamespace(
                connected=True, capabilities={"gmail_read": True, "gmail_write": True}
            )

        async def request_google_api(self, method, url, *, params):
            self.calls.append((method, url, params))
            return httpx.Response(
                200, json={"messages": [{"id": "local"}]}, request=httpx.Request(method, url)
            )

    google = FakeGoogle()
    proxy = ReadOnly(google)
    assert (await proxy.get_status()).capabilities == {"gmail_read": True}
    proxy.expected = "in:inbox"
    await proxy.request_google_api("GET", LIST_URL, params={"q": "in:inbox", "maxResults": 200})
    await proxy.request_google_api(
        "GET", LIST_URL + "/local", params={"format": "metadata", "metadataHeaders": ["Subject"]}
    )
    for verb, suffix, params in [
        ("POST", "/send", {}),
        ("DELETE", "/local", {}),
        ("GET", "", {"q": "in:sent"}),
        ("GET", "/another", {"format": "metadata"}),
        ("GET", "/local", {"format": "full"}),
    ]:
        with pytest.raises(PermissionError):
            await proxy.request_google_api(verb, LIST_URL + suffix, params=params)
    assert google.calls == [
        (
            "GET",
            LIST_URL,
            {"q": "in:inbox", "fields": "messages/id,nextPageToken", "maxResults": 1},
        ),
        ("GET", LIST_URL + "/local", {"fields": "id", "format": "metadata"}),
    ]
