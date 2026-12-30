from qa.model_fixtures import split_summary
"""产品资料与完整 Router 链路；模型为本地替身，自有知识不访问MySQL。"""

from aegis_pa.qa.orchestrator import pipeline
from aegis_pa.qa.config import settings
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.websearch.native import executor as ws_executor
from aegis_pa.qa.capabilities.knowledge_base import executor as kb_executor
from aegis_pa.qa.capabilities.common import translate as translator
from qa.model_fixtures import split_completion
import asyncio
import json
from types import SimpleNamespace

import pytest

from aegis_pa.qa.capabilities.halliday import executor as product
from aegis_pa.qa.capabilities.knowledge_base import store as knowledge
from aegis_pa.qa.capabilities.halliday.product_knowledge import (
    IDENTITY_CATEGORY, KNOWLEDGE, KnowledgeBase, load_categories,
)

from aegis_pa.qa.service.model_gateway import ModelContentError, ModelServiceError
from qa.migration_validation import validate_router_decision


DECISION = dict(intent="halliday_knowledge", freshness="stable", data_dependency="none", route="knowledge")
# 选类别那一步的模型输出。测试只验证链路机制，不依赖具体知识内容：类别用知识库约定必有的身份类别，
# 检索词在身份类里一章都不中时会整类交出，正好覆盖“类内无命中→整类”的分支。
TOPIC_REPLY = {"knowledge_topics": [IDENTITY_CATEGORY], "knowledge_terms": ["充电 Cheatsheet 滚动"]}
QUESTION = "眼镜充不进去电怎么办？Cheatsheet 能自动滚动吗？"
ANSWER = "请检查充电触点。Cheatsheet 支持自动滚动。"


@pytest.fixture(autouse=True)
def local_config(monkeypatch):
    monkeypatch.setattr(settings, "KB_ENABLED", True)


def setup_flow(monkeypatch, *, route_retry=False, answer=ANSWER, decision=None):
    calls = []
    decision = decision or DECISION
    async def completion(**kwargs):
        calls.append(kwargs)
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        n = sum(c["extra_headers"]["X-Halliday-Scene"] == scene for c in calls)
        if scene == "router_system":
            text = "bad JSON" if route_retry and n == 1 else json.dumps(decision, ensure_ascii=False)
        elif scene == "knowledge_topic_system":
            # 追问时选类步骤拿到历史，还要写出补全后的问题。
            followup = "reference_history" in json.loads(kwargs["messages"][1]["content"])
            text = json.dumps({**({"resolved_question": QUESTION} if followup else {}), **TOPIC_REPLY}, ensure_ascii=False)
        else:
            text = answer
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])
    async def forbidden(*args, **kwargs):
        pytest.fail("产品咨询不得额外选key、摘要或网页搜索")
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(completion))
    monkeypatch.setattr(kb_executor, "search_knowledge", forbidden)
    monkeypatch.setattr(ws_executor, "web_search", forbidden)
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    return calls


@pytest.mark.parametrize("query", [
    "导航到最近的地铁站",
    "帮我规划去机场的路线",
    "终电は何時ですか",
    "Can the glasses give me walking directions?",
])
def test_出行问题走产品链路且不查知识库(monkeypatch, query):
    """导航口径在产品知识 md 里，不再经由 basic 知识库查询——那条路径上条目一旦缺失，整类出行问题会退化成
    「内置知识暂时不可用」故障提示。setup_flow 的 forbidden 桩确保既不查库也不搜网。"""
    calls = setup_flow(monkeypatch, answer="Halliday G2 目前不支持导航。")

    result = asyncio.run(pipeline.run(query, response_mode="summary", out_language="zh-CN"))

    assert result["route"] == "halliday_knowledge"
    assert result["source"] == "halliday_knowledge"
    assert "不支持导航" in result["answer"]
    # Router → 选类别 → 产品回答；Router 提示词里没有类别表。
    assert calls[1]["messages"][0]["content"] == product.TOPIC_PROMPT
    assert calls[2]["messages"][0]["content"] == product.SYSTEM_PROMPT


