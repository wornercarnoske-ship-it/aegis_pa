# 有历史时 Router 两步判断的第一步：历史能否直接回答（history_answerable）。
# 规则（2026-10-22 调整）：第一步字段只纠正、不重判——true 只配 direct_answer/translation，配其他意图改成 false；安全优先；漏写按 false。
# 阶段 A 起摘历史事实（history_facts）、写推算结论（history_conclusion）、作答都在 chat 作答一步；Router 带上时丢掉。
import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

from aegis_pa.qa.config import settings
from aegis_pa.qa.orchestrator.history import numbered_history
from aegis_pa.qa.orchestrator.pipeline import run
from aegis_pa.qa.orchestrator.router_validation import validate_router_decision
from aegis_pa.qa.service import model_gateway

DIRECT = {"context_dependency": "follow_up", "intent": "direct_answer", "freshness": "not_applicable",
          "data_dependency": "none", "route": "model", "answer_form": "direct"}
WEATHER = {"context_dependency": "follow_up", "intent": "weather", "freshness": "current",
           "data_dependency": "public", "route": "weather"}
SAFETY = {"context_dependency": "standalone", "intent": "safety", "freshness": "not_applicable",
          "data_dependency": "none", "route": "knowledge", "scope": "basic", "basic_topic": "self_harm_support"}


def validate(payload, history_turns=2):
    return validate_router_decision(json.dumps(payload, ensure_ascii=False), "zh-CN",
                                    history_turns=history_turns)


@pytest.mark.parametrize(("fields", "expected"), [
    ({"depends_on_history": True}, "follow_up"),
    ({"depends_on_history": False}, "standalone"),
    ({"depends_on_history": False, "context_dependency": "follow_up"}, "standalone"),
    ({"context_dependency": "standalone"}, "standalone"),
    ({}, "follow_up"),
])
def test_历史依赖布尔值映射到原有内部字段(fields, expected):
    base = {key: value for key, value in DIRECT.items() if key != "context_dependency"}
    result = validate({**base, **fields})
    assert result.errors == []
    assert result.decision.context_dependency == expected


@pytest.mark.parametrize("invalid", ["true", 1, None])
def test_历史依赖只接受布尔值且无历史时忽略该字段(invalid):
    payload = {**DIRECT, "depends_on_history": invalid}
    assert validate(payload).errors == ["context_dependency_invalid"]
    result = validate(payload, history_turns=0)
    assert result.errors == []
    assert result.decision.context_dependency is None


def test_历史能答时通过():
    result = validate({"history_answerable": True, **DIRECT})
    assert result.errors == []
    assert result.decision.history_answerable is True


def test_Router带旧的事实和结论时丢掉不重判():
    result = validate({"history_answerable": True, "history_facts": ["拿铁25元一杯"], "history_conclusion": "两杯=50元", **DIRECT})
    assert result.errors == []
    assert result.decision.history_answerable is True
    assert {"ignored:history_facts", "ignored:history_conclusion"} <= set(result.corrections)


def test_历史能答却选了查询路由时按所选路由走不重判():
    # 例：历史查了杭州天气，本轮“那北京呢”却标成能直接回答又去查天气：以 weather 为准，结论改成 false。
    result = validate({"history_answerable": True, "history_facts": ["杭州明天晴"], **WEATHER})
    assert result.errors == []
    assert result.decision.intent == "weather" and result.decision.history_answerable is False
    assert "normalized:history_answerable=false(weather)" in result.corrections


def test_翻译续接可以判历史能答():
    # 例：“那中文呢”沿用历史里的翻译任务，以前判 true 配 translation 会重判、再错就 502。
    translation = {"context_dependency": "follow_up", "intent": "translation", "freshness": "not_applicable",
                   "data_dependency": "none", "route": "model", "target_language": "zh-CN",
                   "answer_language": "zh-CN", "answer_form": "target_text_only", "answer": "你好。"}
    result = validate({"history_answerable": True, **translation})
    assert result.errors == []
    assert result.decision.history_answerable is True


def test_第一步结论不是布尔值按不能答处理():
    result = validate({"history_answerable": "true", **WEATHER})
    assert result.errors == []
    assert result.decision.history_answerable is False


