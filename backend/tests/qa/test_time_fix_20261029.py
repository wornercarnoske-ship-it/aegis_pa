# 2026-10-29 时间能力修复：节日、几个月后、今年第几天、倒计时、12小时制、现在换算、星期名、地点来源检查、时间判断句。
# 对应 2026-10-28 多语种多轮回归里时间类的失败题（220、222、223、225、229、230、205、243 等）。
from datetime import date, datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from aegis_pa.qa.capabilities.timeweather import templates
from aegis_pa.qa.capabilities.timeweather.schema import TimeWeatherParams
from aegis_pa.qa.capabilities.timeweather.summarizer import check_time_analysis
from aegis_pa.qa.capabilities.timeweather.time_weather import _expression_date, _time_until, holiday_date
from aegis_pa.qa.capabilities.timeweather.validation import check

SHANGHAI = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 10, 28, 15, 33, tzinfo=timezone.utc)  # 北京时间 2026-10-28 23:33，周三


@pytest.mark.parametrize("name,year,expected", [
    ("spring_festival", 2027, date(2027, 2, 6)),       # 模型曾猜成 2月12/16/17日
    ("chinese_new_years_eve", 2027, date(2027, 2, 5)),
    ("mid_autumn_festival", 2026, date(2026, 9, 25)),
    ("qingming", 2026, date(2026, 4, 5)),
    ("qingming", 2028, date(2028, 4, 4)),
    ("thanksgiving_us", 2026, date(2026, 11, 26)),
    ("mothers_day", 2026, date(2026, 5, 10)),
    ("christmas", 2026, date(2026, 12, 25)),
])
def test_节日日期由程序计算(name, year, expected):
    assert holiday_date(name, year) == expected


def test_没说年份的节日取下一次():
    # 10月28日问“离元旦还有几天”：元旦是 2027-01-01，不是 12 月 31 日
    assert _expression_date({"type": "holiday", "name": "new_year", "year": None}, NOW, SHANGHAI)[0] == date(2027, 1, 1)


def test_下个月同一天_月底取最后一天并说明():
    assert _expression_date({"type": "month_offset", "month_offset": 1}, NOW, SHANGHAI) == (date(2026, 11, 28), {})
    jan31 = datetime(2027, 1, 31, 4, tzinfo=timezone.utc)
    assert _expression_date({"type": "month_offset", "month_offset": 1}, jan31, SHANGHAI) == (
        date(2027, 2, 28), {"month_end_from_day": 31})


def test_距离午夜还有多久_今天时刻已过就按下一次():
    assert _time_until({"type": "day_time", "day_offset": 1, "time": "00:00"}, NOW, SHANGHAI, "x")["duration_minutes"] == 27
    rolled = _time_until({"type": "day_time", "day_offset": 0, "time": "15:00"}, NOW, SHANGHAI, "x")
    assert rolled["rolled"] and rolled["date"] == "2026-10-29" and rolled["duration_minutes"] == 15 * 60 + 27


def test_现在换算目标地时间_自动改成查当前时间():
    params = TimeWeatherParams.model_validate({
        "intent": "time", "operation": "convert_time", "source_location": {"type": "request_timezone"},
        "target_location": {"type": "named", "location": "Beijing,CN", "display_name": "北京"},
        "source_time": {"type": "current"}, "requested_fields": ["time"], "answer_language": "en-US"})
    assert params.operation == "current_time" and params.source_time is None and params.source_location is None


def test_星期填英文名由程序换算():
    params = TimeWeatherParams.model_validate({
        "intent": "time", "operation": "convert_time",
        "source_location": {"type": "named", "location": "New York City,US", "display_name": "纽约"},
        "target_location": {"type": "named", "location": "Beijing,CN", "display_name": "北京"},
        "source_time": {"type": "weekday_time", "weekday": "Wednesday", "week_offset": 0, "time": "16:00"},
        "requested_fields": ["time"], "answer_language": "zh-CN"})
    assert params.source_time.weekday == 3


def _request(question, history=None):
    return SimpleNamespace(question=question, history=history or [], processing_language="ja-JP", context_dependency=None, rid="time")


def _convert(source, target):
    return TimeWeatherParams.model_validate({
        "intent": "time", "operation": "convert_time", "source_location": source, "target_location": target,
        "source_time": {"type": "day_time", "day_offset": 0, "time": "20:00"},
        "requested_fields": ["time"], "answer_language": "ja-JP"})


