"""Perplexity 用量记账：回复 Oasis 前同步加结算计数（同 Model 的 key）、去重、失败也留明细、写库失败转存待补列表，
问答原文只以密文入库。"""
import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.base import CapabilityRequest
from aegis_pa.qa.capabilities.websearch.capability import WebSearchCapability
from aegis_pa.qa.capabilities.websearch.perplexity import answerer as pplx
from aegis_pa.qa.capabilities.websearch.perplexity import cooldown as cooldown_module
from aegis_pa.qa.capabilities.websearch.perplexity import usage
from aegis_pa.qa.capabilities.websearch.perplexity.usage_crypto import current_keyring, decrypt
from aegis_pa.qa.service.model_gateway import ModelCallContext, request_timeout_error
from aegis_pa.qa.service import stream_events

RECIPE_CONTEXT = ModelCallContext(app_name="app", user_id="u1", session_id="s1", recipe_run_id="r1")
RECIPE_KEY = "halliday:sched:recipe_tokens:app:u1:s1:r1"
# 测试专用密钥（0..31 这 32 个字节的 Base64），不是任何环境的真实密钥。
TEST_KEY = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="


@pytest.fixture(autouse=True)
def data_encryption(monkeypatch):
    """默认打开 data_encryption（同 Model 的配置）；测“没开”的用例自己关掉。"""
    monkeypatch.setattr(settings, "DATA_ENCRYPTION_ENABLED", True)
    monkeypatch.setattr(settings, "DATA_ENCRYPTION_KEY", TEST_KEY)
    monkeypatch.setattr(settings, "DATA_ENCRYPTION_FALLBACK_KEYS", ())


def _open(row, column):
    """解出某一行某个密文列的原文。"""
    return decrypt(current_keyring(), row[column], call_id=row["call_id"], column=column)


def _request(context=RECIPE_CONTEXT, **overrides):
    values = dict(question="英伟达股价？", history=[], processing_language="zh-CN", response_mode="summary",
                  provider=None, websearch_need_url=False, now=datetime(2026, 11, 4, 3, 0, tzinfo=timezone.utc),
                  user_id="u1", longitude=None, latitude=None, timezone=None, model_context=context, rid="t1")
    values.update(overrides)
    return CapabilityRequest(**values)


