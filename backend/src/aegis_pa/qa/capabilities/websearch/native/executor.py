# 执行网页搜索并准备交给摘要步骤的证据。

import json
import logging
import re
import time
from types import SimpleNamespace
from datetime import datetime
from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.base import ExecutionResult, Handoff
from aegis_pa.qa.orchestrator.ownership import ownership_override_reason
from aegis_pa.qa.orchestrator.trace import _node
from aegis_pa.qa.service.stream_events import emit_status
from .service import web_search
from .search_time import resolve_search_time
from .search_topics import SearchTopicPolicy
from .result_filter import WebSearchValidation
from .evidence import pack_evidence
logger = logging.getLogger(__name__)
_RECENT_NEWS_EMPTY_ANSWERS = {
    "zh-CN": "暂未查到近三天内与该主题相关的可靠新消息。",
    "en-US": "I couldn't find reliable news about this topic from the past three days.",
    "ja-JP": "このテーマについて、過去3日間の信頼できる新しい情報は見つかりませんでした。",
    "es-US": "No encontré noticias confiables sobre este tema de los últimos tres días.",
}

def _with_latest_year(search_query: str, search_period: dict | None) -> str:
    """问“最新”时，检索词里没写年份就补上当前年份。

    实测同一句 “Claude Code latest model version official” 搜回来最新只到 4 月，
    补上 2026 后最新到 9 月，官方模型页也回来了。年份只是一个检索词，Tavily 按相关度
    软匹配，不会滤掉其他年份的结果。年份取自 search_period.as_of（请求时刻，带时区）。
    """
    if not search_period or search_period.get("type") != "latest":
        return search_query
    if re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", search_query):
        return search_query
    try:
        year = datetime.fromisoformat(str(search_period.get("as_of"))).year
    except ValueError:
        return search_query
    return f"{search_query} {year}"

# 根据完整问题查询网页，保留用户要求的时间和来源。
async def run(params, request):
    rid, query = request.rid, request.question
    out_language = processing_language = request.processing_language
    provider, websearch_need_url, request_now = request.provider, request.websearch_need_url, request.now
    search_query, resolved_question, required_entity_terms = params.search_query, params.resolved_question, params.required_entity_terms
    original_question = query if request.context_dependency == 'follow_up' else None
    search_time = params.search_time.model_dump()
    # 使用填参后完整的查询与资料时段运行原归属守卫；公共事实转交已在总调度检查过。
    reason = ownership_override_reason(query, SimpleNamespace(
        intent='websearch', resolved_question=params.resolved_question,
        context_dependency=request.context_dependency, search_time=params.search_time,
    ), request.history)
    if reason:
        _node(rid, '归属守卫', f'websearch → halliday_knowledge（{reason}）', 0)
        # 搜索能力已补全过问题，直接交给产品问答；追问时产品的选类步骤还会结合历史再核对一遍。
        return Handoff('halliday_knowledge', {
            'question': params.resolved_question if original_question else query,
            'identity': reason == 'assistant_identity',
        })
    from aegis_pa.intent import is_public_question
    from aegis_pa.qa.service.model_gateway import ModelContentError

    for value in (query, request.resolved_question, resolved_question, search_query):
        if value and not is_public_question(value):
            raise ModelContentError("Private context cannot be sent to public search")
    # 节点三：通用搜索兜底
    ws_start = time.perf_counter()
    evidence_mode = request.response_mode == "summary"
    topics = params.search_topics
    search_period = resolve_search_time(search_time, request_now)
    require_sources = params.require_sources or websearch_need_url
    news_topics = set(topics) & {"international_news", "technology_news"}
    search_news = bool(news_topics and (evidence_mode or "start" in search_period))
    search_kwargs = dict(search_period=search_period, require_sources=require_sources, news=search_news)
    # 提示统一为 Searching news...，实际搜索类别仍由 search_news 决定。
    emit_status("websearch", "news")
    logger.info("链路 %s | 搜索时间 → %s | require_sources=%s", rid, search_period, require_sources)
    domains = [] if evidence_mode else SearchTopicPolicy(settings.WEBSEARCH_TOPIC_DOMAINS).resolve_domains(topics)
    if domains:
        search_kwargs["include_domains"] = domains
    logger.info("链路 %s | WebSearch主题 → search_topics=%s | include_domains=%s",
                rid, topics, domains)
    search_validation = WebSearchValidation(
        required_entity_terms,
        websearch_need_url,
    )
    if required_entity_terms and not evidence_mode:
        search_kwargs["result_filter"] = search_validation.validate_results
    search_query = _with_latest_year(search_query, search_period)
    logger.info("链路 %s | WebSearch查询 → query_chars=%s", rid, len(search_query))
    hit = await web_search(
        search_query,
        provider=provider,
        language=processing_language,
        **({"evidence_mode": True, "num": 5} if evidence_mode else {}),
        **search_kwargs,
    )
    if evidence_mode:
        pack = pack_evidence(hit["results"])
        _node(rid, f'WebSearch({hit["source"]})',
              f'证据={len(pack.results)}条，省略片段={pack.omitted}', time.perf_counter() - ws_start)
        return ExecutionResult(route="websearch", source=hit["source"], data=pack.results, summary_options={
            "evidence_mode": True, "archive": pack.archive, "omitted": pack.omitted,
            "search_query": search_query, "search_period": search_period,
            "required_entity_terms": required_entity_terms,
            "news": search_news, "require_sources": require_sources or websearch_need_url,
            "original_question": original_question, "finish_question": resolved_question,
            "answer_url": params.answer_url,
        })
    hit["results"] = search_validation.prepare_results(hit["results"])
    if required_entity_terms:
        logger.info(
            "链路 %s | WebSearch实体过滤 → entities=%s，候选=%s，保留=%s",
            rid,
            json.dumps(required_entity_terms, ensure_ascii=False),
            search_validation.input_count,
            search_validation.output_count,
        )
    _node(
        rid,
        f'WebSearch({hit["source"]})',
        (
            f'answer={"有" if hit.get("answer") else "无"}，'
            f'来源={len(hit["results"])}条，URL={"保留" if websearch_need_url else "删除"}'
        ),
        time.perf_counter() - ws_start,
    )
    empty_news_language = (
        out_language if out_language in _RECENT_NEWS_EMPTY_ANSWERS else "en-US"
    )
    empty_news_answer = (
        _RECENT_NEWS_EMPTY_ANSWERS[empty_news_language]
        if search_news and not hit["results"]
        else None
    )
    return ExecutionResult(route="websearch", source=hit["source"], data=hit["results"], summary_options={"news": search_news, 'ready_answer': empty_news_answer or (
            None if require_sources or search_news or (search_period and "start" in search_period) else hit.get("answer")
        ), 'answer_language': empty_news_language if empty_news_answer else None, 'search_period': search_period, 'require_sources': websearch_need_url, 'original_question': original_question, 'current_date': request_now.date().isoformat()
            if params.search_time.type != "unrestricted"
            else None, 'finish_question': resolved_question})
