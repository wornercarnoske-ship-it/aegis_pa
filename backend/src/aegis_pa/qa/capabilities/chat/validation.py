# ②校验语种，保持 Router 可信交接边界。原位置：service/router.py；保留原分支和失败行为。

from aegis_pa.qa.language import normalize_language
# 带了现成答案时，检查它的语种写法规范（如 zh-CN）；没带答案时由作答一步按处理语种写，不用检查。
def check(params, request):
    if params.answer_language is None:
        return ['answer_language_conflict'] if params.answer is not None else []
    try:
        language = normalize_language(params.answer_language)
    except ValueError:
        return ['answer_language_conflict']
    if language != params.answer_language:
        return ['answer_language_conflict']
    return []
