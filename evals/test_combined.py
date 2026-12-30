"""Checks for rejecting incomplete, replayed, and mixed-version live batches. No model calls."""

import json
from copy import deepcopy
from threading import Barrier, Lock

import pytest

from evals import combined, combined_report
from evals.long_dialog.report import natural


def identity():
    return {
        "batch": "same",
        "version": "snapshot",
        "main_only": True,
        "started": "2026-12-29T10:10:10+08:00",
        "ended": "2026-12-29T10:20:00+08:00",
    }


def receipt():
    return {
        "id": "A01",
        "batch": "same",
        "version": "snapshot",
        "main_only": True,
        "passed": True,
        "started": "2026-12-29T10:11:00+08:00",
        "seconds": 11,
        "product_calls": 1,
        "supplement_calls": 0,
        "http_ok": 1,
        "tiers": {"main": 1},
        "statuses": ["completed"],
        "model_errors": 0,
        "interrupted": 0,
        "fallbacks": 0,
    }


def test_fixed_and_disjoint_catalog():
    old, new = [], []
    for group, rows in combined.catalog().items():
        if group in combined.product.GROUPS:
            old.extend(tuple(r["turns"]) for r in rows)
        else:
            new.extend(tuple(t[0] for t in r["turns"]) for r in rows)
            assert all(natural(r) >= 5 for r in rows)
    assert (len(old), sum(map(len, old))) == (128, 194)
    assert (len(new), sum(map(len, new))) == (100, 711)
    assert len(set(old + new)) == 228


def test_bounded_groups_execute_each_suite_once_even_after_failure():
    barrier = Barrier(2, timeout=5)
    lock = Lock()
    seen = []
    running = 0

    def execute(group, limit):
        nonlocal running
        with lock:
            running += 1
            assert running <= 2
            seen.append((group, limit))
        if group in ("product", "journeys"):
            barrier.wait()
        with lock:
            running -= 1
        return int(group == "product")

    exits = combined.run_groups(combined.JOBS, 2, execute)
    assert sorted(seen) == sorted(combined.JOBS.items())
    assert exits == dict.fromkeys(combined.JOBS, 0) | {"product": 1}


def test_stopped_batch_does_not_start_queued_groups():
    seen = []

    def execute(group, limit):
        seen.append(group)
        return -2

    exits = combined.run_groups(combined.JOBS, 1, execute)
    assert seen == ["product"]
    assert all(code < 0 for code in exits.values())


@pytest.mark.parametrize(
    "changes",
    [
        {"batch": "elsewhere"},
        {"version": "different"},
        {"main_only": False},
        {"id": "A02"},
        {"replay": True},
        {"started": "2026-12-29T10:10:09+08:00"},
        {"started": "2026-12-29T10:20:01+08:00"},
        {"seconds": None},
    ],
)
def test_refuse_mixed_attempts(changes):
    combined_report.check_identity(receipt(), "A01", identity())
    with pytest.raises(ValueError):
        combined_report.check_identity(receipt() | changes, "A01", identity())


@pytest.mark.parametrize(
    "changes",
    [
        {"http_ok": 0},
        {"product_calls": 0},
        {"tiers": {"main": 2}},
        {"product_calls": -1},
        {"product_calls": True},
        {"supplement_calls": 1},
    ],
)
def test_refuse_missing_receipts(changes):
    combined_report.check_receipt(receipt())
    with pytest.raises(ValueError):
        combined_report.check_receipt(receipt() | changes)


def test_no_backfill_from_sibling_or_history(tmp_path):
    files = combined.hashes(combined.ROOT)
    meta = identity() | {
        "unchanged": True,
        "exits": dict.fromkeys(combined.JOBS, 0),
        "jobs": combined.JOBS,
        "version": combined.digest(files),
        "ids": [r["id"] for rs in combined.catalog().values() for r in rs],
    }
    incomplete = tmp_path / "partial"
    incomplete.mkdir()
    combined.write(incomplete / "files.json", files)
    combined.write(incomplete / "run.json", meta)
    combined.write(tmp_path / "A01.json", receipt())
    with pytest.raises(ValueError, match="Missing or extra"):
        combined_report.inspect(incomplete)
    changed = deepcopy(files)
    changed["workspace/AGENTS.md"] = "changed"
    combined.write(incomplete / "files.json", changed)
    with pytest.raises(ValueError, match="Version mismatch"):
        combined_report.inspect(incomplete)


def test_supplement_disclosed_separately(tmp_path):
    row = {"id": "B01", "turns": ["取消"]}
    r = receipt() | {
        "id": "B01",
        "statuses": ["refused"],
        "product_calls": 0,
        "supplement_calls": 1,
    }
    p = tmp_path / "B01.json"
    p.write_text(json.dumps(r))
    a = combined_report.grade_case(identity(), "boundary", row, p)
    assert a["passed"] and not combined_report.metrics([a])["product_direct"]
    p.write_text(json.dumps(r | {"model_errors": 1}))
    with pytest.raises(ValueError, match="failed product request"):
        combined_report.grade_case(identity(), "boundary", row, p)
