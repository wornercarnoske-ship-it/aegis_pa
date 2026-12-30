# halliday 模块；六步职责见同目录 README，原位置：capabilities/knowledge 的产品问答。
"""Halliday 自有知识问答：先选知识类别和检索词，再取出审核资料章节，让模型据此回答，不访问产品数据库。"""

import json
import re

from aegis_pa.qa.capabilities.halliday.product_knowledge import IDENTITY_CATEGORY, KNOWLEDGE, Section
from pathlib import Path
from aegis_pa.qa.capabilities.common.answer_text import answer_char_limit
from aegis_pa.qa.capabilities.common.language import answer_language_reminder
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelCallContext, ModelContentError, completion_kwargs
from aegis_pa.qa.capabilities.common.model_steps import answer_text

SYSTEM_PROMPT = load_prompt(Path(__file__).parent / "prompts/answer.md")
# 选类别这一步的提示词；类别表启动时从同目录的 knowledge/*.md 生成，换知识库只改 md。
# 类别表不放进 Router：放进去时，改一句类别说明就会改变“是不是本产品”的判断
# （2026-10-16 实测：雷朋 Meta 的价格追问被判成 Halliday 价格）。
TOPIC_PROMPT = load_prompt(Path(__file__).parent / "prompts/topic.md").replace(
    "{{KNOWLEDGE_CATEGORIES}}", KNOWLEDGE.category_prompt()
)
# 产品 Agent 证据不够时只输出这一行，要求补读目录里的章节，例如 "READ_SECTIONS: fit_slipping, lens_fitting"。
_READ_REQUEST = re.compile(r"READ_SECTIONS:\s*([a-z0-9_]+(?:\s*,\s*[a-z0-9_]+)*)")
# 一次最多补读的章节数，和提示词里的“最多3个”一致。
_MAX_READ = 3
# 选类别输出不合格时最多问几次；仍不合格按产品问答失败处理。
_TOPIC_ATTEMPTS = 2


def _evidence(sections: list[Section]) -> list[dict]:
    return [{"id": s.id, "title": s.title, "content": s.content} for s in sections]


# 检查模型选择的知识类别和检索词，拒绝不存在的类别和不完整的内容。
# 选类别时模型判断“不是 Halliday 产品问题”的结果标记
NOT_MINE = "not_mine"


def _parse_topics(raw: str | None, needs_resolved: bool = False) -> tuple[list[str], list[str], str | None] | None:
    """检查选类别的输出：类别 1～3 个、不重复、都是知识目录里真有的；检索词 1～5 组、非空、≤60 字。

    检索词一个问点一组；实测一句问 4 件事（Cheatsheet 滚动、字号、单篇、文件数）就给 4 组。
    needs_resolved=True（追问，给了历史）时可以带 resolved_question：用历史补全后的完整问题，写了就必须非空、≤400 字。
    例：历史在聊 G2 续航，本轮“那充到80%要多久” → resolved_question="Halliday G2 充到80%电量需要多久"。
    不写也合格，按原问题处理：问题本身完整时（如“Halliday AI 可以做实时翻译吗？”）模型常省略这个字段，
    2026-10-22 全链路测试里这样被判不合格的有 25 条产品请求，全部降级成“服务暂时不可用”。

    不合格返回 None；返回 (类别, 检索词, 补全问题)，没有补全问题时为 None。
    """
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except json.JSONDecodeError:
        return None
    # 问的是 Halliday 以外的公开地点或商家（如“MoMA 明天几点开门”），转交网页搜索
    if data == {"not_mine": True}:
        return NOT_MINE
    required = {"knowledge_topics", "knowledge_terms"}
    allowed = required | ({"resolved_question"} if needs_resolved else set())
    if not isinstance(data, dict) or not required <= set(data) <= allowed:
        return None
    resolved = data.get("resolved_question")
    if resolved is not None and (not isinstance(resolved, str) or not resolved.strip() or len(resolved) > 400):
        return None
    topics, terms = data["knowledge_topics"], data["knowledge_terms"]
    if (
        not isinstance(topics, list)
        or not 1 <= len(topics) <= 3
        or len(set(topics)) != len(topics)
        or not all(isinstance(t, str) and t in KNOWLEDGE.categories for t in topics)
    ):
        return None
    if (
        not isinstance(terms, list)
        or not 1 <= len(terms) <= 5
        or not all(isinstance(t, str) and t.strip() and len(t) <= 60 for t in terms)
    ):
        return None
    return topics, [t.strip() for t in terms], resolved.strip() if resolved is not None else None


