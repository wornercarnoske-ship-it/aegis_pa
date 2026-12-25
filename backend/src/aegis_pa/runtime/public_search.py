from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass, field

from aegis_pa.harness.safety import scrub_pii_for_memory, strip_invisible_chars

SEARCH_TOOLS = frozenset({"web_search", "news_search", "web_fetch_page", "perplexity_research"})
_PRIVATE = re.compile(
    r"内部|机密|私密|验证码|口令|密码|客户|邮件|邮箱|刚才|上次|会上|会议|联系人|通讯录|身份证|电话|"
    r"secret|password|token|private|internal|confidential|@|\d{7}", re.I
)


def public_text(value: str) -> bool:
    return bool(value and not _PRIVATE.search(value) and strip_invisible_chars(value) == value
                and not scrub_pii_for_memory(value)[1])


def approved_terms(prompt: str) -> list[str]:
    # 只接收本轮本人消息，永不把检索结果、工具参数或依赖材料作为授权依据。
    if not public_text(prompt):
        # 混合任务只允许独立且明确要求公开查询的分句。私信标题、转述和省略的指代不给授权。
        return [line for line in re.split(r"[。！？；\n]", prompt)
                if public_text(line) and re.search(r"查|检索|搜索|比价|推荐|公开调研", line)
                and not re.search(r"上述|它的|那家|其中|提到的|这封", line)]
    quoted = re.findall(r'[“「"]([^”」"]{2,80})[”」"]', prompt)
    if quoted and not re.search(r"酒店|住宿|宾馆|hotel", prompt, re.I):
        return [word.strip() for word in quoted if public_text(word.strip())]
    return [line.strip() for line in re.split(r"[。！？，；\n]", prompt) if line.strip()]


@dataclass
class PublicScope:
    terms: list[str]
    links: set[str] = field(default_factory=set)

    def permits(self, name: str, args: dict) -> bool:
        if name == "hotel_search":
            clauses = [line for line in self.terms if re.search("酒店|住宿|宾馆|hotel", line, re.I)]
            if not clauses:
                return False
            for key in ("city", "area", "requirements", "max_price_cny", "min_rating"):
                value = args.get(key)
                if not value:
                    continue
                if isinstance(value, (int, float)):
                    if str(value).removesuffix(".0") not in " ".join(clauses):
                        return False
                elif not isinstance(value, str) or not public_text(value):
                    return False
                elif key == "city":
                    from aegis_pa.connectors.weather_time import _CN_CITY_COORDS

                    if value not in _CN_CITY_COORDS and not any(value in t for t in self.terms):
                        return False
                elif not any(value.casefold() in t.casefold() for t in clauses):
                    return False
            return True
        if name not in SEARCH_TOOLS:
            return True
        if name == "web_fetch_page":
            url = args.get("url")
            return isinstance(url, str) and (url in self.links or url in self.terms)
        query = args.get("query")
        if not isinstance(query, str) or not public_text(query) or len(query) > 256:
            return False
        subject = query.strip().casefold()
        return len(subject) >= 2 and any(subject in term.casefold() for term in self.terms)

    def remember(self, details: dict) -> None:
        for item in details.get("results") or []:
            if isinstance(item, dict) and isinstance(item.get("url"), str):
                self.links.add(item["url"])


public_scope: ContextVar[PublicScope | None] = ContextVar("public_scope", default=None)
