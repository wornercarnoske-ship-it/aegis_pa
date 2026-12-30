from qa.model_fixtures import split_summary
"""来源、唯一时间合同、实际供应商请求和总结输入的本地回归；无外网调用。"""

from aegis_pa.qa.orchestrator import pipeline
from qa.finish_support import _finish as finish_answer
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.capabilities.websearch.native import executor as ws_executor
from aegis_pa.qa.capabilities.websearch.native import summarizer as ws_summary
from aegis_pa.qa.capabilities.common import translate as translator
from aegis_pa.qa.capabilities.common import answer_text
import asyncio
import json
import time
from datetime import date, datetime, timedelta

import pytest

from aegis_pa.qa.capabilities.websearch.native import service
from aegis_pa.qa.capabilities.websearch.native.search_time import resolve_search_time
from aegis_pa.qa.capabilities.websearch.native.tavily import service as tavily
from aegis_pa.qa.capabilities.websearch.native.brave import service as brave
from aegis_pa.qa.capabilities.websearch.native.google import service as google
from aegis_pa.qa.capabilities.websearch.native.result_filter import WebSearchValidation

from qa.migration_validation import validate_router_decision
from qa.test_router_structured_runtime import _install_runtime, WEBSEARCH

NOW = datetime.fromisoformat('2026-09-15T12:00:00+08:00')


@pytest.mark.parametrize('spec,start,end', [
    ({'type':'relative_days','day_offset':0,'day_count':1}, '2026-09-15', '2026-09-15'),
    ({'type':'relative_days','day_offset':-1,'day_count':1}, '2026-09-14', '2026-09-14'),
    ({'type':'relative_days','day_offset':-2,'day_count':3}, '2026-09-13', '2026-09-15'),
    ({'type':'relative_days','day_offset':-6,'day_count':7}, '2026-09-09', '2026-09-15'),
    ({'type':'relative_hours','hours':24}, '2026-09-14', '2026-09-15'),
    ({'type':'calendar_week','week_offset':0}, '2026-09-14', '2026-09-20'),
    ({'type':'calendar_week','week_offset':-1}, '2026-09-07', '2026-09-13'),
    ({'type':'calendar_week','week_offset':1}, '2026-09-21', '2026-09-27'),
    ({'type':'date_range','start_date':'2026-08-31','end_date':'2026-09-02'}, '2026-08-31','2026-09-02'),
])
def test_time_contract_and_provider_parameters(monkeypatch, spec, start, end):
    decision = {**WEBSEARCH,'search_time':spec}
    assert not validate_router_decision(json.dumps(decision),'zh-CN').errors
    period = resolve_search_time(spec,NOW)
    assert (period['start_date'], period['end_date']) == (start,end)
    if spec['type'] == 'relative_hours':
        assert period['start'] == '2026-09-14T12:00:00+08:00'
        assert period['end_exclusive'] == NOW.isoformat()
    requests = {}
    async def request_json(provider, method, url, **kwargs):
        requests[provider] = kwargs.get('json') or kwargs['params']
        return {'answer':'不能用这个综合答案', 'results':[],'items':[],'web':{'results':[]}}
    for module, key in [(tavily,'TAVILY_API_KEY'),(brave,'BRAVE_API_KEY'),(google,'GOOGLE_API_KEY')]:
        monkeypatch.setattr(module,'request_json',request_json)
        monkeypatch.setattr(module.settings,key,'test-key')
    monkeypatch.setattr(google.settings,'GOOGLE_CX','test-cx')
    query = '国际新闻 来源 时间'
    async def run():
        for module in (tavily,brave,google):
            await module.search(query,search_period=period)
    asyncio.run(run())
    assert requests['tavily']['start_date'] == start
    assert requests['tavily']['end_date'] == (date.fromisoformat(end) + timedelta(days=1)).isoformat()
    assert requests['tavily']['include_answer'] is False
    assert requests['brave']['freshness'] == f'{start}to{end}'
    assert requests['google']['sort'] == f'date:r:{start.replace("-","")}:{end.replace("-","")}'
    assert 'dateRestrict' not in requests['google']
    assert all((r.get('query') or r['q']) == query for r in requests.values())


