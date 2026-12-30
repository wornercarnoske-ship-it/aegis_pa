# ③直接回答的作答一步：Router 只判断“这题直接回答”和答案形式，正文由这里单独写。
# 为什么拆出来（2026-10-22 阶段 A）：Router 一次调用里既选路由又写答案，改路由提示词就会连带改变答案质量；
# 拆开后 Router 提示词只管选路由，写答案的规则（比较、医疗、历史事实对照等）都放在 prompts/answer.md。
# 调用次数不变：这里直接写成最终语种、限定字数，正常情况下后面的“答案翻译与压缩”跳过（见 summarizer.py）。

import json
import logging
import re
from pathlib import Path
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.capabilities.common.model_steps import model_kwargs
from aegis_pa.qa.capabilities.common.answer_text import _echoes_question, normalize_for_echo, strip_markdown
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.stream_events import publish_partial, is_streaming
from .clarification import INTENT_CLARIFICATION, clarification_question

logger = logging.getLogger(__name__)
ANSWER_PROMPT = load_prompt(Path(__file__).parent / 'prompts/answer.md')
LOOKUP_PROMPT = load_prompt(Path(__file__).parent / 'prompts/lookup.md')


# 本轮要不要把历史交给作答一步。给了无关历史，模型会把旧话题带进回答
# （回归 313：编完故事后说“今天有点累”，答案又提起故事人物），所以 Router 判 standalone 时默认不给。
# 三种情况给：历史能直接回答；Router 判 follow_up；上一轮 AI 以问句结尾——本轮多半是在回答它，
# Router 常把这种短答误判成 standalone（回归 638：AI 问“周围安静吗？”，用户答“在马路边，车挺多”）。
def _uses_history(request, history_answerable: bool) -> bool:
    if not request.history:
        return False
    last_answer = str(request.history[-1].get("answer") or "").rstrip()
    return history_answerable or request.context_dependency == "follow_up" or last_answer.endswith(("？", "?"))


# 流式时从「还没写完的 JSON」里找 answer 字段的开头。提示词规定 answer 是最后一个字段；
# 模型实际会写成 `"answer": "` 并夹换行（阶段 0 P06 实测），所以冒号前后允许空白。
_ANSWER_FIELD = re.compile(r'"answer"\s*:\s*"')
_LOOKUP_TRUE = re.compile(r'"lookup"\s*:\s*true')
_JSON_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def partial_answer_field(text: str) -> str | None:
    """从模型正在输出的 JSON 里取出 answer 字段目前已写出的内容；还没写到 answer 或要转网页搜索时返回 None。

    例：'{"answer_form": "direct",\n"answer": "量子计算是' → '量子计算是'。
    只处理 JSON 字符串转义；\\u 转义没收全时先停在它前面，等下一段再取。
    """
    if _LOOKUP_TRUE.search(text):
        return None  # 模型判定要上网查，这一步不会给答案
    match = _ANSWER_FIELD.search(text)
    if match is None:
        return None
    out, i = [], match.end()
    while i < len(text):
        ch = text[i]
        if ch == '"':
            break  # answer 字段写完了
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= len(text):
            break  # 转义符还没收全
        nxt = text[i + 1]
        if nxt == "u":
            code = text[i + 2:i + 6]
            if len(code) < 4:
                break
            try:
                out.append(chr(int(code, 16)))
            except ValueError:
                break
            i += 6
            continue
        out.append(_JSON_ESCAPES.get(nxt, nxt))
        i += 2
    return "".join(out)


# 直接回答时模型可以判定的三种答案形式；医疗形式决定程序补哪条固定提醒（见 summarizer.medical_notices）。
_DIRECT_FORMS = frozenset({"direct", "medical_reference", "medical_emergency"})


