from __future__ import annotations

import re
from typing import get_args

from aegis_pa.memory.team_plan import eligible
from aegis_pa.qa import select_route
from aegis_pa.qa.language import to_supported_language
from aegis_pa.qa.orchestrator.decision import AssistantHints, BackgroundWork, PersonalRead
from aegis_pa.qa.orchestrator.pipeline import direct_route, lookup_route
from aegis_pa.runtime.capabilities import blocked_reply
from aegis_pa.runtime.interruptions import _NOT_CANCEL, _target
from aegis_pa.runtime.preflight import blocked_actions
from aegis_pa.runtime.public_search import _split_outside_quotes

from .controls import control
from .entities import changes_location, extract_public_entities, hotel_slots
from .privacy import is_public_question

# Only split explicit, independent clauses, never a quoted title or a condition.
_SEPARATORS = re.compile(
    r"[?？。；;！!]+|[，,]?\s*(?:顺便|同时|另外|再帮我|并且|\band also\b)\s*|[，,]", re.IGNORECASE
)


def _plan(text, kind, **fields):
    return {
        "action": "new",
        "text": text,
        "kind": kind,
        "slots": {},
        "background": False,
        "inherited_public_entities": [],
        **fields,
    }


def _history(text, context):
    from aegis_pa.qa import _history

    return _history(context.get("recent_turns")) if is_public_question(text) else []


def _unavailable(text, language, domains):
    question = blocked_reply(domains, language)
    return _plan(text, "agent", action="clarify", blocked_domains=domains, question=question)


def local_decision(text: str, context: dict, language: str = "zh-CN") -> dict | None:
    """Only exact controls, fully blocked actions and explicit clock/weather requests."""
    text = text.strip()
    if denials := blocked_actions(text):
        return _unavailable(text, language, denials)
    if action := control(text, context):
        return _plan(text, "qa" if action.get("missing_task") else "agent", **action)
    if selection := direct_route(text, _history(text, context), to_supported_language(language)[0]):
        return _plan(text, "qa", selection=selection)
    return None


def _hotel_plan(text, context, language, compare, followup):
    # Locations come only from owner input, never model-generated text.
    slots, inherited = hotel_slots(text, context)
    if not slots:
        return _plan(
            text,
            "hotel",
            action="clarify",
            question="想查哪个城市的酒店？"
            if language.startswith("zh")
            else "Which city should I look in?",
        )
    return _plan(
        text,
        "agent" if compare else "hotel",
        slots=slots,
        background=compare,
        hotel_followup=followup,
        inherited_public_entities=inherited,
        resolved_query=f"{slots['city']}，{text}" if inherited else text,
    )


def _mixed_clauses(text, instant):
    # A model can only select a position, never create a new executable request.
    if not instant or any(c in text for c in '"“”「」『』‘’'):
        return None
    parts = _split_outside_quotes(text, _SEPARATORS)
    if len(parts) != 2:
        return None
    topic, position = instant.split("_")
    question, work = parts if position == "first" else parts[::-1]
    if not is_public_question(question):
        return None
    return question, work, topic


def _assistant_plan(text, context, language, decision, hints):
    capability = decision.capability
    if capability in get_args(PersonalRead):
        # The existing commitments audit reconciles multiple sources. Never
        # silently reduce a requested reconciliation to a single local list.
        if capability == "open" and eligible(text) == "audit":
            return _plan(text, "agent", capability="synthesis", background=True)
        return _plan(text, "personal", mode=capability)
    if capability in {"payment", "alarm"}:
        domain = "device_alarm" if capability == "alarm" else "payment_checkout"
        return _unavailable(text, language, blocked_actions(text) or (domain,))
    if capability in {"task_control", "task_status", "task_cancel", "task_continue"}:
        tasks = context.get("active_tasks") or []
        if not tasks:
            return _plan(text, "qa", missing_task=True)
        # A no-op is not a change request. Never use negated cancellation
        # to resume a waiting job or deliver an answer to its pending question.
        if capability != "task_status" and _NOT_CANCEL.match(text) and not hints.two_clauses:
            return _plan(text, "qa", unchanged=True)
        if capability == "task_cancel":
            # Only control() may authorize cancellation. A second semantic guess
            # cannot supply a missing explicit target or authorization.
            return _plan(
                text,
                "agent",
                action="clarify",
                question="未取消任何任务。请明确要取消哪一项后台任务。"
                if language.startswith("zh")
                else "No task was cancelled. Which background task do you mean?",
            )
        target = _target(text, tasks)
        if target and capability == "task_status":
            return _plan(text, "agent", action="status", target_task_id=target["id"])
        if (
            target
            and capability == "task_continue"
            and target.get("task_status") in {"QUEUED", "RUNNING"}
        ):
            return _plan(text, "agent", action="update", target_task_id=target["id"], resume=True)
        return _plan(text, "agent", action="review")
    if capability == "hotel":
        return _hotel_plan(text, context, language, False, hints.hotel_pending)
    if capability not in get_args(BackgroundWork):
        raise ValueError("Unrecognized assistant capability")
    mixed = _mixed_clauses(text, decision.instant)
    if mixed and capability == "hotel_compare" and not is_public_question(text):
        # The location of a public search may not be inferred from account evidence.
        mixed = None
    if mixed:
        question, text, topic = mixed
        context = dict(context)
        if locations := extract_public_entities(question):
            context["entities"] = locations
        elif changes_location(question):
            context["entities"] = {}
    if capability == "hotel_compare":
        plan = _hotel_plan(text, context, language, True, hints.hotel_pending)
    else:
        plan = _plan(text, "agent", background=True)
    plan["capability"] = capability
    if mixed and plan["background"]:
        history = _history(question, context)
        selection = direct_route(question, history, language) or lookup_route(
            question, history, language, topic
        )
        plan.update(kind="mixed", qa_text=question, selection=selection)
    return plan


async def decide(
    text: str,
    *,
    context: dict,
    language: str = "zh-CN",
    turn_id: str = "",
    user_id: str | None = None,
    allow_direct: bool = True,
) -> dict:
    """One semantic selection, reused by QA or mapped to a bounded PA plan."""
    text = text.strip()
    language = to_supported_language(language)[0]
    if allow_direct and (local := local_decision(text, context, language)):
        return local
    recent = context.get("recent_turns") or []
    hints = AssistantHints(
        hotel_pending=(context.get("pending") or {}).get("kind") == "hotel"
        or bool(recent and recent[-1].get("route") == "hotel"),
        active_tasks=bool(context.get("active_tasks")),
        two_clauses=len(_split_outside_quotes(text, _SEPARATORS)) == 2,
    )
    selection = await select_route(
        text,
        history=_history(text, context),
        out_language=language,
        user_id=user_id,
        allow_direct=False,
        assistant=hints,
    )
    if selection.intent != "assistant":
        return _plan(text, "qa", selection=selection)
    return _assistant_plan(text, context, language, selection.decision, hints)
