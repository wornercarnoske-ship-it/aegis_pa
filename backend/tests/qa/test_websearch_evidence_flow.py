from aegis_pa.qa.config import settings
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from aegis_pa.qa.capabilities.base import ExecutionResult
from aegis_pa.qa.capabilities.common.postprocess import finish
from aegis_pa.qa.capabilities.websearch.native import executor, service, summarizer, tavily
from aegis_pa.qa.capabilities.websearch.capability import WebSearchCapability
from aegis_pa.qa.capabilities.websearch.native.evidence import pack_evidence
from aegis_pa.qa.capabilities.websearch.native.schema import WebSearchParams
from aegis_pa.qa.service.model_gateway import ModelContentError, ModelServiceError
from aegis_pa.qa.service import stream_events
from qa.capabilities.test_timeweather import request as make_request


def request(**changes):
    return replace(make_request(), **{"question": "Aero X普通使用和开启显示续航分别多久？",
                                      "response_mode": "summary", **changes})


def evidence(text="Aero X standard use: 8 hours.", url="https://specs.example/x"):
    return {"url": url, "title": "Aero X", "snippet": text, "score": .31}


def execution(rows=None):
    pack = pack_evidence([evidence()] if rows is None else rows)
    return ExecutionResult("websearch", "tavily", pack.results, {
        "evidence_mode": True, "archive": pack.archive, "search_query": "Aero X battery",
        "search_period": {"type": "latest", "as_of": "2026-10-25T12:00:00+08:00"},
        "finish_question": "Aero X普通使用和开启显示续航分别多久？", "required_entity_terms": ["Aero X"],
    })


def review(action="answer", *, final=False, empty=False):
    claims = [] if empty else [{"text": "Aero X普通使用续航8小时。", "evidence": [
        {"source_id": "S1", "block_id": "P1"}]}]
    if final:
        claims.append({"text": "开启显示时续航2小时。", "evidence": [
            {"source_id": "S1", "block_id": "P2"}]})
    # 直接交卷时不带缺项：列了缺项又有时间，程序会强制补查一次。
    return {"action": action, "claims": claims, "missing": [] if final or action == "answer" else ["开启显示续航"],
            "limitation": "暂时无法确认。" if empty else "",
            "extract_source_ids": ["S1"] if action == "extract" else [],
            "search_query": "Aero X display battery duration" if action == "search" else None}


def gateway(monkeypatch, outputs):
    calls = []

    async def complete(**kwargs):
        assert kwargs["response_format"] == {"type": "json_object"}
        assert kwargs["extra_headers"]["X-Halliday-Scene"] == "websearch_summary_system"
        calls.append(json.loads(kwargs["messages"][1]["content"]))
        value = outputs[len(calls) - 1]
        if isinstance(value, BaseException):
            raise value
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)))])

    monkeypatch.setattr(summarizer.model_gateway, "acompletion", complete)
    return calls


def test_C01_direct_one_review_no_extra_requests(monkeypatch):
    calls = gateway(monkeypatch, [review()])
    async def forbidden(*args, **kwargs):
        pytest.fail("direct answer must not supplement")
    monkeypatch.setattr(summarizer, "web_search", forbidden)
    monkeypatch.setattr(tavily, "extract", forbidden)
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert len(calls) == 1
    assert calls[0]["max_chars"] == 150
    assert result.answer == "Aero X普通使用续航8小时。"
    assert calls[0]["results"][0]["url"] == "https://specs.example/x"
    assert calls[0]["results"][0]["score"] == .31
    assert "snippet" not in calls[0]["results"][0]
    assert calls[0]["results"][0]["evidence_blocks"] == [
        {"block_id":"P1", "text":"Aero X standard use: 8 hours."}]


