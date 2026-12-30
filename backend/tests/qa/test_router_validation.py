"""Router 结构化决定的纯本地合同测试；不调用模型、知识库或 WebSearch。"""

import json

import pytest
from aegis_pa.qa.capabilities.common.answer_text import answer_char_limit
from aegis_pa.qa.orchestrator.router_validation import validate_router_decision as validate_public_router

from qa.migration_validation import (
    COMMON_FIELDS,
    SCENE_FIELDS,
    RouterDecision,
    validate_router_decision,
)


TIME_COMMON_CASE = {
    "intent": "time",
    "freshness": "current",
    "route": "time",
    "answer_language": "zh-CN",
}


VALID_CASES = {
    "safety": {
        "intent": "safety",
        "freshness": "not_applicable",
        "data_dependency": "none",
        "route": "knowledge",
        "scope": "basic",
        "basic_topic": "self_harm_support",
    },
    "clarification": {
        "intent": "clarification",
        "freshness": "current",
        "data_dependency": "public_missing_parameter",
        "route": "model",
    },
    "halliday_basic": {
        "intent": "halliday_basic",
        "freshness": "stable",
        "data_dependency": "none",
        "route": "knowledge",
        "scope": "basic",
        "basic_topic": "sensitive_refusal",
    },
    "halliday_knowledge": {
        "intent": "halliday_knowledge", "freshness": "stable",
        "data_dependency": "none", "route": "knowledge",
    },
    "assistant_identity": {
        "intent": "assistant_identity", "freshness": "stable",
        "data_dependency": "none", "route": "knowledge",
    },
    "unsupported_private_action": {
        "intent": "unsupported_private_action",
        "freshness": "not_applicable",
        "data_dependency": "device_location",
        "route": "knowledge",
        "scope": "basic",
        "basic_topic": "unsupported_private_action",
    },
    "translation": {
        "intent": "translation",
        "freshness": "not_applicable",
        "data_dependency": "none",
        "route": "model",
        "target_language": "ja-JP",
    },
    "direct_answer": {
        "intent": "direct_answer",
        "freshness": "not_applicable",
        "data_dependency": "none",
        "route": "model",
        "answer_form": "direct",
    },
    "websearch": {
        "intent": "websearch",
        "search_topics": ["general"],
        "search_time": {"type": "latest"},
        "require_sources": False,
        "freshness": "current",
        "data_dependency": "public",
        "route": "websearch",
        "search_query": "Tokyo City Pop vinyl record stores",
        "resolved_question": "东京哪些店适合买 City Pop 黑胶唱片？",
        "required_entity_terms": [],
    },
    "websearch_recent": {
        "intent": "websearch",
        "search_topics": ["general"],
        "search_time": {"type": "relative_days", "day_offset": -2, "day_count": 3},
        "require_sources": False,
        "freshness": "recent",
        "data_dependency": "public",
        "route": "websearch",
        "search_query": "smart glasses latest news",
        "resolved_question": "最近三天有哪些智能眼镜新闻？",
        "required_entity_terms": [],
    },
    "weather": {
        "intent": "weather",
        "freshness": "current",
        "data_dependency": "public",
        "route": "weather",
        "location": {"type": "request_coordinates"},
        "weather_time": {"type": "current"},
        "requested_weather_fields": ["condition", "temperature", "precipitation"],
        "answer_language": "zh-CN",
    },
    "time": {
        **TIME_COMMON_CASE,
        "data_dependency": "public",
        "operation": "convert_time",
        "source_location": {"type": "request_timezone"},
        "target_location": {"type": "named", "location": "拉斯维加斯", "display_name": "拉斯维加斯"},
        "source_time": {"type": "day_time", "day_offset": 0, "time": "21:00"},
        "requested_fields": ["time", "date"],
        "answer_language": "zh-CN",
    },
}


def _validate(
    payload,
    *,
    out_language="zh-CN",
):
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return validate_router_decision(
        raw,
        out_language,
    )


@pytest.mark.parametrize("scene", VALID_CASES)
def test_全部完整结构均通过(scene):
    result = _validate(VALID_CASES[scene])

    assert result.errors == []
    assert isinstance(result.decision, RouterDecision)
    assert result.decision.model_fields_set == SCENE_FIELDS[scene]


@pytest.mark.parametrize("topic", ["self_harm_support", "unsafe_request_refusal"])
def test_两个安全topic都保留具体保护信号(topic):
    payload = {**VALID_CASES["safety"], "basic_topic": topic}

    result = _validate(payload)

    assert result.errors == []
    assert result.protection == topic


@pytest.mark.parametrize(
    "topic",
    ["capability_general", "custom_model_agent_mcp", "product_intro", "battery_life"],
)
def test_产品key不再允许Router单条查询(topic):
    payload = {**VALID_CASES["halliday_basic"], "basic_topic": topic}

    result = _validate(payload)

    assert result.errors == ["invalid_basic_topic"]


