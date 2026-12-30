"""天气时间事实由模板生成，新增语种翻译成品；天气需要判断时再补一句模型写的判断句。"""

import json
import logging
import re
from collections import Counter
from pathlib import Path

from aegis_pa.harness.facts import supported_claims
from aegis_pa.qa.capabilities.base import SummaryResult
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.config import settings
from aegis_pa.qa.capabilities.common.language import _LATIN_FUNCTION_WORDS
from aegis_pa.qa.capabilities.common.text_protection import protect_text
from aegis_pa.qa.capabilities.common.translate import translate
from aegis_pa.qa.capabilities.prompt_loader import load_prompt
from aegis_pa.qa.service.model_gateway import ModelContentError, ModelServiceError
from . import templates
from .time_render import time_summary_data
from .weather_render import select_weather_period, weather_summary_data

logger = logging.getLogger(__name__)
ANALYSIS_PROMPT = load_prompt(Path(__file__).parent / "prompts/analysis.md")
# 时间题的判断句（“会不会迟到”“现在打电话会不会太晚”）单独一份提示词，规则和天气不同：可以用事实句里已有的数字。
TIME_ANALYSIS_PROMPT = load_prompt(Path(__file__).parent / "prompts/time_analysis.md")
# 各书写系统的字符范围，用来在本地判断判断句是不是目标语言。
_SCRIPTS = {
    "han": re.compile(r"[㐀-鿿豈-﫿]"),
    "kana": re.compile(r"[぀-ヿㇰ-ㇿ]"),
    "hangul": re.compile(r"[가-힯ᄀ-ᇿ㄰-㆏]"),
    "cyrillic": re.compile(r"[Ѐ-ӿ]"),
    "arabic": re.compile(r"[؀-ۿ]"),
    "latin": re.compile(r"[A-Za-zÀ-ɏ]"),
}


def _language_ok(text, language):
    """只在本地判断判断句是不是目标语言，不调用模型。"""
    target = language.split("-")[0]
    counts = {name: len(pattern.findall(text)) for name, pattern in _SCRIPTS.items()}
    latin_words = len(re.findall(r"[A-Za-zÀ-ɏ]+", text))
    # 每种语言用什么文字、不能夹什么文字，写在各自的语言文件 SCRIPT 里。
    expected, conflicting = templates.SCRIPT[language]["expected"], templates.SCRIPT[language]["conflicting"]
    if expected != "latin":
        # 目标文字必须出现、冲突文字不能出现，夹的英文单词数不能超过目标文字的字数（日文可夹汉字）。
        return counts[expected] > 0 and not any(counts[name] for name in conflicting) and latin_words <= counts[expected]
    # 拉丁字母语言（英、西、法、德、葡）：不能夹其他文字；再用各语言高频功能词投票，别的语言明显领先就判不对。
    if any(counts[name] for name in conflicting) or not counts["latin"]:
        return False
    words = set(re.findall(r"[a-zÀ-ɏ]+", text.lower()))
    scores = {name: len(words & vocabulary) for name, vocabulary in _LATIN_FUNCTION_WORDS.items()}
    # 别的语言要明显领先（多 2 个以上常用词）才判不对：短句里“la”这类词西语法语都用，单靠一个词会误判。
    return all(score < scores.get(target, 0) + 2 for name, score in scores.items() if name != target)


def _weather_items(data):
    """把单地、多地、多时段的天气结果摊平成一项一项。"""
    for item in data.get("results", [data]):
        if "results" in item:
            yield from _weather_items(item)
        else:
            yield item.get("weather") or {}


