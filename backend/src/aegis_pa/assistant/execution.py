from __future__ import annotations

import json
import re

from aegis_pa.assistant.meeting import asks_current_meeting, explicit_meeting_lookup, recall
from aegis_pa.harness.safety import TurnTaintState, redact_sensitive_text
from aegis_pa.intent import decide, extract_public_entities
from aegis_pa.intent import is_public_question as public_request
from aegis_pa.intent.controls import control
from aegis_pa.llm.router import ToolCallItem
from aegis_pa.memory.assistant import ask
from aegis_pa.memory.contracts import PersonalRequest
from aegis_pa.runtime.capabilities import DEFAULT_CAPABILITY_DOMAINS, blocked_reply
from aegis_pa.runtime.deadline import Deadline, deadline_scope
from aegis_pa.runtime.public_search import PublicScope, approved_terms, public_scope
from aegis_pa.runtime.task_dialog import review_interruption


def inherited(decision, context):
    # Bind only a public location actually derived from the user's own words.
    source = context["entities"]
    if decision.get("qa_text"):
        source = extract_public_entities(decision["qa_text"]) or source
    values = decision.get("inherited_public_entities", [])
    if values and (values != [source.get("city")] or not source.get("city")):
        raise ValueError("Unverified inherited location")
    return values


async def hotel(state, turn, decision, context, clock):
    args = {
        key: value
        for key, value in decision["slots"].items()
        if key in {"city", "area", "max_price_cny", "requirements"}
    }
    original = decision["text"]
    terms = approved_terms(original, voice=True)
    # A validated lodging request may be implicit ("找个落脚的地方").
    # Add only the fixed category. All externally visible values still need
    # independent owner evidence in approved_terms or inherited().
    if public_request(original) and not PublicScope(terms).has_hotel_goal:
        terms.append("酒店")
    scope = PublicScope(terms, strict_exfil_guard=True)
    scope.inherit_locations(inherited(decision, context))
    if not scope.permits("hotel_search", args):
        return "请说一下要查哪个城市的酒店。", {"pending": {"kind": "hotel"}}
    registry = state.tool_registry
    taint = TurnTaintState()
    prepared = registry.prepare_batch(
        tool_calls=[
            ToolCallItem(turn.turn_id, "hotel_search", json.dumps(args, ensure_ascii=False))
        ],
        session_id=turn.sid,
        turn_id=turn.turn_id,
        taint_state=taint,
        visible_names={"hotel_search"},
    )
    item = prepared[0]
    if (
        item.spec is None
        or item.spec is not registry.builtin("hotel_search")
        or item.risk_level != "R0"
        or item.blocked_reason
    ):
        raise PermissionError("Hotel search denied")
    scope.inline_hotel = True
    token = public_scope.set(scope)
    try:
        # Filtered searches can require web retrieval and extraction. Leave
        # enough time to persist a useful reply even on a short caller budget.
        budget = clock.capped(
            min(state.settings.assistant_hotel_timeout_ms, max(0, clock.remaining_ms - 300))
        )
        if not budget.remaining_ms:
            raise TimeoutError
        with deadline_scope(budget):
            async with budget.timeout():
                (result,) = await registry.execute_and_finalize(
                    prepared=prepared, taint_state=taint
                )
    except TimeoutError:
        return f"查询{args['city']}酒店超时了，尚未下单。", {"city": args["city"]}
    finally:
        public_scope.reset(token)
    rows = result.details.get("hotels", [])[:6] if result.ok else []
    ceiling = args.get("max_price_cny")
    options = []
    unpriced = []
    for row in rows:
        name = row.get("name")
        if not name or len(name) > 64 or not public_request(name) or re.search(r"[<>\n]", name):
            continue
        price = row.get("price_cny_est")
        amount = re.fullmatch(
            r"(?:每晚)?(?:人民币|约|￥|¥|CNY)?\s*(\d{1,6}(?:\.\d{1,2})?)(?:元|CNY)?(?:/晚|起)?",
            str(price or ""),
        )
        if amount and float(amount[1]) > 0:
            if not ceiling or float(amount[1]) <= ceiling:
                options.append(f"{name}（参考价{price}）")
        else:
            unpriced.append(name)
    city = args["city"]
    if not ceiling:
        options.extend(unpriced)
    options = options[:3]
    info = {"city": city, "options": options}
    if ceiling and not options:
        hint = f"可自行核价的酒店有{'、'.join(unpriced[:3])}。" if unpriced else ""
        return f"暂未核实{city}每晚{ceiling}元以内的房价。{hint}没有替你下单。", info
    if not options:
        return f"暂时没查到{city}可核实的酒店信息。没有替你下单。", info
    return f"{city}可参考{'、'.join(options)}。价格以预订平台为准，请自行确认下单。", info


