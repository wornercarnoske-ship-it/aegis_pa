"""搜索能力的参数、内部策略边界和工具合同；无真实搜索。"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from aegis_pa.qa.capabilities.common.model_steps import fill_params
from aegis_pa.qa.capabilities.websearch.capability import WebSearchCapability
from aegis_pa.qa.capabilities.websearch.native.schema import WebSearchParams
from aegis_pa.qa.capabilities.websearch.native.validation import check
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelContentError
from .test_timeweather import request


PARAMS = {'search_query': 'DeepSeek-V3 official activated parameters',
          'resolved_question': 'DeepSeek-V3的激活参数是多少？',
          'required_entity_terms': ['DeepSeek-V3'], 'search_topics': ['scientific_research'],
          'search_time': {'type': 'unrestricted'}, 'require_sources': True}


def model_outputs(monkeypatch, outputs):
    calls = []
    async def completion(**kwargs):
        calls.append(kwargs)
        value = outputs[len(calls)-1]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)))])
    monkeypatch.setattr(model_gateway, 'acompletion', completion)
    return calls


def test_websearch_params_schema_requires_search_time():
    with pytest.raises(ValidationError):
        WebSearchParams.model_validate({k: v for k, v in PARAMS.items() if k != "search_time"})


@pytest.mark.parametrize('changes,error', [
    ({'search_topics': ['general', 'company_info']}, 'search_topics_conflict'),
    ({'required_entity_terms': ['a' * 81]}, 'required_entity_terms_conflict'),
    ({'search_query': ' '}, 'search_query_conflict'),
    ({'resolved_question': ''}, 'resolved_question_conflict'),
])
def test_主题实体词和问题边界继续严格检查(changes, error):
    params = WebSearchParams.model_validate({**PARAMS, **changes})
    assert error in check(params, request())


def test_模型填参校验失败只重填一次(monkeypatch):
    invalid = {**PARAMS, 'search_topics': []}
    calls = model_outputs(monkeypatch, [{'result': 'params', 'params': invalid}, {'result': 'params', 'params': PARAMS}])
    result = asyncio.run(fill_params(WebSearchCapability(), request()))
    assert result.kind == 'params'
    assert check(result.params, request()) == []
    assert len(calls) == 2
    assert calls[0]['extra_headers']['X-Halliday-Scene'] == 'websearch.params'


def test_搜索重填将外层完整问题移入参数继续校验(monkeypatch):
    question = "纽约证券交易所现在开盘了吗？"
    params = {"search_query": "New York Stock Exchange trading hours", "search_topics": ["stock_quote"],
              "search_time": {"type": "latest"}, "require_sources": False}
    outputs = [
        {"result": "params", "params": params},
        {"result": "params", "params": params, "resolved_question": question},
    ]
    calls = model_outputs(monkeypatch, outputs)
    lookup = request(question, response_mode="summary", context_dependency="follow_up")

    result = asyncio.run(fill_params(WebSearchCapability(), lookup))

    assert result.params.resolved_question == question
    assert len(calls) == 2
    assert "resolved_question_conflict" in calls[1]["messages"][1]["content"]


def test_填参忽略回显并整理辅助搜索词但保留任务(monkeypatch):
    payload = {**PARAMS, 'required_entity_terms': [
        ' DeepSeek-V3 ', 'deepseek v3', 'DeepSeek', 'LLM', 'AI', 'machine learning',
    ], 'search_topics': ['scientific_research', 'scientific_research'], 'explanation': 'ignored'}
    calls = model_outputs(monkeypatch, [
        {'result': 'params', 'params': payload, 'reference_history': []},
    ])
    result = asyncio.run(fill_params(WebSearchCapability(), request()))
    assert len(calls) == 1
    assert result.params.search_query == PARAMS['search_query']
    assert result.params.resolved_question == PARAMS['resolved_question']
    assert result.params.search_time.type == 'unrestricted'
    assert result.params.required_entity_terms[0] == 'DeepSeek-V3'
    assert len(result.params.required_entity_terms) == 4
    assert result.params.search_topics == ['scientific_research']


@pytest.mark.parametrize("context", [
    {}, {"context_dependency": "follow_up", "resolved_question": PARAMS["resolved_question"]},
])
def test_summary_params_reuse_question_and_ignore_extra_fields(monkeypatch, context):
    minimal = {k: v for k, v in PARAMS.items() if k not in {"resolved_question", "required_entity_terms"}}
    calls = model_outputs(monkeypatch, [{
        "result": "params", "params": {**minimal, "freshness": "recent", "unknown_param": True}, "unknown": True,
    }])
    req = request(response_mode="summary", **context)
    result = asyncio.run(fill_params(WebSearchCapability(), req))
    assert result.params.resolved_question == req.task_question
    assert result.params.required_entity_terms == []
    assert len(calls) == 1


@pytest.mark.parametrize(("context", "field"), [
    ({"context_dependency": "follow_up"}, "resolved_question"),
    ({"response_mode": "raw"}, "required_entity_terms"),
])
def test_websearch_params_require_context_fields_when_used(monkeypatch, context, field):
    missing = {"result": "params", "params": {k: v for k, v in PARAMS.items() if k != field}}
    calls = model_outputs(monkeypatch, [missing, missing])
    with pytest.raises(ModelContentError):
        asyncio.run(fill_params(WebSearchCapability(), request(**context)))
    assert len(calls) == 2


def test_工具合同只描述能力不自动注册MCP():
    from aegis_pa.qa.capabilities.websearch.tool import tool_spec
    capability = WebSearchCapability()
    assert tool_spec(capability) == {'name': 'websearch', 'description': capability.description,
                                    'inputSchema': WebSearchParams.model_json_schema()}


def test_验证后搜索执行参数沿用旧字段去首尾空格():
    params = WebSearchParams.model_validate({**PARAMS,
        'search_query': '  DeepSeek-V3 official activated parameters  ',
        'resolved_question': '  DeepSeek-V3的激活参数是多少？  ',
        'required_entity_terms': ['  DeepSeek-V3  ']})
    assert check(params, request()) == []
    assert params.search_query == PARAMS['search_query']
    assert params.resolved_question == PARAMS['resolved_question']
    assert params.required_entity_terms == PARAMS['required_entity_terms']


# Tavily 拒绝晚于 UTC 今天的 start_date（实测返回 400：start_date cannot be in the future）。
# 未来时间范围（如“未来五天”）或本地已过零点、UTC 仍是前一天时，起始日要压到 UTC 今天，结束日不变。
def test_tavily起始日期不晚于UTC今天(monkeypatch):
    import datetime as dt
    from aegis_pa.qa.capabilities.websearch.native.tavily import service as tavily
    from aegis_pa.qa.config import settings
    bodies = []

    async def fake_request(provider, method, url, timeout, json):
        bodies.append(json)
        return {'results': []}

    monkeypatch.setattr(settings, 'TAVILY_API_KEY', 'unit-only')
    monkeypatch.setattr(tavily, 'request_json', fake_request)
    utc_today = dt.datetime.now(dt.timezone.utc).date()
    future = {'start_date': (utc_today + dt.timedelta(days=1)).isoformat(),
              'end_date': (utc_today + dt.timedelta(days=4)).isoformat()}
    past = {'start_date': (utc_today - dt.timedelta(days=2)).isoformat(), 'end_date': utc_today.isoformat()}
    asyncio.run(tavily.search('q', search_period=future))
    asyncio.run(tavily.search('q', search_period=past))
    assert bodies[0]['start_date'] == utc_today.isoformat()
    assert bodies[0]['end_date'] == (utc_today + dt.timedelta(days=5)).isoformat()
    assert bodies[1]['start_date'] == past['start_date']