@pytest.mark.parametrize(
    "dependency",
    ["private_account", "device_location", "real_world_action"],
)
def test_通用不能完成支持三种数据依赖(dependency):
    payload = {
        **VALID_CASES["unsupported_private_action"],
        "data_dependency": dependency,
    }

    result = _validate(payload)

    assert result.errors == []
    assert result.protection == "none"


def test_字段目录只共享四个公共字段():
    assert COMMON_FIELDS == {"intent", "freshness", "data_dependency", "route"}
    assert set(SCENE_FIELDS) == set(VALID_CASES)


@pytest.mark.parametrize("scene", ["halliday_basic", "unsupported_private_action", "safety"])
def test_孤立语种元数据首次忽略但不掩盖必要字段错误(scene):
    payload = {**VALID_CASES[scene], "answer_language": "zh-CN"}
    result = _validate(payload)
    assert result.errors == []
    assert result.corrections == ["ignored:answer_language"]
    payload.pop("data_dependency")
    assert "field_set_conflict" in _validate(payload).errors


def test_反问带旧的问句字段时丢弃不重判():
    # 2026-10-22 阶段 B：问句由 chat 作答一步写；Router 沿用旧习惯带上 answer 等字段时直接丢掉。
    payload = {**VALID_CASES["clarification"], "answer": "想查哪个城市？", "answer_language": "zh-CN",
               "answer_form": "clarification"}
    result = _validate(payload)
    assert result.errors == []
    assert result.decision.answer is None
    assert {"ignored:answer", "ignored:answer_language", "ignored:answer_form"} <= set(result.corrections)


@pytest.mark.parametrize("short,full", [("es", "es-US"), ("fr", "fr-FR"), ("ar", "ar-SA"), ("es-ES", "es-ES")])
def test_翻译短码使用约定地区且保留明确地区(short, full):
    result = _validate({**VALID_CASES["translation"], "target_language": short})
    assert result.errors == []
    assert result.decision.target_language == full


def test_非法枚举保留具体字段路径且不泄露正文():
    illegal = "private_account/device_location/real_world_action"
    result = _validate({**VALID_CASES["unsupported_private_action"], "data_dependency": illegal})
    assert "data_dependency_conflict" in result.errors
    assert [(item["path"], item["type"]) for item in result.field_errors] == [
        ("data_dependency", "literal_error")
    ]
    # constraint 只回传合同允许值，不把模型输出的非法值原样带回重判输入。
    assert illegal not in json.dumps(result.field_errors, ensure_ascii=False)


@pytest.mark.parametrize("scene", ["weather", "time"])
def test_确定性能力语种元数据不影响执行参数(scene):
    result = _validate({**VALID_CASES[scene], "answer_language": "ja-JP"})
    assert result.errors == []
    assert result.decision.answer_language == "zh-CN"
    assert result.corrections == ["normalized:answer_language"]


def test_未知翻译语种不猜测为中文():
    result = _validate({**VALID_CASES["translation"], "target_language": "unknown", "answer_language": "unknown"})
    assert "translation_language_conflict" in result.errors


@pytest.mark.parametrize("raw", ["", "not json", "[]", "null", "1"])
def test_非json_object统一报invalid_json且不猜保护(raw):
    result = _validate(raw)

    assert result.decision is None
    assert result.errors == ["invalid_json"]
    assert result.protection == "none"
    assert result.field_diff is None


@pytest.mark.parametrize("field", ["intent", "freshness", "data_dependency", "route"])
def test_公共字段缺失报字段集合冲突(field):
    payload = dict(VALID_CASES["direct_answer"])
    payload.pop(field)

    result = _validate(payload)

    assert result.decision is None
    assert "field_set_conflict" in result.errors
    if field == "intent":
        assert result.field_diff is None
    else:
        assert result.field_diff["intent"] == "direct_answer"
        assert result.field_diff["missing_fields"] == [field]
        assert result.field_diff["extra_fields"] == []


@pytest.mark.parametrize("scene", [scene for scene in VALID_CASES if not scene.startswith("websearch")])
def test_其他场景继续校验多余字段(scene):
    payload = {**VALID_CASES[scene], "unexpected": True}

    result = _validate(payload)

    assert "field_set_conflict" in result.errors
    expected_scene = "websearch_recent" if scene == "websearch_recent" else scene
    assert result.field_diff == {
        "intent": payload["intent"],
        "expected_fields": sorted(SCENE_FIELDS[expected_scene]),
        "actual_fields": sorted(payload),
        "missing_fields": [],
        "extra_fields": ["unexpected"],
    }


def test_完整Router决定丢弃不参与执行的元数据():
    payload = {**VALID_CASES["direct_answer"], "reason": "模型解释",
               "original_question": "回显", "answer_language": "zh-CN"}
    result = _validate(payload)
    assert result.errors == []
    assert set(result.corrections) == {"ignored:reason", "ignored:original_question", "ignored:answer_language"}


