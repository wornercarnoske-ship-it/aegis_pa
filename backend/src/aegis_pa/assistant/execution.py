from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import UTC, datetime

from aegis_pa.assistant.direct_memory import hotel_preference, manage
from aegis_pa.assistant.meeting import recall
from aegis_pa.connectors.travel_hotel import _nightly_price
from aegis_pa.harness.safety import TurnTaintState, redact_sensitive_text
from aegis_pa.intent import decide, extract_public_entities
from aegis_pa.intent import is_public_question as public_request
from aegis_pa.intent.controls import control
from aegis_pa.llm.route_budget import STAGE_SECONDS
from aegis_pa.llm.router import ToolCallItem
from aegis_pa.memory.assistant import ask
from aegis_pa.memory.common import Conflict
from aegis_pa.memory.contracts import PersonalRequest
from aegis_pa.memory.meeting_dialog import recall_history
from aegis_pa.memory.model import ModelUnavailable
from aegis_pa.runtime.answer_step import omit_unrequested_codes
from aegis_pa.runtime.approval_dialog import cancel_pending
from aegis_pa.runtime.capabilities import DEFAULT_CAPABILITY_DOMAINS, blocked_reply
from aegis_pa.runtime.deadline import Deadline, deadline_scope
from aegis_pa.runtime.public_search import PublicScope, approved_terms, public_scope
from aegis_pa.runtime.request_policy import playback_stop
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
    if decision["slots"].get("budget_clarification"):
        from aegis_pa.runtime.hotel_budget import ASK_PRICE

        return ASK_PRICE, {"pending": {"kind": "hotel"}}
    terms = approved_terms(original, voice=True)
    # A validated lodging request may be implicit ("找个落脚的地方").
    # Add only the fixed category. All externally visible values still need
    # independent owner evidence in approved_terms or inherited().
    if public_request(original) and not PublicScope(terms).has_hotel_goal:
        terms.append("酒店")
    scope = PublicScope(terms, strict_exfil_guard=True)
    if (context.get("pending") or {}).get("kind") == "hotel":
        scope.refine_hotel(original, waiting=True)
    scope.inherit_locations(inherited(decision, context))
    prior = context.get("pending") or {}
    if (
        decision.get("hotel_followup")
        and args.get("max_price_cny")
        and scope.hotel_budget_state == "absent"
        and prior.get("city") == args["city"]
        and prior.get("max_price_cny") == args["max_price_cny"]
    ):
        scope.hotel_budget_state = "set"
        scope.hotel_limit = args["max_price_cny"]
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
    # An owner default is not permission to send that price to a public search provider.
    if not args.get("max_price_cny") and scope.hotel_budget_state == "absent":
        scope.require_room_prices = bool(context.get("profile_hotel_limit"))
    token = public_scope.set(scope)
    try:
        # Filtered searches can require web retrieval and extraction. Leave
        # enough time to persist a useful reply even on a short caller budget.
        from aegis_pa.qa.service.model_gateway import bindings

        qa_turn = bindings.get()
        remaining = (
            clock.remaining_ms if qa_turn and qa_turn.reserved else max(0, clock.remaining_ms - 300)
        )
        budget = clock.capped(min(state.settings.assistant_hotel_timeout_ms, remaining))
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
    ceiling = args.get("max_price_cny") or context.get("profile_hotel_limit")
    options = []
    unpriced = []
    for row in rows:
        name = row.get("name")
        if not name or len(name) > 64 or not public_request(name) or re.search(r"[<>\n]", name):
            continue
        price = row.get("price_cny_est")
        amount = _nightly_price(row)
        if amount:
            if not ceiling or amount <= ceiling:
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
    if result.details.get("provider") == "lvwo":
        return (
            f"{city}每晚 {ceiling} 元以内可参考{'、'.join(options)}。"
            "以上是驴窝预订网的公开起价，未核实入住当天的房价和余房。"
        ), info
    constraint = f"每晚{ceiling}元以内" if ceiling else ""
    return (
        f"{city}{constraint}可参考{'、'.join(options)}。价格以预订平台为准，请自行确认下单。",
        info,
    )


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

        details["task_session_id"] = target["id"]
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
            if checked.get("report_status"):
                interruption["report_others"] = [t["id"] for t in active if t["id"] != chosen["id"]]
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
        # Return only confirmed control receipts, never the raw task transcript.
        turn.control_receipt = {
            k: result[k]
            for k in (
                "status",
                "interruption_kind",
                "task_session_id",
                "run_id",
                "job_id",
                "steered",
                "options",
            )
            if k in result
        }
        if result.get("steered"):
            return "已将补充条件转交给后台任务。"
        return result.get("content") or "已收到你的补充。"
    return None


