# ④供应商短答或网页总结，保留新闻和来源规则。原位置：service/router.py；保留原分支和失败行为。

import logging
import asyncio
import json
import re
import time
from datetime import timezone
from pathlib import Path
from urllib.parse import urlsplit
from aegis_pa.qa.capabilities.base import SummaryResult
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.common.answer_text import _normalize_answer_whitespace, answer_char_limit
from aegis_pa.qa.capabilities.common.errors import _model_degraded_reason
from aegis_pa.qa.capabilities.common.language import answer_language_reminder
from aegis_pa.qa.capabilities.common.model_steps import _model_kwargs
from aegis_pa.qa.capabilities.common.answer_text import _clip_complete_sentences, _brackets_balanced, _dangling_ordinal
from aegis_pa.qa.service import model_gateway
from aegis_pa.qa.service.model_gateway import ModelServiceError, ModelContentError, remaining_budget_ms
from aegis_pa.qa.config import settings
from aegis_pa.qa.orchestrator.trace import _node
from .service import render_source_references, web_search
from . import tavily
from .evidence import pack_evidence, validate_review, compose_answer, safe_extract_url
logger = logging.getLogger(__name__)
WEBSEARCH_SUMMARY_PROMPT = load_prompt(Path(__file__).parent / 'prompts/summary.md')
FINALIZATION_RESERVE_MS = 5000
MIN_SUPPLEMENT_BUDGET_MS = 7000
_DOMAIN = r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:com|cn|org|net|io|ai|co|st|ws|dev|gov|edu|info|me|tv|uk|jp|kr)(?![A-Za-z0-9-])"

_DOMAIN_ASIDE = re.compile(
    rf"\s*[（(][^（）()]*?{_DOMAIN}[^（）()]*[）)]"
    rf"|\s*(?:来源|出处|Sources?)\s*[:：][^。；;！？!?]*?{_DOMAIN}[^。；;！？!?]*[。.]?",
    re.IGNORECASE,
)
_RETRIEVAL_NARRATION = re.compile(
    r"(?:根据|基于|依据)(?:目前|当前|现有|已有|提供的|可用的|所提供的)*(?:网页)?(?:资料|证据|搜索结果|检索结果)"
    r"|(?:本轮|此次|本次)(?:检索|搜索)|(?:检索|搜索)(?:未|没有|不到|失败)"
    r"|(?:本轮|本次|当前|现有|已有|提供的|可用的)(?:网页)?(?:资料|证据)"
    r"|(?:资料|证据)(?:中)?(?:显示|表明|不足|未包含|未提供|未列出|没有)"
    r"|(?:缺少|缺乏|没有|无)(?:相关|可靠|直接|正式|可核实的|可用的)*(?:证据|资料|来源|发布记录)"
    r"|(?:未|没)(?:能)?(?:查到|找到|搜到|检索到|获取)|查不到|找不到"
    r"|\b(?:based on|according to) (?:the )?(?:(?:current|available|provided|existing) )?(?:evidence|sources?|search results|materials)\b"
    r"|\b(?:could(?:n't| not) find|(?:no|insufficient) (?:reliable )?evidence)\b",
    re.IGNORECASE,
)


