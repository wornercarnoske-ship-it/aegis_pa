"""旧用例的输入适配：投影后只执行新的 Router 与能力校验。

完整字段集合和组合 decision 只供旧断言查看，不进入生产代码。
"""

import json
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from typing import Literal

from pydantic import ValidationError, create_model

from aegis_pa.qa.orchestrator.decision import RouterDecision as PublicDecision
from aegis_pa.qa.capabilities.common.answer_text import answer_char_limit
from aegis_pa.qa.orchestrator.router_validation import (
    ValidationResult, _canonical_language, _SAFETY_TOPICS, _PRIVATE_TOPIC, _BOUNDARY_TOPICS,
    validate_router_decision as validate_public,
)
from aegis_pa.qa.capabilities.timeweather.schema import TimeWeatherParams, NamedLocationRef, _LOCAL_DATE_PATTERN
from aegis_pa.qa.capabilities.timeweather.validation import check as check_timeweather
from aegis_pa.qa.capabilities.websearch.native.schema import WebSearchParams
from aegis_pa.qa.capabilities.websearch.native.validation import check as check_websearch


_fields = {}
for _model in (TimeWeatherParams, WebSearchParams):
    for _name, _info in _model.model_fields.items():
        if _name in PublicDecision.model_fields or _name == "freshness":
            continue
        _info = deepcopy(_info)
        _info.default = None
        _fields[_name] = (_info.annotation | None, _info)
_fields["recent_days"] = (int | None, None)
RouterDecision = create_model("RouterDecision", __base__=PublicDecision, **_fields)


COMMON_FIELDS = frozenset({"intent", "freshness", "data_dependency", "route"})
SCENE_FIELDS = {
    "safety": COMMON_FIELDS | {"scope", "basic_topic"},
    "clarification": COMMON_FIELDS,
    "halliday_basic": COMMON_FIELDS | {"scope", "basic_topic"},
    "halliday_knowledge": COMMON_FIELDS,
    "assistant_identity": COMMON_FIELDS,
    "unsupported_private_action": COMMON_FIELDS | {"scope", "basic_topic"},
    "translation": COMMON_FIELDS | {"target_language"},
    "direct_answer": COMMON_FIELDS | {"answer_form"},
    "websearch": COMMON_FIELDS
    | {"search_query", "resolved_question", "required_entity_terms", "search_topics", "search_time", "require_sources"},
    "websearch_recent": COMMON_FIELDS
    | {"search_query", "resolved_question", "required_entity_terms", "search_topics", "search_time", "require_sources"},
    "weather": COMMON_FIELDS
    | {
        "location",
        "weather_time",
        "requested_weather_fields",
        "answer_language",
    },
    "time": COMMON_FIELDS
    | {
        "operation",
        "source_location",
        "target_location",
        "source_time",
        "requested_fields",
        "answer_language",
    },
}


def _history_fields(payload: dict, history_turns: int) -> frozenset[str]:
    """按“有没有历史、依赖哪一档”算出本次额外放行的字段，不看历史内容。

    - 没有历史：一个都不放行，context_dependency 出现即字段冲突。
    - 有历史：context_dependency 出现就放行（缺失由 context_dependency_invalid 单独报）。
    """
    if history_turns <= 0:
        return frozenset()
    fields = set()
    # 与 src/aegis_pa/qa/orchestrator/router_validation.py 同步：第一步的 history_answerable 也放行；
    # 2026-10-22 起产品/身份追问不再要求 resolved_question（由产品选类步骤补全）。
    if payload.get("context_dependency") == "follow_up" and "resolved_question" in payload:
        fields.add("resolved_question")
    for name in ("context_dependency", "history_answerable"):
        if name in payload:
            fields.add(name)
    return frozenset(fields)


_TIME_BASE_FIELDS = COMMON_FIELDS | {
    "operation",
    "target_location",
    "requested_fields",
    "answer_language",
}
TIME_OPERATION_FIELDS = {
    "current_time": _TIME_BASE_FIELDS,
    "timezone_offset": _TIME_BASE_FIELDS,
    "convert_time": _TIME_BASE_FIELDS | {"source_location", "source_time"},
    "offset_difference": _TIME_BASE_FIELDS | {"source_location"},
    "weekend": _TIME_BASE_FIELDS | {"week_offset"},
    "calendar_dates": _TIME_BASE_FIELDS | {"date_expressions"},
    "date_difference": _TIME_BASE_FIELDS | {"date_expressions"},
    "shift_utc_offset": _TIME_BASE_FIELDS | {"offset_hours"},
    "arrival_time": _TIME_BASE_FIELDS
    | {
        "source_location", "source_time", "duration_source",
        "duration_minutes", "duration_text",
    },
}



