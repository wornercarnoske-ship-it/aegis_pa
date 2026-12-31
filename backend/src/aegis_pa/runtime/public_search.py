from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass, field

from aegis_pa.runtime.hotel_budget import HOTEL_TOPIC, nightly_budget, price_value
from aegis_pa.harness.safety import scrub_pii_for_memory, strip_invisible_chars

SEARCH_TOOLS = frozenset({"web_search", "news_search", "web_fetch_page", "perplexity_research"})
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>'\"」”），。；！？\])]+")
_PRIVATE = re.compile(
    r"机密|私密|验证码|口令|通讯录|身份证|客户|邮件|邮箱|刚才|上次|会上|联系人|"
    r"内部(?:文件|资料|信息|文档|汇报|会议|报价|通知|群|消息|系统)|"
    r"(?:我的|个人|登录|账号|邮箱|Wi-?Fi)?密码(?!学)|"
    r"(?:刚才的?|上次的?|内部|周|例|评审)会议?|会议(?:纪要|记录|原话|总结)|"
    r"(?:我的|他的|她的|私人|联系)电话|手机号|"
    r"(?:access|refresh|auth|bearer|session|oauth|secret)[ _-]?token|api[_-]token|"
    r"\b(?:secret|password|confidential)\b|"
    r"(?<!\d)1[3-9]\d{9}(?!\d)|@",
    re.I,
)
_LOOKUP_VERB_RE = re.compile(r"(?<!检)查|搜|检索|搜索|比价|推荐|公开调研|看下|看一下|了解|\b(?:search|find|check|compare|lookup)\b", re.I)
_BACKREF_RE = re.compile(r"上述|它的|那家|其中|提到的|这封|那个|里面|这里|该封|该邮件")
_MIXED_CLAUSE_SEP_RE = re.compile(
    r"[。！？；，,\n]+|(?:\s*(?:顺便|并且|同时|并把|并给|再帮我|再把)\s*)"
)
_COMMA_RE = re.compile(r"[，,]+")
_RESEARCH_OUTPUT_RE = re.compile(
    r"^(?:请|再|并|最后|重点|帮我)*(?:整理|总结|列出|汇总|归纳|输出|做成|制成|给出|标注|附上)"
    r"|^(?:summarize|list|outline|format|include)\b", re.IGNORECASE,
)
_PRIVATE_CONTAINER_TAIL_RE = re.compile(
    r"(?:的|里|中).{0,6}(?:邮件|信件|消息|纪要|记录|报告|文档|内容|附件)"
    r"|(?:邮件|信件|消息|纪要|记录|报告|文档|内容|附件)(?:里|中)?(?:说了|写了|提到|内容|详情)?\s*$"
)
_PRIVATE_TOPIC_PREFIX_RE = re.compile(r"关于|主题|标题|发件人|那封|这封")


def _split_outside_quotes(text: str, sep_re: re.Pattern[str]) -> list[str]:
    """Split text by `sep_re` only outside quotation marks so quoted private titles stay intact."""
    spans: list[tuple[int, int]] = []
    depth = 0
    in_ascii_quote = False
    openers = {"“": "”", "「": "」"}
    closers = {"”", "」"}
    stack: list[str] = []
    protected_start: int | None = None
    for idx, ch in enumerate(text):
        if ch == '"' and not stack:
            if not in_ascii_quote:
                in_ascii_quote = True
                protected_start = idx
            else:
                in_ascii_quote = False
                if protected_start is not None:
                    spans.append((protected_start, idx + 1))
                    protected_start = None
            continue
        if in_ascii_quote:
            continue
        if ch in openers:
            if not stack:
                protected_start = idx
            stack.append(openers[ch])
            depth += 1
        elif ch in closers and stack and ch == stack[-1]:
            stack.pop()
            depth -= 1
            if not stack and protected_start is not None:
                spans.append((protected_start, idx + 1))
                protected_start = None

    def _inside_quote(pos: int) -> bool:
        return any(start <= pos < end for start, end in spans)

    parts: list[str] = []
    cursor = 0
    for match in sep_re.finditer(text):
        if _inside_quote(match.start()):
            continue
        segment = text[cursor : match.start()].strip()
        if segment:
            parts.append(segment)
        cursor = match.end()
    tail = text[cursor:].strip()
    if tail:
        parts.append(tail)
    return parts


def public_text(value: str) -> bool:
    if not value or strip_invisible_chars(value) != value:
        return False
    # Strip valid public URLs before private regex/PII checks so numeric article/arXiv IDs aren't false-flagged.
    cleaned = _URL_IN_TEXT_RE.sub(" ", value)
    return bool(not _PRIVATE.search(cleaned) and not scrub_pii_for_memory(cleaned)[1])


