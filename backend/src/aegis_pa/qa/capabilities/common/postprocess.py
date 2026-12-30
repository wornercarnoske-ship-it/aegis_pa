"""统一公共收尾：本地判断语种、必要时翻译、按开关截短超长答案并封装响应。"""

import logging
import re
import time
from collections.abc import Iterable

from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.base import CapabilityRequest, ExecutionResult, SummaryResult, Postprocess
from aegis_pa.qa.capabilities.common.answer_text import _clip_complete_sentences, answer_char_limit, strip_emoji, strip_markdown
from aegis_pa.qa.capabilities.common.language import (
    _body_for_detection, already_in_target_language, check_answer_language,
    explicit_preserved_texts, observe_answer_language,
)
from aegis_pa.qa.capabilities.common.text_protection import restore_text, failure_answer, protect_text
from aegis_pa.qa.capabilities.common.translate import translate, _translation_outcome
from aegis_pa.qa.service.model_gateway import remaining_budget_ms

logger = logging.getLogger(__name__)


def _node(rid: str, node: str, summary: str, secs: float) -> None:
    logger.info("链路 %s | %s → %s | %.2fs", rid, node, summary, secs)


# 截短时允许超出上限 10%：中日韩 150→165、其他 260→286，只超一点点的答案不截。
_TRUNCATE_TOLERANCE = 1.1


def _truncate_answer(rid: str, answer: str, char_limit: int, keep: Iterable[str]) -> str:
    """开关打开时调用：答案超过上限多 10% 就按整句截短，不切在半句话中间。

    keep 是医疗提醒这类固定文字：它们挂在答案开头或结尾，先拿开、只截中间正文，
    截完再原样接回去（接回后总长可能略超上限，这是有意的）。
    第一句话就放不下时原样交付，宁可长一点也不给半句话。
    """
    limit = int(char_limit * _TRUNCATE_TOLERANCE)
    if len(answer) <= limit:
        return answer
    head, body, tail = "", answer, ""
    for text in sorted({value for value in keep if value}, key=len, reverse=True):
        if body.startswith(text):
            head, body = head + text + " ", body[len(text):].lstrip()
        elif body.endswith(text):
            tail, body = " " + text + tail, body[: -len(text)].rstrip()
    if len(body) <= limit:
        return answer
    clipped = _clip_complete_sentences(body, limit)
    if not clipped:
        logger.warning("链路 %s | 截短 | 第一句就超长，原样交付 | 长度=%s 上限=%s", rid, len(answer), limit)
        return answer
    truncated = head + clipped + tail
    logger.info("链路 %s | 截短 | 原长=%s 截后=%s 上限=%s", rid, len(answer), len(truncated), limit)
    return truncated


async def finish(
    summary: SummaryResult,
    execution: ExecutionResult,
    request: CapabilityRequest,
    postprocess: Postprocess = Postprocess(),
) -> dict:
    """raw 保留执行数据；固定答案与显式译文直出，其余只有明确异语才翻译。"""
    final_started = time.perf_counter()
    rid, started = request.rid, request.started
    query = request.finish_question or request.question
    response_mode, out_language = request.response_mode, request.processing_language
    route, source, data = execution.route, execution.source, execution.data
    terminal_translation = summary.answer_form == "target_text_only" and summary.answer_language is not None
    answer_output_language = summary.answer_language if terminal_translation else out_language
    answer = summary.answer.strip() if isinstance(summary.answer, str) else ""
    protected = dict(summary.protected)
    char_limit = answer_char_limit(answer_output_language)
    caller_degraded = bool(summary.degraded_reason)
    degraded_reason = summary.degraded_reason or ""
    language_status, translation_status = "unknown", "none"
    allow_translation = postprocess.translate if summary.translate is None else summary.translate

    if response_mode == "summary" and answer:
        if not summary.fixed_answer and not terminal_translation and allow_translation:
            for value in explicit_preserved_texts(query):
                match = re.search(re.escape(value), answer, re.IGNORECASE)
                if match and match.group() not in protected.values():
                    literal = match.group()
                    answer = answer.replace(literal, protect_text(literal, protected), 1)
            body, _ = _body_for_detection(answer, query, protected.values())
            if already_in_target_language(body, answer_output_language):
                language_status = "match"
            else:
                observed = await check_answer_language(
                    rid, answer, answer_output_language, question=query,
                    protected_texts=tuple(protected.values()),
                    timeout_ms=min(settings.LANGUAGE_CORRECTION_DETECT_TIMEOUT_MS, remaining_budget_ms()),
                    stage="finish",
                )
                language_status = observed.status
            if language_status == "mismatch":
                answer = await translate(answer, answer_output_language,
                                         context=request.model_context, protected=protected)
                translation_status = _translation_outcome.get()
                if answer is None:
                    source = "summary_finalization_fallback"
                    degraded_reason = (
                        "translation_budget_exhausted" if translation_status == "budget_fallback"
                        else "translation_check_failed"
                    )
                    answer = failure_answer(answer_output_language, service=True)
        if source != "summary_finalization_fallback":
            answer = restore_text(answer, protected, summary.answer or "") or ""
            if summary.answer_transform and answer:
                answer = summary.answer_transform(answer)
            reason = next((reason for check in summary.post_checks if (reason := check(answer))), "") if answer else ""
            if reason:
                answer = ""
                degraded_reason = degraded_reason or reason
            if summary.final_transform and answer:
                answer = summary.final_transform(answer)
            # 眼镜只显示纯文本：所有路线统一去掉 Markdown 符号（加粗、标题、项目符号、链接等）和 emoji，保留编号和换行
            if answer:
                answer = strip_markdown(strip_emoji(answer))
            # 最后一步：开关打开时所有路线统一截短（含显式翻译、天气时间、固定答复）；关闭时完整交付。
            if settings.ANSWER_TRUNCATE_ENABLED and answer:
                answer = _truncate_answer(rid, answer, char_limit, protected.values())

    if response_mode == "summary" and not answer:
        answer = summary.fallback_answer or failure_answer(answer_output_language)
        source = "summary_finalization_fallback"
        degraded_reason = degraded_reason or "answer_finalization_failed"

    actual_mode = "summary" if response_mode == "summary" and answer else "raw"
    usable_answer = actual_mode == "summary" and not caller_degraded and source != "summary_finalization_fallback"
    result = {
        "response_mode": actual_mode,
        "out_language": out_language,
        "route": route,
        "source": source,
        "answer": answer if actual_mode == "summary" else None,
        "data": (
            data if actual_mode == "raw" or degraded_reason else
            {"location": data["location"]} if route == "weather" and isinstance(data, dict) and data.get("location") else
            None
        ),
    }
    if degraded_reason:
        result["degraded_reason"] = degraded_reason
        if not usable_answer:
            result["degraded"] = True
    if (usable_answer and not summary.fixed_answer and not terminal_translation
            and settings.LANGUAGE_OBSERVATION_ENABLED):
        observe_answer_language(rid, answer, answer_output_language, question=query,
                                protected_texts=tuple(protected.values()))
    logger.info(
        "链路 %s | 翻译收尾 | route=%s lang=%s 判断=%s 翻译=%s 长度=%s 上限=%s 超长=%s 耗时=%.1fms",
        rid, route, answer_output_language, language_status, translation_status,
        len(answer) if actual_mode == "summary" else 0, char_limit,
        "是" if actual_mode == "summary" and len(answer) > char_limit else "否",
        (time.perf_counter() - final_started) * 1000,
    )
    _node(rid, "完成", f"{route}/{source}/{actual_mode} | 输出语种={answer_output_language}",
          time.perf_counter() - started)
    return result
