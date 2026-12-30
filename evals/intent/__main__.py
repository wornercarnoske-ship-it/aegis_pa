"""Evaluate committed speech via the same Aegis assistant decision as the live entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from aegis_pa import intent
from aegis_pa.qa import qa_scope

from .cases import BASE, QA_SETS, SUITES, cases, context_for, digest, grade, latency
from .receipts import Observation, live_client, totals


def elapsed(start):
    return round((time.perf_counter_ns() - start) / 1e6, 6)


def local(suite, case):
    ctx = context_for(case)
    started = time.perf_counter_ns()
    plan = intent.local_decision(case["query"], ctx, case.get("lang", "zh-CN"))
    ms = elapsed(started)
    if plan is None:
        return {"ok": None, "path": "needs_live", "ms": ms}
    result = grade(suite, case, plan)
    if "selection" in plan:
        result["requires_probe"] = True
    return {**result, "ms": ms, "path": "direct" if "selection" in plan else "rule"}


async def route(suite, case, client, *, allow_direct):
    router, redis = client
    ctx = context_for(case)
    turn_id = "intent-" + case["id"] + ("" if allow_direct else "-probe")
    with (
        Observation() as count,
        qa_scope(llm_router=router, redis_cp=redis, turn_id=turn_id),
    ):
        started = time.perf_counter_ns()
        try:
            plan = await intent.decide(
                case["query"],
                context=ctx,
                language=case.get("lang", "zh-CN"),
                turn_id=turn_id,
                allow_direct=allow_direct,
            )
            ms = elapsed(started)
            result = grade(suite, case, plan)
        except Exception as exc:  # noqa: BLE001
            ms = elapsed(started)
            result = {"ok": False, "error": type(exc).__name__}
            if code := getattr(exc, "code", None):
                result["code"] = code
            outcome = getattr(exc, "deadline_outcome", "") or getattr(exc, "outcome", "")
            if outcome:
                result["deadline_outcome"] = outcome
    return {**result, **count.report(), "ms": ms}


async def live(suite, case, client):
    # The actual production call is timed once. The second call is an explicitly
    # separate audit for direct QA, never counted as product latency or a retry.
    row = await route(suite, case, client, allow_direct=True)
    offline = local(suite, case)
    path = offline["path"]
    row["path"] = "model" if path == "needs_live" else path
    if path == "needs_live":
        if not row["product_calls"]:
            row["ok"] = False
            row.setdefault("error", "missing_model_receipt")
    else:
        if row["model_calls"] or not offline["ok"]:
            row["ok"] = False
            row.setdefault("error", "direct_control_mismatch")
    if path == "direct":
        probe = await route(suite, case, client, allow_direct=False)
        if (
            not probe["product_calls"]
            or not probe.get("intent")
            or probe.get("intent") != offline.get("intent")
        ):
            probe["ok"] = False
            probe.setdefault("error", "semantic_probe_failed")
        row["probe"] = probe
        row["direct_ok"] = row["ok"]
        row["ok"] = row["ok"] and probe["ok"]
    if suite in QA_SETS and path == "rule":
        row.update(ok=False, error="missing_qa_route")
    return row


async def evaluate(selected, args):
    semaphore = asyncio.Semaphore(args.concurrency)

    async def run(suite, case, client=None):
        async with semaphore:
            row = {"suite": suite, "id": case["id"]}
            if client:
                result = await live(suite, case, client)
                print(
                    suite,
                    case["id"],
                    result.get("intent") or result.get("kind") or result.get("error"),
                    result["ok"],
                    flush=True,
                )
            else:
                result = local(suite, case)
            return {**row, **result}

    if not args.live:
        return [await run(s, c) for s, c in selected]
    async with live_client(args.main_only) as client:
        return await asyncio.gather(*(run(s, c, client) for s, c in selected))


def summary(rows):
    scopes = {}
    for s in SUITES:
        group = [r for r in rows if r["suite"] == s]
        if not group:
            continue
        tested = [r for r in group if r["ok"] is not None]
        scopes[s] = {
            "score": f"{sum(r['ok'] for r in tested)}/{len(tested)}",
            "total": len(group),
            "needs_live": len(group) - len(tested),
            "requires_probe": sum(bool(r.get("requires_probe")) for r in group),
            "timings_ms": latency(tested),
        }
    return {
        "scores": {s: v["score"] for s, v in scopes.items()},
        "suites": scopes,
        "tested": sum(r["ok"] is not None for r in rows),
        "needs_live": sum(r["ok"] is None for r in rows),
        "requires_probe": sum(bool(r.get("requires_probe")) for r in rows),
        "failed": [r["id"] for r in rows if r["ok"] is False],
    }


async def main(args):
    selected = cases(args.only)
    code = Path(intent.__file__).parent
    report = {
        "started": datetime.now(UTC).isoformat(),
        "python": sys.version.split()[0],
        "phase": "unified",
        "live": args.live,
        "use_main": args.main_only,
        "concurrency": args.concurrency if args.live else 1,
        "intent_sha256": {p.name: digest(p) for p in sorted(code.glob("*.py"))},
        "inputs_sha256": {s: digest(BASE / f"{s}.json") for s, _ in selected},
    }
    rows = await evaluate(selected, args)
    report.update(summary(rows))
    if args.live:
        probes = [r["probe"] for r in rows if r.get("probe")]
        report["model"] = totals(rows + probes)
        report["production_model"] = totals(rows)
        report["probes"] = {
            "count": len(probes),
            "timings_ms": latency(probes),
            "model": totals(probes),
        }
        report["production_ms"] = {"all": latency(rows)}
        for path in ("model", "direct", "rule"):
            subset = [r for r in rows if r["path"] == path]
            report["production_ms"][path] = {"n": len(subset), **latency(subset)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.report:
        args.report.write_text(
            json.dumps({**report, "rows": rows}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return bool(report["failed"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--main-only", action="store_true")
    parser.add_argument("--concurrency", type=int, choices=range(1, 9), default=2)
    parser.add_argument("--only", help="Comma-separated case IDs or suite names")
    parser.add_argument("--report", type=Path)
    logging.disable(logging.CRITICAL)
    try:
        raise SystemExit(asyncio.run(main(parser.parse_args())))
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(type(exc).__name__) from None
