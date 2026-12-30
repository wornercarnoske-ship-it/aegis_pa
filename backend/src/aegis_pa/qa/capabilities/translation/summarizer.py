# ④译文是终态，缺材料时按处理语种反问。原位置：service/router.py；保留原分支和失败行为。

from aegis_pa.qa.capabilities.base import SummaryResult
# 已完成的译文直接交付；缺少材料时，让补充材料的反问使用用户的语种。
async def summarize(result, request):
    options = result.summary_options
    terminal = options['answer_form'] == 'target_text_only'
    return SummaryResult(answer=options['ready_answer'], answer_language=options['answer_language'],
        answer_form=options['answer_form'], fixed_answer=terminal, translate=not terminal)
