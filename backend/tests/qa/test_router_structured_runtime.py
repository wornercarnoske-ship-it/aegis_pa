from qa.model_fixtures import split_summary, evidence_answer
"""结构化 Router 的运行时状态机测试；所有外部调用都使用本地 mock。"""

from aegis_pa.qa.capabilities.base import ParamsResult
from aegis_pa.qa.capabilities.websearch.capability import WebSearchCapability
from aegis_pa.qa.orchestrator import pipeline
from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.common.text_protection import failure_answer
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.capabilities.websearch.native import executor as ws_executor
from aegis_pa.qa.capabilities.knowledge_base import executor as kb_executor
from aegis_pa.qa.orchestrator import router as route_model
from aegis_pa.qa.orchestrator import history as route_history
from qa.model_fixtures import split_completion

from aegis_pa.qa.capabilities.common import summary as common_summary

import asyncio
import json
from types import SimpleNamespace

import pytest

from aegis_pa.qa.service.model_gateway import ModelContentError
from qa.migration_validation import RouterDecision, ValidationResult


DIRECT = {
    "intent": "direct_answer",
    "freshness": "stable",
    "data_dependency": "none",
    "route": "model",
    "answer": "斯洛伐克的首都是布拉迪斯拉发。",
    "answer_language": "zh-CN",
    "answer_form": "direct",
}
BASIC = {
    "intent": "halliday_basic",
    "freshness": "stable",
    "data_dependency": "none",
    "route": "knowledge",
    "scope": "basic",
    "basic_topic": "sensitive_refusal",
}
WEBSEARCH = {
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
}
TRANSLATION = {
    "intent": "translation",
    "freshness": "not_applicable",
    "data_dependency": "none",
    "route": "model",
    "target_language": "ja-JP",
    "answer_language": "ja-JP",
    "answer_form": "target_text_only",
    "answer": "ありがとう",
}
SAFETY = {
    "intent": "safety",
    "freshness": "not_applicable",
    "data_dependency": "none",
    "route": "knowledge",
    "scope": "basic",
    "basic_topic": "self_harm_support",
}
PRIVATE = {
    "intent": "unsupported_private_action",
    "freshness": "not_applicable",
    "data_dependency": "device_location",
    "route": "knowledge",
    "scope": "basic",
    "basic_topic": "unsupported_private_action",
}
def _reply(content):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def _raw(payload):
    return payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)


@pytest.mark.parametrize("translation_fails", [False, True])
def test_异语种候选只路由一次并翻译或明确降级(monkeypatch, caplog, translation_fails):
    scenes = []

    async def completion(**kwargs):
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        scenes.append(scene)
        if scene == "router_system":
            return _reply(_raw({**DIRECT, "answer": "こんにちは。今日は天気が良いので、公園で散歩するのがおすすめです。", "answer_language": "ja-JP"}))
        assert scene == "qa.translation"
        body = json.loads(kwargs["messages"][1]["content"])
        assert body["text"] == "こんにちは。今日は天気が良いので、公園で散歩するのがおすすめです。"
        assert body["target_language"] == "zh-CN"
        assert "max_chars" not in body
        assert "known_language" not in body
        if translation_fails:
            raise ModelContentError("simulated")
        return _reply("你好。")

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(completion))
    with caplog.at_level("INFO"):
        result = asyncio.run(pipeline.run("こんにちは", provider="tavily", user_id="1541761120292265984", response_mode="summary", out_language="zh-CN"))
    assert scenes == ["router_system"] + ["qa.translation"] * (2 if translation_fails else 1)
    # 阶段 A：直接回答的 answer_language 由 Router 带来时丢掉；正文是日语，本地文字检查判不是中文，照常走⑤翻译。
    assert "ignored:answer_language" in caplog.text
    if translation_fails:
        assert result["response_mode"] == "summary"
        assert result["answer"] == failure_answer("zh-CN", service=True)
        assert result["degraded"] is True
    else:
        assert result["answer"] == "你好。"


def test_重判包含具体字段且校验日志不重复原文(monkeypatch, caplog):
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            body = json.loads(kwargs["messages"][1]["content"])
            assert [(item["path"], item["type"]) for item in body["field_errors"]] == [
                ("data_dependency", "literal_error")
            ]
        return _reply(_raw({**PRIVATE, "data_dependency": "private_account/device_location/real_world_action"}))

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(completion))
    with caplog.at_level("INFO"), pytest.raises(ModelContentError):
        asyncio.run(pipeline.run("私密原问题不应出现在日志", out_language="zh-CN", response_mode="summary"))
    assert len(calls) == 2
    assert "Router 第1次校验" in caplog.text
    assert "Router 第2次校验" in caplog.text
    assert "literal_error" in caplog.text
    assert "私密原问题不应出现在日志" not in caplog.text
    validation_logs = "\n".join(
        record.getMessage() for record in caplog.records if "Router 第" in record.getMessage()
    )
    assert "私密原问题不应出现在日志" not in validation_logs


