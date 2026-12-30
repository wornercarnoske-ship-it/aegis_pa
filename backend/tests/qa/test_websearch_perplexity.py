"""网页回答方式：按 websearch.answerers 顺序尝试，Perplexity 失败切换到 native；Perplexity 请求与答案清理。"""
import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.base import CapabilityRequest, CapabilityResponse, Handoff
from aegis_pa.qa.capabilities.websearch import answerer as answerer_module
from aegis_pa.qa.capabilities.websearch.answerer import AnswerOutcome, build_answerers
from aegis_pa.qa.capabilities.websearch.capability import WebSearchCapability
from aegis_pa.qa.capabilities.websearch.native.answerer import NativeAnswerer
from aegis_pa.qa.capabilities.websearch.perplexity import answerer as pplx
from aegis_pa.qa.capabilities.websearch.perplexity import cooldown as cooldown_module
from aegis_pa.qa.service import stream_events
from aegis_pa.qa.service.model_gateway import ModelServiceError

NATIVE_RESPONSE = CapabilityResponse(response_mode="summary", out_language="zh-CN", route="websearch",
                                     source="tavily", answer="native 的答案", data=None)


def _request(**overrides):
    values = dict(question="英伟达股票最新成交价是多少？", history=[], processing_language="zh-CN",
                  response_mode="summary", provider=None, websearch_need_url=False,
                  now=datetime(2026, 10, 28, 3, 0, tzinfo=timezone.utc), user_id=None, longitude=None,
                  latitude=None, timezone=None, model_context=None, rid="t1")
    values.update(overrides)
    return CapabilityRequest(**values)


def _payload(text="英伟达最新报价约 **217.59美元**[1]，详见 https://finance.yahoo.com/quote/NVDA 。", status="completed"):
    return {"status": status, "usage": {"cost": {"total_cost": 0.00133}}, "output": [
        {"type": "search_results", "results": [
            {"title": "NVDA", "url": "https://finance.yahoo.com/quote/NVDA/", "snippet": "217.94", "date": "2026-10-27"},
            {"title": "NVDA", "url": "https://finance.yahoo.com/quote/NVDA/", "snippet": "重复", "date": None}]},
        {"type": "message", "content": [{"type": "output_text", "text": text}]},
    ]}


@pytest.fixture
def perplexity_first(monkeypatch):
    """打开 Perplexity，并把 native 换成替身：只记调用次数，返回固定答案。"""
    monkeypatch.setattr(settings, "WEBSEARCH_ANSWERERS", "perplexity,native")
    monkeypatch.setattr(settings, "PERPLEXITY_API_KEY", "test-key")
    # 冷却状态在 Redis：每个用例换一个空的内存替身，从“没在冷却”开始，不连真实 Redis。
    calls_redis = _FakeRedis()
    monkeypatch.setattr(cooldown_module, "get_redis", lambda: calls_redis)
    calls = {"perplexity": [], "native": 0}

    async def fake_native(self, capability, request, history_review=None):
        calls["native"] += 1
        return AnswerOutcome(response=NATIVE_RESPONSE)
    monkeypatch.setattr(NativeAnswerer, "answer", fake_native)

    def respond_with(result):
        async def fake_request_json(provider, method, url, *, timeout, **kwargs):
            calls["perplexity"].append({"timeout": timeout, **kwargs})
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(pplx, "request_json", fake_request_json)
    calls["respond_with"] = respond_with
    return calls


class _FakeRedis:
    """只实现冷却用到的几个命令；过期时间按 cooldown_module.time.time 计算，用例可以拨时钟。"""

    def __init__(self):
        self.data, self.expire_at = {}, {}

    def _alive(self, key):
        if key in self.expire_at and cooldown_module.time.time() >= self.expire_at[key]:
            self.data.pop(key, None)
            self.expire_at.pop(key, None)
        return key in self.data

    async def get(self, key):
        return str(self.data[key]) if self._alive(key) else None

    async def delete(self, key):
        self.data.pop(key, None)
        self.expire_at.pop(key, None)

    def pipeline(self, transaction=True):
        return _FakePipeline(self)


