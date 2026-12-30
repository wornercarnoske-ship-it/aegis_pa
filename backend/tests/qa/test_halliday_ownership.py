"""归属守卫：只在出现 Halliday 专有名词时把路由拉回产品链路。

正例取自 449 题中文回归判不通过的原题，反例取自外部品牌过捕测试，题号写在注释里。
守卫只提供下限，所以反例（不该覆盖的）比正例更重要——上一版就是反例没覆盖住，
把宝岛、JINS、蔡司的售后问题吸进了产品链路。
"""

from aegis_pa.qa.orchestrator import pipeline
from aegis_pa.qa.config import settings
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.capabilities.websearch.native import executor as ws_executor
from aegis_pa.qa.capabilities.knowledge_base import executor as kb_executor
from qa.model_fixtures import split_completion

import asyncio
import json
from types import SimpleNamespace

import pytest

from aegis_pa.qa.capabilities.halliday.product_knowledge import IDENTITY_CATEGORY

from aegis_pa.qa.orchestrator.ownership import ownership_override_reason
from qa.migration_validation import RouterDecision


def _websearch(question: str, search_time: dict | None = None) -> RouterDecision:
    return RouterDecision.model_validate(
        {
            "intent": "websearch",
            "freshness": "current",
            "data_dependency": "public",
            "route": "websearch",
            "search_query": question,
            "resolved_question": question,
            "required_entity_terms": [],
            "search_topics": ["general"],
            "search_time": search_time or {"type": "latest"},
            "require_sources": False,
        }
    )


def _direct_answer(_question: str) -> RouterDecision:
    return RouterDecision.model_validate(
        {
            "intent": "direct_answer",
            "freshness": "stable",
            "data_dependency": "none",
            "route": "model",
            "answer": "模型直答正文",
            "answer_language": "zh-CN",
            "answer_form": "direct",
        }
    )


@pytest.mark.parametrize(
    "question",
    [
        "Halliday 官方售后邮箱是什么？",  # 361：曾答成 info@hallidaysales.com
        "我在美国购买、后来搬到未列入 Halliday 支持范围的国家；当地法律保修两年。坏了以后怎么判断保修？",  # 375
        "What is Halliday's official support email?",
        "Hallidayの保証期間はどれくらいですか？",
    ],
)
def test_写明品牌的产品题拉回产品链路(question):
    assert ownership_override_reason(question, _websearch(question)) == "brand"


@pytest.mark.parametrize(
    "question",
    [
        "Reactive AI Agent 是做什么的？",  # 382
        "Meeting Flow 会后能生成待办清单吗？",
        "Cheatsheet 单篇最多能存多少字符？",
        "波导显示的位置在哪里？",
    ],
)
def test_产品专有名词拉回产品链路(question):
    assert ownership_override_reason(question, _direct_answer(question)) == "product_term"


@pytest.mark.parametrize(
    "question",
    [
        # 拒绝名单里的品牌
        "雷朋 Meta 眼镜的保修是几年？",
        "我的 Apple Vision Pro 镜片坏了，保修覆盖吗？",
        "我的 XREAL 眼镜鼻托歪了，怎么调整？",
        # 名单外的品牌——上一版就是这里全线失守
        "Even Realities G1 眼镜支持处方镜片吗？",
        "我的雷鸟 X3 眼镜镜腿松了，怎么调紧？",
        "Viture Pro 眼镜的保修期是多久？",
        "我的魅族 MYVU 眼镜怎么关机？电源键长按多久？",
        "Solos AirGo 眼镜的续航是多少小时？",
        "我在宝岛眼镜配的镜片有划痕，能保修吗？",
        "JINS 眼镜的退货政策是什么？我买了一周想退。",
        "我的蔡司镜片总是起雾，有什么办法？",
        "我在依视路配的渐进多焦点镜片不适应，能换吗？",
        "我的暴龙太阳镜镜腿断了，保修范围内吗？",
        "我的 AirPods 充不进电，还在保修期，怎么处理？",
        "我的 Anker 充电线坏了，保修吗？",
        "我在潘多拉买的戒指尺寸小了，可以换吗？",
    ],
)
def test_外部品牌一律不覆盖(question):
    assert ownership_override_reason(question, _direct_answer(question)) is None
    assert ownership_override_reason(question, _websearch(question)) is None