@pytest.mark.parametrize("action", ["search", "extract"])
@pytest.mark.parametrize("outcome", ["success", "empty", "error"])
def test_C02_C03_exactly_one_supplement_then_final(monkeypatch, action, outcome):
    monkeypatch.setattr(summarizer.settings, "TAVILY_API_KEY", "test-placeholder")
    outputs = [review(action), review(final=outcome == "success")]
    calls = gateway(monkeypatch, outputs)
    external = []
    async def supplement(*args, **kwargs):
        external.append((args, kwargs))
        if outcome == "error":
            raise RuntimeError("test-sentinel")
        return {"results": [evidence("Aero X display use: 2 hours.")] if outcome == "success" else []}
    monkeypatch.setattr(summarizer, "web_search", supplement)
    monkeypatch.setattr(tavily, "extract", supplement)
    result = asyncio.run(summarizer.summarize(execution(), request(provider="tavily")))
    assert len(external) == 1 and [c["phase"] for c in calls] == ["initial", "final"]
    assert calls[1]["allowed_actions"] == ["answer"]
    assert not result.degraded_reason
    assert ("2小时" in result.answer) == (outcome == "success")
    args, kwargs = external[0]
    if action == "search":
        assert kwargs["search_period"] == execution().summary_options["search_period"]
        assert kwargs["provider"] == "tavily" and kwargs["evidence_mode"] is True
        assert "include_domains" not in kwargs and "result_filter" not in kwargs
    else:
        assert args[0] == ["https://specs.example/x"]
        assert "开启显示续航" in args[1] and kwargs["timeout"] > 0


@pytest.mark.parametrize("added", [False, True])
def test_C09_final_failure_fallback_only_without_new_evidence(monkeypatch, added):
    calls = gateway(monkeypatch, [review("search"), ModelContentError("final invalid"),
                                  ModelContentError("final invalid")])
    async def supplement(*args, **kwargs):
        return {"results": [evidence("Aero X standard use: 6 hours.")] if added else []}
    monkeypatch.setattr(summarizer, "web_search", supplement)
    if added:
        with pytest.raises(ModelContentError):
            asyncio.run(summarizer.summarize(execution(), request()))
    else:
        async def run():
            req, hit = request(), execution()
            summary = await summarizer.summarize(hit, req)
            return await finish(summary, hit, req, WebSearchCapability.postprocess)
        response = asyncio.run(run())
        assert response["answer"].startswith("Aero X普通使用续航8小时。")
        assert "尚未确认" not in response["answer"] and not response.get("degraded")
        assert all(word not in response["answer"] for word in ("失败", "降级", "final invalid"))
    assert len(calls) == 3


@pytest.mark.parametrize("budget,expected", [(6999, 0), (7000, 1)])
def test_C06_budget_boundary(monkeypatch, budget, expected):
    calls = gateway(monkeypatch, [review("search"), review()])
    monkeypatch.setattr(summarizer, "remaining_budget_ms", lambda: budget)
    external = []
    async def supplement(*args, **kwargs):
        external.append(kwargs)
        return {"results": []}
    monkeypatch.setattr(summarizer, "web_search", supplement)
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert len(external) == expected and len(calls) == expected + 1
    assert result.answer == "Aero X普通使用续航8小时。"


@pytest.mark.parametrize("failure", [ModelServiceError(504,"timeout","MODEL_TOTAL_TIMEOUT","timeout"), asyncio.CancelledError()])
def test_C08_timeout_and_cancel_do_not_supplement(monkeypatch, failure):
    calls = []
    async def fail(**kwargs):
        calls.append(kwargs)
        raise failure
    monkeypatch.setattr(summarizer.model_gateway, "acompletion", fail)
    with pytest.raises(type(failure)):
        asyncio.run(summarizer.summarize(execution(), request()))
    assert len(calls) == 1


def test_C11_empty_initial_must_search_when_budget_allows(monkeypatch):
    calls = gateway(monkeypatch, [review("search", empty=True), review(empty=True)])
    external = []
    async def supplement(*args, **kwargs):
        external.append(args)
        return {"results": []}
    monkeypatch.setattr(summarizer, "web_search", supplement)
    result = asyncio.run(summarizer.summarize(execution([]), request()))
    assert calls[0]["must_search"] is True and len(external) == 1
    assert result.answer == "暂时无法确认。"


