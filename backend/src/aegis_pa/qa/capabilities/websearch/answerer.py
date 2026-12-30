# 网页问答的“回答方式”接口。
# 每种回答方式是一个实现：native（我们自己的网页搜索流程）、perplexity（Perplexity Agent API）……
# 能力按配置 websearch.answerers 的顺序逐个尝试，前一个失败就换下一个，模版见 capability.py。
# 以后接新服务：新建子包写一个实现，在 _KNOWN 里登记名字，再改配置即可。

from abc import ABC, abstractmethod
from dataclasses import dataclass

from aegis_pa.qa.config import settings


@dataclass(frozen=True)
class AnswerOutcome:
    """一次尝试的结果。

    response 有值就是成功：最终响应（CapabilityResponse），或交给总调度处理的
    反问 / 不归我管（ParamsResult）、转交产品知识（Handoff）。
    response 为空就是失败，reason 写原因（如 429、timeout），模版据此换下一个回答方式。
    """

    response: object | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.response is not None


class WebSearchAnswerer(ABC):
    # 与配置 websearch.answerers 里的名字一致。
    name: str

    @abstractmethod
    async def answer(self, capability, request, history_review: str | None = None) -> AnswerOutcome:
        """回答一道网页问题。

        history_review：反问复核的结论，只有 native 用得到。
        """


def build_answerers() -> tuple[WebSearchAnswerer, ...]:
    """按配置顺序造出回答方式；配置不合法直接报错。"""
    from .native.answerer import NativeAnswerer
    from .perplexity.answerer import PerplexityAnswerer

    known = {cls.name: cls for cls in (NativeAnswerer, PerplexityAnswerer)}
    names = settings.answerer_order
    unknown = [name for name in names if name not in known]
    if unknown:
        raise ValueError(f"websearch.answerers 有不认识的回答方式：{unknown}，可选 {sorted(known)}")
    if len(set(names)) != len(names):
        raise ValueError(f"websearch.answerers 不能重复：{names}")
    # native 排最后：前面的都失败时，一定还有我们自己的流程兜底。
    if not names or names[-1] != "native" or names.count("native") != 1:
        raise ValueError(f"websearch.answerers 必须以 native 结尾：{names}")
    if "perplexity" in names and not settings.PERPLEXITY_API_KEY:
        raise ValueError("websearch.answerers 含 perplexity 时必须配置 perplexity.api_key")
    return tuple(known[name]() for name in names)