def check_analysis(text, weather_data, language, budget, question="", alerts_noticed=False):
    """判断句不合格的原因；合格返回空字符串。不合格就整句丢掉，只交付事实句。"""
    if not text:
        return "empty"
    # 用户问题里出现过的数字、数词（如“未来三天”的“三天”）允许复述，先从判断句里去掉再查；没出现过的照样不许写。
    plain = text
    for token in [*re.findall(r"\d+(?:[.,]\d+)?", question),
                  *(match.group(0) for match in re.finditer(templates.NUMBER_WORDS[language], question, re.IGNORECASE))]:
        plain = re.sub(re.escape(token), " ", plain, flags=re.IGNORECASE)
    if re.search(r"\d", plain):
        return "digits"
    for idiom in templates.NUMBER_IDIOMS[language]:
        plain = plain.replace(idiom, " ")
    if re.search(templates.NUMBER_WORDS[language], plain, re.IGNORECASE):
        return "number_words"
    if not _language_ok(text, language):
        return "language"
    if len(text) > budget:
        return "too_long"
    lowered = text.lower()
    items = list(_weather_items(weather_data))
    # 降水概率≥50%、或有降水量、或天气状况本身是雨雪时，算“会下雨”。
    # 多天/多地时，每一项都会下雨才算：否则“明天晴天无雨，最适合爬山”这类只说其中一天的话会被误删。
    rainy = bool(items) and all((item.get("precipitation_probability") or 0) >= 0.5
                or (item.get("rain_1h") or item.get("rain") or 0) > 0
                or templates.CONDITION_GROUP.get(item.get("condition_code"), "") in templates._WET_GROUPS
                for item in items)
    if rainy and any(phrase.lower() in lowered for phrase in templates.RAIN_DENY[language]):
        return "rain_conflict"
    hot = any(max(item.get(key) or -273 for key in ("temperature", "temperature_max")) >= 33 for item in items)
    if hot and any(phrase.lower() in lowered for phrase in templates.HEAT_DENY[language]):
        return "heat_conflict"
    # 我们查不到任何官方预警，所以判断句任何时候都不能说“没有预警/无恶劣天气预警”。
    if any(phrase.lower() in lowered for phrase in templates.ALERT_DENY[language]):
        return "alert_claim"
    # 答案里已经有“暂不支持查询预警”的固定提示时，判断句再提预警就是重复，整句丢掉。
    if alerts_noticed and any(word.lower() in lowered for word in templates.ALERT_MENTION[language]):
        return "alert_repeated"
    # 判断句不能评价查不到的东西（雷雨、紫外线、花粉）：说“影响有限”等于替用户打包票。
    if any(word.lower() in lowered for word in templates.UNSUPPORTED_MENTION[language]):
        return "unsupported_mention"
    # 天气数据里没有大雨、大雪时，判断句不能说“大雨、暴雨”（把雨说大了）。
    heavy = any(templates.CONDITION_GROUP.get(item.get("condition_code"), "") in {"heavy_rain", "heavy_snow"} for item in items)
    if not heavy and any(word.lower() in lowered for word in templates.HEAVY_CLAIM[language]):
        return "heavy_claim"
    # 明确不会下雨（降水概率都低于20%、没有降水量、天气状况也不是雨雪）时，不能说“会下雨、带伞”。
    # 先去掉“不会下雨、不用带伞”这类否定说法，免得“不用带伞”里的“带伞”被误判。
    dry = bool(items) and all(
        (item.get("precipitation_probability") is not None or item.get("condition_code") is not None)
        and (item.get("precipitation_probability") or 0) < 0.2
        and not (item.get("rain_1h") or item.get("rain") or 0) > 0
        and templates.CONDITION_GROUP.get(item.get("condition_code"), "") not in templates._WET_GROUPS
        for item in items)
    if dry:
        # 提到雨或伞时，只要句中带否定或“可能性低”的小词（各语言 NEGATION，如“不、没、低”“not、no、low”），
        # 就当它在说“不会下雨、不用带伞”，不删；没有这些词才算在建议“会下雨、带伞”。
        claims = any(phrase.lower() in lowered for phrase in templates.RAIN_CLAIM[language])
        if claims and not re.search(templates.NEGATION[language], lowered):
            return "dry_rain_claim"
    return ""


def _first_sentence(text):
    """取第一句完整的话（到第一个句号、问号或感叹号为止，中英文标点都认）。"""
    # 中日文句号（。！？）后面不跟空格，直接算句子结束；英文等的 .!? 要后面是空格或结尾，避免把 3.5、e.g. 截断。
    # 例：「海に行くのに向いています。紫外線は不明です。」→「海に行くのに向いています。」
    match = re.match(r"(.+?(?:[。！？]|[.!?؟](?=\s|$)))", text)
    return match.group(1) if match else ""


