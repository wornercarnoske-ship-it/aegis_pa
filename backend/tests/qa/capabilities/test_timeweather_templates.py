"""实施计划的 D、E、TE、H 规则逐例保留编号，最终共 57 例。"""
import asyncio
import json
import copy
import logging

import pytest

from aegis_pa.qa.capabilities.timeweather import templates as t

DATA = {"location": {"name": "北京"}, "requested_time": {"type": "day_period", "day_offset": 1, "period": "afternoon"},
        "weather": {"condition_code": 500, "precipitation_probability": .6, "wind_speed": 4.2}}
FIELDS = {"requested_weather_fields": ["condition", "precipitation_probability", "wind_speed"]}
TIME = {"operation": "current_time", "target_name": "东京", "date": "2026-10-24", "time": "15:05", "requested_fields": ["time"]}


def test_E01():
    assert t.render_weather_facts(DATA, FIELDS, "zh-CN") == "北京明天下午小雨，降水概率60%，风速4.2米/秒。"


def test_E02():
    data = {**DATA, "location": {"name": "Beijing"}}
    assert t.render_weather_facts(data, FIELDS, "en-US") == "Beijing tomorrow afternoon: light rain, 60% chance of rain, wind 4.2 m/s."


def test_E07():
    data = {**DATA, "weather": {"condition_code": 999}}
    assert "天气状况未知" in t.render_weather_facts(data, {"requested_weather_fields": ["condition"]}, "zh-CN")


def test_E08():
    data = {"results": [{**DATA, "weather": {"precipitation_probability": .6, "temperature": 35, "wind_direction": 45}} for _ in range(7)]}
    answer = t.render_weather_facts(data, {"requested_weather_fields": ["precipitation_probability"]}, "zh-CN")
    assert answer.count("60%") == 7
    assert "35" not in answer and "东北风" not in answer


def test_E09(caplog):
    data = {"results": [{**DATA, "weather": {"precipitation_probability": .6, "wind_speed": 4.2, "humidity": 70}} for _ in range(7)]}
    with caplog.at_level(logging.INFO):
        answer = t.render_weather_facts(data, {"requested_weather_fields": ["precipitation_probability", "wind_speed", "humidity"]}, "zh-CN")
    assert all(answer.count(text) == 7 for text in ("60%", "4.2", "70%"))
    assert len(answer) > 130 and "超长" in caplog.text and answer.endswith("。")


def test_E10():
    assert t.render_weather_facts(DATA, {"requested_weather_fields": ["uv"]}, "zh-CN") == t.NOTICE["zh-CN"]["UV_UNAVAILABLE"]


def test_E11():
    answer = t.render_weather_facts(DATA, {"requested_weather_fields": ["precipitation_probability", "uv"]}, "en-US")
    assert answer.index("60%") < answer.index("UV index")


def test_E14(monkeypatch):
    table = copy.deepcopy(t.FIELD_TEXT)
    table["en-US"]["range"] = "{maximum}"
    monkeypatch.setattr(t, "FIELD_TEXT", table)
    with pytest.raises(ValueError, match="占位符"):
        t.check_templates()


def test_E16():
    answer = t.render_weather_facts(DATA, {"requested_weather_fields": ["humidity"]}, "zh-CN")
    assert "湿度暂不可用" in answer and "60" not in answer



# ---------- D 组：判断句检查（固定天气数据和“模型写的判断句”，不调用真实模型） ----------
from types import SimpleNamespace

from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.timeweather import summarizer as tw_summarizer
from aegis_pa.qa.config import settings

RAIN60 = {"weather": {"precipitation_probability": .6}}
HOT35 = {"weather": {"temperature_max": 35}}


@pytest.mark.parametrize("case,data,text,language,expected", [
    ("D01", RAIN60, "降水概率只有5%，放心出门。", "zh-CN", "digits"),
    ("D02", RAIN60, "可能下雨，建议带伞。", "zh-CN", ""),
    ("D03", RAIN60, "不会下雨，不用带伞。", "zh-CN", "rain_conflict"),
    ("D04", RAIN60, "It won't rain, no umbrella needed.", "en-US", "rain_conflict"),
    ("D05", RAIN60, "No va a llover, no necesitas paraguas.", "es-US", "rain_conflict"),
    ("D06", RAIN60, "雨は降らないので傘は不要です。", "ja-JP", "rain_conflict"),
    ("D07", {"weather": {"rain": 2, "precipitation_probability": None}}, "今天不会下雨。", "zh-CN", "rain_conflict"),
    ("D08", HOT35, "天气凉爽，注意保暖。", "zh-CN", "heat_conflict"),
    ("D09", HOT35, "天气炎热，注意防暑。", "zh-CN", ""),
    ("D10", {"weather": {"temperature_max": 20}}, "It is a nice day.", "zh-CN", "language"),
    ("D13", {"weather": {"temperature_min": 18, "temperature_max": 25}}, "白天约25℃，早晚18℃左右，适合出游。", "zh-CN", "digits"),
    ("D14", {"weather": {"temperature": 30, "precipitation_probability": .6}}, "降水概率30%，可以出门。", "zh-CN", "digits"),
    ("D15", {"weather": {"wind_speed": 12}}, "风较大，户外注意安全。", "zh-CN", ""),
    ("D16a", {"weather": {"temperature": 30}}, "气温三十度左右，注意防晒。", "zh-CN", "number_words"),
    ("D16b", {"weather": {"temperature": 30}}, "Around thirty degrees, stay hydrated.", "en-US", "number_words"),
    ("D17", RAIN60, "비가 오지 않으니 우산은 필요 없어요.", "ko-KR", "rain_conflict"),
    ("D18", RAIN60, "Il ne pleuvra pas, pas besoin de parapluie.", "fr-FR", "rain_conflict"),
    ("D19", RAIN60, "Es wird nicht regnen, kein Schirm nötig.", "de-DE", "rain_conflict"),
    ("D20", RAIN60, "Não vai chover, não precisa de guarda-chuva.", "pt-BR", "rain_conflict"),
    ("D21", RAIN60, "Дождя не будет, зонт не нужен.", "ru-RU", "rain_conflict"),
    ("D22", {"weather": {"temperature_max": 30}}, "الجو حار، اشرب الكثير من الماء.", "ar-SA", ""),
])
def test_D_judgment_check(case, data, text, language, expected):
    assert tw_summarizer.check_analysis(text, data, language, budget=100) == expected