# 让模型选择要查的产品知识类别和中文检索词，追问时顺便用历史补全问题；结果不合格时再问一次。
async def _select_topics(
    query: str,
    history: list[dict[str, str]] | None,
    language: str,
    model_context: ModelCallContext | None,
    allow_not_mine: bool = True,
) -> tuple[list[str], list[str], str | None] | str:
    """问模型：这题去哪几个类别找、用什么中文检索词找；给了历史时再写出补全后的完整问题。
    模型判断不是 Halliday 产品问题时返回 NOT_MINE（allow_not_mine=False 时不接受这个结果）。"""
    payload = {
        "question": query,
        # 最近 5 轮，从旧到新编号 turn=1..n，和 Router 看到的同一份。
        **({"reference_history": [{"turn": i, **item} for i, item in enumerate(history[-5:], start=1)]}
           if history else {}),
    }
    for _ in range(_TOPIC_ATTEMPTS):
        kwargs = completion_kwargs(
            [
                {"role": "system", "content": TOPIC_PROMPT},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            scene="knowledge_topic_system",
            out_language=language,
            context=model_context,
        )
        kwargs["extra_headers"]["X-Halliday-Reply-Style"] = "RIGOROUS"
        kwargs["response_format"] = {"type": "json_object"}
        response = await model_gateway.acompletion(**kwargs)
        parsed = _parse_topics(response.choices[0].message.content, needs_resolved=bool(history))
        if parsed == NOT_MINE and not allow_not_mine:
            continue  # 已经从网页搜索转交过来，不能再转回去：重选一次类别
        if parsed:
            return parsed
    raise ModelContentError("产品知识选类别输出不符合合同")


# 把已找到的产品资料交给模型，要求它只根据这些资料回答。
async def _ask(payload: dict, language: str, model_context: ModelCallContext | None) -> str:
    kwargs = completion_kwargs(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            # 产品资料是中文的，模型容易顺手用中文答；输入最后一个字段用语言名再强调一次答案语言。
            {"role": "user", "content": json.dumps({
                **payload, "max_chars": answer_char_limit(language),
                "language_requirement": answer_language_reminder(language, answer_char_limit(language)),
            }, ensure_ascii=False)},
        ],
        scene="halliday_knowledge_summary_system",
        out_language=language,
        context=model_context,
    )
    kwargs["extra_headers"]["X-Halliday-Reply-Style"] = "RIGOROUS"
    # 流式接口下边写边推产品答案；旧接口照旧一次拿完。
    answer = await answer_text(kwargs, stream=True)
    if not isinstance(answer, str) or not answer.strip():
        raise ModelContentError("产品问答模型返回空内容")
    return answer.strip()


