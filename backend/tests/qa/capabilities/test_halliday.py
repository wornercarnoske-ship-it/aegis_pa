# 产品问答在 raw 也执行；生成失败保留原降级合同。
import asyncio
from dataclasses import replace
from aegis_pa.qa.capabilities.halliday.capability import HallidayCapability
from aegis_pa.qa.capabilities.halliday import executor
from aegis_pa.qa.capabilities.halliday.tool import tool_spec
from aegis_pa.qa.service.model_gateway import ModelContentError


def test_raw_keeps_product_generation(capability_request, monkeypatch):
    calls=[]
    async def answer(*args, **kwargs):
        calls.append(kwargs)
        return {'answer':'我是 Halliday 助手。','knowledge_trace':{'topics':['identity'],'terms':[],'sections':[],'read':[]}}
    monkeypatch.setattr(executor,'answer_halliday_question',answer)
    result=asyncio.run(HallidayCapability().run({'question':'你是谁','identity':True},replace(capability_request,response_mode='raw')))
    assert result.data['answer']=='我是 Halliday 助手。'
    # 独立问题（没判 follow_up）不给历史；追问补全由选类步骤完成。
    assert calls==[{'history':None,'identity':True,'allow_not_mine':True}]
    assert tool_spec(HallidayCapability())['inputSchema']['additionalProperties'] is False


def test_generation_content_failure_is_degraded(capability_request, monkeypatch):
    async def broken(*args,**kwargs):
        raise ModelContentError('bad product answer')
    monkeypatch.setattr(executor,'answer_halliday_question',broken)
    result=asyncio.run(HallidayCapability().run({'question':'支持什么功能'},capability_request))
    assert result.route=='halliday_knowledge'
    assert result.source=='basic_unavailable'
    assert result.degraded is True
    assert result.degraded_reason=='halliday_answer_invalid'
