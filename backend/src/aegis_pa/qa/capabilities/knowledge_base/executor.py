# ③查询 basic 固定答复（安全关怀、敏感拒答、受限操作）；查不到时用代码内置兜底文案。
# 2026-10-22 起 public_timely 不再查知识库，改为网页搜索能力的高可信搜索，这里只剩 basic。

import logging
import time
from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.base import ExecutionResult
from aegis_pa.qa.orchestrator.trace import _node
from .store import search_knowledge, BASIC_TOPICS
from aegis_pa.qa.capabilities.common.text_protection import failure_answer
from .fallbacks import (
    _BASIC_INVALID_ARGS_ANSWERS, _BASIC_UNAVAILABLE_ANSWERS, _fixed_basic_fallback,
    _fixed_basic_meta, has_new_locale_fallback,
)
logger = logging.getLogger(__name__)
def _valid_basic_topic(topic) -> bool:
    return isinstance(topic, str) and topic in BASIC_TOPICS

# 先查审核过的固定答复；没查到时使用代码内置的固定答复。
async def run(params, request):
    rid, query = request.rid, request.question
    processing_language = request.processing_language
    args = {k: v for k, v in params.model_dump(exclude_none=True).items() if k in ('scope', 'topic', 'language')}
    # 两次 Router 判定里出现过安全话题但校验没通过：不查库，直接用本地安全兜底答复。
    if request.force_local_protection:
        data = _fixed_basic_fallback(args, processing_language)
        return ExecutionResult('knowledge_base', _fixed_basic_meta(args)[0], data,
            {'ready_answer': data['answer'], 'answer_language': data['answer_lang']})
    node_start = time.perf_counter()
    kb_error = None
    if set(args) != {"scope", "topic", "language"} or not _valid_basic_topic(args.get("topic")):
        data = {"hit": False, "reason": "invalid_args", "match": {}}
    elif not settings.KB_ENABLED:
        data = {"hit": False, "reason": "knowledge_disabled", "match": {}}
    else:
        try:
            data = await search_knowledge(**args)
        except Exception as exc:
            kb_error = exc
            data = {"hit": False, "reason": "error", "match": {}}
    node_secs = time.perf_counter() - node_start
    # 新语言和地区变体已有内置固定答复，数据库缺译文时优先用本地文案。
    if (data.get("hit") and data.get("answer_lang") != processing_language
            and has_new_locale_fallback(processing_language)):
        data = {"hit": False, "reason": "missing_locale"}
    if data.get("hit"):
        _node(rid, "知识库", f'命中 {data.get("knowledge_key")}', node_secs)
        raw_data = {
            key: data.get(key)
            for key in (
                "knowledge_key",
                "answer",
                "answer_lang",
                "scope",
                "updated_at",
            )
        }
        return ExecutionResult(route="knowledge_base", source="kb_entry", data=raw_data, summary_options={'ready_answer': data.get("answer"), 'answer_language': data.get("answer_lang"), 'finish_question': query})

    fallback_data = _fixed_basic_fallback(args, processing_language)
    if fallback_data:
        fallback_source, fallback_label = _fixed_basic_meta(args)
        reason = (
            f"执行失败（{kb_error}）"
            if kb_error
            else f'未命中（{data.get("reason")}）'
        )
        _node(rid, "知识库", f"{reason}→ {fallback_label}", node_secs)
        return ExecutionResult(route="knowledge_base", source=fallback_source, data=fallback_data, summary_options={'ready_answer': fallback_data["answer"], 'answer_language': fallback_data["answer_lang"], 'finish_question': query})

    failure_reason = str(data.get("reason") or "error")
    answers = (
        _BASIC_INVALID_ARGS_ANSWERS
        if failure_reason == "invalid_args"
        else _BASIC_UNAVAILABLE_ANSWERS
    )
    fallback_language = processing_language
    answer = answers.get(fallback_language) or failure_answer(fallback_language, service=True)
    fallback_source = (
        "basic_invalid_args"
        if failure_reason == "invalid_args"
        else "basic_unavailable"
    )
    _node(
        rid,
        "知识库",
        f"{failure_reason} → 内置知识兜底",
        node_secs,
    )
    return ExecutionResult(route="knowledge_base", source=fallback_source, data={
            "scope": "basic",
            "topic": args.get("topic"),
            "reason": failure_reason,
        }, summary_options={'ready_answer': answer, 'answer_language': fallback_language, 'finish_question': query})