def _weekend_past_skipped(data):
    """单地或多地的周末查询里，是否有一处跳过了已过去的那天。"""
    if not isinstance(data, dict):
        return False
    return bool(data.get("weekend_past_skipped")) or any(_weekend_past_skipped(item) for item in data.get("results", []))


def wants_analysis(question):
    """用户原话里有“要不要、适合吗、会不会、Should I”这类问法，就当作要写判断句。
    填参模型偶尔漏标 needs_analysis 时用来兜底；问题语言和答案语言可能不同，所以 10 种语言的问法都查。"""
    lowered = (question or "").lower()
    return any(cue.lower() in lowered for cues in templates.ADVICE_CUES.values() for cue in cues)


# 判断句不合格时告诉模型的改写要求（给模型看的说明，用中文写；判断句本身仍按 target_language 写）。
# 空句（模型认为数据不足）不重写。
_REWRITE_HINTS = {
    "digits": "含有数字，去掉所有数字和数词",
    "number_words": "含有数词，去掉所有数字和数词",
    "language": "不是 target_language，请只用 target_language 重写",
    "too_long": "太长，写成一句不超过 max_chars 个字符的短句",
    "rain_conflict": "和降雨事实矛盾：可能下雨时不能说不会下雨、不用带伞",
    "heat_conflict": "和气温矛盾：天气炎热时不能说凉爽、注意保暖",
    "alert_claim": "不要提预警，有没有预警都不说",
    "alert_repeated": "不要提预警，答案里已有固定说明",
    "dry_rain_claim": "降雨可能性低，不要说会下雨或建议带伞",
    "heavy_claim": "把雨雪说大了，只能照数据说雨雪大小",
    "unsupported_mention": "不要提雷雨、雷暴、紫外线、花粉这些查不到的东西",
}


async def _write_analysis(question, data, language, request, system_prompt=ANALYSIS_PROMPT):
    """调用一次模型写判断句，返回去掉首尾空白的句子；模型出错或格式不对返回 None。"""
    try:
        raw = await common_summary._summarize(
            question, data, language, request.model_context, system_prompt=system_prompt, scene="timeweather.analysis",
        )
        parsed = json.loads(raw)
        text = parsed.get("analysis") if isinstance(parsed, dict) else None
    except (ModelServiceError, ModelContentError, ValueError) as exc:
        logger.info("判断句 | 丢弃 | reason=model_output_invalid error=%s", type(exc).__name__)
        return None
    return text.strip() if isinstance(text, str) else ""


async def _analysis(facts, evidence, weather_data, language, request, question):
    """按需写判断句：调用模型，检查不合格就把原因告诉模型重写一次，还不合格才丢掉，不报错。"""
    # 判断句单独给固定字数（配置项），不和天气数据抢：天气数据再长，用户要的建议也照样写。
    budget = (settings.TIMEWEATHER_ANALYSIS_CHARS_CJK if templates.CHAR_CLASS[language] == "cjk"
              else settings.TIMEWEATHER_ANALYSIS_CHARS_OTHER)
    alerts_noticed = templates.NOTICE[language]["ALERTS_UNAVAILABLE"] in facts
    data = {"facts": facts, "weather": evidence, "max_chars": budget}
    for attempt in (1, 2):
        text = await _write_analysis(question, data, language, request)
        if text is None:
            return ""
        # 超长时先只留第一句完整的话（如两句里第二句超了，就留第一句）；第一句也超才算不合格。
        if len(text) > budget:
            first = _first_sentence(text)
            if first and len(first) <= budget:
                logger.info("判断句 | 截短 | length=%s→%s budget=%s", len(text), len(first), budget)
                text = first
        reason = check_analysis(text, weather_data, language, budget, question=question, alerts_noticed=alerts_noticed)
        # 整段不合格但第一句（结论句）本身合格时，只留第一句，不整段丢掉：
        # 例：179“适合去海边吗”写成“比较适合，风不大。紫外线查不到。”，后一句提了查不到的紫外线，留下“比较适合，风不大。”
        first = _first_sentence(text)
        if reason and first and first != text and not check_analysis(
                first, weather_data, language, budget, question=question, alerts_noticed=alerts_noticed):
            logger.info("判断句 | 只留第一句 | reason=%s length=%s→%s", reason, len(text), len(first))
            text, reason = first, ""
        if not reason:
            logger.info("判断句 | 保留 | length=%s budget=%s attempt=%s", len(text), budget, attempt)
            return text
        # 记下被丢的原句（模型写的判断，不含用户原话和定位），方便排查是写得不对还是检查误杀。
        logger.info("判断句 | %s | reason=%s | text=%s", "重写" if attempt == 1 and reason in _REWRITE_HINTS else "丢弃", reason, text[:200])
        if attempt == 2 or reason not in _REWRITE_HINTS:
            return ""
        # 第一次不合格：把原句和原因交给模型，只重写这一次。
        data = {**data, "feedback": {"previous": text, "problem": _REWRITE_HINTS[reason]}}
    return ""


