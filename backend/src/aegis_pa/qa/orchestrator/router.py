# 总调度的 Router 调用和一次重判输入。原位置：service/router.py；保留原分支和失败行为。

import json
from datetime import date, datetime
from pathlib import Path
from aegis_pa.harness.safety import scrub_pii_for_memory
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.capabilities.common.model_steps import model_kwargs as _model_kwargs
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelCallContext
from .history import _HISTORY_NOTE, numbered_history

from .decision import AssistantHints

ASSISTANT_PROMPT = load_prompt(Path(__file__).parent / 'prompts/assistant.md')
SYSTEM_PROMPT = load_prompt(Path(__file__).parent / 'prompts/router.md')
HISTORY_PROMPT = load_prompt(Path(__file__).parent / 'prompts/history.md')

_ROUTER_FAILURE_ANSWERS = {
    "zh-CN": "我暂时无法处理这个问题，请稍后重试。",
    "en-US": "I'm unable to process this request at the moment. Please try again later.",
    "ja-JP": "現在このリクエストを処理できません。しばらくしてからもう一度お試しください。",
    "es-US": "No puedo procesar esta solicitud en este momento. Inténtalo de nuevo más tarde.",
    "ko-KR": "현재 이 요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.",
}

_REPAIR_ERROR_HINTS = {
    'clarification_history_resolvable': "上次选了clarification，但复核确认要问的对象已能从reference_history确定，不需要再问用户；请用历史补全对象，按问题类型选择websearch、weather、time等查询路由，不要再输出clarification。",
    'invalid_json': "上次输出不是单个合法 JSON 对象；请只返回一个完整 JSON，不要解释或代码块。",
    'schema_validation_error': "有字段类型或枚举值不符合合同；请按 System Prompt 的允许值重新生成完整 JSON。",
    'intent_conflict': "intent 不在合同允许值中；助理能力启用时可返回 assistant，其他只允许 safety、clarification、halliday_basic、halliday_knowledge、assistant_identity、unsupported_private_action、translation、direct_answer、weather、time、websearch。近3天新闻的 intent 仍是 websearch。",
    'field_set_conflict': '只返回所选意图的结果字段。多轮按历史规则输出 depends_on_history、history_answerable 和适用的 resolved_question。不要回传输入字段。时间、天气和普通搜索的专用填参字段交给能力。',
    'invalid_basic_topic': "basic_topic非法或与intent不匹配。当前助手身份使用assistant_identity，其他Halliday产品与助手咨询使用halliday_knowledge；两者只输出intent、freshness=stable、data_dependency=none、route=knowledge，不输出topic或答案。受限出行与产品咨询都使用halliday_knowledge；halliday_basic仅保留sensitive_refusal；safety与unsupported_private_action沿用各自合同。",
    'intent_route_conflict': "intent 与 route 不匹配；请先根据原问题重新判断 intent，再使用该 intent 合同规定的 route。",
    'freshness_conflict': "freshness 与当前 intent 不匹配；请使用该 intent 合同允许的值。",
    'data_dependency_conflict': 'data_dependency必须是合同允许的单个值；天气和网页查询填public，时间按是否需要公开地点数据选public或none；反问时缺公开参数填public_missing_parameter，意图仍不明确填none；不填地点或时间参数。',
    'scope_conflict': "scope 与当前 intent 不匹配；请使用该 intent 规定的 scope。",
    'resolved_question_conflict': "resolved_question 必须是脱离历史也能理解的非空完整问题。",
    'answer_content_conflict': "answer 必须非空、符合当前场景，并且不超过合同规定长度。",
    'answer_language_conflict': "answer_language 必须是规范 ll-RR，普通回答必须等于当前处理语种。",
    'answer_form_conflict': "answer_form 与当前 intent 不匹配；请按该 intent 合同输出。",
    'translation_language_conflict': "重新从 original_question 提取用户指定的目标语种。target_language 与 answer_language 必须相同，并使用完整 ll-RR；例如中文 zh-CN、英文 en-US、日文 ja-JP、韩文 ko-KR。其他语种也使用其实际 ll-RR，禁止把输入处理语种当成翻译目标。",
    'translation_form_conflict': "翻译场景的 answer_form 必须是 target_text_only，answer 只包含目标语言译文。",
    'router_call_error': "上次 Router 调用失败；请基于原问题返回一个完整且符合合同的 JSON。",
    'context_dependency_invalid': "有历史时用 JSON 布尔字段 depends_on_history 表示理解本轮任务是否需要历史：需要为 true，不需要为 false。不要输出 context_dependency。",
    'capability_not_mine': '上次选中的能力确认任务不归它处理；请重新理解用户原话和历史，选择正确能力，不要机械沿用上次intent。',
}