@pytest.mark.parametrize("summary_mode", [True, False])
def test_A05_A09_executor_retains_urls_only_for_internal_evidence(monkeypatch, summary_mode):
    captured = []
    async def search(*args, **kwargs):
        captured.append(kwargs)
        return {"source": "tavily", "answer": "provider answer", "results": [evidence()]}
    monkeypatch.setattr(executor, "web_search", search)
    params = WebSearchParams(search_query="Aero X battery", resolved_question="Aero X续航", required_entity_terms=["Aero X"],
                             search_topics=["general"], search_time={"type":"latest"}, require_sources=False)
    req = request(response_mode="summary" if summary_mode else "raw", websearch_need_url=False)
    result = asyncio.run(executor.run(params, req))
    assert ("url" in result.data[0]) == summary_mode
    if summary_mode:
        assert captured[0]["evidence_mode"] is True and captured[0]["num"] == 5
        assert "result_filter" not in captured[0] and "include_domains" not in captured[0]
        assert result.summary_options.get("ready_answer") is None
    else:
        assert "evidence_mode" not in captured[0] and "result_filter" in captured[0]


@pytest.mark.parametrize("topic,mode,time_type,expected_news", [
    ("general", "summary", "latest", False),
    ("technology_news", "summary", "latest", True),
    ("general", "raw", "latest", False),
    ("technology_news", "raw", "relative_days", True),
    ("stock_quote", "raw", "relative_days", False),
])
def test_all_searches_share_status_without_changing_search_kind(
    monkeypatch, topic, mode, time_type, expected_news,
):
    captured = []

    async def search(*args, **kwargs):
        captured.append(kwargs)
        return {"source": "tavily", "answer": "provider answer", "results": [evidence()]}

    monkeypatch.setattr(executor, "web_search", search)
    params = WebSearchParams(
        search_query="Aero X battery", resolved_question="Aero X续航",
        required_entity_terms=["Aero X"], search_topics=[topic],
        search_time=({"type": "relative_days", "day_offset": -2, "day_count": 3}
                     if time_type == "relative_days" else {"type": "latest"}),
        require_sources=False,
    )

    async def run():
        channel = stream_events.open_channel()
        await executor.run(params, request(response_mode=mode, websearch_need_url=False))
        return [channel.queue.get_nowait() for _ in range(channel.queue.qsize())]

    assert asyncio.run(run()) == [{"type": "status", "route": "websearch", "task": "news"}]
    assert len(captured) == 1
    assert captured[0].get("news") is expected_news
    assert "grounded" not in captured[0]


def test_A03_A10_single_latest_ignores_provider_answer(monkeypatch):
    calls = []
    async def provider(*args, **kwargs):
        calls.append(kwargs)
        return {"answer": "99 hours", "results": [evidence("x" * 700 + " display 2 hours.")]}
    monkeypatch.setitem(service.PROVIDERS, "tavily", provider)
    result = asyncio.run(service.web_search("q", provider="tavily", evidence_mode=True,
                                           search_period={"type":"latest"}))
    assert len(calls) == 1 and "news" not in calls[0]
    assert calls[0]["evidence_mode"] is True and result["answer"] is None
    assert "display 2 hours" in result["results"][0]["snippet"]


@pytest.mark.parametrize('second', ['Aero X普通使用8小时，显示开启2小时。', 'Aero X普通使用80小时，显示开启2小时。'])
def test_D08_translation_does_not_add_numeric_checks(monkeypatch,second):
    from aegis_pa.qa.capabilities.common import postprocess
    english='Aero X provides 8 hours in standard use and 2 hours with display enabled.'
    raw=review()
    raw.update(claims=[{'text':english,'evidence':[{'source_id':'S1',"block_id": "P1"},{'source_id':'S1',"block_id": "P1"}]}],missing=[],limitation='')
    gateway(monkeypatch,[raw])
    calls=[]
    async def translate(text,*args,**kwargs):
        calls.append(kwargs)
        assert text==english
        return second
    monkeypatch.setattr(postprocess,'translate',translate)
    async def run():
        req,hit=request(),execution([evidence('Aero X standard use: 8 hours. Aero X display use: 2 hours.')])
        summary=await summarizer.summarize(hit,req)
        return await finish(summary,hit,req,WebSearchCapability.postprocess)
    result=asyncio.run(run())
    assert len(calls)==1 and calls[0]['protected']=={}
    assert result['answer']==second and not result.get('degraded')