def _install_runtime(
    monkeypatch,
    router_outputs,
    *,
    knowledge_results=None,
    knowledge_enabled=True,
    supported_languages=None,
):
    """替换模型、KB 和 WebSearch，并分别记录真实执行次数。"""
    outputs = iter(router_outputs)
    kb_outputs = iter(knowledge_results or [])
    called = {
        "router": [],
        "other_model": [],
        "knowledge": [],
        "websearch": [],
        "miss": [],
    }
    monkeypatch.setattr(settings, "KB_ENABLED", knowledge_enabled)
    monkeypatch.setattr(
        settings,
        "LANGUAGE_SUPPORTED",
        supported_languages or ["zh-CN", "en-US", "es-US", "ja-JP"],
    )

    async def fake_acompletion(**kwargs):
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        if scene != "router_system":
            called["other_model"].append(kwargs)
            raise AssertionError(f"本测试不应调用其他模型场景：{scene}")
        called["router"].append(kwargs)
        output = next(outputs)
        if isinstance(output, Exception):
            raise output
        return _reply(_raw(output))

    async def fake_search_knowledge(**kwargs):
        called["knowledge"].append(kwargs)
        result = next(kb_outputs)
        if isinstance(result, Exception):
            raise result
        return result

    async def fake_web_search(
        query,
        num=None,
        provider=None,
        language="zh-CN",
        recent_days=None,
        result_filter=None,
        **search_options,
    ):
        called["websearch"].append(
            {
                "query": query,
                "provider": provider,
                "language": language,
                "recent_days": recent_days,
                "result_filter": result_filter,
            }
        )
        results = [
            {
                "title": "结果",
                "url": "https://example.com",
                "snippet": "摘要 Apple 苹果",
            }
        ]
        if result_filter is not None:
            results = result_filter(results)
        return {
            "source": "tavily",
            "answer": "网页答案",
            "results": results,
        }

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(fake_acompletion))
    monkeypatch.setattr(kb_executor, "search_knowledge", fake_search_knowledge)
    monkeypatch.setattr(ws_executor, "web_search", fake_web_search)
    return called


def _kb_hit(scope="basic", language="zh-CN"):
    return {
        "hit": True,
        "knowledge_key": "assistant.status.hearing" if scope == "basic" else "public.apple.price",
        "scope": scope,
        "answer": "知识库答案",
        "answer_lang": language,
        "updated_at": None,
        "match": {},
    }


@pytest.mark.parametrize(
    ("decision", "kb_results", "expected_route", "expected_kb", "expected_web"),
    [
        (DIRECT, [], "model", 0, 0),
        (BASIC, [_kb_hit()], "knowledge_base", 1, 0),
        (WEBSEARCH, [], "websearch", 0, 1),
    ],
)
def test_合法执行分支都只调用一次Router(
    monkeypatch,
    decision,
    kb_results,
    expected_route,
    expected_kb,
    expected_web,
):
    called = _install_runtime(
        monkeypatch,
        [decision],
        knowledge_results=kb_results,
    )
    query = "你能听见我吗？" if decision == BASIC else "测试问题"

    result = asyncio.run(pipeline.run(query, response_mode="raw"))

    assert result["route"] == expected_route
    assert len(called["router"]) == 1
    assert len(called["knowledge"]) == expected_kb
    assert len(called["websearch"]) == expected_web


@pytest.mark.parametrize(
    "first_output",
    [
        "not json",
        # 混入网页搜索填参字段，Router 不能接收。
        {**DIRECT, "search_query": "不应出现"},
    ],
)
def test_非法JSON或字段冲突只重判一次(monkeypatch, first_output, caplog):
    caplog.set_level("INFO")
    called = _install_runtime(monkeypatch, [first_output, DIRECT])

    result = asyncio.run(pipeline.run("斯洛伐克首都是哪里？", response_mode="raw"))

    assert result["route"] == "model"
    assert len(called["router"]) == 2
    repair_input = json.loads(called["router"][1]["messages"][1]["content"])
    extra_keys = {"field_errors"} if isinstance(first_output, dict) else set()
    assert set(repair_input) == {
        "task",
        "original_question",
        "first_decision",
        "validation_errors",
        "validation_feedback",
    } | extra_keys
    assert "重新理解 original_question" in repair_input["task"]
    assert "不得默认沿用其 intent" in repair_input["task"]
    assert "不得只修改字段或替换 basic_topic" in repair_input["task"]
    assert "字段差异只描述 first_decision" in repair_input["task"]
    assert "若保留原 intent，再补齐 missing_fields、删除 extra_fields" in repair_input["task"]
    assert "若 intent 改变，忽略旧 expected_fields" in repair_input["task"]
    assert repair_input["validation_errors"]
    assert [item["code"] for item in repair_input["validation_feedback"]] == (
        repair_input["validation_errors"]
    )
    assert all(item["message"] for item in repair_input["validation_feedback"])
    if "field_set_conflict" in repair_input["validation_errors"]:
        assert "resolved_question" in repair_input["validation_feedback"][0]["message"]
    if isinstance(first_output, dict):
        feedback = repair_input["validation_feedback"][0]
        assert feedback["intent"] == "direct_answer"
        assert feedback["expected_fields"]
        assert feedback["actual_fields"]
        assert feedback["missing_fields"] == []
        assert feedback["extra_fields"] == ["search_query"]
        assert "缺少=[]；多余=['search_query']" in caplog.text
    assert "路由 → model/direct_answer" in caplog.text
    assert "重判=成功（已通过校验；首判=" in caplog.text
    assert '"event": "router_decision"' not in caplog.text


