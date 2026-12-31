from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import get_args

from aegis_pa.llm.route_budget import selection_budget
from aegis_pa.memory.team_plan import eligible
from aegis_pa.qa import select_route
from aegis_pa.qa.language import to_supported_language
from aegis_pa.qa.orchestrator.decision import AssistantHints, BackgroundWork, PersonalRead
from aegis_pa.qa.orchestrator.pipeline import direct_route, lookup_route
from aegis_pa.qa.service.model_gateway import (
    ModelContentError,
    ModelServiceError,
    bindings,
    remaining_budget_ms,
    request_budget,
)
from aegis_pa.runtime.capabilities import blocked_reply
from aegis_pa.runtime.hotel_budget import nightly_budget
from aegis_pa.runtime.interruptions import _NOT_CANCEL, _target
from aegis_pa.runtime.preflight import blocked_actions, includes_checkout
from aegis_pa.runtime.relative_dates import scheduled_count
from aegis_pa.runtime.request_policy import conditional_write, negated_stop, unsafe_split, withdrawn

from .controls import control
from .entities import _HOTEL, cities, extract_public_entities, hotel_slots
from .goals import bind_goals, embedded_lookup, expand_goals, public_brief
from .privacy import is_public_question, needs_private_source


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


def _explicit_research(text: str, language: str) -> dict | None:
    """Only split a complete direct lookup from an explicit public research command."""
    from aegis_pa.runtime.public_search import PublicScope, approved_terms

    if "后台" not in text or not is_public_question(text) or unsafe_split(text, "research"):
        return None
    match = re.fullmatch(
        r"(?:(?P<lookup>[^，,；;]{2,30})[，,；;]\s*(?:顺便|同时|另外|再|并)?\s*)?"
        r"(?P<work>(?:请)?(?:帮我|给我)?在?后台(?:调研|研究)(?:一下)?[^。！？?!]+[。！]?)",
        text,
    )
    if not match:
        return None
    work = match["work"]
    scope = PublicScope(approved_terms(work, voice=True))
    scope.bind_research(work, ["web_research"])
    if (
        not scope.research_seed
        or not re.fullmatch(
            r"(?:请)?(?:帮我|给我)?在?后台(?:调研|研究)(?:一下)?[\w\u4e00-\u9fff .+·-]{2,128}",
            scope.research_seed,
        )
        or re.search(
            r"发给|发到|发送|转发|通知|购买|预订|付款|取消|停止|不要|不用|别|然后|顺便|再帮|同时|并且|并把",
            work,
        )
    ):
        return None
    plan = _plan(work, "agent", capability="research", background=True)
    if question := match["lookup"]:
        selection = direct_route(question, [], language)
        if not selection:
            return None
        plan.update(kind="mixed", qa_text=question, selection=selection, source_text=text)
    return plan


def local_decision(text: str, context: dict, language: str = "zh-CN") -> dict | None:
    """Only complete, directly verifiable requests can bypass semantic selection."""
    from aegis_pa.memory.assistant import sent_count_subject

    text = text.strip()
    if denials := blocked_actions(text):
        return _unavailable(text, language, denials)
    if sent_count_subject(text):
        return _plan(text, "personal", mode="email")
    if action := control(text, context):
        return _plan(text, "qa" if action.get("missing_task") else "agent", **action)
    if not withdrawn(text):
        brief = public_brief(text) if re.search(r"简报|报告|速览", text) else None
        if brief and (brief.ceiling or re.match(r"(?:请)?(?:帮我|给我)?在?后台", text)):
            for task in context.get("active_tasks") or []:
                if task.get("task_goal") == text:
                    return _plan(text, "agent", action="status", target_task_id=task["id"])
            return _plan(text, "agent", capability="synthesis", background=True)
        if research := _explicit_research(text, language):
            for task in context.get("active_tasks") or []:
                if task.get("task_goal") == research["text"]:
                    return _plan(text, "agent", action="status", target_task_id=task["id"])
            return research
    if selection := direct_route(text, _history(text, context), to_supported_language(language)[0]):
        return _plan(text, "qa", selection=selection)
    return None


def _ask_hotel_city(text, language):
    return _plan(
        text,
        "hotel",
        action="clarify",
        question="想查哪个城市的酒店？"
        if language.startswith("zh")
        else "Which city should I look in?",
    )


def _hotel_plan(text, context, language, compare, followup):
    # Locations come only from owner input, never model-generated text.
    slots, inherited = hotel_slots(text, context)
    if slots.get("budget_clarification"):
        from aegis_pa.runtime.hotel_budget import ASK_PRICE

        return _plan(
            text,
            "hotel",
            action="clarify",
            question=ASK_PRICE
            if language.startswith("zh")
            else "What is your nightly budget in CNY?",
        )
    if not slots:
        return _ask_hotel_city(text, language)
    prior = context.get("pending") or {}
    if (
        followup
        and inherited
        and prior.get("kind") == "hotel"
        and prior.get("city") == slots["city"]
    ):
        ceiling = prior.get("max_price_cny")
        if (
            type(ceiling) in (int, float)
            and 0 < ceiling <= 99999
            and nightly_budget(text).state == "absent"
        ):
            slots["max_price_cny"] = ceiling
    return _plan(
        text,
        "agent" if compare else "hotel",
        slots=slots,
        background=compare,
        hotel_followup=followup,
        inherited_public_entities=inherited,
        resolved_query=f"{slots['city']}，{text}" if inherited else text,
    )