def _reference(turn):
    stamp = ((turn.node or {}).get("meta") or {}).get("received")
    return datetime.fromtimestamp(stamp, UTC) if stamp is not None else datetime.now(UTC)


async def background(
    state, turn, decision, context, *, web_delivery=False, language="zh-CN", timezone=None
):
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
    plan.reference_time = _reference(turn).isoformat()
    plan.request_timezone = timezone or "Asia/Shanghai"
    plan.web_delivery = web_delivery
    plan.inherited_public_entities = inherited(decision, context)
    if decision["capability"] == "hotel_compare":
        # A follow-up such as "compare five" can omit both city and category.
        # Pass validated fields, never a planner rewrite or prior tool output.
        slots = decision["slots"]
        plan.hotel_refinement = {"verified_city": slots["city"]}
        if "max_price_cny" in slots:
            plan.hotel_refinement.update(
                hotel_budget_state="set", hotel_limit=slots["max_price_cny"]
            )
        if slots.get("area"):
            plan.hotel_refinement["hotel_area"] = slots["area"]
    plan.should_spawn_task = True
    plan.route = "spawn_task"
    # This independent durable task has a different deadline from the voice acknowledgement.
    with deadline_scope(None):
        task_ms = state.settings.assistant_task_timeout_ms

        # Once we enter the durable submission, an ASR disconnect must not
        # turn an accepted job into a cached error. Keep the acknowledgement
        # within the original short admission deadline.
        async def submit_once():
            async with asyncio.timeout_at(getattr(turn, "admission_cutoff", None)):
                return await state.orchestrator.spawn_task_session(
                    main_session_id=turn.sid,
                    user_message=message,
                    plan=plan,
                    deadline=Deadline.start(task_ms),
                    model_override=turn.model_override,
                    task_timeout_seconds=task_ms / 1000,
                    tenant=turn.ctx,
                )

        submission = asyncio.create_task(submit_once())
        try:
            task = await asyncio.shield(submission)
        except asyncio.CancelledError:
            try:
                task = await submission
            except Exception:
                pass
            else:
                if "dispatch_result" not in task:
                    turn.accepted_task = task["id"]
            raise
    if "dispatch_result" in task:
        raise RuntimeError("Background submission failed")
    turn.accepted_task = task["id"]
    # Only expose the committed submission, not a later query against a mutable
    # branch. The voice protocol stays compact and uses just task_id.
    turn.submission_receipt = {
        "task": task,
        "plan": plan.to_dict(),
        "job_id": task.get("job_id"),
        "run_id": task.get("task_run_id") or task.get("job_id"),
    }
    return "已开始处理，完成后会通知你。", task["id"]


async def execute(state, turn, req, context, clock, emit, *, active=None):
    if active is None:
        active = await state.orchestrator.list_active_tasks(turn.sid)
    context["active_tasks"] = active
    from aegis_pa.qa import qa_scope

    async def partial(text):
        # Emit only public QA after route selection. Never leak private intermediate steps.
        if turn.stream_public:
            await emit(redact_sensitive_text(omit_unrequested_codes(req.text, text))[0])

    turn.stream_public = False

    with qa_scope(
        llm_router=state.llm_router,
        redis_cp=state.redis_cp,
        turn_id=turn.turn_id,
        on_partial=partial if public_request(req.text) else None,
        timeout_ms=clock.remaining_ms,
    ) as usage:
        usage.reserved = True
        usage.interactive = not getattr(turn, "workbench", False)
        usage.model_override = getattr(turn, "model_override", None)
        result = await _execute(state, turn, req, context, clock, active)
        result["tokens"] += usage.tokens
        return result


