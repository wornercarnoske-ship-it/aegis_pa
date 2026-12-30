"""公共收尾与纯翻译合同；全部模型调用均为本地替身。"""
import asyncio
import json
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from aegis_pa.qa.capabilities.base import ExecutionResult, SummaryResult
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.capabilities.common import translate as translator
from aegis_pa.qa.capabilities.common.answer_text import answer_char_limit
from aegis_pa.qa.capabilities.common.language import LanguageObservation
from aegis_pa.qa.capabilities.common.text_protection import failure_answer, protect_text, _FAILURE, _SERVICE_FAILURE
from aegis_pa.qa.capabilities.knowledge_base.fallbacks import _FIXED_BASIC_FALLBACKS, _BASIC_INVALID_ARGS_ANSWERS, _BASIC_UNAVAILABLE_ANSWERS
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.config import settings
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelCallContext, ModelServiceError, ModelContentError
from qa.capabilities.test_timeweather import request

EN = 'The Earth revolves around the Sun and completes one revolution in a year.'
ZH = '地球绕太阳公转，完成一圈约需一年。'
LANGUAGES = ['zh-CN','en-US','es-US','ja-JP','ko-KR','fr-FR','de-DE','pt-BR','ru-RU','ar-SA']


@pytest.fixture(autouse=True)
def local_checks(monkeypatch):
    monkeypatch.setattr(settings, 'LANGUAGE_OBSERVATION_ENABLED', False)
    async def check(rid, text, target, **kwargs):
        # 流程用例明确控制检测结果；识别器准确性在其独立测试中验证。
        mismatch = text == EN and target == 'zh-CN' or text == ZH and target == 'en-US'
        return LanguageObservation('mismatch' if mismatch else 'unknown', target)
    monkeypatch.setattr(postprocess, 'check_answer_language', check)
    monkeypatch.setattr(translator, 'check_answer_language', check)


def complete(monkeypatch, outputs):
    calls = []
    async def call(**kwargs):
        calls.append(kwargs)
        value = outputs[len(calls)-1]
        if isinstance(value, BaseException):
            raise value
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=value))],
                               _hidden_params={'resolved_model':'resolved-test-model'})
    monkeypatch.setattr(model_gateway, 'acompletion', call)
    return calls


def finish(answer=ZH, *, language='zh-CN', **summary):
    return asyncio.run(postprocess.finish(SummaryResult(answer=answer, **summary),
        ExecutionResult('model','router_model',{'evidence':'kept'}),
        replace(request(), response_mode="summary", processing_language=language)))


@pytest.mark.parametrize('text', [ZH, 'OK.', 'Halliday.', '42.'])
def test_match_and_unknown_skip_translation(monkeypatch, text):
    calls = complete(monkeypatch, [])
    assert finish(text)['answer'] == text
    assert not calls


def test_mismatch_translates_once_without_compression(monkeypatch):
    calls = complete(monkeypatch, [ZH])
    assert finish(EN)['answer'] == ZH
    assert len(calls) == 1
    kwargs = calls[0]
    assert 'model' not in kwargs
    assert kwargs['extra_headers']['X-Halliday-Scene'] == 'qa.translation'
    assert 'X-Halliday-Routing-Fixed' not in kwargs['extra_headers']
    assert json.loads(kwargs['messages'][1]['content']) == {'target_language':'zh-CN','text':EN}
    assert '不压缩' in kwargs['messages'][0]['content']


@pytest.mark.parametrize('bad,reason', [(EN,'language'), ('哈雷迪公司的产品。','halliday'), ('中文正文。','protected'), ('','language')])
def test_failed_check_retries_once_with_reason(monkeypatch, bad, reason, caplog):
    protected = {'⟦QA_test⟧':'固定医疗提醒。'} if reason == 'protected' else {}
    source = EN + (' Halliday' if reason == 'halliday' else '') + (' ⟦QA_test⟧' if protected else '')
    good = ZH + (' Halliday' if reason == 'halliday' else '') + (' ⟦QA_test⟧' if protected else '')
    calls = complete(monkeypatch, [bad, good])
    with caplog.at_level(logging.INFO):
        result = asyncio.run(translator.translate(source, 'zh-CN', context=None, protected=protected))
    assert result == good.replace('⟦QA_test⟧','固定医疗提醒。')
    assert len(calls) == 2
    payload = json.loads(calls[1]['messages'][1]['content'])
    assert payload['text'] == source and payload['reason'] == reason and payload['previous_answer'] == bad
    assert '实际模型=resolved-test-model' in caplog.text
    assert source not in caplog.text


@pytest.mark.parametrize('language', LANGUAGES)
def test_two_failures_return_localized_service_prompt(monkeypatch, language):
    # 由 Halliday 丢失稳定制造两次不合格，不依赖识别器打分。
    calls = complete(monkeypatch, ['不含品牌的内容。']*2)
    async def mismatch(*args, **kwargs):
        return LanguageObservation('mismatch', language)
    monkeypatch.setattr(postprocess, 'already_in_target_language', lambda *args: False)
    monkeypatch.setattr(postprocess, 'check_answer_language', mismatch)
    result = finish('Halliday original.', language=language)
    assert result['answer'] == failure_answer(language, service=True)
    assert result['degraded'] and result['degraded_reason'] == 'translation_check_failed'
    assert result['source'] == 'summary_finalization_fallback'
    assert result['data'] == {'evidence':'kept'} and len(calls) == 2


