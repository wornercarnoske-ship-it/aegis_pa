# websearch 能力总装。
# 模版流程（_answer_in_order）：按配置 websearch.answerers 的顺序逐个尝试回答方式，成功就返回，失败换下一个：
#   perplexity/ → Perplexity Agent API 一步完成搜索和作答
#   native/     → 我们自己的流程：填参 → 校验 → 搜索 → 证据作答 → 公共收尾（下面的 validate/execute/summarize）
import logging
from pathlib import Path

from aegis_pa.qa.capabilities.base import Capability, Postprocess
from aegis_pa.qa.service.model_gateway import ModelContentError
from .answerer import build_answerers
from .native.schema import WebSearchParams
from .native import validation, executor, summarizer

logger = logging.getLogger(__name__)


class WebSearchCapability(Capability):
    name = 'websearch'
    description = 'websearch' + '问答能力'
    intents = frozenset({"websearch"})
    params_repair_hints = validation.REPAIR_ERROR_HINTS
    params_schema = WebSearchParams
    params_prompt_file = Path(__file__).parent / "native/prompts/params.md"
    summary_prompt_file = Path(__file__).parent / 'native/prompts/summary.md'
    # native 的公共收尾只翻译明确异语；固定答案与显式译文直出。Perplexity 的答案不进公共收尾。
    postprocess = Postprocess(translate=True, protected_terms=())

    # websearch 的入口（总调度调 answer）。
    # history_review 有值说明是反问复核后重填：前面已经走到过 native，只走 native。
    async def answer(self, request, history_review=None):
        return await self._answer_in_order(request, history_review)

    # 模版流程：按顺序尝试每个回答方式；native 排最后，它的结果（含报错）原样交回。
    async def _answer_in_order(self, request, history_review=None):
        for answerer in build_answerers():
            if history_review is not None and answerer.name != "native":
                continue
            outcome = await answerer.answer(self, request, history_review)
            if outcome.ok:
                return outcome.response
            logger.warning("链路 %s | 网页回答切换 | %s 未给出答案 reason=%s",
                           request.rid, answerer.name, outcome.reason)
        # 配置保证 native 排最后，正常走不到这里。
        raise ModelContentError("所有网页回答方式都没有给出答案")

    # ---- 以下是 native 流程的三步，由父类 Capability.run() 调用 ----

    # 检查要搜索的主题、问题和对象是否写完整，列出需要修正的地方。
    def validate(self, params, request):
        return validation.check(params, request)

    # 按问题、时间和来源要求搜索网页，并过滤不符合查询对象的结果。
    async def execute(self, params, request):
        return await executor.run(params, request)

    # 把搜索结果交给总结步骤，生成用户能直接阅读的答案。
    async def summarize(self, result, request):
        return await summarizer.summarize(result, request)
