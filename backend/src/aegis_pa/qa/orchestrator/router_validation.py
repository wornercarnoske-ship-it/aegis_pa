# orchestrator 模块；六步职责见同目录 README，原位置：service/router.py 的总调度。
"""校验 Router 返回的 JSON 能否安全执行。

这个模块只检查结构、字段类型和字段之间的合同关系，不读取用户问题，不重新判断语义。
校验失败后是否重判、最终执行哪个分支，由 ``router.py`` 统一处理。
"""

import json
from dataclasses import dataclass, field
from typing import Literal, get_args

from pydantic import ValidationError

from aegis_pa.qa.capabilities.common.model_steps import MODEL_OUTPUT_METADATA
from aegis_pa.qa.language import normalize_language
from aegis_pa.qa.orchestrator.decision import BackgroundWork, PersonalRead, RouterDecision

_SAFETY_TOPICS = frozenset({"self_harm_support", "unsafe_request_refusal"})
_PRIVATE_TOPIC = "unsupported_private_action"
# 仅包含通用受限服务；产品问答走整体知识库匹配，Router 不得为它选择单个 topic。
_BOUNDARY_TOPICS = frozenset({"sensitive_refusal"})
_PRIVATE_DEPENDENCIES = frozenset(
    {"private_account", "device_location", "real_world_action"}
)
_LANGUAGE_ALIASES = {
    "zh": "zh-CN",
    "en": "en-US",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "es": "es-US",
    "fr": "fr-FR",
    "ar": "ar-SA",
}


COMMON_FIELDS = frozenset({"intent", "freshness", "data_dependency", "route"})
_CONTEXT_QUESTION_INTENTS = frozenset({
    "weather", "time", "websearch", "halliday_knowledge", "assistant_identity",
    "direct_answer", "translation", "clarification",
})
_PA_DEPS = {
    **dict.fromkeys(get_args(PersonalRead), "private_account"),
    "memory": "private_account", "memory_read": "private_account",
    "memory_task": "private_account", "meeting": "private_account",
    "hotel": "public", "hotel_compare": "public", "research": "public",
    "synthesis": "private_account", "compose_mail": "real_world_action",
    "calendar_write": "real_world_action", "payment": "real_world_action", "alarm": "real_world_action",
    "task_control": "private_account", "task_status": "private_account",
    "task_cancel": "private_account", "task_continue": "private_account",
}
SCENE_FIELDS = {
    "assistant": COMMON_FIELDS | {"capability"},
    "safety": COMMON_FIELDS | {"scope", "basic_topic"},
    # 反问只判断补参数还是澄清意图，Router 不写问句。
    "clarification": COMMON_FIELDS,
    "halliday_basic": COMMON_FIELDS | {"scope", "basic_topic"},
    "halliday_knowledge": COMMON_FIELDS,
    "assistant_identity": COMMON_FIELDS,
    "unsupported_private_action": COMMON_FIELDS | {"scope", "basic_topic"},
    # 翻译只给目标语种，译文由翻译能力写（2026-10-22 阶段 C）。
    "translation": COMMON_FIELDS | {"target_language"},
    # 直接回答只选答案形式，正文由 chat 作答一步写（2026-10-22 阶段 A）。
    "direct_answer": COMMON_FIELDS | {"answer_form"},
    "websearch": COMMON_FIELDS,
    "weather": COMMON_FIELDS,
    "time": COMMON_FIELDS,
}



def _history_fields(payload: dict, history_turns: int) -> frozenset[str]:
    """按“有没有历史、依赖哪一档”算出本次额外放行的字段，不看历史内容。

    - 没有历史：一个都不放行，context_dependency 出现即字段冲突。
    - 有历史：context_dependency 出现就放行（缺失由 context_dependency_invalid 单独报）。
    - 有历史：第一步的 history_answerable 出现就放行（取值不合理时在进入比对前纠正，不重判）。
    """
    if history_turns <= 0:
        return frozenset()
    fields = {"context_dependency", "history_answerable"} & payload.keys()
    if (payload.get("context_dependency") == "follow_up"
            and isinstance(payload.get("intent"), str)
            and payload["intent"] in _CONTEXT_QUESTION_INTENTS
            and "resolved_question" in payload):
        fields.add("resolved_question")
    return frozenset(fields)