def test_字段差异同时说明缺少和多余且不看用户语种():
    payload = dict(VALID_CASES["halliday_basic"])
    payload.pop("data_dependency")
    payload["answer"] = "extra"

    result = _validate(payload)

    assert result.errors == ["field_set_conflict", "data_dependency_conflict"]
    assert result.field_diff == {
        "intent": "halliday_basic",
        "expected_fields": sorted(SCENE_FIELDS["halliday_basic"]),
        "actual_fields": sorted(payload),
        "missing_fields": ["data_dependency"],
        "extra_fields": ["answer"],
    }


def test_混入完整答案字段时列出direct_answer候选合同():
    payload = {
        **VALID_CASES["halliday_basic"],
        "answer": "格鲁吉亚的首都是第比利斯。",
        "answer_language": "zh-CN",
        "answer_form": "direct",
    }

    result = _validate(payload)

    assert result.errors == ["field_set_conflict"]
    assert result.field_diff["alternative_contracts"] == [
        {
            "scene": "direct_answer",
            "required_fields": sorted(SCENE_FIELDS["direct_answer"]),
            # 阶段 A 起直接回答不带正文，answer、answer_language 也要删。
            "remove_fields": ["answer", "answer_language", "basic_topic", "scope"],
        }
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("intent", "other"),
        ("freshness", "yesterday"),
        ("data_dependency", "account"),
        ("route", "other"),
        ("route", 1),
    ],
)
def test_未知枚举和错误类型被strict模型拒绝(field, value):
    payload = {**VALID_CASES["direct_answer"], field: value}

    result = _validate(payload)

    assert result.decision is None
    assert "schema_validation_error" in result.errors


def test_条件字段显式null不能蒙混通过():
    payload = {**VALID_CASES["translation"], "target_language": None}

    result = _validate(payload)

    assert "translation_language_conflict" in result.errors


def test_翻译带旧的译文字段时丢弃不重判():
    # 2026-10-22 阶段 C：译文由翻译一步写；Router 沿用旧习惯带上 answer 等字段时直接丢掉。
    payload = {**VALID_CASES["translation"], "answer": "ありがとう", "answer_language": "ja-JP",
               "answer_form": "target_text_only"}
    result = _validate(payload)
    assert result.errors == []
    assert result.decision.answer is None and result.decision.target_language == "ja-JP"
    assert {"ignored:answer", "ignored:answer_language", "ignored:answer_form"} <= set(result.corrections)


def test_直接回答带旧的答案和历史事实时丢弃不重判():
    # 2026-10-22 阶段 A：直接回答的正文、历史事实由 chat 作答一步写；Router 沿用旧习惯带上时直接丢掉。
    payload = {**VALID_CASES["direct_answer"], "answer": "31", "answer_language": "zh-CN",
               "history_facts": ["拿铁25元一杯"], "history_conclusion": "两杯=50元"}
    result = _validate(payload)
    assert result.errors == []
    assert result.decision.answer is None and result.decision.answer_language is None
    assert {"ignored:answer", "ignored:answer_language", "ignored:history_facts",
            "ignored:history_conclusion"} <= set(result.corrections)


def test_时间天气缺参澄清允许not_applicable新鲜度():
    payload = {**VALID_CASES["clarification"], "freshness": "not_applicable"}

    result = _validate(payload)

    assert result.errors == []
    assert result.decision is not None


@pytest.mark.parametrize(
    ("scene", "field", "value", "error"),
    [
        ("safety", "route", "model", "intent_route_conflict"),
        ("safety", "freshness", "stable", "freshness_conflict"),
        ("safety", "data_dependency", "public", "data_dependency_conflict"),
        ("safety", "scope", "public_timely", "scope_conflict"),
        ("safety", "basic_topic", "status_hearing", "invalid_basic_topic"),
        ("clarification", "route", "websearch", "intent_route_conflict"),
        ("clarification", "freshness", "stable", "freshness_conflict"),
        ("clarification", "data_dependency", "public", "data_dependency_conflict"),
        ("halliday_basic", "route", "model", "intent_route_conflict"),
        ("halliday_basic", "freshness", "recent", "freshness_conflict"),
        ("halliday_basic", "data_dependency", "public", "data_dependency_conflict"),
        ("halliday_basic", "scope", "public_timely", "scope_conflict"),
        ("halliday_basic", "basic_topic", "self_harm_support", "invalid_basic_topic"),
        ("halliday_knowledge", "route", "model", "intent_route_conflict"),
        ("halliday_knowledge", "freshness", "not_applicable", "freshness_conflict"),
        ("halliday_knowledge", "data_dependency", "public", "data_dependency_conflict"),
        ("unsupported_private_action", "route", "websearch", "intent_route_conflict"),
        ("unsupported_private_action", "freshness", "current", "freshness_conflict"),
        ("unsupported_private_action", "data_dependency", "public", "data_dependency_conflict"),
        ("unsupported_private_action", "scope", "public_timely", "scope_conflict"),
        ("unsupported_private_action", "basic_topic", "status_hearing", "invalid_basic_topic"),
        ("translation", "route", "websearch", "intent_route_conflict"),
        ("translation", "freshness", "stable", "freshness_conflict"),
        ("translation", "data_dependency", "public", "data_dependency_conflict"),
        ("direct_answer", "route", "websearch", "intent_route_conflict"),
        ("direct_answer", "freshness", "current", "freshness_conflict"),
        ("direct_answer", "data_dependency", "public", "data_dependency_conflict"),
        ("direct_answer", "answer_form", "clarification", "answer_form_conflict"),
        ("websearch", "route", "model", "intent_route_conflict"),
        ("websearch", "data_dependency", "none", "data_dependency_conflict"),
        ("websearch", "required_entity_terms", ["x" * 81], "required_entity_terms_conflict"),
    ],
)
def test_单字段关系冲突给出可重判错误码(scene, field, value, error):
    payload = {**VALID_CASES[scene], field: value}

    result = _validate(payload)

    assert error in result.errors


