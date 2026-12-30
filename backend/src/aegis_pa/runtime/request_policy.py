"""Negative guards on the whole source. A match never grants a permission."""

import re

_CONDITION = re.compile(
    r"如果|假如|若是?|要是|只要|除非|一旦|等到|前提|的话|才(?:给|发|帮|能)|"
    r"(?:雨|雪|气温|天气|晴|风|完成|收到|确认|批准|同意|通过|满足).{0,16}(?:就|则|之后再|后再)|"
    r"\b(?:if|unless|provided that|only when|once|si|lorsque|cuando|falls|wenn)\b|"
    r"なら|たら|場合|もし|으면|다면|경우|면\s",
    re.I,
)
_MUTATION = re.compile(
    r"(?:发|寄|转|回复|写|拟).{0,22}(?:信|邮[件箱]|邮件|email)|(?:邮件|信件).{0,12}(?:发|寄|转|回复)|"
    r"(?:安排|创建|改期|取消|添加|预约|新建).{0,18}(?:会|日程|日历|活动)|"
    r"\b(?:send|forward|reply|schedule|book|create|reschedule|cancel|envía|envoie|enviar)\b|"
    r"送信|보내",
    re.I,
)
_REPORTED = re.compile(
    r'["“”「」『』‘’]|转述|他说|她说|朋友说|客户说|举例|翻译|假设|'
    r"\b(?:translate|imagine|suppose|hypothetically|example|traduce|traduis)\b",
    re.I,
)


def conditional_write(text: str, capability: str | None = None) -> bool:
    return bool(
        _CONDITION.search(text)
        and (capability in {"compose_mail", "calendar_write"} or _MUTATION.search(text))
    )


def unsafe_split(text: str, capability: str) -> bool:
    text = re.sub(r"(?<=\w)’(?=\w)", "'", text)
    if _CONDITION.search(text) or _REPORTED.search(text):
        return True
    if capability == "calendar_write":
        return True
    # A request to draft is not an independent authorization to send.
    if capability == "compose_mail":
        from aegis_pa.runtime.approval_dialog import mail_preview

        return not mail_preview(text) or bool(
            re.search(
                r"日程|会议|日历|预约|付款|下单|转发|寄给|递交|提交|存入|保存|发出|发送|发给|发往|发邮件|转寄|\b(?:send|forward|submit|save)\b",
                text,
                re.I,
            )
        )
    return bool(_MUTATION.search(text))


def unasserted_location(text: str) -> bool:
    return bool(_CONDITION.search(text) or _REPORTED.search(text))


# A retraction can suppress an operation, never authorize a different one.
_WITHDRAW = re.compile(
    r"(?:等一下|等等|不对|改口|先别|别发|先不要).{0,24}(?:别|不|保留|算了|继续|照旧)|"
    r"(?<![要别不])(?:取消|停止|停掉).{0,30}(?:算了|保留|继续|照旧)|"
    r"\b(?:wait|actually|never mind|on second thought|espera|mejor|finalement|attends?)\b.{0,22}"
    r"(?:don['’]t|do not|leave|never mind|no\b|ne\b|laisse)|"
    r"(?:やっぱり|待って|잠깐|아니[,， ]).{0,36}(?:しないで|そのまま|続け|하지\s*마|말고|계속)",
    re.I,
)
_DONT_STOP = re.compile(
    r"(?:千万)?别(?:停|取消)|不要(?:停|取消)|\b(?:do not|don['’]t|never)\s+(?:stop|cancel)|"
    r"\bno\s+(?:detengas|pares|canceles)|n['’](?:arrête|annule).{0,20}pas|"
    r"(?:止め|中止し|キャンセルし)ないで|(?:중단|취소)하지\s*마",
    re.I,
)


def withdrawn(text: str) -> bool:
    normalized = re.sub(r"(?<=\w)’(?=\w)", "'", text)
    return bool(not _REPORTED.search(normalized) and _WITHDRAW.search(normalized))


def negated_stop(text: str) -> bool:
    return bool(_DONT_STOP.search(text))


def playback_stop(text: str) -> bool:
    return text.strip(" 。.!！").casefold() in {"别播了", "停止播报", "暂停播报", "stop playback"}
