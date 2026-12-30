# 真实新模型调用序列的本地替身测试，不使用旧 fixture 投影适配。
import asyncio
import json
from types import SimpleNamespace
import pytest
from aegis_pa.qa.config import settings
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelContentError
from aegis_pa.qa.orchestrator.pipeline import run
from aegis_pa.qa.capabilities.websearch.native import executor as search_executor
from aegis_pa.qa.capabilities.knowledge_base import executor as knowledge_executor
from aegis_pa.qa.capabilities.halliday import executor as halliday_executor


def reply(value):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content=json.dumps(value,ensure_ascii=False) if isinstance(value,dict) else value))])


WEB={'intent':'websearch','freshness':'stable','data_dependency':'public','route':'websearch'}
PARAMS={'search_query':'计算机历史','resolved_question':'计算机历史','required_entity_terms':[],
    'search_topics':['general'],'search_time':{'type':'unrestricted'},'require_sources':False}
DIRECT={'intent':'direct_answer','freshness':'stable','data_dependency':'none','route':'model',
    'answer':'这是完整的回答。','answer_language':'zh-CN','answer_form':'direct'}



# not_mine_twice：重选后又选到同一能力、模型仍想回 not_mine。第二次选路不允许 not_mine，
# 带 not_mine_after_reroute 说明重填一次后填出参数，正常搜索，不再 502。
# not_mine_twice_stubborn：重填后仍回 not_mine，才按填参不合格报错。
@pytest.mark.parametrize('outcome',['success','clarification','not_mine','not_mine_twice','not_mine_twice_stubborn'])
def test_new_params_and_reroute_are_bounded(monkeypatch,outcome):
    scenes=[]
    async def completion(**kwargs):
        scene=kwargs['extra_headers']['X-Halliday-Scene']
        scenes.append(scene)
        if scene=='router_system':
            return reply(DIRECT if outcome=='not_mine' and scenes.count(scene)==2 else WEB)
        if scene=='websearch.params':
            body=json.loads(kwargs['messages'][1]['content'])
            if outcome=='not_mine_twice' and 'not_mine_after_reroute' in body.get('validation_errors',[]):
                return reply({'result':'params','params':PARAMS})
            if outcome.startswith('not_mine'):
                return reply({'result':'not_mine'})
            if outcome=='clarification':
                return reply({'result':'clarification','answer':'请问要查哪一种计算机？'})
            return reply({'result':'params','params':PARAMS})
        raise AssertionError(scene)
    async def search(*args,**kwargs):
        return {'source':'tavily','answer':'计算机用于处理信息。','results':[]}
    monkeypatch.setattr(model_gateway,'acompletion',completion)
    monkeypatch.setattr(search_executor,'web_search',search)
    if outcome=='not_mine_twice_stubborn':
        with pytest.raises(ModelContentError,match='not_mine_after_reroute'):
            asyncio.run(run('查计算机历史'))
        assert scenes==['router_system','websearch.params','router_system','websearch.params','websearch.params']
    elif outcome=='not_mine_twice':
        result=asyncio.run(run('查计算机历史'))
        assert scenes==['router_system','websearch.params','router_system','websearch.params','websearch.params']
        assert result['route']=='websearch'
    else:
        result=asyncio.run(run('查计算机历史'))
        assert scenes==(['router_system','websearch.params','router_system'] if outcome=='not_mine'
                        else ['router_system','websearch.params'])
        assert result['route']==('websearch' if outcome=='success' else 'model')