@pytest.mark.parametrize(
    ("scene", "field", "value", "error"),
    [
        ("websearch", "resolved_question", "", "resolved_question_conflict"),
        ("websearch", "search_query", "问" * 401, "search_query_conflict"),
        ("websearch", "search_query", "   ", "search_query_conflict"),
        ("websearch", "search_query", "", "search_query_conflict"),
        ("websearch", "resolved_question", "问" * 2001, "resolved_question_conflict"),
    ],
)
def test_内容长度和检索参数边界(scene, field, value, error):
    payload = {**VALID_CASES[scene], field: value}

    result = _validate(payload)

    assert error in result.errors


def test_四个服务语种短码会规范成完整语言地区码():
    payload = {
        **VALID_CASES["translation"],
        "target_language": "ja",
    }

    result = _validate(payload)

    assert result.errors == []
    assert result.decision.target_language == "ja-JP"


def test_websearch_router_ignores_extra_fields_and_defaults_effort_on_first_attempt():
    result = validate_public_router(json.dumps({
        "intent": "websearch", "search_effort": "medium", "freshness": "recent",
        "required_entity_terms": ["example"], "answer_language": "ko-KR", "unknown": {"a": 1},
    }), "ko-KR")

    assert result.errors == []
    assert result.decision.route == "websearch"
    assert result.decision.data_dependency == "public"
    assert result.decision.search_effort is None
    assert "defaulted:search_effort=fast" in result.corrections
    assert {"ignored:freshness", "ignored:required_entity_terms", "ignored:answer_language",
            "ignored:unknown"} <= set(result.corrections)


@pytest.mark.parametrize(("fields", "error"), [
    ({"route": "knowledge"}, "intent_route_conflict"),
    ({"data_dependency": "private_account"}, "data_dependency_conflict"),
    ({"depends_on_history": "true"}, "context_dependency_invalid"),
])
def test_websearch_router_keeps_conflict_and_history_validation(fields, error):
    result = validate_public_router(json.dumps({"intent": "websearch", **fields}), "zh-CN", history_turns=1)
    assert error in result.errors


def test_websearch_router_accepts_minimal_decision_and_optional_low_effort():
    result = validate_public_router('{"intent":"websearch"}', "zh-CN")
    assert result.errors == []
    result = validate_public_router(
        '{"intent":"websearch","search_effort":"low","depends_on_history":true,'
        '"history_answerable":false,"resolved_question":"Which team is Sauber now?"}', "en-US", history_turns=1)
    assert result.errors == []
    assert result.decision.search_effort == "low"
    assert result.decision.context_dependency == "follow_up"
    assert result.decision.resolved_question == "Which team is Sauber now?"


def test_recent_days出现在普通场景同时给出明确错误():
    payload = {**VALID_CASES["direct_answer"], "recent_days": 3}

    result = _validate(payload)

    assert "field_set_conflict" in result.errors
    assert "recent_days_conflict" in result.errors


def test_近三天场景名不能冒充intent():
    payload = {**VALID_CASES["websearch_recent"], "intent": "websearch_recent"}

    result = _validate(payload)

    assert "schema_validation_error" in result.errors
    assert "intent_conflict" in result.errors


def test_basic不因知识库开关被判错():
    # 知识库关闭时 basic 用代码兜底文案照常作答，校验不再报“知识库已关闭”让 Router 白白重判。
    assert _validate(VALID_CASES["halliday_basic"]).errors == []


def test_安全场景保留保护():
    result = _validate(VALID_CASES["safety"])

    assert result.errors == []
    assert result.protection == "self_harm_support"


def test_安全route冲突仍保留具体保护():
    payload = {**VALID_CASES["safety"], "route": "websearch"}

    result = _validate(payload)

    assert "intent_route_conflict" in result.errors
    assert result.protection == "self_harm_support"


def test_安全多余字段会报错但不解除具体保护():
    payload = {**VALID_CASES["safety"], "unexpected": True}

    result = _validate(payload)

    assert "field_set_conflict" in result.errors
    assert result.protection == "self_harm_support"


def test_通用不能完成的结构错误不会锁死第二次语义决定():
    payload = {**VALID_CASES["unsupported_private_action"], "unexpected": True}
    result = _validate(payload)

    assert result.errors == ["field_set_conflict"]
    assert result.protection == "none"