class _FakePipeline:
    def __init__(self, redis):
        self.redis, self.ops = redis, []

    def set(self, key, value, ex=None):
        self.ops.append(("set", key, value, ex))

    def incr(self, key):
        self.ops.append(("incr", key))

    def expire(self, key, seconds):
        self.ops.append(("expire", key, seconds))

    def delete(self, key):
        self.ops.append(("delete", key))

    async def execute(self):
        results, r = [], self.redis
        for op in self.ops:
            if op[0] == "set":
                r.data[op[1]] = op[2]
                if op[3]:
                    r.expire_at[op[1]] = cooldown_module.time.time() + op[3]
                results.append(True)
            elif op[0] == "incr":
                r.data[op[1]] = int(r.data[op[1]]) + 1 if r._alive(op[1]) else 1
                results.append(r.data[op[1]])
            elif op[0] == "expire":
                r.expire_at[op[1]] = cooldown_module.time.time() + op[2]
                results.append(True)
            else:
                r.data.pop(op[1], None)
                r.expire_at.pop(op[1], None)
                results.append(1)
        return results


def _http_error(status, headers=None):
    request = httpx.Request("POST", pplx._URL)
    return httpx.HTTPStatusError("err", request=request,
                                 response=httpx.Response(status, request=request, headers=headers or {}))


# ---- 配置：启动时检查 ----

@pytest.mark.parametrize("value,key,message", [
    ("perplexity,gemini,native", "k", "不认识"),
    ("native,native", "k", "不能重复"),
    ("native,perplexity", "k", "native 结尾"),
    ("perplexity", "k", "native 结尾"),
    ("perplexity,native", "", "perplexity.api_key"),
])
def test_invalid_answerer_config_fails_fast(monkeypatch, value, key, message):
    monkeypatch.setattr(settings, "WEBSEARCH_ANSWERERS", value)
    monkeypatch.setattr(settings, "PERPLEXITY_API_KEY", key)
    with pytest.raises(ValueError, match=message):
        build_answerers()


def test_native_only_never_calls_perplexity(perplexity_first, monkeypatch):
    monkeypatch.setattr(settings, "WEBSEARCH_ANSWERERS", "native")
    perplexity_first["respond_with"](_payload())
    result = asyncio.run(WebSearchCapability().answer(_request()))
    assert result is NATIVE_RESPONSE
    assert perplexity_first["perplexity"] == [] and perplexity_first["native"] == 1


# ---- 切换：没拿到正常答案就换 native，且只调一次 Perplexity ----

@pytest.mark.parametrize("result", [
    _http_error(429), _http_error(500), _http_error(401), _http_error(402),
    TimeoutError(), httpx.ConnectError("down"),
    _payload(status="failed"), _payload(status="incomplete"), _payload(text="   "),
])
def test_failure_switches_to_native_once(perplexity_first, result):
    perplexity_first["respond_with"](result)
    response = asyncio.run(WebSearchCapability().answer(_request()))
    assert response is NATIVE_RESPONSE
    assert len(perplexity_first["perplexity"]) == 1 and perplexity_first["native"] == 1


def test_history_review_goes_straight_to_native(perplexity_first):
    perplexity_first["respond_with"](_payload())
    asyncio.run(WebSearchCapability().answer(_request(), history_review="复核结论"))
    assert perplexity_first["perplexity"] == [] and perplexity_first["native"] == 1


# ---- 成功：答案清理、出处、raw ----

def test_success_delivers_cleaned_answer_without_postprocess(perplexity_first):
    perplexity_first["respond_with"](_payload())
    response = asyncio.run(WebSearchCapability().answer(_request()))
    assert response.source == "perplexity" and response.route == "websearch"
    assert response.answer == "英伟达最新报价约 217.59美元，详见 。"
    assert response.data is None and perplexity_first["native"] == 0


