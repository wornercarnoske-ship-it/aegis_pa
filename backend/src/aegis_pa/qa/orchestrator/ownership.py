# orchestrator 模块；六步职责见同目录 README，原位置：service/router.py 的总调度。
"""Halliday 归属守卫：Router 判完之后、执行之前，按原问题纠正明显的归属漏判。

Router 提示词里"售后/保修政策走 websearch"这类主题规则会压过对象判断，把写明
Halliday 的产品问题送进 websearch 或 direct_answer。落到 websearch 时会召回同名
品牌（hallidaysales.com、hallidaybaillie.com）的资料并当成本产品答案。

守卫只在**问题里出现 Halliday 专有名词**时才改路由。早期版本还有一档"通用物件词
加本产品语境"（眼镜/镜片/戒指/充电线 + 我的/保修/坏了），实测证明那档不能留：
449 题回归里它修好 0 题、劣化 1 题（#345 处方题），外部品牌测试里它把宝岛、JINS、
蔡司、依视路、Anker、潘多拉的售后问题全部吸进了产品链路，其中"用 Halliday 的 14 天
退货政策回答 JINS"和最初要修的 bug 是同一类错误、方向相反。省略对象的产品题交回
提示词的归属合同判断，那条链路上实测是准的。

守卫只提供下限，不接管语义路由——判断有任何疑问一律放弃覆盖，保留 Router 原判。
"""

from __future__ import annotations

import re
from typing import Any

# 只纠正这三个意图，它们是归属漏判实际落到的地方。
# safety、halliday_basic、translation、clarification、weather、time 各有专用判断，
# 守卫不介入；unsupported_private_action 同时承担"替我执行操作"的正确拒答，
# 纳入会波及那部分已经答对的边界题，先留在守卫之外。
OVERRIDABLE_INTENTS = frozenset({"direct_answer", "websearch"})

# 带日期窗口的检索是时效查询；Halliday 的新闻、动态本来就该走外部查询。
_TIMELY_SEARCH_TIME = frozenset({"relative_days", "relative_hours", "date_range"})

# 写明品牌即可确定归属，与问题语种无关。
_BRAND = re.compile(r"halliday|哈利?迪|ハリデイ|할리데이", re.I)

# 只有本产品才这么叫的专有名词。通用硬件部件（鼻托、电源键、操作键、触控条）不在
# 这里：别家眼镜同样有这些部件，"我的 XREAL 眼镜鼻托歪了"会被误判成产品咨询。
_PRODUCT_TERM = re.compile(
    r"波导|waveguide|Meeting ?Flow|Cheatsheet|Stealth ?Mode"
    r"|Quick Research|Quick Summary|Audio Memo|Priority Access|Launch Pack"
    r"|Reactive AI Agent|Proactive Agent|Hey,? ?Halliday",
    re.I,
)

# 语义 Router 负责所有语言和复杂问法；这里只保留几条无歧义的精确下限，防止模型偶发
# 漂移。不能扩大成关键词/正则分类器，否则翻译、引用和外部对象很容易被误吸走。
_ASSISTANT_IDENTITY_FALLBACKS = frozenset(
    {
        "你是谁",
        "您是哪位",
        "who are you",
        "what is your name",
        "あなたは誰ですか",
        "quién eres",
        "cómo te llamas",
    }
)

# 出现其他品牌时放弃覆盖。名单挡不住没听过的牌子，所以它只是第一道；
# 真正通用的一道是下面的对比结构加外部专名。
_EXTERNAL_BRAND = re.compile(
    r"雷朋|Ray-?Ban|Meta\b|苹果|Apple\b|华为|Huawei|小米|Xiaomi|三星|Samsung"
    r"|Rokid|XREAL|Nreal|INMO|李未可|雷鸟|魅族|影目|Vision ?Pro|Google|谷歌"
    r"|OpenAI|ChatGPT|Claude|Gemini|微软|Microsoft|Bose|Oakley|蔡司|Zeiss"
    r"|依视路|Essilor|暴龙|宝岛|JINS|木九十|Warby ?Parker|Lenskart"
    r"|Even ?Realities|Viture|Solos|Brilliant ?Labs|Vuzix|Anker",
    re.I,
)

# 时效话题同样放弃覆盖，避免把"Halliday 最近有什么新闻"拉进产品问答。
_TIMELY_TOPIC = re.compile(
    r"新闻|资讯|动态|最新消息|发布会|融资|股价|财报|上市|销量"
    r"|news\b|funding|IPO\b|earnings",
    re.I,
)

# 跨品牌对比不是产品问答：拿产品资料给竞品下结论没有依据。
_COMPARISON = re.compile(
    r"和|与|跟|vs\.?|对比|相比|比起|比较|哪个|哪家|哪款|区别|差别|好还是", re.I
)

# Halliday 自己的英文词，判断"句中是否还有别家专名"时要排除掉。
_OWN_LATIN = frozenset(
    {
        "halliday", "meeting", "flow", "cheatsheet", "stealth", "mode", "quick",
        "research", "summary", "audio", "memo", "priority", "access", "launch",
        "pack", "reactive", "proactive", "agent", "basic", "starter", "pro",
        "max", "app", "ota", "ai", "hey", "credits", "dashboard", "wifi", "usb",
        "add", "sph", "cyl", "axis", "ip", "eu", "efta", "dpo", "id",
    }
)
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]{1,}")


