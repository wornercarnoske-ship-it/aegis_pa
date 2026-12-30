# perplexity 回答方式：只把经过校验的独立公开问题交给 Perplexity Agent API，它自己联网搜索并写好答案。
# 没拿到正常答案（429、5xx、超时、网络错误、401/402、未完成、空答案）就返回失败原因，由模版换下一个回答方式；不重试。
# 成功的答案不进公共收尾（不做语种检查、翻译、截短），语言和字数靠提示词约束。
# 用量记账（2026-11-04 新增，websearch_usage.enabled 打开才生效）：每次真正发出请求后调用 usage.record_call，
# 在回复 Oasis 之前把 Perplexity 的 tokens 加进 Oasis 结算计数，并把完整请求、返回存进 oasis_websearch_call_audit。

import asyncio
import json
import logging
import re
import time
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace

import httpx

from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.base import CapabilityResponse, Handoff
from aegis_pa.qa.capabilities.common.answer_text import _normalize_answer_whitespace, answer_char_limit, strip_emoji, strip_markdown
from aegis_pa.qa.capabilities.common.language import language_name
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.orchestrator.ownership import ownership_override_reason
from aegis_pa.qa.orchestrator.trace import _node
from aegis_pa.qa.service.model_gateway import ModelServiceError, remaining_budget_ms
from aegis_pa.qa.service.stream_events import add_external_tokens, publish_partial, emit_status, has_emitted_partial, is_streaming
from ..answerer import AnswerOutcome, WebSearchAnswerer
from ..http_client import get_client, request_json
from ..native.result_filter import WebSearchValidation
from ..native.service import _compact
from .cooldown import COOLDOWN
from .usage import record_call  # 用量记账，见 usage.py

logger = logging.getLogger(__name__)

_URL = "https://api.perplexity.ai/v1/agent"
_PROMPT = load_prompt(Path(__file__).parent / "prompt.md")
# 剩余时间不足这么多毫秒就不调 Perplexity，直接换下一个回答方式，免得把兜底的时间耗光。
_MIN_BUDGET_MS = 1000
# 401 密钥失效、402 余额不足：需要人处理，额外记一条 ERROR 方便告警。
_ACCOUNT_ERRORS = {401, 402}

# 交付前清理：眼镜上显示不了 Markdown，也不展示网址和来源编号。
# Markdown 符号和 emoji 用公共的 strip_markdown / strip_emoji（和其他路线同一套规则）；Perplexity 答案不进公共收尾，所以这里自己调用。
_CITATION = re.compile(r"\[(?:web:)?\d+(?:[,，]\s*(?:web:)?\d+)*\]")     # [1]、[web:1]、[1,2]
_URL_TEXT = re.compile(r"https?://\S+|www\.\S+")


def _clean(text: str) -> str:
    text = strip_markdown(strip_emoji(text))
    text = _CITATION.sub("", text)
    text = _URL_TEXT.sub("", text)
    return _normalize_answer_whitespace(text, preserve_lines=True)


def _instructions(request) -> str:
    # 程序先按语言算好字数（中日韩 150、其他 260，配置 answer.chars_*），提示词里只写一个数字。
    # 当前时间只给 UTC：给服务器本地时间（北京时间）时，模型会把它当成用户或交易所的当地时间（2026-10-28 回归韩文题差 1 小时）。
    return (_PROMPT
            .replace("{{LANGUAGE_NAME}}", language_name(request.processing_language))
            .replace("{{MAX_CHARS}}", str(answer_char_limit(request.processing_language)))
            .replace("{{NOW_UTC}}", request.now.astimezone(timezone.utc).isoformat(timespec="minutes")))


def _messages(request) -> list[dict]:
    # Never pass historical Q/A to an external search engine.
    from aegis_pa.intent import is_public_question

    query = request.resolved_question if request.context_dependency == "follow_up" else request.question
    if not is_public_question(request.question) or not is_public_question(query):
        return []
    return [{"role": "user", "content": query}]


def _parse(payload: dict) -> tuple[str, list[dict], str]:
    """取出答案文字、搜到的网页（raw 格式）和失败原因（成功时为空）。"""
    if payload.get("status") != "completed":
        return "", [], str(payload.get("status") or "no_status")
    answer, results, seen = "", [], set()
    for item in payload.get("output") or []:
        if item.get("type") == "message":
            answer += "".join(part.get("text", "") for part in item.get("content") or [])
        elif item.get("type") == "search_results":
            for row in item.get("results") or []:
                url = row.get("url")
                if url and url not in seen:
                    seen.add(url)
                    results.append({"title": row.get("title", ""), "url": url,
                                    "snippet": row.get("snippet", ""), "published_date": row.get("date")})
    return answer, results, ""


def _failure_reason(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return str(exc.response.status_code)
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.TransportError):
        return "network"
    return "bad_response"


