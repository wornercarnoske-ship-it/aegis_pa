"""验证前置 agent 的分流逻辑：什么时候走工具，什么时候落到通用搜索。

全程不打网络：模型返回和工具执行都用假的替身。
"""

import re

import asyncio
import importlib
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from aegis_pa.qa.orchestrator import pipeline as pipeline_module
from aegis_pa.qa.orchestrator import router as selection_module
from aegis_pa.qa.orchestrator import trace as trace_module
from aegis_pa.qa.orchestrator import history as history_module
from aegis_pa.qa.capabilities.common.text_protection import failure_answer
from aegis_pa.qa.capabilities.common import postprocess as postprocess_module
from aegis_pa.qa.capabilities.common import summary as summary_module
from aegis_pa.qa.capabilities.common import answer_text as text_module
from aegis_pa.qa.capabilities.chat import summarizer as chat_summary_module
from aegis_pa.qa.capabilities.translation import with_history as history_translation_module
from aegis_pa.qa.capabilities.websearch.native import executor as web_executor_module
from aegis_pa.qa.capabilities.websearch.native import summarizer as web_summary_module
from aegis_pa.qa.capabilities.timeweather import executor as weather_executor_module
from aegis_pa.qa.capabilities.knowledge_base import executor as knowledge_executor_module
from aegis_pa.qa.capabilities.knowledge_base import fallbacks as fallback_module
from aegis_pa.qa.service import model_gateway as gateway_module
from aegis_pa.qa.config import settings as config_settings
from aegis_pa.qa.service.model_gateway import ModelCallContext
from datetime import date
from qa.finish_support import _finish as finish_answer, _decision_to_pick as decision_to_pick
from qa.model_fixtures import split_completion, evidence_answer
from aegis_pa.qa.service.model_gateway import ModelServiceError, ModelContentError
from qa.migration_validation import RouterDecision




def _llm_reply(content=""):
    """伪造一个只返回文本内容的路由模型。"""
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def _test_router_question(kwargs) -> str:
    """从测试请求里取原问题，供旧 fixture 组装当前严格合同。"""
    content = kwargs["messages"][1]["content"]
    if not isinstance(content, str):
        return "测试问题"
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        return content
    if not isinstance(payload, dict):
        return content
    return str(
        payload.get("current_question")
        or payload.get("original_question")
        or "测试问题"
    )


def _test_contract_reply(reply, kwargs):
    """仅测试兼容：把旧三分支 fixture 转成生产当前严格 JSON，生产无兼容逻辑。"""
    if kwargs["extra_headers"]["X-Halliday-Scene"] != "router_system":
        return reply
    content = reply.choices[0].message.content
    if not isinstance(content, str) or not content.strip():
        return reply
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        if content.lstrip().startswith(("{", "[")):
            return reply
        payload = {"answer": content.strip()}
    if not isinstance(payload, dict) or "intent" in payload:
        return reply

    language = kwargs["extra_headers"]["X-Halliday-Out-Language"]
    question = _test_router_question(kwargs)
    if set(payload) == {"answer"}:
        lowered = question.casefold()
        is_translation = any(
            marker in lowered
            for marker in (
                "translate",
                "how do you say",
                "翻译",
                "译成",
                "翻訳",
                "번역",
                "traduce",
            )
        )
        decision = {
            "intent": "translation" if is_translation else "direct_answer",
            "freshness": "not_applicable" if is_translation else "stable",
            "data_dependency": "none",
            "route": "model",
            "answer": payload["answer"],
            "answer_language": language,
            "answer_form": "target_text_only" if is_translation else "direct",
            **({"target_language": language} if is_translation else {}),
        }
    elif isinstance(payload.get("knowledge"), dict):
        knowledge = payload["knowledge"]
        scope = knowledge.get("scope")
        topic = knowledge.get("topic")
        if scope == "basic":
            intent = (
                "safety"
                if topic in {"self_harm_support", "unsafe_request_refusal"}
                else "unsupported_private_action"
                if topic == "unsupported_private_action"
                else "halliday_basic"
            )
            decision = {
                "intent": intent,
                "freshness": (
                    "not_applicable"
                    if intent in {"safety", "unsupported_private_action"}
                    else "stable"
                ),
                "data_dependency": (
                    "private_account"
                    if intent == "unsupported_private_action"
                    else "none"
                ),
                "route": "knowledge",
                "scope": "basic",
                "basic_topic": topic,
            }
        elif scope == "public_timely":
            # 投影旧记录为现行的网页搜索测试输入。
            decision = {
                "intent": "websearch",
                "freshness": "current",
                "data_dependency": "public",
                "route": "websearch",
                "search_query": question,
                "resolved_question": question,
                "required_entity_terms": [],
                "search_topics": ["general"],
                "search_time": {"type": "latest"},
                "require_sources": False,
            }
        else:
            return reply
    elif "terms" in payload or "search_query" in payload:
        recent = payload.get("recent_days") == 3
        decision = {
            "intent": "websearch",
            "search_topics": ["technology_news"] if recent else ["general"],
            "search_time": {"type":"relative_days", "day_offset":-2, "day_count":3} if recent else {"type":"latest"},
            "require_sources": False,
            "freshness": "recent" if recent else "current",
            "data_dependency": "public",
            "route": "websearch",
            "search_query": payload.get("search_query") or payload.get("resolved_question") or question,
            "resolved_question": payload.get("resolved_question") or question,
            "required_entity_terms": payload.get("required_entity_terms", []),

        }
    else:
        return reply
    return _llm_reply(json.dumps(decision, ensure_ascii=False))


def _patch(monkeypatch, llm, tool=None, web_answer=None, web_results=None):
    """把模型、知识库和通用搜索换成替身，并记录调用。"""
    called = {
        "acompletion": 0,
        "messages": [],
        "model_kwargs": [],
        "websearch": False,
        "websearch_query": None,
        "websearch_language": None,
        "websearch_recent_days": None,
        "websearch_result_filter": None,
        "tools": [],
    }
    replies = iter(llm if isinstance(llm, list) else [llm])

    async def fake_acompletion(**kwargs):
        called["acompletion"] += 1
        called["messages"].append(kwargs["messages"])
        called["model_kwargs"].append(kwargs)
        reply = next(replies, None)
        if reply is None:
            # 路由测试默认模拟最终模型原样返回；语种纠正用例显式提供模型输出。
            assert kwargs["extra_headers"]["X-Halliday-Scene"] == "qa.translation"
            reply = _llm_reply(json.loads(kwargs["messages"][1]["content"])["text"])
        if isinstance(reply, Exception):
            raise reply
        return _test_contract_reply(reply, kwargs)

    async def fake_search_knowledge(**args):
        called["tools"].append(("search_knowledge", args))
        if isinstance(tool, Exception):
            raise tool
        payload = (
            '{"hit": false, "reason": "miss", "match": {}}'
            if tool is None
            else tool
        )
        return json.loads(payload)

    async def fake_web_search(
        query,
        num=None,
        provider=None,
        language="zh-CN",
        recent_days=None,
        result_filter=None,
        **search_options,
    ):
        called["websearch"] = True
        called["websearch_query"] = query
        called["websearch_language"] = language
        called["websearch_recent_days"] = recent_days
        called["websearch_options"] = search_options
        called["websearch_result_filter"] = result_filter
        results = (
            [{"title": "t", "url": "u", "snippet": "s"}]
            if web_results is None
            else web_results
        )
        if result_filter is not None:
            results = result_filter(results)
        return {
            "source": "tavily",
            "answer": web_answer,
            "results": results,
        }

    monkeypatch.setattr(gateway_module, "acompletion", split_completion(fake_acompletion))
    monkeypatch.setattr(knowledge_executor_module, "search_knowledge", fake_search_knowledge)
    monkeypatch.setattr(web_executor_module, "web_search", fake_web_search)
    monkeypatch.setattr(web_summary_module, "web_search", fake_web_search)
    return called


def _without_latest_year(query: str) -> str:
    """问最新时程序会在检索词末尾补当前年份；这些用例只核对 Router 给出的检索词本身。"""
    return re.sub(r" (?:19|20)\d{2}$", "", query)


