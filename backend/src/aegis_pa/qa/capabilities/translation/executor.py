# ③找出要翻译的材料并写出译文；模型输出不合格时传播 502。

from aegis_pa.qa.capabilities.base import ExecutionResult
from .with_history import _translate_with_history

# 由翻译一步从本轮原话（和历史）里找材料并翻译；找不到材料时得到一句反问，按处理语种请用户补充。
# 2026-10-22 阶段 C：无论有没有历史都走这一步。原来没历史时直接用 Router 写的译文，
# 有历史时 Router 的译文也会被这一步重写、等于白写，所以 Router 不再写译文。
async def run(params, request):
    answer, translated = await _translate_with_history(
        request.rid, request.question, request.history, params.target_language,
        request.processing_language, request.model_context,
    )
    language, form = (params.target_language, 'target_text_only') if translated else (request.processing_language, 'clarification')
    return ExecutionResult('model', 'router_model', {'answer': answer}, {
        'ready_answer': answer, 'answer_language': language, 'answer_form': form,
    })