def _field_set_diff(payload: dict, history_turns: int = 0) -> dict[str, object] | None:
    """按 intent/operation 的字段合同计算差异，不看用户原问题。

    time 根据 operation 使用四套合同；其他场景继续复用 SCENE_FIELDS。
    history_turns 只用来决定多轮字段是否放行，见 ``_history_fields``。
    """
    intent = payload.get("intent")
    if not isinstance(intent, str) or intent not in SCENE_FIELDS:
        # 没有合法 intent 就无法知道应用哪份字段合同，不猜。
        return None
    if intent == "time":
        scene_key = f'time_{payload.get("operation")}'
        expected = TIME_OPERATION_FIELDS.get(
            payload.get("operation"), SCENE_FIELDS["time"]
        )
        if payload.get("operation") == "current_time" and "target_locations" in payload:
            expected = (expected - {"target_location"}) | {"target_locations"}
        if "weather_at" in payload:
            expected = expected | {"weather_at", "requested_weather_fields"}
        if payload.get("operation") == "calendar_dates" and "reminder_time" in payload:
            expected = expected | {"reminder_time"}
    else:
        scene_key = (
            "websearch_recent"
            if intent == "websearch" and payload.get("freshness") == "recent"
            else intent
        )
        expected = SCENE_FIELDS[scene_key]
        if intent == "weather" and "locations" in payload:
            expected = (expected - {"location"}) | {"locations"}
        if intent == "weather" and "weather_queries" in payload:
            expected = (SCENE_FIELDS["weather"] - {"location", "weather_time"}) | {"weather_queries"}
        if intent == "weather" and "weather_conditions" in payload:
            expected = expected | {"weather_conditions"}
    # 多轮字段叠加在场景基础集合之上；其余 intent 的字段合同不变。
    history_fields = _history_fields(payload, history_turns)
    expected = expected | history_fields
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
    if "search_query" in payload and payload.get("scope") is None:
        self_reported_candidates.append(
            "websearch_recent" if "recent_days" in payload else "websearch"
        )
    for candidate in dict.fromkeys(self_reported_candidates):
        if candidate == scene_key:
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



_FIELD_ERRORS = {
    "freshness": "freshness_conflict", "data_dependency": "data_dependency_conflict",
    "route": "intent_route_conflict", "scope": "scope_conflict", "intent": "intent_conflict",
    "search_query": "search_query_conflict",
    "search_topics": "search_topics_conflict", "search_time": "search_time_conflict",
    "require_sources": "require_sources_conflict", "resolved_question": "resolved_question_conflict",
    "required_entity_terms": "required_entity_terms_conflict", "recent_days": "recent_days_conflict",
    "basic_topic": "invalid_basic_topic", "requested_weather_fields": "requested_weather_fields_conflict",
    "answer_language": "answer_language_conflict", "target_language": "translation_language_conflict",
    "answer_form": "answer_form_conflict", "answer": "answer_content_conflict",
    "location": "location_conflict", "locations": "location_conflict",
    "weather_queries": "time_expression_conflict", "weather_conditions": "requested_weather_fields_conflict",
    "weather_time": "time_expression_conflict", "operation": "operation_conflict",
    "source_location": "location_conflict", "target_location": "location_conflict",
    "target_locations": "location_conflict", "source_time": "time_expression_conflict",
    "date_expressions": "time_expression_conflict", "offset_hours": "time_expression_conflict",
    "reminder_time": "time_expression_conflict", "requested_fields": "requested_fields_conflict",
    "context_dependency": "context_dependency_invalid",
}