def _has_foreign_name(text: str) -> bool:
    """句中是否出现了 Halliday 词表之外的英文专名（认不认识这个牌子都算）。"""
    return any(word.lower() not in _OWN_LATIN for word in _LATIN_WORD.findall(text))


def _subject_text(query: str, decision: Any) -> str:
    """只看用户真正问的内容：原问题加 Router 复原的完整问题。

    不看 search_query：那是模型改写的检索句，可能补进原问题没有的实体。
    """
    resolved = getattr(decision, "resolved_question", None)
    parts = [query or ""]
    if isinstance(resolved, str):
        parts.append(resolved)
    return " ".join(parts)


def _context_text(
    subject: str,
    history: list[dict[str, str]] | None,
    decision: Any,
) -> str:
    """外部品牌只用来放弃覆盖，所以追问时连历史一起看；范围放宽只会更保守。

    API 传来的每轮历史是 {question, answer}，两边都拼进来。
    Router 判为 standalone（或没输出依赖档位）时这句话不依赖历史，
    历史里的外部品牌不能影响它的归属判断，所以不看历史。
    """
    if getattr(decision, "context_dependency", None) in (None, "standalone"):
        return subject
    turns = [
        " ".join(str(turn.get(key) or "") for key in ("question", "answer"))
        for turn in (history or [])[-3:]
        if isinstance(turn, dict)
    ]
    return " ".join([subject, *turns])


# 找出本该查 Halliday 产品资料，却被分去普通回答或网页查询的问题。
def ownership_override_reason(
    query: str,
    decision: Any,
    history: list[dict[str, str]] | None = None,
) -> str | None:
    """需要拉回 halliday_knowledge 时返回覆盖原因，否则返回 None。"""
    if decision is None or getattr(decision, "intent", None) not in OVERRIDABLE_INTENTS:
        return None

    # Recalling a fact already supplied about our product is a history operation.
    if (history and decision.intent == "direct_answer"
            and getattr(decision, "history_answerable", False)
            and getattr(decision, "context_dependency", None) == "follow_up"
            and any(turn.get("answer") and not turn.get("interrupted") for turn in history)):
        return None
    subject = _subject_text(query, decision)
    if not subject.strip():
        return None
    # 只看当前原问的精确短句；历史补全和复杂表达交给 Router 的 assistant_identity。
    if query.strip().casefold().strip(" ?!？。！¿¡") in _ASSISTANT_IDENTITY_FALLBACKS:
        return "assistant_identity"
    if _TIMELY_TOPIC.search(subject):
        return None
    search_time = getattr(decision, "search_time", None)
    if getattr(search_time, "type", None) in _TIMELY_SEARCH_TIME:
        return None

    context = _context_text(subject, history, decision)
    if _EXTERNAL_BRAND.search(context):
        return None
    # "Halliday 和 Even Realities G1 比显示效果"：名单里没有的牌子靠结构挡。
    if _COMPARISON.search(subject) and _has_foreign_name(subject):
        return None

    if _BRAND.search(subject):
        return "brand"
    if _PRODUCT_TERM.search(subject):
        return "product_term"
    return None


# A price-only follow-up cannot be about our glasses if the wearer just
# identified a different device. Only copy a literal public product identifier.
_PRICE_FOLLOWUP = re.compile(
    r"(?:那|它|这个|这款)?(?:多少钱|售价多少|价格多少|价格呢|卖多少钱)|"
    r"how much (?:is (?:it|that)|does it cost)|what(?:'s| is) the price",
    re.I,
)
_EXTERNAL_DEVICE = re.compile(
    r"(?<![A-Za-z0-9])(?:iPhone|iPad|MacBook|AirPods|(?:Google )?Pixel|"
    r"(?:Samsung )?Galaxy|XREAL|Rokid|OnePlus)"
    r"(?: (?:Air|Pro|Max|Mini|Ultra))? *(?:[A-Z]?\d{1,3})"
    r"(?: (?:Pro Max|Pro|Plus|Max|Mini|Ultra))?(?![a-z0-9])",
    re.I,
)


def external_price_subject(query, history):
    from aegis_pa.intent import is_public_question

    if not history or not _PRICE_FOLLOWUP.fullmatch(query.strip(" ?!？。！")):
        return None
    previous = history[-1]
    text = previous.get("question") or ""
    if (
        not is_public_question(text)
        or _BRAND.search(text)
        or _PRODUCT_TERM.search(text)
        or _COMPARISON.search(text)
        or re.search(r'翻译|转述|推荐|对比|比较|还是|[、"“”]|\b(?:vs|or|and|translate)\b', text, re.I)
        or re.search(r"[¥￥$€£]|\d+\s*(?:元|美元|USD)", previous.get("answer") or "", re.I)
    ):
        return None
    products = _EXTERNAL_DEVICE.findall(text)
    if products:
        return products[0] if len(products)==1 else None
    # A brand-only reference can still have an unambiguous public subject.
    # Accept one contiguous brand phrase only, and never borrow words from an answer.
    matches = list(_EXTERNAL_BRAND.finditer(text))
    if matches and all(not text[a.end():b.start()].strip() for a,b in zip(matches,matches[1:])):
        return text[matches[0].start():matches[-1].end()]
    return None