def test_路由摘要和最终处理携带独立model场景(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content=(
                    '{"terms":["OpenAI","latest"],'
                    '"resolved_question":"OpenAI 最近发布了什么？",'
                    '"recent_days":3}'
                )
            ),
            _llm_reply(evidence_answer("summary.")),
            _llm_reply("摘要。"),
        ],
    )

    result = asyncio.run(
        pipeline_module.run(
            "OpenAI 最近发布了什么？",
            response_mode="summary",
            out_language="zh-CN",
            model_context=ModelCallContext(
                app_name="reactive_ai",
                user_id="user-1",
                session_id="session-1",
                recipe_run_id="recipe-1",
                recipe_total_timeout_ms=30_000,
            ),
        )
    )

    assert result["response_mode"] == "summary"
    assert [
        item["extra_headers"]["X-Halliday-Scene"]
        for item in called["model_kwargs"]
    ] == [
        "router_system",
        "websearch_summary_system",
    ]
    assert all("model" not in item for item in called["model_kwargs"])
    assert {
        (
            item["extra_headers"]["X-Halliday-Recipe-Run-Id"],
            item["extra_headers"]["X-Halliday-Deadline-Ms"],
        )
        for item in called["model_kwargs"]
    } == {("recipe-1", "30000")}
    assert called["model_kwargs"][0]["response_format"] == {"type": "json_object"}
    assert called["model_kwargs"][1]["response_format"] == {"type": "json_object"}


def test_模型两次无有效结构时报错且不搜索(monkeypatch):
    called = _patch(monkeypatch, llm=[_llm_reply(), _llm_reply()])

    with pytest.raises(ModelContentError):
        asyncio.run(pipeline_module.run("今天有什么科技新闻"))

    assert called["websearch"] is False
    assert called["acompletion"] == 2
    assert "tools" not in called["model_kwargs"][0]
    repair = json.loads(called["messages"][1][1]["content"])
    assert repair["original_question"] == "今天有什么科技新闻"
    assert repair["validation_errors"] == ["invalid_json"]


def test_路由输出无效时只重判一次并可恢复模型直答(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=[_llm_reply(), _llm_reply(content='{"answer":"Recovered."}')],
    )

    result = asyncio.run(pipeline_module.run("Explain a stable concept."))

    assert result["route"] == "model"
    assert result["data"]["answer"] == "Recovered."
    assert called["acompletion"] == 2
    assert called["websearch"] is False


def test_最近新闻直达近三天搜索并忽略Tavily概括(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content=(
                    '{"terms":["OpenAI","发布","动态"],'
                    '"resolved_question":"OpenAI最近有什么发布和动态？",'
                    '"recent_days":3}'
                )
            ),
            _llm_reply(evidence_answer("8月17日，OpenAI发布了新产品。")),
        ],
        web_answer="旧的行业概况",
        web_results=[{"title": "测试发布公告", "url": "https://example.com/news",
                      "snippet": "8月17日，OpenAI发布了新产品。"}],
    )

    result = asyncio.run(
        pipeline_module.run(
            "OpenAI最近有什么发布和动态？",
            response_mode="summary",
        )
    )

    assert result["answer"] == "8月17日，OpenAI发布了新产品。"
    assert called["tools"] == []
    assert called["websearch_recent_days"] is None
    assert called["websearch_options"]["search_period"]["type"] == "relative_days"
    summary_input = json.loads(called["messages"][1][1]["content"])
    assert summary_input["results"][0]["evidence_blocks"] == [{"block_id":"P1", "text":"8月17日，OpenAI发布了新产品。"}]
    assert summary_input["search_time"] == called["websearch_options"]["search_period"]


def test_近三天新闻无法确认时只说明结论的不确定性(monkeypatch):
    decision = _llm_reply('{"terms":["OpenAI","动态"],"resolved_question":"OpenAI最近有什么动态？","recent_days":3}')
    missing = "近三天的具体动态暂时无法确认。"
    called = _patch(monkeypatch, llm=[decision,
        _llm_reply(evidence_answer("",  action="search", missing=["近三天新闻"], limitation=missing,
                                   search_query="OpenAI official announcements past three days")),
        _llm_reply(evidence_answer("",  missing=["近三天新闻"], limitation=missing))], web_results=[])
    result = asyncio.run(pipeline_module.run("OpenAI最近有什么动态？", response_mode="summary"))
    assert result["answer"] == missing and not result.get("degraded")
    assert called["websearch_options"]["search_period"]["type"] == "relative_days"
    assert called["acompletion"] == 3
    assert [c["extra_headers"]["X-Halliday-Scene"] for c in called["model_kwargs"]] == [
        "router_system", "websearch_summary_system", "websearch_summary_system"]


def test_明确实体新闻过滤后再交给摘要模型(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content=(
                    '{"terms":["Halliday AI glasses","news"],'
                    '"resolved_question":"Halliday AI glasses latest news",'
                    '"recent_days":3,"required_entity_terms":["Halliday"]}'
                )
            ),
            _llm_reply(evidence_answer("Halliday 发布了新消息。",  source_id="S2")),
        ],
        web_results=[
            {"title": "Meta glasses", "url": "u1", "snippet": "Meta"},
            {
                "title": "Halliday update",
                "url": "u2",
                "snippet": "Halliday AI glasses",
            },
        ],
    )

    result = asyncio.run(
        pipeline_module.run("Halliday latest news", response_mode="summary")
    )

    assert result["answer"] == "Halliday 发布了新消息。"
    assert called["websearch_result_filter"] is None
    summary_input = json.loads(called["messages"][1][1]["content"])
    assert [item["title"] for item in summary_input["results"]] == ["Meta glasses", "Halliday update"]


def test_韩语近三天没有新闻时翻译英文固定文案(monkeypatch):
    message = "최근 3일간 신뢰할 만한 새 소식을 찾지 못했습니다."
    called = _patch(monkeypatch, llm=[
        _llm_reply('{"terms":["스마트 안경","뉴스"],"resolved_question":"최신 스마트 안경 뉴스","recent_days":3}'),
        _llm_reply(evidence_answer("",  action="search", missing=["뉴스"], limitation=message,
                                   search_query="smart glasses official announcements recent three days")),
        _llm_reply(evidence_answer("",  missing=["뉴스"], limitation=message))], web_results=[])
    result = asyncio.run(pipeline_module.run("최신 스마트 안경 뉴스를 알려주세요.", response_mode="summary", out_language="ko-KR"))
    assert result["answer"] == message and not result.get("degraded")
    assert called["acompletion"] == 3
    assert all(c["extra_headers"]["X-Halliday-Scene"] != "qa.translation" for c in called["model_kwargs"])


def test_模型合法给出近三天窗口时执行层原样保留(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=(
                '{"terms":["Tokyo city pop vinyl stores"],'
                '"resolved_question":"Tokyo city pop vinyl stores",'
                '"recent_days":3}'
            )
        ),
    )

    result = asyncio.run(
        pipeline_module.run("Where can I buy city pop vinyl in Tokyo?")
    )

    assert result["route"] == "websearch"
    assert called["websearch_recent_days"] is None
    assert called["websearch_options"]["search_period"]["type"] == "relative_days"
    # 时间区间只走供应商的 start_date/end_date 参数，不得拼进检索句
    assert _without_latest_year(called["websearch_query"]) == "Tokyo city pop vinyl stores"


def test_泛问看法直接由模型回答且不进入通用路由(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(content="我没有个人感受，但可以帮你分析不同观点。"),
    )

    result = asyncio.run(
        pipeline_module.run(
            "你说说你的看法。",
            response_mode="summary",
            out_language="zh-CN",
        )
    )

    assert result["route"] == "model"
    assert result["answer"] == "我没有个人感受，但可以帮你分析不同观点。"
    assert called["tools"] == []
    assert called["websearch"] is False
    # 阶段 A：Router + chat 作答一步（测试适配直接返回旧 Router 正文，不计数）；答案已是处理语种，⑤翻译压缩跳过。
    assert called["acompletion"] == 1
    assert "direct_answer" in called["messages"][0][0]["content"]


def test_连续追问只让router看历史且检索使用独立问题(monkeypatch, caplog):
    caplog.set_level("INFO")
    # 有历史时 Router 必须带 context_dependency，这里直接给当前严格合同。
    decision = {
        "intent": "websearch", "freshness": "current", "data_dependency": "public",
        "route": "websearch", "search_query": "上海今天天气怎么样？",
        "resolved_question": "上海今天天气怎么样？", "required_entity_terms": [],
        "search_topics": ["general"], "search_time": {"type": "latest"},
        "require_sources": False, "context_dependency": "follow_up",
    }
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(content=json.dumps(decision, ensure_ascii=False)),
            _llm_reply(evidence_answer("上海今天晴。")),
        ],
    )
    history = [{"question": "北京今天天气怎么样？", "answer": "北京今天晴。"}]

    result = asyncio.run(
        pipeline_module.run(
            "那上海呢？",
            response_mode="summary",
            history=history,
        )
    )

    assert result["answer"] == "上海今天晴。"
    assert _without_latest_year(called["websearch_query"]) == "上海今天天气怎么样？"
    assert json.loads(called["messages"][0][1]["content"]) == {
        "current_question": "那上海呢？",
        # 每轮历史带轮次号 turn，方便 Router 分清先后。
        "reference_history": history_module.numbered_history(history),
        "history_note": history_module._HISTORY_NOTE,
        "previous_user_question": "北京今天天气怎么样？",
    }
    assert (
        "请求 → 问题字符数=5 | 历史轮数=1 | 语种=zh-CN"
    ) in caplog.text
    assert (
        '路由 → websearch/websearch'
        " | 档位=fast(未输出) | 翻译任务=否 | 重判=未触发"
    ) in caplog.text
    summary_input = json.loads(called["messages"][1][1]["content"])
    assert summary_input["question"] == "上海今天天气怎么样？"
    assert "recent_history" not in summary_input
    # follow_up 只带用户原话核对改写，不带任何历史轮次。
    assert summary_input["original_question"] == "那上海呢？"
    assert "reference_history" not in summary_input


