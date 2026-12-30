# chat 不新增填参调用；医疗提醒和外语改写继续经过公共出口。
import asyncio
from dataclasses import replace
import pytest
from aegis_pa.qa.capabilities.chat.capability import ChatCapability
from aegis_pa.qa.capabilities.chat import executor
from aegis_pa.qa.capabilities.chat.tool import tool_spec
from aegis_pa.qa.capabilities.common import postprocess
from aegis_pa.qa.service.model_gateway import ModelServiceError, ModelContentError


def test_router_answer_run_and_raw(capability_request, monkeypatch):
    calls = []
    async def translate(text, *args, **kwargs):
        calls.append(text)
        return text
    monkeypatch.setattr(postprocess, 'translate', translate)
    params = {'answer': '这是完整的回答。', 'answer_language': 'zh-CN', 'answer_form': 'direct'}
    capability = ChatCapability()
    result = asyncio.run(capability.run(params, capability_request))
    assert result.answer == params['answer']
    assert len(calls) == 0
    raw = asyncio.run(capability.run(params, replace(capability_request, response_mode='raw')))
    assert raw.data == {'answer':params['answer']}
    assert raw.answer is None
    assert len(calls) == 0
    assert tool_spec(capability)['inputSchema']['additionalProperties'] is False


def test_revision_dependency_failure_propagates(capability_request, monkeypatch):
    async def broken(*args, **kwargs):
        raise ModelContentError('revision dependency')
    monkeypatch.setattr(executor, '_revise_with_history', broken)
    with pytest.raises(ModelContentError):
        asyncio.run(ChatCapability().run({'answer':'旧文案。','answer_language':'zh-CN','answer_form':'revision'},
            replace(capability_request, history=[{'question':'写通知','answer':'旧文案。'}])))


def test_clarification_and_invalid_params(capability_request):
    result = asyncio.run(ChatCapability().run({'answer':'请问哪个产品？','answer_language':'zh-CN','answer_form':'clarification'},
        replace(capability_request, response_mode='raw')))
    assert result.route == 'model'
    with pytest.raises(ModelContentError):
        asyncio.run(ChatCapability().run({'answer':'','answer_language':'zh-CN','answer_form':'direct'},capability_request))