def _check_delivery(text, data, *, answer_url=False):
    reason = _check_complete(text)
    if reason:
        return reason
    if _RETRIEVAL_NARRATION.search(text):
        return "retrieval_narration：只写已确认内容，不解释检索过程或资料情况"
    if answer_url:
        # Only allow exact URLs already obtained from evidence, or their bare host.
        for row in data:
            url = row["url"]
            if safe_extract_url(url):
                text = re.sub(re.escape(url) + r"(?![A-Za-z0-9/_?&#%=-])", "", text, flags=re.IGNORECASE)
                parts = urlsplit(url)
                host = parts.hostname.removeprefix("www.")
                root_url = rf"(?:{parts.scheme}://)?(?:www\.)?{re.escape(host)}"
                text = re.sub(r"(?<![A-Za-z0-9./@-])" + root_url
                              + r"/?(?![A-Za-z0-9/_?&#%=-]|\.[A-Za-z0-9])", "", text, flags=re.IGNORECASE)
    if re.search(r"https?://|www\.", text, re.IGNORECASE) or re.search(_DOMAIN, text):
        return "source_url：正文不展示网址或域名，明确要求依据时只写机构或公告名称"
    for row in data:
        host = urlsplit(row["url"]).hostname
        if host and host.removeprefix("www.").lower() in text.lower():
            return "source_domain：正文不展示来源域名，明确要求依据时只写机构或公告名称"
    return None


# 兜底句：一点能答的都没有、或坏句子删光时交付；按用户语种直接给，不再走翻译。
_NO_ANSWER = {
    "zh-CN": "这个我暂时没法给你准确答案。",
    "en-US": "I can't give you an accurate answer to this right now.",
    "es-US": "Por ahora no puedo darte una respuesta precisa sobre esto.",
    "ja-JP": "これについては、今は正確な答えをお伝えできません。",
    "ko-KR": "이 질문에는 지금 정확한 답을 드리기 어렵습니다.",
    "fr-FR": "Je ne peux pas vous donner de réponse précise pour le moment.",
    "de-DE": "Dazu kann ich dir gerade keine genaue Antwort geben.",
    "pt-BR": "No momento, não consigo te dar uma resposta precisa sobre isso.",
    "ru-RU": "Сейчас я не могу дать точный ответ на этот вопрос.",
    "ar-SA": "لا يمكنني تقديم إجابة دقيقة عن هذا الآن.",
}


def _salvage(raw, delivery_review, results, language, contract, *, answer_url=False):
    """纠正一次后仍不合格：删掉不合格的句子，其余照常交付；删光了就交兜底句。

    上一次已过合同校验、只是措辞不合格时（delivery_review），以它为准，
    不采用第二次可能新增了数字的改写。JSON本身坏到解析不了时返回 None，由调用方报错。
    """
    if delivery_review is not None:
        base = delivery_review
    else:
        try:
            base = validate_review(raw or "", results, salvage=True, **contract)
        except ModelContentError:
            return None
    claims = [claim for claim in base.claims if not _check_delivery(claim.text, results, answer_url=answer_url)]
    limitation = base.limitation.strip()
    if claims or limitation and _check_delivery(limitation, results, answer_url=answer_url):
        limitation = ""
    if not claims and not limitation:
        limitation = _NO_ANSWER.get(language, _NO_ANSWER["en-US"])
    return base.model_copy(update={"claims": claims, "limitation": limitation})


def _check_complete(text):
    if (not text or _dangling_ordinal(text) or not _brackets_balanced(text)
            or _clip_complete_sentences(text, len(text)) != text):
        return "incomplete_sentence"
    return None