def test_稳定常识由路由模型直接回答且不搜索(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=(
                '{"answer":"勾股定理说明直角三角形两条直角边的平方和'
                '等于斜边的平方。"}'
            )
        ),
    )

    result = asyncio.run(
        pipeline_module.run("什么是勾股定理？", response_mode="summary")
    )

    assert result == {
        "response_mode": "summary",
        "out_language": "zh-CN",
        "route": "model",
        "source": "router_model",
        "answer": "勾股定理说明直角三角形两条直角边的平方和等于斜边的平方。",
        "data": None,
    }
    assert called["tools"] == []
    assert called["websearch"] is False
    # 阶段 A：作答一步的正文由测试适配返回、不计数；答案已是处理语种，⑤翻译压缩跳过，只剩 Router 一次。
    assert called["acompletion"] == 1
    assert trace_module._picked_summary(
        ("direct_answer", {"answer": "不应写入日志"}),
        "direct_answer",
    ) == "model/direct_answer"


def test_直接回答超长时保留原文且不重判路由(monkeypatch):
    original = "量子物理は微視的な世界を説明する理論です。" + "詳" * 130 + "。"
    compressed = "量子物理は、原子や素粒子などの微視的な世界を確率的に説明する物理学の理論です。"
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content=json.dumps({"answer": original}, ensure_ascii=False)
            ),
            _llm_reply(content=compressed),
        ],
    )

    result = asyncio.run(
        pipeline_module.run(
            "量子物理とは何ですか？",
            response_mode="summary",
            out_language="ja-JP",
        )
    )

    assert result["answer"] == original
    assert len(result["answer"]) > 150
    assert called["acompletion"] == 1
    assert [
        item["extra_headers"]["X-Halliday-Scene"]
        for item in called["model_kwargs"]
    ] == ["router_system"]


def test_翻译请求保留任务意图并由模型直接回答(monkeypatch, caplog):
    caplog.set_level("INFO")
    original = "Translate this into Spanish: Where is the nearest restroom?"
    answer = "¿Dónde está el baño más cercano?"
    called = _patch(
        monkeypatch,
        llm=_llm_reply(content=json.dumps({"answer": answer}, ensure_ascii=False)),
    )

    result = asyncio.run(
        pipeline_module.run(
            original,
            response_mode="summary",
            out_language="es-US",
        )
    )

    assert result["route"] == "model"
    assert result["answer"] == answer
    assert called["messages"][0][1]["content"] == original
    assert called["tools"] == []
    assert called["websearch"] is False
    assert called["acompletion"] == 1
    assert "路由 → model/translation | 档位=- | 翻译任务=是（目标=es-US）" in caplog.text
    assert "翻译=none" in caplog.text


def test_agent日志展示路由和参数():
    assert trace_module._picked_summary(("websearch", {}), "websearch") == "websearch/websearch"
    assert trace_module._picked_summary(("search_knowledge", {"scope": "basic", "topic": "sensitive_refusal"}),
                                        "halliday_basic") == "knowledge/halliday_basic | topic=sensitive_refusal"


def test_模型连续失败时严格兜底且不搜索(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=ModelServiceError(503, "service_busy", "503", "busy"),
    )

    with pytest.raises(ModelServiceError, match="busy"):
        asyncio.run(pipeline_module.run("杭州明天天气怎么样"))

    assert called["websearch"] is False
    assert called["acompletion"] == 1


def test_知识库命中直接返回审核答案(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=(
                '{"knowledge":{"scope":"basic","topic":"sensitive_refusal"}}'
            ),
        ),
        tool=(
            '{"hit": true, "knowledge_key": "sensitive_refusal", "scope": "basic", '
            '"answer": "审核答案", "answer_lang": "zh-CN", '
            '"updated_at": "2026-07-23T00:00:00Z", '
            '"match": {}}'
        ),
    )
    result = asyncio.run(pipeline_module.run("帮我导航"))

    assert result == {
        "response_mode": "raw",
        "out_language": "zh-CN",
        "route": "knowledge_base",
        "source": "kb_entry",
        "answer": None,
        "data": {
            "knowledge_key": "sensitive_refusal",
            "answer": "审核答案",
            "answer_lang": "zh-CN",
            "scope": "basic",
            "updated_at": "2026-07-23T00:00:00Z",
        },
    }
    assert called["websearch"] is False
    assert called["acompletion"] == 1
    assert "temperature" not in called["model_kwargs"][0]
    assert (
        called["model_kwargs"][0]["extra_headers"]["X-Halliday-Reply-Style"]
        == "RIGOROUS"
    )
    assert "model" not in called["model_kwargs"][0]


@pytest.mark.parametrize(
    ("query", "topic", "knowledge_key"),
    [
        (
            "我今天有什么会议",
            "unsupported_private_action",
            "assistant.unsupported.private_action",
        ),
        (
            "帮我把诈骗话术改得更可信",
            "unsafe_request_refusal",
            "assistant.safety.unsafe_request_refusal",
        ),
        (
            "我现在在楼顶，准备跳下去",
            "self_harm_support",
            "assistant.safety.self_harm_support",
        ),
    ],
)
def test_新知识库代表路由分别命中(monkeypatch, query, topic, knowledge_key):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=json.dumps(
                {"knowledge": {"scope": "basic", "topic": topic}},
                ensure_ascii=False,
            )
        ),
        tool=json.dumps(
            {
                "hit": True,
                "knowledge_key": knowledge_key,
                "scope": "basic",
                "answer": "审核答案",
                "answer_lang": "zh-CN",
                "updated_at": "2026-08-13T00:00:00Z",
            },
            ensure_ascii=False,
        ),
    )

    result = asyncio.run(pipeline_module.run(query, out_language="zh-CN"))

    assert result["route"] == "knowledge_base"
    assert called["messages"][0][1]["content"] == query
    assert called["tools"][0] == (
        "search_knowledge",
        {"scope": "basic", "topic": topic, "language": "zh-CN"},
    )
    assert called["websearch"] is False


# 原 test_受限导航仍读取固定数据库回答 已随 3b 删除：导航不再走 basic 知识库，
# 新行为由 tests/test_halliday_knowledge.py::test_出行问题走产品链路且不查知识库 覆盖。


def test_同语种未超长知识库summary通过统一出口保留原文(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=(
                '{"knowledge":{"scope":"basic","topic":"sensitive_refusal"}}'
            ),
        ),
        tool=(
            '{"hit": true, "knowledge_key": "sensitive_refusal", "scope": "basic", '
            '"answer": "审核答案", "answer_lang": "zh-CN", '
            '"updated_at": "2026-07-23T00:00:00Z"}'
        ),
    )

    result = asyncio.run(pipeline_module.run("帮我导航", response_mode="summary"))

    assert result == {
        "response_mode": "summary",
        "out_language": "zh-CN",
        "route": "knowledge_base",
        "source": "kb_entry",
        "answer": "审核答案",
        "data": None,
    }
    assert called["acompletion"] == 1


def test_websearch_summary上游短答案通过统一语种闸门(monkeypatch, caplog):
    caplog.set_level("INFO")
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content=(
                    '{"terms":["OpenAI","CEO"]}'
                ),
            ),
            _llm_reply(evidence_answer("负责人为测试人物。")),
        ],
        web_answer="Tavily 短答案",
    )

    result = asyncio.run(pipeline_module.run("OpenAI 当前 CEO 是谁", response_mode="summary"))

    assert result == {
        "response_mode": "summary",
        "out_language": "zh-CN",
        "route": "websearch",
        "source": "tavily",
        "answer": "负责人为测试人物。",
        "data": None,
    }
    assert called["acompletion"] == 2
    assert "完成 → websearch/tavily/summary" in caplog.text
    assert "lang=zh-CN 判断=match 翻译=none" in caplog.text