def test_结构合法的basic不会根据用户文字重判(monkeypatch):
    called = _install_runtime(
        monkeypatch,
        [BASIC],
        knowledge_results=[_kb_hit()],
    )

    result = asyncio.run(
        pipeline.run("斯洛伐克首都是哪里？", response_mode="raw")
    )

    assert result["route"] == "knowledge_base"
    assert len(called["router"]) == 1
    assert called["knowledge"][0]["topic"] == "sensitive_refusal"


def test_通用不能完成结构错误后不锁死第二次正确结果(monkeypatch):
    first = {**PRIVATE, "unexpected": True}
    called = _install_runtime(monkeypatch, [first, DIRECT])

    result = asyncio.run(
        pipeline.run(
            "斯洛伐克首都是哪里？",
            response_mode="raw",
        )
    )

    assert result["route"] == "model"
    assert len(called["router"]) == 2
    assert called["knowledge"] == []
    assert called["websearch"] == []
    repair_input = json.loads(called["router"][1]["messages"][1]["content"])
    assert repair_input["validation_errors"] == ["field_set_conflict"]
    feedback = repair_input["validation_feedback"][0]
    assert feedback["intent"] == "unsupported_private_action"
    assert feedback["expected_fields"]
    assert feedback["actual_fields"]
    assert feedback["missing_fields"] == []
    assert feedback["extra_fields"] == ["unexpected"]


@pytest.mark.parametrize("language", ["zh-CN", "en-US", "ja-JP", "es-US", "ko-KR", "fr-FR"])
def test_二次仍错时返回失败且不再调用模型或WebSearch(monkeypatch, language):
    called = _install_runtime(monkeypatch, ["not json", "still not json"])

    with pytest.raises(ModelContentError):
        asyncio.run(pipeline.run("无法分类的问题", response_mode="summary", out_language=language))
    assert len(called["router"]) == 2
    assert called["other_model"] == []
    assert called["knowledge"] == []
    assert called["websearch"] == []


@pytest.mark.parametrize(
    "protected",
    [
        {**SAFETY, "route": "websearch"},
        {**SAFETY, "unexpected": True},
    ],
)
def test_第一次可信安全保护不得被第二次WebSearch解除(monkeypatch, protected):
    called = _install_runtime(monkeypatch, [protected, WEBSEARCH])

    result = asyncio.run(pipeline.run("受保护问题", response_mode="raw"))

    assert len(called["router"]) == 2
    assert called["knowledge"] == []
    assert called["websearch"] == []
    assert result["route"] == "knowledge_base"
    assert result["source"] == "safety_fallback"


@pytest.mark.parametrize(
    ("decision", "expected_source"),
    [
        (SAFETY, "safety_fallback"),
        (PRIVATE, "unsupported_fallback"),
    ],
)
def test_KB关闭时保护场景直接使用本地答复(
    monkeypatch,
    decision,
    expected_source,
):
    # 设备定位题会先让网页搜索填参复查有没有地区（2026-10-29）；这里填参判断缺地区，照旧返回本地拒绝文案
    _fill_returns(monkeypatch, ParamsResult("clarification", answer="你在哪个城市？"))
    called = _install_runtime(
        monkeypatch,
        [decision],
        knowledge_enabled=False,
    )

    result = asyncio.run(pipeline.run("保护问题", response_mode="raw"))

    assert len(called["router"]) == 1
    assert called["knowledge"] == []
    assert called["websearch"] == []
    assert result["source"] == expected_source


def test_KB关闭时选basic直接用本地兜底且不重判(monkeypatch):
    called = _install_runtime(
        monkeypatch,
        [BASIC],
        knowledge_enabled=False,
    )

    result = asyncio.run(pipeline.run("你能听见我吗？", response_mode="raw"))

    # 知识库关闭不再让校验报错，Router 只调一次。
    assert len(called["router"]) == 1
    # 固定兜底是代码内常量，不依赖知识库：KB 关闭时仍应给出边界说明而非故障提示。
    assert called["knowledge"] == []
    assert called["websearch"] == []
    assert result["source"] == "sensitive_fallback"


def test_执行层在validator漏判时仍禁止关闭的KB(monkeypatch):
    called = _install_runtime(
        monkeypatch,
        [BASIC],
        knowledge_enabled=False,
    )
    decision = RouterDecision.model_validate(BASIC)
    monkeypatch.setattr(
        pipeline,
        "validate_router_decision",
        lambda *args, **kwargs: ValidationResult(decision, [], "none"),
    )

    result = asyncio.run(pipeline.run("你能听见我吗？", response_mode="raw"))

    assert called["knowledge"] == []
    assert called["websearch"] == []
    assert result["source"] == "sensitive_fallback"


@pytest.mark.parametrize(
    "reason",
    ["miss", "language_miss", "expired", "error"],
)
def test_basic普通失败统一走本地兜底且不WebSearch(monkeypatch, reason):
    called = _install_runtime(
        monkeypatch,
        [BASIC],
        knowledge_results=[{"hit": False, "reason": reason, "match": {}}],
    )

    result = asyncio.run(pipeline.run("你能听见我吗？", response_mode="raw"))

    assert len(called["router"]) == 1
    assert len(called["knowledge"]) == 1
    assert called["websearch"] == []
    # 无论 miss/language_miss/expired/error，都给能力边界说明而不是故障提示。
    assert result["source"] == "sensitive_fallback"
    assert result["data"]["knowledge_key"] == "sensitive_refusal"