@pytest.mark.parametrize('spec', [None, {'type':'wrong'},
    {'type':'relative_days','day_offset':0,'day_count':0},
    {'type':'relative_days','day_offset':True,'day_count':1},
    {'type':'relative_days','day_offset':0,'day_count':1,'hours':24},
    {'type':'relative_hours','hours':0},
    {'type':'date_range','start_date':'2026-02-30','end_date':'2026-03-01'},
    {'type':'date_range','start_date':'2026-09-16','end_date':'2026-09-15'},
])
def test_invalid_time_rejected(spec):
    result=validate_router_decision(json.dumps({**WEBSEARCH,'search_time':spec}),'zh-CN')
    assert 'search_time_conflict' in result.errors


@pytest.mark.parametrize('kind', ['unrestricted','latest'])
def test_no_publication_filter_for_stable_or_latest(kind):
    """latest/unrestricted 都不限定发布日期，也不把时间文字拼进检索句。"""
    period=resolve_search_time({'type':kind},NOW)
    assert 'start_date' not in period


@pytest.mark.parametrize('need_url',[False,True])
def test_source_survives_entity_filter_and_body_budget(monkeypatch,need_url):
    async def provider(*args,**kwargs):
        return {'answer':'未过滤的答案','results':[
            {'title':'Company X February','url':'https://a.example/feb','snippet':'Company X 2月融资110亿美元。'+'a'*700,'published_date':'2026-02-28'},
            {'title':'Company X March','url':'https://b.example/mar','snippet':'Company X 3月追加12亿美元，累计122亿美元。','published_date':'2026-03-31'},
        ]}
    monkeypatch.setitem(service.PROVIDERS,'fake',provider)
    monkeypatch.setattr(service.settings,'WEBSEARCH_SNIPPET_CHARS',600)
    monkeypatch.setattr(service.settings,'WEBSEARCH_TOTAL_CHARS',3000)
    validator=WebSearchValidation(['Company X'],need_url)
    result=asyncio.run(service.web_search('Company X融资',provider='fake',result_filter=validator.validate_results))
    rows=validator.prepare_results(result['results'])
    assert result['answer'] is None
    assert [r['source_id'] for r in rows] == ['S1','S2']
    assert [r['source'] for r in rows] == ['a.example','b.example']
    assert [r['published_date'] for r in rows] == ['2026-02-28','2026-03-31']
    assert all(('url' in r) == need_url for r in rows)
    assert len(rows[0]['snippet']) == 600
    assert '2月融资110' in rows[0]['snippet'] and '3月追加12' in rows[1]['snippet']


@pytest.mark.parametrize('sources',[False,True])
def test_source_request_controls_actual_adapter_and_summary(monkeypatch,sources):
    from types import SimpleNamespace
    from qa.model_fixtures import evidence_answer
    _install_runtime(monkeypatch,[{**WEBSEARCH,'freshness':'stable','search_time':{'type':'unrestricted'},'require_sources':sources}])
    body_seen=[]; summaries=[]
    async def request_json(provider,method,url,**kwargs):
        body_seen.append(kwargs['json'])
        return {'answer':'Tavily综合答案。','results':[
            {'title':'资料A','url':'https://a.example/news','content':'2月融资110亿美元。','published_date':'2026-02-28'},
            {'title':'资料B','url':'https://b.example/news','content':'3月追加12亿美元，累计122亿美元。','published_date':'2026-03-31'}]}
    original = ws_summary.model_gateway.acompletion
    async def complete(**kwargs):
        if kwargs['extra_headers']['X-Halliday-Scene'] != 'websearch_summary_system':
            return await original(**kwargs)
        body = json.loads(kwargs['messages'][1]['content']); summaries.append(body)
        assert body['phase'] == 'initial'
        raw = json.loads(evidence_answer('2月融资110亿美元。'))
        raw['claims'].append({'text':'3月追加12亿美元，累计122亿美元。','evidence':[{'source_id':'S2',"block_id": "P1"}]})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(raw)))])
    monkeypatch.setattr(ws_summary.model_gateway,'acompletion',complete)
    monkeypatch.setattr(tavily,'request_json',request_json)
    monkeypatch.setattr(tavily.settings,'TAVILY_API_KEY','test-key')
    monkeypatch.setattr(tavily.settings,'TAVILY_INCLUDE_ANSWER','basic')
    monkeypatch.setattr(ws_executor,'web_search',service.web_search)
    result=asyncio.run(pipeline.run('融资情况，请注明来源。',provider='tavily',response_mode='summary'))
    assert len(body_seen)==len(summaries)==1
    assert body_seen[0]['include_answer'] is False
    assert summaries[0]['require_sources'] is sources
    assert all({'source','source_id','url'} <= set(r) for r in summaries[0]['results'])
    assert '2月融资110' in result['answer'] and '3月追加12' in result['answer']
    assert 'a.example' not in result['answer'] and 'b.example' not in result['answer']
    assert 'Tavily综合答案' not in result['answer']


