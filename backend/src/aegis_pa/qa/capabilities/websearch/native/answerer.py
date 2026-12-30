from aegis_pa.qa.capabilities.base import Capability
from ..answerer import AnswerOutcome, WebSearchAnswerer


class NativeAnswerer(WebSearchAnswerer):
    name = "native"

    async def answer(self, capability, request, history_review=None) -> AnswerOutcome:
        # 使用基础能力填参，随后由 capability.run 执行搜索和作答。
        response = await Capability.answer(capability, request, history_review)
        return AnswerOutcome(response=response)
