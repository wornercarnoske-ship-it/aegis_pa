"""按当前问句选择流式状态，不参与问答选路。"""

import re
import unicodedata

from aegis_pa.qa.service.stream_events import emit_status, is_streaming, task_for_route
from . import status_task_languages


_WAKE_WORD = re.compile(r"^(?:hey[, ]+halliday|嘿[，, ]*halliday)[\s,，:：!！]*")
_TRANSLATION = re.compile(
    r"^(?:(?:please\s+)?translate\b|(?:can|could|would) you (?:please )?translate\b|"
    r"how (?:do you|should i) say\b.+\bin\s+\w|(?:请|帮我|请帮我)?(?:翻译|翻成|译成)|"
    r"把.+(?:翻译成|翻成|译成)|.+用[\u4e00-\u9fff]{1,5}怎么说)"
)
_WEATHER = re.compile(
    r"^(?:weather(?:[\s,.!?]+weather)*[\s,.!?]*|"
    r"(?:(?:what(?:'s| is)|how(?:'s| is)|check|show me|tell me|give me)\b.*?)?\s*"
    r"(?:the\s+)?(?:(?:today|tomorrow)'s\s+)?(?:weather(?:s)?|weather forecast)"
    r"(?:\s+(?:today|tomorrow|like|in|for|this|next|right now)\b.*)?|"
    r"(?:will it|is it going to|does it) (?:rain|snow)\b.*|"
    r"(?:what(?:'s| is)|how(?:'s| is))\b[^?]*\b(?:chance of rain|temperature)\b.*)$"
)
_WEATHER_ZH = re.compile(
    r"^(?:天气|天氣|(?:查|查一下|看看|看一下|查询|告诉我).{0,20}(?:天气|天氣|预报|預報|气温|氣溫).*|"
    r".{0,20}(?:天气|天氣|气温|氣溫)(?:如何|怎么样|怎麼樣|多少|预报|預報)?|"
    r".{0,20}(?:会不会下雨|會不會下雨|是否下雨|会下雨吗|會下雨嗎|会下雪吗|要带伞吗|要帶傘嗎)|"
    r"(?:刚才说|剛才說)?(?:今天|明天|现在|現在)?几度(?:来着)?|"
    r"(?:刚才说|剛才說)?(?:今天|明天|现在|現在)?幾度(?:來著)?)$"
)
_NEWS = re.compile(
    r"^(?:news|headlines|(?:(?:what(?:'s| are| is)|show me|tell me|give me|find|read me)\b.*?)?\s*"
    r"(?:the\s+)?(?:[\w-]+\s+){0,5}(?:news|headlines)(?:\s+(?:today|now|on|about|in|from)\b.*)?|"
    r"(?:新闻|新聞|热点|熱點)|.{0,16}(?:新闻|新聞|头条|頭條|热点|熱點)(?:有哪些|是什么|是什麼|有吗|有嗎)?)$"
)
_REPEAT = re.compile(
    r"^(?:(?:say|read|tell me) (?:it|that) again|(?:can|could) you repeat (?:it|that)|"
    r"repeat (?:it|that)|再(?:说|說|播|读|讀)一遍|重复一遍|重複一遍)$"
)
_FOLLOW_UP = {
    "weather": re.compile(
        r"^(?:(?:(?:and|what about|how about)\s+)?(?:today|tomorrow|tonight|this afternoon|next week)|"
        r"(?:那|那么|那麼)?(?:今天|明天|后天|後天|今晚|晚上|下午|下周|下週)呢?)$"
    ),
    "news": re.compile(
        r"^(?:(?:and |what about )?(?:the )?(?:first|second|third|next|last)(?: (?:one|story|item))?|"
        r"(?:那)?(?:第[一二三四五1-5]条|第[一二三四五1-5]條|下一条|下一條)(?:呢|讲了什么|講了什麼)?)$"
    ),
    "translate": re.compile(
        r"^(?:(?:(?:in|into) (?:english|chinese|japanese|korean|french|spanish|german|portuguese|russian|arabic)"
        r"(?: instead)?|make it (?:more natural|more casual|more formal|shorter))|"
        r"(?:改成|换成|換成|那)?(?:中文|英文|英语|英語|日语|日語|韩语|韓語|法语|法語|德语|德語)呢?|"
        r"(?:再|改得)?(?:口语|口語|自然|正式|简短|簡短)(?:一)?[点點])$"
    ),
}


def _normalize(question: str) -> str:
    text = " ".join(unicodedata.normalize("NFC", question).casefold().replace("’", "'").split())
    return _WAKE_WORD.sub("", text).strip(" .!?。！？,，¿¡؟،")


def _explicit_task(question: str) -> str | None:
    if _TRANSLATION.match(question) or status_task_languages.EXPLICIT["translate"].fullmatch(question):
        return "translate"
    if _NEWS.fullmatch(question) or status_task_languages.EXPLICIT["news"].fullmatch(question):
        return "news"
    if (_WEATHER.fullmatch(question) or _WEATHER_ZH.fullmatch(question)
            or status_task_languages.EXPLICIT["weather"].fullmatch(question)):
        return "weather"
    return None


def _continues_task(question: str, task: str) -> bool:
    return bool(_REPEAT.fullmatch(question) or _FOLLOW_UP[task].fullmatch(question)
                or status_task_languages.REPEAT.fullmatch(question)
                or status_task_languages.FOLLOW_UP[task].fullmatch(question))


def _status_task(question: str, intent: str, history: list[dict] | None) -> str | None:
    default = task_for_route(intent)
    # 翻译路线也接收只包含原文的追问，例如用户发来一句天气问句作为翻译材料。
    if default == "translate":
        return default
    if intent not in {"weather", "time_weather", "direct_answer", "clarification",
                      "time", "websearch"}:
        return default
    question = _normalize(question)
    explicit = _explicit_task(question)
    if explicit:
        return explicit
    if default == "weather":
        return default

    previous = None
    for turn in (history or [])[-5:]:
        prior_question = _normalize(turn["question"])
        task = _explicit_task(prior_question)
        if task or not previous or not _continues_task(prior_question, previous):
            previous = task
    if previous and _continues_task(question, previous):
        return previous
    # 保留普通网页搜索在实际发起查询时发送原有状态。
    return None if default == "news" else default


def emit_turn_status(question: str, intent: str, history: list[dict] | None) -> None:
    if is_streaming():
        task = _status_task(question, intent, history)
        if task is not None:
            emit_status(intent, task)
