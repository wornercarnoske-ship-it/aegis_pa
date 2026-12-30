# _template 模块；六步职责见同目录 README，原位置：设计文档中的能力模板，不注册不运行。
"""替换为本能力实际参数；同一模型用于填参和工具描述。"""
from pydantic import BaseModel, ConfigDict, Field


class TemplateParams(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    subject: str = Field(min_length=1, max_length=2000)