# 优先使用可直接展示的短答，否则让模型阅读网页资料作答，并处理来源展示。
async def summarize(result, request):
    if result.summary_options.get("evidence_mode"):
        try:
            return await _summarize_evidence(result, request)
        except ModelServiceError as exc:
            if exc.status_code == 504:
                raise
            return SummaryResult(degraded_reason=_model_degraded_reason(exc))
    options, data = result.summary_options, result.data
    query = request.finish_question or request.question
    answer = options.get('ready_answer') or ''
    degraded_reason = None
    news = bool(options.get('news'))
    hide_sources = not (options.get('require_sources') or news)
    if not answer:
        started = time.perf_counter()
        summary_data = [{k:v for k,v in row.items() if k not in {'source','source_id'}} for row in data] if hide_sources else data
        if options.get('search_period') is not None:
            summary_data = {'results': summary_data, 'search_time': options['search_period'],
                'require_sources': options.get('require_sources', False), 'news': news}
        date_options = {'current_date': options['current_date']} if options.get('current_date') else {}
        original_question = options.get('original_question')
        logger.info('链路 %s | 摘要模型输入 → query_chars=%s data_type=%s', request.rid, len(query), type(summary_data).__name__)
        try:
            answer = await common_summary._summarize(query, summary_data, request.processing_language, request.model_context,
                system_prompt=WEBSEARCH_SUMMARY_PROMPT, **date_options,
                **({'original_question': original_question} if original_question else {}))
        except (ModelServiceError, ModelContentError) as exc:
            if isinstance(exc, ModelServiceError) and exc.status_code == 504:
                raise
            degraded_reason = _model_degraded_reason(exc)
        if answer:
            answer = _normalize_answer_whitespace(answer)
            _node(request.rid, '摘要', '成功', time.perf_counter()-started)
    transform = lambda text: render_source_references(text, data, query)
    final_transform = (lambda text: _DOMAIN_ASIDE.sub('', text).strip()) if hide_sources else None
    return SummaryResult(answer=transform(answer) if answer else answer,
        answer_language=options.get('answer_language'), degraded_reason=degraded_reason,
        hide_sources=hide_sources, answer_transform=transform, final_transform=final_transform)