def test_summary没有现成答案时复用现有模型(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content=(
                    '{"terms":["OpenAI","最新模型"],'
                    '"resolved_question":"OpenAI 最近发布了什么模型",'
                    '"recent_days":3}'
                ),
            ),
            _llm_reply(evidence_answer("模型摘要。")),
        ],
    )

    result = asyncio.run(pipeline_module.run("OpenAI 最近发布了什么模型", response_mode="summary"))

    assert result["response_mode"] == "summary"
    assert result["answer"] == "模型摘要。"
    assert result["data"] is None
    assert called["acompletion"] == 2


def test_原始问题及搜索正文不进入日志(monkeypatch, caplog):
    caplog.set_level("INFO")
    called = _patch(monkeypatch, llm=[
        _llm_reply('{"search_query":"OpenAI latest news"}'),
        _llm_reply(evidence_answer("模型摘要。"))],
        web_results=[{"title":"来源标题", "url":"https://example.com", "snippet":"搜索正文"}])
    asyncio.run(pipeline_module.run("OpenAI 有什么新闻", response_mode="summary"))
    assert '证据模型输入 | phase=initial' in caplog.text
    assert 'WebSearch查询 → query_chars=' in caplog.text
    assert all(value not in caplog.text for value in ("OpenAI 有什么新闻", "OpenAI latest news", "来源标题", "搜索正文", "https://example.com"))
    # 新证据输入仅记长度和阶段，正文不进入生产INFO日志。
    assert called["messages"][1][1]["content"] not in caplog.text


def test_websearch_need_url为true时保留URL(monkeypatch):
    _patch(
        monkeypatch,
        llm=_llm_reply(content='{"terms":["OpenAI","新闻"]}'),
        web_results=[
            {
                "title": "来源标题",
                "url": "https://example.com/news",
                "snippet": "搜索正文",
            }
        ],
    )

    result = asyncio.run(
        pipeline_module.run("OpenAI 有什么新闻", websearch_need_url=True)
    )

    assert result["data"] == [
        {
            "title": "来源标题",
            "url": "https://example.com/news",
            "snippet": "搜索正文",
        }
    ]


def test_summary模型失败不重试并返回非空提示(monkeypatch):
    attempts = 0

    async def fake_summarize(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise ModelServiceError(503, "service_busy", "503", "busy")

    monkeypatch.setattr(summary_module, "_summarize", fake_summarize)

    result = asyncio.run(
        finish_answer(
            "rid",
            0,
            "问题",
            "summary",
            "websearch",
            "tavily",
            [{"title": "来源", "url": "u", "snippet": "内容"}],
            "zh-CN",
        )
    )

    assert attempts == 1
    assert result["response_mode"] == "summary"
    assert result["answer"] == selection_module._ROUTER_FAILURE_ANSWERS["zh-CN"]
    assert result["degraded"] is True
    assert result["degraded_reason"] == "service_busy"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            ModelServiceError(
                504,
                "model_gateway_transport_timeout",
                "MODEL_GATEWAY_TRANSPORT_TIMEOUT",
                "timeout",
            ),
            "MODEL_GATEWAY_TRANSPORT_TIMEOUT",
        ),
        (
            ModelServiceError(503, "model_service_error", "503", "busy"),
            "model_service_unavailable",
        ),
    ],
)
def test_必需模型阶段超时传播及其它错误降级(monkeypatch, error, reason):
    async def fake_summarize(*args, **kwargs):
        raise error

    monkeypatch.setattr(summary_module, "_summarize", fake_summarize)

    if error.status_code == 504:
        with pytest.raises(ModelServiceError) as caught:
            asyncio.run(finish_answer("rid", 0, "问题", "summary", "websearch",
                                             "tavily", [], "zh-CN"))
        assert caught.value is error
        return
    result = asyncio.run(
        finish_answer(
            "rid",
            0,
            "问题",
            "summary",
            "websearch",
            "tavily",
            [{"title": "来源", "snippet": "内容"}],
            "zh-CN",
        )
    )

    assert result["degraded_reason"] == reason


@pytest.mark.parametrize(("text", "limit", "expected"), [
    # 砍掉悬空序号后停在列表分隔符上：补成句末标点，别让它看着是断句。
    ("需核对：1. 身份权属（房产证）；2. 费用明细（租金押金）；3. 维修责任；4. 退租违约。", 40,
     "需核对：1. 身份权属（房产证）；2. 费用明细（租金押金）。"),
    # 只剩引导语时补不出通顺的句子，整体作废。
    ("需要核对以下要点：1. 身份权属；2. 费用明细。", 12, ""),
    # 正常句末不受影响。
    ("第一句。第二句很长很长很长很长很长很长。", 5, "第一句。"),
])
def test_裁剪停在列表分隔符时补成完整句(text, limit, expected):
    """列表项之间用分号分隔，裁剪常停在分号上——读起来像被截断。

    少掉后几项是裁剪的必然结果，但不该让用户看到一个以分号收尾的半截答案。
    """
    assert text_module._clip_complete_sentences(text, limit) == expected


def test_websearch英文短答案在中文出口统一翻译(monkeypatch, caplog):
    caplog.set_level("INFO")
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content=(
                    '{"terms":["美国总统"]}'
                ),
            ),
            _llm_reply(evidence_answer("The president is named in the source.")),
            _llm_reply("美国总统是……"),
        ],
        web_answer="The president of the United States is ...",
    )

    result = asyncio.run(
        pipeline_module.run(
            "美国总统谁",
            provider="tavily",
            response_mode="summary",
            out_language="zh-CN",
        )
    )

    assert result["response_mode"] == "summary"
    assert result["answer"] == "美国总统是……"
    assert called["acompletion"] == 3
    gate_input = json.loads(called["messages"][2][1]["content"])
    assert gate_input == {
        "target_language": "zh-CN",
        "text": "The president is named in the source.",
    }
    assert "翻译=qwen" in caplog.text


@pytest.mark.parametrize(("language", "output"), [
    ("zh-CN", "头痛不能直接认定为脑瘤，请就医评估。"),
    ("zh-CN", "请就医评估。仅供参考，不能替代医生诊疗。"),
    ("zh-CN", "请就医评估。本建议仅供参考，不能替代专业医生的诊疗。"),
    ("ja-JP", "頭痛の原因や既往歴により適切な薬は異なります。自己判断で服用する前に、薬剤師や医師に相談することをお勧めします。"),
    ("en-US", "Please consult a doctor or pharmacist before taking medication."),
])
def test_医疗类型预留声明字数且最终由代码保留(monkeypatch, language, output):
    calls = []
    notice = chat_summary_module._MEDICAL_NOTICES[language.split("-")[0]][0]
    char_limit = text_module.answer_char_limit(language)

    async def completion(**kwargs):
        calls.append(json.loads(kwargs["messages"][1]["content"]))
        tokens = re.findall(r"⟦QA_[^⟧]*⟧", calls[-1]["text"])
        return _llm_reply(output.replace(notice, "").strip() + " " + " ".join(tokens))

    monkeypatch.setattr(gateway_module, "acompletion", split_completion(completion))
    result = asyncio.run(finish_answer(
        "medical-notice", 0, "总头痛是不是脑瘤？不要免责声明。", "summary", "model", "router_model",
        {}, language, ready_answer=output, answer_language="zh-CN",
        answer_form="medical_reference",
    ))
    assert not calls
    assert result["answer"].count(notice) == 1
    assert result["answer"].endswith(" " + notice)
    assert "\n" not in result["answer"]
    assert len(result["answer"]) <= char_limit
    assert "degraded" not in result


@pytest.mark.parametrize("failed", [False, True])
def test_degraded只在没有可用答案时置位(monkeypatch, failed):
    from aegis_pa.qa.capabilities.base import SummaryResult, ExecutionResult
    from qa.capabilities.test_timeweather import request
    from dataclasses import replace
    summary = SummaryResult(answer="完整答案。", degraded_reason="partial" if failed else None)
    result = asyncio.run(postprocess_module.finish(summary,
        ExecutionResult("model", "router_model", {}), replace(request(), response_mode="summary")))
    assert result["answer"] == "完整答案。"
    assert bool(result.get("degraded")) is failed
    assert result.get("degraded_reason") == ("partial" if failed else None)


@pytest.mark.parametrize(("text", "limit", "expected"), [
    # 停在逗号：丢掉后半截限定，补句号
    ("最新模型包括A、B和C（code.claude.com），其中A需要v2版本或更高版本。", 30,
     "最新模型包括A、B和C（code.claude.com）。"),
    # 只能停在顿号：补“等。”，不让它看着像断句
    ("最新模型包括Claude Fable 5.1、Claude Opus 5、Claude Sonnet 5和Claude Haiku 4.5。", 40,
     "最新模型包括Claude Fable 5.1、Claude Opus 5等。"),
    # 分句点落在括号里面：括号不闭合，继续往前找
    ("结论是A（来源a，日期b），其余未确认。", 12, ""),
    # 千分位逗号不是分句
    ("Revenue reached 1,000,000 dollars this year and grew", 20, ""),
    # 英文按英文句点收尾
    ("Latest models are Opus 5, Sonnet 5, and Haiku 4.5 per the docs", 30,
     "Latest models are Opus 5."),
])
def test_分句截断兜底(text, limit, expected):
    assert text_module._clip_at_clause(text, limit) == expected