def check_time_analysis(text, facts, language, budget, question="", history=""):
    """时间判断句不合格的原因；合格返回空字符串。
    数字只能是事实句、用户问题里已经有的（如“23:33”“九点”里的数），模型自己算出的新数字一律不行。"""
    if not text:
        return "empty"
    allowed = set(re.findall(r"\d+", f"{facts} {question}"))
    if any(number not in allowed for number in re.findall(r"\d+", text)) or not supported_claims(text, [facts, question]):
        return "time_digits"
    if not _language_ok(text, language):
        return "language"
    if len(text) > budget:
        return "too_long"
    return ""


async def _time_analysis(facts, evidence, language, request, question):
    """时间题按需补一句判断：不合格把原因告诉模型重写一次，还不合格就不补，不报错。"""
    budget = (settings.TIMEWEATHER_ANALYSIS_CHARS_CJK if templates.CHAR_CLASS[language] == "cjk"
              else settings.TIMEWEATHER_ANALYSIS_CHARS_OTHER)
    data = {"facts": facts, "time": evidence, "max_chars": budget,
            **({"history": request.history[-5:]} if request.history else {})}
    for attempt in (1, 2):
        text = await _write_analysis(question, data, language, request, system_prompt=TIME_ANALYSIS_PROMPT)
        if text is None:
            return ""
        if len(text) > budget and (first := _first_sentence(text)) and len(first) <= budget:
            text = first
        reason = check_time_analysis(text, facts, language, budget, question=question,
                                     history=json.dumps(data.get("history") or [], ensure_ascii=False))
        if not reason:
            logger.info("判断句 | 时间 | 保留 | length=%s attempt=%s", len(text), attempt)
            return text
        logger.info("判断句 | 时间 | %s | reason=%s", "重写" if attempt == 1 and reason != "empty" else "丢弃", reason)
        if attempt == 2 or reason == "empty":
            return ""
        problem = {"time_digits": "出现了事实句和问题里没有的数字，去掉这些数字，只给结论",
                   "language": "不是 target_language，请只用 target_language 重写",
                   "too_long": "太长，写成一句不超过 max_chars 个字符的短句"}[reason]
        data = {**data, "feedback": {"previous": text, "problem": problem}}
    return ""


