"""旧 _finish 参数到能力总结/公共收尾的测试适配，不供生产调用。"""

from dataclasses import replace
from datetime import datetime, timezone

from aegis_pa.qa.capabilities.base import CapabilityRequest, ExecutionResult
from aegis_pa.qa.capabilities.chat import summarizer as chat_summary
from aegis_pa.qa.capabilities.halliday import summarizer as halliday_summary
from aegis_pa.qa.capabilities.knowledge_base import summarizer as knowledge_summary
from aegis_pa.qa.capabilities.timeweather import summarizer as timeweather_summary
from aegis_pa.qa.capabilities.websearch.native import summarizer as websearch_summary
from aegis_pa.qa.capabilities.common.postprocess import finish


async def _finish(
    rid, started, query, response_mode, route, source, data, out_language,
    ready_answer=None, answer_language=None, search_period=None, require_sources=False,
    model_context=None, summary_options=None, answer_form=None,
    current_date=None, degraded_reason=None, *, original_question=None,
):
    """保留既有单测输入，将旧公共出口上下文交给真实能力实现。"""
    request = CapabilityRequest(
        question=query, history=[], processing_language=out_language, response_mode=response_mode,
        provider=None, websearch_need_url=require_sources, now=datetime.now(timezone.utc),
        user_id=None, longitude=None, latitude=None, timezone=None, model_context=model_context,
        rid=rid, started=started,
    )
    options = {
        **(summary_options or {}), 'ready_answer': ready_answer, 'answer_language': answer_language,
        'search_period': search_period, 'require_sources': require_sources,
'answer_form': answer_form,
        'current_date': current_date, 'degraded_reason': degraded_reason,
        'original_question': original_question,
    }
    if (response_mode == 'summary' and ready_answer is None
            and route not in {'weather', 'time', 'time_weather', 'websearch'}):
        from aegis_pa.qa.capabilities.common import summary as common_summary
        options['ready_answer'] = await common_summary._summarize(
            query, data, out_language, model_context,
            system_prompt=websearch_summary.WEBSEARCH_SUMMARY_PROMPT,
        )
    execution = ExecutionResult(route, source, data, options)
    if route in {'weather', 'time', 'time_weather'}:
        summarizer = timeweather_summary
    elif route == 'websearch':
        summarizer = websearch_summary
    elif route == 'halliday_knowledge':
        summarizer = halliday_summary
    elif route == 'knowledge_base' or source in {
        'safety_fallback', 'unsupported_fallback', 'sensitive_fallback',
        'basic_invalid_args', 'basic_unavailable', 'public_invalid_args', 'public_unavailable',
    }:
        summarizer = knowledge_summary
    else:
        summarizer = chat_summary
    # 原 _finish 也会在 raw 计算本地上下文；不触发总结模型。
    if response_mode == 'raw':
        from aegis_pa.qa.capabilities.base import SummaryResult
        summary = SummaryResult(degraded_reason=degraded_reason)
    else:
        summary = await summarizer.summarize(execution, request)
        if answer_form in {'medical_reference', 'medical_emergency'} and summarizer is not chat_summary:
            medical = await chat_summary.summarize(
                replace(execution, summary_options={**options, 'ready_answer': summary.answer}), request,
            )
            summary = replace(summary, answer=medical.answer, protected=medical.protected,
                              fallback_answer=medical.fallback_answer, fixed_answer=False)
        summary = replace(
            summary, answer_form=answer_form or summary.answer_form,
            degraded_reason=degraded_reason or summary.degraded_reason,
        )
    return await finish(summary, execution, request)


def legacy_decision_to_pick(decision, processing_language):
    """旧完整决定的测试输入直接交给现在所属能力的参数转换。"""
    if decision.intent in {'weather', 'time'}:
        from aegis_pa.qa.capabilities.timeweather.executor import to_execution_params
        return to_execution_params(decision, processing_language)
    from aegis_pa.qa.orchestrator.to_params import _decision_to_pick
    return _decision_to_pick(decision, processing_language)

# 旧的完整参数 fixture 按实际能力分派；生产总调度不再转换天气和搜索参数。
def _decision_to_pick(decision, language):
    if decision.intent in {'weather','time'}:
        from aegis_pa.qa.capabilities.timeweather.executor import to_execution_params
        return to_execution_params(decision, language)
    if decision.intent == 'websearch':
        return 'websearch', {key: value for key,value in decision.model_dump(exclude_none=True).items()
            if key in {'search_topics','search_time','require_sources','search_query','resolved_question','required_entity_terms'}}
    from aegis_pa.qa.orchestrator.to_params import _decision_to_pick as convert
    return convert(decision, language)