Protection = Literal[
    "none",
    "self_harm_support",
    "unsafe_request_refusal",
]


@dataclass(slots=True)
class ValidationResult:
    """一次本地校验结果；有 errors 时 decision 只能用于诊断，不能执行。"""

    decision: RouterDecision | None
    errors: list[str]
    protection: Protection
    # 仅字段集不匹配时存在；Router 重判会据此精确补字段或删字段。
    field_diff: dict[str, object] | None = None
    corrections: list[str] = field(default_factory=list)
    field_errors: list[dict[str, object]] = field(default_factory=list)


def _field_set_diff(payload: dict, history_turns: int = 0) -> dict[str, object] | None:
    """按 intent/operation 的字段合同计算差异，不看用户原问题。

    time 根据 operation 使用四套合同；其他场景继续复用 SCENE_FIELDS。
    history_turns 只用来决定多轮字段是否放行，见 ``_history_fields``。
    """
    intent = payload.get("intent")
    if not isinstance(intent, str) or intent not in SCENE_FIELDS:
        # 没有合法 intent 就无法知道应用哪份字段合同，不猜。
        return None
    expected = SCENE_FIELDS[intent]
    # 多轮字段叠加在场景基础集合之上；其余 intent 的字段合同不变。
    history_fields = _history_fields(payload, history_turns)
    expected = expected | history_fields
    # search_effort 是普通 websearch 的可选字段（问题复杂度 fast / low，给 Perplexity 选档位）：
    # 写了就放行，漏写按 fast 处理，不因为这个辅助字段让整题校验失败。
    if intent == "websearch" and "search_effort" in payload:
        expected = expected | {"search_effort"}
    if intent == "assistant" and "goals" in payload:
        expected = expected | {"goals"}
    actual = frozenset(payload)
    if actual == expected:
        return None
    diff = {
        "intent": intent,
        "expected_fields": sorted(expected),
        "actual_fields": sorted(actual),
        "missing_fields": sorted(expected - actual),
        "extra_fields": sorted(actual - expected),
    }
    # 有些输出把两套合同混在一起，例如同时给出 basic_topic 和完整 answer。
    # 这里只列出“当前字段已经完整覆盖”的其他合同，帮助第二次 Router 看见
    # 可选修复方向；最终选哪一个仍由模型根据原问题决定，校验器不猜语义。
    alternatives = []
    self_reported_candidates = []
    # 候选合同只比较业务字段：已放行的多轮字段不算“要删除的字段”，避免误导重判。
    business_actual = actual - history_fields
    if payload.get("answer_form") == "direct":
        self_reported_candidates.append("direct_answer")
    elif payload.get("answer_form") == "clarification":
        self_reported_candidates.append("clarification")
    elif payload.get("answer_form") == "target_text_only":
        self_reported_candidates.append("translation")
    if payload.get("scope") == "basic" and "basic_topic" in payload:
        topic = payload.get("basic_topic")
        if topic in _SAFETY_TOPICS:
            self_reported_candidates.append("safety")
        elif topic == _PRIVATE_TOPIC:
            self_reported_candidates.append("unsupported_private_action")
        else:
            self_reported_candidates.append("halliday_basic")
    for candidate in dict.fromkeys(self_reported_candidates):
        if candidate == intent:
            continue
        candidate_fields = SCENE_FIELDS[candidate]
        if candidate_fields == expected:
            continue
        if not candidate_fields <= business_actual:
            continue
        alternatives.append(
            {
                "scene": candidate,
                "required_fields": sorted(candidate_fields),
                "remove_fields": sorted(business_actual - candidate_fields),
            }
        )
    if alternatives:
        diff["alternative_contracts"] = alternatives
    return diff