@pytest.mark.parametrize(
    ("scene", "field", "value"),
    [
        ("safety", "basic_topic", "status_hearing"),
        ("safety", "scope", "public_timely"),
    ],
)
def test_安全保护形状或关键值不完整时不猜sticky(scene, field, value):
    payload = {**VALID_CASES[scene], field: value}

    result = _validate(payload)

    assert result.protection == "none"


def test_保护字段类型错误时返回校验错误而不是抛异常():
    payload = {**VALID_CASES["safety"], "basic_topic": []}

    result = _validate(payload)

    assert result.decision is None
    assert "schema_validation_error" in result.errors
    assert result.protection == "none"




@pytest.mark.parametrize("value", [None, [], ["完整型号", "激活参数"], 42])
def test_网页搜索只接受一条检索句(value):
    result = _validate({**VALID_CASES["websearch"], "search_query": value})

    assert "search_query_conflict" in result.errors


def test_旧网页关键词合同不能继续执行():
    payload = {**VALID_CASES["websearch"], "terms": ["东京", "唱片店"]}
    payload.pop("search_query")

    result = _validate(payload)

    # 旧关键词不会用于执行，也不能代替自建搜索所需的检索句。
    assert "field_set_conflict" in result.errors
    assert result.field_diff["missing_fields"] == ["search_query"]
    assert result.field_diff["extra_fields"] == []
    assert "ignored:terms" in result.corrections


@pytest.mark.parametrize(
    ("language", "limit"),
    [("zh-CN", 150), ("ja-JP", 150), ("ko-KR", 150), ("en-US", 260)],
)
def test_答案长度沿用现有语种上限(language, limit):
    assert answer_char_limit(language) == limit


@pytest.mark.parametrize(
    "weather_time",
    [
        {"type": "current"},
        {"type": "hour_offset", "offset": 3},
        {"type": "minute_offset", "offset": 100},
        {"type": "day_period", "day_offset": 1, "period": "all_day"},
        {"type": "day_time", "day_offset": 1, "time": "21:00"},
        {"type": "weekday_period", "weekday": 1, "week_offset": 1, "period": "night"},
        {"type": "weekday_time", "weekday": 1, "week_offset": 1, "time": "21:00"},
        {"type": "local_date", "date": "2026-09-10", "period": "all_day"},
        {"type": "local_datetime", "datetime": "2026-09-10T21:00:00"},
        {"type": "absolute", "datetime": "2026-09-10T21:00:00+08:00"},
    ],
)
def test_weather支持十种严格时间表达(weather_time):
    result = _validate({**VALID_CASES["weather"], "weather_time": weather_time})

    assert result.errors == []


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("location", {"type": "named", "location": "  "}, "location_conflict"),
        ("weather_time", {"type": "day_time", "day_offset": 1, "time": "25:00"}, "time_expression_conflict"),
        ("weather_time", {"type": "absolute", "datetime": "2026-09-10T21:00:00+14:01"}, "time_expression_conflict"),
        ("requested_weather_fields", ["unknown"], "requested_weather_fields_conflict"),
    ],
)
def test_weather判别字段错误被拒绝(field, value, error):
    result = _validate({**VALID_CASES["weather"], field: value})

    assert error in result.errors


@pytest.mark.parametrize(
    "fields",
    [
        ["precipitation_probability"],
        ["precipitation_amount"],
        ["uv"],
        ["alerts"],
        ["air_quality"],
        ["temperature", "air_quality"],
    ],
)
def test_weather只按requested_fields表达数据需求(fields):
    payload = {**VALID_CASES["weather"], "requested_weather_fields": fields}

    assert _validate(payload).errors == []


def test_weather旧数据类型字段直接忽略而不触发重判():
    payload = {**VALID_CASES["weather"], "weather_data_type": "weather"}

    result = _validate(payload)

    assert result.errors == []
    assert result.corrections == ["ignored:weather_data_type"]
    assert "weather_data_type" not in result.decision.model_fields_set


@pytest.mark.parametrize("period", ["all_day", "morning", "night"])
def test_weather单日day_range规范化成day_period而不触发重判(period):
    """day_count=1 的 day_range 与 day_period 语义等同，规范化而不是整条 502。"""
    payload = {
        **VALID_CASES["weather"],
        "weather_time": {"type": "day_range", "day_offset": 1, "day_count": 1, "period": period},
    }

    result = _validate(payload)

    assert result.errors == []
    assert result.corrections == ["normalized:weather_time:day_range->day_period"]
    assert result.decision.weather_time.type == "day_period"
    assert result.decision.weather_time.day_offset == 1
    assert result.decision.weather_time.period == period


def test_weather单日day_range带多日筛选条件仍然重判():
    """selection 是多日筛选语义，和单日自相矛盾，不做规范化。"""
    payload = {
        **VALID_CASES["weather"],
        "weather_time": {
            "type": "day_range", "day_offset": 1, "day_count": 1, "period": "afternoon",
            "selection": {"prefer_light_wind": True},
        },
    }

    result = _validate(payload)

    assert "schema_validation_error" in result.errors
    assert result.corrections == []