class _StreamIncomplete(Exception):
    """流式结束了却没收到 response.completed（被切断或服务端报错），按 bad_response 处理。"""


def _usage_tokens(payload: dict) -> int:
    """Perplexity 用量里的 token 总数；字段名以 total_tokens 为准，没有就把输入输出相加。"""
    usage = payload.get("usage") or {}
    total = usage.get("total_tokens")
    if isinstance(total, int):
        return total
    parts = [usage.get(key) for key in ("input_tokens", "output_tokens")]
    return sum(value for value in parts if isinstance(value, int))


async def _request_stream(body: dict, timeout: float) -> dict:
    """流式调用 Perplexity Agent API，边收边把清理后的全文推给眼镜，最后返回 response.completed 里的完整结果。

    事件格式按官方文档（本地 key 无付费额度，2026-11-04 未能实测）：
    response.output_text.delta 带新写出的一段（delta）；response.completed 带完整 response（status/usage/output）。
    HTTP 错误在读流之前抛出 HTTPStatusError，冷却和失败原因沿用非流式的处理。
    """
    timeout = min(float(timeout), remaining_budget_ms() / 1000)
    text, completed = "", None
    async with asyncio.timeout(timeout):
        async with get_client("perplexity").stream(
            "POST", _URL, json={**body, "stream": True}, timeout=timeout,
            headers={"Authorization": f"Bearer {settings.PERPLEXITY_API_KEY}"},
        ) as response:
            if response.is_error:
                await response.aread()
                response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue  # 空行、event: 行
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                event = json.loads(data)
                kind = event.get("type")
                if kind == "response.output_text.delta":
                    text += event.get("delta") or ""
                    await publish_partial(_clean(text))
                elif kind == "response.completed":
                    completed = event.get("response") or {}
                elif kind in {"error", "response.failed"}:
                    raise _StreamIncomplete(kind)
    if completed is None:
        raise _StreamIncomplete("no response.completed")
    return completed