def test_fact_binding_is_in_existing_prompts():
    assert '不从一份资料取日期、另一份取金额拼出新事实' in ws_summary.WEBSEARCH_SUMMARY_PROMPT
    assert '保留全部事实、条件、否定、数字' in translator.TRANSLATION_PROMPT
    assert '不写括号引用和source_id、block_id等内部编号' in ws_summary.WEBSEARCH_SUMMARY_PROMPT
    assert '普通回答不写网址和域名' in ws_summary.WEBSEARCH_SUMMARY_PROMPT
    assert '只有输入 answer_url=true' in ws_summary.WEBSEARCH_SUMMARY_PROMPT


@pytest.mark.parametrize('sources', [('apnews.com', 'bbc.com'), ('bbc.com', 'apnews.com')])
@pytest.mark.parametrize('language', ['zh-CN', 'en-US'])
def test_websearch_references_render_before_translation_and_after_rewrite(monkeypatch, sources, language):
    rows = [{'source_id': f'S{i}', 'source': source, 'title': 'News',
             'snippet': 'News event', 'published_date': None}
            for i, source in enumerate(sources, 1)]
    seen = []
    async def summarize(*args, **kwargs):
        return 'S2提到新闻，发布时间未确认。（S1）'
    async def gate(text, target, *args, **kwargs):
        seen.append(text)
        assert text == f'{sources[1]}提到新闻，发布时间未确认。（{sources[0]}）'
        assert target == language
        # 即使最后一层重新输出引用，也须在最终长度检查前替换。
        return ('S2 reports news; publication date unconfirmed. [S1].'
                if language == 'en-US' else 'S2提到新闻，发布时间未确认。（S1）')
    monkeypatch.setattr(common_summary, "_summarize", split_summary(summarize))
    monkeypatch.setattr(postprocess, "translate", gate)
    # 编号换来源只发生在要写来源的模式；默认不写来源时带域名的注释会被删掉。
    result = asyncio.run(finish_answer('reference-test', time.perf_counter(),
        '请概括新闻。', 'summary', 'websearch', 'tavily', rows, language, require_sources=True))
    assert len(seen) == (1 if language == 'en-US' else 0)
    assert sources[0] in result['answer'] and sources[1] in result['answer']
    assert 'S1' not in result['answer'] and 'S2' not in result['answer']
    assert '来源未确认' not in result['answer']


def test_source_reference_replacement_preserves_models_and_unknown_sources():
    rows = [{'source_id': 'S1', 'source': 'apnews.com'},
            {'source_id': 'S2', 'source': 'bbc.com'},
            {'source_id': 'S3', 'source': ''}]
    # 粘连写法不算编号；无来源的 S3 和不存在的 S9 原样保留。
    text = 'XS1、S10、S1-Plus、S1.2；[S2]（S1）(S3)[S9]。'
    assert service.render_source_references(text, rows) == (
        'XS1、S10、S1-Plus、S1.2；[bbc.com]（apnews.com）(S3)[S9]。')
    # 型号保护依据证据：编号在提问或资料里出现过，该编号整体不替换。
    assert service.render_source_references(
        'S1 Pro表示型号（S1）。', rows, '介绍S1 Pro型号') == 'S1 Pro表示型号（S1）。'
    rows[0]['snippet'] = '产品S1的规格'
    assert service.render_source_references('型号（S1）。[S2]', rows) == '型号（S1）。[bbc.com]'