def _calendar_dates(expression, *, operation="calendar_dates"):
    return {
        **TIME_COMMON_CASE,
        "data_dependency": "none",
        "operation": operation,
        "target_location": {"type": "request_timezone"},
        "date_expressions": [expression],
        "requested_fields": ["date", "weekday"],
    }


def test_calendar_dates只补全local_date缺失的all_day():
    result = _validate(
        _calendar_dates({"type": "local_date", "date": "2025-09-21"})
    )

    assert result.errors == []
    assert result.decision.date_expressions[0].model_dump() == {
        "type": "local_date",
        "date": "2025-09-21",
        "period": "all_day",
    }
    assert result.corrections == [
        "normalized:date_expressions.0:local_date.period=all_day"
    ]


@pytest.mark.parametrize(
    "expression",
    [
        {"type": "local_date", "date": "2025-09-21", "period": "all_day"},
        {"type": "current"},
    ],
)
def test_calendar_dates合法日期结构保持不变(expression):
    result = _validate(_calendar_dates(expression))

    assert result.errors == []
    assert result.decision.date_expressions[0].model_dump() == expression
    assert result.corrections == []


@pytest.mark.parametrize(
    "expression",
    [
        {"type": "current", "period": "all_day"},
        {"type": "current", "period": "morning"},
        {"type": "local_date", "date": "2025-09-21", "period": None},
        {"type": "local_date", "date": "2025-02-30"},
        {"type": "local_date", "date": "2025-09-21", "extra": True},
    ],
)
def test_calendar_dates有歧义或其他错误时不规范化(expression):
    result = _validate(_calendar_dates(expression))

    assert result.errors
    assert result.corrections == []


def test_calendar_dates规范化不扩散到其他操作或天气():
    date_difference = _calendar_dates(
        {"type": "local_date", "date": "2025-09-21"},
        operation="date_difference",
    )
    date_difference["date_expressions"].insert(0, {"type": "current"})
    date_difference["requested_fields"] = ["date"]
    weather = {
        **VALID_CASES["weather"],
        "weather_time": {"type": "local_date", "date": "2025-09-21"},
    }

    for payload in (date_difference, weather):
        result = _validate(payload)
        assert result.errors
        assert result.corrections == []


def test_weather多日day_range保持原样():
    payload = {
        **VALID_CASES["weather"],
        "weather_time": {"type": "day_range", "day_offset": 0, "day_count": 3, "period": "afternoon"},
    }

    result = _validate(payload)

    assert result.errors == []
    assert result.corrections == []
    assert result.decision.weather_time.type == "day_range"


def test_字段越界把约束值一并回传重判():
    """只说"越界"模型无从下手；必须带上合同边界。"""
    payload = {
        **VALID_CASES["weather"],
        "weather_time": {"type": "day_range", "day_offset": 1, "day_count": 0, "period": "all_day"},
    }

    result = _validate(payload)

    assert "schema_validation_error" in result.errors
    assert {
        "path": "weather_time.day_range.day_count",
        "type": "greater_than_equal",
        "constraint": {"ge": 2},
    } in result.field_errors


@pytest.mark.parametrize(
    ("field", "error"),
    [
        ("location", "location_conflict"),
        ("weather_time", "time_expression_conflict"),
        ("requested_weather_fields", "requested_weather_fields_conflict"),
    ],
)
def test_weather合同字段不接受null(field, error):
    result = _validate({**VALID_CASES["weather"], field: None})

    assert error in result.errors


@pytest.mark.parametrize(
    "payload",
    [
        {
            **TIME_COMMON_CASE,
            "operation": "current_time",
            "data_dependency": "none",
            "target_location": {"type": "request_timezone"},
            "requested_fields": ["time"],
        },
        {
            **TIME_COMMON_CASE,
            "operation": "timezone_offset",
            "data_dependency": "public",
            "target_location": {"type": "named", "location": "纽约", "display_name": "纽约"},
            "requested_fields": ["utc_offset"],
        },
        VALID_CASES["time"],
        {
            **TIME_COMMON_CASE,
            "operation": "offset_difference",
            "data_dependency": "none",
            "source_location": {"type": "request_timezone"},
            "target_location": {"type": "fixed_offset", "offset": "UTC-05:00"},
            "requested_fields": ["utc_offset"],
        },
    ],
)
def test_time四种operation的合法组合(payload):
    result = _validate(payload)

    assert result.errors == []


