# websearch 模块；六步职责见同目录 README，原位置：service/router.py 的搜索分支及原结果过滤。
"""搜索参数校验；搜索结果实体过滤见 result_filter.py。"""

import logging

from aegis_pa.qa.capabilities.websearch.native.result_filter import normalize_required_entity_terms
from aegis_pa.qa.capabilities.websearch.native.schema import WebSearchParams
from aegis_pa.qa.capabilities.websearch.native.search_topics import SearchTopicPolicy

logger = logging.getLogger(__name__)


def _valid_resolved_question(value: object) -> bool:
    return bool(
        isinstance(value, str)
        and value.strip()
        and len(value.strip()) <= 2000
    )


def _valid_required_entity_terms(value: object) -> bool:
    """实体名称允许为空；非空时最多四个名称或别名。"""
    return bool(
        isinstance(value, list)
        and len(value) <= 4
        and all(
            isinstance(term, str)
            and term.strip()
            and len(term.strip()) <= 80
            for term in value
        )
    )


# 检查搜索主题、问题和实体名称是否完整，避免拿错误参数发起搜索。
def check(params: WebSearchParams, request) -> list[str]:
    errors = []
    topics = list(dict.fromkeys(params.search_topics))
    if topics != params.search_topics:
        logger.info("链路 %s | 搜索辅助参数去重 | field=search_topics", request.rid)
        params.search_topics = topics

    def add_error(code):
        if code not in errors:
            errors.append(code)

    try:
        SearchTopicPolicy.validate_topics(params.search_topics)
    except ValueError:
        add_error("search_topics_conflict")
    if not _valid_resolved_question(params.search_query) or len(params.search_query.strip()) > 400:
        add_error("search_query_conflict")
    if params.resolved_question is None:
        params.resolved_question = request.resolved_question
        if params.resolved_question is None and request.context_dependency != "follow_up":
            params.resolved_question = request.question
    if params.required_entity_terms is None and request.response_mode == "summary":
        params.required_entity_terms = []
    if not _valid_resolved_question(params.resolved_question):
        add_error("resolved_question_conflict")
    if not errors and params.required_entity_terms is not None:
        terms = normalize_required_entity_terms(params.required_entity_terms, params.resolved_question)
        if terms != params.required_entity_terms:
            logger.info("链路 %s | 搜索实体词整理 | before=%d after=%d",
                        request.rid, len(params.required_entity_terms), len(terms))
            params.required_entity_terms = terms
    if not _valid_required_entity_terms(params.required_entity_terms):
        add_error("required_entity_terms_conflict")
    # search_time、require_sources 是必填字段，缺失或类型不对已在 schema 解析时报 schema_validation_error，这里不再重复检查。

    if not errors:
        params.search_query = params.search_query.strip()
        params.resolved_question = params.resolved_question.strip()
        params.required_entity_terms = [term.strip() for term in params.required_entity_terms]
    return errors


# ①重填时沿用旧参数修正说明，模型只改本能力参数。
REPAIR_ERROR_HINTS = {
    'required_entity_terms_conflict': "required_entity_terms 必须是字符串数组；明确单一实体时填写其名称或别名，宽泛领域查询使用空数组。",
    'resolved_question_conflict': "resolved_question 必须是脱离历史也能理解的非空完整问题。",
    'search_query_conflict': "search_query 必须是一条 1‑400 字符的非空完整检索句；保留完整实体、型号、版本及所问属性，不输出数组或零散关键词。",
    'search_topics_conflict': "仅websearch必须提供search_topics：1～3个不同主题，general独占；合法值：" + ", ".join(SearchTopicPolicy.TOPICS),
}
