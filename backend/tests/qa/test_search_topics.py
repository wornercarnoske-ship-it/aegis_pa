"""主题合同、YAML加载、实际适配器请求体及路由边界；全部使用本地替身。"""

from aegis_pa.qa.orchestrator import pipeline
from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.websearch.native import executor as ws_executor
import asyncio
import json
from datetime import datetime
from aegis_pa.qa.capabilities.websearch.native.search_time import resolve_search_time
import subprocess
import sys
from pathlib import Path

import pytest

from aegis_pa.qa.capabilities.websearch.native.search_topics import SearchTopicPolicy as Policy
from aegis_pa.qa.capabilities.websearch.native import service
from aegis_pa.qa.capabilities.websearch.native.tavily import service as tavily
from aegis_pa.qa.config.settings import Settings
from qa.migration_validation import validate_router_decision
from qa.test_router_validation import VALID_CASES
from qa.test_router_structured_runtime import _install_runtime, WEBSEARCH



MAPPING = {
    "stock_quote": {"domains": [" FINANCE.YAHOO.COM ", "shared.example", "shared.example"]},
    "exchange_rate": {"domains": ["xe.com", "shared.example"]},
    "company_info": {"domains": ["sec.gov"]},
    "general": {"domains": ["wikipedia.org"]},
}


def test_yaml_mapping_normalization_and_empty_default():
    settings = Settings(WEBSEARCH_NUM=7, WEBSEARCH_TOPIC_DOMAINS={"stock_quote":{"domains":[" FINANCE.YAHOO.COM ","finance.yahoo.com"]}})
    assert settings.WEBSEARCH_NUM == 7
    assert settings.WEBSEARCH_TOPIC_DOMAINS == {"stock_quote": {"domains": ["finance.yahoo.com"]}}
    assert Settings(WEBSEARCH_TOPIC_DOMAINS={}).WEBSEARCH_TOPIC_DOMAINS == {}
    assert Settings.model_fields['WEBSEARCH_TOPIC_DOMAINS'].get_default(call_default_factory=True) == {}


@pytest.mark.parametrize('topics,expected', [
    (["stock_quote"], ["finance.yahoo.com", "shared.example"]),
    (["stock_quote", "exchange_rate"], ["finance.yahoo.com", "shared.example", "xe.com"]),
    (["stock_quote", "exchange_rate", "company_info"], ["finance.yahoo.com", "shared.example", "xe.com", "sec.gov"]),
    (["general"], ["wikipedia.org"]), (["scientific_research"], []),
    (["scientific_research", "company_info"], ["sec.gov"]),
])
def test_topic_union(topics, expected):
    assert Policy(MAPPING).resolve_domains(topics) == expected


@pytest.mark.parametrize('topics', [None, [], 'stock_quote', [1], ['unknown'],
    ['general', 'stock_quote'], ['stock_quote', 'stock_quote'], list(Policy.TOPICS[:4])])
@pytest.mark.parametrize('scene', ['websearch', 'websearch_recent'])
def test_invalid_router_topics(topics, scene):
    case = {**VALID_CASES[scene], 'search_topics': topics}
    result = validate_router_decision(json.dumps(case), 'zh-CN')
    if topics == ["stock_quote", "stock_quote"]:
        assert result.errors == []
        assert result.decision.search_topics == ["stock_quote"]
    else:
        assert 'search_topics_conflict' in result.errors


def test_missing_topics_and_other_routes():
    case = dict(VALID_CASES['websearch']); case.pop('search_topics')
    assert validate_router_decision(json.dumps(case), 'zh-CN').errors
    for scene, case in VALID_CASES.items():
        if scene.startswith('websearch'):
            continue
        result = validate_router_decision(json.dumps({**case, 'search_topics':['general']}), 'zh-CN')
        assert 'field_set_conflict' in result.errors, scene


@pytest.mark.parametrize('mapping', [None, [], {'unknown': {'domains': []}},
    {'stock_quote': {}}, {'stock_quote': {'domains': 'xe.com'}},
    *({'stock_quote': {'domains': [v]}} for v in ['https://xe.com', 'xe.com/path', 'xe.com:443', 'x@xe.com', 'xe.com?q=x', '', None]),
    {'stock_quote': {'domains': [f'd{i}.example' for i in range(301)]}},
    {'stock_quote': {'domains': [f'a{i}.example' for i in range(151)]},
     'exchange_rate': {'domains': [f'b{i}.example' for i in range(150)]}},
])
def test_bad_configuration_fails(mapping):
    with pytest.raises(ValueError, match='websearch.topic_domains'):
        Settings(WEBSEARCH_TOPIC_DOMAINS=mapping)