def test_D08_long_complete_target_answer_delivered_without_translation(monkeypatch):
    # 本用例检查开关关闭时“超长完整交付”；开关打开时的截短见 test_answer_truncate.py。
    monkeypatch.setattr(settings, "ANSWER_TRUNCATE_ENABLED", False)
    text='Aero X普通使用续航8小时，开启显示时续航2小时。'+'需保持相同型号、软件版本和使用条件才能比较。'*10
    raw=review();raw.update(claims=[{'text':text,'evidence':[{'source_id':'S1',"block_id": "P1"},{'source_id':'S1',"block_id": "P1"}]}],missing=[],limitation='')
    calls=gateway(monkeypatch,[raw])
    async def run():
        req,hit=request(),execution([evidence('Aero X standard use: 8 hours. Aero X display use: 2 hours.')])
        summary=await summarizer.summarize(hit,req)
        return await finish(summary,hit,req,WebSearchCapability.postprocess)
    result=asyncio.run(run())
    assert len(text)>130 and result['answer']==text and len(calls)==1


@pytest.mark.parametrize('language,text', [
    ('zh-CN','Aero X普通使用续航8小时，开启显示时续航2小时。'),
    ('en-US','The Aero X lasts for 8 hours in standard use and for 2 hours with its display enabled.'),
    ('es-US','Las gafas Aero X duran 8 horas en uso normal y 2 horas con la pantalla encendida.'),
    ('ja-JP','Aero Xのバッテリーは通常使用で8時間、ディスプレイをオンにすると2時間持ちます。'),
    ('ko-KR','Aero X의 배터리는 일반 사용 시 8시간, 디스플레이를 켜면 2시간 사용할 수 있습니다.'),
    ('fr-FR','Les lunettes Aero X offrent une autonomie de 8 heures en utilisation normale et de 2 heures avec leur écran allumé.'),
    ('de-DE','Die Aero X hält bei normaler Nutzung 8 Stunden und bei eingeschaltetem Display 2 Stunden durch.'),
    ('pt-BR','Os óculos Aero X têm autonomia de 8 horas em uso normal e de 2 horas com a tela ligada.'),
    ('ru-RU','Aero X работает 8 часов в обычном режиме и 2 часа с включённым дисплеем.'),
    ('ar-SA','تعمل نظارة Aero X لمدة 8 ساعات في الاستخدام العادي ولمدة ساعتين عند تشغيل الشاشة.'),
])
def test_D06_ten_languages_direct_no_translation(monkeypatch,language,text):
    from aegis_pa.qa.capabilities.common.language import inspect_answer_language
    async def inspect(rid,answer,target,**kwargs):
        # 用真实离线识别器，只去掉后台进程调度时延；语义正确性另做真实模型验收。
        return inspect_answer_language(answer,target)
    from aegis_pa.qa.capabilities.common import postprocess
    monkeypatch.setattr(postprocess,'check_answer_language',inspect)
    raw=review();raw.update(claims=[{'text':text,'evidence':[{'source_id':'S1',"block_id": "P1"},{'source_id':'S1',"block_id": "P1"}]}],missing=[],limitation='')
    calls=gateway(monkeypatch,[raw])
    async def run():
        req,hit=request(processing_language=language),execution([evidence('Aero X standard use: 8 hours. Aero X display use: 2 hours.')])
        summary=await summarizer.summarize(hit,req)
        return await finish(summary,hit,req,WebSearchCapability.postprocess)
    result=asyncio.run(run())
    assert result['answer']==text and len(calls)==1


