# common 模块；六步职责见同目录 README，原位置：service/router.py 的公共收尾、文本和语种工具。
"""答案文本的空白、句末、列表和括号检查，沿用迁移前规则。"""

import re
import unicodedata

_ANSWER_ENDINGS = ("。", "！", "？", ".", "!", "?", "؟", "۔", "।", "॥", "։", "…", "”", '"', "）", ")")
# 模型分隔列表各条时，有时输出真实换行，有时把 "\n" 当文本写出来——后者用户会看到反斜杠。
_ESCAPE_TEXT = re.compile(r"\\[ntr]")


def _normalize_answer_whitespace(text: str, *, preserve_lines: bool = False) -> str:
    """普通短答压成一段；网页答案保留结论、段落和列表。"""
    if preserve_lines:
        text = _ESCAPE_TEXT.sub(lambda m: "\n" if m.group() == r"\n" else " ", text)
        text = "\n".join(re.sub(r"[^\S\n]+", " ", line).strip() for line in text.splitlines())
        return re.sub(r"\n{3,}", "\n\n", text).strip()
    return re.sub(r"\s+", " ", _ESCAPE_TEXT.sub(" ", text)).strip()


# 眼镜只显示纯文本，Markdown 符号会原样露出来。所有答案出门前统一去掉这些符号（2026-10-29）：
# 保留文字、换行和 “1.” 这类编号（编号本身就是普通文字，每条一行由换行符负责）。
_MD_IMAGE_OR_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")             # ![图](网址)、[文字](网址) → 文字
_MD_FENCE = re.compile(r"^\s*(```|~~~).*$", re.MULTILINE)                # 代码块的 ``` 行
_MD_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$", re.MULTILINE)       # 分隔线 --- / *** / ___
_MD_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$", re.MULTILINE)  # 表格的 |---|---| 行
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)              # 行首 # 标题
_MD_QUOTE = re.compile(r"^\s{0,3}>\s?", re.MULTILINE)                     # 行首 > 引用
_MD_BULLET = re.compile(r"^(\s*)[-*+]\s+", re.MULTILINE)                   # 行首 - / * / + 项目符号
_MD_STRONG = re.compile(r"(\*\*|__)(.+?)\1")                             # **加粗**、__加粗__
_MD_ITALIC = re.compile(r"(?<![A-Za-z0-9*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![A-Za-z0-9*])")   # *斜体*（“2 * 3” 这种带空格的乘号不动；中文紧挨着也能认出）
_MD_CODE = re.compile(r"`([^`\n]*)`")                                     # `代码`
_MD_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>|~])")                 # \* 这类转义 → *


def strip_markdown(text: str) -> str:
    """把 Markdown 写法换成纯文本：去掉符号、保留文字和换行；“1.”编号保留。"""
    text = _MD_IMAGE_OR_LINK.sub(r"\1", text)
    for pattern in (_MD_FENCE, _MD_RULE, _MD_TABLE_RULE):
        text = pattern.sub("", text)
    text = _MD_HEADING.sub("", text)
    text = _MD_QUOTE.sub("", text)
    text = _MD_BULLET.sub(r"\1", text)
    text = _MD_STRONG.sub(r"\2", text)
    text = _MD_ITALIC.sub(r"\1", text)
    text = _MD_CODE.sub(r"\1", text)
    # 表格的竖线：行首行尾去掉，中间换成空格
    text = "\n".join(" ".join(cell.strip() for cell in line.strip().strip("|").split("|")) if line.count("|") >= 2 else line
                     for line in text.splitlines())
    text = _MD_ESCAPE.sub(r"\1", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# 眼镜像素字库没有 emoji 字形，🎵 这类字符会显示成方块（2026-11-05 灰度眼镜实测）。所有答案出门前统一去掉：
# U+1F000–U+1FAFF（emoji 主区，不含 U+20000 起的生僻汉字）、U+2600–U+27BF（☀ ✓ ★ ♪ 等），
# 以及散落在其他区段、手机上默认显示成 emoji 的字符（⌚ ⏰ ⭐ ⭕ ⬆ ℹ ▪ ◻ 〰 ㊗ 等；→ ↔ ™ © 这类常用符号保留），
# 连同紧跟的变体选择符 FE0F、键帽 20E3、旗帜标签字符 E0020–E007F 和 ZWJ 组合。
_EMOJI_CHAR = ("\U0001F000-\U0001FAFF☀-➿"
               "⌚⌛⌨⏏⏩-⏳⏸-⏺"
               "⬅-⬇⬛⬜⭐⭕"
               "ℹⓂ▪▫▶◀◻-◾〰〽㊗㊙")
_EMOJI_TAIL = "️⃣\U000E0020-\U000E007F"
_EMOJI_UNIT = rf"[{_EMOJI_CHAR}](?:[{_EMOJI_TAIL}]|‍[{_EMOJI_CHAR}])*"
# emoji 后面是空白、标点或行尾时，连同前面一个空格一起删：“Great 👍. See” → “Great. See”，
# “Bonjour 😀 !” → “Bonjour !”（法语标点前的空格保留）；后面紧挨文字时只删 emoji：“Hi 😀there” → “Hi there”。
_EMOJI_WITH_SPACE = re.compile(rf"[ \t](?:{_EMOJI_UNIT})+(?=[\s,.!?;:，。！？；：、)）]|$)")
_EMOJI = re.compile(_EMOJI_UNIT)
_EMOJI_MARK = re.compile(f"[{_EMOJI_TAIL}]")                              # 单独残留的 FE0F / 键帽 / 标签（如 1️⃣ → 1）


def strip_emoji(text: str) -> str:
    """去掉 emoji；被删过的行去掉首尾空白，删空的行直接丢掉，其余行原样保留。"""
    if not _EMOJI.search(text) and not _EMOJI_MARK.search(text):
        return text
    lines = []
    for line in text.split("\n"):
        cleaned = _EMOJI_MARK.sub("", _EMOJI.sub("", _EMOJI_WITH_SPACE.sub("", line)))
        if cleaned == line:
            lines.append(line)
            continue
        cleaned = cleaned.strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines).strip()