@pytest.mark.parametrize('recent_days', [None, 3])
@pytest.mark.parametrize('domains', [None, [], ['finance.yahoo.com', 'xe.com']])
@pytest.mark.parametrize('enabled', [True, False])
def test_real_adapter_payload_boost_not_filter(monkeypatch, caplog, domains, recent_days, enabled):
    configured = Settings(TAVILY_DOMAIN_BOOST_ENABLED=enabled)
    assert configured.TAVILY_DOMAIN_BOOST_ENABLED is enabled
    assert Settings.model_fields['TAVILY_DOMAIN_BOOST_ENABLED'].default is True
    monkeypatch.setattr(tavily.settings, 'TAVILY_DOMAIN_BOOST_ENABLED', configured.TAVILY_DOMAIN_BOOST_ENABLED)
    caplog.set_level('INFO')
    bodies=[]
    async def request_json(provider, method, url, **kwargs):
        bodies.append(kwargs['json'])
        return {'results':[{'title':'Toyota quote', 'url':'https://outside.example/quote', 'content':'JPY USD data'}]}
    monkeypatch.setattr(tavily, 'request_json', request_json)
    monkeypatch.setattr(tavily.settings, 'TAVILY_API_KEY', 'test-key')
    result=asyncio.run(service.web_search('Toyota JPY USD', provider='tavily', include_domains=domains, **({'search_period':resolve_search_time({'type':'relative_days','day_offset':-2,'day_count':3},datetime.now().astimezone()), 'news':True} if recent_days else {})))
    assert len(bodies)==1
    body=bodies[0]
    assert body['query']=='Toyota JPY USD'
    if domains and enabled and not recent_days:
        assert body['include_domains']==domains and body['include_domains_mode']=='prefer'
    else:
        assert 'include_domains' not in body and 'include_domains_mode' not in body
    if domains and not recent_days:
        assert f'provider=tavily | boost={enabled}' in caplog.text
    elif domains:
        assert 'news模式跳过域名偏好' in caplog.text
    if recent_days:
        assert body['topic']=='news' and body['start_date']
    else:
        assert 'topic' not in body and 'start_date' not in body
    assert result['results'][0]['url']=='https://outside.example/quote'


@pytest.mark.parametrize('backup', ['brave','google'])
def test_backup_does_not_receive_domains(monkeypatch, caplog, backup):
    calls=[]
    async def fail(query, num, language, **kwargs):
        calls.append('tavily'); assert kwargs['include_domains']==['xe.com']; raise TimeoutError()
    async def success(query, num, language):
        calls.append(backup); return {'results':[{'url':'https://outside.example','snippet':'ok'}]}
    monkeypatch.setattr(service.settings, 'WEBSEARCH_PROVIDERS', f'tavily,{backup}')
    monkeypatch.setitem(service.PROVIDERS,'tavily',fail)
    monkeypatch.setitem(service.PROVIDERS,backup,success)
    with caplog.at_level('INFO'):
        result=asyncio.run(service.web_search('query',include_domains=['xe.com']))
    assert calls==['tavily',backup] and result['source']==backup
    assert f'provider={backup} | boost=False' in caplog.text


@pytest.mark.parametrize('topics,expected', [(['stock_quote','exchange_rate'], ['finance.yahoo.com','shared.example','xe.com']), (['company_info'], ['sec.gov'])])
def test_raw_websearch_sets_domains_from_topics(monkeypatch, topics, expected):
    case = {**WEBSEARCH, 'search_topics': topics}
    calls=_install_runtime(monkeypatch,[case])
    monkeypatch.setattr(settings,'WEBSEARCH_TOPIC_DOMAINS',MAPPING)
    kwargs_seen=[]
    async def search(query, **kwargs):
        kwargs_seen.append(kwargs)
        return {'source':'tavily','answer':None,'results':[{'title':'Apple','snippet':'Apple quote','url':'https://outside.example'}]}
    monkeypatch.setattr(ws_executor, "web_search",search)
    asyncio.run(pipeline.run(case['resolved_question'], response_mode='raw', out_language='zh-CN'))
    assert len(kwargs_seen)==1 and len(calls['router'])==1 and calls['knowledge']==[]
    assert kwargs_seen[0].get('include_domains') == expected


def test_imports_and_prompt_enumeration():
    # Config-first and provider-first imports must both work in a fresh interpreter.
    for source in ['from aegis_pa.qa.config import settings; from aegis_pa.qa.capabilities.websearch import web_search',
                   'from aegis_pa.qa.capabilities.websearch.native.tavily import search; from aegis_pa.qa.config import settings']:
        run=subprocess.run([sys.executable,'-c',source],capture_output=True,text=True)
        assert run.returncode==0, run.stderr[-1000:]
    base = Path(__file__).resolve().parents[2] / "src/aegis_pa/qa/capabilities"
    prompt = (base / "websearch/native/prompts/params.md").read_text(encoding="utf-8")
    for topic in Policy.TOPICS:
        assert f'- {topic}：' in prompt


@pytest.mark.parametrize('repair_succeeds', [True, False])
def test_bad_topics_use_existing_single_repair(monkeypatch, repair_succeeds):
    from aegis_pa.qa.service.model_gateway import ModelContentError
    bad = {**WEBSEARCH, 'search_topics':['unknown']}
    calls = _install_runtime(monkeypatch, [bad, WEBSEARCH if repair_succeeds else bad])
    if repair_succeeds:
        asyncio.run(pipeline.run('问题', response_mode='raw'))
        assert len(calls['websearch']) == 1
    else:
        with pytest.raises(ModelContentError):
            asyncio.run(pipeline.run('问题', response_mode='raw'))
        assert not calls['websearch']
    assert len(calls['router']) == 2
    assert 'search_topics_conflict' in json.dumps(calls['router'][1], ensure_ascii=False)
