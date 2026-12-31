# orchestrator 模块；六步职责见同目录 README，原位置：service/router.py 的总调度。
"""总调度输出；能力专属填参不进入 Router 合同。"""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from aegis_pa.qa.capabilities.chat.schema import ChatParams
from aegis_pa.qa.capabilities.knowledge_base.schema import KnowledgeBaseParams
from aegis_pa.qa.capabilities.translation.schema import TranslationParams


@dataclass(frozen=True, slots=True)
class AssistantHints:
    """Expose state, never account IDs, task goals or private evidence, to the router."""

    hotel_pending: bool = False
    hotel_previous: bool = False
    active_tasks: bool = False
    pending_kind: str = ""
    bound_meeting: bool = False


PersonalRead = Literal[
    "email", "calendar", "voice", "statistics", "history", "decisions", "open", "preferences"
]
BackgroundWork = Literal["compose_mail", "calendar_write", "research", "synthesis", "hotel_compare"]
AssistantCapability = (
    PersonalRead
    | BackgroundWork
    | Literal["memory", "memory_read", "memory_task", "meeting", "hotel", "payment", "alarm", "task_control", "task_status", "task_cancel", "task_continue"]
)


class Goal(BaseModel):
    """Only verbatim spans may be promoted to subrequests by the binder."""
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: BackgroundWork | PersonalRead | Literal["time", "weather"]
    source: str = Field(min_length=1, max_length=2000)
    relation: Literal["independent", "same_location", "conditional", "dependent"] = "independent"


class RouterDecision(BaseModel):
    """Router 唯一允许返回的严格对象；场景专用字段通过字段集合再做精确约束。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    # 当前问题对历史的依赖程度；只在请求带历史时出现：
    # standalone=完全不用历史，follow_up=要从历史补对象/地点/被指代项等才能看懂。
    context_dependency: Literal["standalone", "follow_up"] | None = None
    # 有历史时的第一步结论：历史能不能直接回答本轮问题。
    # true=能（如历史说25元一杯，问两杯多少）→ direct_answer 或翻译续接；false=不能（如“那北京呢”要查天气）→ 正常选路由。
    history_answerable: bool | None = None
    # Router 自报的意图；这里只检查它和 route、scope、topic 是否自洽。
    intent: Literal[
        "safety",
        "halliday_basic",
        "halliday_knowledge",
        "assistant_identity",
        "unsupported_private_action",
        "translation",
        "direct_answer",
        "clarification",
        "websearch",
        "weather",
        "time",
        "assistant",
    ]
    capability: AssistantCapability | None = None
    goals: list[Goal] | None = Field(default=None, min_length=1, max_length=6)
    # 答案依赖多新的信息；近期新闻必须是 recent，稳定直答不能伪装成实时查询。
    freshness: Literal["not_applicable", "stable", "current", "recent"]
    # Router 自报的数据依赖；这里只检查它是否符合当前 intent 的合同。
    data_dependency: Literal[
        "none",
        "public",
        "public_missing_parameter",
        "private_account",
        "device_location",
        "real_world_action",
    ]
    # Router 选择的执行能力；校验通过后 router.py 才能真正调用对应分支。
    route: Literal["knowledge", "model", "websearch", "weather", "time", "assistant"]

    # 知识库范围；只有安全、受限操作和通用边界使用 basic，其他场景必须省略。
    scope: KnowledgeBaseParams.model_fields["scope"].annotation | None = None
    # 仅安全、受限操作和通用服务边界选择固定 topic。
    basic_topic: str | None = None
    # 反问问句或翻译译文；直接回答不带（正文由 chat 作答一步写），只有反问复核判“历史够答”时由复核答案填入。
    answer: ChatParams.model_fields["answer"].annotation | None = None
    # Router 自报的答案语种；普通答复对齐 out_language，翻译对齐目标语种。
    answer_language: ChatParams.model_fields["answer_language"].annotation | None = None
    # 答案是直答、反问还是纯译文；这里只检查字段值，不理解答案正文。
    # 保持字符串诊断入口；具体答案形式由 Router 场景校验，错误码仍是 answer_form_conflict。
    answer_form: str | None = None
    # 显式翻译的目标语种；通过后成为答案的有效输出语种。
    target_language: TranslationParams.model_fields["target_language"].annotation | None = None
    # 脱离历史也能理解的本轮请求，用于追问交接。
    resolved_question: str | None = None
    # 只有普通 websearch 输出：问题复杂度，给 Perplexity 选档位。
    # low=同时比较多个对象、一句话问几件事、汇总多来源新闻或列表；fast=其他所有网页问题。
    search_effort: Literal["fast", "low"] | None = None