# 列表序号两侧可能紧挨着空白、右括号或中英标点；冒号是"以下几点：1." 的引导。
_ORDINAL_SEP = r"[\s）)\]】。；;，,、：:]"
_ORDINAL_TAIL = re.compile(rf"(?:(?<={_ORDINAL_SEP})|^)\s*([1-9]\d?)\s*[.．、]\s*$")


def _dangling_ordinal(text: str) -> bool:
    """文本以列表序号收尾——序号起了头却没有内容。

    列表序号的点和句号形状一样，endswith(".") 和句末正则都会把 "…3." 当成完整
    句子。这里要求前面出现过 n-1 号且其后带内容才判为列表序号，避免误伤
    "Vol 14,147,931." "详见附件 3." 这类正常的数字句尾。
    """
    tail = _ORDINAL_TAIL.search(text.rstrip())
    if not tail:
        return False
    number = int(tail.group(1))
    if number == 1:
        return bool(re.fullmatch(r"\s*1\s*[.．、]\s*", text))
    return bool(re.search(rf"(?:^|{_ORDINAL_SEP})\s*{number - 1}\s*[.．、]\s*\S", text))


def _strip_trailing_ordinal(text: str) -> str:
    """去掉收尾处没有内容的列表序号；不是悬空序号就原样返回。"""
    if not _dangling_ordinal(text):
        return text
    stripped = text.rstrip()
    # 从序号数字起点切，保留它前面的分隔符，避免破坏括号配对。
    return stripped[: _ORDINAL_TAIL.search(stripped).start(1)].rstrip()


def _brackets_balanced(text: str) -> bool:
    """1) 等列表编号没有左括号；只拒绝实际打开后尚未闭合的括号。"""
    pairs = {")": "(", "）": "（", "]": "[", "】": "【"}
    opened = []
    for char in text:
        if char in pairs.values():
            opened.append(char)
        elif char in pairs and opened and opened[-1] == pairs[char]:
            opened.pop()
    return not opened


# 列表各项之间的分隔符。砍掉悬空序号后文本常停在这里，读起来像断句。
_LIST_SEPARATORS = ("；", ";", "，", ",", "、")
# 冒号这类只起引导作用的收尾：后面的内容被砍光了，补标点也读不通。
_DANGLING_LEAD = ("：", ":", "—", "-")


def _close_clipped_list(text: str) -> str:
    """把停在列表分隔符上的裁剪结果补成完整句；补不了就返回空。

    ``1. 甲；2. 乙；3.`` 砍掉悬空的 ``3.`` 之后剩下 ``1. 甲；2. 乙；``——内容是
    完整的两项，只是末尾那个分号让它看着像被截断。补成句号即可；少掉的后几项
    是裁剪的必然结果，但不该让它看起来是断句。

    收尾是冒号或破折号时说明引导语后面的内容全被砍光，补标点也读不通，整体作废。
    """
    if text.endswith(_ANSWER_ENDINGS):
        return text
    if text.endswith(_DANGLING_LEAD):
        return ""
    if text.endswith(_LIST_SEPARATORS):
        body = text[:-1].rstrip()
        if not body or body.endswith(_DANGLING_LEAD):
            return ""
        # 中文正文补中文句号，拉丁正文补英文句点。
        return body + ("。" if re.search(r'[一-鿿぀-ヿ]', body[-12:]) else ".")
    return ""


