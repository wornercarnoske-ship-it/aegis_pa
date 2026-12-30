# ②知识库参数：只查 basic 固定答复（安全关怀、敏感拒答、受限操作）。
# 2026-10-22 起 public_timely 不再查知识库，改为网页搜索能力的高可信搜索。

from typing import Literal
from pydantic import BaseModel, ConfigDict
class KnowledgeBaseParams(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    scope: Literal['basic']
    topic: str | None = None
    language: str
