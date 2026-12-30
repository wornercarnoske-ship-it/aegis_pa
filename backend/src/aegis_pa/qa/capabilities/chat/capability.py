# chat 能力的六步总装；参数、执行、总结分别由同目录模块负责。
from aegis_pa.qa.capabilities.base import Capability, Postprocess
from .schema import ChatParams
from . import validation, executor, summarizer

class ChatCapability(Capability):
    name = 'chat'
    description = 'chat' + '问答能力'
    intents = frozenset({'clarification', 'direct_answer'})
    params_schema = ChatParams
    params_prompt_file = None
    summary_prompt_file = None
    # 公共收尾只翻译明确异语；固定答案与显式译文直出，超长保留全文。
    postprocess = Postprocess(translate=True, protected_terms=())

    # 检查答案的语种是否使用规定的写法。
    def validate(self, params, request):
        return validation.check(params, request)

    # 有答案就接着用；修改旧文时调用改写模型，没有正文时调用作答模型。
    async def execute(self, params, request):
        return await executor.run(params, request)

    # 给医疗答复保留必要提醒，并确定是否可按成品直接交付。
    async def summarize(self, result, request):
        return await summarizer.summarize(result, request)