def test_C12_concurrent_direct_and_supplement_do_not_share_evidence(monkeypatch):
    seen=[]
    async def complete(**kwargs):
        body=json.loads(kwargs['messages'][1]['content']);seen.append(body)
        await asyncio.sleep(0)
        if body['question']=='Nova续航多久？':
            value={'action':'answer','claims':[{'text':'Nova续航3小时。','evidence':[{'source_id':'S1',"block_id": "P1"}]}],
                   'missing':[],'limitation':'','extract_source_ids':[],'search_query':None}
        else:
            value=review('search') if body['phase']=='initial' else review(final=True)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)))])
    async def supplement(*args,**kwargs):
        await asyncio.sleep(0)
        return {'results':[evidence('Aero X display use: 2 hours.')]}
    monkeypatch.setattr(summarizer.model_gateway,'acompletion',complete)
    monkeypatch.setattr(summarizer,'web_search',supplement)
    nova=execution([evidence('Nova battery: 3 hours.','https://specs.example/nova')])
    nova=replace(nova,summary_options={**nova.summary_options,'search_query':'Nova battery','finish_question':'Nova续航多久？'})
    async def run():
        return await asyncio.gather(summarizer.summarize(execution(),request(rid='a')),
            summarizer.summarize(nova,request(question='Nova续航多久？',finish_question='Nova续航多久？',rid='b')))
    first,second=asyncio.run(run())
    assert '8小时' in first.answer and '2小时' in first.answer and 'Nova' not in first.answer
    assert second.answer=='Nova续航3小时。'
    for body in seen:
        assert body['results'][0]['source_id']=='S1'
        assert ('Nova battery' in body['results'][0]['evidence_blocks'][0]['text'])==(body['question']=='Nova续航多久？')


@pytest.mark.parametrize('provider,configured',[('brave',True),('google',True),(None,False),('tavily',False)])
def test_C04_production_review_disallows_extract_for_provider_or_missing_key(monkeypatch,provider,configured):
    monkeypatch.setattr(summarizer.settings,'TAVILY_API_KEY','fake-key' if configured else '')
    calls=gateway(monkeypatch,[review('extract'),review('extract')])
    async def forbidden(*args,**kwargs):
        pytest.fail('disallowed extract must not reach any HTTP operation')
    monkeypatch.setattr(tavily,'extract',forbidden)
    monkeypatch.setattr(summarizer,'web_search',forbidden)
    # 纠正一次后仍要读页：不发任何读页请求，把它当成直接回答，交付已确认的句子。
    result = asyncio.run(summarizer.summarize(execution(),request(provider=provider)))
    assert 'extract' not in calls[0]['allowed_actions'] and len(calls) == 2
    assert result.answer == "Aero X普通使用续航8小时。"


@pytest.mark.parametrize("kind", ["unknown_source", "unknown_block", "unbacked_claim", "json"])
def test_invalid_output_gets_one_correction_with_same_evidence(monkeypatch, kind):
    bad = review()
    if kind == "unknown_source":
        bad["claims"][0]["evidence"][0]["source_id"] = "S99"
    elif kind == "unknown_block":
        bad["claims"][0]["evidence"][0]["block_id"] = "P99"
    elif kind == "unbacked_claim":
        bad["claims"].append({"text": "尚未确认开启显示续航。", "evidence": []})
    calls = gateway(monkeypatch, ["invalid JSON" if kind == "json" else bad, review()])
    async def forbidden(*args, **kwargs):
        pytest.fail("output correction must not issue web requests")
    monkeypatch.setattr(summarizer, "web_search", forbidden)
    monkeypatch.setattr(tavily, "extract", forbidden)
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert len(calls) == 2 and calls[0] == calls[1]
    assert result.answer == "Aero X普通使用续航8小时。"


def test_correction_cannot_bypass_unknown_source_or_repeat(monkeypatch):
    bad = review()
    bad["claims"][0]["evidence"][0]["source_id"] = "S99"
    calls = gateway(monkeypatch, [bad, bad])
    # 两次都标错出处：这句被删掉，删光了交兜底句，不报502。
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert len(calls) == 2 and result.answer == summarizer._NO_ANSWER["zh-CN"]


@pytest.mark.parametrize("text", ["Aero X续航8小时（尚待核实。", "1. Aero X续航8小时。 2.", "Aero X续航8小时"])
def test_incomplete_answer_enters_same_single_correction(monkeypatch, text):
    bad = review()
    bad["claims"][0]["text"] = text
    bad["missing"], bad["limitation"] = [], ""
    calls = gateway(monkeypatch, [bad, review()])
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert "8小时" in result.answer and len(calls) == 2