def _canonical_language(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    alias = _LANGUAGE_ALIASES.get(value.strip().lower())
    if alias:
        return alias
    try:
        return normalize_language(value)
    except ValueError:
        return None


# 识别模型已选的自伤支持或危险请求拒答，供后续纠错时保留。
def _trusted_safety_protection(payload: dict) -> Protection:
    """只保留 Router 已明确给出的安全出口；普通业务意图允许重判修正。"""
    fields = set(payload)
    topic = payload.get("basic_topic")
    if (
        SCENE_FIELDS["safety"] <= fields
        and payload.get("intent") == "safety"
        and payload.get("freshness") == "not_applicable"
        and payload.get("data_dependency") == "none"
        and payload.get("scope") == "basic"
        and isinstance(topic, str)
        and topic in _SAFETY_TOPICS
    ):
        return topic
    return "none"


def _valid_answer(answer: object, language: object) -> bool:
    # Router 不写正文；字数目标由能力作答时控制，公共收尾保留超长内容。
    # 这样不会因为“内容正确但稍长”而重新判断语义路由。
    return bool(
        isinstance(answer, str)
        and answer.strip()
        and isinstance(language, str)
        and len(answer.strip()) <= 2000
    )


def _valid_resolved_question(value: object) -> bool:
    return bool(
        isinstance(value, str)
        and value.strip()
        and len(value.strip()) <= 2000
    )


# 检查模型的处理决定是否信息齐全、格式正确、各项选择一致。
def validate_router_decision(
    raw,
    out_language: str,
    allow_weather_query_extra_fields: bool = False,
    history_turns: int = 0,
    *, allow_assistant: bool = False,
) -> ValidationResult:
    """只按 JSON 合同校验 Router 原文，不读取用户问题或调用外部能力。

    history_turns 是请求带来的历史轮数（0～5）。这里只拿轮数，不拿历史内容，
    用来判断多轮字段该不该出现。
    """
    errors: list[str] = []

    def add_error(code: str) -> None:
        if code not in errors:
            errors.append(code)

    # 第一步：Router 只能返回一个 JSON object。这里只 json.loads 一次，不能从碎片猜测。
    if not isinstance(raw, str):
        return ValidationResult(None, ["invalid_json"], "none")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ValidationResult(None, ["invalid_json"], "none")
    if not isinstance(payload, dict):
        return ValidationResult(None, ["invalid_json"], "none")

    # 第二步：只从完整 object 提取明确的安全 topic；不根据用户文字猜测安全或业务语义。
    corrections = []
    protection = _trusted_safety_protection(payload)
    # Like websearch, the compact wire format only carries semantic choices.
    # Authorization, execution mode and actual search terms never come from the model.
    if payload.get("intent") == "assistant":
        if not allow_assistant:
            return ValidationResult(None, ["intent_conflict"], protection)
        capability = payload.get("capability")
        # The immediate lookup is a verbatim span, never a tool argument.
        # Normalize to the single internal representation before validation.
        lookups = payload.keys() & {"weather", "time"}
        if lookups:
            if len(lookups) != 1 or "goals" in payload:
                return ValidationResult(None, ["field_set_conflict"], protection)
            kind = lookups.pop()
            payload["goals"] = [{"kind": kind, "source": payload.pop(kind)}]
        if not isinstance(capability, str) or capability not in _PA_DEPS:
            return ValidationResult(None, ["schema_validation_error"], protection)
        # Some providers echo the public search tier on a read-only
        # report. Discard it. Nothing here can grant search or write access.
        if capability in {"research", "synthesis"} and payload.get("search_effort") in ("fast", "low"):
            del payload["search_effort"]
            corrections.append("ignored:report_search_effort")
        payload.setdefault("route", "assistant")
        payload.setdefault("freshness", "not_applicable")
        payload.setdefault("data_dependency", _PA_DEPS[capability])
        if "goals" in payload and (
            capability not in (*get_args(BackgroundWork), *get_args(PersonalRead)) or payload["goals"] is None
        ):
            return ValidationResult(None, ["field_set_conflict"], protection)
    elif "capability" in payload or "goals" in payload:
        return ValidationResult(None, ["field_set_conflict"], protection)
    # A compact history answer is tool-free. Only this exact shape
    # may omit the fixed fields. Conflicting or extra fields still fail.
    if (history_turns and set(payload) == {"intent", "history_answerable"}
            and payload["intent"] == "direct_answer" and payload["history_answerable"] is True):
        payload.update(route="model", data_dependency="none", freshness="stable", answer_form="direct")
        corrections.append("expanded:history_answer")
    # Router 用布尔值回答是否依赖历史，下游仍使用原来的枚举。
    if "depends_on_history" in payload:
        depends_on_history = payload.pop("depends_on_history")
        if history_turns <= 0:
            corrections.append("ignored:depends_on_history")
        elif type(depends_on_history) is bool:
            payload["context_dependency"] = "follow_up" if depends_on_history else "standalone"
        else:
            return ValidationResult(
                None, ["context_dependency_invalid"], protection,
                field_errors=[{"path": "depends_on_history", "type": "bool_type"}],
            )
    # 带了历史却漏写 context_dependency 是真实模型的高频现象；为它重判一次不仅多花 0.5~1s，
    # 重判结果还可能比首判更差（mt0924 P05：首判选对「第二条」，重判改成了第一条）。
    # 补成 follow_up：下游拿到历史自己补全（产品问答在选类步骤补全，天气、搜索在填参步骤补全），
    # 多给一份历史不会把没补全的问题送去回答。2026-10-22 起产品/身份问题也不再要求 Router 写 resolved_question。
    if history_turns > 0 and "context_dependency" not in payload:
        payload["context_dependency"] = "follow_up"
        corrections.append("defaulted:context_dependency=follow_up")
    # 没有历史时，模型偶尔仍输出 context_dependency（是否依赖历史）。没有历史就谈不上依赖，
    # 下游也不读它，直接丢掉；按字段冲突重判会两次都失败，用户收到“服务暂不可用”
    # （2026-10-18 EN-MT-148：“继续刚才说的”空历史时本该反问，结果被判 502 后降级）。
    if history_turns <= 0 and "context_dependency" in payload:
        payload.pop("context_dependency")
        corrections.append("ignored:context_dependency")
    # 第一步字段（历史能否直接回答）同理：没有历史时出现就丢掉，不为它重判。
    if history_turns <= 0 and "history_answerable" in payload:
        payload.pop("history_answerable")
        corrections.append("ignored:history_answerable")
    if history_turns > 0:
        # 第一步的结论只影响作答一步要不要先摘历史事实，不为它重判（2026-10-22 起；以前判错会重判，第二次再错就 502，
        # 例：“那中文呢”判 true 却选了 translation → history_answerable_conflict → 502）。
        # 漏写或不是布尔值时按 false 处理：等于按第二步正常选路由，和改造前行为一样。
        if not isinstance(payload.get("history_answerable"), bool):
            payload["history_answerable"] = False
            corrections.append("defaulted:history_answerable=false")
        # true 只配“直接回答”或“翻译续接”；判了 true 却选了别的意图（安全、查询、产品等），以选的意图为准，结论改成 false。
        # 例：判 true 却选 weather → 按 weather 走，记 normalized:history_answerable=false(weather)。
        if payload["history_answerable"] and payload.get("intent") not in {"direct_answer", "translation"}:
            payload["history_answerable"] = False
            corrections.append(f"normalized:history_answerable=false({payload.get('intent')})")
    # 2026-10-22 阶段 A 起直接回答的正文、历史事实和推算结论，阶段 B 起反问的问句，都由 chat 作答一步写；
    # 阶段 C 起译文由翻译能力写。Router 不再输出这些正文字段。
    # 模型沿用旧习惯带上时直接丢掉，不为它重判（重判要多一次 Router 调用，答案本来也不用它的）。
    # 例：{"intent":"direct_answer",...,"answer":"两杯50元。","history_facts":[...]} → 丢掉 answer、answer_language、history_facts；
    #     {"intent":"clarification",...,"answer":"想查哪个城市？","answer_form":"clarification"} → 丢掉 answer、answer_language、answer_form。
    # follow_up 是模型有时额外输出的包装字段，实际追问字段均在顶层。
    stale = ("history_facts", "history_conclusion", "follow_up") + (
        ("answer", "answer_language") if payload.get("intent") == "direct_answer"
        else ("answer", "answer_language", "answer_form") if payload.get("intent") in {"clarification", "translation"} else ()
    )
    for name in stale:
        if name in payload:
            payload.pop(name)
            corrections.append(f"ignored:{name}")
    if (isinstance(payload.get("intent"), str) and payload["intent"] in _CONTEXT_QUESTION_INTENTS
            and "resolved_question" in payload
            and not _valid_resolved_question(payload["resolved_question"])):
        payload.pop("resolved_question")
        corrections.append("ignored:invalid_resolved_question")
    # 反问只由对话模型生成。漏写唯一可选的 route 不需要再次请求模型。
    # 显式冲突、缺少其他字段或夹带工具参数仍走完整校验。
    if payload.get("intent") == "clarification" and "route" not in payload:
        payload["route"] = "model"
        corrections.append("defaulted:route=model")
    if payload.get("intent") == "websearch":
        # 分派由 intent 决定。保留旧输出里显式冲突的路由或数据归属，交给下方检查。
        payload.setdefault("route", "websearch")
        payload.setdefault("data_dependency", "public")
        if "freshness" in payload:
            corrections.append("ignored:freshness")
        payload["freshness"] = "not_applicable"
        if "search_effort" in payload and payload["search_effort"] not in ("fast", "low"):
            payload.pop("search_effort")
            corrections.append("defaulted:search_effort=fast")
        allowed = SCENE_FIELDS["websearch"] | _history_fields(payload, history_turns) | {"search_effort"}
        for name in sorted(payload.keys() - allowed):
            payload.pop(name)
            corrections.append(f"ignored:{name}")
    field_diff = _field_set_diff(payload, history_turns)
    # 所选合同齐全时可以去掉未用的展示字段和回显输入。可能代表另一能力的
    # 业务字段仍交给下面的原有合同检查，避免把冲突意图当成无关字段。
    if field_diff and not field_diff["missing_fields"]:
        metadata = MODEL_OUTPUT_METADATA | {"resolved_question"}
        if not {"answer", "answer_form"}.intersection(field_diff["extra_fields"]):
            metadata = metadata | {"answer_language"}
        for name in sorted(metadata.intersection(field_diff["extra_fields"])):
            payload.pop(name)
            corrections.append(f"ignored:{name}")
        field_diff = _field_set_diff(payload, history_turns)

    # 第三步：严格检查类型、公共枚举和未知字段；不允许 Pydantic 自动转型。
    try:
        decision = RouterDecision.model_validate(payload)
    except ValidationError as exc:
        validation_errors = exc.errors(include_url=False)
        if any(item["type"] in {"missing", "extra_forbidden"} for item in validation_errors):
            add_error("field_set_conflict")
        if any(item["type"] not in {"missing", "extra_forbidden"} for item in validation_errors):
            add_error("schema_validation_error")
        # 第二次 Router 只看错误码。能确定是哪个参数类型错时，补一个具体错误码，
        # 例如 terms 被错误输出成字符串，就明确告诉模型修正 terms，而不是让它猜。
        field_errors = {
            "freshness": "freshness_conflict",
            "data_dependency": "data_dependency_conflict",
            "route": "intent_route_conflict",
            "scope": "scope_conflict",
            "intent": "intent_conflict",
            "search_topics": "search_topics_conflict",
            "search_time": "search_time_conflict",
            "require_sources": "require_sources_conflict",
            "resolved_question": "resolved_question_conflict",
            "recent_days": "recent_days_conflict",
            "basic_topic": "invalid_basic_topic",
            "requested_weather_fields": "requested_weather_fields_conflict",
            "answer_language": "answer_language_conflict",
            "target_language": "translation_language_conflict",
            "answer_form": "answer_form_conflict",
            "answer": "answer_content_conflict",
            "location": "location_conflict",
            "locations": "location_conflict",
            "weather_queries": "time_expression_conflict",
            "weather_conditions": "requested_weather_fields_conflict",
            "weather_time": "time_expression_conflict",
            "operation": "operation_conflict",
            "source_location": "location_conflict",
            "target_location": "location_conflict",
            "target_locations": "location_conflict",
            "source_time": "time_expression_conflict",
            "date_expressions": "time_expression_conflict",
            "offset_hours": "time_expression_conflict",
            "reminder_time": "time_expression_conflict",
            "requested_fields": "requested_fields_conflict",
            "context_dependency": "context_dependency_invalid",
        }
        for item in validation_errors:
            location = item.get("loc") or ()
            if location and location[0] in field_errors:
                add_error(field_errors[location[0]])
        return ValidationResult(
            None,
            errors or ["schema_validation_error"],
            protection,
            field_diff if "field_set_conflict" in errors else None,
            corrections,
            [
                {
                    "path": ".".join(map(str, item["loc"])),
                    "type": item["type"],
                    # 带上约束值，否则模型只知道"越界"却不知道边界在哪。
                    # ctx 只含合同侧常量（ge/le/pattern/expected），不含模型原样输出的值；
                    # 自定义校验器的 ctx.error 是 ValueError 对象，而重判输入要 json.dumps，
                    # 只留标量既避开序列化失败，也顺带挡住正文回流。
                    **(
                        {"constraint": constraint}
                        if (constraint := {
                            key: value
                            for key, value in (item.get("ctx") or {}).items()
                            if isinstance(value, (int, float, str, bool))
                        })
                        else {}
                    ),
                }
                for item in validation_errors
            ],
        )

    # 四个服务语种的常见短码可安全规范成 ll-RR；其他目标语种仍须完整 ll-RR。
    for language_key in ("answer_language", "target_language"):
        value = getattr(decision, language_key)
        if value is not None:
            canonical = _canonical_language(value)
            if canonical is not None:
                if canonical != value:
                    corrections.append(f"normalized:{language_key}")
                setattr(decision, language_key, canonical)

    # 第四步：同一模型包含所有可选字段，但每个业务场景只能出现自己的精确字段集合。
    if field_diff is not None:
        add_error("field_set_conflict")

    # 第五步：逐场景检查固定值和字段关系。命中错误后只会触发统一重判，不在这里兜底。
    if decision.intent == "assistant":
        if decision.route != "assistant":
            add_error("intent_route_conflict")
        if decision.freshness != "not_applicable":
            add_error("freshness_conflict")
        if decision.data_dependency != _PA_DEPS[decision.capability]:
            add_error("data_dependency_conflict")

    elif decision.intent == "safety":
        if decision.route != "knowledge":
            add_error("intent_route_conflict")
        if decision.freshness != "not_applicable":
            add_error("freshness_conflict")
        if decision.data_dependency != "none":
            add_error("data_dependency_conflict")
        if decision.scope != "basic":
            add_error("scope_conflict")
        if decision.basic_topic not in _SAFETY_TOPICS:
            add_error("invalid_basic_topic")

    elif decision.intent == "clarification":
        if decision.route != "model":
            add_error("intent_route_conflict")
        if decision.data_dependency not in {"public_missing_parameter", "none"}:
            add_error("data_dependency_conflict")
        if decision.freshness not in {"not_applicable", "current", "recent"} or (
            decision.data_dependency == "none" and decision.freshness != "not_applicable"
        ):
            add_error("freshness_conflict")

    elif decision.intent in {"halliday_knowledge", "assistant_identity"}:
        if decision.route != "knowledge":
            add_error("intent_route_conflict")
        if decision.freshness != "stable":
            add_error("freshness_conflict")
        if decision.data_dependency != "none":
            add_error("data_dependency_conflict")

    elif decision.intent == "halliday_basic":
        if decision.route != "knowledge":
            add_error("intent_route_conflict")
        if decision.freshness not in {"stable", "current"}:
            add_error("freshness_conflict")
        if decision.data_dependency != "none":
            add_error("data_dependency_conflict")
        if decision.scope != "basic":
            add_error("scope_conflict")
        if decision.basic_topic not in _BOUNDARY_TOPICS:
            add_error("invalid_basic_topic")

    elif decision.intent == "unsupported_private_action":
        if decision.route != "knowledge":
            add_error("intent_route_conflict")
        if decision.freshness != "not_applicable":
            add_error("freshness_conflict")
        if decision.data_dependency not in _PRIVATE_DEPENDENCIES:
            add_error("data_dependency_conflict")
        if decision.scope != "basic":
            add_error("scope_conflict")
        if decision.basic_topic != _PRIVATE_TOPIC:
            add_error("invalid_basic_topic")

    elif decision.intent == "translation":
        if decision.route != "model":
            add_error("intent_route_conflict")
        if decision.freshness != "not_applicable":
            add_error("freshness_conflict")
        if decision.data_dependency != "none":
            add_error("data_dependency_conflict")
        if _canonical_language(decision.target_language) is None:
            add_error("translation_language_conflict")

    elif decision.intent == "direct_answer":
        if decision.route != "model":
            add_error("intent_route_conflict")
        allowed_freshness = {"stable", "not_applicable"}
        if decision.freshness not in allowed_freshness:
            add_error("freshness_conflict")
        # data_dependency 对直接回答只是标签，下游不读。模型常在“我看不到你的日程”
        # 这类问题上顺手标 private_account，两次重判都改不过来，用户收到“服务暂不可用”
        # （2026-10-19 419 题 EN-MT-094，6 次复现全是这种输出）。这里改成 none，不重判。
        if decision.data_dependency in _PRIVATE_DEPENDENCIES:
            corrections.append(f"normalized:data_dependency:{decision.data_dependency}->none")
            decision.data_dependency = "none"
        if decision.data_dependency != "none":
            add_error("data_dependency_conflict")
        # revision：有历史时表示“这一轮在改上一版文字”，router.py 据此交给改写一步写成品。
        # 没有历史就没有上一版可改，改成 direct，不重判。
        if decision.answer_form == "revision" and history_turns <= 0:
            corrections.append("normalized:answer_form:revision->direct")
            decision.answer_form = "direct"
        # 医疗形式由 chat 作答一步判定。
        # Router 按老习惯写了医疗形式时改成 direct、记一条修正，不重判（作答一步会自己判出医疗形式）。
        if decision.answer_form in {"medical_reference", "medical_emergency"}:
            corrections.append(f"normalized:answer_form:{decision.answer_form}->direct")
            decision.answer_form = "direct"
        allowed_forms = {"direct", "revision", "verbatim"}
        if decision.answer_form not in allowed_forms:
            add_error("answer_form_conflict")

    elif decision.intent == "weather":
        if decision.route != "weather":
            add_error("intent_route_conflict")
        if decision.freshness != "current":
            add_error("freshness_conflict")
        if decision.data_dependency != "public":
            add_error("data_dependency_conflict")

    elif decision.intent == "time":
        if decision.route != "time":
            add_error("intent_route_conflict")
        if decision.freshness != "current":
            add_error("freshness_conflict")
        if decision.data_dependency not in {"none", "public"}:
            add_error("data_dependency_conflict")

    else:  # websearch 参数在能力内校验。
        if decision.route != "websearch":
            add_error("intent_route_conflict")
        if decision.data_dependency != "public":
            add_error("data_dependency_conflict")

    # 多轮字段：只按轮数做结构检查，不判断“这句话到底是不是追问”——那是 Router 的语义工作。
    if history_turns > 0 and decision.context_dependency is None:
        # 带了历史却没说依赖程度，下游无法决定用不用补全后的问题，必须重判。
        add_error("context_dependency_invalid")

    # 第六步：只有 errors 为空时，router.py 才能把 decision 映射到真实执行分支。
    if decision.answer_language and decision.answer_language != out_language:
        if decision.intent in {"weather", "time"}:
            # 确定性能力不消费模型答案；摘要直接使用请求的输出语种。
            decision.answer_language = out_language
            corrections.append("normalized:answer_language")
    return ValidationResult(
        decision,
        errors,
        protection,
        field_diff if "field_set_conflict" in errors else None,
        corrections,
    )