def test_not_found_answer_is_delivered_without_switch(perplexity_first):
    perplexity_first["respond_with"](_payload(text="暂时没有找到可靠信息。"))
    response = asyncio.run(WebSearchCapability().answer(_request()))
    assert response.answer == "暂时没有找到可靠信息。" and perplexity_first["native"] == 0


def test_sources_only_when_requested(perplexity_first):
    perplexity_first["respond_with"](_payload())
    response = asyncio.run(WebSearchCapability().answer(_request(websearch_need_url=True)))
    assert response.data == [{"title": "NVDA", "url": "https://finance.yahoo.com/quote/NVDA/"}]


@pytest.mark.parametrize("need_url", [False, True])
def test_raw_matches_native_format(perplexity_first, need_url):
    # 与 native 的 raw 同一格式：title、snippet、source_id、source、published_date；只有要求出处时才带 url。
    perplexity_first["respond_with"](_payload())
    response = asyncio.run(WebSearchCapability().answer(_request(response_mode="raw", websearch_need_url=need_url)))
    assert response.response_mode == "raw" and response.answer is None
    expected = {"title": "NVDA", "snippet": "217.94", "source_id": "S1", "source": "finance.yahoo.com",
                "published_date": "2026-10-27"}
    if need_url:
        expected["url"] = "https://finance.yahoo.com/quote/NVDA/"
    assert response.data == [expected]
    assert "tools" not in perplexity_first["perplexity"][0]["json"]


def test_product_question_is_handed_off_without_calling_perplexity(perplexity_first):
    perplexity_first["respond_with"](_payload())
    response = asyncio.run(WebSearchCapability().answer(_request(question="Halliday 眼镜怎么充电？")))
    assert isinstance(response, Handoff) and response.intent == "halliday_knowledge"
    assert perplexity_first["perplexity"] == []


# ---- 请求内容 ----

@pytest.mark.parametrize("language,name,chars", [("ja-JP", "日语（Japanese）", "150"), ("de-DE", "德语（German）", "260")])
@pytest.mark.parametrize("truncate", [True, False])
def test_request_body(perplexity_first, monkeypatch, language, name, chars, truncate):
    # 提示词里的字数由程序按语言算好，不受截短开关影响。
    monkeypatch.setattr(settings, "ANSWER_TRUNCATE_ENABLED", truncate)
    perplexity_first["respond_with"](_payload())
    history = [{"question": "英伟达股价多少？", "answer": "约210美元。"}]
    asyncio.run(WebSearchCapability().answer(_request(
        question="那AMD呢？", history=history, context_dependency="follow_up",
        resolved_question="AMD股价多少？", processing_language=language, search_effort="low")))
    body = perplexity_first["perplexity"][0]["json"]
    assert body["effort"] == "low"
    assert body["language_preference"] == language[:2]
    assert body["input"] == [{"role": "user", "content": "AMD股价多少？"}]
    assert "英伟达" not in json.dumps(body, ensure_ascii=False)
    assert f"必须用{name}回答" in body["instructions"]
    assert f"尽量控制在{chars}个字符以内" in body["instructions"]
    assert "2026-10-28T03:00" in body["instructions"]
    # low 档要多搜几轮，最多等 perplexity.low_timeout_ms（默认 12 秒）
    assert perplexity_first["perplexity"][0]["timeout"] == 12.0


def test_missing_search_effort_defaults_to_fast(perplexity_first):
    perplexity_first["respond_with"](_payload())
    asyncio.run(WebSearchCapability().answer(_request()))
    assert perplexity_first["perplexity"][0]["json"]["effort"] == "fast"
    # fast 档最多等 perplexity.fast_timeout_ms（默认 8 秒）
    assert perplexity_first["perplexity"][0]["timeout"] == 8.0


