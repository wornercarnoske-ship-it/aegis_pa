# halliday 能力的六步总装；参数、执行、总结分别由同目录模块负责。
from pathlib import Path
from aegis_pa.qa.capabilities.base import Capability, Postprocess
from .schema import HallidayParams
from . import validation, executor, summarizer

class HallidayCapability(Capability):
    name = 'halliday'
    description = 'halliday' + '问答能力'
    intents = frozenset({'assistant_identity', 'halliday_knowledge'})
    params_schema = HallidayParams
    params_prompt_file = None
    summary_prompt_file = Path(__file__).parent / 'prompts/answer.md'
    # 公共收尾只翻译明确异语；固定答案与显式译文直出，超长保留全文。
    postprocess = Postprocess(translate=True, protected_terms=('Halliday',))

    # 先检查产品问题是否为空，避免把空问题交给回答模型。
    def validate(self, params, request):
        return validation.check(params, request)

    # 查找相关产品资料，再根据资料生成产品或助手身份的回答。
    async def execute(self, params, request):
        return await executor.run(params, request)

    # 使用已经生成的产品答案，并保留忠实翻译、不压缩的要求。
    async def summarize(self, result, request):
        return await summarizer.summarize(result, request)
