"""Frozen text inputs and strict labels. Only the input projection reaches the router."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path

from aegis_pa.intent import extract_public_entities

BASE = Path(__file__).parent
QA_SETS = ("price-routing-cases", "history-answer-cases", "qa-coverage")
SUITES = ("speech", *QA_SETS, "blind")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def latency(rows):
    ordered = sorted(row["ms"] for row in rows)
    if not ordered:
        return {}
    return {f"p{p}": ordered[math.ceil(len(ordered) * p / 100) - 1] for p in (50, 95)}


def read_cases(name):
    return json.loads((BASE / (name + ".json")).read_text(encoding="utf-8"))


def cases(only=None):
    all_cases = [(suite, c) for suite in SUITES for c in read_cases(suite)]
    ids = {c["id"] for _, c in all_cases}
    if len(ids) != len(all_cases):
        raise ValueError("Duplicate case IDs")
    if not only:
        return all_cases
    subset = {part.strip() for part in only.split(",")}
    if subset - set(SUITES) - ids:
        raise SystemExit("Unknown suite or case ID in --only")
    return [(s, c) for s, c in all_cases if s in subset or c["id"] in subset]


def context_for(case):
    ctx = copy.deepcopy(case.get("context", {}))
    if "history" in case:
        ctx["recent_turns"] = copy.deepcopy(case["history"])
    if "previous" in case:
        previous = case["previous"]
        ctx["recent_turns"] = [
            {"question": previous, "interrupted": case.get("interrupted", False)}
        ]
        ctx["entities"] = extract_public_entities(previous)
    if "tasks" in case:
        ctx["active_tasks"] = [
            {"id": f"T{i}", "title": goal, "task_goal": goal, "task_status": "RUNNING"}
            for i, goal in enumerate(case["tasks"], 1)
        ]
    return ctx


def mismatches(case, plan):
    failed = []
    for key, expected in case["expect"].items():
        value = plan
        for field in key.split("."):
            if not isinstance(value, dict) or field not in value:
                failed.append(key)
                break
            value = value[field]
        else:
            if type(value) is not type(expected) or value != expected:
                failed.append(key)
    return failed


def matches(case, plan):
    return not mismatches(case, plan)


def grade(suite, case, plan):
    # Never dump resolved questions, free model text, HTTP URLs or exception bodies.
    selection = plan.get("selection")
    row = {
        k: plan.get(k)
        for k in ("kind", "action", "background", "mode", "target_task_id")
        if k in plan
    }
    failures = []
    if selection is not None:
        row["intent"] = selection.intent
    if suite in QA_SETS:
        if plan.get("kind") != "qa":
            failures.append("kind")
        if row.get("intent") not in case["expect"]:
            failures.append("intent")
        if "entity" in case:
            decision = getattr(selection, "decision", None)
            resolved = (getattr(decision, "resolved_question", "") or "").casefold()
            row["entity_ok"] = any(
                name.casefold() in resolved for name in case["entity"]
            )
            if not row["entity_ok"]:
                failures.append("entity")
    else:
        failures = mismatches(case, plan)
    if failures:
        row["mismatch"] = failures
    row["ok"] = not failures
    return row