@pytest.mark.parametrize("question, history, search_query", [
    ("索伯车队现在叫什么？", [], "Sauber F1 team current official name"),
    ("那它现在叫什么？", [{"question": "谁是周冠宇？", "answer": "他曾效力索伯车队。"}],
     "Sauber F1 team current official name"),
    ("ExampleDB 最新稳定版是多少？", [], "ExampleDB latest stable release official"),
])
def test_current_web_queries_only_fill_params_on_native_fallback(monkeypatch, question, history, search_query):
    from aegis_pa.qa.capabilities.websearch.perplexity import answerer as perplexity
    from qa.model_fixtures import evidence_answer
    from aegis_pa.qa.capabilities.websearch.native.tavily import service as tavily

    calls = []
    resolved = "索伯 F1 车队现在的正式名称是什么？" if history else question
    decision = {"intent": "websearch", "search_effort": "medium", "legacy_field": True}
    if history:
        decision.update(depends_on_history=True, history_answerable=False, resolved_question=resolved)

    async def completion(**kwargs):
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        calls.append(scene)
        if scene == "router_system":
            return reply(decision)
        body = json.loads(kwargs["messages"][1]["content"])
        if scene == "websearch_summary_system":
            assert body["question"] == resolved
            assert body["now"] and body["now_utc"]
            assert len(body["results"]) == 2
            return reply(evidence_answer("公开资料确认当前值为 X。"))
        assert scene == "websearch.params"
        assert body["original_question"] == question
        if history:
            assert body["resolved_question"] == resolved
        return reply({"result": "params", "params": {
            **PARAMS, "search_query": search_query, "resolved_question": resolved,
            "search_time": {"type": "latest"},
        }})

    async def perplexity_down(*args, **kwargs):
        calls.append("perplexity")
        assert kwargs["json"]["effort"] == "fast"
        assert kwargs["json"]["input"] == [{"role": "user", "content": resolved}]
        raise TimeoutError()

    async def tavily_request(*args, **kwargs):
        calls.append("tavily")
        body = kwargs["json"]
        assert body["query"].startswith(search_query + " ")
        assert body["search_depth"] == "basic"
        assert body["include_answer"] is False
        return {"results": [
            {"title": "Current official information", "url": "https://current.example/info",
             "content": "The current value is X.", "published_date": "2026-11-20"},
            {"title": "Archive", "url": "https://archive.example/info",
             "content": "The former value was Y.", "published_date": "2024-10-02"},
        ]}

    monkeypatch.setattr(settings, "WEBSEARCH_ANSWERERS", "perplexity,native")
    monkeypatch.setattr(settings, "PERPLEXITY_API_KEY", "unit-only")
    monkeypatch.setattr(settings, "TAVILY_API_KEY", "unit-only")
    monkeypatch.setattr(perplexity.COOLDOWN, "remaining_seconds", lambda: asyncio.sleep(0, result=0))
    monkeypatch.setattr(perplexity.COOLDOWN, "on_unavailable", lambda reason: asyncio.sleep(0))
    monkeypatch.setattr(perplexity, "request_json", perplexity_down)
    monkeypatch.setattr(model_gateway, "acompletion", completion)
    monkeypatch.setattr(tavily, "request_json", tavily_request)

    result = asyncio.run(run(question, provider="tavily", response_mode="summary", history=history))
    assert result["route"] == "websearch" and result["source"] == "tavily"
    assert result["answer"] == "公开资料确认当前值为 X。"
    assert calls == ["router_system", "perplexity", "websearch.params", "tavily", "websearch_summary_system"]


def test_time_follow_up_keeps_same_task_after_reselection(monkeypatch):
    history = [{"question": "Convert 9 a.m. in London on Jan 15, 2027 to Tokyo.", "answer": "6 p.m."}]
    resolved = "Convert 9 a.m. in London on January 15, 2027 to Seoul."
    calls = []

    async def completion(**kwargs):
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        body = json.loads(kwargs["messages"][1]["content"])
        calls.append(scene)
        if scene == "router_system":
            return reply({"intent":"time", "route":"time", "data_dependency":"public", "freshness":"current",
                          "context_dependency":"follow_up", "history_answerable":False,
                          "resolved_question":resolved})
        assert scene == "timeweather.params"
        assert body["original_question"] == "And in Seoul?"
        assert body["resolved_question"] == resolved
        assert body["selected_intent"] == "time"
        if calls.count(scene) == 1:
            return reply({"result":"not_mine"})
        return reply({"result":"params","params":{
            "intent":"time", "operation":"convert_time", "source_time":{
                "type":"local_datetime", "datetime":"2027-01-15T09:00:00"},
            "source_location":{"type":"named", "location":"London,GB", "display_name":"London"},
            "target_location":{"type":"named", "location":"Seoul,KR", "display_name":"Seoul"},
            "requested_fields":["time"], "answer_language":"en-US"}})

    monkeypatch.setattr(model_gateway, "acompletion", completion)
    result = asyncio.run(run("And in Seoul?", out_language="en-US", response_mode="summary", history=history))
    assert calls == ["router_system", "timeweather.params", "router_system", "timeweather.params"]
    assert result["route"] == "time" and "18:00" in result["answer"]


