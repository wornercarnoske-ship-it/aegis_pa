"""通用网页搜索：多个搜索源按配置顺序轮着试，谁先成功用谁。

三个源共用基础参数和返回结构；旧raw的网站软偏好只传给Tavily。
"""

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import re
import time
from urllib.parse import urlparse

from aegis_pa.qa.config import settings
from aegis_pa.qa.service.model_gateway import ModelServiceError, remaining_budget_ms

from . import brave, google, tavily

# 目录整理不改变现有日志查询条件。
logger = logging.getLogger("aegis_pa.qa.websearch")

PROVIDERS = {
    "google": google.search,
    "brave": brave.search,
    "tavily": tavily.search,
}


# 界定字符里不含 "/"：模型会写 "S2/S3 缺少日期" 这种斜杠并列，带上 "/" 会整段漏过。
# "." 和 "-" 仍保留，S1.2、S1-Plus 这类型号不受影响。
_SOURCE_ID = re.compile(r"(?<![A-Za-z0-9_.-])S[1-9]\d*(?![A-Za-z0-9_.-])")


def render_source_references(answer: str, results: list[dict], question: str = "") -> str:
    """把内部引用编号换成来源。

    替换全部独立成词的编号，只有在证据里同样出现过的编号才当作产品型号保留。
    枚举引用写法行不通：模型的行文方式列不完，白名单漏一种就直接泄漏给用户。
    """
    evidence = " ".join([question, *(str(row.get(field) or "")
                                  for row in results for field in ("title", "snippet"))])
    # 证据里出现过的编号按产品型号处理，整体不参与替换。
    model_names = set(_SOURCE_ID.findall(evidence))
    sources = {
        row["source_id"]: row["source"]
        for row in results
        if row.get("source")
        and isinstance(row.get("source_id"), str)
        and _SOURCE_ID.fullmatch(row["source_id"])
        and row["source_id"] not in model_names
    }
    if not sources:
        return answer
    return _SOURCE_ID.sub(lambda m: sources.get(m.group(0), m.group(0)), answer)


def _published_at(item: dict) -> datetime | None:
    """把 published_date 解析成可比较的时间；Tavily 给的是 “Tue, 01 Sep 2026 18:20:08 GMT”，
    也兼容 “2026-02-28” 这种写法。解析不了就当没有日期。"""
    raw = str(item.get("published_date") or "").strip()
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _merge_latest(news_payload: object, plain_payload: object) -> dict:
    """把"问最新"时的两次搜索结果拼成一份。

    旧raw路径仅从news取得published_date，普通一路没有显式请求日期。
    news 模式只收新闻稿，会漏掉 python.org、
    learn.chatgpt.com 这类"列当前有哪些型号"的文档页——而"X 有哪些版本"
    这种问题恰恰只有文档页答得上来。所以两种都搜，各取所长。

    合并后按发布时间从新到旧排序，没有日期的排在最后。
    按 URL 去重：普通搜索经常把同一篇返回好几次（实测有 5 条全是同一篇的情况）。
    任意一边失败不影响另一边，两边都失败则抛出 news 侧的异常交给上层换下一个源。
    """
    merged, seen = [], set()
    for payload in (news_payload, plain_payload):
        if isinstance(payload, BaseException) or not isinstance(payload, dict):
            continue
        for item in payload.get("results", []):
            # 去掉结尾斜杠再比，避免同一页面因 a.com/x 与 a.com/x/ 被当成两条。
            key = str(item.get("url") or "").rstrip("/")
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(item)
    if not merged:
        for payload in (news_payload, plain_payload):
            if isinstance(payload, BaseException):
                raise payload
    # 按发布时间从新到旧排：问“最新”时，旧文章里的“最新”说法（如 4 月那篇说 Opus 4.7 是最新）
    # 排在前面最容易带偏摘要模型。没有日期的排在最后，彼此保持原顺序（sorted 是稳定排序）。
    # 注意 published_date 是页面发布/更新时间，不是内容时间：页面改过但片段是旧内容时排序救不了。
    def newest_first(item: dict) -> tuple[bool, float]:
        published = _published_at(item)
        return (published is None, -published.timestamp() if published else 0.0)

    merged.sort(key=newest_first)
    # answer 固定为 None：两份结果拼过之后，供应商各自的短答案已经不对应这批资料。
    return {"answer": None, "results": merged}


def _compact(results: list[dict], include_news_fields: bool = False) -> list[dict]:
    """统一限制搜索正文长度，避免任一 provider 把过长内容传给下游。"""
    remaining = settings.WEBSEARCH_TOTAL_CHARS
    compact = []
    for item in results:
        if remaining <= 0:
            break
        snippet = " ".join(str(item.get("snippet") or "").split())
        snippet = snippet[: min(settings.WEBSEARCH_SNIPPET_CHARS, remaining)]
        url = str(item.get("url") or "")
        result = {"title": item.get("title", ""), "url": url, "snippet": snippet,
                  "source_id": f"S{len(compact) + 1}",
                  "source": item.get("source") or urlparse(url).netloc.removeprefix("www."),
                  "published_date": item.get("published_date")}
        if include_news_fields:
            result["score"] = item.get("score")
        compact.append(result)
        remaining -= len(snippet)
    return compact