def test_导航不再是basic边界主题():
    """3b：navigation_unsupported 从 basic 链路摘除，Router 不能再为它选 topic。"""
    from qa.migration_validation import _BOUNDARY_TOPICS

    assert "navigation_unsupported" not in knowledge.BASIC_TOPICS
    assert "navigation_unsupported" not in _BOUNDARY_TOPICS
    assert "product.g2.navigation" not in knowledge._BASIC_KEYS.values()


@pytest.mark.parametrize("language", ["zh-CN", "en-US", "ja-JP", "ko-KR", "fr-FR"])
@pytest.mark.parametrize("mode,expected", [("summary", 3), ("raw", 3)])
def test_complete_context_and_exact_model_calls(monkeypatch, language, mode, expected):
    answer = {
        "zh-CN": ANSWER,
        "en-US": "Check the charging contacts. Cheatsheet supports automatic scrolling.",
        "ja-JP": "充電接点を確認してください。Cheatsheetは自動スクロールに対応しています。",
        "ko-KR": "충전 접점을 확인하세요. Cheatsheet는 자동 스크롤을 지원합니다.",
        "fr-FR": "Vérifiez les contacts de charge. Cheatsheet permet le défilement automatique.",
    }[language]
    # 历史用 API 真实的 {question, answer}；Router 只判为 follow_up，补全由选类步骤完成。
    calls = setup_flow(monkeypatch, answer=answer, decision={
        **DECISION, "context_dependency": "follow_up",
    })
    history = [{"question": "Halliday 眼镜怎么充电？", "answer": "使用磁吸充电线。"}]
    result = asyncio.run(pipeline.run("那充不进去怎么办？", response_mode=mode, out_language=language, history=history))
    assert len(calls) == expected
    assert [call["extra_headers"]["X-Halliday-Scene"] for call in calls] == [
        "router_system", "knowledge_topic_system", "halliday_knowledge_summary_system",
    ]
    # 选类步骤拿到原话和带轮次号的历史，由它写出补全后的问题。
    topic_payload = json.loads(calls[1]["messages"][1]["content"])
    assert topic_payload == {"question": "那充不进去怎么办？", "reference_history": [{"turn": 1, **history[0]}]}
    assert calls[2]["messages"][0]["content"] == product.SYSTEM_PROMPT
    assert result["route"] == "halliday_knowledge"
    assert (result["answer"] if mode == "summary" else result["data"]["answer"]) == answer
    payload = json.loads(calls[2]["messages"][1]["content"])
    # 回答用补全后的问题，原话单独给出；follow_up 不带任何历史。
    assert payload["question"] == QUESTION
    assert payload["original_question"] == "那充不进去怎么办？"
    assert "recent_history" not in payload
    assert payload["out_language"] == language
    assert "knowledge" not in payload
    # 产品事实只通过本次检索出的 evidence 传入，系统提示词里不再带任何知识正文。
    assert payload["evidence"]
    assert all(set(item) == {"id", "title", "content"} for item in payload["evidence"])
    system = calls[2]["messages"][0]["content"]
    assert not any(s.content in system for s in KNOWLEDGE.sections.values())
    assert payload["max_chars"] == (150 if language[:2] in {"zh", "ja", "ko"} else 260)
    assert not result.get("degraded")


def test_retry_call_bound(monkeypatch):
    calls = setup_flow(monkeypatch, route_retry=True)
    result = asyncio.run(pipeline.run(QUESTION, response_mode="summary"))
    assert result["answer"] == ANSWER and len(calls) == 4


def test_long_complete_answer_is_not_truncated(monkeypatch):
    # 本用例检查开关关闭时“超长完整交付”；开关打开时的截短见 test_answer_truncate.py。
    monkeypatch.setattr(settings, "ANSWER_TRUNCATE_ENABLED", False)
    answer = "每一项都必须保留条件。" * 20 + "最后一项：Cheatsheet支持自动滚动。"
    calls = setup_flow(monkeypatch, answer=answer)
    result = asyncio.run(pipeline.run(QUESTION, response_mode="summary"))
    assert result["answer"] == answer and len(calls) == 3


