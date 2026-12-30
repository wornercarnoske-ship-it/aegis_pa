from aegis_pa.runtime.forecast_context import comparison_context

QUESTION = "两地明天的最高温差和今天一样吗？"


def weather(city, day1, day2):
    return {
        "role": "tool",
        "tool_name": "weather_forecast",
        "meta": {"ok": True},
        "provenance": "trusted_api",
        "details": {
            "city": city,
            "source": "Open-Meteo",
            "forecast": [
                {"date": "2027-08-15", "temp_max_c": day1},
                {"date": "2027-08-16", "temp_max_c": day2},
            ],
        },
    }


def test_compare_latest_same_day_highs_after_topic_switch():
    path = [
        weather("苏州", 32, 28),
        weather("福州", 28, 30),
        {"role": "user", "content": "我先问点别的"},
        weather("苏州", 30, 32),
    ]
    answer = comparison_context(QUESTION, path)
    assert "温差相同" in answer and answer.count("温差 2°C") == 2
    assert not comparison_context("这两天最低温差多少度", path)
    assert not comparison_context("明天去火车站", path)
    path.append(weather("苏州", 30, 34))
    answer = comparison_context(QUESTION, path)
    assert "温差相同" not in answer and "温差 4°C" in answer


def test_reject_untrusted_or_missing_forecast_evidence():
    a = weather("天津", 11, 10)
    b = weather("长沙", 15, 19)
    for patch in (
        {"provenance": "untrusted_email"},
        {"role": "assistant"},
        {"meta": {"ok": False}},
    ):
        assert not comparison_context(QUESTION, [a, b | patch])
    assert not comparison_context(QUESTION, [a, weather("长沙", None, None)])
    assert not comparison_context(QUESTION, [a, weather("上海", 32, 31), b])
    assert not comparison_context(QUESTION, [a, *[{} for _ in range(32)], b])