async def _needs_public_lookup(request) -> bool:
    # 不把 Router 的可答性结论带给这一步，避免沿用同一个误判。
    payload = {
        "question": request.question,
        "resolved_question": request.resolved_question,
        "history": request.history[-5:],
    }
    kwargs = model_kwargs([
        {"role": "system", "content": LOOKUP_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ], scene="chat.lookup", out_language=request.processing_language, context=request.model_context)
    try:
        reply = await model_gateway.acompletion(**kwargs, response_format={"type": "json_object"})
        result = json.loads(reply.choices[0].message.content or "")
        if isinstance(result, dict) and isinstance(result.get("lookup"), bool):
            return result["lookup"]
    except (model_gateway.ModelServiceError, model_gateway.ModelContentError, json.JSONDecodeError):
        logger.warning("链路 %s | 直答查证判断失败，交给作答步骤处理", request.rid, exc_info=True)
        return False
    logger.warning("链路 %s | 直答查证判断未返回布尔值，交给作答步骤处理", request.rid)
    return False


# 让模型按处理语种、字数上限直接写出答案；写不出可用答案时答案为 None。
# 输入：request（原话、历史、语种、日期）；answer_form（direct=直接回答，clarification=反问）；
#       max_chars（各答案形式的正文上限，医疗形式已扣掉程序要补的固定提醒长度）；history_answerable（Router 判定历史能直接回答）。
# 返回：(答案, 答案形式)；答案形式为 "lookup" 表示要转网页搜索（答案为 None）。direct 时形式由模型判定（2026-10-22 起医疗分类从 Router 移到这里），模型写了不认识的值按 direct。
# 例：问“我爸突然胸口剧痛喘不上气怎么办” → 模型返回 {"answer_form":"medical_emergency","answer":"……"}，
#     这里返回 ("……", "medical_emergency")，程序再补急救提醒。
async def write_answer(request, answer_form: str, max_chars: dict[str, int], history_answerable: bool) -> tuple[str | None, str]:
    if (answer_form == "direct" and request.context_dependency == "follow_up"
            and request.resolved_question and request.history
            and await _needs_public_lookup(request)):
        return None, "lookup"
    # 用户确实要求原样复述时，作答模型仍用现有直答模式。
    verbatim = answer_form == "verbatim"
    if verbatim:
        answer_form = "direct"
    payload = {
        "question": request.question,
        **({"resolved_question": request.resolved_question} if request.resolved_question else {}),
        "out_language": request.processing_language,
        "answer_form": answer_form,
        "max_chars": max_chars[answer_form],
        **({"medical_max_chars": {form: max_chars[form] for form in ("medical_reference", "medical_emergency")}}
           if answer_form == "direct" else {}),
        "current_date": request.now.date().isoformat(),
        # 只有本轮和历史有关时才给历史：最近 5 轮，从旧到新编号 turn=1..n（同 orchestrator/history.py 的 numbered_history）。
        **({"reference_history": [{"turn": index, **item} for index, item in enumerate(request.history[-5:], start=1)]}
           if _uses_history(request, history_answerable) else {}),
        # 只在 true 时给：模型据此先摘事实、写结论，再作答。
        **({"history_answerable": True} if history_answerable else {}),
    }
    kwargs = model_kwargs([
        {"role": "system", "content": ANSWER_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ], scene="chat.answer", out_language=request.processing_language, context=request.model_context)
    kwargs["extra_headers"]["X-Halliday-Reply-Style"] = "RIGOROUS"
    kwargs["response_format"] = {"type": "json_object"}
    if is_streaming():
        # 流式接口：模型输出的是 JSON，只把 answer 字段已写出的部分推给眼镜，其余字段不推。
        question_key = normalize_for_echo(request.question) if answer_form == "direct" and not verbatim else ""
        content = ""
        async for content in model_gateway.astream_completion(**kwargs):
            partial = partial_answer_field(content)
            if partial:
                text = strip_markdown(partial).strip()
                # 原问的前缀暂留；后续写出新内容就随累计正文发出，纯复述则交给最终校验。
                if not question_key or not question_key.startswith(normalize_for_echo(text)):
                    await publish_partial(text)
    else:
        response = await model_gateway.acompletion(**kwargs)
        content = response.choices[0].message.content
    try:
        value = json.loads(content or "")
    except json.JSONDecodeError:
        value = None
    # 历史里没有、但能上网查的公开信息：模型返回 {"lookup": true}，交给执行步骤转网页搜索，不写“历史没提到”。
    # 例：历史列了两家书店，问“第二家在哪个区” → lookup。只在直接回答时认，反问时不认。
    if answer_form == "direct" and isinstance(value, dict) and value.get("lookup") is True:
        logger.info("链路 %s | 直接回答 → 转网页搜索（历史里没有、需上网查）", request.rid)
        return None, "lookup"
    answer = value.get("answer") if isinstance(value, dict) else None
    if answer_form == "direct":
        judged = value.get("answer_form") if isinstance(value, dict) else None
        answer_form = judged if judged in _DIRECT_FORMS else "direct"
    echoed = not verbatim and isinstance(answer, str) and _echoes_question(answer, request.question)
    if echoed and answer_form == "direct":
        logger.info("链路 %s | 直接回答 → 复述原问，返回澄清", request.rid)
        return clarification_question(request.processing_language), INTENT_CLARIFICATION
    usable = isinstance(answer, str) and answer.strip() and not echoed
    facts = value.get("history_facts") if isinstance(value, dict) else None
    # 只记能不能用、答案形式、字数和摘了几条事实，不记答案和事实原文（含用户隐私）。
    # 例：“链路 a1b2c3 | 直接回答 → 可用 | 形式=direct | 字数=6 | facts=1”。
    logger.info(
        "链路 %s | 直接回答 → %s | 形式=%s | 字数=%s | facts=%s",
        request.rid, "可用" if usable else "不可用", answer_form, len(answer.strip()) if usable else "-",
        len(facts) if isinstance(facts, list) else "-",
    )
    return (answer.strip() if usable else None), answer_form