async def summarize(result, request):
    data, target_language = result.data, request.processing_language
    # 新语种复用已校验的事实模板与判断句检查，最终仅翻译成品。
    language = target_language if target_language in templates.LANGUAGES else "en-US"
    # Reuse native templates for a regional variant of the same language.
    # An exact clock reading must not wait for a second model to translate numbers.
    if result.route == "time" and not result.summary_options.get("needs_analysis"):
        language = next((code for code in templates.LANGUAGES
                         if code.split("-")[0] == target_language.split("-")[0]), language)
    options = result.summary_options
    params = {"requested_weather_fields": options.get("requested_weather_fields") or [],
              "temperature_unit": options.get("temperature_unit") or "celsius"}
    if result.route == "time_weather":
        time_data, weather_data = data["time"], data["weather"]
    elif result.route == "time":
        time_data, weather_data = data, None
    else:
        time_data, weather_data = None, data
    evidence = {}
    if time_data is not None:
        evidence["time"] = time_summary_data(time_data)
    if weather_data is not None:
        evidence["weather"] = weather_summary_data(weather_data, params["requested_weather_fields"])
    # 只记录模板使用的公开事实，不记录用户问题、坐标、userId 或定位请求。
    logger.info("模板输入 | %s", json.dumps(evidence, ensure_ascii=False))
    parts = []
    if time_data is not None:
        parts.append(templates.render_time(time_data, language, options.get("clock_format")))
        if time_data.get("weather_error"):
            parts.append(templates.notice(time_data["weather_error"].get("code"), language, time_data["weather_error"]))
            # 天气查失败时，问到的雷阵雨/预警仍要说明不支持。
            if "alerts" in params["requested_weather_fields"]:
                parts.append(templates.notice("ALERTS_UNAVAILABLE", language))
    if weather_data is not None:
        # 问的是未来1小时内（已按当前天气查）：先说一句给不了分钟级数据
        if weather_data.get("minute_precision_unavailable"):
            parts.append(templates.NOTICE[language]["MINUTE_PRECISION"])
        parts.append(templates.render_weather_facts(weather_data, params, language))
        # 周末里已过去的周六被跳过时，说一句“周六已经过去，只查了周日”，用户和判断句都不会再当成有两天数据。
        if _weekend_past_skipped(weather_data):
            parts.append(templates.NOTICE[language]["WEEKEND_PAST"])
    answer = templates.JOINER[language]["space"].join(parts)
    # 只有单独问天气、需要判断（填参标了 needs_analysis，或用户问法里有“要不要、会不会”等）、且查询没失败时，才补判断句；时间题和组合题不写。
    question = options.get("finish_question") or request.question
    # 兜底只看用户问法；条件核对、多日挑选的结论已由程序算好，不再让模型补一句。
    # 只问了查不到的项（预警、紫外线、花粉）时也不补：没有可判断的数据。
    concluded = isinstance(weather_data, dict) and bool(weather_data.get("condition_result") or select_weather_period(weather_data)
                                                         or set(params["requested_weather_fields"]) <= {"alerts", "uv", "pollen"})
    needs_analysis = options.get("needs_analysis") or (wants_analysis(question) and not concluded)
    if needs_analysis and not options.get("needs_analysis"):
        logger.info("判断句 | 兜底 | 填参未标 needs_analysis，按用户问法补写")
    if (result.route == "weather" and needs_analysis and answer
            and result.source != "time_weather_error"):
        analysis = await _analysis(answer, evidence["weather"], weather_data, language, request, question)
        if analysis:
            answer = templates.JOINER[language]["space"].join([answer, analysis])
    # 时间题只看填参标的 needs_analysis（如“是不是要迟到了”），不按“吗”这类问法兜底：
    # 时间题里“纽约现在是夏令时吗”这种是非题很多，兜底会给普通报时也多调一次模型。
    if result.route == "time" and options.get("needs_analysis") and answer and not time_data.get("error"):
        analysis = await _time_analysis(answer, evidence["time"], language, request, question)
        if analysis:
            answer = templates.JOINER[language]["space"].join([answer, analysis])
    if language.split("-")[0] != target_language.split("-")[0] and answer:
        protected = {}
        # 保留模板生成的数值、日期、钟点和正负号，译文不得丢失或改写。
        number = re.compile(r"[+−-]?\d+(?:[.,:/-]\d+)*")
        marked = number.sub(lambda match: protect_text(match.group(), protected), answer)
        translated = await translate(marked, target_language, context=request.model_context,
                                     protected=protected, source_language="en")
        if translated and Counter(number.findall(translated)) == Counter(protected.values()):
            answer = translated
        else:
            logger.warning("天气时间译文不可用 | target_language=%s", target_language)
            answer = None
    return SummaryResult(answer=answer, answer_language=target_language, fixed_answer=True)
