"""Local privacy checks shared by the voice gate and outbound public searches."""

from __future__ import annotations

import re
import unicodedata

from aegis_pa.harness.safety import probe_injection_signals, scrub_pii_for_memory
from aegis_pa.memory.team_plan import eligible
from aegis_pa.runtime.public_search import public_text

# A request can legitimately be handled by QA (e.g. translation of a private
# message) without authorizing third-party search or inheritance in later turns.
_PRIVATE_DATA = re.compile(
    r"未读|收件箱|发件箱|信箱|来信|附件|日程|行程单|日历|通讯录|联系人|通话记录|"
    r"语音(?:提问|记录|历史)|会议(?:中|上|记录|纪要|决策|总结|时长|材料|安排)|"
    r"(?:创建|新增|安排|取消|改期|预约|修改|查看|查找|查一下).{0,12}会议|"
    r"决策记录|承诺|待办|行动项|会场|私聊|私信|聊天记录|内部资料|工作简报|"
    r"开了(?:几|多少)场会|开了多久的会|上一?[场次]会|"
    r"(?:今天|明天|后天|本周|这周|下周)都?有(?:什么|哪些)安排|(?:我|我们|本人|私人|个人).{0,12}"
    r"(?:会议|开会|有会|(?:开|有)(?:几|多少)场?会|有空|空闲|约了|决定了|答应|偏好|画像|记忆|简报|问过|安排|行程|"
    r"住址|家庭地址|定位|当前位置|手机号|微信|账户|账号|账户余额|银行卡|订单|病历)|"
    r"我(?:平时|一般|通常|以前|的).{0,10}预算|"
    r"[?&](?:token|pass|sig|signature|key|secret|auth|session|oauth|code)=|"
    r"私钥|密钥|信用卡号|银行卡号|护照号|社保号|<\/?untrusted_data\b|"
    r"\b(?:e[- ]?mails?|inbox|outbox|gmail|mailbox|calendar|transcript|personal data|private|"
    r"meeting (?:notes|minutes)|voice history|api[ _-]?key|passcode|passphrase|sent (?:messages?|mail)|"
    r"(?:(?:my|our)\s+(?:[\w'-]+\s+){0,3})(?:meetings?|mail|accounts?|messages?|schedule|"
    r"appointments?|notes?|files?|preferences?|address|location|contacts?|phone|decisions?|"
    r"commitments?|to[ -]?do|action items?|daily brief|pending tasks?))\b|"
    r"\b(?:mi (?:correo|calendario|agenda|bandeja de entrada)|mon (?:agenda|calendrier)|"
    r"mes (?:messages|courriels)|mein(?:e|en)? (?:kalender|postfach))\b|"
    r"(?:私の|自分の)(?:予定|メール|カレンダー)|내\s*(?:메일|일정|캘린더)",
    re.IGNORECASE,
)


def is_public_question(text: str) -> bool:
    """Fail closed on protected data, even in a quoted or mixed request."""
    if not isinstance(text, str) or not text.strip():
        return False
    normalized = unicodedata.normalize("NFKC", text)
    return (
        public_text(normalized)
        and not _PRIVATE_DATA.search(normalized)
        and eligible(normalized) in (None, "research")
        and not probe_injection_signals(normalized)
        # public_text ignores URL contents to support public article identifiers.
        # Voice queries can include pasted credentials in those URLs.
        and not ("://" in normalized and ("@" in normalized or scrub_pii_for_memory(normalized)[1]))
    )


# A request for wording is not an account-read grant. This deny-only
# check can narrow a model proposal, never select an account or a tool.
def needs_private_source(text: str) -> bool:
    value = unicodedata.normalize("NFKC", text).casefold()
    transforms = (
        "翻译",
        "翻成",
        "怎么说",
        "如何表达",
        "translate",
        "translation",
        "how do you say",
        "翻訳",
        "訳して",
        "번역",
        "traduc",
        "traduire",
        "traduis",
        "traduction",
    )
    return any(token in value for token in transforms) and not is_public_question(value)