def _payload(vendor_id="resp_1", text="英伟达约 200 美元。"):
    return {
        "id": vendor_id, "object": "response", "status": "completed", "model": "openai/gpt-6-luna",
        "effort": "fast@2026-09-29.0",
        "output": [{"type": "search_results", "queries": ["nvda"], "results": [
                       {"title": "NVDA", "url": "https://example.com/nvda", "snippet": "200", "date": None}]},
                   {"type": "message", "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 3000, "output_tokens": 200, "total_tokens": 3200,
                  "input_tokens_details": {"cache_read_input_tokens": 800},
                  "cost": {"currency": "USD", "input_cost": 0.0003, "output_cost": 0.0001,
                           "tool_calls_cost": 0.001, "tool_calls_cost_details": {"web_search": 0.001},
                           "total_cost": 0.0014},
                  "tool_calls_details": {"web_search": {"invocation": 1, "cost_usd": 0.001}}},
    }


class _FakeRedis:
    """只实现记账和冷却用到的命令；fail=True 时所有命令报连接错误。"""

    def __init__(self, fail=False):
        self.data, self.lists, self.ttl, self.fail = {}, {}, {}, fail

    def _check(self):
        if self.fail:
            raise ConnectionError("redis down")

    async def get(self, key):
        self._check()
        return self.data.get(key)

    async def set(self, key, value, nx=False, ex=None):
        self._check()
        if nx and key in self.data:
            return None
        self.data[key] = value
        self.ttl[key] = ex
        return True

    async def delete(self, key):
        self.data.pop(key, None)

    async def rpush(self, key, *values):
        self._check()
        self.lists.setdefault(key, []).extend(values)

    async def lpop(self, key, count):
        self._check()
        items, self.lists[key] = self.lists.get(key, [])[:count], self.lists.get(key, [])[count:]
        return items or None

    def pipeline(self, transaction=True):
        return _FakePipeline(self)


class _FakePipeline:
    def __init__(self, redis):
        self.redis, self.ops = redis, []

    def incrby(self, key, amount):
        self.ops.append(("incrby", key, amount))

    def expire(self, key, seconds):
        self.ops.append(("expire", key, seconds))

    async def execute(self):
        self.redis._check()
        for op, key, value in self.ops:
            if op == "incrby":
                self.redis.data[key] = int(self.redis.data.get(key, 0)) + value
            else:
                self.redis.ttl[key] = value


@pytest.fixture
def redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(usage, "get_redis", lambda: fake)
    monkeypatch.setattr(cooldown_module, "get_redis", lambda: fake)
    monkeypatch.setattr(settings, "WEBSEARCH_USAGE_ENABLED", True)
    return fake


@pytest.fixture
def queue(monkeypatch):
    q = asyncio.Queue(maxsize=10)
    monkeypatch.setattr(usage, "_queue", q)
    return q


def _record(**kwargs):
    defaults = dict(request=_request(), body={"effort": "fast", "input": []}, status="ok",
                    started=0.0, payload=_payload())
    defaults.update(kwargs)
    asyncio.run(usage.record_call(**defaults))


def test_recipe_tokens_counted_with_model_key_and_full_row_queued(redis, queue):
    _record()
    assert redis.data[RECIPE_KEY] == 3200
    assert redis.ttl[RECIPE_KEY] == 7 * 86400
    row = queue.get_nowait()
    assert row["oasis_billed_tokens"] == 3200
    assert row["perplexity_response_id"] == "resp_1"
    assert (row["user_id"], row["session_id"], row["recipe_run_id"], row["call_status"]) == ("u1", "s1", "r1", "ok")
    assert (row["qa_rid"], row["error_message"]) == ("t1", "")
    # 完整请求和返回加密后入库，解开就是原样，包括答案和搜索词；行里没有明文。
    assert _open(row, "response_ciphertext") == _payload()
    assert _open(row, "request_ciphertext") == {"effort": "fast", "input": []}
    assert "英伟达" not in json.dumps(row, ensure_ascii=False, default=str)
    # 用量（非个人数据）明文放 usage_json，SQL 里能直接查。
    assert row["usage_json"] == {"model": "openai/gpt-6-luna", "effort": "fast@2026-09-29.0", "status": "completed",
                                 "usage": _payload()["usage"]}
    # 行里只有表里的列。
    assert set(row) == set(usage._COLUMNS)


def test_log_summary_keeps_tokens_and_cost_without_raw_bodies():
    """表里不再单独存 tokens 和费用，兜底日志仍带上（日志不含原文，对账要用）。"""
    row = usage.build_row(request=_request(), body={"q": "问题"}, status="ok", latency_ms=1.0,
                          payload=_payload(), error=None)
    brief = json.loads(usage._summary(row))
    assert (brief["input_tokens"], brief["output_tokens"], brief["cost_usd"]) == (3000, 200, 0.0014)
    assert not {"usage_json", "request_ciphertext", "response_ciphertext"} & set(brief)


def test_same_perplexity_response_is_counted_once(redis, queue):
    _record()
    _record()
    assert redis.data[RECIPE_KEY] == 3200
    assert [queue.get_nowait()["oasis_billed_tokens"] for _ in range(2)] == [3200, 0]


def test_pre_request_key_when_no_recipe_run():
    context = ModelCallContext(user_id="u1", session_id="s1", pre_request_id="p1")
    assert usage._counter_key(context) == "halliday:sched:pre_tokens:u1:s1:p1"


@pytest.mark.parametrize("context", [None, ModelCallContext(), ModelCallContext(user_id="u1", recipe_run_id="r1")])
def test_incomplete_context_is_not_counted_but_still_recorded(redis, queue, context):
    _record(request=_request(context=context))
    assert not any(key.startswith("halliday:sched:") for key in redis.data)
    assert queue.get_nowait()["oasis_billed_tokens"] == 0


def test_http_failure_recorded_without_counting(redis, queue):
    response = httpx.Response(429, text='{"error":"rate limited"}', request=httpx.Request("POST", "https://x"))
    error = httpx.HTTPStatusError("429", request=response.request, response=response)
    _record(payload=None, error=error, status="429")
    row = queue.get_nowait()
    assert (row["call_status"], row["oasis_billed_tokens"], row["error_message"]) == ("429", 0, "HTTPStatusError: 429")
    assert _open(row, "response_ciphertext") == {"error_body": '{"error":"rate limited"}'}
    assert row["usage_json"] is None
    assert RECIPE_KEY not in redis.data


def test_timeout_recorded_with_no_response(redis, queue):
    _record(payload=None, error=TimeoutError(), status="timeout")
    row = queue.get_nowait()
    assert (row["call_status"], row["response_ciphertext"], row["error_message"]) == ("timeout", None, "TimeoutError")
    assert _open(row, "request_ciphertext") == {"effort": "fast", "input": []}


def test_disabled_does_nothing(redis, queue, monkeypatch):
    monkeypatch.setattr(settings, "WEBSEARCH_USAGE_ENABLED", False)
    _record()
    assert redis.data == {} and queue.empty()


def test_redis_down_never_breaks_answer(monkeypatch, queue):
    monkeypatch.setattr(settings, "WEBSEARCH_USAGE_ENABLED", True)
    monkeypatch.setattr(usage, "get_redis", lambda: _FakeRedis(fail=True))
    _record()
    assert queue.get_nowait()["oasis_billed_tokens"] == 0


def test_counter_failure_releases_dedupe_mark(redis, queue, monkeypatch):
    async def broken():
        raise ConnectionError("down")
    monkeypatch.setattr(_FakePipeline, "execute", lambda self: broken())
    _record()
    assert queue.get_nowait()["oasis_billed_tokens"] == 0
    assert not any(key.startswith("halliday:qa:{websearch_usage}:counted:") for key in redis.data)


def test_full_queue_parks_row_in_pending_list(redis, monkeypatch):
    monkeypatch.setattr(usage, "_queue", asyncio.Queue(maxsize=1))
    usage._queue.put_nowait({})
    _record()
    parked = redis.lists[usage._PENDING_KEY]
    assert len(parked) == 1 and json.loads(parked[0])["perplexity_response_id"] == "resp_1"


def test_write_failure_parks_rows_and_retry_writes_them(redis, monkeypatch):
    written = []

    async def failing(rows):
        raise ConnectionError("mysql down")

    async def ok(rows):
        written.extend(rows)

    row = usage.build_row(request=_request(), body={}, status="ok", latency_ms=1.0,
                          payload=_payload(), error=None)
    monkeypatch.setattr(usage, "_write", failing)
    assert asyncio.run(usage._write_or_park([row])) is False
    assert len(redis.lists[usage._PENDING_KEY]) == 1
    monkeypatch.setattr(usage, "_write", ok)
    asyncio.run(usage._retry_pending())
    assert written[0]["call_id"] == row["call_id"] and not redis.lists[usage._PENDING_KEY]


def test_close_flushes_queue_and_inflight(redis, monkeypatch):
    written = []

    async def ok(rows):
        written.extend(rows)
    monkeypatch.setattr(usage, "_write", ok)

    async def scenario():
        usage._queue = asyncio.Queue()
        usage._writer = asyncio.create_task(asyncio.sleep(3600))
        usage._inflight.append({"call_id": "a"})
        usage._queue.put_nowait({"call_id": "b"})
        await usage.close_usage_writer()
    asyncio.run(scenario())
    assert [row["call_id"] for row in written] == ["a", "b"]
    assert usage._writer is None and usage._queue is None and usage._inflight == []


def test_upsert_params_serialize_json_columns():
    row = usage.build_row(request=_request(), body={"q": "问题"}, status="ok", latency_ms=1.0,
                          payload=_payload(), error=None)
    params = dict(zip(usage._COLUMNS, usage._params(row)))
    assert json.loads(params["usage_json"])["usage"]["input_tokens"] == 3000
    assert "问题" not in params["request_ciphertext"] and _open(row, "request_ciphertext") == {"q": "问题"}
    assert params["call_id"] == row["call_id"]
    assert usage.UPSERT.count("%s") == len(usage._COLUMNS)
    # 用行别名写法，不用 MySQL 8.0.20 起废弃的 VALUES(col)。
    assert " AS new ON DUPLICATE KEY UPDATE " in usage.UPSERT and "VALUES(" not in usage.UPSERT


def test_create_table_read_from_sql_file():
    """建表语句从 sql/ 文件读出：只剩一条 CREATE TABLE，不带说明注释和结尾分号。"""
    assert usage.CREATE_TABLE.startswith(f"CREATE TABLE IF NOT EXISTS `{usage.TABLE}`")
    assert not usage.CREATE_TABLE.endswith(";") and "--" not in usage.CREATE_TABLE
    # 写库的列都在表里定义了，且每列都有中文注释。
    assert all(f"`{column}`" in usage.CREATE_TABLE for column in usage._COLUMNS)
    column_lines = [line for line in usage.CREATE_TABLE.splitlines() if line.strip().startswith("`")]
    assert len(column_lines) == len(usage._COLUMNS) + 2  # 另有 id、created_at
    assert all(" COMMENT '" in line for line in column_lines)


def test_old_pending_rows_are_upgraded_before_retry(redis, monkeypatch):
    """升级前转存在待补列表里的旧行（旧列名）补写时换成新列名，不因缺列写库失败。"""
    written = []

    async def ok(rows):
        written.extend(rows)
    monkeypatch.setattr(usage, "_write", ok)
    old = {"call_id": "c1", "vendor_request_id": "resp_9", "rid": "t9", "effort": "fast", "status": "ok",
           "http_status": 200, "total_tokens": 10, "counted_tokens": 10, "cost_usd": "0.001",
           "search_calls": 1, "fetch_calls": None, "request_json": {}, "response_json": {"id": "resp_9"},
           "extra_json": {}, "error_type": "", "error_message": ""}
    redis.lists[usage._PENDING_KEY] = [json.dumps(old)]
    asyncio.run(usage._retry_pending())
    row = written[0]
    assert (row["perplexity_response_id"], row["qa_rid"], row["call_status"], row["oasis_billed_tokens"]) == (
        "resp_9", "t9", "ok", 10)
    # 旧行里的明文原文补写前加密。
    assert _open(row, "response_ciphertext") == {"id": "resp_9"} and _open(row, "request_ciphertext") == {}
    assert set(row) <= set(usage._COLUMNS) and "cost_usd" not in row and "response_body" not in row


def test_old_plaintext_pending_row_is_encrypted_and_usage_kept(redis, monkeypatch):
    """16 列版（明文 request_body / response_body）转存的行：补写前加密，用量提到 usage_json。"""
    written = []

    async def ok(rows):
        written.extend(rows)
    monkeypatch.setattr(usage, "_write", ok)
    old = {"call_id": "c2", "perplexity_response_id": "resp_1", "qa_rid": "t2", "call_status": "ok",
           "oasis_billed_tokens": 3200, "request_body": {"input": [{"content": "英伟达股价？"}]},
           "response_body": _payload(), "error_message": ""}
    redis.lists[usage._PENDING_KEY] = [json.dumps(old, ensure_ascii=False)]
    asyncio.run(usage._retry_pending())
    row = written[0]
    assert "英伟达" not in json.dumps(row, ensure_ascii=False)
    assert _open(row, "request_ciphertext") == old["request_body"]
    assert row["usage_json"]["usage"]["output_tokens"] == 200


def test_without_key_content_is_not_stored_but_billing_continues(redis, queue, monkeypatch):
    """data_encryption 没开：原文不入库（不像 Model 那样存明文），计数和用量照常。"""
    monkeypatch.setattr(settings, "DATA_ENCRYPTION_ENABLED", False)
    _record()
    row = queue.get_nowait()
    assert (row["request_ciphertext"], row["response_ciphertext"]) == (None, None)
    assert row["oasis_billed_tokens"] == 3200 and redis.data[RECIPE_KEY] == 3200
    assert row["usage_json"]["usage"]["input_tokens"] == 3000


def test_answerer_counts_before_returning_to_oasis(redis, monkeypatch):
    """走完整的网页能力：Perplexity 成功后，回答返回时计数已经写好。"""
    monkeypatch.setattr(settings, "WEBSEARCH_ANSWERERS", "perplexity,native")
    monkeypatch.setattr(settings, "PERPLEXITY_API_KEY", "test-key")
    monkeypatch.setattr(usage, "_queue", asyncio.Queue())

    async def fake_request_json(provider, method, url, *, timeout, **kwargs):
        return _payload()
    monkeypatch.setattr(pplx, "request_json", fake_request_json)
    response = asyncio.run(WebSearchCapability().answer(_request()))
    assert response.source == "perplexity"
    assert redis.data[RECIPE_KEY] == 3200
    row = usage._queue.get_nowait()
    request_body = _open(row, "request_ciphertext")
    assert request_body["effort"] == "fast" and "Authorization" not in json.dumps(request_body)


def test_answerer_records_failed_call(redis, monkeypatch):
    monkeypatch.setattr(settings, "WEBSEARCH_ANSWERERS", "perplexity,native")
    monkeypatch.setattr(settings, "PERPLEXITY_API_KEY", "test-key")
    monkeypatch.setattr(usage, "_queue", asyncio.Queue())

    async def fake_request_json(provider, method, url, *, timeout, **kwargs):
        raise TimeoutError()
    monkeypatch.setattr(pplx, "request_json", fake_request_json)

    async def fake_native(self, capability, request, params, history_review=None):
        return pplx.AnswerOutcome(reason="native stub")
    from aegis_pa.qa.capabilities.websearch.native.answerer import NativeAnswerer
    monkeypatch.setattr(NativeAnswerer, "answer", fake_native)
    try:
        asyncio.run(WebSearchCapability().answer(_request()))
    except Exception:
        pass
    row = usage._queue.get_nowait()
    assert (row["call_status"], row["oasis_billed_tokens"]) == ("timeout", 0)


@pytest.mark.parametrize("error, status", [
    (asyncio.CancelledError(), "cancelled"),
    (request_timeout_error(), "budget_exhausted"),
])
def test_answerer_records_call_cut_by_request_deadline(redis, monkeypatch, error, status):
    """整题时间用完时 Perplexity 请求可能已发出并计费（dev66 实测），也要留一行，不计 tokens，原异常照常抛出。"""
    monkeypatch.setattr(settings, "WEBSEARCH_ANSWERERS", "perplexity,native")
    monkeypatch.setattr(settings, "PERPLEXITY_API_KEY", "test-key")
    monkeypatch.setattr(usage, "_queue", asyncio.Queue())

    async def fake_request_json(provider, method, url, *, timeout, **kwargs):
        raise error
    monkeypatch.setattr(pplx, "request_json", fake_request_json)
    with pytest.raises(type(error)):
        asyncio.run(pplx.PerplexityAnswerer().answer(None, _request(), {"search_query": "x"}))
    row = usage._queue.get_nowait()
    assert (row["call_status"], row["oasis_billed_tokens"]) == (status, 0)
    assert row["error_message"].startswith(type(error).__name__)
    assert RECIPE_KEY not in redis.data


@pytest.mark.parametrize("enabled", [True, False])
def test_stream_billing_uses_one_token_path(redis, queue, monkeypatch, enabled):
    """真实 SSE 解析配模拟 HTTP/Redis：流式返回与 Redis 计数只能选一条结算路径。"""
    monkeypatch.setattr(settings, "WEBSEARCH_USAGE_ENABLED", enabled)
    frames = (
        'data: {"type":"response.output_text.delta","delta":"报价约 200 美元。😀"}\n\n'
        + 'data: ' + json.dumps({"type": "response.completed", "response": _payload()}) + '\n\n'
    )
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, text=frames, headers={"content-type": "text/event-stream"})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr(pplx, "get_client", lambda provider: client)
            channel = stream_events.open_channel()
            result = await pplx.PerplexityAnswerer().answer(None, _request(), {"search_query": "x"})
            assert result.response.source == "perplexity"
            # Oasis 按 Redis 已记账 tokens + external_tokens 结算，总数只能是 3200。
            assert int(redis.data.get(RECIPE_KEY, 0)) + channel.external_tokens == 3200
            assert channel.external_tokens == (0 if enabled else 3200)
            events = [channel.queue.get_nowait() for _ in range(channel.queue.qsize())]
            assert events[1]["text"] == "报价约 200 美元。"

    asyncio.run(scenario())
    assert sent[0]["stream"] is True
    if enabled:
        row = queue.get_nowait()
        assert row["call_status"] == "ok" and row["oasis_billed_tokens"] == 3200
        assert _open(row, "request_ciphertext") == sent[0]
        assert _open(row, "response_ciphertext") == _payload()
    assert queue.empty()


@pytest.mark.parametrize("error, status, partial", [
    (asyncio.CancelledError(), "cancelled", False),
    (request_timeout_error(), "budget_exhausted", False),
    (TimeoutError(), "timeout", True),
])
def test_stream_failure_keeps_audit_and_original_error(redis, queue, monkeypatch, error, status, partial):
    async def fail(body, timeout):
        assert body["stream"] is True
        if partial:
            stream_events.emit_partial("半截答案")
        raise error

    monkeypatch.setattr(pplx, "_request_stream", fail)

    async def scenario():
        stream_events.open_channel()
        expected = pplx.ModelServiceError if partial else type(error)
        with pytest.raises(expected) as info:
            await pplx.PerplexityAnswerer().answer(None, _request(), {"search_query": "x"})
        if partial:
            assert info.value.code == "PERPLEXITY_STREAM_FAILED"
        else:
            assert info.value is error

    asyncio.run(scenario())
    row = queue.get_nowait()
    assert row["call_status"] == status and row["oasis_billed_tokens"] == 0
    assert _open(row, "request_ciphertext")["stream"] is True
    assert queue.empty() and RECIPE_KEY not in redis.data
