# websearch 模块；六步职责见同目录 README，原位置：service/router.py 的搜索分支及原结果过滤。
"""优先保留命中实体的结果；全部未命中时交给摘要模型判断。"""

import logging
import re
import unicodedata
from urllib.parse import urlparse

logger = logging.getLogger("aegis_pa.qa.websearch")


def normalize_required_entity_terms(terms: list[str], question: str) -> list[str]:
    """Reduce redundant filter terms, retaining explicit question entities first."""
    unique = {}
    for term in terms:
        key = WebSearchValidation._normalize(term)
        if key:
            unique.setdefault(key, term.strip())
    if len(unique) <= 4:
        return list(unique.values())
    target = WebSearchValidation._normalize(question)
    ranked = sorted(unique, key=lambda key: (key not in target, -len(key)))
    return [unique[key] for key in ranked[:4]]


class WebSearchValidation:
    """根据明确实体过滤搜索结果；没有实体时不做过滤。"""

    def __init__(
        self,
        required_entity_terms: list[str] | None = None,
        websearch_need_url: bool = False,
    ) -> None:
        self.required_entity_terms = tuple(
            dict.fromkeys(
                self._normalize(term)
                for term in required_entity_terms or []
                if isinstance(term, str) and term.strip()
            )
        )
        self.websearch_need_url = websearch_need_url
        # 域名用的词：每个实体的第一个词和整个实体，例如 Claude Code → claude、claudecode。
        # 结果标题摘要都没写到实体、但域名某一段正好等于这些词（platform.claude.com），
        # 视为该公司自己的页面保留：官方模型页常只写“Claude Opus 5”，不写“Claude Code”。
        self.domain_terms = frozenset(
            word
            for term in required_entity_terms or []
            if isinstance(term, str) and term.strip()
            for word in (self._normalize(term.split()[0]), self._normalize(term))
            if word
        )
        self.input_count = 0
        self.output_count = 0

    @staticmethod
    def _normalize(value: object) -> str:
        return re.sub(r"[\s_\-‐‑‒–—]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())

    def filter_results(self, results: list[dict]) -> list[dict]:
        """标题或摘要命中任一实体时保留；全部未命中时放行原候选。"""
        self.input_count = len(results)
        if not self.required_entity_terms:
            self.output_count = self.input_count
            return results

        patterns = {
            term: re.compile(
                (r"(?<![0-9])" if term[0].isdigit() else "")
                + re.escape(term)
                + (r"(?![0-9.])" if term[-1].isdigit() else "")
            )
            for term in self.required_entity_terms if term
        }
        filtered = []
        for index, item in enumerate(results, 1):
            searchable = [self._normalize(item.get(field)) for field in ("title", "snippet")]
            matched_terms = [
                term for term, pattern in patterns.items()
                if any(pattern.search(text) for text in searchable)
            ]
            domain_matched = not matched_terms and self._domain_matches(item)
            if matched_terms or domain_matched:
                filtered.append(item)
        if results and not filtered:
            # 调试记录：实体过滤全部未命中时放行原候选的数量，仅用于排查，业务逻辑不读取。
            logger.info("🐞 调试日志 | WebSearch | 实体过滤全部未命中，放行原候选 | 数量=%d", len(results))
            filtered = results
        self.output_count = len(filtered)
        return filtered

    def _domain_matches(self, item: dict) -> bool:
        """域名按“.”切段，某一段与实体词完全相等才算。

        用相等不用包含：claudelog.com 的 claudelog 包含 claude，但它是第三方站；
        github.com/anthropics 的 anthropics 在路径里，不在域名里，也不算。
        URL 可能已被 prepare_results 删掉，这时用它留下的 source（域名）。
        """
        host = urlparse(str(item.get("url") or "")).netloc or str(item.get("source") or "")
        labels = host.lower().removeprefix("www.").split(".")
        return any(label in self.domain_terms for label in labels)

    @staticmethod
    def strip_urls(results: list[dict]) -> list[dict]:
        """删除 URL 前保留来源域名，供新闻摘要展示来源。"""
        cleaned = []
        for item in results:
            result = {key: value for key, value in item.items() if key != "url"}
            url = str(item.get("url") or "")
            if url and not result.get("source"):
                source = urlparse(url).netloc.removeprefix("www.")
                if source:
                    result["source"] = source
            cleaned.append(result)
        return cleaned

    def prepare_results(self, results: list[dict]) -> list[dict]:
        """调用方明确需要 URL 时保留，否则统一删除。"""
        return results if self.websearch_need_url else self.strip_urls(results)

    def validate_results(self, results: list[dict]) -> list[dict]:
        """先按请求参数整理 URL，再执行实体过滤。"""
        return self.filter_results(self.prepare_results(results))


__all__ = ["WebSearchValidation"]