async def task_control(state, turn, text, active, decision, clock, details, *, pending=None):
    orchestrator = state.orchestrator
    target = next((t for t in active if t["id"] == decision.get("target_task_id")), None)
    action = decision["action"]
    kinds = {
        "reply": "answer_task_question",
        "cancel": "cancel_task",
        "update": "supplement_correction",
    }
    if (action == "status" or decision.get("resume")) and target:
        from aegis_pa.runtime.interruptions import _ACTIVE_STATUS

        return f"{target['title']}，{_ACTIVE_STATUS.get(target['task_status'], '处理中')}。"
    if decision.get("interruption"):
        interruption = decision["interruption"]
    elif action in kinds and target:
        interruption = {"kind": kinds[action], "target_task": target}
    elif action == "clarify":
        return None
    else:
        # New gated actions and quoted instructions cannot be absorbed by an existing task.
        protected = {
            d.key
            for d in DEFAULT_CAPABILITY_DOMAINS
            if d.tier in ("forbidden", "no_channel") or d.risk_level == "W2"
        }
        if protected.intersection(state.preflight_planner._match_domains_in_text(text)):
            return None
        initial = orchestrator.classify_interruption(text, active)
        if not initial.get("status_reply"):
            if not turn.node["parent_id"]:
                history = []
            else:
                history = await state.tree_store.get_recent_branch(
                    turn.sid,
                    head_id=turn.node["parent_id"],
                    limit=36,
                )
            interruption = await review_interruption(
                state.llm_router,
                turn.sid,
                active,
                history,
                text,
                initial,
            )
        else:
            interruption = initial

    if interruption.get("kind") == "cancel_task":
        # The semantic route and the secondary task review are suggestions only.
        # Rebind the original utterance to this owner's currently active tasks.
        checked = control(text.strip(), {"active_tasks": active, "pending": pending})
        if checked and checked.get("action") == "cancel":
            chosen = next(t for t in active if t["id"] == checked["target_task_id"])
            if chosen["id"] != (interruption.get("target_task") or {}).get("id"):
                return "请明确要取消哪一项后台任务。"
            interruption = checked.get("interruption") or {
                "kind": "cancel_task",
                "target_task": chosen,
            }
        elif checked and (checked.get("interruption") or {}).get("kind") == "cancel_task":
            interruption = checked["interruption"]
        else:
            return "请明确要取消哪一项后台任务。"

    async def record(*args, **kwargs):
        # The ASR placeholder already contains the user half of this exchange.
        details.update(kwargs.get("details") or {})

    result = await orchestrator.apply_task_control(
        main_sid=turn.sid,
        user_message=text,
        message_id=turn.turn_id,
        clock=clock,
        model_override=None,
        tenant=turn.ctx,
        interruption=interruption,
        record=record,
    )
    if result is not None:
        if result.get("steered"):
            return "已将补充条件转交给后台任务。"
        return result.get("content") or "已收到你的补充。"
    return None


async def background(state, turn, decision, context, *, web_delivery=False, language="zh-CN"):
    message = decision["text"]
    plan = state.orchestrator.team_plan(message) or await state.preflight_planner.plan(
        user_message=message,
        session_id=turn.sid,
        granted_google_caps=await state.orchestrator._granted_google_caps(),
        local_sandbox_enabled=state.settings.enable_local_mail_cal_sandbox,
        assistant_capability=decision["capability"],
    )
    if plan.advice_only:
        return "请明确要委托的任务，本次没有发起操作。", None
    if plan.blocked_subtasks or plan.route == "handoff_only":
        domains = tuple(s.capability_key for s in plan.blocked_subtasks)
        if "device_alarm" in domains or "payment_checkout" in domains:
            return blocked_reply(domains, language), None
        return "这项操作不能代办。可以帮你查资料或做比价。", None
    if plan.missing_auth_capabilities:
        return "请先在应用中授权相应的个人服务，再继续。", None
    if plan.clarification_question:
        return plan.clarification_question, None
    plan.voice_origin = turn.turn_id
    plan.web_delivery = web_delivery
    plan.inherited_public_entities = inherited(decision, context)
    plan.should_spawn_task = True
    plan.route = "spawn_task"
    # This independent durable task has a different deadline from the voice acknowledgement.
    with deadline_scope(None):
        task_ms = state.settings.assistant_task_timeout_ms
        task = await state.orchestrator.spawn_task_session(
            main_session_id=turn.sid,
            user_message=message,
            plan=plan,
            deadline=Deadline.start(task_ms),
            task_timeout_seconds=task_ms / 1000,
            tenant=turn.ctx,
        )
    if "dispatch_result" in task:
        raise RuntimeError("Background submission failed")
    turn.accepted_task = task["id"]
    return "已开始处理，完成后会通知你。", task["id"]


