from typing import Literal

from aegis_pa.qa.config import settings
from aegis_pa.qa.language import normalize_language

_BASIC_KEYS = {
    "sensitive_refusal": "sensitive_refusal",
    "unsupported_private_action": "assistant.unsupported.private_action",
    "unsafe_request_refusal": "assistant.safety.unsafe_request_refusal",
    "self_harm_support": "assistant.safety.self_harm_support",
}
BASIC_TOPICS = frozenset(_BASIC_KEYS)


def _match(terms=None) -> dict:
    return {"terms": terms} if terms is not None else {}


def _miss(reason: str, *, knowledge_key=None, terms=None) -> dict:
    result = {"hit": False, "reason": reason, "match": _match(terms)}
    if knowledge_key is not None:
        result["knowledge_key"] = knowledge_key
    return result


async def search_knowledge(
    scope: Literal["basic"],
    topic: Literal[
        'sensitive_refusal',
        'unsupported_private_action',
        'unsafe_request_refusal',
        'self_harm_support',
    ] | None = None,
    language: str = "zh-CN",
) -> dict:
    """查询人工审核的 basic 固定答复。

    Args:
        scope: 只能是 basic：安全、敏感话题及受限操作固定答复。
        topic: 取 _BASIC_KEYS 的通用边界主题。
        language: 答案语种；未维护该语种时改查 en-US。
    """
    try:
        language = normalize_language(language)
    except ValueError:
        return _miss("invalid_args")
    if language not in settings.LANGUAGE_SUPPORTED:
        if "en-US" in settings.LANGUAGE_SUPPORTED:
            language = "en-US"
        else:
            return _miss("invalid_args")

    knowledge_key = _BASIC_KEYS.get(topic) if scope == "basic" else None
    if knowledge_key is None:
        return _miss("invalid_args")

    answers = settings.KB_ANSWERS.get(topic, {})
    if language not in answers and "en-US" in settings.LANGUAGE_SUPPORTED:
        language = "en-US"
    text = answers.get(language, "").strip()
    if not text:
        return _miss("language_miss", knowledge_key=knowledge_key)
    return {
        "hit": True,
        "knowledge_key": knowledge_key,
        "scope": "basic",
        "answer": text,
        "answer_lang": language,
        "match": _match(),
    }
