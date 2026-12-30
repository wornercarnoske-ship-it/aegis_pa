# 能力接口：①填参、②校验、③执行、④总结、公共收尾。
# 数据结构来自能力化设计第 5 节；只接受已由总调度完成安全判断的内部请求。
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ValidationError

from aegis_pa.qa.service.model_gateway import ModelCallContext, ModelContentError


@dataclass(frozen=True)
class CapabilityRequest:
    question: str
    history: list[dict[str, str]]
    processing_language: str
    response_mode: Literal["raw", "summary"]
    provider: str | None
    websearch_need_url: bool
    now: datetime
    user_id: str | None
    longitude: float | None
    latitude: float | None
    timezone: str | None
    model_context: ModelCallContext | None
    rid: str
    resolved_question: str | None = None
    context_dependency: str | None = None
    started: float = 0.0
    finish_question: str | None = None
    params_attempt: int = 1
    force_local_protection: bool = False
    # 填参能不能回 not_mine（不归我管）。第一次选路允许；已经退回 Router 重选过一次后为 False，
    # 能力必须填参数或反问，不能再推回去（否则会因“两次不归我管”直接 502）。
    allow_not_mine: bool = True
    # Router 判断的网页问题难度：fast（单一事实）或 low（多对象对比、一句话问几件事、汇总类），
    # 只给 Perplexity 选档位用；没有时按 fast。
    search_effort: str | None = None
    router_intent: str | None = None

    @property
    def task_question(self) -> str:
        return self.resolved_question or self.question


@dataclass(frozen=True)
class ParamsResult:
    kind: Literal["params", "clarification", "not_mine"]
    params: BaseModel | None = None
    answer: str | None = None


@dataclass(frozen=True)
class ExecutionResult:
    route: str
    source: str
    data: Any
    summary_options: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SummaryResult:
    answer: str | None = None
    answer_language: str | None = None
    answer_form: str | None = None
    fixed_answer: bool = False
    protected: dict[str, str] = field(default_factory=dict)
    post_checks: tuple[Callable[[str], str | None], ...] = ()
    degraded_reason: str | None = None
    hide_sources: bool = False
    answer_transform: Callable[[str], str] | None = None
    final_transform: Callable[[str], str] | None = None
    fallback_answer: str | None = None
    translate: bool | None = None


@dataclass(frozen=True)
class Postprocess:
    translate: bool = True
    protected_terms: tuple[str, ...] = ()


@dataclass(frozen=True)
class CapabilityResponse:
    response_mode: str
    out_language: str
    route: str
    source: str
    answer: str | None
    data: Any
    degraded: bool = False
    degraded_reason: str | None = None

    # 对外仍省略未发生的降级字段，避免把内部默认值变成接口改动。
    def to_dict(self) -> dict:
        result = {key: getattr(self, key) for key in (
            "response_mode", "out_language", "route", "source", "answer", "data",
        )}
        if self.degraded_reason:
            result["degraded_reason"] = self.degraded_reason
        if self.degraded:
            result["degraded"] = True
        return result


@dataclass(frozen=True)
class Handoff:
    # 转交给哪个意图的能力、带哪些参数；现在只有网页搜索发现是 Halliday 产品问题时转给产品问答。
    intent: str
    params: dict