@pytest.mark.parametrize(
    "question",
    [
        # 通用物件词加本产品语境不单独成立，实测这样判定收益为负，归属交给提示词判断。
        "眼镜摔坏了属于免费保修吗？",  # 352
        "一个订单里的眼镜和配件分两天送到，退货期限怎么计算？",  # 368
        "我只能看到显示的上半部分，是不是要把鼻托捏近一点、把眼镜抬高？",  # 427
        "电源键按一下和长按有什么区别？",  # 408
        "我的处方上 CYL 是 0，但我填了 Axis 180，这样可以吗？",  # 345：上一版被覆盖后答得更差
        # 通用常识本来就不该覆盖
        "近视眼镜的原理是什么？",
        "渐进多焦点镜片和单光镜片有什么区别？",
        "开启双重身份验证的主要作用是什么？",  # 166：反向过捕
    ],
)
def test_通用物件词不再单独成立(question):
    assert ownership_override_reason(question, _direct_answer(question)) is None
    assert ownership_override_reason(question, _websearch(question)) is None


@pytest.mark.parametrize(
    "question",
    [
        "你是谁",
        "你是谁？",
        "您是哪位",
        "Who are you?",
        "What is your name?",
        "あなたは誰ですか",
        "¿Quién eres?",
        "¿Cómo te llamas?",
    ],
)
def test_无歧义身份短句提供精确下限(question):
    assert ownership_override_reason(question, _direct_answer(question)) == "assistant_identity"


@pytest.mark.parametrize(
    "question",
    [
        "你是不是大模型",
        "谁开发了你",
        "What model are you?",
        "Who created you?",
        "Are you GPT-4?",
        "自己紹介してください",
        "Preséntate",
    ],
)
def test_复杂身份问法交给语义Router而非硬匹配(question):
    assert ownership_override_reason(question, _direct_answer(question)) is None


@pytest.mark.parametrize(
    "question",
    [
        # 被询问对象不是助手：通用的"是谁/什么"不能把外部对象吸进来
        "马斯克是谁",
        "现任美国总统是谁",
        "这首歌的作者是谁",
        "Who is the CEO of Apple?",
        # 第二人称只是发问方式，问的是句中其他主题
        "你知道勾股定理吗",
        "你觉得我该不该换工作",
        "Do you know what photosynthesis is?",
        # 形近但问的不是身份
        "你是什么意思",
        "你是什么时候上线的",
        "What are you doing?",
        "帮我介绍一下杭州",
        "开启双重身份验证的主要作用是什么？",
        # 主语不是助手：模型/出身问法同样不能靠关键词吸走外部对象
        "他是不是真人",
        "这是不是大模型的输出",
        "谁开发了微信",
        "Who created Python?",
        "What language are you speaking?",
        "Are you sure?",
        "Are you a doctor?",
    ],
)
def test_身份档不吸走形近问题(question):
    """守卫只提供下限，反例比正例更重要：这一档一旦过捕就会拿产品资料答外部对象。"""
    assert ownership_override_reason(question, _direct_answer(question)) is None
    assert ownership_override_reason(question, _websearch(question)) is None


@pytest.mark.parametrize(
    "question",
    [
        "Halliday 和雷朋 Meta 哪个更适合开会？",
        "Halliday 眼镜和 Even Realities G1 比，显示效果怎么样？",
        "Halliday 跟 Viture Pro 的续航差别大吗？",
    ],
)
def test_跨品牌对比不覆盖(question):
    """拿产品资料给竞品下结论没有依据；名单外的牌子靠对比结构加外部专名挡住。"""
    assert ownership_override_reason(question, _websearch(question)) is None


@pytest.mark.parametrize(
    "question",
    ["Halliday 最近有什么新闻？", "Halliday 的融资情况怎么样？"],
)
def test_时效话题不覆盖(question):
    assert ownership_override_reason(question, _websearch(question)) is None


def test_带日期窗口的检索不覆盖():
    question = "Halliday 眼镜过去三天有什么消息？"
    decision = _websearch(question, {"type": "relative_days", "day_offset": -2, "day_count": 3})
    assert ownership_override_reason(question, decision) is None


def _with_dependency(decision: RouterDecision, dependency: str) -> RouterDecision:
    return decision.model_copy(update={"context_dependency": dependency})


def test_历史提到外部品牌时放弃覆盖():
    """历史用 API 真实的 {question, answer}；外部品牌只出现在回答里也要看到。"""
    question = "那副 Halliday 眼镜的保修是几年？"
    history = [{"question": "推荐一款智能眼镜", "answer": "可以看看 Ray-Ban Meta 智能眼镜。"}]
    decision = _with_dependency(_websearch(question), "follow_up")
    assert ownership_override_reason(question, decision, history) is None


def test_独立问题不看历史里的外部品牌():
    """standalone 表示这句不依赖历史，历史里的外部品牌不能影响归属判断。"""
    question = "那副 Halliday 眼镜的保修是几年？"
    history = [{"question": "推荐一款智能眼镜", "answer": "可以看看 Ray-Ban Meta 智能眼镜。"}]
    decision = _with_dependency(_websearch(question), "standalone")
    assert ownership_override_reason(question, decision, history) == "brand"