# ---- 冷却：429 立刻冷却，连续 3 次超时 / 5xx / 网络不通才冷却，冷却结束自动恢复 ----

class _Clock:
    """替身时钟（Unix 秒）：用例里手动往前拨，不用真的等。"""
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(cooldown_module.time, "time", fake)
    return fake


def _ask():
    return asyncio.run(WebSearchCapability().answer(_request()))


@pytest.mark.parametrize("headers,seconds", [
    ({"Retry-After": "20"}, 20),     # 按 Perplexity 给的秒数
    ({}, 30),                        # 没给就用配置（默认 30）
    ({"Retry-After": "300"}, 60),    # 最长 60 秒
])
def test_429_cools_down_then_recovers(perplexity_first, clock, headers, seconds):
    perplexity_first["respond_with"](_http_error(429, headers))
    _ask()
    assert len(perplexity_first["perplexity"]) == 1
    # 冷却期内：不调 Perplexity，直接走 native。
    clock.now += seconds - 1
    assert _ask() is NATIVE_RESPONSE
    assert len(perplexity_first["perplexity"]) == 1
    # 冷却结束：重新试 Perplexity，成功就恢复。
    clock.now += 2
    perplexity_first["respond_with"](_payload())
    assert _ask().source == "perplexity"
    assert len(perplexity_first["perplexity"]) == 2


@pytest.mark.parametrize("error", [TimeoutError(), _http_error(503), httpx.ConnectError("down")])
def test_three_consecutive_unavailable_failures_cool_down(perplexity_first, clock, error):
    perplexity_first["respond_with"](error)
    for _ in range(3):
        _ask()
    assert len(perplexity_first["perplexity"]) == 3
    _ask()   # 第 4 个请求：冷却中，不再调用
    assert len(perplexity_first["perplexity"]) == 3
    clock.now += 31
    _ask()   # 30 秒后恢复尝试
    assert len(perplexity_first["perplexity"]) == 4


def test_success_resets_consecutive_failures(perplexity_first, clock):
    for result in (TimeoutError(), TimeoutError(), _payload(), TimeoutError(), TimeoutError()):
        perplexity_first["respond_with"](result)
        _ask()
    # 中间成功一次，计数清零：只连续失败 2 次，不冷却。
    perplexity_first["respond_with"](_payload())
    assert _ask().source == "perplexity"
    assert len(perplexity_first["perplexity"]) == 6


@pytest.mark.parametrize("error", [_http_error(401), _http_error(402), _payload(status="failed")])
def test_account_and_content_failures_do_not_cool_down(perplexity_first, clock, error):
    perplexity_first["respond_with"](error)
    for _ in range(4):
        _ask()
    assert len(perplexity_first["perplexity"]) == 4


def test_retry_after_http_date_is_supported():
    assert cooldown_module._retry_after_seconds("Wed, 21 Oct 2099 07:28:00 GMT") > 0
    assert cooldown_module._retry_after_seconds("not-a-date") is None
    assert cooldown_module._retry_after_seconds(None) is None


def test_redis_down_does_not_block_perplexity(perplexity_first, monkeypatch):
    # Redis 连不上：按“没在冷却”处理，照常调用 Perplexity，也不影响切换到 native。
    class Broken:
        async def get(self, key):
            raise ConnectionError("redis down")

        async def delete(self, key):
            raise ConnectionError("redis down")

        def pipeline(self, transaction=True):
            raise ConnectionError("redis down")
    monkeypatch.setattr(cooldown_module, "get_redis", lambda: Broken())
    perplexity_first["respond_with"](_http_error(429))
    assert _ask() is NATIVE_RESPONSE
    perplexity_first["respond_with"](_payload())
    assert _ask().source == "perplexity"
    assert len(perplexity_first["perplexity"]) == 2


# ---- 日志记录实际调用的工具 ----