def test_D11_too_long_for_remaining_budget():
    # 事实句已有 90 字，中文上限 130，判断句最多 40 字；50 字的判断句要丢掉。
    text = "天气不错，" * 10
    assert tw_summarizer.check_analysis(text, {"weather": {"temperature_max": 20}}, "zh-CN", budget=130 - 90) == "too_long"


def _analysis_request():
    return SimpleNamespace(model_context=None, question="明天适合出门吗？")


def test_D12_long_facts_still_get_fixed_budget_from_config(monkeypatch):
    # 2026-10-25 用户确认：事实句再长（这里 110 字），判断句也照写，字数上限取配置（这里临时改成 25 验证确实读配置）。
    seen = []
    async def model(question, data, *args, **kwargs):
        seen.append(data["max_chars"])
        return '{"analysis": "天气晴好，适合出门走走。"}'
    monkeypatch.setattr(common_summary, "_summarize", model)
    monkeypatch.setattr(settings, "TIMEWEATHER_ANALYSIS_CHARS_CJK", 25)
    facts = "晴" * 110
    assert asyncio.run(tw_summarizer._analysis(facts, {}, {"weather": {}}, "zh-CN", _analysis_request(), "问")) == "天气晴好，适合出门走走。"
    assert seen == [25]


@pytest.mark.parametrize("output", ["", "不是JSON", '{"other": "x"}', '["可能下雨"]', '{"analysis": 3}'])
def test_D16_empty_or_invalid_output_is_dropped(monkeypatch, output, caplog):
    async def model(*args, **kwargs):
        if not output:
            raise tw_summarizer.ModelContentError("摘要模型返回空内容")
        return output
    monkeypatch.setattr(common_summary, "_summarize", model)
    with caplog.at_level(logging.INFO):
        assert asyncio.run(tw_summarizer._analysis("北京明天晴。", {}, {"weather": {}}, "zh-CN", _analysis_request(), "问")) == ""
    assert "判断句 | 丢弃" in caplog.text


def test_D_kept_analysis_is_appended_after_facts(monkeypatch):
    # 合格的判断句接在事实句后面，用 timeweather.analysis 这个 scene 调用一次。
    calls = []
    async def model(question, data, language, context, *, system_prompt, scene):
        calls.append(scene)
        assert data["facts"] == "北京明天下午小雨，降水概率60%，风速4.2米/秒。"
        assert data["max_chars"] == settings.TIMEWEATHER_ANALYSIS_CHARS_CJK
        return '{"analysis": "可能下雨，出门建议带伞。"}'
    monkeypatch.setattr(common_summary, "_summarize", model)
    result = SimpleNamespace(route="weather", source="third_party_weather", data=DATA,
                             summary_options={**FIELDS, "needs_analysis": True})
    request = SimpleNamespace(processing_language="zh-CN", model_context=None, question="明天下午要带伞吗？")
    summary = asyncio.run(tw_summarizer.summarize(result, request))
    assert summary.answer == "北京明天下午小雨，降水概率60%，风速4.2米/秒。可能下雨，出门建议带伞。"
    assert calls == ["timeweather.analysis"]
    assert summary.fixed_answer