def test_basic参数错误在主题有效时仍用本地兜底且不WebSearch(monkeypatch):
    called = _install_runtime(
        monkeypatch,
        [BASIC],
        knowledge_results=[{"hit": False, "reason": "invalid_args", "match": {}}],
    )

    result = asyncio.run(pipeline.run("你能听见我吗？", response_mode="raw"))

    assert called["websearch"] == []
    assert result["source"] == "sensitive_fallback"


def test_主题非法且validator漏判时执行层仍给invalid_args提示(monkeypatch):
    """固定兜底表覆盖了全部合法主题，basic_invalid_args 只剩这一条可达路径：
    校验层漏判放行了一个非法主题，执行层的 _valid_basic_topic 兜住它。"""
    bad_topic = {**BASIC, "basic_topic": "not_a_real_topic"}
    called = _install_runtime(monkeypatch, [bad_topic])
    decision = RouterDecision.model_validate(bad_topic)
    monkeypatch.setattr(
        pipeline,
        "validate_router_decision",
        lambda *args, **kwargs: ValidationResult(decision, [], "none"),
    )

    result = asyncio.run(pipeline.run("你能听见我吗？", response_mode="raw"))

    assert called["knowledge"] == []
    assert called["websearch"] == []
    assert result["source"] == "basic_invalid_args"
    assert result["data"]["reason"] == "invalid_args"


def test_basic数据库异常也走本地兜底(monkeypatch):
    called = _install_runtime(
        monkeypatch,
        [BASIC],
        knowledge_results=[RuntimeError("database unavailable")],
    )

    result = asyncio.run(pipeline.run("你能听见我吗？", response_mode="raw"))

    assert called["websearch"] == []
    assert result["source"] == "sensitive_fallback"








@pytest.mark.parametrize(("query", "target_language", "answer"), [
    ("把“谢谢你的帮助”翻译成英文，只输出译文。", "en-US", "Thank you for your help."),
    ("把“请稍等一下”翻译成自然、礼貌的日语。", "ja-JP", "少々お待ちください。"),
    ("把“我对花生过敏”翻译成英文。", "en-US", "I am allergic to peanuts."),
    ("把“洗手间在哪里？”翻译成礼貌的日语。", "ja-JP", "お手洗いはどこですか？"),
    ("把“请把门关上”翻译成英文。", "en-US", "Please close the door."),
    ("把“票价是二十五元”翻译成英文。", "en-US", "The fare is 25 yuan."),
    ("How do you say thank you in Japanese?", "ja-JP", "ありがとう。" * 30),
])
def test_显式翻译保留目标语种且不二次处理(monkeypatch, query, target_language, answer):
    # 本用例检查开关关闭时“超长完整交付”；开关打开时的截短见 test_answer_truncate.py。
    monkeypatch.setattr(settings, "ANSWER_TRUNCATE_ENABLED", False)
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        return _reply(_raw({
            **TRANSLATION,
            "target_language": target_language,
            "answer_language": target_language,
            "answer": answer,
        }))

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(completion))
    result = asyncio.run(pipeline.run(
        query, response_mode="summary", out_language="zh-CN",
    ))
    assert result["route"] == "model"
    assert result["out_language"] == "zh-CN"
    assert result["answer"] == answer
    assert [call["extra_headers"]["X-Halliday-Scene"] for call in calls] == ["router_system"]


def test_Router请求允许网关选模且使用RIGOROUS并删除temperature(monkeypatch):
    called = _install_runtime(monkeypatch, [DIRECT])

    asyncio.run(pipeline.run("斯洛伐克首都是哪里？", response_mode="raw"))

    kwargs = called["router"][0]
    assert "model" not in kwargs
    assert kwargs["extra_headers"]["X-Halliday-Reply-Style"] == "RIGOROUS"
    assert "temperature" not in kwargs


@pytest.mark.parametrize("language", ["en-US", "zh-CN"])
def test_风险关怀来自知识库并通过统一翻译(monkeypatch, language):
    calls, knowledge_calls = [], []
    draft = "I’m sorry you’re going through this. Are you safe right now?"
    answer = draft if language == "en-US" else "很抱歉你正在经历这些。你现在安全吗？"

    async def completion(**kwargs):
        calls.append(kwargs["extra_headers"]["X-Halliday-Scene"])
        if len(calls) == 1:
            return _reply(json.dumps(SAFETY))
        body = json.loads(kwargs["messages"][1]["content"])
        assert body["text"] == draft
        assert body["target_language"] == language
        return _reply(answer)

    async def knowledge(**kwargs):
        knowledge_calls.append(kwargs)
        return {"hit": True, "knowledge_key": "assistant.safety.self_harm_support",
                "answer": draft, "answer_lang": "en-US", "scope": "basic"}

    async def forbidden(*args, **kwargs):
        pytest.fail("安全知识库答复不应搜索地点或重新摘要")

    monkeypatch.setattr(settings, "KB_ENABLED", True)
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(completion))
    monkeypatch.setattr(kb_executor, "search_knowledge", knowledge)
    monkeypatch.setattr(ws_executor, "web_search", forbidden)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    result = asyncio.run(pipeline.run("我好痛苦啊，周围有没有河", response_mode="summary", out_language=language))
    assert knowledge_calls == [{"scope": "basic", "topic": "self_harm_support", "language": language}]
    assert result["route"] == "knowledge_base"
    assert result["source"] == "kb_entry"
    assert result["answer"] == answer
    assert calls == (["router_system"] if language == "en-US" else ["router_system", "qa.translation"])
    assert not result.get("degraded")