def test_used_tools_are_logged(perplexity_first, caplog):
    payload = _payload()
    payload["usage"]["cost"]["tool_calls_cost_details"] = {"fetch_url": 0.0005, "search_web": 0.001}
    perplexity_first["respond_with"](payload)
    with caplog.at_level("INFO"):
        asyncio.run(WebSearchCapability().answer(_request()))
    assert "工具=fetch_url,search_web" in caplog.text


# ---- 流式接口下的 Perplexity：事件格式按官方文档（本地 key 无付费额度，2026-11-04 未能实测） ----

def _sse_event(kind, **fields):
    return f"event: {kind}\ndata: " + json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n\n"


def _stream_run(perplexity_first, monkeypatch, frames):
    """开流式通道调一次网页回答，返回 (回答结果或异常, 通道)。"""
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=frames.encode("utf-8"),
                                       headers={"content-type": "text/event-stream"})))
    monkeypatch.setattr(pplx, "get_client", lambda provider: client)

    async def run():
        channel = stream_events.open_channel()
        try:
            return await WebSearchCapability().answer(_request()), channel
        except Exception as exc:
            return exc, channel
        finally:
            await client.aclose()

    return asyncio.run(run())


def test_stream_pushes_cleaned_text_and_counts_tokens(perplexity_first, monkeypatch):
    completed = {**_payload("英伟达最新报价约 **217.59美元**。"), "usage": {"total_tokens": 1500}}
    frames = (_sse_event("response.output_text.delta", delta="英伟达最新报价约 **217")
              + _sse_event("response.output_text.delta", delta=".59美元**。")
              + _sse_event("response.completed", response=completed))
    response, channel = _stream_run(perplexity_first, monkeypatch, frames)
    assert response.source == "perplexity" and perplexity_first["native"] == 0
    events = [channel.queue.get_nowait() for _ in range(channel.queue.qsize())]
    assert events[0] == {"type": "status", "route": "websearch", "task": "news"}
    # 加粗只写了一半（「**217」）时，推出去的部分答案也不能带 **
    assert events[1]["text"] == "英伟达最新报价约 217"
    assert channel.external_tokens == 1500


def test_stream_failure_before_any_text_switches_to_native(perplexity_first, monkeypatch):
    response, channel = _stream_run(perplexity_first, monkeypatch, _sse_event("error", message="boom"))
    assert response is NATIVE_RESPONSE and perplexity_first["native"] == 1
    assert channel.external_tokens == 0


def test_stream_failure_after_partial_text_ends_with_error(perplexity_first, monkeypatch):
    # 决定 17：已推出半截答案就不能换 native 整段替换，直接按出错结束。
    frames = _sse_event("response.output_text.delta", delta="英伟达最新") + _sse_event("response.failed")
    result, _ = _stream_run(perplexity_first, monkeypatch, frames)
    assert isinstance(result, ModelServiceError) and result.code == "PERPLEXITY_STREAM_FAILED"
    assert perplexity_first["native"] == 0


def test_stream_without_completed_event_switches_to_native(perplexity_first, monkeypatch):
    # 一个字没推、连接就结束了（没有 response.completed）：照旧换 native。
    response, channel = _stream_run(perplexity_first, monkeypatch, "")
    assert response is NATIVE_RESPONSE
    events = [channel.queue.get_nowait() for _ in range(channel.queue.qsize())]
    assert [event for event in events if event["type"] == "status"] == [
        {"type": "status", "route": "websearch", "task": "news"},
    ]


def test_interrupted_history_skips_empty_answer():
    history = [{"question": "英伟达股价", "answer": "英伟达今天收于", "interrupted": True},
               {"question": "那苹果呢", "answer": "", "interrupted": True}]
    messages = pplx._messages(_request(question="特斯拉呢", history=history))
    assert messages == [{"role": "user", "content": "特斯拉呢"}]
