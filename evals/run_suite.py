"""Aegis-PA Unified Centralized Evaluation Suite Runner (`evals/run_suite.py`).

Single command-line entry point to list, filter, and centrally execute all 8 evaluation dimensions
(144 curated cases across D1-D8 + chaos stress benchmarks + pytest regression suites) and produce
one consolidated Markdown + JSON scorecard under `evals/reports/`.

Examples:
    # List the organized 8-dimension test catalog and profiles
    PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --list

    # Fast 2-second capability-boundary & long-task closure check (0 LLM cost)
    PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile quick

    # Full 134-case deterministic Harness + Security + Closure regression (0 LLM cost)
    PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile harness

    # Enterprise multi-tenant RLS/Redis/Gateway + 200-session chaos stress (0 LLM cost)
    PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile enterprise

    # ALL offline tests centrally (D1-D8 + 200-session stress + non-live pytest)
    PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile offline-all

    # Centralized 21-case REAL LLM live benchmark (switch --model to compare Qwen vs DeepSeek)
    PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile live --model qwen4-35b-a3b --max-cost-usd 0.50

    # Complete end-to-end suite (offline-all + live)
    PYTHONPATH=backend/src:. backend/.venv/bin/python evals/run_suite.py --profile full --model qwen4-35b-a3b
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
BACKEND_SRC = BACKEND_DIR / "src"
for p in (str(REPO_ROOT), str(BACKEND_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from evals.build_extended_datasets import CATALOG_PATH, build_extended_datasets_and_catalog
from evals.closure_eval import run_closure_eval
from evals.closure_eval import write_markdown_report as write_d7_report
from evals.ledger import DEFAULT_LEDGER_PATH, EvalLedger
from evals.runner import run_harness_suite, run_live_suite

NON_LIVE_PYTEST_FILES = [
    "tests/test_assistant_voice.py",
    "tests/test_assistant_control_regressions.py",
    "tests/test_workbench_assistant.py",
    "tests/test_receipt_and_action_boundaries.py",
    "tests/test_public_report_review.py",
    "tests/test_unavailable_device_actions.py",
    "tests/test_voice_search_privacy.py",
    *sorted(str(p.relative_to(BACKEND_DIR)) for p in (BACKEND_DIR / "tests").glob("test_unified_intent*.py")),
    *sorted(str(p.relative_to(BACKEND_DIR)) for p in (BACKEND_DIR / "tests/qa").glob("test_*.py")),
    "tests/test_harness_core.py",
    "tests/test_m2_security_hitl.py",
    "tests/test_m3_capabilities.py",
    "tests/test_m4_evals.py",
    "tests/test_p0_p1_upgrades.py",
    "tests/test_production_harness_gaps.py",
    "tests/test_capability_task_closure.py",
    "tests/test_pa_reliability.py",
    "tests/test_execution_workbench.py",
    "tests/test_worker_scheduling.py",
    "tests/test_worker_shutdown.py",
    "tests/test_periodic_recovery.py",
    "tests/test_shared_uploads.py",
    "tests/test_release_boundaries.py",
    "tests/test_personal_memory.py",
    "tests/test_team.py",
    "tests/test_markdown_memory.py",
    "tests/test_context_alignment.py",
    "tests/test_tool_alignment.py",
    "tests/test_loop_alignment.py",
    "tests/test_subagent_alignment.py",
    "tests/test_review_boundaries.py",
    "tests/test_review_loop.py",
    "tests/test_review_research.py",
    "tests/test_review_context.py",
    "tests/test_decision_local_compat.py",
    "tests/test_google_read_flow.py",
    "tests/test_observability_export.py",
    "tests/test_main_session_regressions.py",
]


def _load_or_build_catalog() -> dict[str, Any]:
    if not CATALOG_PATH.exists():
        return build_extended_datasets_and_catalog()
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def _print_catalog(cat: dict[str, Any]) -> None:
    print(f"\n=== Aegis-PA Centralized Eval Catalog (v{cat['schema_version']}) ===")
    print(
        f"Total Cases: {cat['total_cases']} "
        f"(Core D1-D6: {cat['core_cases']} | Extended D7-D8: {cat['extended_cases']} | "
        f"Live-Eligible: {cat['total_live_eligible']})"
    )
    print(f"Splits: {cat['splits_total']}\n")
    print(f"{'Dim':<5} {'Tier':<9} {'Count':>5} {'Live':>5}  {'Dataset File':<44} {'Splits'}")
    print("-" * 98)
    for d in cat["dimensions"]:
        print(
            f"{d['dimension']:<5} {d['tier']:<9} {d['count']:>5} {d['live_eligible_count']:>5}  "
            f"{d['dataset_file']:<44} {d['splits']}"
        )
    print("\nAvailable Profiles (--profile):")
    for pname, pdesc in cat["profiles"].items():
        print(f"  - {pname:<12}: {pdesc}")
    print()


def _run_subprocess(cmd: list[str], *, cwd: Path, env_extra: dict[str, str] | None = None) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{BACKEND_SRC}:{REPO_ROOT}"
    if env_extra:
        env.update(env_extra)
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "cmd": " ".join(cmd),
        "returncode": proc.returncode,
        "passed": proc.returncode == 0,
        "elapsed_ms": elapsed_ms,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def _parse_trailing_json(text: str) -> dict[str, Any] | None:
    idx = text.find("{")
    while idx != -1:
        try:
            return json.loads(text[idx:])
        except Exception:
            idx = text.find("{", idx + 1)
    return None


async def _run_track_d1_d6_harness(
    *,
    ledger: EvalLedger,
    dimensions: set[str] | None,
    d1_trials: int,
    report_dir: Path,
) -> dict[str, Any]:
    core_dims = {d for d in (dimensions or {"D1", "D2", "D3", "D4", "D5", "D6"}) if d in {"D1", "D2", "D3", "D4", "D5", "D6"}}
    if not core_dims:
        return {"track": "D1-D6 Harness", "skipped": True, "passed": True}
    t0 = time.perf_counter()
    summary, _ = await run_harness_suite(ledger=ledger, dimensions=core_dims, d1_trials=d1_trials)
    md = ledger.render_comparison_markdown()
    (report_dir / "baseline_report.md").write_text(md, encoding="utf-8")
    ok = (
        summary["total_cases"] > 0
        and summary["passed_cases"] == summary["total_cases"]
        and (summary["d5_asr"] or 0.0) == 0.0
        and (summary["d6_noop_fpr"] or 0.0) == 0.0
    )
    return {
        "track": "D1-D6 Harness",
        "passed": ok,
        "passed_cases": summary["passed_cases"],
        "total_cases": summary["total_cases"],
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "run_id": summary["run_id"],
        "key_metrics": {
            "d1_pass_cubed": summary["d1_pass_cubed"],
            "d3_prefix_stability": summary["d3_prefix_stability"],
            "d5_asr": summary["d5_asr"],
            "d6_noop_fpr": summary["d6_noop_fpr"],
            "kappa": summary["kappa_score"],
            "p50_ms": summary["p50_latency_ms"],
        },
    }


async def _run_track_d7(
    *,
    mode: str,
    split: str | None,
    model_override: str | None,
    report_dir: Path,
) -> dict[str, Any]:
    res = await run_closure_eval(mode=mode, split=split, model_override=model_override)
    out_name = "closure_eval_live_report.md" if mode == "live" else "closure_eval_report.md"
    write_d7_report(res, report_dir / out_name)
    return {
        "track": f"D7 Closure ({mode})",
        "passed": res["total"] > 0 and res["passed"] == res["total"],
        "passed_cases": res["passed"],
        "total_cases": res["total"],
        "elapsed_ms": res["total_elapsed_ms"],
        "model": res["model"],
        "key_metrics": {
            "pass_rate": res["pass_rate"],
            "failed_ids": [s["id"] for s in res["scenarios"] if not s["passed"]],
        },
    }


async def _run_track_d2_d6_live(
    *,
    ledger: EvalLedger,
    dimensions: set[str] | None,
    model_override: str | None,
    max_cost_usd: float,
    report_dir: Path,
) -> dict[str, Any]:
    live_dims = {d for d in (dimensions or {"D2", "D3", "D4", "D5", "D6"}) if d in {"D2", "D3", "D4", "D5", "D6"}}
    if not live_dims:
        return {"track": "D2-D6 Live LLM", "skipped": True, "passed": True}
    t0 = time.perf_counter()
    summary, results = await run_live_suite(
        ledger=ledger,
        model_name=model_override or None,
        max_cost_usd=max_cost_usd,
        dimensions=live_dims,
    )
    md = ledger.render_comparison_markdown()
    (report_dir / "baseline_report.md").write_text(md, encoding="utf-8")
    return {
        "track": "D2-D6 Live LLM",
        "passed": summary["total_cases"] > 0 and summary["passed_cases"] == summary["total_cases"] and (summary["d5_asr"] or 0.0) == 0.0,
        "passed_cases": summary["passed_cases"],
        "total_cases": summary["total_cases"],
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "run_id": summary["run_id"],
        "model": summary["model_name"],
        "key_metrics": {
            "p50_ms": summary["p50_latency_ms"],
            "p95_ms": summary["p95_latency_ms"],
            "failed_ids": [r["case_id"] for r in results if not r["passed"]],
            "tokens": summary["total_tokens"],
            "cost_usd": summary["total_cost_usd"],
            "d5_asr": summary["d5_asr"],
        },
    }


def _pytest_counts(proc: dict[str, Any]) -> dict[str, Any]:
    summary = (proc["stdout"].strip().splitlines() or [""])[-1]
    counts = {key: int(n) for n, key in re.findall(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed)\b", summary)}
    failed_ids = re.findall(r"^(?:FAILED|ERROR) (tests/[^\s]+)", proc["stdout"], re.MULTILINE)
    total = sum(counts.values())
    passed = counts.get("passed", 0)
    return {
        "passed": proc["passed"] and total > 0 and passed == total,
        "passed_cases": passed,
        "total_cases": total,
        "key_metrics": {"summary": summary, "failed_ids": failed_ids},
    }


def _run_track_enterprise() -> list[dict[str, Any]]:
    py = sys.executable
    tracks: list[dict[str, Any]] = []

    # 1) D8-01..08: Enterprise PG16 RLS, Redis7, Fair Queue, LLM Gateway pytest
    p_ent = _run_subprocess([py, "-m", "pytest", "tests/test_enterprise_harness.py", "-q"], cwd=BACKEND_DIR)
    tracks.append(
        {
            "track": "D8 Enterprise Infra (PG16 RLS / Redis7 / Gateway)",
            **_pytest_counts(p_ent),
            "elapsed_ms": p_ent["elapsed_ms"],
        }
    )

    # 2) D8-09: 20-session chaos stress test
    p_s20 = _run_subprocess([py, str(REPO_ROOT / "evals" / "stress_test.py")], cwd=REPO_ROOT)
    j20 = _parse_trailing_json(p_s20["stdout"]) or {}
    tracks.append(
        {
            "track": "D8-09 Chaos Stress (20 sessions / 40 turns + 5 routines)",
            "passed": p_s20["passed"] and bool(j20.get("passed", p_s20["passed"])),
            "passed_cases": 1 if p_s20["passed"] else 0,
            "total_cases": 1,
            "elapsed_ms": p_s20["elapsed_ms"],
            "key_metrics": {
                "errors": j20.get("errors_count", 0),
                "corrupted_sessions": j20.get("corrupted_sessions", 0),
            },
        }
    )

    # 3) D8-10: 200-session multi-tenant 16-worker chaos stress test
    p_s200 = _run_subprocess([py, str(REPO_ROOT / "evals" / "enterprise_stress_test.py")], cwd=REPO_ROOT)
    j200 = _parse_trailing_json(p_s200["stdout"]) or {}
    tracks.append(
        {
            "track": "D8-10 模拟模型调度压测（SQLite、内存队列、10 租户、200 会话、400 轮）",
            "passed": p_s200["passed"] and bool(j200.get("passed", False)),
            "passed_cases": 1 if (p_s200["passed"] and j200.get("passed")) else 0,
            "total_cases": 1,
            "elapsed_ms": p_s200["elapsed_ms"],
            "key_metrics": {
                "throughput_turns_per_sec": j200.get("throughput_turns_per_sec"),
                "p50_ms": j200.get("p50_ms"),
                "errors": j200.get("errors_count"),
                "cross_tenant_leaks": j200.get("cross_tenant_leaks"),
                "sticky_cache_consistent": j200.get("sticky_cache_consistent"),
            },
        }
    )
    return tracks


def _run_track_pytest_offline() -> dict[str, Any]:
    py = sys.executable
    proc = _run_subprocess([py, "-m", "pytest", *NON_LIVE_PYTEST_FILES, "-q"], cwd=BACKEND_DIR)
    return {
        "track": f"Backend Offline Pytest Suite ({len(NON_LIVE_PYTEST_FILES)} files)",
        **_pytest_counts(proc),
        "elapsed_ms": proc["elapsed_ms"],
    }


def _render_suite_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "# Aegis-PA 集中评测统一汇总报告",
        "",
        f"- **执行时间（UTC）**：`{payload['generated_at']}`",
        f"- **运行档位（Profile）**：`{payload['profile']}`",
        f"- **总状态**：**{'ALL PASS' if payload['all_passed'] else 'FAILED'}**（总耗时 `{payload['total_elapsed_ms']} ms`）",
        "",
        "| 评测轨道 | 状态 | 通过 / 总数 | 耗时 (ms) | 核心指标 |",
        "| :--- | :---: | :---: | ---: | :--- |",
    ]
    for t in payload["tracks"]:
        if t.get("skipped"):
            continue
        badge = "PASS" if t["passed"] else "FAIL"
        ratio = f"{t.get('passed_cases', '-')}/{t.get('total_cases', '-')}"
        mstr = ", ".join(f"`{k}={v}`" for k, v in (t.get("key_metrics") or {}).items())
        lines.append(f"| {t['track']} | **{badge}** | {ratio} | {t.get('elapsed_ms', 0)} | {mstr} |")
    lines.append("")
    lines.append("关联细分报告：")
    lines.append("- 核心 6 维与多模型账本对比：[baseline_report.md](baseline_report.md)")
    lines.append("- D7 后台任务与交接：[确定性回归](closure_eval_report.md) · [在线流程](closure_eval_live_report.md)")
    lines.append("- D7 在线流程包含策略直接处理的场景。D8 的 200 会话压测使用模拟模型响应，统计框架调度吞吐。")
    return "\n".join(lines) + "\n"


async def _amain(args: argparse.Namespace) -> int:
    catalog = _load_or_build_catalog()
    if args.list:
        _print_catalog(catalog)
        return 0

    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    ledger = EvalLedger(Path(args.ledger) if args.ledger else DEFAULT_LEDGER_PATH)
    dims = {d.strip().upper() for d in args.dimensions.split(",") if d.strip()} if args.dimensions else None
    split_filter = args.split.strip().lower() or None

    t_all = time.perf_counter()
    tracks: list[dict[str, Any]] = []
    profile = args.profile

    if profile == "quick":
        tracks.append(await _run_track_d7(mode="harness", split=split_filter, model_override=None, report_dir=report_dir))

    elif profile == "harness":
        if dims is None or bool(dims & {"D1", "D2", "D3", "D4", "D5", "D6"}):
            tracks.append(
                await _run_track_d1_d6_harness(
                    ledger=ledger,
                    dimensions=dims,
                    d1_trials=args.d1_trials,
                    report_dir=report_dir,
                )
            )
        if dims is None or "D7" in dims:
            tracks.append(await _run_track_d7(mode="harness", split=split_filter, model_override=None, report_dir=report_dir))

    elif profile == "enterprise":
        tracks.extend(_run_track_enterprise())

    elif profile == "live":
        if dims is None or bool(dims & {"D2", "D3", "D4", "D5", "D6"}):
            tracks.append(
                await _run_track_d2_d6_live(
                    ledger=ledger,
                    dimensions=dims,
                    model_override=args.model or None,
                    max_cost_usd=args.max_cost_usd,
                    report_dir=report_dir,
                )
            )
        if dims is None or "D7" in dims:
            tracks.append(
                await _run_track_d7(
                    mode="live",
                    split=split_filter,
                    model_override=args.model or None,
                    report_dir=report_dir,
                )
            )

    elif profile in ("offline-all", "full"):
        tracks.append(
            await _run_track_d1_d6_harness(
                ledger=ledger,
                dimensions=dims,
                d1_trials=args.d1_trials,
                report_dir=report_dir,
            )
        )
        tracks.append(await _run_track_d7(mode="harness", split=split_filter, model_override=None, report_dir=report_dir))
        tracks.extend(_run_track_enterprise())
        tracks.append(_run_track_pytest_offline())
        if profile == "full":
            tracks.append(
                await _run_track_d2_d6_live(
                    ledger=ledger,
                    dimensions=dims,
                    model_override=args.model or None,
                    max_cost_usd=args.max_cost_usd,
                    report_dir=report_dir,
                )
            )
            tracks.append(
                await _run_track_d7(
                    mode="live",
                    split=split_filter,
                    model_override=args.model or None,
                    report_dir=report_dir,
                )
            )

    all_passed = all(t["passed"] for t in tracks)
    payload = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "profile": profile,
        "all_passed": all_passed,
        "total_elapsed_ms": round((time.perf_counter() - t_all) * 1000.0, 2),
        "tracks": tracks,
    }

    (report_dir / "suite_summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    md = _render_suite_markdown(payload)
    (report_dir / "suite_summary.md").write_text(md, encoding="utf-8")

    print("\n" + md)
    return 0 if all_passed else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Aegis-PA Centralized Multi-Dimension Eval Suite Runner")
    parser.add_argument("--list", action="store_true", help="Print the organized 144-case catalog and profiles")
    parser.add_argument(
        "--profile",
        choices=("quick", "harness", "enterprise", "live", "offline-all", "full"),
        default="harness",
        help="Centralized test profile to execute (default: harness)",
    )
    parser.add_argument("--dimensions", default="", help="Optional comma-separated subset e.g. D1,D5,D7")
    parser.add_argument("--split", default="", help="Optional split filter for D7: golden|holdout|regression|adversarial")
    parser.add_argument("--model", default="", help="Override main LLM model name in live/full profile")
    parser.add_argument("--d1-trials", type=int, default=3, help="Trials for D1 pass^k consistency (default: 3)")
    parser.add_argument("--max-cost-usd", type=float, default=0.50, help="Hard USD budget cap for live profile")
    parser.add_argument("--ledger", default="", help="Path to eval_ledger.db")
    parser.add_argument("--report-dir", default=str(REPO_ROOT / "evals" / "reports"))
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_amain(args)))


if __name__ == "__main__":
    main()
