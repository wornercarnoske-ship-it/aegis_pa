# 有历史时复核反问，属于总调度。原位置：service/router.py；保留原分支和失败行为。

import json
import logging
from pathlib import Path
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.capabilities.common.model_steps import model_kwargs as _model_kwargs
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelCallContext, ModelContentError
logger = logging.getLogger(__name__)
CLARIFICATION_REVIEW_PROMPT = load_prompt(Path(__file__).parent / 'prompts/clarification_review.md')
# 再问模型：前面的对话能不能直接回答，还是需要查询或追问。
async def _review_clarification(
    rid: str,
    query: str,
    history: list[dict[str, str]],
    reply_language: str,
    model_context: ModelCallContext | None,
) -> tuple[str, str]:
    """有历史时 Router 判成反问，再单独问一次：历史够不够直接回答？

    返回 (结论, 答案)：
    answer=历史加常识就能答（答案是复核写的回答）；
    lookup=对象已能从历史确定，但要查外部信息（如 A 店几点关门），答案为空；
    clarify=历史里确实有两个以上候选分不清（如历史有 A 店和 B 店，问“那家几点关门”），保留原反问。
    """
    response = await model_gateway.acompletion(
        **_model_kwargs(
            [
                {"role": "system", "content": CLARIFICATION_REVIEW_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        # 与 Router 收到的历史同一份（最近 5 轮）。
                        {"history": history[-5:], "question": query, "reply_language": reply_language},
                        ensure_ascii=False,
                    ),
                },
            ],
            scene="clarification_review_system",
            out_language=reply_language,
            context=model_context,
        ),
        response_format={"type": "json_object"},
    )
    try:
        payload = json.loads(response.choices[0].message.content or "")
    except json.JSONDecodeError as exc:
        raise ModelContentError("反问复核模型返回的不是 JSON") from exc
    review = payload.get("decision") if isinstance(payload, dict) else None
    answer = payload.get("answer") if isinstance(payload, dict) else None
    if review not in {"answer", "lookup", "clarify"} or (
        review == "answer" and (not isinstance(answer, str) or not answer.strip())
    ):
        raise ModelContentError("反问复核模型返回内容不符合合同")
    # 只记结论和字数，不记答案原文。
    logger.info(
        "链路 %s | 反问复核 → %s | 答案字数=%s",
        rid, review, len(answer.strip()) if review == "answer" else "-",
    )
    return review, answer.strip() if review in {"answer", "clarify"} and isinstance(answer, str) else ""