class PerplexityAnswerer(WebSearchAnswerer):
    name = "perplexity"

    async def answer(self, capability, request, history_review=None) -> AnswerOutcome:
        effort = request.search_effort or "fast"
        # 产品归属守卫：将误判为网页搜索的 Halliday 产品问题交回产品知识。
        reason = ownership_override_reason(request.question, SimpleNamespace(
            intent="websearch", resolved_question=None,
            context_dependency=request.context_dependency, search_time=None,
        ), request.history)
        if reason:
            _node(request.rid, "归属守卫", f"websearch → halliday_knowledge（{reason}）", 0)
            return AnswerOutcome(response=Handoff("halliday_knowledge", {
                "question": request.question, "identity": reason == "assistant_identity",
            }))
        messages = _messages(request)
        if not messages:
            # An unresolved follow-up can use native local parameter filling first.
            return AnswerOutcome(reason="missing_public_query")
        # 2. 冷却中（刚被 429 或连续出错）：不调用，直接走下一个回答方式，见 cooldown.py。
        remaining = await COOLDOWN.remaining_seconds()
        if remaining > 0:
            logger.info("链路 %s | Perplexity | 冷却中，剩余 %.0f 秒，直接走下一个回答方式", request.rid, remaining)
            return AnswerOutcome(reason="cooldown")
        # 3. 剩余时间太少就不等 Perplexity，留给兜底流程。
        budget_ms = remaining_budget_ms()
        if budget_ms < _MIN_BUDGET_MS:
            return self._fail(request, effort, "budget", 0.0, None)
        # 按档位取超时：low 要多搜几轮，等得更久；都不超过整题剩余时间。
        limit_ms = (settings.PERPLEXITY_LOW_TIMEOUT_MS if effort == "low"
                    else settings.PERPLEXITY_FAST_TIMEOUT_MS)
        timeout = min(limit_ms, budget_ms) / 1000
        body = {
            "effort": effort,
            "input": messages,
            "instructions": _instructions(request),
            "language_preference": request.processing_language.split("-", 1)[0],
        }
        # 4. 调用：失败一律返回原因，不重试；429 和连续超时/5xx/网络不通会触发冷却。
        started = time.perf_counter()
        # 全部联网搜索使用同一提示，和 native 搜索保持一致。
        emit_status("websearch", "news")
        try:
            if is_streaming():
                body["stream"] = True
                payload = await _request_stream(body, timeout)
            else:
                payload = await request_json(
                    "perplexity", "POST", _URL, timeout=timeout, json=body,
                    headers={"Authorization": f"Bearer {settings.PERPLEXITY_API_KEY}"},
                )
        except asyncio.CancelledError as exc:
            # 【用量记账】整题时间用完、请求被取消时，请求可能已到 Perplexity 并被计费（dev66 实测：等响应 1 秒后被取消）。
            # 记一行 cancelled 再继续取消；没有返回就不计 tokens，这一行不会等待 Redis，不会拖住取消。
            await record_call(request=request, body=body, status="cancelled", started=started, error=exc)
            raise
        except Exception as exc:
            if getattr(exc, "status_code", None) == 504:
                # 【用量记账】整题预算耗尽（504）同样可能已发出请求，记一行再抛出。
                await record_call(request=request, body=body, status="budget_exhausted",
                                  started=started, error=exc)
                raise
            # 【用量记账】失败（超时、429、5xx 等）也记一行明细：没有 usage，不计 tokens；
            # 存下错误体，方便和 Perplexity 后台账单对账。
            await record_call(request=request, body=body, status=_failure_reason(exc),
                              started=started, error=exc)
            await self._update_cooldown(exc)
            if has_emitted_partial():
                # 决定 17：答案已经推出去一部分，不能再换 native 整段替换，直接按出错结束。
                self._fail(request, effort, _failure_reason(exc), started, None)
                raise ModelServiceError(502, "perplexity_stream_error", "PERPLEXITY_STREAM_FAILED",
                                        "perplexity stream failed after partial answer") from exc
            return self._fail(request, effort, _failure_reason(exc), started, None,
                              status=getattr(getattr(exc, "response", None), "status_code", None))
        await COOLDOWN.on_success()
        # Account for public search in the same turn as provider LLM usage.
        add_external_tokens(_usage_tokens(payload))
        cost_detail = (payload.get("usage") or {}).get("cost") or {}
        cost = cost_detail.get("total_cost")
        # 实际调用了哪些工具，如 search_web（看每题搜了几次、有没有读网页全文）。
        used_tools = ",".join(sorted(cost_detail.get("tool_calls_cost_details") or {})) or "-"
        answer, results, reason = _parse(payload)
        answer = _clean(answer)
        # summary 要有答案文字；raw 要有网页列表。
        # 原来直接写在 if 里的判断提出来成变量 failed，下面记账和判断失败都要用。
        failed = reason or not (results if request.response_mode == "raw" else answer)
        # 【用量记账】必须在 return 之前 await：Oasis 在 QA 返回后马上读结算计数，晚了就读不到。
        # 返回了 usage 就计 tokens（Perplexity 已收费，答案为空、改走 native 也一样）；完整请求和返回入库。
        await record_call(request=request, body=body, payload=payload,
                          status=(reason or "empty") if failed else "ok", started=started)
        if failed:
            return self._fail(request, effort, reason or "empty", started, cost)
        self._log(request, effort, "ok", started, cost, switched=False, tools=used_tools)
        # 5. 成功：raw 交网页列表；summary 交答案，用户要求出处时把网址和标题放进 data。
        if request.response_mode == "raw":
            # 与 native 的 raw 完全同一格式：同一个函数整理（截断摘要，加 source_id、source），
            # 不要求出处时同一个函数去掉网址。
            data = _compact(results)
            if not request.websearch_need_url:
                data = WebSearchValidation.strip_urls(data)
            return AnswerOutcome(response=CapabilityResponse(
                response_mode="raw", out_language=request.processing_language, route="websearch",
                source=self.name, answer=None, data=data))
        sources = [{"title": row["title"], "url": row["url"]} for row in results] if request.websearch_need_url else None
        return AnswerOutcome(response=CapabilityResponse(
            response_mode="summary", out_language=request.processing_language, route="websearch",
            source=self.name, answer=answer, data=sources))

    @staticmethod
    async def _update_cooldown(exc: Exception) -> None:
        # 429 立刻冷却（按 Retry-After）；超时、5xx、网络不通累计 3 次才冷却；其他失败不冷却。
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        if status == 429:
            await COOLDOWN.on_rate_limited(response.headers.get("Retry-After"))
        elif (status is not None and status >= 500) or isinstance(exc, TimeoutError | httpx.TimeoutException | httpx.TransportError):
            await COOLDOWN.on_unavailable(_failure_reason(exc))

    def _fail(self, request, effort, reason, started, cost, status=None) -> AnswerOutcome:
        self._log(request, effort, reason, started, cost, switched=True)
        if status in _ACCOUNT_ERRORS:
            logger.error("链路 %s | Perplexity | 账户异常 status=%s，请检查密钥和余额", request.rid, status)
        return AnswerOutcome(reason=reason)

    @staticmethod
    def _log(request, effort, status, started, cost, *, switched, tools="-"):
        # 不记录问题、答案原文和密钥。tools 是本次实际调用的工具，如 search_web,fetch_url。
        elapsed = (time.perf_counter() - started) * 1000 if started else 0.0
        logger.info("链路 %s | Perplexity | effort=%s status=%s 耗时=%.0fms cost=%s 工具=%s 切换=%s",
                    request.rid, effort, status, elapsed, cost, tools, "是" if switched else "否")
