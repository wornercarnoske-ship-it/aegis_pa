"""翻译明确异语的答案，检查受保护的事实和否定语义。"""

import json
import logging
import re
from collections import Counter
from contextvars import ContextVar
from pathlib import Path

from aegis_pa.qa.capabilities.common.language import (
    _body_for_detection,
    already_in_target_language,
    check_answer_language,
    language_name,
)
from aegis_pa.qa.capabilities.common.text_protection import restore_text, unprotect
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.config import settings
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import (
    ModelCallContext,
    ModelContentError,
    ModelServiceError,
    remaining_budget_ms,
)

logger = logging.getLogger(__name__)
TRANSLATION_PROMPT = load_prompt(Path(__file__).parent / "prompts/translation.md")
# 保持 translate 的 str | None 接口，同时向当前请求的收尾传递重试及预算状态。
_translation_outcome = ContextVar("translation_outcome", default="none")

_INVARIANT = re.compile(
    r"https?://[^\s，。；、)）<>]+|\b\d{4}-\d\d-\d\d\b|"
    r"(?:USD|CNY|GBP|HKD|EUR|JPY|[$¥￥€£])\s*\d+(?:[.,]\d+)*|"
    r"\d+(?:[.,]\d+)*\s*(?:USD|CNY|GBP|HKD|EUR|JPY)|\d+[.]\d+",
    re.IGNORECASE,
)
_NEGATIVE = re.compile(
    r"\b(?:not|never|cannot|without|nunca|sin|pas|jamais|sans)\b|n['’]t\b|"
    r"没有|未曾?|并非|不会|不是|不可|不能|无需|禁止|无须|不收|不要|"
    r"ません|ない|なかった|않|못|없|아니|안\s",
    re.IGNORECASE,
)


def _preserves_literals(original: str, translation: str, target: str) -> bool:
    def literals(text):
        return Counter(re.sub(r"\s+", "", m[0]).rstrip(".,") for m in _INVARIANT.finditer(text))

    if literals(original) != literals(translation):
        return False
    return not (
        target.split("-")[0] in {"zh", "en", "ja", "ko", "fr", "es"}
        and _NEGATIVE.search(original)
        and not _NEGATIVE.search(translation)
    )


async def _check(text, original, target, protected, rid, source_language=None):
    restored = restore_text(text, protected, original)
    if restored is None:
        return None, "protected"
    if "Halliday" in original and "Halliday" not in restored:
        return None, "halliday"
    if not _preserves_literals(unprotect(original, protected), restored, target):
        return None, "protected"
    if not restored.strip():
        return None, "language"
    body, _ = _body_for_detection(restored, "", protected.values())
    if not already_in_target_language(body, target):
        observed = await check_answer_language(
            rid, restored, target, protected_texts=tuple(protected.values()),
            timeout_ms=min(settings.LANGUAGE_CORRECTION_DETECT_TIMEOUT_MS, remaining_budget_ms()),
            stage="translation_check",
        )
        if observed.status == "mismatch":
            return None, "language"
        # 知道草稿语种时，缩小同文字系统误放行的范围。
        if (source_language and source_language != target.split("-")[0]
                and observed.detected == source_language
                and observed.confidence >= max(0.08, 4 * observed.target_confidence)):
            return None, "source_language_retained"
    return restored, ""


async def translate(text: str, target: str, *, context: ModelCallContext | None,
                    protected: dict[str, str], source_language: str | None = None) -> str | None:
    """返回合格译文；空白、时间不够或两次不合格返回 None，整题 504 继续抛出。"""
    _translation_outcome.set("failed")
    if not text.strip():
        return None
    payload = {"target_language": target, "text": text}
    rid = context.trace_id if context else "-"
    for attempt in (1, 2):
        if remaining_budget_ms() < settings.TRANSLATION_MIN_BUDGET_MS:
            _translation_outcome.set("budget_fallback")
            return None
        kwargs = model_gateway.completion_kwargs([
            {"role": "system", "content": f"{TRANSLATION_PROMPT}\n目标语言及地区变体：{language_name(target)}。"},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ], scene="qa.translation", out_language=target, context=context)
        actual_model = "unknown"
        try:
            response = await model_gateway.acompletion(**kwargs)
            actual_model = (getattr(response, "_hidden_params", {}) or {}).get("resolved_model") or "unknown"
            answer = response.choices[0].message.content
            answer = answer.strip() if isinstance(answer, str) else ""
        except ModelServiceError as exc:
            if exc.status_code == 504:
                raise
            return None
        except ModelContentError:
            answer = ""
        checked, reason = await _check(answer, text, target, protected, rid, source_language)
        if checked is not None:
            _translation_outcome.set("qwen" if attempt == 1 else "qwen_retry")
            logger.info("链路 %s | 翻译完成 | 第%d次 实际模型=%s", rid, attempt, actual_model)
            return checked
        logger.warning("链路 %s | 翻译检查 | 第%d次 不通过=%s 实际模型=%s", rid, attempt, reason, actual_model)
        payload.update(reason=reason, previous_answer=answer)
    return None
