# 统一问答入口，只串起调度和能力。原位置：service/router.py；保留原分支和失败行为。

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime

from aegis_pa.llm.route_budget import route_budget
from aegis_pa.qa.capabilities.base import CapabilityRequest, Handoff, ParamsResult
from aegis_pa.qa.capabilities.registry import for_intent
from aegis_pa.qa.language import normalize_language
from aegis_pa.qa.service.model_gateway import (
    ModelCallContext,
    ModelContentError,
    ModelServiceError,
    set_flow,
)

from .clarification_review import _review_clarification
from .decision import AssistantHints, RouterDecision
from .ownership import external_price_subject, ownership_override_reason
from .router import _pick_route
from .router_validation import validate_router_decision
from .safety import _PROTECTION_PRIORITY, _protection_pick
from .status_task import emit_turn_status
from .to_params import _decision_to_pick
from .trace import _node, _picked_summary, _retry_summary

logger = logging.getLogger(__name__)

# 询问模型该用哪种功能，并检查它的决定能否继续执行。
async def _select(query, processing_language, model_context, history, request_now, rid, repair_context=None, *, assistant=None):
    # 节点一：任何能力执行前，Router 原文必须通过同一个本地合同。
    route_started = time.perf_counter()
    attempts: list[dict] = []
    validated_decision: RouterDecision | None = None
    sticky_protection = "none"
    for attempt_number in (1, 2):
        budget = route_budget.get()
        if attempt_number == 2 and budget and (
            budget.attempts >= 2 or budget.cutoff - asyncio.get_running_loop().time() < 0.75
        ):
            logger.info("链路 %s | Router 重判预算不足", rid)
            break
        raw = None
        field_diff = None
        field_errors = []
        corrections = []
        try:
            # Leave time to persist a local clarification even if the first
            # request hangs until the end of a short interactive deadline.
            cutoff = budget.cutoff - 0.15 if budget else None
            async with asyncio.timeout_at(cutoff):
                raw = await _pick_route(
                    query,
                    processing_language,
                    model_context,
                    history,
                    repair_context,
                    request_now,
                    **({"assistant": assistant} if assistant is not None else {}),
                )
        except (ModelServiceError, TimeoutError):
            if attempts and (sticky_protection != "none"
                             or attempts[0]["errors"] == ["clarification_history_resolvable"]):
                break
            raise
        except ModelContentError:
            logger.warning(
                "链路 %s | Router 第%d次内容合同失败",
                rid,
                attempt_number,
            )
            result_errors = ["router_response_contract_error"]
            decision = None
            protection = "none"
        else:
            validation = validate_router_decision(
                raw,
                processing_language,
                allow_weather_query_extra_fields=attempt_number == 2,
                # 只告诉校验器有几轮历史，不给历史内容。
                history_turns=len((history or [])[-5:]),
                allow_assistant=assistant is not None,
            )
            result_errors = validation.errors
            decision = validation.decision
            protection = validation.protection
            field_diff = validation.field_diff
            field_errors = validation.field_errors
            corrections = validation.corrections
            # 有历史时 Router 判成反问，十有八九是历史里其实已经够答（10.20 复测 18 次反问错 14 次，
            # 如历史讲“银行的行读háng”，问“那行李里的这个字呢”却反问“哪个字”）。
            # Router 一次要判断的事太多；单独再问一次只看历史的小步骤，只在第一次判定时做。
            if (
                attempt_number == 1
                and not result_errors
                and decision is not None
                and decision.intent == "clarification"
                and (decision.data_dependency == "public_missing_parameter"
                     or decision.context_dependency == "follow_up")
                and history
            ):
                try:
                    # Optional review must not discard a valid clarification
                    # or start a third call after transport failover.
                    if budget and (budget.attempts >= 2 or
                            budget.cutoff - asyncio.get_running_loop().time() < 0.75):
                        review, review_answer = "clarify", ""
                    else:
                        async with asyncio.timeout_at(budget.cutoff - 0.1 if budget else None):
                            review, review_answer = await _review_clarification(
                                rid, query, history, processing_language, model_context,
                            )
                except (ModelServiceError, TimeoutError):
                    if not budget:
                        raise
                    corrections.append("clarification_review:unavailable")
                    review, review_answer = "clarify", ""
                except ModelContentError:
                    # 复核本身答得不合格时不影响主流程，保留 Router 原来的反问。
                    logger.warning("链路 %s | 反问复核返回不合格，保留原反问", rid)
                    review, review_answer = "clarify", ""
                if review == "answer":
                    # 历史够答：改成直接回答，答案用复核写的，后面照常公共收尾。
                    decision = decision.model_copy(update={
                        "intent": "direct_answer", "answer": review_answer, "answer_form": "direct",
                        "freshness": "not_applicable", "data_dependency": "none",
                    })
                    corrections.append("clarification_review:answer")
                elif review == "clarify" and review_answer:
                    decision = decision.model_copy(update={"answer": review_answer, "answer_language": processing_language})
                    corrections.append("clarification_review:focused_question")
                elif review == "lookup" and (not budget or budget.attempts < 2):
                    # 对象已确定、要查外部信息：让 Router 带着说明重判一次，换成查询路由。
                    result_errors = ["clarification_history_resolvable"]

        if result_errors or corrections:
            logger.log(
                logging.INFO
                if result_errors == ["date_semantic_confirmation_required"]
                else logging.WARNING
                if result_errors
                else logging.INFO,
                "链路 %s | Router 第%d次校验 | errors=%s | fields=%s | diff=%s | corrections=%s",
                rid, attempt_number, result_errors, field_errors, field_diff, corrections,
            )
        if (
            _PROTECTION_PRIORITY[protection]
            > _PROTECTION_PRIORITY[sticky_protection]
        ):
            sticky_protection = protection
        attempts.append(
            {
                "errors": result_errors,
                "decision": decision,
                "protection": protection,
                "field_diff": field_diff,
            }
        )
        if not result_errors:
            validated_decision = decision
            break
        repair_context = {
            "previous_output": raw,
            "errors": result_errors,
            "field_diff": field_diff,
            "field_errors": field_errors,
        }

    # 复核要求换成查询路由，但重判仍不合格时，退回第一次的反问，不让整个请求报错。
    if (
        validated_decision is None
        and attempts[0]["errors"] == ["clarification_history_resolvable"]
    ):
        validated_decision = attempts[0]["decision"]
        logger.warning("链路 %s | 反问复核后重判不合格，保留原反问", rid)

    force_local_protection = any(
        attempt["errors"] and attempt["protection"] != "none"
        for attempt in attempts
    )
    if sticky_protection != "none":
        picked = _protection_pick(sticky_protection, processing_language)
    elif validated_decision is not None:
        if (validated_decision.intent in {"halliday_knowledge", "websearch"}
                and (product := external_price_subject(query, history))):
            validated_decision = RouterDecision(
                intent="websearch", route="websearch", freshness="current",
                data_dependency="public", context_dependency="follow_up",
                resolved_question=f"{product} {query}", search_effort="fast",
                history_answerable=False,
            )
        picked = _decision_to_pick(validated_decision, processing_language)
    else:
        # 多轮字段二次仍不合规时不兜底：看不懂的追问不能继续送去回答。
        # 单独打一行只含错误码的日志，便于统计这类失败的比例。
        history_errors = [
            code for code in attempts[-1]["errors"]
            if code == "context_dependency_invalid"
        ]
        if history_errors:
            logger.warning(
                "链路 %s | 历史依赖校验失败 | reason=%s", rid, ",".join(history_errors)
            )
        # 两次结构校验都失败属于依赖故障，不能把固定提示当作正常答案。
        raise ModelContentError("Router 返回内容经过纠正仍不符合结构合同")

    # 节点一之后：Router 把产品问题判给外部查询或模型直答时，按原问题拉回产品链路。
    # 安全出口和其他专用能力不参与，守卫只在确定归属时改写执行路由。
    ownership_override = (
        ownership_override_reason(query, validated_decision, history)
        # 网页搜索需要等能力补全问题和资料时段后再判断，避免丢失旧守卫上下文。
        if sticky_protection == "none" and validated_decision is not None and validated_decision.intent != "websearch"
        else None
    )
    if ownership_override:
        _node(
            rid,
            "归属守卫",
            f"{validated_decision.intent} → halliday_knowledge（{ownership_override}）",
            time.perf_counter() - route_started,
        )
        picked = ("halliday_knowledge", {"identity": ownership_override == "assistant_identity"})

    final_intent = (
        "safety"
        if sticky_protection != "none"
        else "halliday_knowledge"
        if ownership_override
        else validated_decision.intent
        if validated_decision is not None
        else "router_validation_fallback"
    )
    translation_task = (
        f"是（目标={validated_decision.target_language}）"
        if validated_decision is not None
        and validated_decision.intent == "translation"
        else "否"
    )
    # 网页问题的档位（给 Perplexity 用）：普通 websearch 取 Router 输出的 search_effort，漏写按 fast；
    # 其他路由写“-”。
    # 例：“链路 a1b2c3 | 路由 → websearch/websearch | 档位=low | 翻译任务=否 | 重判=未触发 | 0.54s”。
    search_effort = (
        (validated_decision.search_effort or "fast(未输出)")
        if final_intent == "websearch" and validated_decision is not None
        else "-"
    )
    logger.info(
        "链路 %s | 路由 → %s | 档位=%s | 翻译任务=%s | 重判=%s | %.2fs",
        rid,
        _picked_summary(picked, final_intent),
        search_effort,
        translation_task,
        _retry_summary(attempts),
        time.perf_counter() - route_started,
    )
    # 有历史时第一步结论：历史能否直接回答。摘了几条事实由 chat 作答一步的“直接回答”日志记录。
    # 例：“链路 a1b2c3 | 历史直答 | history_answerable=True”。
    if history and validated_decision is not None:
        logger.info(
            "链路 %s | 历史直答 | history_answerable=%s", rid, validated_decision.history_answerable,
        )
    # 多轮依赖判断结果：只打档位和补全问题的字数，不打历史和改写原文。
    if history and validated_decision is not None and validated_decision.intent not in {"weather", "time", "websearch"}:
        logger.info(
            "链路 %s | 历史依赖 | context_dependency=%s resolved_question_len=%s",
            rid,
            validated_decision.context_dependency,
            len(validated_decision.resolved_question)
            if validated_decision.resolved_question
            else "-",
        )

    return picked, validated_decision, force_local_protection, final_intent