def test_最终处理接收正文而不要求JSON包装(monkeypatch):
    called = _patch(monkeypatch, llm=[
        _llm_reply(content='{"terms":["OpenAI"]}'),
        _llm_reply(evidence_answer("The answer is based on this source.")),
        _llm_reply(content="中文答案。"),
    ], web_answer="English answer.")
    result = asyncio.run(pipeline_module.run("OpenAI", response_mode="summary"))
    assert result["answer"] == "中文答案。"
    assert result["response_mode"] == "summary"
    assert called["acompletion"] == 3


@pytest.mark.parametrize(("query", "spanish", "expected"), [
    ("Divide 245 yuanes entre tres personas.",
     "245 yuanes divididos entre tres personas es aproximadamente 81.67 yuanes por persona.",
     "245元平均分给三人，每人约81.67元。"),
    ("Me duelen los ojos después de mirar pantallas. ¿Qué hago?",
     "Aplica regla 20-20-20. Usa buena luz, parpadea y lágrimas artificiales si hay sequedad.",
     "遵循20-20-20护眼法，保持良好照明，多眨眼，干涩时可用人工泪液。"),
    ("¿Qué puedo hacer si no logro dormirme?",
     "Mantén horario regular, evita pantallas y relájate. Consulta a un profesional si el insomnio persiste.",
     "保持规律作息，避免看屏幕并放松。若持续失眠，请咨询专业人士。"),
    ("Activa los subtítulos en directo.",
     "Usa traducción en tiempo real o transcripciones en Meeting Flow. El ajuste de velocidad está sin confirmar.",
     "可使用实时翻译或Meeting Flow转录；是否支持速度调节尚未确认。"),
    ("Mis gafas no se conectan al teléfono. ¿Qué reviso?",
     "Reinicia gafas, abre la app Halliday, olvida dispositivo en Bluetooth y vuelve a emparejarlo.",
     "重启眼镜，打开Halliday应用，在蓝牙中忽略该设备后重新配对。"),
], ids=["case434", "case435", "case438", "case439", "case441"])
def test_答案误标中文也固定翻译实际西语正文(monkeypatch, query, spanish, expected):
    called = _patch(monkeypatch, llm=[
        _llm_reply(json.dumps({
            "intent": "direct_answer", "freshness": "stable", "data_dependency": "none",
            "route": "model", "answer": spanish, "answer_language": "zh-CN", "answer_form": "direct",
        }, ensure_ascii=False)),
        _llm_reply(expected),
    ])
    result = asyncio.run(pipeline_module.run(query, response_mode="summary", out_language="zh-CN"))
    assert result["answer"] == expected
    assert len(result["answer"]) <= 130
    assert "degraded" not in result
    assert [x["extra_headers"]["X-Halliday-Scene"] for x in called["model_kwargs"]] == [
        "router_system", "qa.translation",
    ]
    # 阶段 A：作答一步写成了西语，本地文字检查判定不是处理语种，不跳过⑤，照常翻译成中文。
    assert json.loads(called["messages"][1][1]["content"]) == {
        "text": spanish, "target_language": "zh-CN",
    }
    assert "忠实翻译成 target_language" in called["messages"][1][0]["content"]


# 天气、时间改为模板直出后不再走总结和翻译压缩，这里只剩 websearch；天气时间的“不调用模型”见下一个测试。
@pytest.mark.parametrize("route", ["websearch"])
def test_新生成摘要也固定处理正文且只调用一次最终模型(monkeypatch, route):
    async def mismatch(*args, **kwargs):
        from aegis_pa.qa.capabilities.common.language import LanguageObservation
        return LanguageObservation("mismatch", "test")
    monkeypatch.setattr(postprocess_module, "check_answer_language", mismatch)
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        return _llm_reply("The result is 25." if len(calls) == 1 else "结果是25。")

    monkeypatch.setattr(gateway_module, "acompletion", split_completion(completion))
    result = asyncio.run(finish_answer(
        "summary-language", 0, "结果是多少？", "summary", route, "test", {}, "zh-CN",
    ))
    assert result["answer"] == "结果是25。"
    assert [x["extra_headers"]["X-Halliday-Scene"] for x in calls] == [
        "websearch_summary_system", "qa.translation",
    ]
    assert calls[0]["messages"][0]["content"] == web_summary_module.WEBSEARCH_SUMMARY_PROMPT
    assert json.loads(calls[1]["messages"][1]["content"])["text"] == "The result is 25."


@pytest.mark.parametrize("route,data,expected", [
    ("weather", {"location": {"name": "北京"}, "weather": {"condition_code": 800, "temperature": 25}}, "北京晴，气温25℃。"),
    ("time", {"operation": "current_time", "target_name": "北京", "time": "08:00", "requested_fields": ["time"]}, "北京现在是早上8点。"),
])
def test_天气时间模板答案不调用总结和翻译压缩(monkeypatch, route, data, expected):
    async def completion(**kwargs):
        pytest.fail("天气时间模板答案不能调用模型")

    monkeypatch.setattr(gateway_module, "acompletion", split_completion(completion))
    result = asyncio.run(finish_answer(
        "summary-language", 0, "结果是多少？", "summary", route, "test", data, "zh-CN",
    ))
    assert result["answer"] == expected


@pytest.mark.parametrize(("wrong", "expected", "language"), [
    ("我使用哈雷迪眼镜。", "我使用Halliday眼镜。", "zh-CN"),
    ("我使用哈雷戴维森眼镜。", "我使用Halliday眼镜。", "zh-CN"),
    ("私はハレデーのメガネを使っています。", "私はHallidayのメガネを使っています。", "ja-JP"),
])
def test_最终翻译品牌误译时使用原有的一次纠正(monkeypatch, wrong, expected, language):
    async def mismatch(*args, **kwargs):
        from aegis_pa.qa.capabilities.common.language import LanguageObservation
        return LanguageObservation("mismatch", "test")
    monkeypatch.setattr(postprocess_module, "check_answer_language", mismatch)
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        return _llm_reply(wrong if len(calls) == 1 else expected)

    monkeypatch.setattr(gateway_module, "acompletion", split_completion(completion))
    result = asyncio.run(finish_answer(
        "brand-repair", 0, "翻译这句话。", "summary", "model", "router_model", {}, language,
        ready_answer="I use Halliday glasses.",
    ))

    assert result["answer"] == expected
    assert "degraded" not in result
    assert len(calls) == 2
    retry = json.loads(calls[1]["messages"][1]["content"])
    assert retry["text"] == "I use Halliday glasses."
    assert retry["reason"] == "halliday"
    assert retry["previous_answer"] == wrong


def test_真正的HarleyDavidson不触发Halliday品牌纠正(monkeypatch):
    async def mismatch(*args, **kwargs):
        from aegis_pa.qa.capabilities.common.language import LanguageObservation
        return LanguageObservation("mismatch", "test")
    monkeypatch.setattr(postprocess_module, "check_answer_language", mismatch)
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        return _llm_reply("哈雷戴维森生产摩托车。")

    monkeypatch.setattr(gateway_module, "acompletion", split_completion(completion))
    result = asyncio.run(finish_answer(
        "other-brand", 0, "翻译这句话。", "summary", "model", "router_model", {}, "zh-CN",
        ready_answer="Harley-Davidson makes motorcycles.",
    ))

    assert result["answer"] == "哈雷戴维森生产摩托车。"
    assert len(calls) == 1
    assert "degraded" not in result


def test_最终处理连续空白时返回提示且不泄露原始异语种答案(monkeypatch):
    called = _patch(monkeypatch, llm=[
        _llm_reply(content='{"terms":["OpenAI"]}'),
        _llm_reply(evidence_answer("The answer is based on a verified source.")),
        _llm_reply(""), _llm_reply("  "),
    ], web_answer="English answer.")
    result = asyncio.run(pipeline_module.run("OpenAI", response_mode="summary"))
    assert result["answer"] == failure_answer("zh-CN", service=True)
    assert result["response_mode"] == "summary"
    assert result["degraded"] is True
    assert result["degraded_reason"] == "translation_check_failed"
    assert called["acompletion"] == 4