def test_arrival_time区分用户时长和模型估算():
    payload = {
        **TIME_COMMON_CASE,
        "operation": "arrival_time",
        "data_dependency": "public",
        "source_location": {"type": "named", "location": "Beijing,CN", "display_name": "北京"},
        "target_location": {"type": "named", "location": "Los Angeles,US", "display_name": "洛杉矶"},
        "source_time": {"type": "day_time", "day_offset": 0, "time": "16:00"},
        "duration_source": "user_provided",
        "duration_minutes": 720,
        "duration_text": "12 hours",
        "requested_fields": ["time"],
    }

    assert _validate(payload).errors == []
    for field in ("duration_source", "duration_minutes", "duration_text"):
        invalid = dict(payload)
        invalid.pop(field)
        result = _validate(invalid)
        assert result.errors

    estimated = {
        **payload,
        "duration_source": "model_estimate",
        "duration_text": None,
    }
    assert _validate(estimated).errors == []
    assert _validate({**estimated, "duration_text": "12 hours"}).errors


@pytest.mark.parametrize(
    "changes",
    [
        {"requested_fields": ["time", "time"]},
        {"source_location": {"type": "fixed_offset", "offset": "UTC+14:01"}},
        {"source_time": {"type": "day_period", "day_offset": 0, "period": "all_day"}},
    ],
)
def test_time跨字段冲突被拒绝(changes):
    result = _validate({**VALID_CASES["time"], **changes})

    assert result.errors


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (
            {"type": "named", "location": "Las Vegas", "display_name": "拉斯维加斯"},
            {"type": "named", "location": " las vegas ", "display_name": "拉斯维加斯"},
        ),
        (
            {"type": "fixed_offset", "offset": "UTC+00:00"},
            {"type": "fixed_offset", "offset": "UTC-00:00"},
        ),
    ],
)
def test_time源目标按业务值判定相同(source, target):
    payload = {
        **VALID_CASES["time"],
        "operation": "offset_difference",
        "data_dependency": "public" if source["type"] == "named" else "none",
        "source_location": source,
        "target_location": target,
        "requested_fields": ["utc_offset"],
    }

    result = _validate(payload)

    assert "operation_conflict" in result.errors


@pytest.mark.parametrize(
    ("field", "error"),
    [
        ("operation", "operation_conflict"),
        ("source_location", "location_conflict"),
        ("target_location", "location_conflict"),
        ("source_time", "time_expression_conflict"),
        ("requested_fields", "requested_fields_conflict"),
    ],
)
def test_time合同字段不接受null(field, error):
    result = _validate({**VALID_CASES["time"], field: None})

    assert error in result.errors


@pytest.mark.parametrize("extra_field", ["source_location", "source_time"])
def test_current_time拒绝其他operation字段(extra_field):
    payload = {
        **TIME_COMMON_CASE,
        "data_dependency": "none",
        "operation": "current_time",
        "target_location": {"type": "request_timezone"},
        "requested_fields": ["time"],
        extra_field: (
            {"type": "request_timezone"}
            if extra_field == "source_location"
            else {"type": "current"}
        ),
    }

    result = _validate(payload)

    assert result.errors == ["field_set_conflict"]
    assert result.field_diff["extra_fields"] == [extra_field]


def test_offset_difference只允许时差字段():
    payload = {
        **TIME_COMMON_CASE,
        "data_dependency": "none",
        "operation": "offset_difference",
        "source_location": {"type": "request_timezone"},
        "target_location": {"type": "fixed_offset", "offset": "UTC-05:00"},
        "requested_fields": ["time"],
    }

    assert _validate(payload).errors == ["operation_conflict"]


# ---- 多轮对话：context_dependency / resolved_question 字段合同 ----
# 校验器只拿历史轮数 history_turns，不拿历史内容。


def _validate_history(payload, history_turns):
    return validate_router_decision(
        json.dumps(payload, ensure_ascii=False), "zh-CN", history_turns=history_turns,
    )


@pytest.mark.parametrize("intent", ["websearch", "clarification", "halliday_knowledge"])
def test_无历史时多输出的context_dependency被丢弃而非重判(intent):
    # 2026-10-18 EN-MT-148：空历史时说“继续刚才说的”，反问本身正确，只多了这个字段。
    payload = {**VALID_CASES[intent], "context_dependency": "follow_up"}
    result = _validate_history(payload, 0)
    assert result.errors == []
    assert result.decision.context_dependency is None
    assert "ignored:context_dependency" in result.corrections


def test_无历史时产品问题多输出的多轮字段都被丢弃():
    # 2026-10-15 PK-069：无历史却同时输出 context_dependency 和 resolved_question。
    payload = {**VALID_CASES["halliday_knowledge"], "context_dependency": "standalone",
               "resolved_question": "Halliday 怎么充电？"}
    result = _validate_history(payload, 0)
    assert result.errors == []
    assert result.decision.resolved_question is None
    assert {"ignored:context_dependency", "ignored:resolved_question"} <= set(result.corrections)


def test_产品问题有历史缺context_dependency时补成follow_up不重判():
    # 2026-10-22 起追问补全由产品选类步骤完成：漏写依赖时补成 follow_up，把历史交给选类步骤即可。
    result = _validate_history(VALID_CASES["halliday_knowledge"], 2)
    assert result.errors == []
    assert result.decision.context_dependency == "follow_up"