async def _execute(state, turn, req, context, clock, active):
    details = {}

    def response(text, route, *, public=False, tokens=0, task_id=None):
        return {
            "text": redact_sensitive_text(omit_unrequested_codes(req.text, text))[0],
            "route": route,
            "tokens": tokens or 0,
            "public": public,
            "details": details,
            "task_id": task_id,
        }

    if playback_stop(req.text):
        return response("已停止本次播报。", "playback")
    if not getattr(turn, "approval_checked", False):
        receipt = await cancel_pending(
            state.runtime, turn.sid, req.text, turn.node["parent_id"], active_tasks=active
        )
        if receipt:
            return response(receipt, "approval")
    context["bound_meeting"] = bool(req._meeting_id)
    context = dict(
        context, reference_time=_reference(turn), timezone=req.timezone or "Asia/Shanghai"
    )
    d = await decide(
        req.text,
        context=context,
        turn_id=req.turn_id,
        language=req.language,
        user_id=turn.ctx.user_id,
    )
    cap = d.get("capability")
    personal_mode = d.get("mode")
    markdown = getattr(state.journal, "direct", False)
    if req._meeting_id and (personal_mode in {"history", "decisions"} or cap == "meeting"):
        details.update(private_context=True, private_memory=True)
        excerpt, tokens = await recall(state, turn, req)
        return response(excerpt, "meeting", tokens=tokens)
    if (
        markdown
        and d["kind"] != "mixed"
        and (
            cap in {"meeting", "memory", "memory_read", "memory_task"}
            or personal_mode in {"preferences", "history", "decisions"}
        )
    ):
        details.update(private_context=True, private_memory=True)
        kwargs = dict(
            pending=context.get("pending"),
            timezone=context["timezone"],
            reference=context["reference_time"],
        )
        try:
            if cap == "meeting" or personal_mode in {"history", "decisions"}:
                answer, cursor = await recall_history(state.journal, req.text, **kwargs)
                details["pending"] = cursor
                return response(answer, "meeting")
            reply, cursor, action = await manage(
                state.journal,
                req.text,
                node_id=turn.node["id"],
                capability=cap or "memory_read",
                **kwargs,
            )
        except Conflict:
            return response("个人记忆已变化，请重新确认。", "clarification")
        except (KeyError, ValueError):
            return response("无法确认这条记录，未更改记忆。请明确要处理的事项。", "clarification")
        except ModelUnavailable:
            return response("暂时无法核实请求，未执行操作。请重试。", "clarification")
        details["pending"] = cursor
        if action and action.also:
            # Follow-up runs after commit. Never leak the preference clause to public search.
            try:
                from aegis_pa.intent.router import _hotel_plan

                if action.also == "hotel":
                    plan = _hotel_plan(action.request, context, req.language, False, False)
                    if plan["action"] == "clarify":
                        return response(reply + " " + plan["question"], "personal")
                    if not plan["slots"].get("max_price_cny"):
                        context["profile_hotel_limit"] = await hotel_preference(state, req.text)
                    extra, _ = await hotel(state, turn, plan, context, clock)
                else:
                    from aegis_pa.qa import run

                    if not public_request(action.request):
                        raise PermissionError
                    decision = await decide(action.request, context={}, language=req.language)
                    sel = decision.get("selection")
                    if not sel or sel.intent != action.also:
                        raise ValueError
                    extra = (
                        await run(
                            query=action.request,
                            out_language=req.language,
                            timezone=req.timezone,
                            latitude=req.latitude,
                            longitude=req.longitude,
                            response_mode="summary",
                            user_id=turn.ctx.user_id,
                            history=[],
                            decision=sel,
                        )
                    )["answer"]
            except Exception:
                extra = "后续查询未完成，请单独重试查询。"
            return response(reply + " " + extra, "mixed")
        return response(reply, "personal")
    if d.get("mode") or d.get("capability") in {"compose_mail", "calendar_write", "synthesis"}:
        details["private_context"] = True
    if (
        d["kind"] == "mixed"
        and d["selection"].intent == "weather"
        and not public_request(req.text)
        and not extract_public_entities(d["qa_text"])
        and req.latitude is None
    ):
        # An account lookup must not furnish coordinates for the public part.
        return response(
            "请单独指定公开天气查询的地点。"
            if req.language.startswith("zh")
            else "Please specify a public location for the weather lookup.",
            "clarification",
        )
    if d.get("needs_source"):
        return response(
            "请提供要处理的原文。我没有读取账号内容。"
            if req.language.startswith("zh")
            else "Please provide the source text. I haven't accessed your account.",
            "clarification",
        )
    if d.get("unchanged"):
        return response(
            "已保持原状，未执行操作。" if req.language.startswith("zh") else "No changes made.",
            "task_control",
        )
    check_recent = (
        d.get("missing_task")
        and re.search(r"刚才|刚刚", req.text)
        and not re.search(r"取消|停止|停掉", req.text)
    )
    if not active and (check_recent or d.get("background")):
        previous = ((getattr(turn, "before", None) or {}).get("turns") or [{}])[-1]
        sid = previous.get("task_session_id")
        if sid and (check_recent or time.time() - previous["received"] < 10):
            task = await state.tree_store.get_session(sid)
            if task and task["parent_session_id"] == turn.sid:
                status = task.get("task_status")
                completed = {
                    "SUCCEEDED": "已完成",
                    "CANCELLED": "已取消",
                    "FAILED": "未完成",
                    "TIMED_OUT": "已超时",
                }
                # Coalesce an immediate identical read after a fast completion.
                # Do not suppress explicit retries of a failed job or new writes.
                repeat = (
                    status == "SUCCEEDED"
                    and d.get("capability") in {"research", "synthesis"}
                    and previous.get("route") == "background"
                    and public_request(req.text)
                    and task.get("task_goal") == req.text.strip()
                )
                if status in completed and (check_recent or repeat):
                    details["task_session_id"] = sid
                    return response(
                        f"刚才的后台任务{completed[status]}，可在任务中心查看。", "task_control"
                    )
    if d.get("missing_task"):
        return response(
            "当前没有可取消或查询的在办任务。"
            if req.language.startswith("zh")
            else "No matching task is active.",
            "task_control",
        )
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
        try:
            default = (
                None
                if not markdown or d["slots"].get("max_price_cny")
                else await hotel_preference(state, req.text)
            )
        except ModelUnavailable:
            return response("暂时无法核实个人预算，请提供本次预算后重试。", "clarification")
        if default:
            context["profile_hotel_limit"] = default
        answer, data = await hotel(state, turn, d, context, clock)
        if default:
            details.update(private_context=True, private_memory=True)
            return response(f"按你的出差偏好，每晚 {default} 元以内。{answer}", "hotel")
        details.update(data)
        if data.get("city") == d["slots"].get("city") and "max_price_cny" in d["slots"]:
            details["owner_limit_cny"] = d["slots"]["max_price_cny"]
        return response(answer, "hotel", public=True)

    async def personal():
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
                query=d["text"],
                language=req.language,
                mode=d["mode"],
                context="session:" + turn.sid,
                timezone=context["timezone"],
                reference_time=context["reference_time"],
            ),
            run_id=turn.turn_id,
            delegated=True,
            deadline=clock,
        )
        return response(result["answer"], "personal", tokens=result.get("tokens"))

    if d["kind"] == "personal":
        if d["mode"] in {"preferences", "open", "decisions", "history", "voice"}:
            details.update(private_context=True, private_memory=True)
        return await personal()

    async def submit():
        start = time.monotonic()
        outcome = "error"
        try:
            admission = clock.capped(3000)
            turn.admission_cutoff = admission.cutoff
            async with admission.timeout():
                ack, task_id = await background(
                    state,
                    turn,
                    d,
                    context,
                    web_delivery=req._web_delivery,
                    language=req.language,
                    timezone=req.timezone,
                )
            outcome = "accepted" if task_id else "handoff"
            if task_id:
                details["task_session_id"] = task_id
            return response(ack, "background" if task_id else "handoff", task_id=task_id)
        finally:
            STAGE_SECONDS.labels("submit", outcome).observe(time.monotonic() - start)

    async def lookup():
        from aegis_pa.qa import run

        query = d.get("qa_text") or req.text.strip()
        public = public_request(query)
        standalone = d["kind"] != "mixed"
        if not public and d["selection"].intent in {"weather", "websearch", "time"}:
            return response("请另行提供可公开查询的条件。", "clarification")
        turn.stream_public = (
            public
            and standalone
            and d["selection"].intent
            in {"direct_answer", "translation", "halliday_knowledge", "websearch"}
        )
        result = await run(
            query=query,
            out_language=req.language,
            response_mode="summary",
            timezone=req.timezone,
            latitude=req.latitude,
            longitude=req.longitude,
            user_id=turn.ctx.user_id,
            history=context["recent_turns"] if public and standalone else [],
            decision=d["selection"],
        )
        if not result.get("answer"):
            raise ValueError("Missing answer")
        return response(
            result["answer"],
            result["route"],
            public=public and standalone and not result.get("degraded"),
        )

    if d["kind"] != "mixed":
        return await submit() if d["background"] else await lookup()

    # Only independently validated goals can reach here. Neither result is input
    # to the other. A transport failure cannot erase the sibling receipt.
    quick, work = await asyncio.gather(
        lookup(),
        personal() if d.get("mode") else submit(),
        return_exceptions=True,
    )
    for item in (quick, work):
        if isinstance(item, asyncio.CancelledError):
            raise item
    if isinstance(quick, Exception):
        quick = response("即时查询未完成。", "error")
    if isinstance(work, Exception):
        work = response(
            "个人查询未完成。" if d.get("mode") else "未确认后台任务受理，请查看任务列表。", "error"
        )
    details["outcomes"] = [quick["route"], work["route"]]
    return response(
        quick["text"] + " " + work["text"], "mixed", tokens=work["tokens"], task_id=work["task_id"]
    )