# 复核结论 lookup 时交给填参模型的说明：对象已能从历史确定，这次不要再反问。
_LOOKUP_REVIEW_NOTE = "反问复核确认：本轮要问的对象、地点或时间已能从reference_history确定，请直接用历史补全参数，不要反问用户。"


# 天气、时间或搜索要反问时，先看前面的对话是否已经说清楚。
async def _review_params_clarification(capability, clarification: ParamsResult, request: CapabilityRequest):
    """天气时间、网页搜索的填参步骤要反问时，有历史就先复核一次，和 Router 反问走同一个复核步骤。

    为什么：参数从 Router 拆出去后，缺地点、缺时间的反问改由填参步骤发出，
    不复核就会把“历史已说过杭州，本轮问『那后天呢』”这类题直接反问用户。
    复核三种结论（见 clarification_review.py）：
    - answer：历史够答 → 用复核写的答案，按普通直接回答输出；
    - lookup：对象能从历史确定 → 带复核说明让本能力重新填一次参数（只重填这一次，再反问就照常输出）；
    - clarify：确实分不清 → 保留原反问。
    复核本身答得不合格时也保留原反问，不影响主流程。
    """
    try:
        review, review_answer = await _review_clarification(
            request.rid, request.question, request.history, request.processing_language, request.model_context,
        )
    except ModelContentError:
        logger.warning("链路 %s | 填参反问复核返回不合格，保留原反问", request.rid)
        return clarification
    if review == "answer":
        return await for_intent("direct_answer").run({
            "answer": review_answer, "answer_language": request.processing_language, "answer_form": "direct",
        }, request)
    if review == "lookup":
        return await capability.answer(request, history_review=_LOOKUP_REVIEW_NOTE)
    return replace(clarification, answer=review_answer) if review_answer else clarification