@pytest.mark.parametrize('budgets,outputs,expected_calls', [([2999],[],0), ([3000,3000,2999],[EN],1), ([3000,3000,3000],[EN,ZH],2)])
def test_budget_checked_before_each_translation(monkeypatch, budgets, outputs, expected_calls):
    values = iter(budgets)
    monkeypatch.setattr(translator, 'remaining_budget_ms', lambda: next(values))
    # EN 明确通过前置廉价检查以外的检测；首次返 EN 时用 language 原因重试。
    calls = complete(monkeypatch, outputs)
    result = finish(EN)
    assert len(calls) == expected_calls
    if expected_calls < 2:
        assert result['degraded_reason'] == 'translation_budget_exhausted'
    else:
        assert result['answer'] == ZH


def test_blank_translation_never_calls_model(monkeypatch):
    calls = complete(monkeypatch, [])
    assert asyncio.run(translator.translate('  ', 'zh-CN', context=None, protected={})) is None
    assert not calls


@pytest.mark.parametrize('error', [ModelServiceError(503,'service','unavailable','test'), ModelContentError('test')])
def test_model_failure_is_localized(monkeypatch, error):
    outputs = [error] if isinstance(error, ModelServiceError) else [error, error]
    calls = complete(monkeypatch, outputs)
    result = finish(EN)
    assert result['degraded_reason'] == 'translation_check_failed'
    assert len(calls) == len(outputs)


def test_timeout_propagates(monkeypatch):
    complete(monkeypatch, [ModelServiceError(504,'timeout','timeout','test')])
    with pytest.raises(ModelServiceError) as caught:
        finish(EN)
    assert caught.value.status_code == 504


def test_long_answer_kept_and_logged(monkeypatch, caplog):
    # 本用例检查开关关闭时“超长完整交付”；开关打开时的截短见 test_answer_truncate.py。
    monkeypatch.setattr(settings, "ANSWER_TRUNCATE_ENABLED", False)
    calls = complete(monkeypatch, [])
    text = ZH * 20
    with caplog.at_level(logging.INFO):
        assert finish(text)['answer'] == text
    assert not calls and '超长=是' in caplog.text and '上限=150' in caplog.text
    assert text not in caplog.text


def test_translated_long_answer_is_kept(monkeypatch):
    # 本用例检查开关关闭时“超长完整交付”；开关打开时的截短见 test_answer_truncate.py。
    monkeypatch.setattr(settings, "ANSWER_TRUNCATE_ENABLED", False)
    complete(monkeypatch, [ZH*20])
    assert finish(EN)['answer'] == ZH*20


def test_medical_tokens_restored_without_model(monkeypatch):
    protected = {}
    token = protect_text('仅供参考，不能替代医生诊疗。', protected)
    calls = complete(monkeypatch, [])
    assert finish(ZH+' '+token, protected=protected)['answer'] == ZH+' 仅供参考，不能替代医生诊疗。'
    assert not calls


def test_medical_notice_does_not_hide_wrong_body(monkeypatch):
    token = '⟦QA_notice⟧'
    protected = {token:'仅供参考，不能替代医生诊疗。'}
    async def check(*args, **kwargs):
        return LanguageObservation('mismatch','zh')
    monkeypatch.setattr(postprocess,'check_answer_language',check)
    calls = complete(monkeypatch,[ZH+' '+token])
    result = finish(EN+' '+token, protected=protected)
    assert len(calls)==1 and result['answer'] == ZH+' '+protected[token]


@pytest.mark.parametrize('options', [{'fixed_answer':True}, {'answer_form':'target_text_only','answer_language':'en-US'}])
def test_fixed_and_explicit_translation_skip_language_gate(monkeypatch, options):
    calls = complete(monkeypatch, [])
    assert finish(EN*10, **options)['answer'] == EN*10
    assert not calls


def test_raw_skips_finalization(monkeypatch):
    calls = complete(monkeypatch, [])
    data = {'answer':EN}
    result = asyncio.run(postprocess.finish(SummaryResult(), ExecutionResult('model','router_model',data),
        replace(request(), response_mode='raw')))
    assert result['data'] == data and result['answer'] is None and not calls


def test_callbacks_and_observation_still_apply(monkeypatch):
    seen = []
    monkeypatch.setattr(settings,'LANGUAGE_OBSERVATION_ENABLED',True)
    monkeypatch.setattr(postprocess,'observe_answer_language',lambda *args,**kwargs:seen.append(args))
    result = finish(ZH, final_transform=lambda text:text+'完成。', post_checks=(lambda text: None,))
    assert seen[0][1] == result['answer'] == ZH+'完成。'
    assert finish(ZH, post_checks=(lambda text:'weather_location_conflict',))['degraded']