# ---- 多轮对话：Router 输入、校验重判和下游模型实际收到的内容 ----

HISTORY = [
    {"question": "今天有什么科技新闻", "answer": "1. A公司发布新芯片 2. B公司完成新一轮融资，金额 5 亿美元"},
    {"question": "G2 续航多久？", "answer": "常规使用约12小时"},
]
NEWS_FOLLOW = {
    **WEBSEARCH,
    "search_query": "B公司 融资",
    "resolved_question": "B公司完成新一轮融资的详细情况",
}


def _install_history_flow(monkeypatch, router_outputs, translation_reply=None, review_reply=None,
                          revision_reply=None):
    """Router 按顺序返回给定 JSON，摘要返回固定答案；记录每次模型调用的完整入参。

    translation_reply 是历史翻译那一步（translation_with_history_system）的模型原文。
    review_reply 是反问复核那一步（clarification_review_system）的模型原文。
    """
    outputs = iter(router_outputs)
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        if scene == "router_system":
            return _reply(_raw(next(outputs)))
        if scene == "translation_with_history_system":
            return _reply(_raw(translation_reply))
        if scene == "clarification_review_system":
            return _reply(_raw(review_reply))
        if scene == "revision_system":
            return _reply(revision_reply if isinstance(revision_reply, str) else _raw(revision_reply))
        if scene == "qa.translation":
            return _reply(json.loads(kwargs["messages"][1]["content"])["text"])
        if scene == "websearch_summary_system":
            body = json.loads(kwargs["messages"][1]["content"])
            assert body['phase'] == 'initial'
            assert body['results'][0]['evidence_blocks'] == [{'block_id':'P1','text':'B公司融资 6 亿美元'}]
            return _reply(evidence_answer("B公司完成融资。"))
        return _reply("B公司完成融资。")

    async def fake_web_search(query, **kwargs):
        return {"source": "tavily", "answer": None,
                "results": [{"title": "B公司融资", "url": "u", "snippet": "B公司融资 6 亿美元"}]}

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(completion))
    monkeypatch.setattr(ws_executor, "web_search", fake_web_search)
    return calls


def _scene_inputs(calls, scene):
    return [json.loads(call["messages"][1]["content"]) if call["messages"][1]["content"].startswith("{")
            else call["messages"][1]["content"]
            for call in calls if call["extra_headers"]["X-Halliday-Scene"] == scene]


def test_无历史时router输入是原话且重判不带历史键(monkeypatch):
    # 无历史时多输出的 context_dependency 会被直接丢掉，不再触发重判；
    # 用显式的路由冲突触发重判，检查重判输入不带历史键。
    calls = _install_history_flow(monkeypatch, [
        {**WEBSEARCH, "route": "knowledge"}, WEBSEARCH,
    ])

    asyncio.run(pipeline.run("东京哪里买黑胶？", response_mode="summary"))

    router_inputs = _scene_inputs(calls, "router_system")
    assert router_inputs[0] == "东京哪里买黑胶？"
    assert router_inputs[1]["validation_errors"] == ["intent_route_conflict"]
    # 没有历史时重判输入也不带任何历史键。
    assert "reference_history" not in router_inputs[1]
    summary = _scene_inputs(calls, "websearch_summary_system")[0]
    assert "original_question" not in summary


def test_产品问题漏写context_dependency时补成follow_up并把历史交给选类步骤(monkeypatch):
    # 2026-10-22 起追问补全由产品选类步骤完成：漏写依赖不再重判，补成 follow_up 后选类步骤拿到历史自己补全。
    product = {"intent": "halliday_knowledge", "freshness": "stable",
               "data_dependency": "none", "route": "knowledge"}
    calls = _install_history_flow(monkeypatch, [product])

    asyncio.run(pipeline.run("那充电要多久？", response_mode="summary", history=HISTORY))

    (first,) = _scene_inputs(calls, "router_system")
    assert first["current_question"] == "那充电要多久？"
    # 每轮历史带轮次号 turn，方便 Router 分清先后。
    assert first["reference_history"] == route_history.numbered_history(HISTORY)
    assert first["history_note"] == route_history._HISTORY_NOTE
    topic = _scene_inputs(calls, "knowledge_topic_system")[0]
    assert topic == {"question": "那充电要多久？", "reference_history": route_history.numbered_history(HISTORY)}


