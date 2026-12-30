# ④审核答案直接使用，只有 basic 同语种免翻译。原位置：service/router.py；保留原分支和失败行为。

from aegis_pa.qa.capabilities.base import SummaryResult
# 直接使用审核答案，同语种的基础答复和固定提示无需再次翻译。
async def summarize(result, request):
    options = result.summary_options
    language = options.get('answer_language')
    fixed = result.source in {'safety_fallback','unsupported_fallback','sensitive_fallback',
        'basic_invalid_args','basic_unavailable','public_invalid_args','public_unavailable'}
    fixed = (fixed or (result.source == 'kb_entry' and result.data.get('scope') == 'basic')) and language == request.processing_language
    return SummaryResult(answer=options.get('ready_answer'), answer_language=language, fixed_answer=fixed)
