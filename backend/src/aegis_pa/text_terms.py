"""检索副本专用。不要将规范化结果写回原文或当成展示证据。"""

import re
import unicodedata

TERM_VERSION = 2
# 汉字、假名、韩文没有可靠的空格边界。保留单字和连续片段。
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\U00020000-\U0003134f]")
_SEPARATORS = str.maketrans("‐‑−–", "----")
_ID = re.compile(r"(?<![a-z0-9_-])[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*(?![a-z0-9_-])")


def normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().translate(_SEPARATORS)


def identifiers(text: str) -> set[str]:
    return {code for code in _ID.findall(normalized(text)) if any(c.isdigit() for c in code)}


def terms(text: str) -> list[str]:
    result = []
    word = []
    last = ""
    for ch in normalized(text) + " ":
        cjk = bool(_CJK.fullmatch(ch))
        if not cjk and (ch.isalnum() or (word and unicodedata.category(ch).startswith("M"))):
            word.append(ch)
            last = ""
            continue
        if word:
            result.append("".join(word))
            word.clear()
        if cjk:
            if last:
                result.append(last + ch)
            result.append(ch)
        last = ch if cjk else ""
    result.extend(sorted(k for k in identifiers(text) if "-" in k or "_" in k))
    return result


def query_terms(text: str) -> list[str]:
    """避免长问题中的单个常用字压过精确片段，独立单字仍参与检索。"""
    tokens = terms(text)
    covered = {ch for part in tokens if len(part) == 2 and _CJK.match(part) for ch in part}
    return [token for token in tokens if token not in covered]