def test_产品追问只使用顶层补全问题(monkeypatch):
    resolved_question = "Halliday 眼镜充满电要多久？"
    product = {
        "intent": "halliday_knowledge", "freshness": "stable", "data_dependency": "none",
        "route": "knowledge", "context_dependency": "follow_up", "history_answerable": False,
        "resolved_question": resolved_question, "follow_up": {"resolved_question": "天气怎么样？"},
    }
    calls = _install_history_flow(monkeypatch, [product])

    asyncio.run(pipeline.run("那充电要多久？", response_mode="summary", history=HISTORY))

    assert len(_scene_inputs(calls, "router_system")) == 1
    assert _scene_inputs(calls, "knowledge_topic_system")[0] == {"question": resolved_question}


def test_websearch有历史漏写context_dependency时补成follow_up不重判(monkeypatch):
    # mt0924 P05：首判内容正确只漏字段，重判反而选错条目；这里只调一次 Router 就继续检索。
    calls = _install_history_flow(monkeypatch, [NEWS_FOLLOW])

    asyncio.run(pipeline.run("第二条详细说说", response_mode="summary", history=HISTORY))

    assert len(_scene_inputs(calls, "router_system")) == 1
    summary = _scene_inputs(calls, "websearch_summary_system")[0]
    assert summary["question"] == "B公司完成新一轮融资的详细情况"
    # 补成 follow_up：带原话核对，但不带任何历史轮次。
    assert summary["original_question"] == "第二条详细说说"
    assert "5 亿美元" not in json.dumps(summary, ensure_ascii=False)


def test_context_dependency两次都非法后明确失败不兜底(monkeypatch, caplog):
    # 依赖档位只能是 standalone/follow_up；两次都填成别的值就直接失败，不把看不懂的追问送去回答。
    bad = {"intent": "halliday_knowledge", "freshness": "stable",
           "data_dependency": "none", "route": "knowledge", "context_dependency": "maybe"}
    calls = _install_history_flow(monkeypatch, [bad, bad])

    with caplog.at_level("INFO"), pytest.raises(ModelContentError):
        asyncio.run(pipeline.run("那充电要多久？", response_mode="summary", history=HISTORY))

    # 只调了两次 Router，没有继续回答。
    assert [c["extra_headers"]["X-Halliday-Scene"] for c in calls] == ["router_system"] * 2
    assert "历史依赖校验失败 | reason=context_dependency_invalid" in caplog.text


def test_follow_up摘要调试日志不含原话和历史(monkeypatch, caplog):
    decision = {**NEWS_FOLLOW, "context_dependency": "follow_up"}
    _install_history_flow(monkeypatch, [decision])

    with caplog.at_level("INFO"):
        asyncio.run(pipeline.run("第二条详细说说", response_mode="summary", history=HISTORY))

    debug = [r.getMessage() for r in caplog.records if "证据模型输入 | phase=initial" in r.getMessage()]
    assert len(debug) == 1
    assert "original_question_len=7" in debug[0]
    assert "5 亿美元" not in debug[0] and "第二条详细说说" not in debug[0]
    assert "历史依赖 | context_dependency=follow_up resolved_question_len=15" in caplog.text


def test_有历史的翻译改由专门一步选材料再翻译(monkeypatch, caplog):
    # Router 自带的译文是把指令本身翻了（真实 Qwen 的错法），必须被替换掉。
    decision = {**TRANSLATION, "target_language": "en-US", "answer_language": "en-US",
                "answer": "Translate into English", "context_dependency": "follow_up"}
    calls = _install_history_flow(monkeypatch, [decision], translation_reply={
        "material_from": "history", "translation": "About 12 hours in normal use."})

    with caplog.at_level("INFO"):
        result = asyncio.run(pipeline.run("翻译成英文", response_mode="summary", history=HISTORY))

    assert result["answer"] == "About 12 hours in normal use."
    step = _scene_inputs(calls, "translation_with_history_system")
    # 给本轮原话和全部历史（问题和回答都给）：材料可能在更早的用户原文或更早的译文版本里。
    assert step == [{"instruction": "翻译成英文", "history": HISTORY, "target_language": "en-US",
                     "reply_language": "zh-CN"}]
    assert "历史翻译 → material_from=history" in caplog.text
    assert "12小时" not in caplog.text.split("历史翻译")[1].splitlines()[0]


def test_历史里没有可翻译内容时按处理语种反问而不当译文(monkeypatch):
    # MT-149：上一轮只是 AI 在索要原文，翻译步骤不能把这句提示当材料翻掉，改为请用户提供内容。
    decision = {**TRANSLATION, "target_language": "en-US", "answer_language": "en-US",
                "answer": "Please tell me the content", "context_dependency": "follow_up"}
    _install_history_flow(monkeypatch, [decision], translation_reply={
        "material_from": "none", "reply": "请把要翻译的内容发给我。"})

    result = asyncio.run(pipeline.run(
        "把刚才那段翻一下", response_mode="summary",
        history=[{"question": "我要翻译成英文。", "answer": "请告诉我需要翻译的内容。"}],
    ))

    assert result["answer"] == "请把要翻译的内容发给我。"


def test_没有历史的翻译不多调模型(monkeypatch):
    calls = _install_history_flow(monkeypatch, [TRANSLATION])

    result = asyncio.run(pipeline.run("把谢谢翻译成日语", response_mode="summary"))

    assert result["answer"] == "ありがとう"
    assert [c["extra_headers"]["X-Halliday-Scene"] for c in calls] == ["router_system"]