async def review_evidence(results, request, options, *, phase, allow_extract, correction_errors, omitted=0):
    remaining = remaining_budget_ms()
    query = request.finish_question or options.get("finish_question") or request.question
    answer_url = options.get("answer_url", False)
    actions = ["answer"] if phase == "final" else ["answer", "search", *(["extract"] if allow_extract else [])]
    can_supplement = phase == "initial" and remaining >= MIN_SUPPLEMENT_BUDGET_MS
    must_search = can_supplement and not any(row["snippet"].strip() for row in results)
    # 现在时刻同时给服务器本地时间（带时区）和UTC，模型据此判断"今天、现在、开没开盘"。
    now = request.now.astimezone()
    payload = {"question": query,
               **({"original_question": options["original_question"]} if options.get("original_question") else {}),
               "target_language": request.processing_language, "max_chars": answer_char_limit(request.processing_language),
               "phase": phase, "allowed_actions": actions,
               "must_search": must_search, "can_supplement": can_supplement,
               "initial_search_query": options["search_query"],
               "required_entity_terms": options.get("required_entity_terms", []),
               "search_time": options.get("search_period"),
               "now": now.isoformat(timespec="minutes"),
               "now_utc": now.astimezone(timezone.utc).isoformat(timespec="minutes"),
               "require_sources": options.get("require_sources", False),
               **({"answer_url": True} if answer_url else {}),
               "omitted_blocks": omitted,
               "results": [{key: value for key, value in row.items() if key != "snippet"} for row in results]}
    logger.info("链路 %s | 证据模型输入 | phase=%s question_chars=%s original_question_len=%s",
                request.rid, phase, len(query), len(options.get("original_question") or ""))
    messages = [
        {"role": "system", "content": WEBSEARCH_SUMMARY_PROMPT},
        # 网页资料常是中文或英文，模型容易跟着资料语言写；输入最后一个字段用语言名再强调一次答案语言。
        {"role": "user", "content": json.dumps({
            **payload,
            "language_requirement": answer_language_reminder(request.processing_language, payload["max_chars"]),
        }, ensure_ascii=False)},
    ]
    delivery_review = None
    contract = {"phase": phase, "query": options["search_query"], "allow_extract": allow_extract,
                "must_search": must_search}
    for attempt in (0, 1):
        kwargs = _model_kwargs(messages, scene="websearch_summary_system",
                               out_language=request.processing_language, context=request.model_context)
        if attempt:
            available = remaining_budget_ms() - FINALIZATION_RESERVE_MS
            if available <= 0:
                # 没时间重写了：用第一次的输出删掉坏句子交付。
                review = _salvage(messages[-2]["content"], delivery_review, results,
                                  request.processing_language, contract, answer_url=answer_url)
                if review is None:
                    raise ModelContentError(correction_errors[-1])
                break
            kwargs["extra_headers"]["X-Halliday-Deadline-Ms"] = str(min(
                int(kwargs["extra_headers"]["X-Halliday-Deadline-Ms"]), available))
        raw = None
        try:
            response = await model_gateway.acompletion(**kwargs, response_format={"type": "json_object"})
            raw = response.choices[0].message.content
            if not isinstance(raw, str):
                raise ModelContentError("网页证据作答内容为空")
            review = validate_review(raw, results, **contract)
            if delivery_review is not None:
                previous_text = " ".join(claim.text for claim in delivery_review.claims)
                current_text = " ".join(claim.text for claim in review.claims)
                previous_refs = {(ref.source_id, ref.block_id) for claim in delivery_review.claims for ref in claim.evidence}
                if (not set(re.findall(r"\d+(?:[.,]\d+)*", current_text)) <= set(re.findall(r"\d+(?:[.,]\d+)*", previous_text))
                        or any((ref.source_id, ref.block_id) not in previous_refs for claim in review.claims for ref in claim.evidence)):
                    raise ModelContentError("文风纠正不得新增事实或数字、换用证据")
                # 文风纠正只替换正文，保留补查动作及缺项，避免模型为改措辞提前结束查询。
                review = delivery_review.model_copy(update={"claims": review.claims, "limitation": review.limitation})
            candidate = _normalize_answer_whitespace(compose_answer(review), preserve_lines=True)
            # 补搜或读页时还没有答案（正文为空）是正常的，不按残句打回；有正文才检查。
            if (candidate or review.action == "answer") and (reason := _check_delivery(candidate, results, answer_url=answer_url)):
                delivery_review = review
                raise ModelContentError(f"网页答案不符合交付要求：{reason}")
            if can_supplement and review.action == "answer" and review.missing and not correction_errors:
                # 模型自己列了缺项、时间也够，却想直接交卷：打回一次让它先补查。
                # 纠正机会用过后不再强制，避免为补查把能交付的答案变成失败。
                raise ModelContentError("missing里还有缺项且时间够，必须先search或extract补查一次，不能直接answer")
            break
        except ModelContentError as exc:
            remaining = remaining_budget_ms()
            if correction_errors or remaining <= FINALIZATION_RESERVE_MS:
                # 纠正机会已用完或没时间了：删掉坏句子照常交付，不让整题502。
                review = _salvage(raw, delivery_review, results, request.processing_language, contract, answer_url=answer_url)
                if review is None:
                    raise
                logger.warning("链路 %s | 证据作答 | phase=%s status=salvaged claims=%s reason=%s",
                               request.rid, phase, len(review.claims), exc)
                break
            # 首轮与补查后的最终轮共享一次纠正机会，不新增搜索或重置Deadline。
            correction_errors.append(str(exc))
            logger.warning("链路 %s | 证据作答 | phase=%s status=correction remaining_ms=%s reason=%s",
                           request.rid, phase, remaining, exc)
            messages.extend([
                {"role": "assistant", "content": raw or ""},
                {"role": "user", "content": json.dumps({"error": str(exc), "task":
                    "只用最初这批证据重写一次完整JSON，阶段和允许动作不变。每句话只引用真实存在且真正支持它的段落，"
                    "没有出处的句子直接删掉；不写搜索过程和内部编号；修正残句和未闭合括号。"
                    + ("用户索要网址时，只能写证据中的实际网址或域名。" if answer_url else "不写网址或域名。")
                    + ("这次只改表达：不新增事实、数字或引用，不删missing，action和补查目标不变。"
                       if delivery_review is not None else "")}, ensure_ascii=False)},
            ])
    logger.info("链路 %s | 证据作答 | phase=%s action=%s claims=%s missing=%s input_chars=%s omitted=%s",
                request.rid, phase, review.action, len(review.claims), len(review.missing),
                sum(len(row["snippet"]) for row in results), omitted)
    return review