@pytest.mark.parametrize('path', ['chat/prompts/answer.md','halliday/prompts/answer.md','websearch/native/prompts/summary.md'])
def test_answer_prompts_share_length_rules(path):
    base = Path(__file__).resolve().parents[2] / "src/aegis_pa/qa/capabilities"
    rules = load_prompt(base / "common/prompts/length_rules.md")
    prompt = load_prompt(base / path)
    assert rules in prompt and '{{LENGTH_RULES}}' not in prompt


@pytest.mark.parametrize('language', LANGUAGES)
def test_localized_copy_is_complete(language):
    code = language.split('-')[0]
    assert len(_FAILURE[code]) == 3 and _SERVICE_FAILURE[code]
    assert _BASIC_INVALID_ARGS_ANSWERS[language] and _BASIC_UNAVAILABLE_ANSWERS[language]
    from aegis_pa.qa.capabilities.knowledge_base.fallbacks import _fixed_basic_fallback
    for topic, item in _FIXED_BASIC_FALLBACKS.items():
        assert item['answers'][language]
        fixed = _fixed_basic_fallback({"scope": "basic", "topic": topic}, language)
        assert fixed["answer"] == item["answers"][language]
        assert fixed["answer_lang"] == language


def test_length_settings_are_single_source(monkeypatch):
    monkeypatch.setattr(settings, 'ANSWER_CHARS_CJK', 170)
    monkeypatch.setattr(settings, 'ANSWER_CHARS_OTHER', 280)
    for language in LANGUAGES:
        assert answer_char_limit(language) == (170 if language[:2] in {'zh','ja','ko'} else 280)


@pytest.mark.parametrize('language', ['zh-CN','en-US'])
def test_answer_model_inputs_use_configured_length(monkeypatch, language):
    from aegis_pa.qa.capabilities.chat import executor as chat
    from aegis_pa.qa.capabilities.chat.schema import ChatParams
    from aegis_pa.qa.capabilities.chat.summarizer import medical_notices
    from aegis_pa.qa.capabilities.halliday import executor as product
    monkeypatch.setattr(settings,'ANSWER_CHARS_CJK',175)
    monkeypatch.setattr(settings,'ANSWER_CHARS_OTHER',290)
    calls = complete(monkeypatch, [json.dumps({'answer':ZH}), ZH])
    req = replace(request(), processing_language=language)
    asyncio.run(chat.run(ChatParams(answer_form='direct'), req))
    body = json.loads(calls[0]['messages'][1]['content'])
    limit = answer_char_limit(language)
    assert body['max_chars'] == limit
    assert body['medical_max_chars']['medical_reference'] == limit - sum(
        len(text)+1 for text in medical_notices('medical_reference',language))
    asyncio.run(product._ask({'question':'test'}, language, None))
    assert json.loads(calls[1]['messages'][1]['content'])['max_chars'] == limit


@pytest.mark.parametrize('language', LANGUAGES)
def test_medical_failure_copy_uses_output_language(language):
    from aegis_pa.qa.capabilities.chat import summarizer
    item = asyncio.run(summarizer.summarize(ExecutionResult('model','router_model',{},
        {'ready_answer':'','answer_form':'medical_emergency'}),
        replace(request(),processing_language=language)))
    reference, emergency = summarizer._MEDICAL_NOTICES[language[:2]]
    assert item.fallback_answer == ' '.join([emergency,failure_answer(language),reference])


@pytest.mark.parametrize('language', LANGUAGES)
def test_fixed_fallback_is_localized_without_translation(monkeypatch, language):
    from aegis_pa.qa.capabilities.knowledge_base.capability import KnowledgeBaseCapability
    monkeypatch.setattr(settings,'KB_ENABLED',False)
    calls = complete(monkeypatch, [])
    req = replace(request(),response_mode='summary',processing_language=language)
    result = asyncio.run(KnowledgeBaseCapability().run(
        {'scope':'basic','topic':'self_harm_support','language':language},req))
    assert result.answer == _FIXED_BASIC_FALLBACKS['self_harm_support']['answers'][language]
    assert not calls and not result.degraded


def test_finish_logs_retry_and_never_makes_third_call(monkeypatch, caplog):
    calls = complete(monkeypatch,[EN,ZH])
    with caplog.at_level(logging.INFO):
        result = finish(EN)
    assert result['answer']==ZH and len(calls)==2
    assert '翻译=qwen_retry' in caplog.text
    assert '第3次' not in caplog.text


def test_known_english_source_cannot_pass_as_a_czech_time_translation(monkeypatch):
    from aegis_pa.qa.capabilities.common.language import LanguageObservation
    from aegis_pa.qa.capabilities.common.translate import _check

    async def observe(*args, **kwargs):
        return LanguageObservation("match", "cs", "en", confidence=0.106, target_confidence=0.006)

    monkeypatch.setattr("aegis_pa.qa.capabilities.common.translate.check_answer_language", observe)
    result = asyncio.run(_check("Now is 19:56 in Tokyo.", "It is now 19:56 in Tokyo.",
                                "cs-CZ", {}, "test", source_language="en"))
    assert result == (None, "source_language_retained")