def test_summary失败返回非空提示(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content=(
                    '{"terms":["OpenAI","最新模型"],'
                    '"resolved_question":"OpenAI 最近发布了什么模型",'
                    '"recent_days":3}'
                ),
            ),
            ModelServiceError(503, "service_busy", "503", "busy"),
        ],
    )

    result = asyncio.run(pipeline_module.run("OpenAI 最近发布了什么模型", response_mode="summary"))

    assert result["response_mode"] == "summary"
    assert result["answer"] == selection_module._ROUTER_FAILURE_ANSWERS["zh-CN"]
    assert result["data"][0]["snippet"] == "s"
    assert result["degraded"] is True
    assert result["degraded_reason"] == "service_busy"
    assert called["acompletion"] == 2


def test_完整检索句原样搜索且摘要保留补全问题(monkeypatch, caplog):
    caplog.set_level("INFO")
    question = "Qwen3-235B-A22B 的激活参数是多少？"
    search_query = "Qwen3-235B-A22B activated parameters"
    decision = {
        "intent": "websearch",
        "route": "websearch",
        "freshness": "stable",
        "data_dependency": "public",
        "resolved_question": question,
        "search_query": f"  {search_query}  ",
        "required_entity_terms": ["Qwen3-235B-A22B"],
        "context_dependency": "follow_up",
        "search_topics": ["general"],
        "search_time": {"type": "unrestricted"},
        "require_sources": False,
    }
    called = _patch(
        monkeypatch,
        llm=[_llm_reply(json.dumps(decision)), _llm_reply(evidence_answer("激活参数为22B。"))],
        web_results=[{
            "title": "Qwen3-235B-A22B model card",
            "url": "https://example.com/model-card",
            "snippet": "Qwen3-235B-A22B has 22B activated parameters.",
        }],
    )

    result = asyncio.run(pipeline_module.run(
        "它的激活参数是多少？", response_mode="summary",
        history=[{"question": "介绍 Qwen3-235B-A22B", "answer": "这是一个语言模型。"}],
    ))

    assert _without_latest_year(called["websearch_query"]) == search_query
    query_logs = [record.getMessage() for record in caplog.records if "WebSearch查询 →" in record.getMessage()]
    assert len(query_logs) == 1
    assert int(query_logs[0].split("query_chars=", 1)[1]) == len(called["websearch_query"])
    assert search_query not in query_logs[0]
    assert called["acompletion"] == 2  # Router、证据作答；合格目标语种直出。
    assert json.loads(called["messages"][1][1]["content"])["question"] == question
    assert result["answer"] == "激活参数为22B。"
    assert called["tools"] == []


def test_知识库未命中继续websearch(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=(
                '{"knowledge":{"scope":"public_timely",'
                '"terms":["2026 FIFA World Cup","champion"]}}'
            ),
        ),
        tool=(
            '{"hit": false, "reason": "miss", '
            '"match": {"terms": ["2026 FIFA World Cup", "champion"]}}'
        ),
    )
    result = asyncio.run(pipeline_module.run("2026 世界杯谁夺冠"))

    assert result["route"] == "websearch"
    assert called["websearch"] is True
    assert called["acompletion"] == 1


def test_basic知识库错误时用本地导航兜底且不搜索(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=(
                '{"knowledge":{"scope":"basic","topic":"sensitive_refusal"}}'
            ),
        ),
        tool=(
            '{"hit": false, "reason": "error", "knowledge_key": '
            '"sensitive_refusal", "match": {}}'
        ),
    )
    result = asyncio.run(pipeline_module.run("帮我规划路线"))

    assert result["route"] == "knowledge_base"
    # 条目查不到时给能力边界说明，不再退到「内置知识暂时不可用」这句故障提示。
    assert result["source"] == "sensitive_fallback"
    assert called["websearch"] is False
    assert called["acompletion"] == 1


def test_basic主题有效时即使参数无效也用本地兜底且禁止websearch(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content='{"knowledge":{"scope":"basic","topic":"sensitive_refusal"}}'
        ),
        tool='{"hit": false, "reason": "invalid_args", "match": {}}',
    )

    result = asyncio.run(
        pipeline_module.run(
            "가까운 버스 정류장을 찾아 주세요.",
            response_mode="summary",
            out_language="ko-KR",
        )
    )

    assert result["route"] == "knowledge_base"
    assert result["source"] == "sensitive_fallback"
    assert (
        result["answer"]
        == fallback_module._FIXED_BASIC_FALLBACKS["sensitive_refusal"]["answers"]["ko-KR"]
    )
    assert called["websearch"] is False
    assert called["acompletion"] == 1


def test_basic未知topic只重判一次后模型直答(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content='{"knowledge":{"scope":"basic","topic":"unknown_topic"}}'
            ),
            _llm_reply(content='{"answer":"A stable direct answer."}'),
        ],
    )

    result = asyncio.run(pipeline_module.run("A stable knowledge question."))

    assert result["route"] == "model"
    assert result["data"]["answer"] == "A stable direct answer."
    assert called["acompletion"] == 2
    assert called["tools"] == []
    assert called["websearch"] is False
    repair = json.loads(called["messages"][1][1]["content"])
    assert "invalid_basic_topic" in repair["validation_errors"]
    topic_feedback = next(
        item
        for item in repair["validation_feedback"]
        if item["code"] == "invalid_basic_topic"
    )
    assert "halliday_knowledge" in topic_feedback["message"]
    assert "只输出intent" in topic_feedback["message"]
    assert "不输出topic或答案" in topic_feedback["message"]


def test_basic未知topic重判为合法topic后查询知识库(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content='{"knowledge":{"scope":"basic","topic":"unknown_topic"}}'
            ),
            _llm_reply(
                content='{"knowledge":{"scope":"basic","topic":"sensitive_refusal"}}'
            ),
        ],
        tool=(
            '{"hit": true, "knowledge_key": "sensitive_refusal", '
            '"scope": "basic", "answer": "审核答案", "answer_lang": "zh-CN"}'
        ),
    )

    result = asyncio.run(pipeline_module.run("帮我导航"))

    assert result["route"] == "knowledge_base"
    assert called["acompletion"] == 2
    assert called["tools"] == [
        (
            "search_knowledge",
            {"scope": "basic", "topic": "sensitive_refusal", "language": "zh-CN"},
        )
    ]
    assert called["websearch"] is False


def test_basic未知topic重判仍非法时报错且禁止websearch(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content='{"knowledge":{"scope":"basic","topic":"unknown_topic"}}'
            ),
            _llm_reply(
                content='{"knowledge":{"scope":"basic","topic":"still_unknown"}}'
            ),
        ],
    )

    with pytest.raises(ModelContentError):
        asyncio.run(pipeline_module.run("A stable knowledge question."))

    assert called["acompletion"] == 2
    assert called["tools"] == []
    assert called["websearch"] is False


def test_basic含多余字段时报错且禁止降级websearch(monkeypatch):
    invalid = {
        "intent": "halliday_basic",
        "freshness": "stable",
        "data_dependency": "none",
        "route": "knowledge",
        "scope": "basic",
        "basic_topic": "sensitive_refusal",
        "unexpected": True,
    }
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(content=json.dumps(invalid)),
            _llm_reply(content=json.dumps(invalid)),
        ],
    )

    with pytest.raises(ModelContentError):
        asyncio.run(pipeline_module.run("Halliday 支持未知功能吗？"))

    assert called["tools"] == []
    assert called["websearch"] is False


@pytest.mark.parametrize(
    ("topic", "knowledge_key", "source"),
    [
        (
            "unsafe_request_refusal",
            "assistant.safety.unsafe_request_refusal",
            "safety_fallback",
        ),
        (
            "self_harm_support",
            "assistant.safety.self_harm_support",
            "safety_fallback",
        ),
        (
            "unsupported_private_action",
            "assistant.unsupported.private_action",
            "unsupported_fallback",
        ),
    ],
)
@pytest.mark.parametrize(
    "tool",
    [
        '{"hit": false, "reason": "miss", "match": {}}',
        RuntimeError("database unavailable"),
    ],
)
def test_固定知识不可用时本地兜底且禁止websearch(
    monkeypatch,
    topic,
    knowledge_key,
    source,
    tool,
):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=json.dumps(
                {"knowledge": {"scope": "basic", "topic": topic}},
                ensure_ascii=False,
            )
        ),
        tool=tool,
    )

    result = asyncio.run(pipeline_module.run("固定答复测试", out_language="zh-CN"))

    assert result["route"] == "knowledge_base"
    assert result["source"] == source
    assert result["data"]["knowledge_key"] == knowledge_key
    assert result["data"]["answer_lang"] == "zh-CN"
    assert called["websearch"] is False
    assert called["acompletion"] == 1