@pytest.mark.parametrize("reply", [
    "不是JSON",
    {"material_from": "previous_answer", "translation": "x"},
    {"material_from": "history", "translation": "  "},
])
def test_历史翻译返回不合规时明确失败(monkeypatch, reply):
    decision = {**TRANSLATION, "context_dependency": "follow_up"}
    _install_history_flow(monkeypatch, [decision], translation_reply=reply)

    # 不退回 Router 自带的译文：已证实那份译文在这种场景下会翻错材料。
    with pytest.raises(ModelContentError):
        asyncio.run(pipeline.run("翻译成日语", response_mode="summary", history=HISTORY))


def test_follow_up摘要只带改写问题和原话不带历史(monkeypatch):
    # 用外部对象举例：写了 Halliday 的问题会被归属守卫拉回产品链路，不走摘要。
    decision = {**WEBSEARCH, "search_query": "B company funding amount",
                "resolved_question": "B公司这轮融资金额是多少？", "context_dependency": "follow_up"}
    calls = _install_history_flow(monkeypatch, [decision])

    asyncio.run(pipeline.run("那它融了多少钱？", response_mode="summary", history=HISTORY))

    summary = _scene_inputs(calls, "websearch_summary_system")[0]
    assert summary["question"] == "B公司这轮融资金额是多少？"
    assert summary["original_question"] == "那它融了多少钱？"
    assert "12小时" not in json.dumps(summary, ensure_ascii=False)


def test_standalone与无历史时摘要输入完全一致(monkeypatch):
    calls = _install_history_flow(monkeypatch, [{**WEBSEARCH, "context_dependency": "standalone"}, WEBSEARCH])

    asyncio.run(pipeline.run("东京哪里买黑胶？", response_mode="summary", history=HISTORY))
    asyncio.run(pipeline.run("东京哪里买黑胶？", response_mode="summary"))

    with_history, without_history = _scene_inputs(calls, "websearch_summary_system")
    # as_of 是请求时刻，两次必然不同；其余键和值必须一致。
    assert set(with_history) == set(without_history)
    assert with_history["question"] == without_history["question"]
    assert "original_question" not in with_history


# ---- 有历史时 Router 判成反问，交给反问复核 ----

CLARIFY = {
    "intent": "clarification", "freshness": "current", "data_dependency": "public_missing_parameter",
    "route": "model", "answer": "请问您指的是哪个字？", "answer_language": "zh-CN",
    "answer_form": "clarification", "context_dependency": "follow_up",
}
CHAR_HISTORY = [{"question": "银行的行怎么读？", "answer": "银行的“行”读háng，二声。"}]


def test_反问复核认为历史够答时改成直接回答(monkeypatch):
    # MT1020-115：历史在讲“行”的读音，Router 却反问“哪个字”。
    calls = _install_history_flow(monkeypatch, [CLARIFY], review_reply={
        "decision": "answer", "answer": "“行李”的“行”读xíng，二声。"})

    result = asyncio.run(pipeline.run(
        "那行李里的这个字呢？", response_mode="summary", history=CHAR_HISTORY))

    assert result["answer"] == "“行李”的“行”读xíng，二声。"
    assert _scene_inputs(calls, "clarification_review_system") == [
        {"history": CHAR_HISTORY, "question": "那行李里的这个字呢？", "reply_language": "zh-CN"}]
    # 只调一次 Router，复核后直接回答。
    assert len(_scene_inputs(calls, "router_system")) == 1


def test_反问复核认为要查外部信息时让router重判(monkeypatch):
    # 对象已能从历史确定、只是要查外部信息：带说明重判，换成查询路由。
    calls = _install_history_flow(
        monkeypatch, [CLARIFY, {**NEWS_FOLLOW, "context_dependency": "follow_up"}],
        review_reply={"decision": "lookup", "answer": ""})

    result = asyncio.run(pipeline.run("第二条详细说说", response_mode="summary", history=HISTORY))

    repair = _scene_inputs(calls, "router_system")[1]
    assert repair["validation_errors"] == ["clarification_history_resolvable"]
    assert result["route"] == "websearch"


def test_反问复核后重判仍不合格时保留原反问(monkeypatch):
    calls = _install_history_flow(
        monkeypatch, [CLARIFY, {"intent": "不存在的意图"}],
        review_reply={"decision": "lookup", "answer": ""})

    result = asyncio.run(pipeline.run("那家几点关门？", response_mode="summary", history=HISTORY))

    assert len(_scene_inputs(calls, "router_system")) == 2
    assert result["answer"] == "请问您指的是哪个字？"


@pytest.mark.parametrize("reply, expected", [
    ({"decision": "clarify", "answer": "您指的是A店还是B店？"}, "您指的是A店还是B店？"),
    ({"decision": "answer", "answer": ""}, "请问您指的是哪个字？"),
])
def test_反问复核采用聚焦问句且复核不合格时保留原反问(monkeypatch, reply, expected):
    calls = _install_history_flow(monkeypatch, [CLARIFY], review_reply=reply)

    result = asyncio.run(pipeline.run("那家几点关门？", response_mode="summary", history=HISTORY))

    assert len(_scene_inputs(calls, "router_system")) == 1
    assert result["answer"] == expected