def approved_terms(prompt: str, *, voice: bool = False) -> list[str]:
    # 只接收本轮本人消息，永不把检索结果、工具参数或依赖材料作为授权依据。
    if voice:
        # Validate the original request before extracting quoted names or splitting lists.
        from aegis_pa.intent.privacy import is_public_question
        from aegis_pa.memory.team_plan import eligible

        if not is_public_question(prompt):
            # In a private utterance "check" can still refer to the inbox or calendar.
            # Only independent, explicitly public research can grant new search terms.
            if any(mark in prompt for mark in '"“”「」『』‘’\''):
                return []
            return [
                clause
                for clause in _split_outside_quotes(prompt, _MIXED_CLAUSE_SEP_RE)
                if eligible(clause) == "research" and is_public_question(clause)
                and not _BACKREF_RE.search(clause)
            ]
    if not public_text(prompt):
        # 混合任务只允许独立且明确要求公开查询的分句或同动词下的纯公开并列项。
        # 私信标题、带引号的私有对象、转述和省略指代一律不给授权。
        terms: list[str] = []
        enum_re = re.compile(r"、+")
        for clause in _split_outside_quotes(prompt, _MIXED_CLAUSE_SEP_RE):
            if not _LOOKUP_VERB_RE.search(clause):
                continue
            if public_text(clause) and not _BACKREF_RE.search(clause):
                terms.append(clause)
                continue
            if "、" not in clause or _PRIVATE_CONTAINER_TAIL_RE.search(clause):
                continue
            items = _split_outside_quotes(clause, enum_re)
            if len(items) < 2 or _PRIVATE_TOPIC_PREFIX_RE.search(items[0]):
                continue
            for item in items:
                if public_text(item) and not _BACKREF_RE.search(item):
                    terms.append(item)
        return terms
    quoted = re.findall(r'[“「"]([^”」"]{2,80})[”」"]', prompt)
    if quoted and not re.search(r"酒店|住宿|宾馆|民宿|hotel", prompt, re.I):
        q_terms = [word.strip() for word in quoted if public_text(word.strip())]
        # If the user asks a specific question around the quoted entity (e.g. "“疯狂动物城2”什么时候上映"),
        # retain the surrounding public clauses too; keep strict quote-only lock for explicit research lists ("公开调研「A」和「B」").
        if re.search(r"公开调研|对比|比较", prompt) and len(q_terms) >= 2:
            return q_terms
        extra = [line.strip() for line in re.split(r"[。！？，；\n]", prompt) if line.strip() and public_text(line.strip())]
        return list(dict.fromkeys([*q_terms, *extra]))
    return [line.strip() for line in re.split(r"[。！？；\n]|(?<!\d)，|，(?!\d)", prompt) if line.strip()]


_TOKEN_RE = re.compile(r"(?<![a-z0-9])[a-z][\u4e00-\u9fff]{1,2}|[a-z0-9][a-z0-9._+-]*|[\u4e00-\u9fff]+")
_YEAR_RE = re.compile(r"20\d{2}")
_DAY_OR_COUNT_RE = re.compile(r"(?:[1-9]|[12]\d|3[01])")
_ISO_DATE_RE = re.compile(r"20\d{2}-\d{2}-\d{2}")

# Zero-sensitivity search modifiers (time, recency, generic search qualifiers) that cannot exfiltrate private data.
_SEARCH_MODIFIERS = frozenset({
    "本周", "本周内", "这周", "近一周", "一周", "最近", "近期", "最新", "今日", "今天", "本月", "今年",
    "当前", "当下", "新闻", "要闻", "重要新闻", "大事件", "重大", "重要", "热点", "动态", "资讯", "消息",
    "进展", "趋势", "发布", "报道", "汇总", "综述", "总结", "概览", "攻略", "推荐", "对比", "比较", "评测",
    "价格", "定价", "费用", "收费", "价格表", "行情", "股价", "汇率", "天气", "预报", "官网", "官方",
    "文档", "教程", "指南", "介绍", "分析", "解读", "排查", "解决", "方案", "配置", "版本", "参数",
    "事件", "领域", "行业", "相关", "情况", "信息",
    "latest", "recent", "today", "this", "week", "weekly", "month", "year", "now", "current",
    "breaking", "top", "major", "important", "key", "hot", "highlights", "news", "update", "updates",
    "summary", "overview", "report", "guide", "review", "comparison", "compare",
    "price", "prices", "pricing", "cost", "costs", "fee", "fees", "rate", "rates", "api", "docs",
    "weather", "forecast", "official", "trend", "trends", "industry", "release", "releases",
    "announcement", "announcements", "and", "or", "in", "of", "for", "the", "per", "million", "input", "output",
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
    "january", "february", "march", "april", "june", "july", "august", "september", "october",
    "november", "december",
})