def test_D_needs_analysis_false_skips_model(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("needs_analysis=false 时不能调用模型")
    monkeypatch.setattr(common_summary, "_summarize", forbidden)
    result = SimpleNamespace(route="weather", source="third_party_weather", data=DATA, summary_options=FIELDS)
    request = SimpleNamespace(processing_language="zh-CN", model_context=None, question="明天下午天气？")
    assert asyncio.run(tw_summarizer.summarize(result, request)).answer == "北京明天下午小雨，降水概率60%，风速4.2米/秒。"


# ---------- E 组补齐：十种语言的天气模板 ----------
from datetime import datetime, timezone

from babel.dates import get_day_names

from aegis_pa.qa.capabilities.timeweather import time_weather
from aegis_pa.qa.capabilities.timeweather.weather_render import evaluate_weather_conditions
from aegis_pa.qa.config import settings

NAMES = {"zh-CN": "北京", "en-US": "Beijing", "es-US": "Pekín", "ja-JP": "北京", "ko-KR": "베이징",
         "fr-FR": "Pékin", "de-DE": "Peking", "pt-BR": "Pequim", "ru-RU": "Пекин", "ar-SA": "بكين"}


def localized(language, **weather):
    # 地名用填参给的目标语种展示名；天气数据默认同 E01（明天下午、小雨、降水概率60%、风速4.2米/秒）。
    return {**DATA, "location": {"name": "Beijing", "display_name": NAMES[language]},
            "weather": weather or DATA["weather"]}


@pytest.mark.parametrize("language,expected", [
    # E03：西语按美国西语习惯，小数点写“.”；德、法、葡、俄写“,”见 E17。
    ("es-US", "Pekín mañana por la tarde: lluvia ligera, probabilidad de lluvia 60%, viento 4.2 m/s."),
    # E04：日语用“の”连接地名和时段，全角标点。
    ("ja-JP", "北京の明日午後：小雨、降水確率60%、風速4.2m/s。"),
    # E17：新增 6 种语言都能拼出完整句子，小数按当地习惯。
    ("ko-KR", "베이징 내일 오후: 약한 비, 강수 확률 60%, 풍속 4.2m/s."),
    ("fr-FR", "Pékin demain l’après-midi : pluie faible, 60 % de risque de pluie, vent 4,2 m/s."),
    ("de-DE", "Peking morgen Nachmittag: leichter Regen, Regenwahrscheinlichkeit 60 %, Wind 4,2 m/s."),
    ("pt-BR", "Pequim amanhã à tarde: chuva fraca, 60% de chance de chuva, vento 4,2 m/s."),
    ("ru-RU", "Пекин завтра днём: небольшой дождь, вероятность дождя 60%, ветер 4,2 м/с."),
    ("ar-SA", "بكين غدًا بعد الظهر: مطر خفيف، احتمال المطر 60%، سرعة الرياح 4.2 م/ث."),
], ids=["E03", "E04", "E17-ko", "E17-fr", "E17-de", "E17-pt", "E17-ru", "E17-ar"])
def test_E03_E04_E17_full_sentence(language, expected):
    assert t.render_weather_facts(localized(language), FIELDS, language) == expected


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_E05_wind_direction_in_every_language(language):
    answer = t.render_weather_facts(localized(language, wind_directions=["NE"]), {"requested_weather_fields": ["wind_direction"]}, language)
    assert t.WIND_DIRECTION[language]["NE"] in answer
    if language != "en-US":
        assert "northeast" not in answer


def test_E06_every_condition_code_has_text_in_every_language():
    codes = [*range(200, 233), *range(300, 322), *range(500, 532), *range(600, 623), *range(701, 782), *range(800, 805)]
    for code in codes:
        group = t.CONDITION_GROUP.get(code)
        assert group, code
        for language in t.LANGUAGES:
            assert t.CONDITION_TEXT[language][group].strip()


THUNDER = {"zh-CN": "雷", "en-US": "thunder", "es-US": "torment", "ja-JP": "雷", "ko-KR": "뇌우", "fr-FR": "orage",
           "de-DE": "gewitter", "pt-BR": "trovoada", "ru-RU": "гроз", "ar-SA": "رعد"}


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_E07a_thunderstorm_codes_render_as_rain(language):
    for code in range(200, 233):
        answer = t.render_weather_facts(localized(language, condition_code=code), {"requested_weather_fields": ["condition"]}, language)
        assert t.CONDITION_TEXT[language]["rain"] in answer
        assert THUNDER[language] not in answer.lower()


def test_E12_alerts_in_japanese_keep_ordinary_weather_first():
    answer = t.render_weather_facts(localized("ja-JP", condition_code=800), {"requested_weather_fields": ["alerts"]}, "ja-JP")
    assert answer.index("晴れ") < answer.index(t.NOTICE["ja-JP"]["ALERTS_UNAVAILABLE"])


def test_E13_missing_japanese_entry_blocks_startup(monkeypatch):
    table = copy.deepcopy(t.FIELD_TEXT)
    del table["ja-JP"]["humidity"]
    monkeypatch.setattr(t, "FIELD_TEXT", table)
    with pytest.raises(ValueError, match="缺少条目"):
        t.check_templates()


def test_E15_extra_language_blocks_startup(monkeypatch):
    table = copy.deepcopy(t.NOTICE)
    table["it-IT"] = table["en-US"]
    monkeypatch.setattr(t, "NOTICE", table)
    with pytest.raises(ValueError, match="模板语种不完整"):
        t.check_templates()


def test_E18_arabic_uses_ascii_digits_everywhere():
    answer = t.render_weather_facts(localized("ar-SA"), FIELDS, "ar-SA")
    assert "60" in answer and "4.2" in answer
    assert not any("٠" <= char <= "٩" for char in answer)


# 各语言里本来就和英文同形的词（法语 minimum/maximum、tornado）允许相同。
_SAME_AS_ENGLISH = {"tornado", "Tornado", "minimum {value}", "maximum {value}"}
_FOREIGN = {"latin": r"[A-Za-z]{3,}", "cjk": r"[぀-ヿ㐀-鿿가-힯]", "cyrillic": r"[Ѐ-ӿ]", "arabic": r"[؀-ۿ]"}


def _template_strings(language):
    for table in (t.CONDITION_TEXT, t.TIME_PHRASE, t.FIELD_TEXT, t.FIELD_LABEL, t.WIND_DIRECTION, t.CONDITION_CHECK, t.NOTICE):
        for key, value in table[language].items():
            yield key, value, table["en-US"][key]
    for table in (t.TIME_WORDS, t.TIME_STYLE, t.TIME_DAYLIGHT):
        for index, value in enumerate(table[language]):
            yield index, value, table["en-US"][index]


@pytest.mark.parametrize("language", [language for language in t.LANGUAGES if language != "en-US"])
def test_E19_templates_have_no_foreign_text(language):
    import re
    for key, value, english in _template_strings(language):
        text = re.sub(r"\{[a-z_]+\}|UTC|hPa|km|mm|m/s|km/h|°C|IANA", "", value)
        # 不能直接照抄英文：去掉占位符和单位后还有英文单词、且和英文原文完全一样，就是漏翻（同形词除外）。
        assert value != english or value in _SAME_AS_ENGLISH or not re.search(_FOREIGN["latin"], text), (key, value)
        # 不夹别的文字：拉丁文字语言里不能有中日韩、西里尔、阿拉伯字母；非拉丁文字语言里不能有成段英文。
        if language in {"es-US", "fr-FR", "de-DE", "pt-BR"}:
            assert not any(re.search(_FOREIGN[name], text) for name in ("cjk", "cyrillic", "arabic")), (key, value)
        else:
            assert not re.search(_FOREIGN["latin"], text), (key, value)


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_E20_condition_checks_in_every_language(monkeypatch, language):
    # 降雨概率10%（<20% 满足）、阵风25公里/小时（<30 满足）、预警查不到（无法确认）→ 总结论“无法确认全部满足”。
    data = localized(language, precipitation_probability=.1, wind_gust=25 / 3.6, coverage={"complete": True})
    data["condition_result"] = evaluate_weather_conditions(data, {
        "precipitation_probability_below": 0.2, "wind_gust_below": 30, "wind_gust_unit": "km/h", "require_no_alerts": True})
    answer = t.render_weather_facts(data, {"requested_weather_fields": []}, language)
    table = t.CONDITION_CHECK[language]
    assert answer.startswith(table["overall_unknown"])
    assert answer.count(table["met"]) >= 2 and table["no_active_alerts"] in answer and table["unknown"] in answer
    assert "10" in answer and "25" in answer and "30" in answer


# ---------- TE 组补齐：十种语言的时间模板 ----------
TOKYO = {"operation": "current_time", "target_name": "東京", "date": "2026-12-26", "time": "15:05", "requested_fields": ["time"]}
CLOCK = {"zh-CN": "下午3点5分", "ja-JP": "15時5分", "ko-KR": "15시 5분"}


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_TE01_clock_in_every_language(language):
    # 中文“下午3点5分”、日文“15時5分”、韩文“15시 5분”，其他语言 24 小时制“15:05”（沿用改造前已上线写法）。
    assert CLOCK.get(language, "15:05") in t.render_time(TOKYO, language)


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_TE02_saturday_in_every_language(language):
    answer = t.render_time({**TOKYO, "requested_fields": ["weekday"]}, language)
    saturday = t.TIME_WORDS[language][0].split()[5]
    assert saturday in answer
    if language != "zh-CN":
        # 中文沿用“周六”；其他语言和 babel 的本地星期名一致。
        assert saturday == get_day_names(locale=language.replace("-", "_"))[5]


@pytest.mark.parametrize("language,expected", [
    ("zh-CN", "2026年12月25日"), ("en-US", "Dec 25, 2026"), ("es-US", "25 de diciembre de 2026"), ("ja-JP", "2026年12月25日"),
    ("ko-KR", "2026년 12월 25일"), ("fr-FR", "25 décembre 2026"), ("de-DE", "25. Dezember 2026"),
    ("pt-BR", "25 de dezembro de 2026"), ("ru-RU", "25 декабря 2026"), ("ar-SA", "25 ديسمبر 2026"),
])
def test_TE03_date_in_every_language(language, expected):
    assert t.date_text("2026-12-25", language) == expected


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_TE04_crossing_date_states_the_target_day(language):
    # 北京23:00换算到纽约是前一天：跨日时写出目标地的完整日期和星期，让用户看出是哪一天。
    data = {"operation": "convert_time", "target_name": "NY", "date": "2026-12-25", "time": "10:00",
            "requested_fields": ["time"], "crosses_date": True}
    answer = t.render_time(data, language)
    assert t.TIME_WORDS[language][0].split()[4] in answer
    assert ("2026年12月25日" if language in {"zh-CN", "ja-JP"} else "2026년 12월 25일" if language == "ko-KR" else "2026-12-25") in answer


@pytest.mark.parametrize("day,expected", [("2026-10-31", "21:00"), ("2026-11-02", "22:00")])
def test_TE05_dst_offset_follows_the_actual_date(day, expected):
    # 纽约 11 月 1 日从夏令时切回：切换前 9 点是北京 21 点，切换后是 22 点，偏移量按当天实际算。
    data = asyncio.run(time_weather._execute_time(
        operation="convert_time", source_location={"type": "named", "location": "New York City,US", "display_name": "New York"},
        target_location={"type": "named", "location": "Beijing,CN", "display_name": "Beijing"},
        source_time={"type": "local_datetime", "datetime": f"{day}T09:00:00"}, requested_fields=["time"],
        request_timezone="UTC+08:00", language="en-US", now=datetime(2026, 10, 25, tzinfo=timezone.utc)))
    assert expected in t.render_time(data, "en-US")


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_TE06_negative_offset_says_who_is_ahead(language):
    data = {"operation": "offset_difference", "target_name": "Los Angeles", "source_name": "北京", "offset_difference_seconds": -54000}
    answer = t.render_time(data, language)
    assert "-15" not in answer and "15" in answer
    assert answer.index("北京") < answer.index("Los Angeles")


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_TE07_reminder_notice_in_every_language(language):
    answer = t.render_time({**TOKYO, "reminder_time": "07:00"}, language)
    assert t.TIME_WORDS[language][6].format(time="07:00") in answer


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_TE08_location_not_found_in_every_language(language):
    answer = t.render_time({"error": {"code": "LOCATION_NOT_FOUND"}}, language)
    assert answer == t.NOTICE[language]["LOCATION_NOT_FOUND"]
    assert not any(char.isdigit() for char in answer)


def test_TE09_missing_japanese_time_entry_blocks_startup(monkeypatch):
    table = dict(t.TIME_STYLE)
    table["ja-JP"] = table["ja-JP"][:-1]
    monkeypatch.setattr(t, "TIME_STYLE", table)
    with pytest.raises(ValueError, match="缺少条目"):
        t.check_templates()


def test_TE10_time_and_weather_share_one_language(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("时间加天气由模板写，不调用模型")
    monkeypatch.setattr(common_summary, "_summarize", forbidden)
    weather = localized("ja-JP", condition_code=800, temperature=20)
    result = SimpleNamespace(route="time_weather", source="datetime_third_party_weather",
                             data={"time": TOKYO, "weather": weather}, summary_options={"requested_weather_fields": ["condition", "temperature"]})
    request = SimpleNamespace(processing_language="ja-JP", model_context=None, question="東京は今何時、天気は？")
    answer = asyncio.run(tw_summarizer.summarize(result, request)).answer
    assert answer == "東京は現在15時5分です。北京の明日午後：晴れ、気温20℃。"


def test_H11_rendering_config_can_select_a_subset(monkeypatch):
    monkeypatch.setattr(settings, "LANGUAGE_SUPPORTED", ["zh-CN", "en-US", "it-IT"])
    t.check_templates()


# ---------- 2026-10-25 用户确认的 6 项修改 ----------
from aegis_pa.qa.capabilities.timeweather.schema import TimeWeatherParams
from aegis_pa.qa.capabilities.timeweather.weather_render import weather_summary_data


@pytest.mark.parametrize("ref_type", ["request_timezone", "request_coordinates"])
def test_fix1_current_place_ignores_extra_display_name(ref_type):
    # 用户所在地多写的展示名（如“Aqui”）直接丢掉，不再让整次填参失败。
    key, extra = ("target_location", {"operation": "current_time", "requested_fields": ["time"]}) if ref_type == "request_timezone" else \
        ("location", {"weather_time": {"type": "current"}, "requested_weather_fields": ["temperature"]})
    params = TimeWeatherParams.model_validate({"intent": "time" if ref_type == "request_timezone" else "weather",
                                               key: {"type": ref_type, "display_name": "Aqui"}, **extra, "answer_language": "pt-BR"})
    assert getattr(params, key).model_dump() == {"type": ref_type}


@pytest.mark.parametrize("case,data,text,language,expected", [
    ("任何时候不许说没有预警", {"weather": {"precipitation_probability": .1}}, "广州明天无恶劣天气预警，航班基本不受影响。", "zh-CN", "alert_claim"),
    ("英文也拦", {"weather": {"precipitation_probability": .6}}, "There is no weather warning, enjoy your day.", "en-US", "alert_claim"),
    ("不下雨却建议带伞", {"weather": {"precipitation_probability": 0, "condition_code": 801}}, "可能会下小雨，建议带伞。", "zh-CN", "dry_rain_claim"),
    ("阿语：不下雨却建议带伞", {"weather": {"precipitation_probability": 0, "condition_code": 801}}, "قد تمطر قليلًا، خذ مظلة معك.", "ar-SA", "dry_rain_claim"),
    ("不下雨时说不用带伞是对的", {"weather": {"precipitation_probability": 0, "condition_code": 800}}, "天气晴朗，不用带伞。", "zh-CN", ""),
    ("会下雨时建议带伞是对的", {"weather": {"precipitation_probability": .7}}, "可能下雨，建议带伞。", "zh-CN", ""),
    ("没有任何降水信息时不判“不下雨”", {"weather": {"temperature": 20}}, "出门建议带把伞以防万一。", "zh-CN", ""),
])
def test_fix2_new_contradiction_checks(case, data, text, language, expected):
    assert tw_summarizer.check_analysis(text, data, language, budget=100) == expected


@pytest.mark.parametrize("language,expected", [
    ("zh-CN", "北京明天下午气温61至70°F。"), ("en-US", "Beijing tomorrow afternoon: temperature 61–70°F."),
    ("ar-SA", "بكين غدًا بعد الظهر: درجة الحرارة 61–70°F."),
])
def test_fix4_fahrenheit_only_when_asked(language, expected):
    data = localized(language, temperature_min=16, temperature_max=21)
    assert t.render_weather_facts(data, {"requested_weather_fields": ["temperature"], "temperature_unit": "fahrenheit"}, language) == expected
    # 不要求时仍是摄氏度。
    assert "°F" not in t.render_weather_facts(data, {"requested_weather_fields": ["temperature"]}, language)


def test_fix5_template_input_keeps_resolved_period_and_rain():
    projected = weather_summary_data({
        "requested_time": {"type": "weekday_period", "weekday": 6, "week_offset": 1, "period": "all_day"},
        "resolved_period": {"start": "2026-10-31T00:00:00+08:00", "end": "2026-10-31T23:59:59+08:00"},
        "weather": {"description": "overcast clouds", "condition_code": 804, "rain": 0.26}}, ["condition", "precipitation"])
    assert projected["resolved_period"]["start"].startswith("2026-10-31")
    assert projected["weather"]["rain"] == 0.26
    # 模板从同一份事实读雨量：阴天但有预报雨量，写“预报有降雨”。
    data = {**localized("zh-CN"), "weather": {"condition_code": 804, "rain": 0.26}}
    assert t.render_weather_facts(data, {"requested_weather_fields": ["condition", "precipitation"]}, "zh-CN") == "北京明天下午阴，预报有降雨。"


@pytest.mark.parametrize("now,expected", [
    (datetime(2026, 10, 25, 4, tzinfo=timezone.utc), ["2026-10-25"]),                 # 周日问：周六已过，只查周日
    (datetime(2026, 10, 26, 4, tzinfo=timezone.utc), ["2026-10-31", "2026-11-01"]),   # 周一问：查这周六、周日
])
def test_fix6_weekend_skips_past_day(monkeypatch, now, expected):
    seen = []
    async def provider(client, user_id, query, product, *args):
        raise time_weather.TimeWeatherError("UPSTREAM_ERROR")
    monkeypatch.setattr(time_weather, "_query_weather_provider", provider)
    data = asyncio.run(time_weather.get_weather(None, None, "Hangzhou,CN", {"type": "weekend", "week_offset": 0, "period": "all_day"},
                                                "weather", "UTC+08:00", "zh-CN", user_id="weekend-test", now=now,
                                                requested_fields=["condition"]))
    days = [item["requested_time"] for item in data["results"]]
    # 周日问时跳过了周六，结果里带上标记，答案会补“周六已经过去”的提示。
    assert data.get("weekend_past_skipped", False) is (len(expected) == 1)
    assert all(day["type"] == "weekday_period" for day in days)
    # 已过去的那天不出现，也不报“历史天气不支持”。
    assert len(days) == len(expected)
    assert all(item.get("error", {}).get("code") != "HISTORICAL_WEATHER_UNAVAILABLE" for item in data["results"])


# ---------- 第二轮后用户确认的 6 条 + 按语言拆文件 ----------
def test_round3_long_analysis_is_cut_to_first_sentence(monkeypatch):
    # 英文判断句两句共超过 120 字符：只留第一句完整的话，不整段丢掉。
    first = "Yes, it is a nice day for a picnic in the park."
    async def model(*args, **kwargs):
        return json.dumps({"analysis": first + " " + "Bring sunscreen and a light jacket for the evening breeze, " * 3})
    monkeypatch.setattr(common_summary, "_summarize", model)
    assert asyncio.run(tw_summarizer._analysis("Facts.", {}, {"weather": {}}, "en-US", _analysis_request(), "picnic?")) == first


def test_round3_other_language_budget_is_120_from_config():
    assert settings.TIMEWEATHER_ANALYSIS_CHARS_OTHER == 120


@pytest.mark.parametrize("question,text,expected", [
    ("未来三天哪天最适合在杭州爬山？", "三天中明天最适合爬山。", ""),          # 问题里有“三天”，可以复述
    ("未来三天哪天最适合在杭州爬山？", "明天气温二十五度左右，适合爬山。", "number_words"),  # 问题里没有的数照样不许写
    ("Which of the next 3 days is best?", "Of the 3 days, tomorrow is best.", ""),
])
def test_round3_numbers_from_question_are_allowed(question, text, expected):
    language = "en-US" if question.isascii() else "zh-CN"
    assert tw_summarizer.check_analysis(text, {"weather": {}}, language, budget=100, question=question) == expected


@pytest.mark.parametrize("question,expected", [
    ("Should I bring an umbrella in Seattle tomorrow?", True), ("哈尔滨今天会下雪吗？", True), ("旧金山现在有雾吗？", True),
    ("重庆今晚会闷热吗？请给出温度和湿度。", True), ("¿Necesito paraguas mañana?", True), ("明日は傘が必要？", True),
    ("北京明天天气怎么样？", False), ("What's the weather in London tomorrow?", False),
])
def test_round3_advice_and_yes_no_questions_trigger_analysis(question, expected):
    assert tw_summarizer.wants_analysis(question) is expected


def test_round3_fallback_writes_analysis_when_params_forgot(monkeypatch):
    calls = []
    async def model(*args, scene=None, **kwargs):
        calls.append(scene)
        return '{"analysis": "可能下雨，建议带伞。"}'
    monkeypatch.setattr(common_summary, "_summarize", model)
    result = SimpleNamespace(route="weather", source="third_party_weather", data=DATA, summary_options=FIELDS)
    request = SimpleNamespace(processing_language="zh-CN", model_context=None, question="明天下午要不要带伞？")
    assert asyncio.run(tw_summarizer.summarize(result, request)).answer.endswith("可能下雨，建议带伞。")
    assert calls == ["timeweather.analysis"]


@pytest.mark.parametrize("data,text,language,expected", [
    ({"weather": {"condition_code": 501}}, "Sunday has heavy rain, so stay home.", "en-US", "heavy_claim"),   # 中雨说成大雨
    ({"weather": {"condition_code": 501}}, "周日有暴雨，不建议出门。", "zh-CN", "heavy_claim"),
    ({"weather": {"condition_code": 502}}, "周日有大雨，不建议出门。", "zh-CN", ""),                       # 数据本来就是大雨
])
def test_round3_heavy_claim(data, text, language, expected):
    assert tw_summarizer.check_analysis(text, data, language, budget=100) == expected


@pytest.mark.parametrize("language,text", [("zh-CN", "暂不支持查询雷暴预警，预警以官方发布为准。"), ("en-US", "Check official warnings before you go.")])
def test_round3_alert_not_repeated_when_notice_present(language, text):
    data = {"weather": {"precipitation_probability": .6}}
    assert tw_summarizer.check_analysis(text, data, language, budget=200, alerts_noticed=True) == "alert_repeated"
    assert tw_summarizer.check_analysis(text, data, language, budget=200, alerts_noticed=False) != "alert_repeated"


def test_round3_each_language_has_its_own_file():
    import importlib
    for language in t.LANGUAGES:
        module = importlib.import_module("aegis_pa.qa.capabilities.timeweather.languages." + language.replace("-", "_"))
        assert t.FIELD_TEXT[language] is module.FIELD_TEXT and t.ADVICE_CUES[language] is module.ADVICE_CUES


def test_round3_language_file_missing_table_blocks_startup(monkeypatch):
    table = dict(t.HEAVY_CLAIM)
    table["ko-KR"] = None   # 相当于 ko_KR.py 里漏写了 HEAVY_CLAIM
    monkeypatch.setattr(t, "HEAVY_CLAIM", table)
    with pytest.raises(ValueError, match="缺少条目：HEAVY_CLAIM/ko-KR"):
        t.check_templates()


# 第三轮真实测试里被误删的原句：不下雨时说“不太会下雨、不用带伞”是对的，不能丢。
@pytest.mark.parametrize("language,text", [
    ("zh-CN", "不太会下雨，不用带伞。"), ("zh-CN", "不太会下雨，不需要特意带伞。"),
    ("ja-JP", "はい、雨が降る可能性は低いです。"), ("ko-KR", "비가 올 가능성이 낮으니 우산은 필요 없을 것 같습니다."),
    ("ru-RU", "Нет, дождь маловероятен, можно выходить без зонта."),
])
def test_round4_hedged_no_rain_is_not_a_rain_claim(language, text):
    dry = {"weather": {"precipitation_probability": .05, "condition_code": 801}}
    assert tw_summarizer.check_analysis(text, dry, language, budget=200) == ""


def test_round4_umbrella_advice_on_dry_day_still_dropped():
    dry = {"weather": {"precipitation_probability": 0, "condition_code": 803}}
    text = "نعم، الطقس مناسب للتنزه مع غيوم خفيفة، لكن احمل مظلة خشية هطول أمطار نادرة."
    assert tw_summarizer.check_analysis(text, dry, "ar-SA", budget=200) == "dry_rain_claim"


# 第四轮真实测试里被误删的原句。
def test_round5_russian_no_umbrella_is_not_a_claim():
    dry = {"weather": {"precipitation_probability": .05, "condition_code": 801}}
    assert tw_summarizer.check_analysis("Нет, дождь маловероятен, можно не брать зонт.", dry, "ru-RU", budget=200) == ""


def test_round5_multi_day_sentence_about_one_dry_day_is_kept():
    # 三天里今天、后天下雨，明天晴：说“明天晴天无雨”不算和事实矛盾。
    days = {"results": [{"weather": {"condition_code": 500}}, {"weather": {"condition_code": 800, "precipitation_probability": .1}},
                        {"weather": {"condition_code": 500}}]}
    assert tw_summarizer.check_analysis("明天晴天无雨，最适合爬山。", days, "zh-CN", budget=100) == ""
    # 每天都下雨时，说“无雨”仍然要丢。
    rainy = {"results": [{"weather": {"condition_code": 500}}, {"weather": {"condition_code": 501}}]}
    assert tw_summarizer.check_analysis("这两天无雨，放心出门。", rainy, "zh-CN", budget=100, question="这两天") == "rain_conflict"


def test_round5_short_french_sentence_is_french():
    data = {"weather": {"condition_code": 500, "precipitation_probability": .8}}
    assert tw_summarizer.check_analysis("Non, la pluie rendra la sortie difficile et humide.", data, "fr-FR", budget=200) == ""
    # 明显是英文的句子仍判语言不对。
    assert tw_summarizer.check_analysis("The rain will make it wet and you should stay inside with your friends.", data, "fr-FR", budget=200) == "language"


# ---------- 第五轮后确认的 3 条 ----------
@pytest.mark.parametrize("language,text", [
    ("pt-BR", "Não há previsão de chuva, então não é necessário levar guarda-chuva."),
    ("ru-RU", "Нет, завтра днём в Шанхае дождь маловероятен, поэтому зонт вам не понадобится."),
    ("en-US", "Rain is unlikely, so you won't need an umbrella."),
    ("ja-JP", "はい、雨が降る可能性は低いです。"),
])
def test_round6_negated_rain_talk_is_kept_on_dry_day(language, text):
    # 第五轮被误删的原句：句中带否定或“可能性低”的小词，就当它在说“不用带伞”。
    dry = {"weather": {"precipitation_probability": .05, "condition_code": 801}}
    assert tw_summarizer.check_analysis(text, dry, language, budget=200) == ""


@pytest.mark.parametrize("language,text", [
    ("zh-CN", "可能会下小雨，建议带伞。"), ("en-US", "Bring an umbrella, showers may come."),
    ("ar-SA", "الطقس مناسب، لكن احمل مظلة معك."),
])
def test_round6_umbrella_advice_on_dry_day_without_negation_is_dropped(language, text):
    dry = {"weather": {"precipitation_probability": 0, "condition_code": 800}}
    assert tw_summarizer.check_analysis(text, dry, language, budget=200) == "dry_rain_claim"


PAST = {"zh-CN": "2026年10月1日已经过去24天，那天是周四。", "en-US": "2026-10-01 was 24 days ago; it was a Thursday.",
        "ja-JP": "2026年10月1日は24日前です。その日は木曜日でした。"}


@pytest.mark.parametrize("language", t.LANGUAGES)
def test_round6_past_date_difference_says_already_passed(language):
    data = {"operation": "date_difference", "target_name": "current location", "dates": ["2026-10-25", "2026-10-01"],
            "difference_days": -24, "requested_fields": ["difference_days", "weekday"],
            "date_expressions": [{"type": "current"}, {"type": "local_date", "date": "2026-10-01", "period": "all_day"}]}
    answer = t.render_time(data, language)
    assert "24" in answer and t.TIME_WORDS[language][0].split()[3] in answer
    if language in PAST:
        assert answer == PAST[language]
    # 将来的日期仍用原来的“相差N天”写法。
    future = {**data, "dates": ["2026-10-25", "2026-12-31"], "difference_days": 67,
              "date_expressions": [{"type": "current"}, {"type": "local_date", "date": "2026-12-31", "period": "all_day"}]}
    assert "67" in t.render_time(future, language)
    if language == "zh-CN":
        assert t.render_time(future, language) == "从2026年10月25日到2026年12月31日相差67天，2026年12月31日是周四。"


# ---------- 第六轮后确认的 5 条 ----------
def test_round7_light_rain_amount_on_clear_day_shows_likelihood():
    # 晴天只有零星雨量：写“降雨可能性较低”，不写“晴，预报有降雨”。
    data = {**localized("zh-CN"), "weather": {"condition_code": 800, "precipitation_probability": .2, "rain": 0.54}}
    assert t.render_weather_facts(data, {"requested_weather_fields": ["condition", "precipitation"]}, "zh-CN") == "北京明天下午晴，降雨可能性较低。"


@pytest.mark.parametrize("language,text", [("zh-CN", "阵风较大，大风和雷雨对出行影响有限。"), ("en-US", "UV levels are moderate, wear sunscreen."),
                                           ("ja-JP", "花粉は少なめです。")])
def test_round7_analysis_cannot_talk_about_unsupported_items(language, text):
    assert tw_summarizer.check_analysis(text, {"weather": {"temperature": 25}}, language, budget=200) == "unsupported_mention"


@pytest.mark.parametrize("language,expected", [
    ("zh-CN", "再过3小时是下午3点5分。"), ("en-US", "In 3 hours, it will be 15:05."), ("ja-JP", "3時間後は15時5分です。"),
])
def test_round7_hours_later_in_every_language(language, expected):
    data = {"operation": "convert_time", "target_name": "", "date": "2026-12-26", "time": "15:05", "requested_fields": ["time"],
            "source_time": {"type": "hour_offset", "offset": 3}}
    assert t.render_time(data, language) == expected
    for other in t.LANGUAGES:
        assert "3" in t.render_time(data, other) and t.TIME_TEXT[other]["later"]


@pytest.mark.parametrize("language,expected", [
    ("zh-CN", "北京明天下午气温34至35℃，体感温度39至41℃，体感比气温高5至6℃。"),
    ("en-US", "Beijing tomorrow afternoon: temperature 34–35°C, feels like 39–41°C, feels 5–6°C warmer than the air temperature."),
])
def test_round7_program_computes_feels_like_difference(language, expected):
    data = localized(language, temperature_min=34, temperature_max=35, feels_like_min=39, feels_like_max=41)
    assert t.render_weather_facts(data, {"requested_weather_fields": ["temperature", "feels_like"]}, language) == expected


# ---------- 第七轮后确认的 2 条 ----------
def test_round8_dropped_analysis_is_rewritten_once_with_reason(monkeypatch):
    # 第一次提到紫外线被拦下：把原句和原因交给模型重写一次，重写合格就用重写的。
    seen = []
    async def model(question, data, *args, **kwargs):
        seen.append(data.get("feedback"))
        return json.dumps({"analysis": "气温适宜，但云量多紫外线可能较强。" if len(seen) == 1 else "气温适宜，注意给孩子添件外套。"})
    monkeypatch.setattr(common_summary, "_summarize", model)
    text = asyncio.run(tw_summarizer._analysis("成都明天下午阴。", {}, {"weather": {"temperature": 20}}, "zh-CN", _analysis_request(), "要注意什么？"))
    assert text == "气温适宜，注意给孩子添件外套。"
    assert seen[0] is None and seen[1]["problem"].startswith("不要提雷雨") and "紫外线" in seen[1]["previous"]


def test_round8_rewrite_still_bad_is_dropped(monkeypatch):
    calls = []
    async def model(*args, **kwargs):
        calls.append(1)
        return json.dumps({"analysis": "El día está despejado, lo cual es ideal, pero la temperatura es moderada y no excesivamente cálida, así que podrás disfrutar sin problemas si no te molesta el frescor"})
    monkeypatch.setattr(common_summary, "_summarize", model)
    assert asyncio.run(tw_summarizer._analysis("Facts.", {}, {"weather": {}}, "es-US", _analysis_request(), "¿playa?")) == ""
    assert len(calls) == 2   # 只重写一次


def test_round8_empty_analysis_is_not_rewritten(monkeypatch):
    calls = []
    async def model(*args, **kwargs):
        calls.append(1)
        return '{"analysis": ""}'
    monkeypatch.setattr(common_summary, "_summarize", model)
    assert asyncio.run(tw_summarizer._analysis("Facts.", {}, {"weather": {}}, "en-US", _analysis_request(), "q")) == ""
    assert calls == [1]   # 模型认为数据不足，不重写


@pytest.mark.parametrize("language", ["zh-CN", "en-US"])
def test_round8_weekend_with_past_saturday_says_so(monkeypatch, language):
    async def forbidden(*args, **kwargs):
        pytest.fail("没问建议时不调用模型")
    monkeypatch.setattr(common_summary, "_summarize", forbidden)
    sunday = {**localized(language, condition_code=501), "requested_time": {"type": "weekday_period", "weekday": 7, "week_offset": 0, "period": "all_day"}}
    weekend = {"results": [sunday], "requested_time": {"type": "weekend", "week_offset": 0, "period": "all_day"}, "weekend_past_skipped": True}
    result = SimpleNamespace(route="weather", source="third_party_weather", data=weekend, summary_options={"requested_weather_fields": ["condition"]})
    request = SimpleNamespace(processing_language=language, model_context=None, question="这周末天气怎么样")
    answer = asyncio.run(tw_summarizer.summarize(result, request)).answer
    assert answer.endswith(t.NOTICE[language]["WEEKEND_PAST"])
    # 多城市（青岛、大连）各自跳过周六时，提示只说一次。
    grouped = SimpleNamespace(route="weather", source="third_party_weather", data={"results": [weekend, weekend]},
                              summary_options={"requested_weather_fields": ["condition"]})
    assert asyncio.run(tw_summarizer.summarize(grouped, request)).answer.count(t.NOTICE[language]["WEEKEND_PAST"]) == 1


@pytest.mark.parametrize("translated,expected", [
    ("Sono le 15:05 a Tokyo.", "Sono le 15:05 a Tokyo."),
    ("Sono le 15:06 a Tokyo.", None),
    ("Sono le 15:05 a Tokyo, UTC+9.", None),
])
def test_new_locale_preserves_every_numeric_fact(monkeypatch, translated, expected):
    async def translate(text, target, *, context, protected, source_language):
        assert source_language == "en"
        assert target == "it-IT"
        assert list(protected.values()) == ["15:05"]
        assert all(token in text for token in protected)
        return translated

    monkeypatch.setattr(tw_summarizer, "translate", translate)
    result = SimpleNamespace(
        route="time", source="datetime", data=TIME,
        summary_options={"clock_format": "24h"},
    )
    request = SimpleNamespace(processing_language="it-IT", model_context=None, question="Che ore sono a Tokyo?")
    summary = asyncio.run(tw_summarizer.summarize(result, request))
    assert summary.answer == expected
    assert summary.answer_language == "it-IT"