_DEFAULT_REPAIR_HINT = "上次结果未通过合同校验；请重新理解原问题并返回完整合法 JSON。"

# 告诉模型今天的日期、回复语言，以及当前可以使用哪些功能。
def _system_prompt(
    processing_language: str = "zh-CN",
    request_now: datetime | None = None,
    *,
    has_history: bool = False,
    assistant: AssistantHints | None = None,
) -> str:
    """Router 提示词与知识库开关无关：开关只决定固定答复从 MySQL 读还是用代码兜底文案，两种都能答。"""
    current_date = request_now.date().isoformat() if request_now else date.today().isoformat()
    sections = [SYSTEM_PROMPT]
    if has_history:
        sections.append(HISTORY_PROMPT)
    if assistant is not None:
        sections.append(ASSISTANT_PROMPT)
        if assistant.pending_kind in {"memory", "memory_choice", "meeting", "memory_recent"}:
            sections.append({
                "memory": "上轮正在设置个人记忆，等待回答单位/范围。答复包括单独的单位、确认、否定、撤销申请，必须输出 {\"intent\":\"assistant\",\"capability\":\"memory\"}，不选 direct_answer、clarification 或 hotel。新任务照常路由。",
                "memory_choice": "上轮等待用户处理记忆候选或选择记录，若本轮在回答则选 memory。",
                "meeting": "上轮给了会议结果。指代其场次、条目、原因或原文的追问用 meeting。要求记下其中事项用 memory_task。",
                "memory_recent": "上轮写入了个人记事。本轮查此项用 memory_read。表示纠错或该事项已结束（如物品已拿到、已离开停车场），属于更新记事，选择 memory。",
            }[assistant.pending_kind])
        else:
            sections.append("""当前没有任何待确认和待保存的记忆请求。不要假设存在要取消的旧操作。
No pending memory. Opting OUT of recording something does not request deletion of a stored fact. Descriptions (including a routine preference, someone's allowance, etc.) and negated requests not to store something are ordinary conversation. Use the following exact JSON for both:
{"intent":"direct_answer","freshness":"stable","data_dependency":"none","route":"model","answer_form":"direct"}
Only an actual instruction to save, correct, forget or adopt a default authorizes management. A normal question for personal information is read only.""")
        if assistant.bound_meeting:
            sections.append("有已绑定的实时会议。询问正在进行的本场会议请选 history，历史会议用 meeting。")
    if assistant and assistant.hotel_pending:
        sections.append("上一轮住宿查询仍在等待用户补充条件。")
    elif assistant and assistant.hotel_previous:
        sections.append("上一轮住宿查询已答复。仅表示收到不重复执行。")
    if assistant and assistant.active_tasks:
        sections.append("当前有在办任务。询问进展 task_status，终止 task_cancel，继续原工作 task_continue，补充或待答 task_control。以最终要求为准。")
    instructions = "\n\n".join(sections)
    return (
        f"{instructions}\n\n当前日期：{current_date}。"
        f"星期：{(request_now or datetime.now()).strftime('%A')}。"
        f"当前处理语种：{processing_language}。"
    )

