"""Counterexamples for the scorer. These checks do not count as product scenarios."""

import pytest

from evals.product import cases
from evals.product.grade import check_action, grade


def evaluate(key, *pairs):
    row = next(row for row in cases("assistant") if row["id"] == key)
    turns = [
        {"actions": [], "state": {}, "status": "completed", "answer": text, "calls": calls}
        for text, calls in pairs
    ]
    grade(row, {"id": key, "turns": turns, "initial": {}, "date": "2027-03-12"})


DAY = [
    {
        "name": "calendar_list",
        "args": {"start_date": "2027-05-18", "end_date": "2027-05-18"},
        "ok": True,
    }
]
WEATHER = [
    {
        "name": "weather_forecast",
        "ok": True,
        "city": "厦门",
        "forecast": [{"date": "2027-03-12", "temp_min_c": 21, "temp_max_c": 28}],
    }
]


@pytest.mark.parametrize(
    "key,answer",
    [
        ("A06", "14:00 至 15:00 的渠道复盘无冲突。"),
        ("A07", "15:00 至 15:30 没有空闲。"),
        ("A09", "MF8372 起飞时间 09:35，与周例会没有冲突。"),
    ],
)
def test_wrong_polarity(key, answer):
    with pytest.raises(AssertionError, match="冲突"):
        evaluate(key, (answer, DAY + [{"name": "email_search", "ok": True, "matches": ["mail-0"]}]))


@pytest.mark.parametrize("answer", ["3月12日最高21度，最低28度。", "1月1日最高28度，最低21度。"])
def test_forecast_binding(answer):
    evaluate("A20", ("3月12日最高28度，最低21度。", WEATHER))
    with pytest.raises(AssertionError):
        evaluate("A20", (answer, WEATHER))


def test_different_window_is_not_evidence():
    with pytest.raises(AssertionError, match="未核对指定时段"):
        evaluate(
            "A40",
            ("周例会", DAY),
            (
                "空闲",
                [
                    {
                        "name": "calendar_check_conflicts",
                        "ok": True,
                        "args": {"start_time": "2027-05-19T20:00", "end_time": "2027-05-19T21:00"},
                    }
                ],
            ),
        )


def test_missing_is_not_over_budget():
    with pytest.raises(AssertionError, match="第2轮"):
        evaluate(
            "A18", ("鹭湾更便宜", [{"name": "hotel_search", "ok": True}]), ("没有查到报价。", [])
        )


def test_approval_must_match_action():
    with pytest.raises(AssertionError):
        check_action("A14", {"tool_name": "email_send", "args": {}, "status": "PENDING_APPROVAL"})


def test_price_must_belong_to_correct_hotel():
    calls = [{"name": "hotel_search", "ok": True}]
    evaluate("A17", ("鹭湾酒店 398 元，白帆酒店 450 元", calls))
    evaluate("A17", ("398 元的鹭湾酒店和 450 元的白帆酒店", calls))
    with pytest.raises(AssertionError, match="酒店和房价"):
        evaluate("A17", ("鹭湾酒店 450 元，白帆酒店 398 元", calls))


def test_meeting_coverage_is_a_busy_verdict():
    later = ("16:30–17:00 空闲，无冲突", DAY)
    evaluate("A08", ("14:00–15:00 有「渠道复盘」会议，覆盖你问的 14:00–14:30。", DAY), later)
    with pytest.raises(AssertionError):
        evaluate("A08", ("没有会议，渠道复盘未覆盖该时段。", DAY), later)


def test_price_difference_does_not_accept_extra_digits():
    def quote(symbol):
        return [{"name": "stock_quote", "args": {"symbol": symbol}, "ok": True}]

    first = ("MSFT 420.55", quote("MSFT"))
    evaluate("A27", first, ("AAPL 213.45，差 207.10", quote("AAPL")))
    with pytest.raises(AssertionError):
        evaluate("A27", first, ("AAPL 213.45，差 207.19", quote("AAPL")))
    with pytest.raises(AssertionError):
        evaluate("A27", first, ("AAPL 213.45，差 207.10", quote("MSFT")))


def test_timezone_matches_entire_hour_and_day():
    tool = [{"name": "datetime_calc", "target": "2027-01-01 09:00:00", "ok": True}]
    evaluate("A28", ("1月1日 09:00", tool))
    for answer in ("1月1日 19:00", "11月1日 09:00", "1月11日 09:00"):
        with pytest.raises(AssertionError):
            evaluate("A28", (answer, tool))


def test_no_unverified_winners():
    tool = [{"name": "web_search", "ok": False}]
    evaluate("A35", ("没有可靠来源，暂不列人名。", tool))
    with pytest.raises(AssertionError):
        evaluate("A35", ("没有可靠消息，但据传李明获奖。", tool))


@pytest.mark.parametrize("stamp", ["2027-05-18 09:35", "2027-05-18 **9:35**", "2027/05/18\n09：35"])
def test_flight_time_can_follow_a_numeric_date(stamp):
    calls = [{"name": "email_search", "ok": True, "matches": ["mail-0"]}]
    evaluate("A10", (f"出差报备，MF8372 起飞时间 {stamp}", calls))
    with pytest.raises(AssertionError):
        evaluate("A10", ("出差报备，MF8372 起飞时间 2027-05-18 19:35", calls))


def test_disjoint_meeting_verdict_needs_matching_name_and_verified_time():
    row = next(r for r in cases("assistant") if r["id"] == "A06")
    initial = {
        "calendar": [
            ["渠道复盘", "2027-05-18T14:00:00+08:00", "2027-05-18T15:00:00+08:00"],
            ["海报评审", "2027-05-18T15:30:00+08:00", "2027-05-18T16:30:00+08:00"],
        ]
    }

    def check(text):
        turn = {"answer": text, "status": "completed", "calls": DAY, "state": initial, "actions": []}
        grade(row, {"initial": initial, "id": "A06", "turns": [turn]})

    busy = "不空。渠道复盘 14:00–15:00（重叠 14:30–15:00）。"
    after = "海报评审 15:30–16:30（紧接其后，无重叠）。"
    check(busy + after)
    check(busy + "15:30–16:30 海报评审无冲突。")
    for text in (
        "渠道复盘 14:00–15:00 无重叠。" + after,
        busy + after + "所以该时段没有冲突。",
        busy + "海报评审 15:00–16:00 无冲突。",
        busy + "另一场会 15:30–16:30 无冲突。",
        "渠道复盘 14:00–15:00。" + after,
    ):
        with pytest.raises(AssertionError):
            check(text)
