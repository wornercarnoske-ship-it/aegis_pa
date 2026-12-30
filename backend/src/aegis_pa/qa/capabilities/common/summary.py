# common 模块；六步职责见同目录 README，原位置：service/router.py 的公共收尾、文本和语种工具。
"""能力总结的公共模型调用，不参与能力选择或事实计算。"""

import json

from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelCallContext, ModelContentError
from aegis_pa.qa.capabilities.common.model_steps import _model_kwargs
from aegis_pa.qa.capabilities.common.answer_text import answer_char_limit

def _summary_model_input(
    query: str,
    data,
    target_language: str,
    current_date: str | None = None,
    *,
    original_question: str | None = None,
) -> str:
    """构造摘要模型实际收到的 user 消息。

    original_question 只在追问时出现（用户原话，供核对补全后的问题），没传就和以前完全一样。
    调试日志构造这份内容时不传它，避免把用户原话打进日志。
    """
    return json.dumps(
        {
            "target_language": target_language,
            "max_chars": answer_char_limit(target_language),
            "question": query,
            **({"original_question": original_question} if original_question else {}),
            "data": data,
            **({"current_date": current_date} if current_date else {}),
        },
        ensure_ascii=False,
    )


# 把问题和查到的资料交给模型写成短答，并拒绝空答案。
async def _summarize(
    query: str,
    data,
    target_language: str,
    model_context: ModelCallContext | None = None,
    system_prompt: str = "",
    current_date: str | None = None,
    *,
    original_question: str | None = None,
    scene: str = "websearch_summary_system",
) -> str:
    """使用能力指定的提示词和 scene 生成非空总结。"""
    response = await model_gateway.acompletion(
        **_model_kwargs(
            [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    # 追问时的用户原话一路传到这里才真正进入模型输入。
                    "content": _summary_model_input(
                        query, data, target_language, current_date,
                        original_question=original_question,
                    ),
                },
            ],
            scene=scene,
            out_language=target_language,
            context=model_context,
        )
    )
    answer = response.choices[0].message.content
    if not isinstance(answer, str) or not answer.strip():
        raise ModelContentError("摘要模型返回空内容")
    return answer.strip()


summary_model_input = _summary_model_input
summarize_with_model = _summarize
