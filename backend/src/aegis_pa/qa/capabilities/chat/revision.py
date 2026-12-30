# ③处理历史中的文字材料。原位置：service/router.py；保留原分支和失败行为。

import json
import logging
from pathlib import Path
from aegis_pa.qa.language import normalize_language
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.capabilities.common.model_steps import model_kwargs as _model_kwargs
from aegis_pa.qa.capabilities.common.answer_text import _echoes_question
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelCallContext
logger = logging.getLogger(__name__)
REVISION_PROMPT = load_prompt(Path(__file__).parent / 'prompts/revision.md')
# 结合最近的对话修改用户指定的文字，改写结果不能用时保留原答案。
async def _revise_with_history(
    rid: str,
    query: str,
    history: list[dict[str, str]],
    reply_language: str,
    model_context: ModelCallContext | None,
) -> tuple[str, str | None] | None:
    """Router 判定本轮是在改上一版文字（answer_form=revision）时，单独写改好的完整成品。

    例：历史 AI 写了“我已经到枫桥旅店，住在506房间，别担心。”，本轮“房号别写，其他留着”
    → “我已经到枫桥旅店，别担心。”。Router 一次调用里顺手写的答案常常没改、只确认或改错版本。
    返回 (成品, 成品语种)；语种不是合法 ll-RR 时为 None，按处理语种对待。
    返回 None 表示改写结果不能用（不是 JSON、为空，或只是复述了用户的修改要求），调用方退回 Router 的答案。
    """
    response = await model_gateway.acompletion(
        **_model_kwargs(
            [
                {"role": "system", "content": REVISION_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        # 与 Router 收到的历史同一份（最近 5 轮）。
                        {"history": history[-5:], "question": query, "reply_language": reply_language},
                        ensure_ascii=False,
                    ),
                },
            ],
            scene="revision_system",
            out_language=reply_language,
            context=model_context,
        ),
        response_format={"type": "json_object"},
    )
    try:
        payload = json.loads(response.choices[0].message.content or "")
    except json.JSONDecodeError:
        payload = None
    text = payload.get("text") if isinstance(payload, dict) else None
    usable = isinstance(text, str) and text.strip() and not _echoes_question(text, query)
    # 只记能不能用和字数，不记成品原文。
    logger.info(
        "链路 %s | 改写成品 → %s | 字数=%s",
        rid, "可用" if usable else "不可用，用 Router 原答案", len(text.strip()) if usable else "-",
    )
    if not usable:
        return None
    try:
        language = normalize_language(payload.get("language"))
    except ValueError:
        language = None
    return text.strip(), language
