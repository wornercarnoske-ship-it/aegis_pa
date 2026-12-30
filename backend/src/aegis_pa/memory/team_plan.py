from __future__ import annotations

import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from aegis_pa.db.memory import now
from aegis_pa.runtime.public_search import public_text
from aegis_pa.memory.assistant import WRITE, interval
from aegis_pa.memory.contracts import PersonalRequest

SCENARIOS = (
    (
        "research",
        r"(?:会议|会上|刚才).{0,24}(?:竞品|供应商|公司).{0,12}(?:调研|研究)|并行调研|公开调研|深度调研.{1,50}(?:对比|和|与|、)|compare public sources",
    ),
    (
        "brief",
        (
            r"我的(?:每日|今日|个人|工作|早间|今天的)简报|(?:今天|今日)的?(?:个人|工作)简报|给我.{0,6}(?:早报|每日简报)|my daily brief"
            r"|(?:播报?|念|给我|整理|听|看|读)(?:一[下次遍份]|下)?(?:今天|今日)的?简报"
        ),
    ),
    (
        "meeting",
        (
            r"会前准备|会前简报|准备.{0,15}(?:客户会议|会前材料)|(?:见|拜访|约了).{1,20}(?:准备|背景|聊过)|prepare (?:me )?for my meeting"
            r"|准备[^，。！？,\s]{2,24}的会(?:议)?(?=[，。！？,\s]|$)"
        ),
    ),
    (
        "audit",
        r"(?:核查|核对|盘点|复查|对照).{0,20}(?:承诺|待办|答应|履约)|(?:承诺|答应|待办).{0,20}(?:核查|核对|兑现|做完|没做|没完成|还没|邮件)|audit my commitments",
    ),
    (
        "retro",
        r"(?:复盘.{0,18}(?:项目|延期|会议)|(?:帮我|我[们的]|之前|最近).{0,30}项目.{0,22}(?:复盘|延期|推迟|延误)|project retrospective)",
    ),
    (
        "decision",
        r"(?:结合|根据|回顾).{0,18}(?:会议|会上|讨论|决策).{0,28}(?:利弊|是否继续|要不要继续|支持和反对|值不值得)|决策复核|review my decision",
    ),
)


def scenario(query: str) -> str | None:
    if re.search(
        r"(?:什么是|怎么做|如何|教程|教我|示例|是什么意思|翻译成|what is |how to |how do i )",
        query,
        re.IGNORECASE,
    ):
        return None
    return next(
        (name for name, pattern in SCENARIOS if re.search(pattern, query, re.IGNORECASE)), None
    )


def eligible(query: str) -> str | None:
    if WRITE.search(query) or re.search(
        r"导出|买入|卖出|预约|取消|帮我发|转账|付款|写入|交易|口令|密码|密钥|翻译成|运行技能|按老规矩|\b(?:cancel|trade|transfer|export)\b",
        query,
        re.IGNORECASE,
    ):
        return None
    kind = scenario(query)
    # A general travel or comparison request is not a list of public research topics.
    if kind == "research" and "深度调研" in query and public_text(query) and not subjects(query):
        return None
    return kind


ROLES = {
    "meeting": ("memory", "account", "commitments", "calendar"),
    "brief": ("calendar", "commitments", "account"),
    "audit": ("commitments", "completed", "sent", "memory"),
    "retro": ("memory", "decisions", "risks", "commitments"),
    "decision": ("memory", "decisions", "risks", "review"),
}


def subjects(query):
    # Only explicitly named public search terms, never names extracted from private sources.
    # Do not splice a prior turn, a meeting, email or a model-proposed name into a search.
    if not public_text(query):
        return []
    if not re.search(r"公开调研|并行调研|深度调研|compare public sources", query, re.IGNORECASE):
        return []
    if re.search(
        r"会议|会上|刚才|上次|内部|机密|私密|邮件|客户|密码|口令|验证码|token|secret",
        query,
        re.IGNORECASE,
    ):
        return []
    names = re.findall(r'[“「"]([^”」"]{2,48})[”」"]', query)
    if not names:
        text = re.sub(
            r"^.*?(?:并行调研|公开调研|深度调研|compare public sources)\s*(?:一下|对比)?",
            "",
            query,
            flags=re.IGNORECASE,
        )
        names = re.split(
            r"\s*(?:和|、|与|,|，| vs | and )\s*", text.rstrip("。？?！"), flags=re.IGNORECASE
        )
    names = list(dict.fromkeys(n.strip() for n in names))
    if not 2 <= len(names) <= 4 or any(
        not re.fullmatch(r"[a-zA-Z0-9\u4e00-\u9fff][a-zA-Z0-9\u4e00-\u9fff .+-]{1,47}", n)
        or re.search(
            r"会议|刚才|我|邮箱|报价|客户|邮件|隐私|口令|密码|机密|内部|上次|这几|提到|电话|\d{7}|my |our |private|meeting|mail|secret",
            n,
            re.IGNORECASE,
        )
        for n in names
    ):
        return []
    return names


def subject(query):
    for pat in (
        r'[“「"]([^”」"]{1,40})[”」"]',
        r"(?:见|拜访|约了)\s*([\u4e00-\u9fffA-Za-z·]{1,12}?)(?=[，,。？\s]|准备|帮我|$)",
        r"(?:重点看|重点是|主题是|准备关于)\s*([^，。？！,\s]{2,40})",
        r"(?<![A-Za-z])([A-Za-z][A-Za-z0-9_-]{1,39})\s*项目",
        r"(?:复盘|复核|准备)(?:一[下次遍]|下)?([\u4e00-\u9fff]{2,12}?)项目",
        r"准备(?:一下|下)?([^，。！？,\s]{2,20}?)的会(?:议)?(?=[，。！？,\s]|$)",
    ):
        if m := re.search(pat, query):
            return m[1].strip()
    return ""


def make_plan(p: PersonalRequest):
    kind = scenario(p.query)
    if not kind:
        return None, []
    if kind == "research":
        return kind, [
            {"role": "research", "topic": n, "question": n, "kind": kind} for n in subjects(p.query)
        ]
    topic = subject(p.query) or p.project
    start, end = (p.start, p.end) if p.start or p.end else interval(p.query, p.reference_time, p.timezone)
    local = (p.reference_time or now()).astimezone(ZoneInfo(p.timezone))
    if m := re.search(
        r"(?:最近|过去|近)\s*([一二两三四五六七八九十]|\d{1,2})\s*(天|周|个月)", p.query
    ):
        val = (
            int(m[1])
            if m[1].isdigit()
            else "零一二三四五六七八九十".index(m[1].replace("两", "二"))
        )
        start = local - timedelta(days=val * {"天": 1, "周": 7, "个月": 30}[m[2]])
        end = local
    # A meeting date designates the upcoming calendar event, not the history to search.
    day = (start or local).astimezone(local.tzinfo).date()
    if kind in ("meeting", "brief"):
        start, end = None, None
    if not start and kind in ("retro", "audit"):
        start = local - timedelta(days=30)
    return kind, [
        {
            "kind": kind,
            "role": role,
            "question": p.query[:400],
            "topic": topic,
            "project": p.project,
            "day": day.isoformat(),
            "timezone": p.timezone,
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
        }
        for role in ROLES[kind]
    ]
