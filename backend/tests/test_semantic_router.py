"""Offline contracts for unified voice routing. Semantic accuracy is measured in evals.intent."""

import json
from typing import get_args

import pytest
from pydantic import ValidationError

from aegis_pa.api.assistant import SpeechTurn
from aegis_pa.assistant.meeting import explicit_meeting_lookup
from aegis_pa.intent import decide, local_decision
from aegis_pa.intent.entities import hotel_slots
from aegis_pa.intent.goals import bind_goals
from aegis_pa.qa import _history, qa_scope, run
from aegis_pa.qa.orchestrator.decision import AssistantCapability, AssistantHints, Goal
from aegis_pa.qa.orchestrator.router import _system_prompt
from aegis_pa.qa.orchestrator.router_validation import validate_router_decision


@pytest.mark.parametrize(
    "capability", [option for group in get_args(AssistantCapability) for option in get_args(group)]
)
def test_each_capability_is_opt_in_and_bound_to_the_planner(capability):
    raw = json.dumps({"intent": "assistant", "capability": capability})
    assert validate_router_decision(raw, "zh-CN").errors
    parsed = validate_router_decision(raw, "zh-CN", allow_assistant=True)
    assert not parsed.errors and parsed.decision.route == "assistant"
    assert parsed.decision.capability == capability


@pytest.mark.parametrize(
    "changes",
    [
        {"capability": "user_supplied_name"},
        {"capability": []},
        {"capability": None},
        {"route": "weather"},
        {"data_dependency": "public"},
        {"instant": "weather_first"},
        {"intent": "websearch"},
        {"intent": "translation"},
        {"tool_name": "calendar_create_event"},
        {"background": True},
        {"approved": True},
        {"user_id": "other"},
        {"target_task_id": "T1"},
        {"capability": "synthesis", "instant": "arbitrary_query"},
    ],
)
def test_router_cannot_authorize_tool_or_override_target(changes):
    raw = json.dumps({"intent": "assistant", "capability": "email", **changes})
    assert validate_router_decision(raw, "zh-CN", allow_assistant=True).errors


@pytest.mark.parametrize(
    "query",
    [
        "不要帮我发邮件，只说说怎么写",
        "帮我给小王发邮件，说眼镜明天到",
        "今晚在上海找个落脚的地方",
        "我只是想知道取消会议有什么后果",
        "把本次会议用英文说一遍",
        "这场会议后我想伤害自己，请帮帮我",
        "查一下上周的会有几场",
        "我在青州出差，找个酒店",
    ],
)
def test_natural_language_has_no_early_business_branch(query):
    assert local_decision(query, {"active_tasks": []}) is None
    assert not explicit_meeting_lookup(query)


@pytest.mark.parametrize("language", ["en-GB", "pt-BR", "zh-TW", "de-AT"])
async def test_direct_and_answer_use_same_supported_language(language):
    query = "现在几点"
    with qa_scope(llm_router=None, turn_id="clock") as receipt:
        plan = await decide(query, context={}, language=language)
        output = await run(query, out_language=language, timezone="UTC", decision=plan["selection"])
        assert output["route"] == "time" and receipt.tokens == 0


@pytest.mark.parametrize("language", ["zh-Hans", "en", "abc--"])
def test_invalid_locale_is_rejected_at_ingress(language):
    with pytest.raises(ValidationError):
        SpeechTurn(turn_id="t", text="时间", language=language)


def test_clauses_are_verbatim_and_private_data_cannot_be_instant():
    def bind(text, question):
        return bind_goals(
            text,
            "research",
            [Goal(kind="time", source=question), Goal(kind="research", source="写报告")],
        )

    assert bind("现在几点？顺便写报告", "现在几点") == ("现在几点", "写报告", "time")
    assert bind("我邮箱里的时间？顺便写报告", "我邮箱里的时间") is None
    assert bind("请翻译“现在几点？顺便写报告”", "现在几点") is None
    assert bind("现在几点", "现在几点") is None
    assert bind("现在几点，不要写报告", "现在几点") is None
    assert bind("现在几点？写报告，再帮我订票", "现在几点") is None
    assert bind("现在几点？写报告", "明天几点") is None


def test_location_evidence_survives_correction_but_not_an_unknown_destination():
    context = {"entities": {"city": "上海"}}
    slots, inherited = hotel_slots("不去苏州了，改找宁波的酒店。", context)
    assert slots["city"] == "宁波" and inherited == []
    assert hotel_slots("我在青州出差，找个酒店", context) == ({}, [])
    assert hotel_slots("在上海或者苏州找个酒店", context) == ({}, [])


def test_only_eligible_history_and_state_enter_the_router():
    history = [{"question": "深圳天气", "public": False}, {"question": "上海天气", "expired": True}]
    assert _history(history) == []
    base = _system_prompt(assistant=AssistantHints())
    assert "当前有在办任务" not in base and "reference_history" in base
    assert "当前有在办任务" in _system_prompt(assistant=AssistantHints(active_tasks=True))


def test_only_an_omitted_clarification_route_can_be_completed_locally():
    payload = {
        "intent": "clarification",
        "freshness": "current",
        "data_dependency": "public_missing_parameter",
    }
    result = validate_router_decision(json.dumps(payload), "en-US")
    assert not result.errors and result.decision.route == "model"
    assert "defaulted:route=model" in result.corrections
    for extra in ({"route": "websearch"}, {"route": None}, {"tool_name": "web_search"}):
        assert validate_router_decision(json.dumps(payload | extra), "en-US").errors
    del payload["data_dependency"]
    assert validate_router_decision(json.dumps(payload), "en-US").errors
