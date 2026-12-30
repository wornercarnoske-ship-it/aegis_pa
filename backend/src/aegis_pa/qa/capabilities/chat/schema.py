# 聊天入口参数，属于②结构校验。原位置：service/router.py；保留原分支和失败行为。

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
class ChatParams(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    # 已经写好的答案：反问复核判“历史够答”时复核写的，或填参步骤（天气、搜索）写好的反问问句。
    # 普通直接回答和 Router 选的反问不带，由 chat 的作答一步（answer.py）写；带了就不再调模型。
    answer: str | None = Field(default=None, min_length=1)
    # 已有答案的语种；没有现成答案时不带，作答一步按处理语种写。
    answer_language: str | None = None
    answer_form: Literal[
        'direct', 'medical_reference', 'medical_emergency', 'revision', 'verbatim',
        'clarification', 'intent_clarification',
    ]
    # Router 第一步判定“历史能直接回答本轮问题”；作答一步据此先摘历史事实、写结论再作答。
    history_answerable: bool = False
