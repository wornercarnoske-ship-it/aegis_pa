# knowledge_base 能力的六步总装；参数、执行、总结分别由同目录模块负责。
from aegis_pa.qa.capabilities.base import Capability, Postprocess
from .schema import KnowledgeBaseParams
from . import validation, executor, summarizer

class KnowledgeBaseCapability(Capability):
    name = 'knowledge_base'
    description = 'knowledge_base' + '问答能力'
    intents = frozenset({'halliday_basic', 'unsupported_private_action', 'safety'})
    params_schema = KnowledgeBaseParams
    params_prompt_file = None
    summary_prompt_file = None
    # 公共收尾只翻译明确异语；固定答案与显式译文直出，超长保留全文。
    postprocess = Postprocess(translate=True, protected_terms=())

    # 固定答复的错误参数留给查询步骤处理，这里不拦。
    def validate(self, params, request):
        return validation.check(params, request)

    # 查询 basic 固定答复，查不到时用代码内置兜底文案。
    async def execute(self, params, request):
        return await executor.run(params, request)

    # 取出知识库答案，并判断同语种的固定答复是否可以直接使用。
    async def summarize(self, result, request):
        return await summarizer.summarize(result, request)