def test_source_reference_replacement_covers_real_leaked_forms():
    """449题实测泄漏的写法；旧的引用语法白名单一条都拦不住。"""
    rows = [{'source_id': f'S{i}', 'source': d} for i, d in enumerate(
        ['apnews.com', 'chinadaily.com.cn', 'npr.org', 'reuters.com', 'weatherapi.com'], 1)]
    leaked = [
        'S2为2025年夏季热射病死亡统计。',
        'S5预报9月17日杭州晴转多云。',
        'S1为2032万股，S2为3626万股，S3为2594万股，S4为3577万，S5为7.25万股。',
        '洛杉矶直升机坠毁致3人死亡，S2｜chinadaily.com.cn 9月16日。',
        'S1为车牌识别法案；S2为农业新闻；S3为医疗法律新闻。',
        'S1洛杉矶车祸、S2美国法案、S3中国农业均无直接影响。',
        'S1（npr.org）：截至7月31日，巴黎奥运会被赞为“性别平等”奥运会。',
        'S1未提手机发布；S3为芯片发布。',
        'S1 (WeatherAPI) shows 0mm precip, S2 indicates cooler 27°C; S3 uses multi-model data.',
        'Apple (AAPL) 9/16 data: S1 Open 327.45, High 336.22; S3 Open 316.79.',
        'S1 and S2 are agricultural news from Heilongjiang, and S3 is an Illinois bill.',
        'Facebook posts (S1, S2) and abc27.com were published September 15, 2026.',
        # 端到端验证里真实出现过的斜杠并列写法。
        'S2/S3 lack clear dates, making it impossible to verify.',
        'S1/S2/S3 均未给出发布时间。',
    ]
    for text in leaked:
        rendered = service.render_source_references(text, rows)
        assert not any(f'S{i}' in rendered for i in range(1, 6)), rendered


@pytest.mark.parametrize('text,dangling', [
    # 实测出现过的两条：起了第三个序号却没有内容。
    ('1. 新疆棉花自动化率75%（chinadaily.com.cn，9月17日）2. Law360报道（law360.com，9月17日）3.', True),
    ('1. Okta targets AI costs (ai-news.com)\n2. Red Hat backs policy-as-code (ai-news.com)\n3.', True),
    ('1.', True),
    # 正常的数字句尾不能误伤。
    ('1. 甲事件（a.com）2. 乙事件（b.com）3. 丙事件（c.com）', False),
    ('Open $332.42, High $335.48, Vol 14,147,931.', False),
    ('Heilongjiang news was found. Source: China Daily. Published: Sep 16.', False),
    ('未查到相关新闻。详见附件 3.', False),
    ('Specs not confirmed; others discuss iPhone or Z Fold 8.', False),
    ('北京现在是晴天，气温约30℃。', False),
])
def test_dangling_ordinal_detects_only_empty_list_numbers(text, dangling):
    assert answer_text._dangling_ordinal(text) is dangling


def test_clip_keeps_whole_list_and_never_ends_on_a_bare_ordinal():
    """列表末项以“（来源，日期）”收尾时没有句末标点，不能因此被砍掉。"""
    items = ['1. 新疆棉花自动化率75%（chinadaily.com.cn，9月17日）',
             '2. 前员工承认贪污9.7万美元（law360.com，9月17日）',
             '3. 黑龙江推进黑土地保护（npr.org，9月17日）']
    three = ' '.join(items)
    # 整段放得下：三条都要保留，而不是停在“3.”上丢掉末项。
    assert answer_text._clip_complete_sentences(three, 130) == three
    # 超限：砍掉放不下的整条，且不留孤立序号。
    over = three + ' 4. 另一条补充新闻把长度推过上限（example.com，9月17日）'
    assert answer_text._clip_complete_sentences(over, 130) == three
    # 非列表文本的既有行为不变。
    assert answer_text._clip_complete_sentences('第一句。第二句。第三句太长放不下了。', 8) == '第一句。第二句。'
    assert answer_text._clip_complete_sentences('第一句。第二句。第三句太长放不下了。', 7) == '第一句。'
    assert answer_text._clip_complete_sentences('北京现在是晴天，气温约30℃。', 130) == '北京现在是晴天，气温约30℃。'


