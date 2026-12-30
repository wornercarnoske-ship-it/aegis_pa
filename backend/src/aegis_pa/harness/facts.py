"""Projection checks shared by the QA summarizer, PA evidence gate and delivery."""

from __future__ import annotations

import re
import unicodedata

# Only compare complete claims. A model may not reassemble a price from one
# source and a product, city or currency from another. For these fields we
# prefer the original excerpt (or a typed receipt) to an unverified rewrite.
_MEASURE = re.compile(
    r"[$¥€£]\s*\d|\d\s*(?:万?元|美元|欧元|港元|人民币|日元|英镑|USD|CNY|EUR|GBP|HKD|JPY)"
    r"|\d{1,2}:\d{2}|\d{1,2}(?:点|时)\d{1,2}分?|(?:USD|CNY|EUR|GBP|HKD|JPY)\s*\d",
    re.IGNORECASE,
)
_DECISION = re.compile(
    r"决定|敲定|定了|确认|确定|定为|通过|批准|同意|拍板|最终|决议|达成一致|"
    r"\b(?:agreed|decided|confirmed|approved|resolved|finalized)\b",
    re.IGNORECASE,
)
_BOUNDARY = re.compile(r"[。！？；;!?\n]|(?<!\d)\.|\.(?!\d)")


def _sentences(value: str):
    for part in _BOUNDARY.split(unicodedata.normalize("NFKC", value).casefold()):
        if part := re.sub(r"\s+", "", part).strip('“”"「」'):
            yield part


def supported_claims(answer: str, passages: list[str], *, decisions=False) -> bool:
    """Each sensitive sentence must match one full source, including qualifiers."""
    sensitive = {
        part
        for part in _sentences(answer)
        if _MEASURE.search(part) or (decisions and _DECISION.search(part))
    }
    if not sensitive:
        return True
    return sensitive <= {s for passage in passages for s in _sentences(passage)}


def meeting_excerpt(quote: str, transcript: str) -> str:
    """Expand a selected substring to complete sentences, never drop a negation."""
    if not quote.strip() or len(quote) > 450 or quote not in transcript:
        return ""
    if transcript.count(quote) != 1:
        return ""
    start = transcript.index(quote)
    end = start + len(quote)
    left = 0
    for match in _BOUNDARY.finditer(transcript, 0, start):
        left = match.end()
    if not _BOUNDARY.search(quote[-1:]) and (right := _BOUNDARY.search(transcript, end)):
        end = right.end()
    elif not _BOUNDARY.search(quote[-1:]):
        end = len(transcript)
    excerpt = transcript[left:end].strip()
    return excerpt if len(excerpt) <= 450 else ""


_ADMISSION_LABEL = (
    r"(?:(?:入场|签到|入园|入馆|进场|入会|进门|门禁|取件|提货|通行)(?:码|口令|密码)"
    r"|入場(?:コード|番号)|入館コード|입장\s*(?:코드|번호)|출입\s*코드"
    r"|(?:entry|access|admission|check[ -]?in|door)\s*(?:code|pin|password)"
    r"|passcode|c[oó]digo\s+de\s+(?:acceso|entrada)|code\s+d['’](?:accès|entrée))"
)
_ADMISSION_FIELD = re.compile(
    rf"(?:^|[，,、；; \t（(])?[-*• \t]{{0,6}}{_ADMISSION_LABEL}"
    r"(?:[* \t]*(?:[:：=]|是|为|は|은|는|is\b|es\b)\s*|[* \t\n]+|(?=[^，,；;。！？）)\s]))"
    r"[^，,；;。！？）)\n]+[。)）]?",
    re.MULTILINE | re.IGNORECASE,
)
_ADMISSION = re.compile(_ADMISSION_LABEL, re.IGNORECASE)
_NEGATED = re.compile(
    rf"(?:别|不要|不用|不含|不提|去掉|省略|除去|omit|exclude|without|do not|don't).{{0,20}}{_ADMISSION_LABEL}",
    re.IGNORECASE,
)
_KEY = re.compile(
    r"(?:(?:access|entry|admission|check[_-]?in|door)[_ -]?(?:code|pin)|passcode)", re.IGNORECASE
)


def omit_unrequested_codes(prompt: str, text: str) -> str:
    """Only this turn can authorize displaying a credential."""
    if not _ADMISSION.search(text):
        return text
    requested = _ADMISSION.search(prompt) or re.search(r"凭证|口令|凭什么入场|凭什么进场", prompt)
    # An instruction not to use the web is scoped to that operation. Other
    # negations (including “不要展示任何信息，尤其是入场码”) stay fail-closed.
    scope = re.sub(r"(?:别|不要|不用)\s*(?:联网|上网|搜索网络)(?=[。！？，,;；])", "", prompt)
    if requested and not _NEGATED.search(scope):
        return text
    return _ADMISSION_FIELD.sub("", text).strip() or "本轮未展示凭证信息。"


def preview(value):
    """Tool event previews and asynchronous summaries never need passcodes."""
    if isinstance(value, dict):
        return {
            k: preview(v)
            for k, v in value.items()
            if not (_ADMISSION.fullmatch(str(k)) or _KEY.fullmatch(str(k)))
        }
    if isinstance(value, (tuple, list)):
        return [preview(v) for v in value]
    return omit_unrequested_codes("", value) if isinstance(value, str) else value


def history_preview(tree: dict) -> dict:
    """Filter read-only tool cards without changing the stored source or owner text."""
    result = dict(tree)
    for key in ("nodes", "active_path"):
        if key in tree:
            result[key] = [
                preview(node) if node.get("role") == "tool" else node for node in tree[key]
            ]
    return result