# Bidirectional public domain synonyms; a group activates ONLY when one of its words is already in approved terms.
_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"ai", "人工智能", "artificial", "intelligence", "大模型", "llm", "aigc", "生成式ai"}),
    frozenset({"眼镜", "智能眼镜", "glasses", "eyewear", "smartglasses"}),
    frozenset({"gpt", "gpt-4", "gpt-4o", "openai", "chatgpt"}),
    frozenset({"k8s", "kubernetes", "kubectl"}),
    frozenset({"科技", "技术", "tech", "technology"}),
    frozenset({"新闻", "要闻", "资讯", "动态", "热点", "news"}),
    frozenset({"酒店", "宾馆", "住宿", "hotel", "hotels"}),
    frozenset({"天气", "气温", "气象", "预报", "weather", "forecast"}),
    frozenset({"股价", "股票", "行情", "stock", "stocks", "share", "shares"}),
    frozenset({"汇率", "换算", "fx", "forex", "exchange", "rate"}),
    frozenset({"财经", "金融", "经济", "finance", "financial", "economy"}),
    frozenset({"价格", "定价", "收费", "费用", "price", "prices", "pricing", "cost"}),
)

_RESEARCH_MODIFIERS = frozenset({
    "热门", "主流", "产品", "型号", "功能", "规格", "品牌", "排名", "排行", "横评", "测评",
    "续航", "重量", "优缺点", "性能", "口碑", "销量", "参数", "区别", "体验",
    "popular", "best", "vs", "reviews", "features", "specs", "battery", "life", "weight",
    "models", "products", "brands", "smart", "ranking", "performance", "ratings", "sales",
})

_HOTEL_REQ_MODIFIERS = frozenset({
    "入住", "退房", "一晚", "两晚", "晚", "近地铁", "地铁", "地铁口", "交通方便", "交通便利", "交通",
    "便利", "方便", "评分高", "高评分", "高分", "评分", "口碑好", "口碑", "好评", "性价比", "性价比高",
    "位置好", "附近", "周边", "商圈", "一带", "步行", "安静", "舒适", "干净", "卫生", "商务", "出差",
    "优质", "服务好", "设施好", "推荐", "仅比价", "不下单",
    "延迟退房", "无烟", "无烟房", "含早", "早餐", "免费取消", "双床", "大床", "大床房", "预算", "以内",
    "宠物", "带宠物", "可带宠物", "可以带宠物", "亲子", "家庭", "停车", "免费停车", "健身房", "泳池",
    "高", "好", "近",
})
_HOTEL_AREA_MODIFIERS = frozenset({"附近", "周边", "商圈", "一带", "区域", "市中心", "中心", "区", "地铁站", "站"})

_CJK_GLUE_CHARS = frozenset({
    "和", "与", "及", "的", "中", "新", "大", "内", "近", "年", "月", "日", "号", "周", "条", "个", "家", "篇", "可", "能", "以",
})
_HOTEL_STAY = re.compile(r"(?:[1-9]\d?|[一二两三四五六七八九十]{1,3})\s*晚")
_HOTEL_STAY_CHANGE = re.compile(rf"(?:改成|改为|共)?(?:住|入住|连住)?\s*({_HOTEL_STAY.pattern})")
_HOTEL_AREA_CHANGE = re.compile(
    r"(?:改成|改为|改到|换成|换到)([\u4e00-\u9fff]{2,24})(?:附近|周边|一带|周围)"
)
_SINGLE_ALPHA_CJK_RE = re.compile(r"[a-z][\u4e00-\u9fff]+")


def _active_synonyms(terms_norm: str) -> set[str]:
    active: set[str] = set()
    for group in _SYNONYM_GROUPS:
        if any(word in terms_norm for word in group):
            active.update(group)
    return active