@pytest.mark.parametrize("failure", [ModelServiceError(504, "timeout", "MODEL_TOTAL_TIMEOUT", "timeout"),
                                     asyncio.CancelledError()])
def test_correction_timeout_or_cancel_does_not_retry(monkeypatch, failure):
    bad = review()
    bad["claims"][0]["evidence"] = []
    calls = gateway(monkeypatch, [bad, failure])
    with pytest.raises(type(failure)):
        asyncio.run(summarizer.summarize(execution(), request()))
    assert len(calls) == 2


def test_initial_and_final_share_one_correction(monkeypatch):
    bad = review()
    bad["claims"][0]["evidence"] = []
    calls = gateway(monkeypatch, [bad, review("search"), bad])
    async def supplement(*args, **kwargs):
        return {"results": [evidence("Aero X display use: 2 hours.")]}
    monkeypatch.setattr(summarizer, "web_search", supplement)
    # 最终轮已没有纠正机会：没出处的句子直接删掉；有新资料时不回退首轮结论，交兜底句。
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert [c["phase"] for c in calls] == ["initial", "initial", "final"]
    assert result.answer == summarizer._NO_ANSWER["zh-CN"]


def test_final_invalid_output_can_be_corrected_once(monkeypatch):
    bad = review(final=True)
    bad["claims"][1]["evidence"] = []
    calls = gateway(monkeypatch, [review("search"), bad, review(final=True)])
    async def supplement(*args, **kwargs):
        return {"results": [evidence("Aero X display use: 2 hours.")]}
    monkeypatch.setattr(summarizer, "web_search", supplement)
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert "2小时" in result.answer
    assert [c["phase"] for c in calls] == ["initial", "final", "final"]


@pytest.mark.parametrize("remaining", [5000, 5001])
def test_correction_reserves_delivery_time_and_preserves_input(monkeypatch, remaining):
    monkeypatch.setattr(summarizer, "remaining_budget_ms", lambda: remaining)
    calls = []
    async def complete(**kwargs):
        calls.append(kwargs)
        value = review()
        if len(calls) == 1:
            value["claims"][0]["evidence"] = []
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)))])
    monkeypatch.setattr(summarizer.model_gateway, "acompletion", complete)
    if remaining == 5000:
        # 没时间重写：删掉没出处的句子，交兜底句。
        result = asyncio.run(summarizer.summarize(execution(), request()))
        assert len(calls) == 1 and result.answer == summarizer._NO_ANSWER["zh-CN"]
    else:
        result = asyncio.run(summarizer.summarize(execution(), request()))
        assert len(calls) == 2 and "8小时" in result.answer
        assert calls[1]["extra_headers"]["X-Halliday-Deadline-Ms"] == "1"
        assert len(calls[1]["messages"]) == 4
        feedback = json.loads(calls[1]["messages"][-1]["content"])
        assert "evidence" in feedback["error"] and "input_value" not in feedback["error"]


def test_C06_expired_budget_never_reviews_or_supplements(monkeypatch):
    from aegis_pa.qa.service.model_gateway import request_budget
    async def forbidden(**kwargs):
        pytest.fail('expired request must stop before model')
    monkeypatch.setattr(summarizer.model_gateway,'acompletion',forbidden)
    async def run():
        with request_budget(0):
            await summarizer.summarize(execution(),request())
    with pytest.raises(ModelServiceError) as caught:
        asyncio.run(run())
    assert caught.value.status_code==504


def test_C07_supplement_timer_does_not_assume_event_loop_clock_epoch(monkeypatch):
    # loop.time()未承诺与time.monotonic()使用相同原点；业务截止点只传剩余时长。
    monkeypatch.setattr(summarizer,'time',SimpleNamespace(monotonic=lambda:100.0))
    monkeypatch.setattr(summarizer,'remaining_budget_ms',lambda:7000)
    calls=gateway(monkeypatch,[review('search'),review(final=True)])
    async def supplement(*args,**kwargs):
        assert kwargs['deadline']==102.0
        await asyncio.sleep(0)
        return {'results':[evidence('Aero X display use: 2 hours.')]}
    monkeypatch.setattr(summarizer,'web_search',supplement)
    result=asyncio.run(summarizer.summarize(execution(),request()))
    assert len(calls)==2 and '2小时' in result.answer