@pytest.mark.parametrize("enabled", [True, False])
def test_product_uses_prompt_even_when_database_unavailable(monkeypatch, enabled):
    assert not hasattr(knowledge, "_pool")
    monkeypatch.setattr(knowledge.settings, "KB_ENABLED", enabled)
    calls = setup_flow(monkeypatch)
    result = asyncio.run(pipeline.run(QUESTION, response_mode="summary"))
    assert result["answer"] == ANSWER
    assert not result.get("degraded")
    assert "knowledge" not in json.loads(calls[2]["messages"][1]["content"])
    assert len(calls) == 3


def test_empty_product_answer_stops_after_three_calls(monkeypatch):
    calls = setup_flow(monkeypatch, answer="")
    result = asyncio.run(pipeline.run(QUESTION, response_mode="summary"))
    assert result["degraded_reason"] == "halliday_answer_invalid"
    # Router、选类别、产品回答各一次；产品回答为空后不再继续。
    assert result["answer"] and len(calls) == 3
    # answer 是调用方塞进来的固定提示，不是真答案：必须保留 degraded，
    # 否则下游会把"暂时无法处理"当正常回答发给用户。
    assert result["degraded"] is True


def test_contract_does_not_depend_on_kb_availability():
    for enabled in (True, False):
        assert not validate_router_decision(json.dumps(DECISION), "zh-CN").errors
        for extra in ({"answer": ANSWER}, {"basic_topic": "charging_failed"}):
            assert "field_set_conflict" in validate_router_decision(json.dumps({**DECISION, **extra}), "zh-CN").errors


def test_身份问题整类读取身份资料且不给补读目录(monkeypatch):
    """assistant_identity 不检索：身份类别全部章节直接作为 evidence，也不给 catalog。"""
    calls = setup_flow(monkeypatch, decision={
        "intent": "assistant_identity", "freshness": "stable",
        "data_dependency": "none", "route": "knowledge",
    })
    asyncio.run(pipeline.run("你是谁", response_mode="raw"))
    payload = _product_payload(calls)
    assert [item["id"] for item in payload["evidence"]] == [
        s.id for s in KNOWLEDGE.categories[IDENTITY_CATEGORY].sections
    ]
    assert "catalog" not in payload


def test_外部对象兜底独立成条且不改写未知功能那行():
    """“Spotify 怎么退订”落进本链路时答“不确定这个功能是否支持”，等于把它当成本产品功能。

    路由把主语纯外部的问题送进 halliday_knowledge 是另一个问题（见 router_system.md 的
    归属合同），生成侧不该跟着答错。1373 题回归里写明外部品牌又落在本链路的有 35 题，
    “Meta 的眼镜有摄像头吗”答成“Halliday 眼镜没有摄像头”、“华为的智能眼镜能导航吗”
    答成“Halliday G2 不支持导航”，都是拿本产品事实冒充别家答案。

    这条必须独立成行，不能把归属判断塞进“未知功能”那一行。试过写成“全部资料均无依据时，
    先分辨问点对象……”，定向子集里笼统兜底从 2 题涨到 12 题：腾讯会议能不能用、会议纪要
    能否导出飞书、镜腿能否调松紧、支不支持顺丰原本都是“先答已知部分再说未知”，插入判断
    步骤后整句被未知兜底吞掉——那行句尾的“不用整句未知兜底吞掉其他问点”正是防这件事的，
    改写它等于关掉它。所以下面连原句一起断言，锁住它不被再次改写。

    也试过把判据前置成“先看问点求的是谁的属性”并列举落在本产品范围的例子，反而更差：
    “Meta 的眼镜有摄像头吗”被答成“Meta 眼镜有摄像头”（凭空编造），“华为的智能眼镜能
    导航吗”触发了故障文案。判据越靠前、例子越多，模型越倾向把外部对象判回本产品。

    句尾的反向边界不能省：只写“外部对象就切割归属”时，“蔡司镜片能装到你们眼镜上吗”这类
    问本产品兼容范围的题会被一起回避掉。这条边界目前仍不够稳——“腾讯会议能用吗”在子集里
    还是被整句回避，是已知残留。
    """
    prompt = product.SYSTEM_PROMPT
    for rule in (
        "非Halliday对象",
        "说明该对象不属于Halliday",
        "请用户向该对象的官方渠道确认",
        # 三个措辞分别对应回归里三种实际错法：当成本产品功能、冒充别家答案、替别家下结论。
        "不用“这个功能”指代它",
        "不拿Halliday的事实当它的答案",
        "也不替它判断支持与否",
        # 反向边界：问本产品与该对象的关系或能否配合使用时不得回避。
        "或问本产品能否配合它使用时，按现有审核资料正常回答，不用本条回避",
    ):
        assert rule in prompt

    # 「未知功能」那行必须保持原样：合并过一次，被未知兜底吞掉的题翻了六倍。
    assert (
        "- 未知功能：全部资料均无依据时，说明“不确定这个功能是否支持，"
        "建议以Halliday官方信息为准”；有已知部分时先回答已知部分，"
        "不用整句未知兜底吞掉其他问点。"
    ) in prompt