def _cjk_covered(chunk: str, terms_norm: str, modifiers: frozenset[str], synonyms: set[str]) -> tuple[bool, bool]:
    """Check if every character of a CJK token is covered by approved terms, active synonyms, or modifiers."""
    n = len(chunk)
    # dp[i] = (reachable, matched_substantive_anchor)
    dp: list[tuple[bool, bool]] = [(False, False)] * (n + 1)
    dp[0] = (True, False)
    for i in range(n):
        reach, anchor = dp[i]
        if not reach:
            continue
        for j in range(i + 1, n + 1):
            sub = chunk[i:j]
            if len(sub) >= 2 and sub in terms_norm:
                is_anchor = (sub not in modifiers) or (sub in synonyms)
                prev_r, prev_a = dp[j]
                dp[j] = (True, prev_a or anchor or is_anchor)
            elif sub in synonyms:
                prev_r, prev_a = dp[j]
                dp[j] = (True, prev_a or anchor or True)
            elif sub in modifiers or (len(sub) == 1 and sub in _CJK_GLUE_CHARS):
                prev_r, prev_a = dp[j]
                dp[j] = (True, prev_a or anchor)
    return dp[n]


def _query_grounded_in_terms(
    query: str,
    terms: list[str],
    extra_modifiers: frozenset[str] = frozenset(),
    *,
    require_substantive_anchor: bool = True,
) -> bool:
    if not terms:
        return False
    subject = query.strip().casefold()
    if len(subject) < 2:
        return False
    terms_list = [t.casefold() for t in terms if t.strip()]
    if any(subject in t for t in terms_list):
        return True
    terms_norm = " ".join(terms_list)
    tokens = _TOKEN_RE.findall(subject)
    # Unsupported scripts must not become an unchecked suffix of an otherwise valid query.
    if not tokens or any(ch.isalnum() for ch in _TOKEN_RE.sub("", subject)):
        return False
    synonyms = _active_synonyms(terms_norm)
    modifiers = _SEARCH_MODIFIERS | extra_modifiers
    matched_anchor = False
    for tok in tokens:
        if tok.isascii():
            if len(tok) >= 2 and tok in terms_norm:
                if tok not in modifiers or tok in synonyms:
                    matched_anchor = True
                continue
            if len(tok) == 1 and any(tok in m for m in _SINGLE_ALPHA_CJK_RE.findall(terms_norm)):
                matched_anchor = True
                continue
            if tok in synonyms:
                matched_anchor = True
                continue
            if (
                tok in modifiers
                or _YEAR_RE.fullmatch(tok)
                or _DAY_OR_COUNT_RE.fullmatch(tok)
                or _ISO_DATE_RE.fullmatch(tok)
            ):
                continue
            return False
        elif any(ch.isascii() for ch in tok):
            if tok in terms_norm:
                matched_anchor = True
                continue
            return False
        else:
            covered, has_anchor = _cjk_covered(tok, terms_norm, modifiers, synonyms)
            if not covered:
                return False
            if has_anchor:
                matched_anchor = True
    return matched_anchor if require_substantive_anchor else True


_PRIVATE_TOKEN_RE = re.compile(
    r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}"
    r"|(?<![a-z0-9_])(?:mu|ca|cz|hu|fm|ho|zh|3u|9c|sc|nh|jl|ua|aa|dl)\d{3,4}(?![a-z0-9_])"
    r"|(?<![a-z0-9_])[a-z]{2,8}-\d{4,12}(?:-\d{2,8})?(?![a-z0-9_])"
    r"|(?<!\d)\d{5,}(?!\d)",
    re.I,
)
_CJK_FILLER_BIGRAMS = frozenset({
    "帮我", "帮忙", "麻烦", "请问", "一下", "搜索", "检索", "查找", "查下", "查一", "搜一", "搜下",
    "看看", "看下", "了解", "知道", "告诉", "总结", "整理", "分析", "对比", "比较", "推荐", "介绍",
    "现在", "目前", "当前", "最近", "近期", "最新", "今天", "明天", "昨天", "本周", "这周", "今年",
    "什么", "怎么", "如何", "哪些", "哪个", "多少", "是否", "能否", "可以", "应该", "需要", "有关",
    "关于", "顺便", "同时", "并且", "以及", "或者", "还有", "一些", "几个", "主要", "重要", "热点",
    "新闻", "资讯", "动态", "消息", "信息", "情况", "内容", "问题", "方面", "东西", "地方", "方法",
})


def _extract_private_tokens(text: str, *, allowed_norm: str = "") -> set[str]:
    """Extract high-signal sensitive tokens from private context that must never leak into web search."""
    found: set[str] = set()
    for match in _PRIVATE_TOKEN_RE.finditer(text or ""):
        tok = match.group(0).strip().casefold()
        if not tok or len(tok) < 5:
            continue
        # Skip plain calendar years or YYYYMMDD dates unless explicitly suspicious
        if re.fullmatch(r"20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])", tok):
            continue
        if allowed_norm and tok in allowed_norm:
            continue
        found.add(tok)
    return found


