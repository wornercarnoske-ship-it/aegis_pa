# ②产品入口与选类别结果分开定义。原位置：service/router.py；保留原分支和失败行为。

from pydantic import BaseModel, ConfigDict, Field
class HallidayParams(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    # 本轮要回答的问题：Router 选产品时是用户原话；网页搜索转交过来时是搜索能力补全后的问题。
    # 追问的补全由选类步骤结合历史完成（2026-10-22 起 Router 不再写 resolved_question）。
    question: str = Field(min_length=1)
    identity: bool = False
class TopicSelection(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    knowledge_topics: list[str] = Field(min_length=1, max_length=3)
    knowledge_terms: list[str] = Field(min_length=1, max_length=5)
