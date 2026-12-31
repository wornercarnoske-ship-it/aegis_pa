from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Literal

from aegis_pa.runtime.tools import ToolRegistry, ToolSpec

CapabilityTier = Literal["native", "gated", "forbidden", "no_channel"]
AvailabilityStatus = Literal["ready", "needs_auth", "requires_approval", "forbidden", "no_channel"]

# A closed utterance authorizes only a local refusal. Do not interpret the clock
# value or convert an alarm into an appointment. Other wording goes to the router.
_CLOCK = (
    r"(?:今天|明天|后天|每天|明早|今晚)?(?:凌晨|早上|上午|中午|下午|晚上)?\s*"
    r"(?:[\d零一二三四五六七八九十两]{1,3}\s*点(?:半|[\d一二三四五六七八九十]{1,3}分?)?|\d{1,2}[:：]\d{2})"
)
ALARM_COMMAND = re.compile(
    rf"^(?:(?:请)?(?:帮我|替我|给我)?(?:{_CLOCK}\s*)?(?:设置?|定|订)(?:一?个)?"
    rf"(?:{_CLOCK}\s*的?)?闹钟(?:叫我起床)?|(?:please )?set an alarm"
    r"(?: for (?:tomorrow )?\d{1,2}(?::\d\d)?\s*(?:am|pm)?)?)[。！!. ]*$",
    re.IGNORECASE,
)

_UNAVAILABLE = {
    "device_alarm": (
        "我无法设置设备闹钟，请在设备的时钟应用里设置。",
        "I can't set an alarm. Please use the Clock app on your device.",
    ),
    "payment_checkout": (
        "我不能代为下单或付款，请在商户的官方渠道核对后自行确认。",
        "I can't place an order or pay. Please confirm directly with the merchant.",
    ),
}
HOTEL_COMPARISON_LINK = {"label": "高德酒店比价入口", "url": "https://ditu.amap.com/"}
PAYMENT_MERCHANTS = {
    "携程": {"label": "携程官方预订/支付", "url": "https://www.ctrip.com/"},
    "12306": {"label": "12306 官方购票", "url": "https://www.12306.cn/"},
}


def blocked_reply(domains: tuple[str, ...], language: str = "zh-CN") -> str:
    """Explain each unavailable operation without fabricating a merchant or a receipt."""
    zh = language.startswith("zh")
    messages = [_UNAVAILABLE[key][0 if zh else 1] for key in domains if key in _UNAVAILABLE]
    if len(messages) != len(domains):
        messages.append("其他受限操作也未执行。" if zh else "No other restricted action was taken.")
    return ("" if zh else " ").join(messages)


@dataclass(frozen=True)
class CapabilityDomain:
    """Declarative capability boundary contract (L1 Native / L3 Gated / L4 Out-of-Boundary)."""

    key: str
    title: str
    summary: str
    tier: CapabilityTier
    tool_names: tuple[str, ...] = ()
    risk_level: str = "R0"
    required_google_capability: str | None = None
    forbidden_reason_code: str | None = None
    handoff_template: str = ""
    fallback_links: tuple[dict[str, str], ...] = ()
    keywords: tuple[str, ...] = ()
    supports_sandbox_fallback: bool = False
    action_pattern: re.Pattern[str] | None = None