def _clip_complete_sentences(text: str, limit: int) -> str:
    """只保留放得下且括号闭合的完整句子；没有则返回空。"""
    answer = ""
    sentence_end = r'(?:[。！？؟۔।॥։]+["\'”’」』】）》）]*|[.!?]+["\'”’)]*(?=\s|$))'
    for match in re.finditer(sentence_end, text):
        candidate = text[: match.end()].strip()
        if len(candidate) > limit:
            break
        # 列表序号的点会被当成句末；停在这里会丢掉整条内容并留下孤立序号。
        # 裁剪候选里末尾的序号一律当悬空处理——它后面的内容本来就被砍掉了。
        # 质检路径仍用更保守的 _dangling_ordinal，避免误伤"详见附件 3."这类句尾。
        tail = _ORDINAL_TAIL.search(candidate)
        if tail:
            # 序号砍掉后末尾常是列表分隔符，补成句末标点，别让它看着是断句；
            # 只剩引导语（"以下几点："）时补不出通顺的句子，整体作废。
            candidate = _close_clipped_list(candidate[: tail.start(1)].rstrip())
            if not candidate or len(candidate) > limit:
                continue
        if candidate and _brackets_balanced(candidate):
            answer = candidate
    # 列表最后一项以“（来源，日期）”收尾，没有句末标点，上面取不到整段。
    # 只在整段放得下、括号闭合且结尾字符本身是合法收尾时采用，
    # 否则仍按原样拒绝——没有收尾标点的文本可能是被截断的半句话。
    whole = text.strip()
    if (len(whole) > len(answer) and len(whole) <= limit
            and whole.endswith(_ANSWER_ENDINGS) and _brackets_balanced(whole)):
        answer = whole
    return answer


# 常见域名后缀；不含 js/py 这类，免得误伤 Node.js 这种产品名。结尾不用 \b：
# “support.claude.com等”里“等”也算单词字符，\b 在这里不成立。


def _clip_at_clause(text: str, limit: int) -> str:
    """找不到完整句子时的最后一道裁剪：在上限内最后一个分句符号处截断并补收尾。

    只给退回草稿用。例：“最新模型包括A、B、C和D（来源），其中A需要v2版本。”
    放不下时裁成“最新模型包括A、B、C和D（来源）。”；只能停在顿号上时补“等。”，
    如“最新模型包括A、B等。”。代价是丢掉后半截的限定，但比整条换成失败提示好。
    """
    for index in range(min(len(text), limit) - 1, 0, -1):
        separator = text[index]
        if separator not in _LIST_SEPARATORS:
            continue
        # 数字里的千分位逗号（1,000）不是分句
        if separator == "," and text[index - 1].isdigit() and text[index + 1 : index + 2].isdigit():
            continue
        body = text[:index].rstrip()
        if not body or body.endswith(_DANGLING_LEAD) or not _brackets_balanced(body):
            continue
        # 按整段判断中日韩：句尾常是“（code.claude.com）”这类拉丁来源，只看结尾会误判
        cjk = re.search(r'[一-鿿぀-ヿ가-힣]', body)
        ending = ("等。" if separator == "、" else "。") if cjk else "."
        if len(body) + len(ending) <= limit:
            return body + ending
    return ""


def normalize_for_echo(text: str) -> str:
    return "".join(
        ch for ch in text.casefold()
        if not ch.isspace() and not unicodedata.category(ch).startswith("P")
    )


def _echoes_question(answer: str, query: str) -> bool:
    """答案是不是把用户这句话原样复述了一遍（忽略大小写、空白和标点）。

    2026-10-19 419 题实测：“Quieter ones.”被压缩成和用户原话一样的“Quieter ones.”；
    “Go back to the original day.”被当成待翻译材料，原样“翻译”回来。这类答案什么也没回答。
    """
    normalized = normalize_for_echo(answer)
    return bool(normalized) and normalized == normalize_for_echo(query)


def answer_char_limit(language: str) -> int:
    """统一作答字数目标；超长是否截短由开关 answer.truncate_enabled 决定（见 postprocess._truncate_answer）。"""
    from aegis_pa.qa.config import settings

    return settings.ANSWER_CHARS_CJK if language.split("-", 1)[0] in {"zh", "ja", "ko"} else settings.ANSWER_CHARS_OTHER

normalize_answer_whitespace = _normalize_answer_whitespace
dangling_ordinal = _dangling_ordinal
strip_trailing_ordinal = _strip_trailing_ordinal
brackets_balanced = _brackets_balanced
close_clipped_list = _close_clipped_list
clip_complete_sentences = _clip_complete_sentences
clip_at_clause = _clip_at_clause
echoes_question = _echoes_question