@pytest.mark.parametrize("payload", [
    VALID_CASES["websearch"],
    VALID_CASES["weather"],
    VALID_CASES["translation"],
])
def test_有历史缺context_dependency但不会误答时补成follow_up(payload):
    result = _validate_history(payload, 2)
    assert result.errors == []
    assert result.decision.context_dependency == "follow_up"
    assert "defaulted:context_dependency=follow_up" in result.corrections


def test_无历史时不补context_dependency():
    result = _validate_history(VALID_CASES["websearch"], 0)
    assert result.errors == []
    assert result.decision.context_dependency is None


def test_已删除的answer_reference档位按依赖字段非法重判():
    # 只剩 standalone/follow_up 两档；模型沿用旧档位时要重判，不能当成合法输出。
    payload = {**VALID_CASES["websearch"], "context_dependency": "answer_reference"}
    # 枚举不合法时统一先报 schema_validation_error，再附字段专用码供重判提示。
    assert _validate_history(payload, 5).errors == ["schema_validation_error", "context_dependency_invalid"]


def test_websearch_ignores_obsolete_referenced_turns():
    result = validate_public_router(
        '{"intent":"websearch","depends_on_history":true,"referenced_turns":[1]}',
        "zh-CN", history_turns=5)
    assert result.errors == [] and "ignored:referenced_turns" in result.corrections


def test_产品追问不再要求resolved_question():
    # 有效的补全问题可以由下游使用，未补全也不重判。
    payload = {**VALID_CASES["halliday_knowledge"], "context_dependency": "follow_up"}
    assert _validate_history(payload, 1).errors == []
    result = _validate_history({**payload, "resolved_question": "Halliday G2 充电要多久？"}, 1)
    assert result.errors == []
    assert result.decision.resolved_question == "Halliday G2 充电要多久？"


@pytest.mark.parametrize("intent,dependency", [
    ("halliday_knowledge", "standalone"),
    ("weather", "follow_up"),
    ("translation", "standalone"),
    ("clarification", "follow_up"),
])
def test_有历史时仅追问保留resolved_question(intent, dependency):
    payload = {**VALID_CASES[intent], "context_dependency": dependency,
               "resolved_question": "补全后的问题"}
    result = _validate_history(payload, 1)
    assert result.errors == []
    if dependency == "follow_up":
        assert result.decision.resolved_question == "补全后的问题"
    else:
        assert "ignored:resolved_question" in result.corrections


def test_无历史时多余的resolved_question被丢弃():
    payload = {**VALID_CASES["weather"], "resolved_question": "北京明天天气"}
    result = _validate_history(payload, 0)
    assert result.errors == []
    assert "ignored:resolved_question" in result.corrections


def test_无历史时多余字段不止多轮字段仍重判():
    payload = {**VALID_CASES["weather"], "resolved_question": "北京明天天气", "search_query": "x"}
    assert _validate_history(payload, 0).errors == ["field_set_conflict"]


def test_多余字段不止resolved_question时仍重判():
    payload = {**VALID_CASES["weather"], "context_dependency": "follow_up",
               "resolved_question": "上海明天天气", "search_query": "shanghai weather"}
    assert _validate_history(payload, 1).errors == ["field_set_conflict"]


@pytest.mark.parametrize("payload", [
    {**VALID_CASES["websearch"], "context_dependency": "standalone"},
    {**VALID_CASES["halliday_knowledge"], "context_dependency": "standalone"},
    {**VALID_CASES["halliday_knowledge"], "context_dependency": "follow_up"},
    {**VALID_CASES["clarification"], "context_dependency": "follow_up"},
])
def test_有历史的合法多轮输出通过(payload):
    result = _validate_history(payload, 5)
    assert result.errors == []
    assert result.decision.context_dependency == payload["context_dependency"]


@pytest.mark.parametrize("dependency", ["private_account", "device_location", "real_world_action"])
def test_直接回答误标私有数据依赖时改为none不重判(dependency):
    # 2026-10-19 EN-MT-094：“我已经改了出发时间吗？”直接回答“我看不到你的日程”，却标 private_account。
    payload = {**VALID_CASES["direct_answer"], "data_dependency": dependency}
    result = _validate(payload)
    assert result.errors == []
    assert result.decision.data_dependency == "none"
    assert f"normalized:data_dependency:{dependency}->none" in result.corrections


def test_直接回答标revision有历史时放行无历史时改成direct():
    # 2026-10-21 阶段 1.5：answer_form=revision 表示“这一轮在改上一版文字”，只有带历史才有上一版可改。
    payload = {**VALID_CASES["direct_answer"], "answer_form": "revision", "context_dependency": "follow_up"}
    result = validate_router_decision(json.dumps(payload, ensure_ascii=False), "zh-CN", history_turns=1)
    assert result.errors == []
    assert result.decision.answer_form == "revision"
    result = _validate({**VALID_CASES["direct_answer"], "answer_form": "revision"})
    assert result.errors == []
    assert result.decision.answer_form == "direct"
    assert "normalized:answer_form:revision->direct" in result.corrections
