# translation 能力的六步总装；参数、执行、总结分别由同目录模块负责。
from aegis_pa.qa.capabilities.base import Capability, Postprocess
from .schema import TranslationParams
from . import validation, executor, summarizer

class TranslationCapability(Capability):
    name = 'translation'
    description = 'translation' + '问答能力'
    intents = frozenset({'translation'})
    params_schema = TranslationParams
    params_prompt_file = None
    summary_prompt_file = None
    # 公共收尾只翻译明确异语；固定答案与显式译文直出，超长保留全文。
    postprocess = Postprocess(translate=False, protected_terms=())

    # 检查目标语种是否使用规范写法，例如 ja-JP；这里不检查译文正文。
    def validate(self, params, request):
        return validation.check(params, request)

    # 从本轮原话和历史中找原文并翻译，缺少原文就请用户补充。
    async def execute(self, params, request):
        return await executor.run(params, request)

    # 保留已经完成的译文，避免再次翻译；缺材料时准备反问。
    async def summarize(self, result, request):
        return await summarizer.summarize(result, request)