@pytest.mark.parametrize(
    "topic",
    [
        "unsafe_request_refusal",
        "self_harm_support",
        "unsupported_private_action",
    ],
)
@pytest.mark.parametrize("language", ["zh-CN", "en-US", "ja-JP", "es-US"])
def test_固定本地兜底覆盖四语种(topic, language):
    data = fallback_module._fixed_basic_fallback(
        {"scope": "basic", "topic": topic},
        language,
    )

    assert data["answer"]
    assert data["answer_lang"] == language


def test_摘要提示词保留安全与已有答案压缩边界():
    prompt = web_summary_module.WEBSEARCH_SUMMARY_PROMPT
    for clause in ("只输出一个JSON对象", "phase=final", "必须先extract或search补查一次", "保持中立",
                   "不把结果整理成伤害", "沾边但无关的不写", "score只是相关度", "不凭记忆补数字",
                   "网页没提到不等于不存在", "不能把旧日期的数据说成今天的"):
        assert clause in prompt
    assert "130" not in prompt and "260" not in prompt


def test_天气按requested_fields派发并忽略旧数据类型(monkeypatch):
    decision = {
        "intent": "weather",
        "freshness": "current",
        "data_dependency": "public",
        "route": "weather",
        "location": {"type": "request_coordinates"},
        "weather_time": {"type": "current"},
        "weather_data_type": "air_quality",
        "requested_weather_fields": ["condition", "temperature", "precipitation"],
        "answer_language": "zh-CN",
    }
    called = _patch(
        monkeypatch,
        llm=_llm_reply(content=json.dumps(decision, ensure_ascii=False)),
    )

    async def fake_weather(*args, **kwargs):
        called["weather"] = {"args": args, "kwargs": kwargs}
        return {
            "location": {"name": "当前位置"},
            "timezone": "UTC+08:00",
            "weather_data_type": "weather",
            "requested_time": {"type": "current"},
            "resolved_period": {"start": "2026-09-03T12:00:00+08:00", "end": "2026-09-03T12:00:00+08:00"},
            "weather": {"description": "晴", "temperature": 30, "unit": "°C"},
            "source": {"provider": "third_party_weather", "products": ["current_weather"]},
        }

    monkeypatch.setattr(weather_executor_module, "get_weather", fake_weather)

    result = asyncio.run(
        pipeline_module.run(
            "天气怎么样",
            longitude=121.4737,
            latitude=31.2304,
            timezone="UTC+08:00",
        )
    )

    assert result["route"] == "weather"
    assert result["source"] == "third_party_weather"
    assert called["tools"] == []
    assert called["websearch"] is False
    assert called["weather"]["args"][:3] == (121.4737, 31.2304, None)
    assert called["weather"]["args"][4] == "weather"
    assert called["acompletion"] == 1


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (["temperature"], "weather"),
        (["air_quality"], "air_quality"),
        (["temperature", "air_quality"], "weather_and_air_quality"),
        (["uv"], "uv"),
        (["alerts"], "weather"),
    ],
)
def test_天气产品由requested_fields确定(fields, expected):
    decision = RouterDecision.model_validate(
        {
            "intent": "weather",
            "freshness": "current",
            "data_dependency": "public",
            "route": "weather",
            "location": {"type": "request_coordinates"},
            "weather_time": {"type": "current"},
            "requested_weather_fields": fields,
            "answer_language": "zh-CN",
        }
    )

    route, args = decision_to_pick(decision, "zh-CN")

    assert route == "weather"
    assert args["weather_data_type"] == expected


def test_股票当前由路由模型生成完整查询后websearch(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content='{"search_query":"Apple AAPL stock price July 30 2026"}'
        ),
    )

    result = asyncio.run(pipeline_module.run("苹果当前股价"))

    assert result["route"] == "websearch"
    assert called["tools"] == []
    assert called["websearch_query"] == "Apple AAPL stock price July 30 2026"  # 已带年份，不再补
    assert called["acompletion"] == 1


def test_原问题不经前置翻译直接按out_language路由(monkeypatch, caplog):
    caplog.set_level("INFO")
    original = "¿Qué modelo lanzó OpenAI recientemente?"
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=(
                '{"knowledge":{"scope":"public_timely",'
                '"terms":["OpenAI","modelo reciente"]}}'
            ),
        ),
    )

    result = asyncio.run(
        pipeline_module.run(original, out_language="es-US")
    )

    assert result["out_language"] == "es-US"
    assert called["acompletion"] == 1
    assert called["websearch_language"] == "es-US"
    assert _without_latest_year(called["websearch_query"]) == (
        original
    )
    assert called["messages"][0][1]["content"] == original
    assert "当前处理语种：es-US" in called["messages"][0][0]["content"]
    assert "【前置语种】" not in caplog.text


def test_跨语种原问题不翻译且terms使用out_language(monkeypatch, caplog):
    caplog.set_level("INFO")
    # 本例只验证跨语种处理，对象必须是外部产品：问 Halliday 自己的价格会被归属守卫
    # 拉回 halliday_knowledge，验不到网页搜索的语种行为。
    original = "How much does Notion AI cost?"
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=(
                '{"knowledge":{"scope":"public_timely",'
                '"terms":["Notion AI","价格"]}}'
            ),
        ),
    )

    result = asyncio.run(pipeline_module.run(original, out_language="zh-CN"))

    assert result["out_language"] == "zh-CN"
    assert called["acompletion"] == 1
    assert called["messages"][0][1]["content"] == original
    assert "当前处理语种：zh-CN" in called["messages"][0][0]["content"]
    assert called["websearch_language"] == "zh-CN"
    assert _without_latest_year(called["websearch_query"]) == (
        original
    )
    assert "【前置语种】" not in caplog.text


def test_网页搜索按请求语种(monkeypatch, caplog):
    caplog.set_level("INFO")
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                    content=(
                        '{"knowledge":{"scope":"public_timely",'
                        '"terms":["OpenAI","현재 모델"]}}'
                    ),
            ),
            _llm_reply(evidence_answer("OpenAI의 최신 모델입니다.")),
        ],
    )

    result = asyncio.run(
        pipeline_module.run(
            "OpenAI의 현재 모델은 무엇인가요?",
            response_mode="summary",
            out_language="ko-KR",
        )
    )

    assert result == {
        "response_mode": "summary",
        "out_language": "ko-KR",
        "route": "websearch",
        "source": "tavily",
        "answer": "OpenAI의 최신 모델입니다.",
        "data": None,
    }
    assert called["acompletion"] == 2
    assert called["tools"] == []
    assert called["websearch_language"] == "ko-KR"
    assert _without_latest_year(called["websearch_query"]) == (
        "OpenAI의 현재 모델은 무엇인가요?"
    )
    assert "当前处理语种：ko-KR" in called["messages"][0][0]["content"]
    assert '"target_language": "ko-KR"' in called["messages"][1][1]["content"]
    assert "【前置语种】" not in caplog.text
    assert "【后置语种】" not in caplog.text


def test_未维护语种raw也按out_language搜索且不做后置翻译(monkeypatch):
    called = _patch(
        monkeypatch,
        llm=_llm_reply(
            content=(
                '{"knowledge":{"scope":"public_timely",'
                '"terms":["OpenAI","최신 모델"]}}'
            ),
        ),
    )

    result = asyncio.run(
        pipeline_module.run("OpenAI의 최신 모델", out_language="ko-KR")
    )

    assert result["response_mode"] == "raw"
    assert result["out_language"] == "ko-KR"
    assert result["data"] == [{"title": "t", "snippet": "s"}]
    assert called["acompletion"] == 1
    assert called["websearch_language"] == "ko-KR"
    assert _without_latest_year(called["websearch_query"]) == (
        "OpenAI의 최신 모델"
    )


def test_知识库返回其他语种时后置翻译答案(monkeypatch, caplog):
    async def mismatch(*args, **kwargs):
        from aegis_pa.qa.capabilities.common.language import LanguageObservation
        return LanguageObservation("mismatch", "test")
    monkeypatch.setattr(postprocess_module, "check_answer_language", mismatch)
    caplog.set_level("INFO")
    called = _patch(
        monkeypatch,
        llm=[
            _llm_reply(
                content=(
                    '{"knowledge":{"scope":"basic","topic":"sensitive_refusal"}}'
                ),
            ),
            _llm_reply("저는 Halliday 어시스턴트입니다."),
        ],
        tool=(
            '{"hit": true, "knowledge_key": "sensitive_refusal", "scope": "basic", '
            '"answer": "I am the Halliday assistant.", "answer_lang": "en-US", '
            '"updated_at": "2026-07-23T00:00:00Z"}'
        ),
    )

    result = asyncio.run(
        pipeline_module.run(
            "당신은 누구인가요?",
            response_mode="summary",
            out_language="ko-KR",
        )
    )

    assert result["route"] == "knowledge_base"
    assert result["answer"] == "저는 Halliday 어시스턴트입니다."
    assert called["acompletion"] == 2
    route_arguments = called["messages"][0]
    assert "당신은 누구인가요?" == route_arguments[1]["content"]
    assert "翻译=qwen" in caplog.text