def validate_router_decision(raw, out_language,
        allow_search_extra_fields=False, allow_weather_query_extra_fields=False, history_turns=0):
    if not isinstance(raw, str):
        return validate_public(raw, out_language, history_turns=history_turns)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return validate_public(raw, out_language, history_turns=history_turns)
    if not isinstance(payload, dict):
        return validate_public(raw, out_language, history_turns=history_turns)
    corrections = []
    if payload.get("intent") in {"weather", "time"}:
        normalized = TimeWeatherParams.normalize_expressions(payload)
        if "weather_data_type" in payload and "weather_data_type" not in normalized:
            corrections.append("ignored:weather_data_type")
        if payload.get("weather_time") != normalized.get("weather_time"):
            corrections.append("normalized:weather_time:day_range->day_period")
        for index, (before, after) in enumerate(zip(
                payload.get("date_expressions", []), normalized.get("date_expressions", []))):
            if before != after:
                # Invalid dates remain schema failures and never acquire a correction record.
                try:
                    datetime.strptime(after["date"], "%Y-%m-%d")
                except (ValueError, KeyError, TypeError):
                    normalized["date_expressions"][index] = before
                else:
                    corrections.append(f"normalized:date_expressions.{index}:local_date.period=all_day")
        payload = normalized
    intent = payload.get("intent")
    cap_model = TimeWeatherParams if intent in {"weather", "time"} else WebSearchParams if intent == "websearch" else None
    removed = (set(cap_model.model_fields) - {"intent", "freshness"}) if cap_model else set()
    # Search language is isolated display metadata; the public validator owns its normalization.
    if intent == "websearch":
        removed.discard("answer_language")
    projected = {key: value for key, value in payload.items() if key not in removed}
    public = validate_public(json.dumps(projected, ensure_ascii=False), out_language,
        history_turns=history_turns)
    corrections.extend(public.corrections)
    if public.decision is not None:
        normalized_public = public.decision.model_dump(exclude_unset=True)
        for key in projected:
            # 公共校验丢掉的字段（如阶段 A 起直接回答带的旧 answer、history_facts）这里同样丢掉。
            if key not in normalized_public and (key in PublicDecision.model_fields or f"ignored:{key}" in public.corrections):
                payload.pop(key, None)
        payload.update(normalized_public)
    elif history_turns > 0 and "context_dependency" not in payload:
        payload["context_dependency"] = "follow_up"
    if history_turns <= 0:
        payload.pop("context_dependency", None)
    diff = _field_set_diff(payload, history_turns)
    if (allow_weather_query_extra_fields and diff and intent == "weather"
            and "weather_queries" in payload and not diff["missing_fields"]
            and set(diff["extra_fields"]) <= {"location", "locations", "weather_time"}):
        for key in diff["extra_fields"]:
            payload.pop(key)
            corrections.append(f"ignored:{key}")
        diff = None
    if allow_search_extra_fields and diff and intent == "websearch" and not diff["missing_fields"]:
        extra = set(diff["extra_fields"])
        if extra <= frozenset().union(*SCENE_FIELDS.values()):
            for key in sorted(extra):
                payload.pop(key)
                if f"ignored:{key}" not in corrections:
                    corrections.append(f"ignored:{key}")
            diff = None
    errors = []
    def add(code):
        if code not in errors:
            errors.append(code)
    try:
        decision = RouterDecision.model_validate(payload)
    except ValidationError as exc:
        items = exc.errors(include_url=False)
        if any(item["type"] in {"missing", "extra_forbidden"} for item in items):
            add("field_set_conflict")
        if any(item["type"] not in {"missing", "extra_forbidden"} for item in items):
            add("schema_validation_error")
        for item in items:
            if item.get("loc") and item["loc"][0] in _FIELD_ERRORS:
                add(_FIELD_ERRORS[item["loc"][0]])
        fields = []
        for item in items:
            constraints = {key: val for key, val in item.get("ctx", {}).items()
                           if isinstance(val, (int, float, str, bool))}
            fields.append({"path": ".".join(map(str, item["loc"])), "type": item["type"],
                           **({"constraint": constraints} if constraints else {})})
        return ValidationResult(None, errors, public.protection, diff if "field_set_conflict" in errors else None, corrections, fields)
    if diff:
        add("field_set_conflict")
    for error in public.errors:
        # The combined old field catalog above owns diagnostics for projected parameter fields.
        if error != "field_set_conflict" or diff:
            add(error)
    if cap_model:
        cap_input = {key: value for key, value in payload.items() if key in cap_model.model_fields}
        if intent in {"weather", "time"}:
            cap_input.pop("freshness", None)
        else:
            cap_input.pop("intent", None)
        try:
            params = cap_model.model_validate(cap_input)
        except ValidationError as exc:
            for item in exc.errors():
                add(_FIELD_ERRORS.get(item["loc"][0], "schema_validation_error"))
        else:
            # This bridge tests structure; evidence/first-attempt semantics have their own capability tests.
            request = SimpleNamespace(question=decision.duration_text or "", history=[], processing_language=out_language,
                                      context_dependency=None, router_intent=intent, rid="validation")
            cap_errors = check_timeweather(params, request, semantic_confirmed=True) if intent in {"weather", "time"} else check_websearch(params, request)
            if intent == "websearch" and not cap_errors:
                decision.search_topics = params.search_topics
            for error in cap_errors:
                add(error)
            if intent == "time":
                has_named = any(isinstance(ref, NamedLocationRef) for ref in (
                    params.source_location, params.target_location, *(params.target_locations or [])))
                dependency = "public" if has_named or params.weather_at or "daylight" in (params.requested_fields or []) else "none"
                if decision.data_dependency != dependency:
                    corrections.append(f"normalized:data_dependency:{decision.data_dependency}->{dependency}")
                    decision.data_dependency = dependency
            if intent in {"weather", "time"} and not cap_errors:
                if decision.answer_language != out_language:
                    corrections.append("normalized:answer_language")
                decision.answer_language = out_language
    if "recent_days" in payload:
        add("recent_days_conflict")
    return ValidationResult(decision, errors, public.protection, diff if "field_set_conflict" in errors else None, corrections, public.field_errors)
