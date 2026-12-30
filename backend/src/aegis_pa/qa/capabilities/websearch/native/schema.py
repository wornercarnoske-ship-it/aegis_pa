# websearch 模块；六步职责见同目录 README，原位置：service/router.py 的搜索分支及原结果过滤。
"""网页搜索能力的独立参数合同。"""

from pydantic import BaseModel, ConfigDict

from aegis_pa.qa.capabilities.websearch.native.search_time import SearchTime


class WebSearchParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    search_query: str
    resolved_question: str | None = None
    required_entity_terms: list[str] | None = None
    search_topics: list[str]
    search_time: SearchTime
    require_sources: bool
    answer_url: bool = False