def test_product_service_failure_propagates_without_retry(monkeypatch):
    calls = setup_flow(monkeypatch)
    original = model_gateway.acompletion
    async def fail(**kwargs):
        if kwargs["extra_headers"]["X-Halliday-Scene"] == "halliday_knowledge_summary_system":
            calls.append(kwargs)
            raise ModelServiceError(503, "service_busy", "503", "local simulated failure")
        return await original(**kwargs)
    monkeypatch.setattr(model_gateway, "acompletion", split_completion(fail))
    with pytest.raises(ModelServiceError):
        asyncio.run(pipeline.run(QUESTION, response_mode="summary"))
    assert len(calls) == 3


# ---- 多轮对话：产品问答实际收到的 payload ----
HISTORY = [
    {"question": "北京明天天气", "answer": "北京明天晴。"},
    {"question": "G2 续航多久？", "answer": "常规使用约12小时。"},
]


def _product_payload(calls):
    return json.loads(next(
        call for call in calls
        if call["extra_headers"]["X-Halliday-Scene"] == "halliday_knowledge_summary_system"
    )["messages"][1]["content"])


def test_产品独立问题用原话且不带历史(monkeypatch):
    calls = setup_flow(monkeypatch, decision={**DECISION, "context_dependency": "standalone"})
    asyncio.run(pipeline.run(QUESTION, response_mode="raw", history=HISTORY))
    payload = _product_payload(calls)
    assert payload["question"] == QUESTION
    assert set(payload) - {"catalog"} == {"question", "out_language", "evidence", "max_chars", "language_requirement"}
    # 最后一个字段用语言名再强调一次答案语言，不只给 zh-CN 这种代码。
    assert list(payload)[-1] == "language_requirement"
    assert "简体中文（Simplified Chinese）" in payload["language_requirement"]


def _setup_read_flow(monkeypatch, tmp_path, second_answer):
    """产品问答第一次只要求补读目录里的第一章，第二次返回 second_answer。

    用临时知识库：身份类两章，检索词只命中第一章，第二章留在补读目录里。
    """
    (tmp_path / f"{IDENTITY_CATEGORY}.md").write_text(
        f"---\ncategory: {IDENTITY_CATEGORY}\ndescription: 测试\n---\n\n"
        "## 充电说明 {#hit_section}\n充电 Cheatsheet 滚动相关说明。\n\n"
        "## 其他说明 {#other_section}\n与检索词无关的说明。\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(product, "KNOWLEDGE", KnowledgeBase(load_categories(tmp_path)))
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        if scene == "router_system":
            text = json.dumps(DECISION, ensure_ascii=False)
        elif scene == "knowledge_topic_system":
            # 追问时选类步骤拿到历史，还要写出补全后的问题。
            followup = "reference_history" in json.loads(kwargs["messages"][1]["content"])
            text = json.dumps({**({"resolved_question": QUESTION} if followup else {}), **TOPIC_REPLY}, ensure_ascii=False)
        elif scene == "halliday_knowledge_summary_system":
            payload = json.loads(kwargs["messages"][1]["content"])
            # 真实模型会把补读请求夹在半截答案中间，这里照这个样子返回。
            text = (
                f"半截答案。READ_SECTIONS: {payload['catalog'][0]['id']}, not_in_catalog\n\n另一半答案。"
                if "catalog" in payload else second_answer
            )
        else:
            text = json.loads(kwargs["messages"][1]["content"])["text"]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(completion))
    return calls