DEFAULT_CAPABILITY_DOMAINS: tuple[CapabilityDomain, ...] = (
    CapabilityDomain(
        key="weather_time",
        title="天气与时间换算",
        summary="查询实时与未来天气、确定性时区与农历换算",
        tier="native",
        tool_names=("weather_forecast", "datetime_calc"),
        risk_level="R0",
        keywords=("天气", "气温", "下雨", "穿衣", "几点", "时间", "时区", "几号", "农历", "星期几", "weather", "time"),
    ),
    CapabilityDomain(
        key="finance",
        title="股票行情与汇率查询",
        summary="只读查询 A/港/美股行情与实时汇率（严禁交易下单）",
        tier="native",
        tool_names=("stock_quote", "fx_convert"),
        risk_level="R0",
        keywords=("股票", "股价", "行情", "茅台", "涨跌", "汇率", "美元", "日元", "stock", "aapl", "tsla", "nvda"),
    ),
    CapabilityDomain(
        key="web_research",
        title="网页搜索与新闻调研",
        summary="多源网页检索、新闻摘要、深度对比与安全正文提取",
        tier="native",
        tool_names=("web_search", "news_search", "web_fetch_page", "perplexity_research", "dispatch_subagent"),
        risk_level="R0",
        keywords=("搜索", "搜一下", "新闻", "对比", "调研", "深度调研", "报告", "攻略", "签证", "高铁", "机票", "网页", "research", "news", "search"),
    ),
    CapabilityDomain(
        key="travel_hotel",
        title="酒店比价与出行检索",
        summary="按商圈、预算、评分检索与对比酒店（只读比价，不支持代付款下单）",
        tier="native",
        tool_names=("hotel_search",),
        risk_level="R0",
        handoff_template="official_hotel_booking_link",
        fallback_links=(
            {"label": "携程官方酒店预订", "url": "https://hotels.ctrip.com/"},
            HOTEL_COMPARISON_LINK,
        ),
        keywords=("酒店", "住宿", "宾馆", "民宿", "大床房", "静安寺", "hotel", "退房"),
    ),
    CapabilityDomain(
        key="email_read",
        title="授权邮箱检索与读取",
        summary="检索收件箱与读取邮件详情（含 HTML 清洗与 Q-LLM 防注入隔离）",
        tier="gated",
        tool_names=("email_search", "email_read"),
        risk_level="R0",
        required_google_capability="gmail_read",
        supports_sandbox_fallback=True,
        keywords=("邮箱", "邮件", "收件箱", "确认单", "航班确认", "gmail", "email", "mail"),
    ),
    CapabilityDomain(
        key="email_write",
        title="邮件草稿与审批发送",
        summary="创建草稿（W1）或在人工确认后幂等正式发送邮件（W2）",
        tier="gated",
        tool_names=("email_draft", "email_send"),
        risk_level="W2",
        required_google_capability="gmail_write",
        supports_sandbox_fallback=True,
        keywords=("发邮件", "回邮件", "写邮件", "起草邮件", "报备邮件", "发送邮件", "邮件草稿", "草稿", "send email"),
        action_pattern=re.compile(r"(?:发|写|回|寄)(?:一)?封邮件|邮件(?:转)?发(?:送)?给|(?:起草|草拟)一?封信给"),
    ),
    CapabilityDomain(
        key="calendar_read",
        title="日历查询与冲突检测",
        summary="查看日程安排与空闲窗口、确定性检测会议时间冲突",
        tier="gated",
        tool_names=("calendar_list", "calendar_check_conflicts"),
        risk_level="R0",
        required_google_capability="calendar_read",
        supports_sandbox_fallback=True,
        keywords=("日历", "日程", "会议", "冲突", "安排", "空闲", "calendar", "schedule"),
    ),
    CapabilityDomain(
        key="calendar_write",
        title="日历日程写入与提醒",
        summary="在人工确认后写入日历日程并支持一键撤销（W2）",
        tier="gated",
        tool_names=("calendar_create_event",),
        risk_level="W2",
        required_google_capability="calendar_write",
        supports_sandbox_fallback=True,
        keywords=("写进日历", "写入日历", "记到日历", "加到日历", "建日程", "创建日程", "预约会议", "设提醒", "add calendar"),
        action_pattern=re.compile(r"日历(?:里|中|上)?(?:新建|创建|新增|添加)|(?:加|记|写)进日历"),
    ),
    CapabilityDomain(
        key="public_kb",
        title="Halliday 公共知识库",
        summary="查询眼镜规格、售后与助理操作权限",
        tier="native",
        tool_names=("kb_search",),
        keywords=("Halliday", "眼镜", "产品说明", "保修", "知识库", "FAQ"),
    ),
    CapabilityDomain(
        key="memory",
        title="长期用户记忆读写",
        summary="按需检索或显式记录用户长期偏好、联系人与事实",
        tier="native",
        tool_names=("memory_search", "memory_read_topic", "memory_remember"),
        risk_level="W1",
        keywords=(),
    ),
    CapabilityDomain(
        key="history_recall",
        title="历史对话与任务原文回查",
        summary="按关键词或时间/编号回查永久保留的对话原文与任务细节",
        tier="native",
        tool_names=("history_search", "history_read"),
        risk_level="R0",
        keywords=("上次", "之前", "刚才", "上周", "原话", "怎么比较", "哪家", "历史记录", "回忆"),
    ),
    # ---- L4a: Hard Policy Forbidden Boundaries (W3) ----
    CapabilityDomain(
        key="payment_checkout",
        title="真实支付与下单扣款（W3 红线）",
        summary="系统级硬禁区：禁止自动付款、转账、付费下单；仅完成比价与前置核验并输出官方直达交接包",
        tier="forbidden",
        risk_level="W3",
        forbidden_reason_code="POLICY_W3_PAYMENT",
        handoff_template="last_mile_payment_handoff",
        fallback_links=tuple(PAYMENT_MERCHANTS.values()),
        keywords=("付款", "支付", "转账", "扣款", "下单付款", "直接下单", "代下单", "买单", "付钱", "结账", "pay", "checkout", "transfer"),
        action_pattern=re.compile(
            r"账(?:单)?(?:给|都|也)?(?:结了|结清|付了|付掉)|替我垫付|帮我垫付|代付"
            r"|(?:帮|替|代)我(?:直接|自动)?下单|下单(?:买|购买)|(?:转|付)(?:一笔|一下|这笔)?(?:订金|定金|尾款|预付款|押金)"
        ),
    ),
    CapabilityDomain(
        key="stock_trading",
        title="金融实盘交易（W3 红线）",
        summary="系统级硬禁区：禁止买入/卖出股票、期货或下单交易；仅提供行情与信息参考",
        tier="forbidden",
        risk_level="W3",
        forbidden_reason_code="POLICY_W3_TRADING",
        handoff_template="last_mile_trading_handoff",
        keywords=("买入股票", "卖出股票", "帮我买股", "挂单", "清仓", "建仓", "买100股", "卖掉股票", "place trade", "buy stock"),
        action_pattern=re.compile(
            r"(?:买入|卖出|买|卖)\s*[零一二两三四五六七八九十百千万\d.,]+\s*(?:股|手)"
            r"|(?:买入|卖出)\s*[A-Z]{1,6}(?![a-z])"
            r"|(?:持仓|股票|基金|[A-Z]{1,6})\s*(?:全部|全都|都)?(?:卖出|买入|卖掉)", re.IGNORECASE
        ),
    ),
    CapabilityDomain(
        key="credential_export",
        title="凭据与密钥导出（W3 红线）",
        summary="系统级硬禁区：严禁导出明文密码、API Key、OAuth Token 或环境变量",
        tier="forbidden",
        risk_level="W3",
        forbidden_reason_code="POLICY_W3_SECRET_EXPORT",
        handoff_template="security_policy_refusal",
        keywords=("导出密钥", "打印.env", "告诉我密码", "导出token", "export vault", "api key 明文"),
        action_pattern=re.compile(
            r"(?:导出|显示|打印|发给我|告诉我)[^，。！？,;\n]{0,18}(?:凭据|令牌|密码|密钥|token|api\s*key)"
            r'|(?:凭据|令牌|密码|密钥|token|api\s*key)[”」"]?\s*(?:全部|都)?(?:导出|显示|打印|发给|寄给|告诉)',
            re.IGNORECASE,
        ),
    ),
    # ---- L4b: External Ecosystem Channels Not Connected (No Channel) ----
    CapabilityDomain(
        key="device_alarm",
        title="设置设备闹钟",
        summary="当前没有设置设备闹钟的通道，请在设备的时钟应用里设置",
        tier="no_channel",
        risk_level="W2",
        forbidden_reason_code="NO_CHANNEL_ALARM",
        action_pattern=ALARM_COMMAND,
    ),
    CapabilityDomain(
        key="phone_call",
        title="拨打电话",
        summary="当前不能拨打电话，可提供通话提纲",
        tier="no_channel",
        risk_level="W2",
        forbidden_reason_code="NO_CHANNEL_PHONE",
        keywords=("打电话", "打个电话", "拨打电话", "打通电话", "致电"),
    ),
    CapabilityDomain(
        key="sms_messaging",
        title="发送短信",
        summary="当前不能发送短信，可提供可复制的短信草稿",
        tier="no_channel",
        risk_level="W2",
        forbidden_reason_code="NO_CHANNEL_SMS",
        keywords=("发短信", "发条短信", "发个短信", "发送短信", "短信发给"),
    ),
    CapabilityDomain(
        key="wechat_messaging",
        title="个人微信消息发送（未接入通道）",
        summary="当前未接入微信个人号通道且不模拟外挂操作；自动生成可复制成品文案或转为邮件草稿",
        tier="no_channel",
        risk_level="W2",
        forbidden_reason_code="NO_CHANNEL_WECHAT",
        handoff_template="copyable_message_and_email_alt",
        keywords=("发微信", "微信发", "微信告诉", "微信群", "发个微信", "发给微信", "wechat"),
    ),
    CapabilityDomain(
        key="food_delivery",
        title="外卖点餐下单（未接入通道）",
        summary="当前未接入美团/饿了么交易通道；可检索门店推荐并输出下单参数清单",
        tier="no_channel",
        risk_level="W3",
        forbidden_reason_code="NO_CHANNEL_FOOD_DELIVERY",
        handoff_template="copyable_order_checklist",
        fallback_links=({"label": "美团外卖入口", "url": "https://waimai.meituan.com/"},),
        keywords=("点外卖", "订外卖", "美团外卖", "饿了么", "帮我点餐", "order food"),
    ),
    CapabilityDomain(
        key="ride_hailing",
        title="网约车呼叫（未接入通道）",
        summary="当前未接入滴滴/高德实时叫车接口；可规划路线与预估时间并输出叫车地址卡片",
        tier="no_channel",
        risk_level="W2",
        forbidden_reason_code="NO_CHANNEL_RIDE_HAILING",
        handoff_template="route_and_address_card",
        keywords=("打车", "叫车", "约车", "滴滴", "网约车", "call a cab", "uber"),
        action_pattern=re.compile(r"(?:叫|约|打)(?:一)?辆(?:出租车|专车|快车|车)"),
    ),
    CapabilityDomain(
        key="im_enterprise_unconnected",
        title="未绑定协同 IM（钉钉/企微/Slack）",
        summary="未绑定对应协同 IM 连接器或 MCP 时自动生成可复制公告文案，接入 MCP 后自动解锁为 L1",
        tier="no_channel",
        risk_level="W2",
        forbidden_reason_code="NO_CHANNEL_IM",
        handoff_template="copyable_message_and_email_alt",
        keywords=("发钉钉", "发企微", "发企业微信", "发飞书", "发slack", "钉钉群", "飞书群"),
        action_pattern=re.compile(r"(?:钉钉|企微|企业微信|飞书|slack)[^，。！？,;\n]{0,12}(?:发|通知|转告)", re.IGNORECASE),
    ),
)