@pytest.mark.parametrize(
    "payload",
    [
        {
            "intent": "translation", "freshness": "not_applicable", "data_dependency": "none",
            "route": "model", "answer": "Let's call it a day.", "answer_language": "en-US",
            "target_language": "en-US", "answer_form": "target_text_only",
        },
        {
            "intent": "halliday_basic", "freshness": "stable", "data_dependency": "none",
            "route": "knowledge", "scope": "basic", "basic_topic": "navigation_unsupported",
        },
        {
            "intent": "unsupported_private_action", "freshness": "not_applicable",
            "data_dependency": "real_world_action", "route": "knowledge",
            "scope": "basic", "basic_topic": "unsupported_private_action",
        },
    ],
)
def test_专用意图不参与覆盖(payload):
    question = "把我的 Halliday 眼镜说明翻译一下"
    assert ownership_override_reason(question, RouterDecision.model_validate(payload)) is None


def _patch_gateway(monkeypatch, router_payload: dict, final_answer: str):
    scenes = []

    async def completion(**kwargs):
        scene = kwargs["extra_headers"]["X-Halliday-Scene"]
        scenes.append(scene)
        if scene == "router_system":
            content = json.dumps(router_payload)
        elif scene == "knowledge_topic_system":
            # 守卫拉回后照常先选类别；测试不依赖具体知识，用必有的身份类别。
            content = json.dumps({"knowledge_topics": [IDENTITY_CATEGORY], "knowledge_terms": ["售后 邮箱"]})
        else:
            content = final_answer
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(model_gateway, "acompletion", split_completion(completion))
    return scenes


def test_守卫覆盖后走产品链路且不做网页搜索(monkeypatch):
    """361 原题：Router 判 websearch，执行层必须落到产品问答。"""
    question = "Halliday 官方售后邮箱是什么？"
    answer = "Halliday 官方售后邮箱是 support@hallidayglobal.com。"
    scenes = _patch_gateway(
        monkeypatch,
        {
            "intent": "websearch", "freshness": "current", "data_dependency": "public",
            "route": "websearch", "search_query": "Halliday official support email",
            "resolved_question": question, "required_entity_terms": ["Halliday"],
            "search_topics": ["general"], "search_time": {"type": "latest"},
            "require_sources": False,
        },
        answer,
    )

    async def forbidden(*args, **kwargs):
        pytest.fail("归属守卫覆盖后不得再走网页搜索或知识库检索")

    monkeypatch.setattr(ws_executor, "web_search", forbidden)
    monkeypatch.setattr(kb_executor, "search_knowledge", forbidden)

    result = asyncio.run(pipeline.run(question, response_mode="raw"))

    assert result["route"] == "halliday_knowledge"
    assert result["data"]["answer"] == answer
    assert scenes == ["router_system", "knowledge_topic_system", "halliday_knowledge_summary_system"]


def test_覆盖写入独立链路日志(monkeypatch, caplog):
    """守卫改了路由就必须能在日志里对账，否则线上查不出为什么换了链路。"""
    caplog.set_level("INFO")
    question = "Reactive AI Agent 是做什么的？"
    _patch_gateway(
        monkeypatch,
        {
            "intent": "direct_answer", "freshness": "stable", "data_dependency": "none",
            "route": "model", "answer": "反应式智能体按感知-行动循环响应。",
            "answer_language": "zh-CN", "answer_form": "direct",
        },
        "资料未确认 Reactive Agent 的完整定义。",
    )

    result = asyncio.run(pipeline.run(question, response_mode="raw"))

    assert result["route"] == "halliday_knowledge"
    assert "归属守卫 → direct_answer → halliday_knowledge（product_term）" in caplog.text


def test_外部品牌不触发守卫日志(monkeypatch, caplog):
    """名单外品牌的售后题必须原样保留 Router 的 websearch 判断。"""
    caplog.set_level("INFO")
    question = "JINS 眼镜的退货政策是什么？"
    _patch_gateway(
        monkeypatch,
        {
            "intent": "direct_answer", "freshness": "stable", "data_dependency": "none",
            "route": "model", "answer": "各家零售商政策不同，请查 JINS 官网。",
            "answer_language": "zh-CN", "answer_form": "direct",
        },
        "各家零售商政策不同，请查 JINS 官网。",
    )

    result = asyncio.run(pipeline.run(question, response_mode="raw"))

    assert result["route"] == "model"
    assert "归属守卫" not in caplog.text