def _has_topic_anchor(query: str, terms: list[str]) -> bool:
    """Verify the search query shares at least one substantive topic anchor with the user's approved terms."""
    if not terms:
        return False
    subject = query.strip().casefold()
    if len(subject) < 2:
        return False
    terms_list = [t.casefold() for t in terms if t.strip()]
    if any(subject in t for t in terms_list):
        return True
    terms_norm = " ".join(terms_list)
    synonyms = _active_synonyms(terms_norm)
    q_tokens = _TOKEN_RE.findall(subject)
    for tok in q_tokens:
        if tok.isascii():
            if len(tok) >= 2 and tok in terms_norm and (tok not in _SEARCH_MODIFIERS or tok in synonyms):
                return True
            if tok in synonyms and tok not in _SEARCH_MODIFIERS:
                return True
            if len(tok) == 1 and any(tok in m for m in _SINGLE_ALPHA_CJK_RE.findall(terms_norm)):
                return True
        elif any(ch.isascii() for ch in tok):
            if tok in terms_norm:
                return True
        else:
            # Check active non-generic synonyms or any 2-char non-filler CJK overlap with user's approved terms.
            if tok in synonyms and tok not in _SEARCH_MODIFIERS:
                return True
            for i in range(len(tok) - 1):
                bg = tok[i : i + 2]
                if bg in terms_norm and bg not in _CJK_FILLER_BIGRAMS and bg not in _SEARCH_MODIFIERS:
                    return True
            for syn in synonyms:
                if not syn.isascii() and len(syn) >= 2 and syn not in _SEARCH_MODIFIERS and syn in tok:
                    return True
    return False