async def _summarize_evidence(result, request, *, phase="initial"):
    options = result.summary_options
    data = result.data
    correction_errors = []
    allow_extract = phase == "initial" and bool(settings.TAVILY_API_KEY) and request.provider in {None, "tavily"}
    first = review = await review_evidence(data, request, options, phase=phase, allow_extract=allow_extract,
                                          correction_errors=correction_errors, omitted=options.get("omitted", 0))
    if review.action != "answer":
        remaining = remaining_budget_ms()
        if remaining < MIN_SUPPLEMENT_BUDGET_MS:
            logger.info("链路 %s | 补查 | status=budget_skipped remaining_ms=%s", request.rid, remaining)
        else:
            # 开始即消费唯一补查机会；截止点覆盖全部 provider 回退和响应体读取。
            cutoff = time.monotonic() + (remaining - FINALIZATION_RESERVE_MS) / 1000
            extra = []
            logger.info("链路 %s | 补查 | action=%s status=started", request.rid, review.action)
            try:
                async with asyncio.timeout(max(0, cutoff - time.monotonic())):
                    if review.action == "extract":
                        by_id = {row["source_id"]: row for row in data}
                        urls = [by_id[sid]["url"] for sid in review.extract_source_ids]
                        question = request.finish_question or options.get("finish_question") or request.question
                        extracted = await tavily.extract(urls, question + "\n" + "; ".join(review.missing),
                                                         timeout=cutoff - time.monotonic())
                        extra = extracted["results"]
                        usage = extracted.get("usage")
                        credits = usage.get("credits") if isinstance(usage, dict) else None
                        credits = credits if type(credits) in (int, float) and 0 <= credits < float("inf") else None
                        logger.info("链路 %s | 补查 | action=extract urls=%s failed=%s credits=%s", request.rid,
                                    len(urls), extracted.get("failed_count", 0), credits)
                    else:
                        hit = await web_search(review.search_query, num=5, provider=request.provider,
                                               language=request.processing_language,
                                               search_period=options.get("search_period"), news=options.get("news", False),
                                               evidence_mode=True, deadline=cutoff)
                        extra = hit["results"]
            except ModelServiceError as exc:
                if exc.status_code == 504:
                    raise
                logger.warning("链路 %s | 补查 | status=failed error=%s", request.rid, type(exc).__name__)
            except Exception as exc:
                remaining_budget_ms()
                logger.warning("链路 %s | 补查 | status=failed error=%s", request.rid, type(exc).__name__)
            pack = pack_evidence(extra, previous=options["archive"], review=first)
            data = pack.results
            logger.info("链路 %s | 补查 | action=%s status=%s omitted=%s", request.rid, first.action,
                        "added" if pack.added else "empty", pack.omitted)
            try:
                review = await review_evidence(data, request, options, phase="final", allow_extract=False,
                                               correction_errors=correction_errors, omitted=pack.omitted)
            except (ModelServiceError, ModelContentError) as exc:
                if isinstance(exc, ModelServiceError) and exc.status_code == 504 or pack.added:
                    raise
                # 没有新增有效资料，首轮已校验结论仍有效；不把可用答案标为 degraded。
                review, data = first, result.data
                logger.warning("链路 %s | 证据作答 | status=partial_fallback error=%s", request.rid, type(exc).__name__)
    answer = _normalize_answer_whitespace(compose_answer(review), preserve_lines=True)
    check = lambda text: _check_delivery(text, data, answer_url=options.get("answer_url", False))
    if reason := check(answer):
        raise ModelContentError(f"网页答案不符合交付要求：{reason}")
    return SummaryResult(answer=answer, post_checks=(check,), hide_sources=True)
