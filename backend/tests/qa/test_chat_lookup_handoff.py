# 直接回答发现历史里没有、要上网查的公开信息：模型回 {"lookup": true}，chat 转交网页搜索；反问时不认这个出口。
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from aegis_pa.qa.capabilities.base import Handoff
from aegis_pa.qa.capabilities.chat import executor
from aegis_pa.qa.capabilities.chat.schema import ChatParams
from aegis_pa.qa.service import model_gateway


def _request(resolved_question=None):
    return SimpleNamespace(
        rid="t", question="第二家在哪个区？", history=[{"question": "推荐两家书店", "answer": "纸舟书房和半山书局。"}],
        processing_language="zh-CN", model_context=None, now=datetime(2026, 10, 30),
        context_dependency="follow_up", resolved_question=resolved_question)


@pytest.mark.parametrize("form,handoff", [("direct", True), ("clarification", False)])
def test_lookup只在直接回答时转网页搜索(monkeypatch, form, handoff):
    async def completion(**kwargs):
        content = json.dumps({"lookup": True}) if form == "direct" else json.dumps({"answer": "想问哪家？"})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(model_gateway, "acompletion", completion)
    result = asyncio.run(executor.run(ChatParams(answer_form=form), _request()))
    assert isinstance(result, Handoff) is handoff
    if handoff:
        assert result.intent == "websearch"


@pytest.mark.parametrize("lookup", [True, False, "true"])
def test_独立查证判断可以覆盖Router历史可答标记(monkeypatch, lookup):
    scenes = []

    async def completion(**kwargs):
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        scenes.append(scene)
        if scene == "chat.lookup":
            body = json.loads(kwargs["messages"][-1]["content"])
            assert "history_answerable" not in body
            assert body["resolved_question"] == "半山书局在哪个区？"
            payload = {"lookup": lookup}
        else:
            payload = {"answer": "请以门店公布的地址为准。"}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])

    monkeypatch.setattr(model_gateway, "acompletion", completion)
    params = ChatParams(answer_form="direct", history_answerable=True)
    result = asyncio.run(executor.run(params, _request("半山书局在哪个区？")))
    if lookup is True:
        assert scenes == ["chat.lookup"]
        assert isinstance(result, Handoff) and result.intent == "websearch"
    else:
        assert scenes == ["chat.lookup", "chat.answer"]
        assert result.data["answer"] == "请以门店公布的地址为准。"