async def execute(state, turn, req, context, clock, emit, *, active=None):
    if active is None:
        active = await state.orchestrator.list_active_tasks(turn.sid)
    context["active_tasks"] = active
    from aegis_pa.qa import qa_scope

    async def partial(text):
        await emit(redact_sensitive_text(text)[0])

    with qa_scope(
        llm_router=state.llm_router,
        redis_cp=state.redis_cp,
        turn_id=turn.turn_id,
        on_partial=partial if public_request(req.text) else None,
        timeout_ms=clock.remaining_ms,
    ) as usage:
        result = await _execute(state, turn, req, context, clock, active)
        result["tokens"] += usage.tokens
        return result


async def _execute(state, turn, req, context, clock, active):
    details = {}

    def response(text, route, *, public=False, tokens=0, task_id=None):
        return {
            "text": redact_sensitive_text(text)[0],
            "route": route,
            "tokens": tokens or 0,
            "public": public,
            "details": details,
            "task_id": task_id,
        }

    if req._meeting_id and explicit_meeting_lookup(req.text):
        excerpt, tokens = await recall(state, turn, req)
        return response(excerpt, "meeting", tokens=tokens)
    d = await decide(
        req.text,
        context=context,
        turn_id=req.turn_id,
        language=req.language,
        user_id=turn.ctx.user_id,
    )
    if d.get("unchanged"):
        return response(
            "原任务保持不变。" if req.language.startswith("zh") else "The task is unchanged.",
            "task_control",
        )
    if d.get("missing_task"):
        return response(
            "没有找到对应的在办任务。"
            if req.language.startswith("zh")
            else "No matching task is active.",
            "task_control",
        )
    if (
        req._meeting_id
        and d.get("mode") in {"history", "decisions"}
        and asks_current_meeting(req.text)
    ):
        excerpt, tokens = await recall(state, turn, req)
        return response(excerpt, "meeting", tokens=tokens)
    if active and (
        d.get("interruption") or d["action"] in {"status", "cancel", "reply", "update", "review"}
    ):
        handled = await task_control(
            state, turn, req.text, active, d, clock, details, pending=context.get("pending")
        )
        if handled:
            return response(handled, "task_control")
    if d["action"] == "review":
        return response(
            "请说一下要处理哪项任务。"
            if req.language.startswith("zh")
            else "Which task do you mean?",
            "clarification",
        )
    if d["action"] == "clarify":
        if d["kind"] == "hotel":
            details["pending"] = {"kind": "hotel"}
        return response(d["question"], "clarification", public=d["kind"] == "hotel")
    if d["kind"] == "hotel":
        answer, data = await hotel(state, turn, d, context, clock)
        details.update(data)
        return response(answer, "hotel", public=True)
    if d["kind"] == "personal":
        if d["mode"] in {"calendar", "email"}:
            permission = state.capability_registry.assess_domain(
                d["mode"] + "_read",
                granted_google_caps=await state.orchestrator._granted_google_caps(),
                local_sandbox_enabled=state.settings.enable_local_mail_cal_sandbox,
            )
            if permission["availability"] != "ready":
                return response("请先在应用中授权相应的个人服务，再继续。", "handoff")
        result = await ask(
            state.journal,
            PersonalRequest(
                query=req.text, language=req.language, mode=d["mode"], context="session:" + turn.sid
            ),
            run_id=turn.turn_id,
            delegated=True,
            deadline=clock,
        )
        return response(result["answer"], "personal", tokens=result.get("tokens"))
    ack, task_id = "", None
    if d["kind"] in {"mixed", "agent"} and d["background"]:
        ack, task_id = await background(
            state, turn, d, context, web_delivery=req._web_delivery, language=req.language
        )
        if task_id:
            details["task_session_id"] = task_id
        if d["kind"] != "mixed":
            return response(ack, "background" if task_id else "handoff", task_id=task_id)
    from aegis_pa.qa import run

    query = d.get("qa_text") or req.text.strip()
    public = public_request(query)
    try:
        result = await run(
            query=query,
            out_language=req.language,
            response_mode="summary",
            timezone=req.timezone,
            latitude=req.latitude,
            longitude=req.longitude,
            user_id=turn.ctx.user_id,
            history=context["recent_turns"] if public else [],
            decision=d["selection"],
        )
    except Exception:
        if task_id:
            return response(ack + "本次即时查询未完成。", "mixed", task_id=task_id)
        raise
    route = result["route"]
    answer = result["answer"]
    if not answer:
        raise ValueError("Missing answer")
    return response(
        answer + ack,
        "mixed" if task_id else route,
        public=public and not task_id and not result.get("degraded"),
        task_id=task_id,
    )
