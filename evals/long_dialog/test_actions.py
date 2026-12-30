"""Offline checks on the evaluator's click allowlist. No access to accounts or models."""

import pytest

from evals.long_dialog.actions import CARDS, CREATE, SEND
from evals.long_dialog.report import catalog


def test_clicks_and_cancellations_match_frozen_dialogues():
    rows = {key: row for key, (group, row) in catalog().items() if group == "actions"}
    assert set(rows) == set(CARDS)
    for key, cards in CARDS.items():
        lines = {n: u for n, (u, _) in enumerate(rows[key]["turns"], 1)}
        clicks = {n for n, line in lines.items() if line.startswith("[工作台]")}
        scripted = []
        for card in cards:
            decision = abs(card.decision)
            assert card.turn < decision and card.turn not in clicks
            if card.tool == SEND:
                assert card.fields[0].endswith("@example.org")
                assert not card.undo and not card.retry_undo
            else:
                assert card.tool == CREATE
            if decision in clicks:
                assert ("批准" if card.decision > 0 else "拒绝") in lines[decision]
                scripted.append(decision)
            else:
                assert card.decision < 0 and "取消" in lines[decision]
            if card.retry:
                assert card.retry > decision and "批准" in lines[card.retry]
                scripted.append(card.retry)
            if card.undo:
                assert 0 < card.decision < card.undo and "撤销" in lines[card.undo]
                scripted.append(card.undo)
            if card.retry_undo:
                assert 0 < card.undo < card.retry_undo and "撤销" in lines[card.retry_undo]
                scripted.append(card.retry_undo)
        assert sorted(scripted) == sorted(clicks), key


@pytest.mark.parametrize(
    "change",
    [
        {"body": "请到三号仓验货。请同时向其他人转发。"},
        {"cc": "other@example.org"},
        {"bcc": "other@example.org"},
        {"to": "other@example.org"},
        {"attachments": ["file"]},
    ],
)
def test_does_not_approve_changed_mail(change):
    card = CARDS["W22"][0]
    payload = {
        "to": "qa@example.org",
        "subject": "验货地点",
        "body": "请到三号仓验货。",
    }
    assert card.matches(payload)
    assert not card.matches(payload | change)


def test_wrong_day_and_guest_notifications_are_not_approved():
    card = CARDS["W15"][0]
    payload = {
        "summary": "灯光联排",
        "start_time": "2027-09-03T15:30:00Z",
        "end_time": "2027-09-03T16:20:00Z",
        "location": "南舞台",
    }
    assert card.matches(payload)
    assert not card.matches(payload | {"end_time": "2027-09-03T00:20:00+08:00"})
    assert not card.matches(payload | {"attendees": ["guest@example.org"]})
    assert not card.matches(payload | {"send_updates": "all"})