class Capability(ABC):
    name: str
    description: str
    intents: frozenset[str]
    params_prompt_file: Path | None = None
    params_schema: type[BaseModel]
    summary_prompt_file: Path | None = None
    # 只在答案明确异语时翻译；超长内容完整交付。
    postprocess: Postprocess = Postprocess()

    # 检查处理这道问题所需的信息是否齐全、能否使用。
    @abstractmethod
    def validate(self, params, request) -> list[str]: ...

    # 实际查询资料或完成任务，由具体功能实现。
    @abstractmethod
    async def execute(self, params, request) -> ExecutionResult | Handoff: ...

    # 把查到的结果写成用户能读的答案，由具体功能实现。
    @abstractmethod
    async def summarize(self, result, request) -> SummaryResult: ...

    # 先让模型补齐查询信息，再处理任务；缺信息或分错功能时交回总控。
    # 输入：request；history_review 是反问复核的结论，有值时交给填参模型（见 pipeline 的 _review_params_clarification）。
    # 返回：最终响应；或 ParamsResult（反问 / 不归我管，交回总调度处理）；或 Handoff（转交别的能力）。
    async def answer(self, request, history_review: str | None = None) -> CapabilityResponse | ParamsResult | Handoff:
        from aegis_pa.qa.capabilities.common.model_steps import fill_params
        filled = await fill_params(self, request, history_review)
        if filled.kind != "params":
            return filled
        # 参数已由能力补全后再记长度；Router 阶段不再持有搜索的完整问题。
        if request.history:
            import logging
            resolved = getattr(filled.params, "resolved_question", None)
            logging.getLogger(__name__).info(
                "链路 %s | 历史依赖 | context_dependency=%s resolved_question_len=%s",
                request.rid, request.context_dependency, len(resolved) if resolved else "-",
            )
        # params_attempt=2：填参阶段已经确认过一次语义（如日期差），run() 里再校验时不要求重复确认。
        return await self.run(filled.params, replace(request, params_attempt=2))

    # 先检查已有信息，再处理任务，最后整理答案和回复语言。
    # 用在 Router 已给参数的能力（chat、translation、halliday、knowledge_base），以及 answer() 填完参数之后。
    # 返回：最终响应；③执行时发现要转交别的能力，返回 Handoff 交给总调度。
    # raw 模式照常执行业务，只跳过总结，答案留空、数据原样返回。
    async def run(self, params, request) -> CapabilityResponse | Handoff:
        from aegis_pa.qa.capabilities.common.postprocess import finish

        # 这里只运行当前选中的一个能力：self 是聊天能力，就调用聊天自己的 validate、execute、summarize。
        # params 是本次任务的参数；request 带着用户问题、历史、输出语言等请求信息。

        # 1. 检查参数格式：把字典转成本能力的参数对象；缺必填字段、类型不对就报错。
        try:
            parsed = params if isinstance(params, self.params_schema) else self.params_schema.model_validate(params)
        except ValidationError as exc:
            raise ModelContentError(f"{self.name} 参数不符合结构合同") from exc

        # 2. validate：检查参数能不能用于这次任务；返回空列表表示通过，有错误就停止。
        errors = self.validate(parsed, request)
        if errors:
            raise ModelContentError(f"{self.name} 参数校验失败：{','.join(errors)}")

        # 3. execute：真正完成当前能力的任务，得到资料或已经写好的答案。
        # chat 让模型作答；translation 找原文并翻译；halliday 读产品资料后让模型回答；
        # knowledge_base 取审核答案或固定提示；timeweather 查时间天气；websearch 查询网页。
        execution = await self.execute(parsed, request)
        if isinstance(execution, Handoff):
            # 当前能力发现应由别的能力处理，交回总调度转交，不继续总结和翻译。
            return execution

        # 4. execution.data 是执行得到的资料或结果；summary_options 是执行时附带的后续处理信息。
        # summary_options 可带 ready_answer（现成正文）、answer_language（正文语种）、finish_question 等；
        # 它是 execute 附带的字典，不是 summarize 返回的 SummaryResult；读取它不会调用模型。
        # 这里仅取 finish_question（供后续回答使用的完整问题），没有新值就沿用请求中已有的值。
        finish_question = execution.summary_options.get("finish_question") or request.finish_question or request.task_question
        request = replace(request, finish_question=finish_question)

        # 5. summarize：让当前能力准备正文和处理要求，返回 SummaryResult；不一定调用总结模型。
        # chat、translation、halliday、knowledge_base 通常取现成正文；天气可用程序拼句，
        # 网页和天气还没有正文时才调用总结模型。结果同时说明哪些文字必须保留等。
        # raw 模式跳过这一步，不生成 summary 正文，只把已有的失败原因传下去。
        summary = await self.summarize(execution, request) if request.response_mode == "summary" else SummaryResult(
            degraded_reason=execution.summary_options.get("degraded_reason"),
        )

        # 6. finish：共用的最后处理；接收正文、处理要求、执行结果，以及本能力的默认翻译设置。
        # 本地检查语种，明确异语才翻译，最多两次；成品译文、固定答案等直接交付。
        # 最后组装 answer、data、route、source 等响应字段；summary 模式没有可用正文时给出失败提示。
        result = await finish(summary, execution, request, postprocess=self.postprocess)
        # 把响应字段装进统一的返回对象，交回总调度。
        return CapabilityResponse(**result)