@dataclass
class PublicScope:
    terms: list[str]
    links: set[str] = field(default_factory=set)
    forbidden_tokens: set[str] = field(default_factory=set)
    strict_exfil_guard: bool = False
    hotel_limit: int | float | None = None
    hotel_budget_state: str = "absent"
    hotel_revision: int = 0
    hotel_area: str | None = None
    hotel_stay: str | None = None
    hotel_checkin: str | None = None
    hotel_only: bool = False
    verified_city: str | None = None

    enforce_location: bool = False
    inline_hotel: bool = False
    require_room_prices: bool = False
    voice: bool = False
    research_seed: str = ""
    research_done: bool = False
    research_pending: bool = False

    def __post_init__(self):
        if self.hotel_limit is not None and self.hotel_budget_state == "absent":
            self.hotel_budget_state = "set"
        if self.hotel_budget_state == "absent" and self.has_hotel_goal:
            budget = nightly_budget(" ".join(self.terms))
            self.hotel_budget_state, self.hotel_limit = budget.state, budget.value

    def bind_research(self, owner_text: str, domains: list[str] | None) -> None:
        """Only an independently public, single-topic owner request can seed a lookup."""
        self.research_seed = ""
        selected = set(domains or ())
        if not self.terms or self.hotel_only:
            return
        from aegis_pa.intent.privacy import is_public_question

        text = owner_text.strip().rstrip("。！？，；").rstrip()
        if not is_public_question(text):
            # Preserve explicit lodging filters on a travel task, never reuse them for
            # a general search. A planner can also omit domains on an unclassified turn.
            if "web_research" not in selected and self.has_hotel_goal and not self.voice:
                self.hotel_only = True
            else:
                self.terms = approved_terms(owner_text, voice=True)
                self.strict_exfil_guard = True
            return
        if "web_research" not in selected or selected - {"web_research", "public_kb"}:
            return
        if len(text) > 256 or _URL_IN_TEXT_RE.search(text) or _BACKREF_RE.search(text):
            return
        clauses = _split_outside_quotes(text, _MIXED_CLAUSE_SEP_RE)
        if not clauses or clauses != _split_outside_quotes(text, _COMMA_RE):
            return
        topic, *outputs = clauses
        if outputs:
            # Output instructions describe the report. They authorize no new search
            # terms, even when the model copies a name from them into a query.
            if not all(_RESEARCH_OUTPUT_RE.match(part) for part in outputs):
                return
            if self.terms != approved_terms(owner_text) or not is_public_question(topic):
                return
            if approved_terms(topic) != [topic]:
                return
            self.terms = [topic]
        if self.terms != [topic]:
            return
        self.research_seed = topic
        self.strict_exfil_guard = True

    def bind_hotel_city(self, city: str) -> None:
        if not self.voice or not self.enforce_location or not public_text(city) or not any(
            city in term for term in self.terms
        ):
            raise ValueError("Unbound lodging destination")
        self.verified_city = city
        self.hotel_only = True
        if not self.has_hotel_goal:
            self.terms.append("酒店")

    def inherit_locations(self, locations: list[str]) -> None:
        """Only the caller can bind an owner-sourced snapshot, never a tool response."""
        self.enforce_location = True
        for value in locations:
            if not re.fullmatch(r"[\w .'-]{2,64}", value) or not public_text(value):
                raise ValueError("Invalid inherited location")
            if value not in self.terms:
                self.terms.append(value)

    @property
    def has_hotel_goal(self) -> bool:
        if any(HOTEL_TOPIC.search(term) for term in self.terms):
            return True
        # A nightly rate denotes lodging. "房价" alone can also mean a home sale.
        terms = " ".join(self.terms)
        return "房价" in terms and bool(_HOTEL_STAY.search(terms) or "每晚" in terms)

    def refine_hotel(self, message: str, *, waiting=False) -> None:
        """Apply explicit owner corrections to the current hotel lookup, never general web search."""
        if not self.has_hotel_goal:
            return
        if not public_text(message) or self._leaks_private(message) or _URL_IN_TEXT_RE.search(message):
            return
        previous = self.hotel_budget_state, self.hotel_limit, self.hotel_area, self.hotel_stay, self.hotel_checkin
        # Do not cut a number at the thousands separator. A mixed private
        # correction must never become approval for a public lookup.
        budget = nightly_budget(message, waiting=waiting)
        for part in re.split(r"[。；;\n]+|(?<!\d)[，,]|[，,](?!\d)", message):
            clause = part.strip()
            parsed = nightly_budget(clause, waiting=waiting, correction=True)
            if parsed.state != "absent":
                if budget.state == "clarify":
                    parsed = budget
                self.hotel_budget_state = parsed.state
                if parsed.state in {"set", "clear"}:
                    self.hotel_limit = parsed.value
            if area := _HOTEL_AREA_CHANGE.fullmatch(clause):
                self.hotel_area = area[1]
            if stay := _HOTEL_STAY_CHANGE.fullmatch(clause):
                self.hotel_stay = stay[1]
            if checkin := re.fullmatch(r"(?:改到|改为|换到)?((?:1[0-2]|0?[1-9])月(?:3[01]|[12]\d|0?[1-9])[号日]入住)", clause):
                from datetime import datetime

                try:
                    datetime.strptime("2000年" + checkin[1].replace("号", "日"), "%Y年%m月%d日入住")
                except ValueError:
                    continue
                self.hotel_checkin = checkin[1]
        if previous != (self.hotel_budget_state, self.hotel_limit, self.hotel_area, self.hotel_stay, self.hotel_checkin):
            self.hotel_revision += 1

    def _resume_hotel_args(self, args: dict) -> None:
        """Use the owner's confirmed criteria when a resumed lookup omits or stringifies them."""
        city = args.get("city")
        if isinstance(city, str):
            city = args["city"] = city.strip()
        if city is None or city == "":
            # Never pick a city from the main chat or a model's earlier answer.
            # For unknown or ambiguous places, let the model repair the call.
            from aegis_pa.connectors.weather_time import _CN_CITY_COORDS

            cities = {name for name in _CN_CITY_COORDS if any(name in t for t in self.terms)}
            if len(cities) == 1:
                name = next(iter(cities))
                if any(re.search(rf"{name}市?的?(?:酒店|宾馆|住宿|民宿)", t) for t in self.terms):
                    args["city"] = name
        price = args.get("max_price_cny")
        if price is None or price == "":
            args["max_price_cny"] = self.hotel_limit
        elif isinstance(price, str):
            amount = price.strip().removesuffix("元").strip()
            if price_value(amount) == price_value(str(self.hotel_limit)):
                args["max_price_cny"] = self.hotel_limit
        # A model-proposed default must not become a new filter or keep a
        # legitimate search from running. Preserve explicit and private values
        # for the policy checks below, including any conflicting corrections.
        area = args.get("area")
        if not self.hotel_area and area in ("不限", "全市", "不限区域", "无"):
            args.pop("area")
        rating = args.get("min_rating")
        if (type(rating) in (int, float) and 0 <= rating <= 5
                and not any(re.search(r"评分|口碑|好评|高分|星级|星|rating|\d(?:\.\d)?分", t, re.IGNORECASE)
                            for t in self.terms)):
            args.pop("min_rating")

    def apply_hotel_filters(self, args: dict) -> None:
        """Fill optional fields from owner corrections, never from tool output."""
        if self.verified_city:
            args.setdefault("city",self.verified_city)
        if self.hotel_only and self.hotel_limit is not None and self.has_hotel_goal:
            self._resume_hotel_args(args)
        if self.hotel_limit is not None:
            args.setdefault("max_price_cny", self.hotel_limit)
        if self.hotel_area:
            args.setdefault("area", self.hotel_area)
        if self.hotel_checkin:
            preference = args.get("requirements") or ""
            if not isinstance(preference, str):
                return
            preference = re.sub(r"\d{1,2}月\d{1,2}[日号](?:入住)?", "", preference)
            args["requirements"] = f"{preference} {self.hotel_checkin}".strip()
        if self.hotel_stay:
            preference = args.get("requirements") or ""
            if not isinstance(preference, str):
                return  # permits() rejects non-text requirements before execution.
            if _HOTEL_STAY.search(preference):
                args["requirements"] = _HOTEL_STAY.sub(self.hotel_stay, preference)
            else:
                args["requirements"] = f"{preference} {self.hotel_stay}".strip()

    def record_private_context(self, text: str) -> None:
        if not text:
            return
        # After an account read, do not repair a model proposal using other context.
        self.research_seed = ""
        self.strict_exfil_guard = True
        allowed_norm = " ".join(t.casefold() for t in self.terms)
        self.forbidden_tokens.update(_extract_private_tokens(text, allowed_norm=allowed_norm))

    def _leaks_private(self, value: str) -> bool:
        if not self.forbidden_tokens:
            return False
        low = value.casefold()
        return any(tok in low for tok in self.forbidden_tokens)

    def is_seed_search(self, name: str, args: dict) -> bool:
        return bool(
            self.research_seed and name in SEARCH_TOOLS and name != "web_fetch_page"
            and args.get("query") == self.research_seed
        )

    def prepare(self, name: str, args: dict) -> bool:
        """Validate or replace a search proposal before deduplication and execution."""
        if not self.research_seed or name not in SEARCH_TOOLS or name == "web_fetch_page":
            return self.permits(name, args)
        from aegis_pa.intent.privacy import is_public_question

        query = args.get("query")
        if (
            not isinstance(query, str) or len(query) > 256 or not is_public_question(query)
            or self._leaks_private(query) or _URL_IN_TEXT_RE.search(query)
        ):
            return False
        if self.permits(name, args):
            # Only validated time filters can reach a provider, including from subagents.
            return "time_range" not in args or args["time_range"] in ("day", "week", "month", "year")
        # Never forward guessed names, arbitrary modifiers, or extra tool arguments.
        # The search provider can discover brands from the user's approved topic.
        if not _has_topic_anchor(query, self.terms):
            return False
        safe = {"query": self.research_seed}
        if not self.permits(name, safe):
            return False
        args.clear()
        args.update(safe)
        return True

    def permits(self, name: str, args: dict) -> bool:
        if name == "hotel_search":
            if not self.has_hotel_goal or self.hotel_budget_state == "clarify":
                return False
            if self.verified_city and args.get("city") != self.verified_city:
                return False
            if self.enforce_location or (self.hotel_only and self.hotel_limit is not None):
                # The public city directory verifies names, not the owner's destination.
                city = args.get("city")
                if not isinstance(city, str) or not (name_in_goal := city.strip().removesuffix("市")):
                    return False
                if not any(name_in_goal.casefold() in t.casefold() for t in self.terms):
                    return False
            all_terms_text = " ".join(self.terms)
            all_terms_nocomma = re.sub(r"(?<=\d),(?=\d{3}\b)", "", all_terms_text)
            for key in ("city", "area", "requirements", "max_price_cny", "min_rating"):
                value = args.get(key)
                if key == "max_price_cny":
                    if value != self.hotel_limit or isinstance(value, bool):
                        return False
                    continue
                if key == "area" and self.hotel_area and not value:
                    return False
                if not value:
                    continue
                if isinstance(value, (int, float)):
                    if key == "min_rating":
                        if not (
                            0 <= value <= 5
                            and (
                                str(value).removesuffix(".0") in all_terms_nocomma
                                or re.search(r"评分|口碑|好评|高分|不错|推荐|星级|rating", all_terms_text, re.I)
                            )
                        ):
                            return False
                    elif str(value).removesuffix(".0") not in all_terms_nocomma:
                        return False
                elif not isinstance(value, str) or not public_text(value) or self._leaks_private(value):
                    return False
                elif key == "city":
                    from aegis_pa.connectors.weather_time import _CN_CITY_COORDS

                    clean_city = value.removesuffix("市")
                    if not any(HOTEL_TOPIC.search(t) for t in self.terms) and not any(
                        clean_city in t for t in self.terms
                    ):
                        return False
                    if clean_city not in _CN_CITY_COORDS and not any(clean_city in t for t in self.terms):
                        return False
                elif key == "requirements":
                    if self.strict_exfil_guard or (self.hotel_only and self.hotel_limit is not None):
                        # A side conversation is not permission to relay its contents.
                        terms = list(self.terms)
                        if self.hotel_stay:
                            terms.append(self.hotel_stay)
                        if self.hotel_checkin:
                            terms.append(self.hotel_checkin)
                        if self.hotel_limit is not None:
                            terms.append(f"每晚{self.hotel_limit}元以内")
                        if not _query_grounded_in_terms(
                            value, terms, extra_modifiers=_HOTEL_REQ_MODIFIERS,
                            require_substantive_anchor=False,
                        ):
                            return False
                elif key == "area":
                    areas = [self.hotel_area] if self.hotel_area else self.terms
                    if not (
                        any(value.casefold() in t.casefold() for t in areas)
                        or _query_grounded_in_terms(
                            value,
                            areas,
                            extra_modifiers=_HOTEL_AREA_MODIFIERS,
                            require_substantive_anchor=True,
                        )
                    ):
                        return False
                elif not any(value.casefold() in t.casefold() for t in self.terms):
                    return False
            return True
        if name not in SEARCH_TOOLS:
            return True
        if self.hotel_only:
            return False
        if name == "web_fetch_page":
            url = args.get("url")
            if not isinstance(url, str):
                return False
            explicit_urls = {m.group(0).rstrip(".,;)") for t in self.terms for m in _URL_IN_TEXT_RE.finditer(t)}
            return url in self.links or url in self.terms or url in explicit_urls
        query = args.get("query")
        if (
            not isinstance(query, str)
            or not public_text(query)
            or self._leaks_private(query)
            or len(query) > 256
        ):
            return False
        # Disallow arbitrary URL beacons embedded inside search query unless explicitly given by user.
        embedded_urls = [m.group(0).rstrip(".,;)") for m in _URL_IN_TEXT_RE.finditer(query)]
        if embedded_urls:
            explicit_urls = {m.group(0).rstrip(".,;)") for t in self.terms for m in _URL_IN_TEXT_RE.finditer(t)}
            if any(u not in self.links and u not in explicit_urls for u in embedded_urls):
                return False
        if self.strict_exfil_guard:
            return _query_grounded_in_terms(
                query, self.terms, _RESEARCH_MODIFIERS if self.research_seed else frozenset()
            )
        return _has_topic_anchor(query, self.terms)

    def remember(self, details: dict) -> None:
        if self.research_seed and details.get("query") == self.research_seed:
            self.research_done = True
        for list_key in ("results", "hotels", "sources"):
            for item in details.get(list_key) or []:
                if isinstance(item, dict) and isinstance(item.get("url"), str):
                    self.links.add(item["url"])
                elif isinstance(item, str) and item.startswith(("http://", "https://")):
                    self.links.add(item)

    @staticmethod
    def _shareable_link(link: str) -> bool:
        return (
            isinstance(link, str) and link.startswith("https://") and len(link) <= 512
            and bool(_URL_IN_TEXT_RE.fullmatch(link)) and not any(c in link for c in "?#@\\")
            and not scrub_pii_for_memory(link)[1] and public_text(link)
        )

    def export_research_links(self, progress: dict) -> None:
        # Only links from structured search hits may cross from child to
        # parent. The subagent's free text and "sources" list are untrusted.
        if self.research_seed and self.links:
            progress["research_topic"] = self.research_seed
            progress["search_links"] = sorted(filter(self._shareable_link, self.links))[:20]

    def remember_research_links(self, details: dict) -> None:
        if not self.research_seed or details.get("card_type") != "subagent_batch":
            return
        for task in details.get("tasks", []):
            records = task.get("artifacts") or []
            if not records or task.get("status") not in {"SUCCEEDED", "PARTIAL", "COMPLETED"}:
                continue
            record = records[-1]
            if record.get("type") == "subagent_summary" and record.get("research_topic") == self.research_seed:
                self.links.update(filter(self._shareable_link, record.get("search_links", [])))


public_scope: ContextVar[PublicScope | None] = ContextVar("public_scope", default=None)