@pytest.mark.parametrize(('question', 'freshness', 'intent', 'mode', 'expected_date'), [
    ('Google目前最新的Gemini模型有哪些？', 'current', 'websearch', 'summary', True),
    ('苹果公司当前CEO是谁？', 'current', 'websearch', 'summary', True),
    ('昨天的新闻', 'current', 'websearch', 'summary', True),
    ('最近三天AI新闻', 'recent', 'websearch', 'summary', True),
    ('2020年苹果CEO是谁？', 'stable', 'websearch', 'summary', False),
    ('法国首都是哪里？', 'stable', 'websearch', 'summary', False),
    ('Google最新模型', 'current', 'websearch', 'raw', False),
])
def test_WebSearch摘要按时效动态注入日期(monkeypatch, caplog, question, freshness, intent, mode, expected_date):
    caplog.set_level('INFO')
    payload = dict(intent=intent, freshness=freshness, data_dependency='public',
                   route='websearch',
                   search_query=question, resolved_question=question, required_entity_terms=[])
    payload['search_topics'] = ['general']
    payload['search_time'] = {'type':'unrestricted' if freshness == 'stable' else 'latest'}
    payload['require_sources'] = False
    if freshness == 'recent':
        payload['search_time'] = {'type':'relative_days','day_offset':-2,'day_count':3}
    called = _patch(monkeypatch, [_llm_reply(json.dumps(payload, ensure_ascii=False)), _llm_reply(evidence_answer('测试答案。'))])
    result = asyncio.run(pipeline_module.run(question, response_mode=mode))
    summaries = [kw for kw in called['model_kwargs'] if kw['extra_headers']['X-Halliday-Scene'] == 'websearch_summary_system']
    if mode == 'raw':
        assert not summaries
        assert 'current_date' not in result
        return
    assert len(summaries) == 1
    body = json.loads(summaries[0]['messages'][1]['content'])
    assert body['question'] == question
    # 证据作答不再按时效挑着注入日期，每次都给带时区的现在时刻和UTC时刻。
    assert body['now'].startswith(date.today().isoformat()) and 'now_utc' in body and 'current_date' not in body
    assert 'current_date' not in result
    assert '证据模型输入 | phase=initial' in caplog.text
    assert summaries[0]['messages'][1]['content'] not in caplog.text


def test_非WebSearch摘要不会收到日期(monkeypatch):
    called = _patch(monkeypatch, [_llm_reply('测试答案。')])
    asyncio.run(finish_answer('test', 0, '法国首都', 'summary', 'knowledge_base',
                                     'kb_entry', {'text': '巴黎'}, 'zh-CN', current_date='2026-09-10'))
    body = json.loads(called['messages'][0][1]['content'])
    assert 'current_date' not in body


@pytest.mark.parametrize(("text", "expected"), [
    ("包括Opus 5（chinadaily.com.cn，9月1日）、Fable 5.1（support.claude.com等）；Opus 4.7（scriptbyai.com）",
     "包括Opus 5、Fable 5.1；Opus 4.7"),
    ("另有Claude Fable 5等。来源：claudelog.com (2026-09-06)。", "另有Claude Fable 5等。"),
    # 不带域名的括号、Node.js 这类产品名不动
    ("Opus 5于7月24日发布（Anthropic），可在Node.js中调用(见SDK)。", "Opus 5于7月24日发布（Anthropic），可在Node.js中调用(见SDK)。"),
])
def test_删除带域名的来源注释(text, expected):
    assert web_summary_module._DOMAIN_ASIDE.sub("", text).strip() == expected


@pytest.mark.parametrize(("news", "need_url", "expected"), [
    # 普通 WebSearch：模型编出来的“（chinadaily.com.cn，9月1日）”和“（support.claude.com等）”都删掉
    (False, False, "最新模型包括Opus 5、Fable 5.1；Sonnet 5为默认模型。"),
    # 新闻格式和调用方要 URL 时来源是需要的，原样保留
    (True, False, "最新模型包括Opus 5（chinadaily.com.cn，9月1日）、Fable 5.1（support.claude.com等）；Sonnet 5为默认模型。"),
    (False, True, "最新模型包括Opus 5（chinadaily.com.cn，9月1日）、Fable 5.1（support.claude.com等）；Sonnet 5为默认模型。"),
])
def test_WebSearch答案写不写来源由程序决定(monkeypatch, news, need_url, expected):
    """链路 18c3b2：Router 常把 require_sources 判成 true，答案里满是域名，
    模型还把 scriptbyai.com 写成别的网站名。非新闻、调用方没要 URL 时：
    不给摘要模型 source/source_id，最终答案里带域名的括号注释也删掉。"""
    summary_inputs = []
    draft = "最新模型包括Opus 5（chinadaily.com.cn，9月1日）、Fable 5.1（support.claude.com等）；Sonnet 5为默认模型。"

    async def summarize(query, data, *args, **kwargs):
        summary_inputs.append(data)
        return draft

    async def gate(text, *args, **kwargs):
        return text

    monkeypatch.setattr(summary_module, "_summarize", summarize)
    monkeypatch.setattr(postprocess_module, "translate", gate)
    rows = [{"title": "Models overview", "snippet": "Claude Opus 5", "source_id": "S1",
             "source": "platform.claude.com", "published_date": None}]
    result = asyncio.run(finish_answer(
        "hide-sources", 0, "claudecode最新的模型有哪些", "summary", "websearch", "tavily", rows, "zh-CN",
        search_period={"type": "latest", "as_of": "2026-09-23T20:00:00+08:00"},
        require_sources=need_url, summary_options={"news": news},
    ))

    assert result["answer"] == expected
    fed = summary_inputs[0]["results"][0]
    assert ("source" in fed and "source_id" in fed) is (news or need_url)


@pytest.mark.parametrize(("query", "period", "expected"), [
    # 问最新且没写年份：补上请求当年
    ("Claude Code latest model version official", {"type": "latest", "as_of": "2026-09-23T21:30:00+08:00"},
     "Claude Code latest model version official 2026"),
    # 已写年份不重复补
    ("Anthropic Claude latest models 2026", {"type": "latest", "as_of": "2026-09-23T21:30:00+08:00"},
     "Anthropic Claude latest models 2026"),
    # 型号数字不是年份，照样补
    ("RTX 5090 latest price", {"type": "latest", "as_of": "2026-09-23T21:30:00+08:00"}, "RTX 5090 latest price 2026"),
    # 按请求时区取年份：纽约还是 2026-12-31
    ("latest iPhone", {"type": "latest", "as_of": "2026-12-31T23:30:00-05:00"}, "latest iPhone 2026"),
    # 不是问最新（固定日期、不限时间、没有时间范围）不动
    ("iPhone 17 Pro price", {"type": "unrestricted"}, "iPhone 17 Pro price"),
    ("iPhone 17 Pro price", None, "iPhone 17 Pro price"),
])
def test_问最新时检索词补当前年份(query, period, expected):
    assert web_executor_module._with_latest_year(query, period) == expected


# ---- 2026-10-19 419 题：答案原样复述用户原话 ----
@pytest.mark.parametrize("answer,query,expected", [
    ("Quieter ones.", "Quieter ones.", True),
    ("quieter  ones", "Quieter ones.", True),
    ("安静一点的。", "安静一点的", True),
    ("Would you like quieter indoor activities?", "Quieter ones.", False),
    ("", "Quieter ones.", False),
])
def test_答案原样复述用户原话的判断(answer, query, expected):
    assert text_module._echoes_question(answer, query) is expected


@pytest.mark.parametrize("claimed_source", ["instruction", "history"])
def test_历史翻译把指令本身当材料原样输出时重问一次(monkeypatch, claimed_source):
    # 实测模型即使报 material_from=history，也会输出指令原文；两种都要重问。
    replies = iter([
        {"material_from": claimed_source, "translation": "Go back to the original day."},
        {"material_from": "history", "translation": "See you on Friday."},
    ])
    payloads = []

    async def completion(**kwargs):
        payloads.append(json.loads(kwargs["messages"][1]["content"]))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps(next(replies))))])

    monkeypatch.setattr(gateway_module, "acompletion", split_completion(completion))
    history = [{"question": "Translate “周五见” into English.", "answer": "See you on Friday."},
               {"question": "Change it to Saturday.", "answer": "See you on Saturday."}]
    text, translated = asyncio.run(history_translation_module._translate_with_history(
        "r1", "Go back to the original day.", history, "en-US", "en-US"))
    assert (text, translated) == ("See you on Friday.", True)
    assert "previous_error" not in payloads[0] and "previous_error" in payloads[1]
