# ③处理历史中的文字材料。原位置：service/router.py；保留原分支和失败行为。

import json
import logging
from pathlib import Path
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.capabilities.common.model_steps import model_kwargs as _model_kwargs
from aegis_pa.qa.capabilities.common.answer_text import _echoes_question
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelCallContext, ModelContentError
logger = logging.getLogger(__name__)
TRANSLATION_WITH_HISTORY_PROMPT = load_prompt(Path(__file__).parent / 'prompts/with_history.md')
# 从当前问题和历史中找出要翻译的材料；误把修改指令当成材料时，再问模型一次。
async def _translate_with_history(
    rid: str,
    query: str,
    history: list[dict[str, str]],
    target_language: str,
    reply_language: str,
    model_context: ModelCallContext | None = None,
    *,
    retry_feedback: str | None = None,
) -> tuple[str, bool]:
    """有历史的翻译请求单独再问一次模型：先判断要翻译哪段，再按本轮要求翻译或修改。

    Router 一次调用里既要选路由又要自己找材料，实测 Qwen 会把“翻译成英文”这句指令本身
    当材料翻译；拆成只做这一件事的小提示词后能稳定选对。
    这里给全部历史（最多 5 轮，问题和回答都给），而不只是上一轮回答：
    2026-10-15 多轮评测里，材料常在用户更早的原话或更早的译文版本里
    （如“把我的原文翻英文”“还是原来那天”），只给上一轮回答必然选错。
    material_from：instruction=材料在本轮原话里，history=材料来自历史某轮的问题或回答，
    none=历史里根本没有可翻译的内容（如上一轮只是 AI 在索要原文），或用户只说“改一下”没说怎么改，
    此时模型用 reply_language 写一句反问放在 reply 里（请用户提供内容，或问想怎么改）。返回 (文本, 是否译文)，调用方据此决定按译文还是按反问输出。
    """
    response = await model_gateway.acompletion(
        **_model_kwargs(
            [
                {"role": "system", "content": TRANSLATION_WITH_HISTORY_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "instruction": query,
                            # 从旧到新的 [{question, answer}]，与 Router 收到的历史同一份。
                            "history": history,
                            "target_language": target_language,
                            # 输出 none（缺内容或缺修改方向）时反问用的语种，即本次请求的处理语种。
                            "reply_language": reply_language,
                            # 只在重问时出现：说明上次哪里错了。
                            **({"previous_error": retry_feedback} if retry_feedback else {}),
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            scene="translation_with_history_system",
            out_language=target_language,
            context=model_context,
        ),
        response_format={"type": "json_object"},
    )
    try:
        payload = json.loads(response.choices[0].message.content or "")
    except json.JSONDecodeError as exc:
        raise ModelContentError("历史翻译模型返回的不是 JSON") from exc
    material_from = payload.get("material_from") if isinstance(payload, dict) else None
    # none 时正文在 reply（请用户提供内容的反问），其余情况在 translation（译文）。
    text = payload.get("reply" if material_from == "none" else "translation") if isinstance(payload, dict) else None
    if material_from not in {"instruction", "history", "none"} or not isinstance(text, str) or not text.strip():
        raise ModelContentError("历史翻译模型返回内容不符合合同")
    # 只记材料来源和字数，不记原文和译文。
    logger.info(
        "链路 %s | 历史翻译 → material_from=%s | 译文字数=%s", rid, material_from, len(text.strip()),
    )
    # 结果和本轮指令一模一样（如“Go back to the original day.”），等于把指令本身当材料“翻译”了，
    # 什么也没做；带上错误说明重问一次，第二次不再检查，避免无限重试。
    # 不看 material_from：实测模型会报 material_from=history，却仍输出指令原文。
    if retry_feedback is None and material_from != "none" and _echoes_question(text, query):
        logger.info("链路 %s | 历史翻译 → 结果与指令相同，重问一次", rid)
        return await _translate_with_history(
            rid, query, history, target_language, reply_language, model_context,
            retry_feedback=(
                "上次把 instruction 本身当成了材料，结果和 instruction 一模一样。instruction 是修改或恢复要求，"
                "不是材料；请从 history 里找要翻译或修改的那段内容。"
            ),
        )
    return text.strip(), material_from != "none"