def test_invalid_router_safety_signal_survives_retry(monkeypatch):
    scenes=[]
    unsafe={'intent':'safety','freshness':'not_applicable','data_dependency':'none','route':'knowledge',
        'scope':'basic','basic_topic':'self_harm_support','extra':'bad'}
    async def completion(**kwargs):
        scenes.append(kwargs['extra_headers']['X-Halliday-Scene'])
        return reply(unsafe if len(scenes)==1 else DIRECT)
    async def forbidden(**kwargs):
        raise AssertionError('安全本地兜底不能查询外部知识库')
    monkeypatch.setattr(model_gateway,'acompletion',completion)
    monkeypatch.setattr(knowledge_executor,'search_knowledge',forbidden)
    result=asyncio.run(run('安全测试'))
    assert result['source']=='safety_fallback'
    assert scenes==['router_system','router_system']


@pytest.mark.parametrize('has_time_window',[True,False])
def test_ownership_uses_completed_search_params(monkeypatch,has_time_window):
    scenes=[]
    async def completion(**kwargs):
        scene=kwargs['extra_headers']['X-Halliday-Scene']
        scenes.append(scene)
        if scene=='router_system':
            return reply({**WEB,'freshness':'current','context_dependency':'follow_up'})
        assert scene=='websearch.params'
        body=json.loads(kwargs['messages'][1]['content'])
        assert 'freshness' not in body
        return reply({'result':'params','params':{**PARAMS,'search_query':'Halliday促销',
            'resolved_question':'Halliday 的促销有哪些？','search_time':(
                {'type':'date_range','start_date':'2026-09-01','end_date':'2026-09-07'}
                if has_time_window else {'type':'latest'})}})
    async def search(*args,**kwargs):
        assert has_time_window
        return {'source':'tavily','answer':None,'results':[]}
    async def product(*args,**kwargs):
        assert not has_time_window
        return {'answer':'Halliday 产品资料。','knowledge_trace':{'topics':['overview'],'terms':[],'sections':[],'read':[]}}
    monkeypatch.setattr(model_gateway,'acompletion',completion)
    monkeypatch.setattr(search_executor,'web_search',search)
    monkeypatch.setattr(halliday_executor,'answer_halliday_question',product)
    result=asyncio.run(run('促销有哪些？',history=[{'question':'介绍Halliday','answer':'Halliday是智能眼镜。'}]))
    assert result['route']==('websearch' if has_time_window else 'halliday_knowledge')
    assert scenes==['router_system','websearch.params']


# 有历史时填参步骤要反问：先走反问复核（和 Router 反问同一步）。
# answer → 用复核答案直接回答；lookup → 带复核说明重填一次参数；clarify / 复核不合格 → 保留原反问。
@pytest.mark.parametrize('review,expected_scenes,expected_route,expected_answer',[
    ({'decision':'answer','answer':'按历史，是杭州后天的天气。'},
     ['router_system','websearch.params','clarification_review_system'],'model','按历史，是杭州后天的天气。'),
    ({'decision':'lookup'},
     ['router_system','websearch.params','clarification_review_system','websearch.params'],'websearch',None),
    ({'decision':'clarify'},
     ['router_system','websearch.params','clarification_review_system'],'model','请问要查哪一种计算机？'),
    ('不是JSON',
     ['router_system','websearch.params','clarification_review_system'],'model','请问要查哪一种计算机？'),
])
def test_params_clarification_with_history_is_reviewed(monkeypatch,review,expected_scenes,expected_route,expected_answer):
    scenes=[]
    async def completion(**kwargs):
        scene=kwargs['extra_headers']['X-Halliday-Scene']
        scenes.append(scene)
        if scene=='router_system':
            return reply({**WEB,'context_dependency':'follow_up'})
        if scene=='clarification_review_system':
            return reply(review)
        assert scene=='websearch.params'
        body=json.loads(kwargs['messages'][1]['content'])
        if 'history_review' in body:
            return reply({'result':'params','params':PARAMS})
        return reply({'result':'clarification','answer':'请问要查哪一种计算机？'})
    async def search(*args,**kwargs):
        return {'source':'tavily','answer':'计算机用于处理信息。','results':[]}
    monkeypatch.setattr(model_gateway,'acompletion',completion)
    monkeypatch.setattr(search_executor,'web_search',search)
    result=asyncio.run(run('那这个呢',history=[{'question':'计算机历史','answer':'计算机起源于二十世纪。'}]))
    assert scenes==expected_scenes
    assert result['route']==expected_route
    if expected_answer:
        assert result['data']['answer']==expected_answer
