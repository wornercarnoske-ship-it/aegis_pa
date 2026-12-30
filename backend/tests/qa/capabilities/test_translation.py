# 翻译终态不回翻；翻译一步失败继续返回依赖错误。阶段 C 起 Router 只给目标语种，译文都由翻译一步写。
import asyncio
from dataclasses import replace
import pytest
from aegis_pa.qa.capabilities.translation.capability import TranslationCapability
from aegis_pa.qa.capabilities.translation import executor
from aegis_pa.qa.capabilities.translation.tool import tool_spec
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.service.model_gateway import ModelContentError

PARAMS = {'target_language':'en-US'}


def test_terminal_translation_skips_final_model(capability_request, monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError('终态译文不应再调用模型')
    monkeypatch.setattr(postprocess,'translate',forbidden)
    calls = []
    async def translate(rid, query, history, target_language, *args, **kwargs):
        # 没有历史也走翻译一步，历史传空列表。
        calls.append((history, target_language))
        return 'Hello.', True
    monkeypatch.setattr(executor,'_translate_with_history',translate)
    result = asyncio.run(TranslationCapability().run(PARAMS,capability_request))
    assert calls == [([], 'en-US')]
    assert result.answer == 'Hello.'
    assert result.out_language == 'zh-CN'
    assert tool_spec(TranslationCapability())['name'] == 'translation'


def test_missing_material_clarifies_and_history_failure_propagates(capability_request, monkeypatch):
    request = replace(capability_request, history=[{'question':'翻译','answer':'请提供原文。'}])
    async def missing(*args, **kwargs):
        return '请提供要翻译的原文。', False
    final_calls=[]
    async def finalize(text,*args,**kwargs):
        final_calls.append(text)
        return text
    monkeypatch.setattr(executor,'_translate_with_history',missing)
    monkeypatch.setattr(postprocess,'translate',finalize)
    result = asyncio.run(TranslationCapability().run(PARAMS,request))
    assert result.answer == '请提供要翻译的原文。'
    assert len(final_calls)==0
    async def broken(*args, **kwargs):
        raise ModelContentError('bad history translation')
    monkeypatch.setattr(executor,'_translate_with_history',broken)
    with pytest.raises(ModelContentError):
        asyncio.run(TranslationCapability().run(PARAMS,request))