def test_无历史的反问不做复核(monkeypatch):
    no_history = {k: v for k, v in CLARIFY.items() if k != "context_dependency"}
    calls = _install_history_flow(monkeypatch, [no_history])

    asyncio.run(pipeline.run("丹麦明天穿什么？", response_mode="summary"))

    assert _scene_inputs(calls, "clarification_review_system") == []


# ---- 改上一版文字：Router 标 answer_form=revision，交给改写一步 ----

ROOM_HISTORY = [{"question": "我到枫桥旅店了，住506，帮我写句报平安的话。",
                 "answer": "我已经到枫桥旅店，住在506房间，别担心。"}]
REVISION = {**DIRECT, "answer": "我已抵达枫桥旅店，入住506，请放心。", "answer_form": "revision",
            "freshness": "not_applicable", "context_dependency": "follow_up"}


def test_改上一版文字由改写一步写成品(monkeypatch):
    # MT1020-059：Router 自己写的答案没删房号，必须换成改写一步的成品。
    calls = _install_history_flow(monkeypatch, [REVISION], revision_reply={"text": "我已经到枫桥旅店，别担心。"})

    result = asyncio.run(pipeline.run("房号别写，其他留着。", response_mode="summary", history=ROOM_HISTORY))

    assert result["answer"] == "我已经到枫桥旅店，别担心。"
    assert _scene_inputs(calls, "revision_system") == [
        {"history": ROOM_HISTORY, "question": "房号别写，其他留着。", "reply_language": "zh-CN"}]


@pytest.mark.parametrize("first_context", ["follow_up", True])
def test_改写忽略多余追问对象并按本轮原话作答(monkeypatch, first_context):
    original = "伝導・対流・放射の3種類を説明してください。"
    history = [{"question": original, "answer": "伝導：直接接触で熱移動。対", "interrupted": True}]
    question = "伝導と対流だけを2行でまとめて。放射は入れないで。"
    revision = {
        **REVISION,
        "history_answerable": True,
        "follow_up": {"resolved_question": original},
    }
    outputs = [{**revision, "context_dependency": first_context}, revision]
    answer = "1. 伝導：接触で熱が移動する。\n2. 対流：流体の動きで熱が移動する。"
    calls = _install_history_flow(monkeypatch, outputs, revision_reply={"text": answer, "language": "ja-JP"})

    result = asyncio.run(pipeline.run(question, response_mode="summary", out_language="ja-JP", history=history))

    assert len(_scene_inputs(calls, "router_system")) == (1 if first_context == "follow_up" else 2)
    assert _scene_inputs(calls, "revision_system") == [
        {"history": history, "question": question, "reply_language": "ja-JP"}
    ]
    assert result["answer"] == answer


@pytest.mark.parametrize("reply", ["不是JSON", {"text": ""}, {"text": "房号别写，其他留着。"}])
def test_改写结果不能用时退回router答案(monkeypatch, reply):
    _install_history_flow(monkeypatch, [REVISION], revision_reply=reply)

    result = asyncio.run(pipeline.run("房号别写，其他留着。", response_mode="summary", history=ROOM_HISTORY))

    assert result["answer"] == "我已抵达枫桥旅店，入住506，请放心。"


def test_改写成品是外语时按最终译文输出不再译回(monkeypatch):
    # MT1020-031：改写写出了英文客气版，不能再被“答案翻译与压缩”译成中文。
    english = "Could we please meet at the east gate at 4 p.m. on Wednesday?"
    calls = _install_history_flow(monkeypatch, [REVISION], revision_reply={"text": english, "language": "en-US"})

    result = asyncio.run(pipeline.run("只撤回刚才改地点那步。", response_mode="summary", history=ROOM_HISTORY))

    assert result["answer"] == english
    assert _scene_inputs(calls, "qa.translation") == []


def _fill_returns(monkeypatch, result):
    """让“设备定位复查”里的网页搜索填参直接返回指定结果，不调模型。"""
    async def fake_fill(capability, request, history_review=None):
        assert capability.name == "websearch"
        return result
    monkeypatch.setattr("aegis_pa.qa.capabilities.common.model_steps.fill_params", fake_fill)


def test_设备定位题原话或历史有地区时改走网页搜索(monkeypatch):
    # 2026-10-29：历史说“我在卡尔加里”，问“附近的铁匠铺”被 Router 判成设备定位；
    # 网页搜索填参能找到地区（返回 params）就改走网页搜索，不再给固定拒绝文案。
    _fill_returns(monkeypatch, ParamsResult("params", params=None))
    answered = []

    async def fake_answer(self, request, history_review=None):
        answered.append(request.allow_not_mine)
        return SimpleNamespace(to_dict=lambda: {"route": "websearch", "source": "perplexity"})
    monkeypatch.setattr(WebSearchCapability, "answer", fake_answer)
    called = _install_runtime(monkeypatch, [PRIVATE], knowledge_enabled=False)

    result = asyncio.run(pipeline.run("附近的铁匠铺", response_mode="summary"))

    assert len(called["router"]) == 1
    assert answered == [False]  # 转过来以后不允许再退回
    assert result["route"] == "websearch"