# 准备本轮问题，并按需附上最近对话和上次判断的错误说明。
def _routing_input(
    query: str,
    history: list[dict[str, str]] | None,
    repair_context: dict | None = None,
) -> str:
    """首次保持短输入；重判补充上次原文、错误码和可执行修正说明。

    有历史时按 reference_history（最近 5 轮）+ history_note 交给 Router；
    没有历史时首次输入仍是用户原话，重判输入也不带任何历史键。
    """
    # 每轮历史带上轮次号 turn（最旧为 1），方便 Router 分清先后（后面轮次的修改优先）。
    # 例：两轮历史 → [{"turn": 1, "question": ..., "answer": ...}, {"turn": 2, ...}]。
    history_part = (
        {
            "reference_history": numbered_history(history),
            "history_note": _HISTORY_NOTE,
            "previous_user_question": history[-1]["question"],
        }
        if history
        else {}
    )
    if repair_context is not None:
        previous_output = repair_context.get("previous_output")
        errors = list(repair_context.get("errors") or [])[:8]
        field_diff = repair_context.get("field_diff")
        return json.dumps(
            {
                "task": (
                    "这是一次校验失败或高风险语义确认后的重判。请重新理解 original_question "
                    "和 reference_history（如有），完成一次全新的完整路由判断；"
                    "first_decision 仅供诊断，不得默认沿用其 intent，"
                    "也不得只修改字段或替换 basic_topic。"
                    "validation_feedback 的字段差异只描述 first_decision，不是必须沿用的目标。"
                    "先重新判断 intent；若保留原 intent，再补齐 missing_fields、删除 extra_fields；"
                    "若 intent 改变，忽略旧 expected_fields，严格使用新 intent 的字段合同。"
                    "若 validation_feedback 给出 alternative_contracts，表示上次字段已完整覆盖这些候选合同；"
                    "请根据 original_question 的真实主语和任务选择，不能默认保留 first_decision 的 intent。"
                    "只返回一个完整且符合合同的 JSON。"
                ),
                "original_question": query,
                **history_part,
                "first_decision": (
                    previous_output[:1500]
                    if isinstance(previous_output, str)
                    else ""
                ),
                "validation_errors": errors,
                **({"field_errors": repair_context["field_errors"]}
                   if repair_context.get("field_errors") else {}),
                "validation_feedback": [
                    {
                        "code": code,
                        "message": _REPAIR_ERROR_HINTS.get(
                            code, _DEFAULT_REPAIR_HINT
                        ),
                        **(
                            field_diff
                            if code == "field_set_conflict"
                            and isinstance(field_diff, dict)
                            else {}
                        ),
                    }
                    for code in errors
                ],
            },
            ensure_ascii=False,
        )
    if not history:
        return query
    return json.dumps({**history_part, "current_question": query}, ensure_ascii=False)

# 询问模型这道问题该怎样处理，取回它给出的决定。
async def _pick_route(
    query: str,
    processing_language: str = "zh-CN",
    model_context: ModelCallContext | None = None,
    history: list[dict[str, str]] | None = None,
    repair_context: dict | None = None,
    request_now: datetime | None = None,
    *, assistant: AssistantHints | None = None,
) -> str | None:
    """问模型并原样返回 Router 输出；解析和校验只在统一 validator 完成。"""

    instruction = _system_prompt(processing_language, request_now=request_now, has_history=bool(history), assistant=assistant)
    user_input = _routing_input(scrub_pii_for_memory(query)[0], history, repair_context)
    # Send only a server-selected dialogue state, never a profile value or a note.
    if assistant and assistant.pending_kind in {"memory","memory_choice","meeting","memory_recent"}:
        prior = {
            "memory": "I am saving your preference. Is the limit per night or for the entire stay? Answer or cancel -> assistant/memory.",
            "memory_choice": "Which suggested personal preference should I keep?",
            "memory_recent": "We just accessed a personal record. Editing, erasing, or closing it -> assistant/memory.",
            "meeting": "We just reviewed a past meeting. Follow-up -> assistant/meeting.",
        }[assistant.pending_kind]
        user_input=json.dumps({"prior_dialogue_state":prior,"latest_request":user_input},ensure_ascii=False)
    kwargs = _model_kwargs(
        [
            {
                "role": "system",
                "content": instruction,
            },
            {
                "role": "user",
                "content": user_input,
            },
        ],
        scene="router_system",
        out_language=processing_language,
        context=model_context,
    )
    kwargs["extra_headers"]["X-Halliday-Reply-Style"] = "RIGOROUS"
    kwargs["response_format"] = {"type": "json_object"}

    response = await model_gateway.acompletion(**kwargs)
    return response.choices[0].message.content

pick_route = _pick_route
system_prompt = _system_prompt
routing_input = _routing_input