@pytest.mark.parametrize('requested_sources',[False,True])
@pytest.mark.parametrize('need_url',[False,True])
def test_D07_explicit_sources_and_url_display_are_independent(monkeypatch,requested_sources,need_url):
    async def search(*args,**kwargs):
        return {'source':'tavily','answer':None,'results':[evidence()]}
    monkeypatch.setattr(executor,'web_search',search)
    params=WebSearchParams(search_query='Aero X battery',resolved_question='Aero X续航',required_entity_terms=['Aero X'],
                           search_topics=['general'],search_time={'type':'unrestricted'},require_sources=requested_sources)
    req=request(websearch_need_url=need_url)
    hit=asyncio.run(executor.run(params,req))
    assert hit.summary_options['require_sources']==(requested_sources or need_url)
    calls=gateway(monkeypatch,[review()])
    summary=asyncio.run(summarizer.summarize(hit,req))
    assert 'specs.example' not in summary.answer
    assert calls[0]['results'][0]['url']=='https://specs.example/x'


@pytest.mark.parametrize('text', [
    '根据当前资料，普通使用续航8小时。',
    '根据现有证据，普通使用续航8小时。',
    '资料显示普通使用续航8小时。',
    '本轮资料中未提供显示续航。',
    '由于资料中未包含显示续航，无法确认。',
    '暂时无法确认，缺乏相关发布记录。',
    '未查到开启显示时的续航。',
    '普通使用续航8小时。（specs.example）',
    '普通使用续航8小时，参见https://other.example/specs。',
    'Based on the available evidence, standard use lasts 8 hours.',
])
def test_delivery_rejects_process_narration_and_domains_then_corrects_once(monkeypatch, text):
    bad = review()
    bad['claims'][0]['text'] = 'Aero X普通使用续航8小时。' + text
    calls = gateway(monkeypatch, [bad, review()])
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert len(calls) == 2
    assert result.answer == 'Aero X普通使用续航8小时。'
    assert calls[0]['results'] == calls[1]['results']


def test_invalid_delivery_is_never_cleaned_into_an_unsupported_answer(monkeypatch):
    bad = review()
    bad['claims'][0]['text'] = '根据现有证据，没有发布新产品。'
    calls = gateway(monkeypatch, [bad, bad])
    # 两次都写“根据现有证据”：整句删掉，不会被清洗成“没有发布新产品”交给用户。
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert len(calls) == 2 and result.answer == summarizer._NO_ANSWER["zh-CN"]


def test_answer_about_search_results_is_not_treated_as_retrieval_narration():
    text = 'Search results are ranked using relevance and quality signals.'
    assert summarizer._check_delivery(text, [evidence(text)]) is None


def test_style_correction_cannot_add_unsupported_numbers(monkeypatch):
    bad, changed = review(), review()
    bad['claims'][0]['text'] = '根据现有证据，普通使用续航8小时。'
    changed['claims'][0]['text'] = '普通使用续航8小时，重量206克。'
    gateway(monkeypatch, [bad, changed])
    # 改写新增了“206克”：不采用改写，以第一次为准并删掉违规句。
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert '206' not in result.answer and result.answer == summarizer._NO_ANSWER["zh-CN"]


def test_style_correction_keeps_pending_supplement_and_missing(monkeypatch):
    bad = review('search')
    bad['claims'][0]['text'] = '根据当前资料，Aero X普通使用续航8小时。'
    changed = review()
    changed['missing'] = []
    calls = gateway(monkeypatch, [bad, changed, review()])
    searches = []
    async def supplement(query, **kwargs):
        searches.append(query)
        return {'results': []}
    monkeypatch.setattr(summarizer, 'web_search', supplement)
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert len(calls) == 3 and searches == [bad['search_query']]
    assert result.answer == 'Aero X普通使用续航8小时。'