def test_原话没有的地点第一次判不合格_第二次放行():
    question = "北京時間の午後8時の会議なら、サンフランシスコの同僚は何時に接続すればいい？"
    tokyo = _convert({"type": "named", "location": "Tokyo,JP", "display_name": "東京"},
                     {"type": "named", "location": "San Francisco,US", "display_name": "サンフランシスコ"})
    assert check(tokyo, _request(question)) == ["location_evidence_conflict"]
    assert check(tokyo, _request(question), semantic_confirmed=True) == []  # 第二次填参（重填）照常放行
    beijing = _convert({"type": "named", "location": "Beijing,CN", "display_name": "北京"},
                       {"type": "named", "location": "San Francisco,US", "display_name": "サンフランシスコ"})
    assert check(beijing, _request(question)) == []


def test_没写UTC就不能用固定时差():
    params = _convert({"type": "named", "location": "New York City,US", "display_name": "ニューヨーク"},
                      {"type": "fixed_offset", "offset": "UTC+09:00"})
    history = [{"question": "ニューヨーク時間の水曜午後4時の会議です。", "answer": "わかりました。"}]
    assert check(params, _request("北京時間にすると何時？", history)) == ["fixed_offset_evidence_conflict"]
    assert check(params, _request("UTC+9にすると何時？", history)) == []


@pytest.mark.parametrize("language,expected", [
    ("en-US", "11:32 AM"), ("ja-JP", "午前11時32分"), ("ko-KR", "오전 11시 32분"), ("zh-CN", "上午11点32分"),
])
def test_用户要求12小时制(language, expected):
    data = {"operation": "current_time", "target_name": "current location", "time": "11:32",
            "date": "2026-10-28", "requested_fields": ["time"]}
    assert expected in templates.render_time(data, language, "12h")
    if language != "zh-CN":
        assert expected not in templates.render_time(data, language)


def test_今年第几天和还剩几天():
    data = {"operation": "calendar_dates", "target_name": "current location", "dates": ["2026-10-28"],
            "date_expressions": [{"type": "current"}], "requested_fields": ["day_of_year", "days_left_in_year"],
            "day_of_year": 301, "days_left_in_year": 64}
    answer = templates.render_time(data, "en-US")
    assert "day 301 of 2026" in answer and "64 days" in answer


def test_时间判断句只能用事实句和问题里的数字():
    facts = "现在是晚上11点32分。"
    question = "现在几点了？我9点上班，是不是要迟到了？"
    assert check_time_analysis("不会迟到，离明早9点上班还早。", facts, "zh-CN", 40, question) == ""
    assert check_time_analysis("不会迟到，还有9小时28分钟。", facts, "zh-CN", 40, question) == "time_digits"


# ---------- 2026-10-29 纯文本出口：眼镜只显示纯文本，所有答案去掉 Markdown 符号 ----------
from aegis_pa.qa.capabilities.common.answer_text import strip_markdown


def test_去掉Markdown符号_保留编号和换行():
    text = "## 新闻\n**今天**的三条：\n1. 谷歌发布 [Genie 4](https://x.com)\n2. *SK 海力士*创纪录\n- 项目\n> 引用\n| a | b |\n|---|---|"
    assert strip_markdown(text) == "新闻\n今天的三条：\n1. 谷歌发布 Genie 4\n2. SK 海力士创纪录\n项目\n引用\na b"


def test_乘号和英文里的星号不当成斜体():
    assert strip_markdown("2 * 3 * 4 = 24，a*b*c") == "2 * 3 * 4 = 24，a*b*c"



# 194：只说星期几（week_offset=0）问天气，本周这天已过就查下一个这天，没过就查本周这天
@pytest.mark.parametrize("weekday,week_offset,expected", [
    (1, 0, 1),  # 周四问“周一”：本周一已过 → 下周一
    (4, 0, 0),  # 今天就是周四 → 今天
    (7, 0, 0),  # 本周日还没到 → 本周日，不是下周日
    (7, 1, 1),  # 明确说“下周日” → 不动
])
def test_天气只说星期几_已过的那天顺延到下周(weekday, week_offset, expected):
    from aegis_pa.qa.capabilities.timeweather.executor import roll_past_weekday
    time = {"type": "weekday_period", "weekday": weekday, "week_offset": week_offset, "period": "all_day"}
    assert roll_past_weekday(time, today=4)["week_offset"] == expected