def _clarify_goals(text, language):
    return _plan(
        text,
        "agent",
        action="clarify",
        question="请确认每项任务的条件和对象。尚未执行操作。"
        if language.startswith("zh")
        else "Please confirm the conditions and targets. No action was taken.",
    )


def _assistant_plan(text, context, language, decision, hints):
    capability = decision.capability
    if capability in {"memory", "memory_read", "memory_task", "meeting"}:
        return _plan(text, "assistant", capability=capability)
    if needs_private_source(text):
        return _plan(text, "qa", needs_source=True)
    if capability in {"hotel", "hotel_compare"} and includes_checkout(text):
        return _unavailable(text, language, ("payment_checkout",))
    # Binding a bare price to an existing lookup can refine that lookup only.
    # No new job is authorized without a separate comparison request.
    if (
        capability == "hotel_compare"
        and not decision.goals
        and hints.hotel_previous
        and not _HOTEL.search(text)
        and nightly_budget(text).state in {"set", "clear"}
    ):
        capability = "hotel"
    if withdrawn(text) and capability in (
        *get_args(BackgroundWork),
        "task_control",
        "task_cancel",
        "task_status",
        "task_continue",
    ):
        return _plan(text, "qa", unchanged=True)
    if context.get("active_tasks") and negated_stop(text):
        # Only acknowledge a unique running job. A negated stop cannot
        # start a second lookup or answer a pending question.
        if capability not in {"task_status", "task_control"} and not decision.goals:
            if "继续" in text and _HOTEL.search(text) and nightly_budget(text).state == "absent":
                running = [
                    t
                    for t in context["active_tasks"]
                    if t.get("task_status") in ("RUNNING", "QUEUED")
                    and _HOTEL.search(t.get("task_goal") or t.get("title", ""))
                ]
                if len(running) == 1:
                    return _plan(
                        text, "agent", action="update", target_task_id=running[0]["id"], resume=True
                    )
            return _plan(text, "qa", unchanged=True)
    if conditional_write(text, capability):
        return _clarify_goals(text, language)
    goals = decision.goals
    # A multi-source read remains one private job with the complete
    # user instruction. A source list cannot authorize multiple dispatches.
    if goals and capability == "synthesis" and all(g.kind in get_args(PersonalRead) for g in goals):
        if not all(g.source in text and g.relation == "independent" for g in goals):
            return _clarify_goals(text, language)
        goals = None
    if (
        goals
        and capability in {"research", "synthesis"}
        and is_public_question(text)
        and embedded_lookup(text, goals)
    ):
        # Keep the whole brief bound to one task and one set of receipts.
        goals = None
    if goals:
        goals = expand_goals(text, capability, goals)
    mixed = bind_goals(text, capability, goals) if goals else None
    if goals and not mixed:
        return _clarify_goals(text, language)
    if capability in get_args(PersonalRead) and not mixed:
        # The existing commitments audit reconciles multiple sources. Never
        # silently reduce a requested reconciliation to a single local list.
        if capability == "open" and eligible(text) == "audit":
            return _plan(text, "agent", capability="synthesis", background=True)
        if capability == "statistics" and scheduled_count(
            text,
            context.get("reference_time") or datetime.now(UTC),
            context.get("timezone") or "Asia/Shanghai",
        ):
            capability = "calendar"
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
        if capability != "task_status" and _NOT_CANCEL.match(text):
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
        places = cities(text)
        if len(places) == 1:
            named = [t for t in tasks if places[0] in (t.get("title") or "")]
            target = named[0] if len(named) == 1 else None
        if target and (
            capability == "task_status"
            or capability == "task_continue"
            and text.endswith(("?", "？"))
        ):
            return _plan(text, "agent", action="status", target_task_id=target["id"])
        if (
            target
            and capability == "task_continue"
            and target.get("task_status") in {"QUEUED", "RUNNING"}
        ):
            return _plan(text, "agent", action="update", target_task_id=target["id"], resume=True)
        return _plan(text, "agent", action="review")
    if capability == "hotel":
        return _hotel_plan(
            text, context, language, False, hints.hotel_pending or hints.hotel_previous
        )
    if mixed and capability in get_args(PersonalRead) and eligible(mixed[1]) == "audit":
        capability = "synthesis"
    if capability not in get_args(BackgroundWork) and not (
        mixed and capability in get_args(PersonalRead)
    ):
        raise ValueError("Unrecognized assistant capability")
    original = text
    if mixed:
        question, text, topic = mixed
        context = dict(context)
        if capability == "hotel_compare":
            # An explicit shared-place dependency may only use this turn's
            # verified location, never an earlier city or the upcoming answer.
            places = extract_public_entities(question)
            shared = any(g.relation == "same_location" for g in goals)
            if len(decision.goals) == 1 and places and not extract_public_entities(text):
                shared = True
            if shared and not places:
                return _clarify_goals(original, language)
            refers_here = re.search(r"那里|那边|附近|当地|周边|\b(?:there|nearby)\b", text, re.I)
            context["entities"] = places if shared or refers_here else {}
            if shared and (own := extract_public_entities(text)) and own != places:
                return _clarify_goals(original, language)
    if capability == "hotel_compare":
        plan = _hotel_plan(
            text, context, language, True, hints.hotel_pending or hints.hotel_previous
        )
    elif capability in get_args(PersonalRead):
        plan = _plan(text, "personal", mode=capability)
    else:
        plan = _plan(text, "agent", background=True)
    plan["capability"] = capability
    if mixed and (plan["background"] or plan["kind"] == "personal"):
        # A mixed lookup must be self-contained. Never pass unrelated/private history.
        history = []
        selection = direct_route(question, history, language) or lookup_route(
            question, history, language, topic
        )
        plan.update(
            kind="mixed",
            qa_text=question,
            selection=selection,
            source_text=original,
            goals=[g.model_dump() for g in goals],
        )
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
    pending = context.get("pending") or {}
    # Only the model can bind a reply to a private selection. Public shortcuts
    # cannot consume that answer or clear the pending operation.
    semantic = pending.get("kind") in {"memory", "memory_choice", "memory_recent", "meeting"}
    if allow_direct and not semantic and (local := local_decision(text, context, language)):
        return local
    recent = context.get("recent_turns") or []
    # A pronoun cannot pick one of two cities, even if the model later
    # proposes a search with a plausible destination.
    lodging = bool(_HOTEL.search(text)) and is_public_question(text)
    ambiguous_stay = (
        lodging
        and bool(recent)
        and len(cities(recent[-1].get("question") or "")) > 1
        and not cities(text)
        and not extract_public_entities(text)
    )
    if (
        lodging
        and re.search(r"那边|那里|那儿|当地|\bthere\b", text, re.IGNORECASE)
        and not includes_checkout(text)
        and not cities(text)
        and (ambiguous_stay or not hotel_slots(text, context)[0])
    ):
        return _ask_hotel_city(text, language)
    if lodging and re.fullmatch(
        r"(?:请)?(?:帮我)?(?:查|找|搜)(?:一家|一下)?(?:那边|那里|当地)\s*(?:每晚)?\s*"
        r"[1-9]\d{0,4}\s*元(?:以内|以下)的?(?:酒店|宾馆)[。？?]?",
        text,
    ):
        return _hotel_plan(text, context, language, False, True)
    pending = context.get("pending") or {}
    hints = AssistantHints(
        hotel_pending=pending.get("kind") == "hotel" and not pending.get("city"),
        hotel_previous=bool(recent and recent[-1].get("route") == "hotel"),
        active_tasks=bool(context.get("active_tasks")),
        pending_kind=pending.get("kind", ""),
        bound_meeting=bool(context.get("bound_meeting")),
    )
    turn = bindings.get()
    report = bool(re.search(r"简报|报告|\b(?:brief|report)\b", text, re.IGNORECASE))
    try:
        async with selection_budget(
            remaining_budget_ms(),
            reserved=bool(turn and turn.reserved),
            # A report can be slow to produce. Accepting it or asking for
            # clarification should fit the same short window on either entry.
            interactive=not turn or turn.interactive or report,
        ) as ms:
            with request_budget(ms):
                selection = await select_route(
                    text,
                    history=_history(text, context),
                    out_language=language,
                    user_id=user_id,
                    allow_direct=False,
                    assistant=hints,
                )
    except (ModelContentError, ModelServiceError, TimeoutError):
        # Only ask for clarification. A failed selection never grants a
        # capability, supplies tool arguments or authorizes a partial task.
        if needs_private_source(text):
            return _plan(text, "qa", needs_source=True)
        if ambiguous_stay or (lodging and not cities(text) and not context.get("entities")):
            return _ask_hotel_city(text, language)
        if report or re.search(
            r"[、，,；;]|顺便|同时|以及|并且|和|还有|再帮|\band\b", text, re.IGNORECASE
        ):
            return _clarify_goals(text, language)
        return _plan(
            text,
            "agent",
            action="clarify",
            question=(
                "暂时无法确认请求，未执行操作，请重试。"
                if language.startswith("zh")
                else "I could not verify this request. Nothing was executed. Please retry."
            ),
        )
    if lodging and (
        selection.intent == "clarification" or (selection.intent == "websearch" and ambiguous_stay)
    ):
        return _ask_hotel_city(text, language)
    if (
        selection.intent == "unsupported_private_action"
        and getattr(selection.decision, "data_dependency", None) == "real_world_action"
    ):
        return _plan(
            text,
            "agent",
            action="clarify",
            question="这项操作无法代办，请在应用中确认。"
            if language.startswith("zh")
            else "Please review this action in the app.",
        )
    if selection.intent != "assistant":
        return _plan(text, "qa", selection=selection)
    return _assistant_plan(text, context, language, selection.decision, hints)