@pytest.mark.parametrize('inject_domain', [False, True])
def test_translation_preserves_paragraphs_and_checks_delivery(monkeypatch, inject_domain):
    from aegis_pa.qa.capabilities.common import postprocess
    raw = review()
    raw.update(claims=[
        {'text': 'Aero X lasts 8 hours in standard use.', 'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]},
        {'text': 'It weighs 45 grams.', 'evidence': [{'source_id': 'S1', 'block_id': 'P1'}]},
    ], missing=[], limitation='')
    gateway(monkeypatch, [raw])
    translated = 'Aero X普通使用续航8小时。\n\n- 重量45克。'
    calls = []
    async def translate(text, *args, **kwargs):
        calls.append(kwargs)
        assert '\n\n- ' in text
        if inject_domain and len(calls) == 1:
            return translated + '（specs.example）'
        return translated
    monkeypatch.setattr(postprocess, 'translate', translate)
    async def run():
        req, hit = request(), execution([evidence('Aero X standard use: 8 hours. Weight: 45 grams.')])
        summary = await summarizer.summarize(hit, req)
        return await finish(summary, hit, req, WebSearchCapability.postprocess)
    result = asyncio.run(run())
    if inject_domain:
        assert result.get('degraded') and result['source']=='summary_finalization_fallback'
    else:
        # 翻译时要点符号还在；出口去掉 Markdown 符号后，交付的是纯文本（2026-10-29）
        assert result['answer'] == translated.replace('- ', '') and not result.get('degraded')
    assert len(calls) == 1


def test_salvage_drops_only_bad_sentences(monkeypatch):
    # 两次都有一句写了“根据现有证据”：只删这一句，另一句照常交付。
    bad = review(final=True)
    bad["claims"][1]["text"] = "根据现有证据，开启显示时续航2小时。"
    rows = [evidence("Aero X standard use: 8 hours.\n\nDisplay on: 2 hours.")]
    calls = gateway(monkeypatch, [bad, bad])
    result = asyncio.run(summarizer.summarize(execution(rows), request()))
    assert len(calls) == 2 and result.answer == "Aero X普通使用续航8小时。"


def test_missing_items_force_one_supplement(monkeypatch):
    # 模型列了缺项、时间够却想直接交卷：打回一次，第二次改为补搜，补到后作答。
    lazy = review()
    lazy["missing"] = ["开启显示续航"]
    calls = gateway(monkeypatch, [lazy, review("search"), review(final=True)])
    searches = []
    async def supplement(query, **kwargs):
        searches.append(query)
        return {"results": [evidence("Aero X display use: 2 hours.")]}
    monkeypatch.setattr(summarizer, "web_search", supplement)
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert [c["phase"] for c in calls] == ["initial", "initial", "final"] and len(searches) == 1
    assert "2小时" in result.answer


def test_supplement_with_empty_answer_is_not_rejected_as_incomplete(monkeypatch):
    # 补搜请求正文为空是正常的：不能按“残句”打回、浪费唯一的纠正机会。
    search = review("search", empty=True)
    search["limitation"] = ""
    calls = gateway(monkeypatch, [search, review(final=True)])
    async def supplement(query, **kwargs):
        return {"results": [evidence("Aero X display use: 2 hours.")]}
    monkeypatch.setattr(summarizer, "web_search", supplement)
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert [c["phase"] for c in calls] == ["initial", "final"] and "2小时" in result.answer


def test_extra_top_level_fields_are_ignored(monkeypatch):
    # 模型把输入字段抄进输出（omitted_blocks、required_entity_terms）：直接忽略，不打回重写。
    bad = review()
    bad["omitted_blocks"], bad["required_entity_terms"] = 0, ["Aero X"]
    calls = gateway(monkeypatch, [bad])
    result = asyncio.run(summarizer.summarize(execution(), request()))
    assert len(calls) == 1 and result.answer == "Aero X普通使用续航8小时。"


def test_month_numbers_are_not_locked_for_translation(monkeypatch):
    # “10月”翻成英文是 October，数字会消失；月份不上锁，年份、日子和数值照常上锁。
    answer = review()
    answer["claims"][0]["text"] = "1987年10月19日道指单日下跌22.6%。"
    gateway(monkeypatch, [answer])
    result = asyncio.run(summarizer.summarize(execution(), request()))
    locked = set(result.protected.values())
    assert not locked