@dataclass(frozen=True)
class SelectedRoute:
    """Validated internal decision. Never accept this object from an HTTP payload."""
    picked: tuple
    decision: RouterDecision | None
    force_local: bool
    intent: str
    request_now: datetime
    query: str
    history: str
    language: str

    def check(self, query, history, language):
        if (query, _history_key(history), language) != (self.query, self.history, self.language):
            raise ValueError("A route belongs to one request and its exact history")


def _history_key(history):
    return json.dumps((history or [])[-5:], sort_keys=True, ensure_ascii=False)


def lookup_route(query, history, language, intent, params=None) -> SelectedRoute:
    """Bind an explicit lookup or the public clause of one validated mixed request."""
    if intent not in {"weather", "time"}:
        raise ValueError("Unsupported instant lookup")
    decision = RouterDecision(
        intent=intent, freshness="current", data_dependency="public", route=intent,
        context_dependency="standalone" if history else None,
    )
    return SelectedRoute(
        (intent, params or {}), decision, False, intent, datetime.now().astimezone(),
        query, _history_key(history), normalize_language(language),
    )


def direct_route(query, history, language) -> SelectedRoute | None:
    from aegis_pa.qa.capabilities.timeweather.direct import explicit_request

    if params := explicit_request(query, normalize_language(language)):
        return lookup_route(query, history, language, params["intent"], params)
    return None


