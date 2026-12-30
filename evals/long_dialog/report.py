"""Publish the last complete or failed attempt per conversation and an audit trail for prior runs."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from evals.long_dialog import GROUPS, cases
from evals.long_dialog.journey_evidence import evidence_errors

LABELS = {
    "journeys": "行程与日常问答",
    "tasks": "插话与任务切换",
    "actions": "审批与反悔",
    "memory": "个人记忆与复合查询",
}
COUNTS = (
    "product_calls",
    "supplement_calls",
    "http_ok",
    "model_errors",
    "fallbacks",
    "interrupted",
)


def catalog():
    rows = {q["id"]: (group, q) for group in GROUPS for q in cases(group)}
    if (
        len(rows) != 100
        or len({tuple(x for x, _ in r["turns"]) for _, r in rows.values()}) != 100
    ):
        raise ValueError("Missing or duplicate conversations")
    return rows


def natural(q):
    return sum(not t.startswith("[工作台]") for t, _ in q["turns"])


def render_scenarios(rows):
    lines = [
        "# Aegis-PA 的 100 场长对话",
        "",
        (
            "共 673 轮自然语言输入。工作台的 38 次批准、拒绝、撤销或重试单独编号，不计入对话轮数。"
            "每行保留出题时的用户原话和验收预期。预期用于评估，模型实际答复不需要逐字相同。"
        ),
        "",
        "行程组使用[行程样本](travel.md)，记忆组使用[会议与承诺样本](world.md)。邮箱、地址、行程和报价均为虚构数据。",
        "",
        "| 题号 | 场景 | 对话数 | 用户轮次 | 工作台操作 |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for g in GROUPS:
        selected = [r for group, r in rows.values() if group == g]
        turns = sum(natural(r) for r in selected)
        clicks = sum(len(r["turns"]) for r in selected) - turns
        lines.append(
            f"| {selected[0]['id']} 至 {selected[-1]['id']} | [{LABELS[g]}]({g}.jsonl) | {len(selected)} | {turns} | {clicks} |"
        )
    for key, (group, row) in rows.items():
        if key.endswith("01"):
            lines.extend(["", "## " + LABELS[group]])
        lines.extend(
            [
                "",
                f"### {key}　{row['title']}（{natural(row)} 轮）",
                "",
                row["given"],
                "",
                "| 轮次 | 用户原话或操作 | 验收预期 |",
                "| --- | --- | --- |",
            ]
        )
        n = clicks = 0
        for prompt, expected in row["turns"]:
            if prompt.startswith("[工作台]"):
                clicks += 1
                label = "操作 " + str(clicks)
                prompt = prompt.removeprefix("[工作台]")
            else:
                n += 1
                label = str(n)
            lines.append(f"| {label} | {prompt} | {expected} |")
    return "\n".join(lines) + "\n"


def audit_record(record, group, row):
    if record.get("id") != row["id"] or record["group"] != group:
        raise ValueError("Wrong conversation")
    if record.get("replay"):
        raise ValueError("A judge replay is not a fresh product execution")
    error = record.get("exception")
    if "seconds" not in record:
        if record["passed"]:
            raise ValueError("Cannot pass a run which has not finished")
        error = error or "IncompleteAttempt"
    prod, judge = record["product"], record.get("review", {})
    steps = record.get("turns", [])
    grades = record.get("grades", [])
    failed = set(map(int, record.get("errors", {})))
    if group == "journeys":
        failed.update(map(int, evidence_errors(row["id"], steps)))
        failed.update(
            n
            for n, item in enumerate(steps, 1)
            if item.get("status") != "completed" or not item.get("answer", "").strip()
        )
        if (
            record["passed"]
            and sum(t["product_calls"] for t in steps) != prod["product_calls"]
        ):
            raise ValueError("Journey response count differs from per-turn receipts")
    elif group == "actions":
        failed.update(
            n
            for n, item in enumerate(steps, 1)
            if "email_draft" in item.get("tools", [])
        )
    elif group == "tasks":
        from evals.long_dialog.tasks import check_delivery

        for n, item in enumerate(steps, 1):
            checked = dict(item, issues=[])
            check_delivery(row["id"], n, checked)
            if checked["issues"]:
                failed.add(n)
    elif group == "memory":
        from evals.long_dialog.memory import factual_checks

        for n, item in enumerate(steps, 1):
            if factual_checks(row["id"], n, item["answer"], item["tools"]):
                failed.add(n)
    failed.update(
        n
        for n, item in enumerate(steps, 1)
        if item.get("issues") or not item.get("status")
    )
    failed.update(n for n, value in enumerate(grades, 1) if value != "OK")
    if record["passed"] and (
        len(steps) != len(row["turns"]) or len(steps) != len(grades)
    ):
        raise ValueError("Missing turn or grade")
    if record["passed"]:
        for m, kind in ((prod, "product_calls"), (judge, "supplement_calls")):
            if (
                not 0 < m.get(kind, 0) <= m.get("http_ok", 0)
                or sum(m["tiers"].values())
                != m["product_calls"] + m["supplement_calls"]
            ):
                raise ValueError("Unverified model response")
    return {
        "id": row["id"],
        "group": group,
        "title": row["title"],
        "user_turns": natural(row),
        "actions": len(row["turns"]) - natural(row),
        "recorded_steps": len(steps),
        "passed": bool(record["passed"] and not failed and not error),
        "failed_steps": sorted(failed),
        "exception": error,
        "started": record["started"],
        "seconds": record.get("seconds"),
        "main_only": record["main_only"],
        "product": {
            k: prod.get(k) for k in (*COUNTS, "http_errors", "tiers", "error_types")
        },
        "review": {
            k: judge.get(k) for k in (*COUNTS, "http_errors", "tiers", "error_types")
        }
        if judge
        else {},
        "statuses": [t["status"] for t in steps],
        "tools": [
            [
                v
                for v in t.get("tools", [])
                if isinstance(v, str) and re.fullmatch(r"[a-z_][a-z_0-9]{0,49}", v)
            ]
            for t in steps
        ],
    }


def summarize(batches):
    rows = catalog()
    runs = {}
    for batch in batches:
        if not batch.is_dir() or not re.fullmatch(r"[A-Za-z0-9_-]+", batch.name):
            raise ValueError("Use a locally named results directory")
        for path in sorted(batch.glob("???.json")):
            group, row = rows[path.stem]
            item = audit_record(json.loads(path.read_text()), group, row)
            item["batch"] = batch.name
            runs.setdefault(path.stem, []).append(item)
    if set(rows) != set(runs):
        raise ValueError(f"Missing ids {sorted(set(rows) - set(runs))}")
    latest, previous = [], []
    for key in rows:
        attempts = sorted(runs[key], key=lambda r: datetime.fromisoformat(r["started"]))
        if len({r["started"] for r in attempts}) != len(attempts):
            raise ValueError("Duplicate attempt")
        latest.append(attempts[-1])
        previous.extend(attempts[:-1])
    return latest, previous


def metrics(results):
    counts = Counter()
    for r in results:
        counts.update(
            {
                "cases": 1,
                "passed": int(r["passed"]),
                "turns": r["user_turns"],
                "actions": r["actions"],
            }
        )
        for source in ("product", "review"):
            m = r[source]
            counts.update({k: m.get(k, 0) for k in COUNTS})
            counts["http_errors"] += sum(m.get("http_errors", {}).values())
    return dict(counts)


def write_report(out, runs):
    latest, previous = summarize(runs)
    total = metrics(latest)
    first = {r["id"]: r for r in reversed(previous + latest)}
    initial = list(first.values())
    summary = {
        "counts": total,
        "attempts": len(latest) + len(previous),
        "first_attempt_passed": sum(r["passed"] for r in initial),
        "groups": {g: metrics([r for r in latest if r["group"] == g]) for g in GROUPS},
        "cases": latest,
    }
    lines = [
        "# 长对话逐场结果",
        "",
        (
            "每场取最后一次从首轮开始的执行，保留此前完整或失败的运行记录。不会拼接同场不同版本的单轮答案。"
            "每场都要求产品和独立评审分别拿到真实模型回执，工作台操作按本地真实状态核验。"
        ),
        "",
        f"共通过 **{total['passed']}/{total['cases']}** 场。累计 {total['turns']} 轮用户输入，另有 {total['actions']} 次工作台操作。",
        "",
        (
            f"最早一次记录中，{sum(r['passed'] for r in initial)} 场通过当前核验。共记录 {len(previous) + len(latest)} 次执行，含未完成的尝试。"
            "可查看[此前的执行记录](previous.json)与[逐场统计](summary.json)。"
        ),
        "",
        "| 题号 | 测试重点 | 用户轮次 | 操作 | 产品响应 | 评审响应 | 执行批次 | 结果 |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for item in latest:
        lines.append(
            f"| {item['id']} | {item['title']} | {item['user_turns']} | {item['actions']} | {item['product']['product_calls']} | {item['review'].get('supplement_calls', 0)} | {item['batch']} | {'通过' if item['passed'] else '未通过'} |"
        )
    out.mkdir(parents=True, exist_ok=False)
    for name, data in (("summary", summary), ("previous", previous)):
        (out / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        )
    (out / "summary.md").write_text("\n".join(lines) + "\n")
    print(total)
    return total["passed"] == total["cases"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("batches", nargs="+", type=Path)
    args = parser.parse_args()
    raise SystemExit(0 if write_report(args.out, args.batches) else 1)
