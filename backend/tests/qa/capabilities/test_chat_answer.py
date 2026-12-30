# chat 作答一步什么时候拿到历史：给了无关历史会把旧话题带进回答，漏给又会答不上追问。
from types import SimpleNamespace

from aegis_pa.qa.capabilities.chat.answer import _uses_history


def _request(last_answer, dependency="standalone"):
    return SimpleNamespace(history=[{"question": "q", "answer": last_answer}], context_dependency=dependency)


def test_作答一步按历史相关性决定给不给历史():
    # 编完故事后聊别的（standalone、上一轮不是问句）：不给。
    assert not _uses_history(_request("故事到这里结束。"), False)
    # Router 判 follow_up、或历史能直接回答：给。
    assert _uses_history(_request("故事到这里结束。", "follow_up"), False)
    assert _uses_history(_request("25元一杯。"), True)
    # 上一轮 AI 在提问，本轮多半在回答它，即使 Router 判 standalone 也给。
    assert _uses_history(_request("当时周围安静吗？"), False)
    assert not _uses_history(SimpleNamespace(history=[], context_dependency="follow_up"), True)


def test_Router选反问时问句由作答一步写且不走翻译压缩(monkeypatch):
    # 2026-10-22 阶段 B：Router 只判断要反问，问句由作答一步按处理语种写；仍是两次模型调用。
    import asyncio
    import json
    from aegis_pa.qa.config import settings
    from aegis_pa.qa.orchestrator.pipeline import run
    from aegis_pa.qa.service import model_gateway

    scenes = []

    async def completion(**kwargs):
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        scenes.append(scene)
        if scene == "router_system":
            content = {"intent": "clarification", "freshness": "current",
                       "data_dependency": "public_missing_parameter", "route": "model"}
        else:
            body = json.loads(kwargs["messages"][1]["content"])
            assert scene == "chat.answer" and body["answer_form"] == "clarification"
            content = {"answer": "想查哪个城市的本地活动？"}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps(content, ensure_ascii=False)))])

    monkeypatch.setattr(model_gateway, "acompletion", completion)
    result = asyncio.run(run("今天本地有什么活动？", response_mode="summary"))
    assert scenes == ["router_system", "chat.answer"]
    assert result["answer"] == "想查哪个城市的本地活动？"