def test_证据不够时按目录补读一次再回答(monkeypatch, tmp_path):
    calls = _setup_read_flow(monkeypatch, tmp_path, ANSWER)
    result = asyncio.run(pipeline.run(QUESTION, response_mode="raw"))
    product_calls = [
        json.loads(c["messages"][1]["content"]) for c in calls
        if c["extra_headers"]["X-Halliday-Scene"] == "halliday_knowledge_summary_system"
    ]
    assert len(product_calls) == 2
    first, second = product_calls
    wanted = first["catalog"][0]["id"]
    # 第二次去掉目录、补上被点名的章节；目录外的 ID 不读。
    assert "catalog" not in second
    assert [e["id"] for e in second["evidence"]] == [e["id"] for e in first["evidence"]] + [wanted]
    assert result["data"]["answer"] == ANSWER
    assert set(result["data"]) == {"answer", "answer_lang", "knowledge_status"}


def test_补读后仍只要补读按产品问答失败处理(monkeypatch, tmp_path):
    _setup_read_flow(monkeypatch, tmp_path, "READ_SECTIONS: other_section")
    result = asyncio.run(pipeline.run(QUESTION, response_mode="summary"))
    assert result["degraded_reason"] == "halliday_answer_invalid"


@pytest.mark.parametrize("raw,ok", [
    (json.dumps({"knowledge_topics": [IDENTITY_CATEGORY], "knowledge_terms": [" 充电 时间 "]}), True),
    ("不是 JSON", False),
    (json.dumps({"knowledge_topics": ["not_a_category"], "knowledge_terms": ["充电"]}), False),
    (json.dumps({"knowledge_topics": [], "knowledge_terms": ["充电"]}), False),
    (json.dumps({"knowledge_topics": [IDENTITY_CATEGORY] * 2, "knowledge_terms": ["充电"]}), False),
    (json.dumps({"knowledge_topics": [IDENTITY_CATEGORY], "knowledge_terms": []}), False),
    (json.dumps({"knowledge_topics": [IDENTITY_CATEGORY], "knowledge_terms": ["  "]}), False),
    (json.dumps({"knowledge_topics": [IDENTITY_CATEGORY], "knowledge_terms": ["a", "b", "c", "d", "e", "f"]}), False),
    (json.dumps({"knowledge_topics": [IDENTITY_CATEGORY], "knowledge_terms": ["字" * 61]}), False),
    (json.dumps({"knowledge_topics": [IDENTITY_CATEGORY], "knowledge_terms": ["充电"], "answer": "x"}), False),
])
def test_选类别输出合同(raw, ok):
    parsed = product._parse_topics(raw)
    assert (parsed is not None) is ok
    if ok:
        assert parsed == ([IDENTITY_CATEGORY], ["充电 时间"], None)


def test_追问时选类别可写补全问题():
    base = {"knowledge_topics": [IDENTITY_CATEGORY], "knowledge_terms": ["充电"]}
    # 给了历史但没写 resolved_question：问题本身完整时模型会省略，按原问题处理，仍然合格。
    assert product._parse_topics(json.dumps(base), needs_resolved=True) == ([IDENTITY_CATEGORY], ["充电"], None)
    # 写了但是空字符串：不合格。
    assert product._parse_topics(json.dumps({"resolved_question": " ", **base}), needs_resolved=True) is None
    ok = product._parse_topics(json.dumps({"resolved_question": " G2 充电要多久？ ", **base}), needs_resolved=True)
    assert ok == ([IDENTITY_CATEGORY], ["充电"], "G2 充电要多久？")
    # 没给历史时多写 resolved_question 也不合格（字段集合不对）。
    assert product._parse_topics(json.dumps({"resolved_question": "x", **base})) is None


def test_选类别两次都不合格按产品问答失败(monkeypatch):
    calls = setup_flow(monkeypatch)
    monkeypatch.setitem(TOPIC_REPLY, "knowledge_topics", ["not_a_category"])
    result = asyncio.run(pipeline.run(QUESTION, response_mode="summary"))
    assert result["degraded_reason"] == "halliday_answer_invalid"
    scenes = [c["extra_headers"]["X-Halliday-Scene"] for c in calls]
    assert scenes == ["router_system", "knowledge_topic_system", "knowledge_topic_system"]
