# ②校验目标语种写法，保持 Router 可信交接边界。

from aegis_pa.qa.language import normalize_language
# 目标语种必须是规范的 ll-RR（如 ja-JP），否则翻译一步不知道该写成哪种语言。
def check(params, request):
    try:
        language = normalize_language(params.target_language)
    except ValueError:
        return ['translation_language_conflict']
    if language != params.target_language:
        return ['translation_language_conflict']
    return []
