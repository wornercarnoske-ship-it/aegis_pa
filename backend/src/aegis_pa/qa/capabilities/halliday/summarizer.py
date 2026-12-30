# ④使用产品执行生成的答案，由公共收尾统一判断语种。原位置：service/router.py；保留原分支和失败行为。

from aegis_pa.qa.capabilities.base import SummaryResult
# 保留产品答案和原始事实，交给公共步骤按需翻译，不压缩内容。
async def summarize(result, request):
    options = result.summary_options
    return SummaryResult(answer=options.get('ready_answer'), answer_language=options.get('answer_language'),
        fixed_answer=result.source == 'basic_unavailable',
        degraded_reason=options.get('degraded_reason'))
