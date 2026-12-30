# 翻译入口参数，属于②结构校验。

from pydantic import BaseModel, ConfigDict
class TranslationParams(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    # 用户要求的目标语种（ll-RR，如 ja-JP）；译文由翻译一步写，Router 不再给译文。
    target_language: str