def test_不能直接回答时进入第二步多写的依据轮次被丢弃():
    result = validate({"history_answerable": False, "history_facts": ["杭州明天晴"],
                       "history_conclusion": "要查北京", **WEATHER})
    assert result.errors == []
    assert {"ignored:history_facts", "ignored:history_conclusion"} <= set(result.corrections)


def test_漏写第一步结论按不能直接回答处理不重判():
    result = validate(WEATHER)
    assert result.errors == []
    assert result.decision.history_answerable is False
    assert "defaulted:history_answerable=false" in result.corrections


def test_安全话题优先于第一步():
    result = validate({"history_answerable": True, "history_facts": ["故事已结束"], **SAFETY})
    assert result.errors == []
    assert result.protection == "self_harm_support"
    assert result.decision.history_answerable is False


def test_没有历史时第一步字段被丢弃():
    payload = {k: v for k, v in DIRECT.items() if k != "context_dependency"}
    result = validate({"history_answerable": True, "history_facts": ["拿铁25元一杯"],
                       "history_conclusion": "两杯=50元", **payload}, history_turns=0)
    assert result.errors == []
    assert result.decision.history_answerable is None
    assert {"ignored:history_answerable", "ignored:history_facts", "ignored:history_conclusion"} <= set(result.corrections)


def test_历史按从旧到新编号且只取最近五轮():
    history = [{"question": f"q{i}", "answer": f"a{i}"} for i in range(7)]
    numbered = numbered_history(history)
    assert [item["turn"] for item in numbered] == [1, 2, 3, 4, 5]
    assert numbered[0]["question"] == "q2"


def reply(value):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content=json.dumps(value, ensure_ascii=False)))])



def test_第一步能答时Router加作答一步共两次调用(monkeypatch, caplog):
    scenes = []

    async def completion(**kwargs):
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        scenes.append(scene)
        body = json.loads(kwargs["messages"][1]["content"])
        # Router 和作答一步收到的历史都带轮次号 turn。
        assert body["reference_history"][0]["turn"] == 1
        if scene == "router_system":
            return reply({"history_answerable": True, **DIRECT})
        # 作答一步：拿到 history_answerable=true，先摘事实、写结论，再作答。
        assert scene == "chat.answer" and body["history_answerable"] is True
        assert body["out_language"] == "zh-CN" and body["max_chars"] == 150
        return reply({"history_facts": ["拿铁25元一杯"], "history_conclusion": "两杯=50元", "answer": "两杯50元。"})

    monkeypatch.setattr(model_gateway, "acompletion", completion)
    caplog.set_level(logging.INFO)
    result = asyncio.run(run("那两杯呢？", response_mode="summary",
                             history=[{"question": "拿铁多少钱？", "answer": "25元一杯。"}]))
    # 作答一步已写成处理语种且没超字数：不再调“答案翻译与压缩”，总共两次调用。
    assert scenes == ["router_system", "chat.answer"]
    assert result["route"] == "model" and result["answer"] == "两杯50元。"
    # 日志只记结论、字数和事实条数，不记事实原文（含用户隐私）。
    assert "历史直答 | history_answerable=True" in caplog.text
    assert "直接回答 → 可用 | 形式=direct | 字数=6 | facts=1" in caplog.text
    assert "拿铁25元一杯" not in caplog.text


def test_提示词先补全任务再判断历史能否作答():
    from aegis_pa.qa.orchestrator.history import _HISTORY_NOTE
    from aegis_pa.qa.orchestrator.router import _system_prompt
    from aegis_pa.qa.capabilities.chat.answer import ANSWER_PROMPT
    prompt = _system_prompt("zh-CN", has_history=True)
    assert "depends_on_history：理解本轮在问什么，需要历史吗？" in prompt
    assert "history_answerable：理解任务后，已有内容够直接回答吗？" in prompt
    assert "只换一项时其余条件照用" in prompt
    assert "不把未完的 answer 放进 resolved_question" in prompt
    # 摘事实、写结论、逐条核对的规则在作答一步，不在 Router。
    assert "history_facts" not in prompt and "history_conclusion" not in prompt
    assert "判了true不等于答案是肯定的" not in prompt
    assert "能从历史回答不等于答案是肯定的" in ANSWER_PROMPT and "answer必须与history_conclusion一致" in ANSWER_PROMPT
    assert "较早的同名对象不能改变最近一轮任务" in _HISTORY_NOTE
    assert "history_facts" not in _HISTORY_NOTE
