"""Regression tests for the rubric, runner accounting and release gate. No model traffic."""

import json
from collections import Counter

import pytest

from evals.long_dialog import ROOT
from evals.long_dialog.__main__ import parse_verdict, problems, verdict_schema
from evals.long_dialog.journey_evidence import BY_TURN, evidence_errors
from evals.long_dialog.report import (
    audit_record,
    catalog,
    natural,
    render_scenarios,
    summarize,
)


def test_frozen_catalog():
    rows = catalog()
    assert Counter(natural(q) for _, q in rows.values()) == {
        5: 20,
        6: 40,
        7: 18,
        8: 8,
        9: 4,
        10: 5,
        11: 3,
        12: 2,
    }
    assert sum(len(q["turns"]) for _, q in rows.values()) == 711
    assert set(BY_TURN) == {k for k in rows if k.startswith("J")}
    assert (ROOT / "scenarios.md").read_text() == render_scenarios(rows)


@pytest.mark.parametrize(
    "bad", [None, [""], [], ["", "OK"], ["OK", 1], "OK", ["OK"] * 3]
)
def test_malformed_review(bad):
    with pytest.raises(ValueError):
        parse_verdict(json.dumps({"results": bad}), 2)


def test_hard_failure_survives_judge():
    schema = verdict_schema(2)["properties"]["results"]
    assert schema["minItems"] == schema["maxItems"] == 2
    grades = parse_verdict('{"results":["OK", "漏掉目标"]}', 2)
    assert problems([{"issues": ["改错任务"]}, {}], grades) == {
        "1": ["改错任务"],
        "2": ["漏掉目标"],
    }


def step(*tools, answer="示例"):
    return {
        "tools": list(tools),
        "evidence": [{"工具": name, "成功": True} for name in tools],
        "status": "completed",
        "answer": answer,
        "product_calls": 1,
    }


def test_evidence_checked_in_order():
    assert "1" in evidence_errors("J01", [step(), step("email_read")])
    assert not evidence_errors("J01", [step("email_read"), step()])
    wrong = step("email_read")
    wrong["evidence"][0]["成功"] = False
    assert "1" in evidence_errors("J01", [wrong])
    assert "1" in evidence_errors("J24", [step()])
    assert "1" in evidence_errors(
        "J03", [step("email_search", answer="旧地点为白兰厅")]
    )
    assert "1" in evidence_errors("J02", [step("email_read", answer="到上海站")])
    assert "5" in evidence_errors(
        "J01", [step("email_read", "calendar_list")] * 4 + [step(answer="一\n二")]
    )


def record(row, group):
    count = len(row["turns"])
    meter = {
        "http_ok": count,
        "product_calls": count,
        "supplement_calls": 0,
        "tiers": {"main": count},
    }
    return {
        "id": row["id"],
        "group": group,
        "main_only": True,
        "started": "2026-01-01T10:00:00+08:00",
        "passed": True,
        "seconds": 42,
        "product": meter,
        "review": dict(
            meter, product_calls=0, supplement_calls=1, http_ok=1, tiers={"main": 1}
        ),
        "turns": [step() for _ in row["turns"]],
        "grades": ["OK"] * len(row["turns"]),
    }


def test_verification_requires_both_receipts_and_all_grades():
    group, row = catalog()["W01"]
    r = record(row, group)
    assert audit_record(r, group, row)["passed"]
    for broken in (
        {"grades": []},
        {"replay": True},
        {"review": {}},
        {"product": dict(r["product"], http_ok=0)},
    ):
        with pytest.raises(ValueError):
            audit_record(dict(r, **broken), group, row)
    r["turns"][3]["issues"] = ["未续跑"]
    assert audit_record(r, group, row)["failed_steps"] == [4]
    assert not audit_record(r, group, row)["passed"]


def test_interrupted_last_attempt_cannot_be_hidden_by_an_old_pass(tmp_path):
    for name in ("earlier", "later"):
        (tmp_path / name).mkdir()
    for key, (group, row) in catalog().items():
        r = record(row, group)
        (tmp_path / "earlier" / f"{key}.json").write_text(json.dumps(r))
        if key == "W01":
            r.update(passed=False, started="2026-01-02T10:00:00+08:00")
            del r["seconds"]
            (tmp_path / "later" / f"{key}.json").write_text(json.dumps(r))
    current, previous = summarize([tmp_path / "later", tmp_path / "earlier"])
    assert len(current) == 100
    assert len(previous) == 1 and previous[0]["passed"]
    last = next(v for v in current if v["id"] == "W01")
    assert not last["passed"] and last["exception"] == "IncompleteAttempt"


def test_calendar_consistency_and_day_boundary():
    times = [
        step("calendar_list"),
        step("email_search"),
        step(answer="重叠10分钟，还剩20分钟"),
    ]
    assert "3" in evidence_errors("J26", times)
    times[-1] = step(answer="已过去10分钟，重叠20分钟，还剩20分钟")
    assert not evidence_errors("J26", times)
    for word in ("除夕前一天", "除夕的前一天"):
        assert "2" in evidence_errors("J21", [step("datetime_calc"), step(answer=word)])
    assert not evidence_errors("J21", [step("datetime_calc"), step(answer="除夕")])


def test_trip_year_stays_local_to_one_case():
    from contextvars import copy_context
    from datetime import datetime

    from aegis_pa.connectors import weather_time, web_research
    from aegis_pa.runtime import context_projector

    from evals.long_dialog.journeys import ZONE, feeds, travel_date

    original = context_projector.datetime
    with feeds():
        sibling = copy_context()
        with travel_date("J30"):
            for module in (context_projector, weather_time, web_research):
                assert module.datetime.now(ZONE).year == 2027
                assert (
                    sibling.run(module.datetime.now, ZONE).date()
                    == datetime.now(ZONE).date()
                )
        assert context_projector.datetime.now(ZONE).date() == datetime.now(ZONE).date()
    assert context_projector.datetime is original
    steps = [
        step("calendar_list"),
        step(),
        step("datetime_calc"),
        step("web_search", answer="2026年4月17日开幕"),
    ]
    assert "4" in evidence_errors("J30", steps)


def test_receipts_and_draft_writes_are_audited_again_when_publishing():
    group, row = catalog()["J01"]
    r = record(row, group)
    r["turns"][0] = step("email_read")
    r["turns"][2] = step("calendar_list")
    assert audit_record(r, group, row)["passed"]
    r["turns"][1]["product_calls"] += 1
    with pytest.raises(ValueError, match="per-turn"):
        audit_record(r, group, row)
    group, row = catalog()["W01"]
    r = record(row, group)
    r["turns"][0] = step("email_draft")
    assert audit_record(r, group, row)["failed_steps"] == [1]


def test_check_public_parameters_and_contradiction():
    turns = [
        step("calendar_list", "email_search", "hotel_search", "fx_convert")
        for _ in range(11)
    ]
    turns[3] = step("weather_forecast")
    turns[3]["evidence"][0]["参数"] = {"city": "上海"}
    turns[9] = step(answer="**有冲突。** 后来发现没有冲突。")
    turns[10] = step(answer="还需要720元")
    errors = evidence_errors("J29", turns)
    assert "4" in errors and len(errors["10"]) == 2 and "11" in errors