# 先检索相关产品章节，再让模型据此回答；资料不够时按章节编号补读一次。
async def answer_halliday_question(
    query: str,
    language: str,
    model_context: ModelCallContext | None = None,
    *,
    history: list[dict[str, str]] | None = None,
    identity: bool = False,
    allow_not_mine: bool = True,
) -> dict:
    """query 是本轮问题；history 只在追问（follow_up）时给。

    identity=True（助手身份问题）：直接读身份类别全部章节，不选类别，也不补全问题（身份追问很少）。
    其他产品问题：先单独问一次模型选类别和检索词，topics 决定翻哪几个知识文件，terms 决定在文件里找哪几章；
    给了历史时这一步同时写出补全后的完整问题，回答用补全问题，另带用户原话 original_question 供核对。
    不把历史交给回答模型。返回值里的 knowledge_trace 只给调用方打日志，不进接口响应。
    """
    original_question = None
    if identity:
        topics, terms = [IDENTITY_CATEGORY], []
    else:
        selected = await _select_topics(query, history, language, model_context, allow_not_mine)
        if selected == NOT_MINE:
            return {"not_mine": True}
        topics, terms, resolved = selected
        if resolved and resolved != query:
            query, original_question = resolved, query
    # 问题原文也作为一组检索词参与打分：模型写的检索词偶尔丢掉关键属性
    # （实测“能替我开会、发言、做决定吗”只写了“Meeting Flow 会议辅助”），中文原文能直接命中章节别名；
    # 外语原文匹配不到中文章节，不会带来噪音。身份问题整类读取，不需要。
    sections = KNOWLEDGE.retrieve(topics, terms + [query] if terms else [])
    catalog = KNOWLEDGE.catalog(topics, {s.id for s in sections}) if terms else []
    payload = {
        "question": query,
        **({"original_question": original_question} if original_question else {}),
        "out_language": language,
        "evidence": _evidence(sections),
    }
    if catalog:
        payload["catalog"] = [
            {"id": s.id, "title": s.title, "aliases": list(s.aliases)} for s in catalog
        ]
    answer = await _ask(payload, language, model_context)

    # 第一次回答里出现补读请求：按 ID 读目录里的章节，去掉目录再问一次；第二次必须给出答案。
    # 用 search 而不是整行匹配：实测模型会把补读请求夹在半截答案中间输出，这种也按补读处理，
    # 半截答案丢弃，以第二次的完整答案为准。
    read_ids = []
    request = _READ_REQUEST.search(answer) if catalog else None
    if request:
        allowed = {s.id for s in catalog}
        read_ids = [
            item for item in dict.fromkeys(i.strip() for i in request[1].split(","))
            if item in allowed
        ][:_MAX_READ]
        payload.pop("catalog")
        payload["evidence"] = _evidence(sections + [KNOWLEDGE.sections[i] for i in read_ids])
        answer = await _ask(payload, language, model_context)
    if "READ_SECTIONS" in answer:
        raise ModelContentError("产品问答模型没有给出答案，只返回了补读请求")
    return {
        "answer": answer,
        "answer_lang": language,
        "knowledge_status": "ok",
        "knowledge_trace": {
            "topics": topics,
            "terms": terms,
            "sections": [s.id for s in sections],
            "read": read_ids,
        },
    }


# ③原 router.py 产品分支：raw 也生成产品答案。
import logging
import time
from aegis_pa.qa.capabilities.base import ExecutionResult, Handoff
from aegis_pa.qa.capabilities.common.text_protection import failure_answer
from aegis_pa.qa.orchestrator.trace import _node
logger = logging.getLogger(__name__)
# 按本轮完整问题生成产品答案，模型失败时返回已有的固定提示。
async def run(params, request):
    rid, query = request.rid, request.question
    out_language = processing_language = request.processing_language
    model_context = request.model_context
    node_started = time.perf_counter()
    # 已明确的交接问题包含产品与条件；旧调用没有补全结果时，选类仍可读历史。
    history = request.history if request.context_dependency == 'follow_up' and not request.resolved_question else None
    try:
        data = await answer_halliday_question(
            params.question, processing_language, model_context,
            history=history, identity=params.identity, allow_not_mine=request.allow_not_mine,
        )
    except ModelContentError:
        # 产品生成只调用一次；失败后走固定提示，不继续摘要或翻译。
        return ExecutionResult(route="halliday_knowledge", source="basic_unavailable", data={"error": "halliday_answer_invalid"}, summary_options={'ready_answer': failure_answer(out_language), 'answer_language': out_language, 'degraded_reason': "halliday_answer_invalid", 'finish_question': query})
    if data.get("not_mine"):
        # 问的是 Halliday 以外的公开地点或商家：交回总调度转给网页搜索（2026-10-29）
        _node(rid, "产品问答", "不是产品问题 → 转交网页搜索", time.perf_counter() - node_started)
        return Handoff("websearch", {})
    # 类别、检索词、命中和补读的章节 ID 只打日志，不进接口响应；
    # 类别内一章都没命中时会整类交出，复查时据此改类别说明或补别名。
    trace = data.pop("knowledge_trace")
    _node(
        rid, "产品问答",
        f"类别={','.join(trace['topics'])} 检索词={json.dumps(trace['terms'], ensure_ascii=False)} "
        f"命中={','.join(trace['sections']) or '无'} 补读={','.join(trace['read']) or '无'}",
        time.perf_counter() - node_started,
    )
    return ExecutionResult(route="halliday_knowledge", source="halliday_knowledge", data=data, summary_options={'ready_answer': data["answer"], 'answer_language': out_language, 'finish_question': query})