@pytest.mark.parametrize('raw,expected', [
    # 实测出现过：模型把 "\n" 当文本写出来，用户会看到反斜杠。
    (r'1. 甲（a.com）\n2. 乙（b.com）', '1. 甲（a.com） 2. 乙（b.com）'),
    ('1. 甲（a.com）\n2. 乙（b.com）', '1. 甲（a.com） 2. 乙（b.com）'),
    ('  多余空白   压成一个  ', '多余空白 压成一个'),
    ('北京现在是晴天，气温约30℃。', '北京现在是晴天，气温约30℃。'),
])
def test_answer_whitespace_normalisation(raw, expected):
    assert answer_text._normalize_answer_whitespace(raw) == expected


def test_websearch_whitespace_keeps_paragraphs_and_literal_newlines():
    raw = '  结论。\\n\\n - 事实一。\n\n\n\n  - 事实二。  '
    assert answer_text._normalize_answer_whitespace(raw, preserve_lines=True) == '结论。\n\n- 事实一。\n\n- 事实二。'


@pytest.mark.parametrize('now,start,end', [
    ('2026-10-26T12:00:00+08:00', '2026-10-26', '2026-11-01'),
    ('2027-01-03T12:00:00+08:00', '2026-12-28', '2027-01-03'),
])
def test_calendar_week_boundaries(now, start, end):
    period = resolve_search_time({'type': 'calendar_week', 'week_offset': 0}, datetime.fromisoformat(now))
    assert (period['start_date'], period['end_date']) == (start, end)


def test_timezone_and_dst_do_not_change_elapsed_hours():
    now=datetime.fromisoformat('2026-11-01T12:00:00-05:00')
    spec={'type':'relative_hours','hours':24,'timezone':'America/New_York'}
    assert not validate_router_decision(json.dumps({**WEBSEARCH,'search_time':spec}),'zh-CN').errors
    period=resolve_search_time(spec,now)
    assert period['start']=='2026-10-31T13:00:00-04:00'
    assert period['end_exclusive']=='2026-11-01T12:00:00-05:00'
    today=resolve_search_time({'type':'relative_days','day_offset':0,'day_count':1,'timezone':'America/New_York'},NOW)
    assert today['start']=='2026-09-15T00:00:00-04:00'


def test_websearch_ignores_old_window_field_but_requires_source_flag_for_native():
    legacy = validate_router_decision(json.dumps({**WEBSEARCH, 'recent_days': 3}), 'zh-CN')
    assert not legacy.errors and 'ignored:recent_days' in legacy.corrections
    missing = validate_router_decision(
        json.dumps({key: value for key, value in WEBSEARCH.items() if key != 'require_sources'}), 'zh-CN')
    assert missing.errors


def test_bounded_quote_keeps_non_news_summary(monkeypatch):
    from types import SimpleNamespace
    from qa.model_fixtures import evidence_answer
    _install_runtime(monkeypatch,[{**WEBSEARCH,'search_topics':['stock_quote'],
        'search_time':{'type':'date_range','start_date':'2026-09-01','end_date':'2026-09-01'},'require_sources':True}])
    captured=[]
    original=ws_summary.model_gateway.acompletion
    async def complete(**kwargs):
        if kwargs['extra_headers']['X-Halliday-Scene'] != 'websearch_summary_system':
            return await original(**kwargs)
        captured.append(json.loads(kwargs['messages'][1]['content']))
        raw=evidence_answer('',missing=['当日收盘价'],limitation='该日收盘价尚未确认。')
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=raw))])
    monkeypatch.setattr(ws_summary.model_gateway,'acompletion',complete)
    response=asyncio.run(pipeline.run('9月1日的收盘价，注明来源',response_mode='summary'))
    assert 'news' not in captured[0]
    assert captured[0]['search_time']['start_date']=='2026-09-01'
    assert response['answer']=='该日收盘价尚未确认。'