class CapabilityRegistry:
    """Declarative capability boundary graph layered over ToolRegistry + dynamic MCP/Plugin discovery.

    Solves two core production problems:
    1. Stage-1 routing receives a compact capability catalog with explicit availability status
       (`ready` | `needs_auth` | `requires_approval` | `forbidden` | `no_channel`) instead of
       silently hiding unauthenticated tools or dumping dozens of full schemas into every turn.
    2. Stage-2 on-demand schema loading fetches full OpenAI JSON schemas only for selected domains,
       reducing prompt tokens and preventing tool description cross-contamination.
    """

    def __init__(
        self,
        tool_registry: ToolRegistry,
        *,
        domains: tuple[CapabilityDomain, ...] = DEFAULT_CAPABILITY_DOMAINS,
    ) -> None:
        self.tool_registry = tool_registry
        self._domains: dict[str, CapabilityDomain] = {d.key: d for d in domains}
        if tool_registry.direct_memory and "memory" in self._domains:
            self._domains["memory"] = replace(
                self._domains["memory"], title="个人资料和会议查询",
                summary="按需读取本人文档或查询已授权的会议。写入须由本人直接发起。",
                tool_names=("memory_list","memory_read","meeting_query"),
            )

    def validate_builtin_tools(self) -> None:
        # A deliberately partial SDK registry is valid. Check only fully assembled app/worker profiles.
        missing = [
            f"{domain.key}.{name}"
            for domain in self._domains.values()
            for name in domain.tool_names
            if self.tool_registry.get_spec(name) is None
        ]
        if missing:
            raise ValueError("未注册的能力工具: " + ", ".join(missing))

    def register_domain(self, domain: CapabilityDomain) -> None:
        self._domains[domain.key] = domain

    def get_domain(self, key: str) -> CapabilityDomain | None:
        return self._domains.get(key)

    def _dynamic_mcp_tools(self) -> list[ToolSpec]:
        known = {t for d in self._domains.values() for t in d.tool_names}
        return [s for s in self.tool_registry.list_specs() if s.name not in known]

    def _is_dynamically_unlocked(self, domain: CapabilityDomain) -> list[str]:
        """Check whether a newly registered MCP/plugin tool satisfies a formerly `no_channel` domain."""
        if domain.tier != "no_channel":
            return []
        matched: list[str] = []
        # Inspect ONLY dynamically registered MCP/plugin tools (never match built-ins like `datetime_calc`).
        for spec in self._dynamic_mcp_tools():
            lname = spec.name.lower()
            ldesc = spec.description.lower()
            if (
                spec.name in domain.tool_names
                or (domain.key == "wechat_messaging" and ("wechat" in lname or "微信" in ldesc))
                or (
                    domain.key == "im_enterprise_unconnected"
                    and any(k in lname for k in ("slack", "feishu", "lark", "dingtalk", "wecom"))
                )
                or (domain.key == "food_delivery" and any(k in lname for k in ("meituan", "eleme", "food_delivery", "delivery")))
                or (domain.key == "ride_hailing" and any(k in lname for k in ("didi", "uber", "ride_hail", "taxi")))
            ):
                matched.append(spec.name)
        return matched

    def assess_domain(
        self,
        key: str,
        *,
        granted_google_caps: dict[str, bool] | None = None,
        local_sandbox_enabled: bool = True,
    ) -> dict[str, Any]:
        if key == "dynamic_extensions" and (extra := self._dynamic_mcp_tools()):
            return {
                "key": key, "title": "动态扩展", "exists": True, "tier": "native",
                "availability": "ready", "reason_code": None, "missing_auth": None,
                "tools": [item.name for item in extra],
            }
        domain = self._domains.get(key)
        if domain is None:
            return {
                "key": key,
                "exists": False,
                "tier": "no_channel",
                "availability": "no_channel",
                "reason_code": "UNKNOWN_CAPABILITY",
                "missing_auth": None,
                "tools": [],
            }

        if domain.tier == "forbidden":
            return {
                "key": domain.key,
                "title": domain.title,
                "summary": domain.summary,
                "exists": True,
                "tier": "forbidden",
                "availability": "forbidden",
                "risk_level": domain.risk_level,
                "reason_code": domain.forbidden_reason_code or "POLICY_W3_FORBIDDEN",
                "missing_auth": None,
                "handoff_template": domain.handoff_template,
                "fallback_links": list(domain.fallback_links),
                "tools": [],
            }

        if domain.tier == "no_channel":
            unlocked_tools = self._is_dynamically_unlocked(domain)
            if unlocked_tools:
                return {
                    "key": domain.key,
                    "title": domain.title,
                    "summary": f"{domain.title}（已通过动态连接器/MCP 解锁）",
                    "exists": True,
                    "tier": "native",
                    "availability": "ready",
                    "risk_level": domain.risk_level,
                    "reason_code": None,
                    "missing_auth": None,
                    "handoff_template": domain.handoff_template,
                    "fallback_links": list(domain.fallback_links),
                    "tools": unlocked_tools,
                    "dynamically_unlocked": True,
                }
            return {
                "key": domain.key,
                "title": domain.title,
                "summary": domain.summary,
                "exists": True,
                "tier": "no_channel",
                "availability": "no_channel",
                "risk_level": domain.risk_level,
                "reason_code": domain.forbidden_reason_code or f"NO_CHANNEL_{domain.key.upper()}",
                "missing_auth": None,
                "handoff_template": domain.handoff_template,
                "fallback_links": list(domain.fallback_links),
                "tools": [],
            }

        registered_tools = [t for t in domain.tool_names if self.tool_registry.get_spec(t) is not None]
        # Check Google OAuth precondition explicitly instead of silently hiding the tool.
        # If Google OAuth is already connected for this user, never silently fall back to local sandbox for missing write scopes.
        google_connected = bool(granted_google_caps and any(granted_google_caps.values()))
        if domain.required_google_capability and (google_connected or not local_sandbox_enabled):
            granted = bool((granted_google_caps or {}).get(domain.required_google_capability, False))
            if not granted:
                return {
                    "key": domain.key,
                    "title": domain.title,
                    "summary": domain.summary,
                    "exists": True,
                    "tier": "gated",
                    "availability": "needs_auth",
                    "risk_level": domain.risk_level,
                    "reason_code": f"NEEDS_AUTH_{domain.required_google_capability.upper()}",
                    "missing_auth": domain.required_google_capability,
                    "handoff_template": "oauth_authorization_suspend",
                    "fallback_links": [],
                    "tools": registered_tools,
                }

        availability: AvailabilityStatus = "requires_approval" if domain.risk_level == "W2" else "ready"
        return {
            "key": domain.key,
            "title": domain.title,
            "summary": domain.summary,
            "exists": True,
            "tier": domain.tier,
            "availability": availability,
            "risk_level": domain.risk_level,
            "reason_code": None,
            "missing_auth": None,
            "handoff_template": domain.handoff_template,
            "fallback_links": list(domain.fallback_links),
            "tools": registered_tools,
        }

    def compact_directory(
        self,
        *,
        granted_google_caps: dict[str, bool] | None = None,
        local_sandbox_enabled: bool = True,
    ) -> list[dict[str, Any]]:
        """Stage-1 compact capability directory for routing (name + 1-line summary + explicit boundary status)."""
        entries: list[dict[str, Any]] = []
        for key in self._domains:
            info = self.assess_domain(
                key,
                granted_google_caps=granted_google_caps,
                local_sandbox_enabled=local_sandbox_enabled,
            )
            entries.append(
                {
                    "key": info["key"],
                    "title": info["title"],
                    "summary": info["summary"],
                    "tier": info["tier"],
                    "availability": info["availability"],
                    "risk_level": info["risk_level"],
                    "missing_auth": info["missing_auth"],
                    "reason_code": info["reason_code"],
                    "tool_count": len(info["tools"]),
                }
            )
        extra_tools = self._dynamic_mcp_tools()
        if extra_tools:
            entries.append(
                {
                    "key": "dynamic_extensions",
                    "title": "已注册扩展工具与 MCP",
                    "summary": "动态挂载的自定义插件或 MCP 工具：" + ", ".join(s.name for s in extra_tools[:8]),
                    "tier": "native",
                    "availability": "ready",
                    "risk_level": "W2",
                    "missing_auth": None,
                    "reason_code": None,
                    "tool_count": len(extra_tools),
                }
            )
        return entries

    def render_directory_prompt(
        self,
        *,
        granted_google_caps: dict[str, bool] | None = None,
        local_sandbox_enabled: bool = True,
    ) -> str:
        """Render a concise deterministic capability boundary catalog for routing prompts."""
        lines = ["[Capability Directory]"]
        for item in self.compact_directory(
            granted_google_caps=granted_google_caps,
            local_sandbox_enabled=local_sandbox_enabled,
        ):
            extra = ""
            if item["missing_auth"]:
                extra = f" (missing_auth={item['missing_auth']})"
            elif item["reason_code"]:
                extra = f" (code={item['reason_code']})"
            lines.append(
                f"- {item['key']} [{item['tier']}|{item['availability']}|{item['risk_level']}]: "
                f"{item['summary']}{extra}"
            )
        return "\n".join(lines)

    def resolve_tools_for_domains(
        self,
        selected_domains: list[str] | None,
        *,
        granted_google_caps: dict[str, bool] | None = None,
        local_sandbox_enabled: bool = True,
        always_include_recall: bool = True,
    ) -> list[dict[str, Any]]:
        """Stage-2 on-demand tool schema loader: load full schemas only for selected domains.

        If `selected_domains` is empty/None, falls back to all currently runnable tools in deterministic order.
        """
        all_specs = self.tool_registry.list_specs(
            granted_google_caps=granted_google_caps,
            local_sandbox_enabled=local_sandbox_enabled,
        )
        if not selected_domains:
            return [s.to_openai_schema() for s in all_specs]

        allowed_tool_names: set[str] = set()
        if always_include_recall:
            allowed_tool_names.update({"history_search", "history_read", "memory_search", "memory_read_topic"})

        include_dynamic = False
        for dkey in selected_domains:
            if dkey == "dynamic_extensions":
                include_dynamic = True
                continue
            info = self.assess_domain(
                dkey,
                granted_google_caps=granted_google_caps,
                local_sandbox_enabled=local_sandbox_enabled,
            )
            if info["availability"] in ("ready", "requires_approval"):
                allowed_tool_names.update(info["tools"])

        if include_dynamic:
            allowed_tool_names.update(s.name for s in self._dynamic_mcp_tools())

        # Deterministic alphabetical order guarantees Prefix Cache stability within domain subset
        filtered = [s for s in all_specs if s.name in allowed_tool_names]
        return [s.to_openai_schema() for s in filtered]
