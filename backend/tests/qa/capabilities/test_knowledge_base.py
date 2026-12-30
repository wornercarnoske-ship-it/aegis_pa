# 知识库能力只查 basic 固定答复；关闭知识库仍保留固定兜底。
# 2026-10-22 起 public_timely 不再经过知识库，改由网页搜索能力处理。
import asyncio
from dataclasses import replace
from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.knowledge_base.capability import KnowledgeBaseCapability
from aegis_pa.qa.capabilities.knowledge_base import executor
from aegis_pa.qa.capabilities.knowledge_base.tool import tool_spec


def test_知识库只处理basic且关闭时用固定兜底(capability_request,monkeypatch):
    assert 'public_timely' not in KnowledgeBaseCapability().intents
    monkeypatch.setattr(settings,'KB_ENABLED',False)
    disabled=asyncio.run(KnowledgeBaseCapability().run(
        {'scope':'basic','topic':'sensitive_refusal','language':'zh-CN'},capability_request))
    assert disabled.route=='knowledge_base' and disabled.answer
    assert tool_spec(KnowledgeBaseCapability())['name']=='knowledge_base'


def test_basic_reviewed_same_language_skips_final(capability_request,monkeypatch):
    from aegis_pa.qa.capabilities.common import postprocess
    monkeypatch.setattr(settings,'KB_ENABLED',True)
    async def hit(**kwargs):
        return {'hit':True,'knowledge_key':'basic-test','answer':'这是一条审核后的完整答案。',
            'answer_lang':'zh-CN','scope':'basic','updated_at':None}
    async def forbidden(*args,**kwargs):
        raise AssertionError('同语种 basic 不调用最终模型')
    monkeypatch.setattr(executor,'search_knowledge',hit)
    monkeypatch.setattr(postprocess,'translate',forbidden)
    result=asyncio.run(KnowledgeBaseCapability().run({'scope':'basic','topic':'sensitive_refusal','language':'zh-CN'},capability_request))
    assert result.source=='kb_entry'
    assert result.answer=='这是一条审核后的完整答案。'