# 按配置依次尝试搜索来源，整理成功的结果，全部失败时报告错误。
async def web_search(
    query: str,
    num: int | None = None,
    provider: str | None = None,
    language: str = "zh-CN",
    result_filter: Callable[[list[dict]], list[dict]] | None = None,
    # 用户要求注明来源时，不透传 Tavily 未标注来源的短答案；
    # include_answer 保持开启——关了只会白白多跑一次本地摘要模型。
    require_sources: bool = False,
    include_domains: list[str] | None = None,
    search_period: dict | None = None,
    news: bool = False,
    evidence_mode: bool = False,
    deadline: float | None = None,
) -> dict:
    """执行网页搜索。

    provider 指定了就只用那一个；不指定就按 WEBSEARCH_PROVIDERS 的顺序依次尝试，
    没配 key 或调用失败的自动跳过，直到有一个成功。
    """
    from aegis_pa.intent import is_public_question

    if not is_public_question(query):
        raise ValueError("Private context cannot be sent to public search")
    num = num or settings.WEBSEARCH_NUM
    order = [provider] if provider else settings.provider_order

    errors = []
    empty_source = None
    for name in order:
        remaining_budget_ms()
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("补查阶段时间用尽")
        fn = PROVIDERS.get(name)
        if fn is None:
            errors.append(f"{name}: 未知的搜索源")
            continue
        try:
            provider_kwargs = {}
            if deadline is not None:
                provider_kwargs["timeout"] = deadline - time.monotonic()
            if evidence_mode and name == "tavily":
                provider_kwargs["evidence_mode"] = True
            if search_period is not None:
                provider_kwargs["search_period"] = search_period
            if name == "tavily" and news:
                provider_kwargs["news"] = True
            # news 模式不传网站偏好：新闻本来就只收正规媒体，再 boost 一次反而把
            # 名单里的百科站抬进来。实测"本周手机新品"带 wikipedia.org 时 5 条全是
            # 维基词条，去掉后变成 cnbc/theverge/forbes；"今天争议热点"更是只剩 1 条
            # 维基，去掉后恢复 5 条正常媒体，还混进过 hottopic.com 这种同名服装站。
            if include_domains and not news and not evidence_mode:
                if name == "tavily":
                    provider_kwargs["include_domains"] = include_domains
                logger.info("网站偏好 | provider=%s | boost=%s | include_domains=%s",
                            name, name == "tavily" and settings.TAVILY_DOMAIN_BOOST_ENABLED, include_domains)
            elif include_domains:
                logger.info("网站偏好 | provider=%s | news模式跳过域名偏好 | 原本=%s条", name, len(include_domains))
            # 问"最新"且用的是 Tavily：普通搜索和 news 同时发，合并两边结果。
            # 只有 Tavily 支持 news 模式；其余源按原来的单次搜索走。
            dual_latest = (
                name == "tavily"
                and not evidence_mode
                and not news
                and bool(search_period)
                and search_period.get("type") == "latest"
            )
            if dual_latest:
                # news 这一路同样不带域名偏好，理由同上；普通那一路保留原有偏好。
                news_kwargs = {k: v for k, v in provider_kwargs.items() if k != "include_domains"}
                news_payload, plain_payload = await asyncio.gather(
                    fn(query, num, language, **{**news_kwargs, "news": True}),
                    fn(query, num, language, **provider_kwargs),
                    return_exceptions=True,
                )
                payload = _merge_latest(news_payload, plain_payload)
                logger.info(
                    "时效双搜索 | provider=%s | news=%s条 | 普通=%s条 | 合并去重后=%s条",
                    name,
                    "失败" if isinstance(news_payload, BaseException) else len(news_payload.get("results", [])),
                    "失败" if isinstance(plain_payload, BaseException) else len(plain_payload.get("results", [])),
                    len(payload["results"]),
                )
            else:
                payload = await fn(query, num, language, **provider_kwargs)
            results = payload.get("results", [])
            logger.info("搜索来源 | provider=%s | count=%s | domains=%s", name, len(results),
                        list(dict.fromkeys(urlparse(str(r.get("url") or "")).hostname for r in results)))
            if evidence_mode:
                usage = payload.get("usage")
                credits = usage.get("credits") if isinstance(usage, dict) else None
                credits = credits if type(credits) in (int, float) and 0 <= credits < float("inf") else None
                logger.info("证据搜索 | provider=%s results=%s credits=%s", name, len(results), credits)
                if not results:
                    empty_source = name
                    continue
                return {"source": name, "answer": None, "results": results}
            if result_filter is not None:
                # 实体过滤必须早于正文压缩和近期新闻截取，否则正确结果可能先被丢掉。
                results = result_filter(results)
            results = _compact(results, news)
            if news:
                # 只限制最终新闻数；上游仍多取候选，避免过滤前就丢掉正确结果。
                results = results[: settings.WEBSEARCH_RECENT_RESULT_LIMIT]
            if (news or require_sources or (search_period and "start" in search_period) or result_filter is not None) and not results:
                empty_source = name
                continue
            return {
                "source": name,
                # 使用实体过滤时不能透传供应商的未校验短答案，统一用过滤后的结果摘要。
                "answer": None
                if news or require_sources or (search_period and "start" in search_period) or result_filter is not None
                else payload.get("answer"),
                "results": results,
            }
        except Exception as exc:
            if isinstance(exc, ModelServiceError) and exc.status_code == 504:
                raise
            remaining_budget_ms()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("补查阶段时间用尽") from exc
            # 某个源挂了不影响整体，记下原因换下一个
            logger.warning("搜索源 %s 失败：%s", name, type(exc).__name__)
            errors.append(f"{name}: {type(exc).__name__}")

    if empty_source:
        return {"source": empty_source, "answer": None, "results": []}
    raise RuntimeError("所有搜索源都失败了 -> " + "; ".join(errors))
