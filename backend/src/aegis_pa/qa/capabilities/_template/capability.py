# _template 模块；六步职责见同目录 README，原位置：设计文档中的能力模板，不注册不运行。
"""复制后实现的能力总装；模板不登记、不执行。"""
from pathlib import Path

from aegis_pa.qa.capabilities.base import Capability, Postprocess
from .schema import TemplateParams
from . import executor, summarizer, validation


class TemplateCapability(Capability):
    name = 'template'
    description = '替换为本能力的一句话说明'
    intents = frozenset({'template_intent'})
    params_schema = TemplateParams
    params_prompt_file = Path(__file__).parent / 'prompts/params.md'
    summary_prompt_file = Path(__file__).parent / 'prompts/summary.md'
    # 公共收尾只翻译明确异语；固定答案与显式译文直出，超长保留全文。
    postprocess = Postprocess(translate=True, protected_terms=())

    def validate(self, params, request):
        return validation.check(params, request)

    async def execute(self, params, request):
        return await executor.run(params, request)

    async def summarize(self, result, request):
        return await summarizer.summarize(result, request)
