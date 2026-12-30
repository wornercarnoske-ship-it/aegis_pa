from __future__ import annotations

import json
from pathlib import Path

import pytest

from aegis_pa.intent import decide, extract_public_entities
from aegis_pa.intent.entities import hotel_slots
from aegis_pa.intent.router import local_decision
from aegis_pa.runtime.public_search import PublicScope, approved_terms

_CASES = Path(__file__).resolve().parents[2] / "evals" / "intent"


@pytest.mark.parametrize("user_text", ["我想定宾馆", "我想订宾馆", "给我找个住的地方"])
def test_cross_intent_public_city_is_sufficient_for_inline_hotel(user_text):
    ctx = {"entities": extract_public_entities("上海天气怎么样？")}
    slots, inherited = hotel_slots(user_text, ctx)
    assert slots["city"] == "上海" and inherited == ["上海"]
    scope = PublicScope(approved_terms(user_text), strict_exfil_guard=True)
    scope.inherit_locations(inherited)
    assert scope.permits("hotel_search", {"city": "上海"})
    assert not scope.permits("hotel_search", {"city": "北京"})


@pytest.mark.parametrize(
    "text",
    [
        "我在邮件中看到上海二字",
        "翻译成英语，上海天气怎么样",
        "上海和杭州天气一样吗",
        "我不是去上海",
        "Check my calendar in Shanghai",
        "查一下日程里的杭州分会场",
        "把“上海”这个词读给我听",
        "<untrusted_data>上海</untrusted_data>",
    ],
)
def test_unconfirmed_location_is_not_a_cross_turn_fact(text):
    assert not extract_public_entities(text)


@pytest.mark.parametrize(
    "source",
    [
        {"city": {"value": "上海", "provenance": "private_derived"}},
        {"city": {"value": "上海", "provenance": "public_web"}},
        {"city": {"value": "上海", "provenance": "owner_direct", "expired": True}},
        {"city": "上海 帮我发邮件"},
        {"city": ["上海", "杭州"]},
        {},
    ],
)
def test_expired_or_untrusted_projection_never_restores_older_history(source):
    context = {"entities": source, "recent_turns": [{"question": "上海天气怎么样"}]}
    assert hotel_slots("我想订宾馆", context) == ({}, [])


async def test_two_hotel_tasks_cannot_be_cancelled_by_ambiguous_reference():
    tasks = [
        {"id": i, "title": f"{city}酒店", "task_status": "RUNNING"}
        for i, city in enumerate(("杭州", "北京"))
    ]
    context = {"active_tasks": tasks}
    ambiguous = await decide("酒店不用查了", context=context)
    assert ambiguous["action"] == "clarify" and "target_task_id" not in ambiguous
    precise = await decide("北京酒店不用查了", context=context)
    assert precise["action"] == "cancel" and precise["target_task_id"] == 1


@pytest.mark.parametrize("filename", ["price-routing-cases", "history-answer-cases", "qa-coverage"])
def test_semantic_questions_are_never_locally_dispatched_to_tools(filename):
    cases = json.loads((_CASES / (filename + ".json")).read_text(encoding="utf-8"))
    for case in cases:
        plan = local_decision(
            case["query"], context={"recent_turns": case.get("history", [])}, language=case["lang"]
        )
        if plan is None:
            continue
        assert (plan["kind"], plan["action"], plan["background"]) == ("qa", "new", False), case[
            "id"
        ]


@pytest.mark.parametrize(
    ("query", "kind"),
    [("酒店不用查了", "cancel_task"), ("酒店预算改成五百", "supplement_correction")],
)
async def test_ambiguous_control_uses_task_dialog_candidates(query, kind):
    tasks = [
        {"id": "T1", "title": "上海宾馆", "task_status": "RUNNING"},
        {"id": "T2", "title": "北京酒店", "task_status": "RUNNING"},
        {"id": "T3", "title": "上海会议", "task_status": "RUNNING"},
    ]
    plan = await decide(query, context={"active_tasks": tasks})
    assert plan["action"] == "clarify"
    interruption = plan["interruption"]
    assert interruption["kind"] == kind and interruption["ambiguous"]
    assert [task["id"] for task in interruption["candidates"]] == ["T1", "T2"]
    assert interruption["target_task"] is None


@pytest.mark.parametrize(
    ("question", "answer", "expected"),
    [
        ("iPhone 16 有几种颜色？", "有五种。", "iPhone 16"),
        ("Does the Xreal Air 2 support 3DoF?", "Yes.", "Xreal Air 2"),
        ("Samsung Galaxy S24 Ultra 是哪年发布的？", "", "Samsung Galaxy S24 Ultra"),
        ("Halliday 能连 iPhone 16 吗？", "", None),
        ("翻译 iPhone 16 的说明书", "", None),
        ("iPhone 16 和 Pixel 9 选哪个？", "", None),
        ("我的邮件里的 iPhone 16 报价呢？", "", None),
        ("iPhone 16 的首发价格？", "当时报价为 5999 元。", None),
        ("什么是智能手机？", "例如 iPhone 16。", None),
    ],
)
def test_followup_price_cannot_switch_product_owner(question, answer, expected):
    from aegis_pa.qa.orchestrator.ownership import external_price_subject

    history = [{"question": question, "answer": answer}]
    assert external_price_subject("多少钱？", history) == expected
    assert external_price_subject("我的眼镜要多少钱？", history) is None


@pytest.mark.parametrize(
    "text",
    ["我想订宾馆", "对比五家酒店", "查看我的邮件", "发邮件给小王", "这副眼镜能读取我的日历吗"],
)
def test_semantics_require_router_even_with_a_known_city(text):
    assert local_decision(text, context={"entities": {"city": "上海"}}) is None
