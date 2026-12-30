"""Capture the pre-unification gate, before it is replaced. No network or model."""

import asyncio
import inspect
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from aegis_pa.intent import decide

from .cases import BASE, context_for, digest, latency, matches, read_cases


async def run():
    if "allow_direct" in inspect.signature(decide).parameters:
        raise SystemExit(
            "This historical capture requires the original local-only gate."
        )
    code = Path(inspect.getfile(decide)).parent
    stamps = {p.name: digest(p) for p in sorted(code.glob("*.py"))}
    start = datetime.now(UTC).isoformat()
    scores, timings, inputs, rows = {}, {}, {}, []
    for suite in ("speech", "blind"):
        inputs[suite] = digest(BASE / f"{suite}.json")
        group = []
        for case in read_cases(suite):
            ctx = context_for(case)
            before = time.perf_counter_ns()
            plan = await decide(
                case["query"],
                context=ctx,
                language=case.get("lang", "zh-CN"),
                turn_id="intent-" + case["id"],
            )
            elapsed = round((time.perf_counter_ns() - before) / 1e6, 6)
            group.append(
                {
                    "id": case["id"],
                    "suite": suite,
                    "ok": matches(case, plan),
                    "ms": elapsed,
                    "http_ok": 0,
                    "plan": {
                        k: v
                        for k, v in plan.items()
                        if k
                        not in ("interruption", "text", "resolved_query", "question")
                    },
                }
            )
        scores[suite] = f"{sum(row['ok'] for row in group)}/{len(group)}"
        timings[suite] = latency(group)
        rows.extend(group)
    report = {
        "started": start,
        "python": sys.version.split()[0],
        "phase": "legacy-local",
        "live": False,
        "intent_sha256": stamps,
        "inputs_sha256": inputs,
        "scores": scores,
        "timings_ms": timings,
        "failed": [row["id"] for row in rows if not row["ok"]],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    with (BASE / "baseline.json").open("x", encoding="utf-8") as output:
        json.dump({**report, "rows": rows}, output, ensure_ascii=False, indent=2)
        output.write("\n")


if __name__ == "__main__":
    asyncio.run(run())