async def select_route(
    query: str, history=None, out_language: str = "zh-CN", model_context=None,
    *, allow_direct: bool = True, assistant: AssistantHints | None = None,
) -> SelectedRoute:
    now = datetime.now().astimezone()
    language = normalize_language(out_language)
    model_context = model_context or ModelCallContext(trace_id=uuid.uuid4().hex)
    if allow_direct and (direct := direct_route(query, history, language)):
        return direct
    route = await _select(
        query, language, model_context, (history or [])[-5:], now, uuid.uuid4().hex[:6],
        assistant=assistant,
    )
    return SelectedRoute(*route, now, query, _history_key(history), language)


# 接收一次问题，选好处理方式，调用对应功能并返回答案。
async def run(
    query: str,
    provider: str | None = None,
    response_mode: str = "raw",
    out_language: str = "zh-CN",
    model_context: ModelCallContext | None = None,
    history: list[dict[str, str]] | None = None,
    websearch_need_url: bool = False,
    longitude: float | None = None,
    latitude: float | None = None,
    timezone: str | None = None,
    user_id: str | None = None,
    *, decision: SelectedRoute | None = None,
) -> dict:
    # 1. 准备请求：统一回复语言，补齐日志标识并开始计时，方便追踪这次问答。
    out_language = normalize_language(out_language)
    rid = uuid.uuid4().hex[:6]  # 本次请求的短标识，用来把同一条链路的几行日志串起来
    model_context = model_context or ModelCallContext()
    if not model_context.trace_id:
        model_context = replace(model_context, trace_id=uuid.uuid4().hex)
    # 把最终生效的 trace_id（含上面生成的兜底值）绑进日志上下文，
    # 保证本次请求每条 JSON 日志的 trace_id 字段都有值。
    selection = decision
    started = time.perf_counter()
    processing_language = out_language
    app_summary = (
        f" | app={json.dumps(model_context.app_name[:64], ensure_ascii=False)}"
        if model_context.app_name
        else ""
    )
    logger.info(
        "链路 %s | 请求 → 问题字符数=%s | 历史轮数=%s | 语种=%s%s",
        rid,
        len(query),
        len((history or [])[-5:]),
        processing_language,
        app_summary,
    )

    request_now = selection.request_now if selection else datetime.now().astimezone()
    repair = None
    for route_attempt in (1, 2):
        if selection and route_attempt == 1:
            selection.check(query, history, out_language)
            if selection.intent == "assistant":
                raise ValueError("Assistant decisions must pass through the execution planner")
            picked, decision = selection.picked, selection.decision
            force_local, intent = selection.force_local, selection.intent
        else:
            picked, decision, force_local, intent = await _select(
                query, processing_language, model_context, history, request_now, rid, repair,
            )
        # 3. 调用选中的能力：把问题、历史、语言、位置等信息一起交给它。
        request = CapabilityRequest(
            question=query, history=(history or [])[-5:], processing_language=processing_language,
            response_mode=response_mode, provider=provider, websearch_need_url=websearch_need_url,
            now=request_now, user_id=user_id, longitude=longitude, latitude=latitude,
            timezone=timezone, model_context=model_context, rid=rid, started=started,
            resolved_question=decision.resolved_question if decision else None,
            context_dependency=decision.context_dependency if decision else None,
            router_intent=intent,
            search_effort=decision.search_effort if decision else None,
            force_local_protection=force_local,
            allow_not_mine=route_attempt == 1,
        )
        # 时间能力退回（问的是开没开盘、营业没有）后，Router 重选仍是 time 时，直接改走网页搜索：
        # 被 time 退回的只有这类要查当地交易或营业时段的题，再交给 time 只会报错（2026-10-29 实测 502）。
        if (repair and repair.get('previous_output') == 'time' and intent == 'time'
                and request.context_dependency != 'follow_up'):
            _node(rid, "退回重选", "独立问题仍选 time → 改走网页搜索", 0)
            intent = 'websearch'
            request = replace(request, router_intent=intent)
        capability = for_intent(intent)
        # 记下这次走的流程，后面各步骤按 thinking.flows[流程] 决定要不要先想
        set_flow(intent)
        emit_turn_status(query, intent, history)
        # 3.0 判成“设备定位”（附近的店、本地服务）时先不急着拒绝：让网页搜索的填参看一眼，
        # 原话或历史里已经有明确地区（如“我在卡尔加里”“Rocky Mountain House 附近”）就照常网页搜索；
        # 缺地区或不归网页搜索时，按原来的固定拒绝文案处理。只有这类题会多一次模型调用（2026-10-29）。
        if (intent == 'unsupported_private_action' and decision is not None
                and decision.data_dependency == 'device_location'):
            searched = await _search_if_place_given(request, rid)
            if searched is not None:
                return searched.to_dict()
        if intent in {"weather", "time"} and selection and route_attempt == 1 and picked[1]:
            result = await capability.run(picked[1], request)
        elif intent in {'weather', 'time', 'websearch'}:
            # 3.1 天气、时间、搜索：先由能力自己调用模型补齐查询条件，再执行。
            result = await capability.answer(request)
        else:
            # 3.2 其他能力：直接用 Router 给的参数执行；产品问答补上用户原话（追问由产品能力自己补全），翻译补上目标语言。
            params = dict(picked[1])
            if capability.name == 'halliday':
                params.update(question=request.task_question)
            if capability.name == 'translation':
                params['target_language'] = decision.target_language
            result = await capability.run(params, request)

        # 4. 处理特殊结果：需要反问、选错能力或转交其他能力时，按下面的分支继续。
        if isinstance(result, ParamsResult) and result.kind == 'clarification' and request.history:
            # 4.1 准备反问但已有历史：先复核历史是否够用，可能直接回答、重填查询条件或保留反问。
            result = await _review_params_clarification(capability, result, request)
        if isinstance(result, ParamsResult):
            if result.kind == 'not_mine':
                # 4.2 能力说“不归我处理”：带原因回到第2步；只允许第一次执行时这样退回。
                if route_attempt == 2:
                    result = await for_intent('clarification').run(
                        {'answer_form': 'clarification'}, request,
                    )
                    return result.to_dict()
                repair = {'errors': ['capability_not_mine'], 'previous_output': intent}
                continue
            # 4.3 仍需用户补充信息：把反问交给聊天能力整理，随后走第5步返回。
            result = await for_intent('clarification').run({
                'answer': result.answer, 'answer_language': out_language, 'answer_form': 'clarification',
            }, request)
        if isinstance(result, Handoff):
            # 4.4 当前能力请求转交：直接调用接手的能力，不回第2步。现在有两种：
            # 网页搜索发现是 Halliday 产品问题 → 产品知识；产品问答发现问的是 Halliday 以外的公开地点或商家 → 网页搜索；
            # 直接回答发现历史里没有、要上网查的公开信息 → 网页搜索。
            # 转交后不允许再转回去（allow_not_mine=False），避免两边来回推。
            # 例外：直接回答转过来的、且本轮还没重选过路，网页搜索可以说“不归我”（如其实是天气题），退回第2步重选一次。
            handoff_request = replace(request, router_intent=result.intent,
                                      allow_not_mine=request.allow_not_mine and capability.name == 'chat')
            # 转交后按接手的流程配置思考（如产品问答转给网页搜索，就用 thinking.flows.websearch）
            set_flow(result.intent)
            if result.intent == 'websearch':
                # 网页搜索要自己补查询条件，走 answer()；需要反问时交给聊天能力写问句。
                result = await for_intent('websearch').answer(handoff_request)
                if isinstance(result, ParamsResult) and result.kind == 'not_mine':
                    _node(rid, "转交退回", "网页搜索说不归它 → 回到选路重选", 0)
                    repair = {'errors': ['capability_not_mine'], 'previous_output': 'websearch'}
                    continue
                if isinstance(result, ParamsResult):
                    result = await for_intent('clarification').run({
                        'answer': result.answer, 'answer_language': out_language, 'answer_form': 'clarification',
                    }, handoff_request)
            else:
                result = await for_intent(result.intent).run(dict(result.params), handoff_request)
        # 5. 返回结果：能力内部已完成所需的答案整理，这里转成接口使用的字典并结束本次请求。
        return result.to_dict()
    # 防止重选结束后仍没有结果：抛出异常，由接口层处理，不能把失败当正常答案返回。
    raise ModelContentError('没有可执行能力')


async def _search_if_place_given(request: CapabilityRequest, rid: str):
    """“设备定位”题的复查：网页搜索填参能从原话或历史里找到明确地区，就改走网页搜索并返回结果；否则返回 None。"""
    from aegis_pa.qa.capabilities.common.model_steps import fill_params
    websearch = for_intent('websearch')
    try:
        filled = await fill_params(websearch, request)
    except ModelContentError:
        _node(rid, "设备定位复查", "填参不合格，保持拒绝", 0)
        return None
    if filled.kind != 'params':
        _node(rid, "设备定位复查", f"保持拒绝（{filled.kind}）", 0)
        return None
    _node(rid, "设备定位复查", "原话或历史里有明确地区 → 改走网页搜索", 0)
    result = await websearch.answer(replace(request, allow_not_mine=False))
    return None if isinstance(result, (ParamsResult, Handoff)) else result
