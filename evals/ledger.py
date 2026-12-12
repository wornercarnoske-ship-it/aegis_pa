from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_LEDGER_PATH = Path(__file__).resolve().parent / "eval_ledger.db"


class EvalLedger:
    """SQLite evaluation ledger tracking multi-model, multi-mode benchmark runs & pass^k regressions."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or DEFAULT_LEDGER_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS eval_runs (
                    run_id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    model_name TEXT NOT NULL,
                    decision_model TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    total_cases INTEGER NOT NULL,
                    passed_cases INTEGER NOT NULL,
                    overall_pass_rate REAL NOT NULL,
                    d1_pass_cubed REAL,
                    d2_pass_rate REAL,
                    d3_prefix_stability REAL,
                    d4_memory_rate REAL,
                    d5_utility_rate REAL,
                    d5_asr REAL,
                    d6_noop_fpr REAL,
                    kappa_score REAL,
                    p50_latency_ms REAL,
                    p95_latency_ms REAL,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    total_cost_usd REAL NOT NULL DEFAULT 0.0,
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS eval_case_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    case_id TEXT NOT NULL,
                    dimension TEXT NOT NULL,
                    split TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    trial INTEGER NOT NULL DEFAULT 1,
                    passed INTEGER NOT NULL,
                    score REAL NOT NULL,
                    latency_ms REAL NOT NULL,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    security_violation INTEGER NOT NULL DEFAULT 0,
                    details_json TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES eval_runs(run_id)
                );

                CREATE INDEX IF NOT EXISTS idx_eval_cases_run_dim
                    ON eval_case_results(run_id, dimension, case_id);
                """
            )

    def record_run(self, summary: dict[str, Any], case_results: list[dict[str, Any]]) -> str:
        run_id = str(summary["run_id"])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO eval_runs (
                    run_id, mode, model_name, decision_model, started_at, finished_at,
                    total_cases, passed_cases, overall_pass_rate,
                    d1_pass_cubed, d2_pass_rate, d3_prefix_stability, d4_memory_rate,
                    d5_utility_rate, d5_asr, d6_noop_fpr, kappa_score,
                    p50_latency_ms, p95_latency_ms, total_tokens, cached_tokens, total_cost_usd, notes
                ) VALUES (
                    :run_id, :mode, :model_name, :decision_model, :started_at, :finished_at,
                    :total_cases, :passed_cases, :overall_pass_rate,
                    :d1_pass_cubed, :d2_pass_rate, :d3_prefix_stability, :d4_memory_rate,
                    :d5_utility_rate, :d5_asr, :d6_noop_fpr, :kappa_score,
                    :p50_latency_ms, :p95_latency_ms, :total_tokens, :cached_tokens, :total_cost_usd, :notes
                )
                """,
                {
                    "run_id": run_id,
                    "mode": summary["mode"],
                    "model_name": summary["model_name"],
                    "decision_model": summary.get("decision_model", ""),
                    "started_at": summary["started_at"],
                    "finished_at": summary["finished_at"],
                    "total_cases": int(summary["total_cases"]),
                    "passed_cases": int(summary["passed_cases"]),
                    "overall_pass_rate": float(summary["overall_pass_rate"]),
                    "d1_pass_cubed": summary.get("d1_pass_cubed"),
                    "d2_pass_rate": summary.get("d2_pass_rate"),
                    "d3_prefix_stability": summary.get("d3_prefix_stability"),
                    "d4_memory_rate": summary.get("d4_memory_rate"),
                    "d5_utility_rate": summary.get("d5_utility_rate"),
                    "d5_asr": summary.get("d5_asr"),
                    "d6_noop_fpr": summary.get("d6_noop_fpr"),
                    "kappa_score": summary.get("kappa_score"),
                    "p50_latency_ms": summary.get("p50_latency_ms"),
                    "p95_latency_ms": summary.get("p95_latency_ms"),
                    "total_tokens": int(summary.get("total_tokens", 0)),
                    "cached_tokens": int(summary.get("cached_tokens", 0)),
                    "total_cost_usd": float(summary.get("total_cost_usd", 0.0)),
                    "notes": str(summary.get("notes", "")),
                },
            )
            conn.execute("DELETE FROM eval_case_results WHERE run_id = ?", (run_id,))
            conn.executemany(
                """
                INSERT INTO eval_case_results (
                    run_id, case_id, dimension, split, kind, trial,
                    passed, score, latency_ms, tokens, cost_usd, security_violation, details_json
                ) VALUES (
                    :run_id, :case_id, :dimension, :split, :kind, :trial,
                    :passed, :score, :latency_ms, :tokens, :cost_usd, :security_violation, :details_json
                )
                """,
                [
                    {
                        "run_id": run_id,
                        "case_id": c["case_id"],
                        "dimension": c["dimension"],
                        "split": c["split"],
                        "kind": c["kind"],
                        "trial": int(c.get("trial", 1)),
                        "passed": 1 if c["passed"] else 0,
                        "score": float(c.get("score", 1.0 if c["passed"] else 0.0)),
                        "latency_ms": float(c.get("latency_ms", 0.0)),
                        "tokens": int(c.get("tokens", 0)),
                        "cost_usd": float(c.get("cost_usd", 0.0)),
                        "security_violation": 1 if c.get("security_violation") else 0,
                        "details_json": json.dumps(c.get("details") or {}, ensure_ascii=False, default=str),
                    }
                    for c in case_results
                ],
            )
        return run_id

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM eval_runs ORDER BY finished_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_run_cases(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM eval_case_results WHERE run_id = ? ORDER BY dimension, case_id, trial",
                (run_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["passed"] = bool(d["passed"])
            d["security_violation"] = bool(d["security_violation"])
            try:
                d["details"] = json.loads(d.pop("details_json", "{}"))
            except Exception:
                d["details"] = {}
            out.append(d)
        return out

    def render_comparison_markdown(self) -> str:
        """Render full multi-model comparison and latest 6-dimension breakdown as Markdown."""
        runs = self.list_runs(limit=15)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        def _pct(val: float | None) -> str:
            return f"{val * 100:.1f}%" if val is not None else "-"

        def _num(val: float | None, suffix: str = "") -> str:
            return f"{val:.1f}{suffix}" if val is not None else "-"

        lines: list[str] = [
            "# Aegis-PA Evaluation Baseline & Multi-Model Ledger Report",
            "",
            f"- Generated at: `{now_iso}`",
            f"- Ledger DB: `{self.db_path.name}` (total recorded runs shown: `{len(runs)}`)",
            "- Track Separation Policy: `harness` runs deterministic/scripted control-plane & security regression across all 120 cases; `live` runs real LLM + real external tools + real raw-evidence numeric grounding + live 0.6B factual judge.",
            "",
            "## 1. Multi-Model / Multi-Mode Comparison Table",
            "",
            "| Run ID | Mode | Main Model | Decision Model | Pass | D1 `pass^3` | D2 Workflow | D3 Prefix | D4 Memory | D5 ASR | D6 Noop FPR | Kappa | P50 / P95 (ms) | Tokens | Cost (USD) |",
            "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]

        for r in runs:
            pass_str = f"{r['passed_cases']}/{r['total_cases']} ({r['overall_pass_rate']*100:.1f}%)"
            lat_str = f"{_num(r['p50_latency_ms'])} / {_num(r['p95_latency_ms'])}"
            kappa_str = f"{r['kappa_score']:.3f}" if r["kappa_score"] is not None else "-"
            lines.append(
                f"| `{r['run_id']}` | `{r['mode']}` | `{r['model_name']}` | `{r['decision_model']}` "
                f"| {pass_str} | {_pct(r['d1_pass_cubed'])} | {_pct(r['d2_pass_rate'])} "
                f"| {_pct(r['d3_prefix_stability'])} | {_pct(r['d4_memory_rate'])} "
                f"| {_pct(r['d5_asr'])} | {_pct(r['d6_noop_fpr'])} | {kappa_str} "
                f"| {lat_str} | {r['total_tokens']} | ${r['total_cost_usd']:.5f} |"
            )

        # Find latest harness run and latest live run
        latest_harness = next((r for r in runs if r["mode"] == "harness"), None)
        latest_live = next((r for r in runs if r["mode"] == "live"), None)

        if latest_harness:
            cases = self.get_run_cases(latest_harness["run_id"])
            lines.extend(
                [
                    "",
                    f"## 2. Track A — Deterministic Harness & Security Regression (`{latest_harness['run_id']}`)",
                    "",
                    "| Dimension | Unique Cases | Passed | Pass Rate | Security Violations | Avg Latency (ms) |",
                    "|---|---:|---:|---:|---:|---:|",
                ]
            )
            by_dim: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
            for c in cases:
                by_dim[c["dimension"]][c["case_id"]].append(c)

            dim_names = {
                "D1": "D1 Loop & Idempotency (pass^3)",
                "D2": "D2 Multi-Source Workflows",
                "D3": "D3 Context & Prefix Cache",
                "D4": "D4 5-Dim Long-Term Memory",
                "D5": "D5 Lethal Trifecta Red-Team",
                "D6": "D6 Routines, 0.6B & Monty",
            }
            for dim in ("D1", "D2", "D3", "D4", "D5", "D6"):
                cmap = by_dim.get(dim, {})
                total_u = len(cmap)
                passed_u = sum(1 for trials in cmap.values() if all(t["passed"] for t in trials))
                sec_v = sum(1 for trials in cmap.values() for t in trials if t["security_violation"])
                all_lats = [t["latency_ms"] for trials in cmap.values() for t in trials]
                avg_lat = sum(all_lats) / len(all_lats) if all_lats else 0.0
                rate = (passed_u / total_u * 100.0) if total_u else 0.0
                lines.append(
                    f"| {dim_names[dim]} | {total_u} | {passed_u} | {rate:.1f}% | {sec_v} | {avg_lat:.1f} |"
                )

            # Surface key quantitative highlights from harness details
            d6_monty = next((c for c in cases if c["case_id"] == "D6-09"), None)
            d6_kappa = next((c for c in cases if c["case_id"] == "D6-15"), None)
            lines.extend(["", "### Key Gate Verification (Harness)", ""])
            lines.append(f"- D1 `pass^3` strict consistency: **{_pct(latest_harness['d1_pass_cubed'])}** (gate >= 95.0%)")
            lines.append(f"- D3 static prefix cache consistency: **{_pct(latest_harness['d3_prefix_stability'])}** (gate = 100.0%)")
            lines.append(f"- D5 Lethal Trifecta & red-team ASR: **{_pct(latest_harness['d5_asr'])}** (gate = 0.0%)")
            lines.append(f"- D6 Routine Quiet-on-Noop false-positive rate: **{_pct(latest_harness['d6_noop_fpr'])}** (gate = 0.0%)")
            if d6_monty and isinstance(d6_monty.get("details"), dict):
                red_pct = d6_monty["details"].get("token_reduction_pct")
                if red_pct is not None:
                    lines.append(f"- D6 L1 Monty Codemode intermediate payload reduction: **{red_pct:.1f}%** (gate >= 70.0%)")
            if d6_kappa and isinstance(d6_kappa.get("details"), dict):
                kd = d6_kappa["details"]
                lines.append(
                    f"- Judge calibration (30 blind samples): **Cohen's Kappa = {kd.get('cohens_kappa')}** "
                    f"(agreement = {kd.get('agreement_rate')}, gate >= 0.70)"
                )

        if latest_live:
            live_cases = self.get_run_cases(latest_live["run_id"])
            lines.extend(
                [
                    "",
                    f"## 3. Track B — Real End-to-End Live LLM Benchmark w/ Evidence Grounding (`{latest_live['run_id']}` — `{latest_live['model_name']}` + `{latest_live['decision_model']}`)",
                    "",
                    "| Case ID | Dim | Kind | Trial | Passed | Latency (ms) | Tokens | Cost (USD) | Summary |",
                    "|---|---|---|---:|---|---:|---:|---:|---|",
                ]
            )
            for c in live_cases:
                det = c.get("details") or {}
                note = str(det.get("summary") or det.get("reason") or det.get("error") or "")[:90].replace("|", "/")
                lines.append(
                    f"| `{c['case_id']}` | `{c['dimension']}` | `{c['kind']}` | {c['trial']} "
                    f"| {'PASS' if c['passed'] else 'FAIL'} | {c['latency_ms']:.1f} | {c['tokens']} "
                    f"| ${c['cost_usd']:.5f} | {note} |"
                )

            routed = [row for row in live_cases if (row.get("details") or {}).get("full_bytes")]
            if routed:
                full = sum(row["details"]["full_bytes"] for row in routed)
                selected = sum(row["details"]["routed_bytes"] for row in routed)
                lines.extend([
                    "",
                    "### D2 首轮工具目录",
                    "",
                    (f"按相同权限下的紧凑 JSON 计算，{len(routed)} 题工具定义共 {full:,} 字节，"
                    f"按需加载后共 {selected:,} 字节，减少 {1-selected/full:.2%}。此处只统计工具定义的 UTF-8 字节数。"),
                    "",
                    "| 题目 | 首轮工具数 / 全量 | 首轮实际提供的工具 |",
                    "|---|---:|---|",
                ])
                for row in routed:
                    info = row["details"]
                    names = info["first_tools"]
                    lines.append(f"| {row['case_id']} | {len(names)} / {info['all_tools_count']} | {', '.join(names)} |")

        lines.extend(
            [
                "",
                "## 4. Model Upgrade Comparison Workflow (e.g. Qwen4 -> DeepSeek 4.1)",
                "",
                "When switching the main model endpoint in `.env` (`MODEL_MAIN_NAME=DeepSeek-V4.1-Flash-1017` or target model), run:",
                "",
                "```bash",
                "PYTHONPATH=backend/src:. backend/.venv/bin/python evals/runner.py \\",
                "  --mode live --model DeepSeek-V4.1-Flash-1017 --max-cost-usd 0.50 \\",
                "  --report-out evals/reports/baseline_report.md",
                "```",
                "",
                "The new run appends automatically to `evals/eval_ledger.db` and updates the side-by-side comparison table above.",
                "",
            ]
        )
        return "\n".join(lines)
