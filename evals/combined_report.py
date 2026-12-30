"""Audit exactly one complete evaluation. Never search other directories or merge attempts."""

import argparse
import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from evals import product
from evals.combined import JOBS, ROOT, catalog, digest, hashes, write
from evals.long_dialog.report import LABELS as LONG_LABELS
from evals.long_dialog.report import audit_record
from evals.product.__main__ import LABELS as SHORT_LABELS

LABELS = {**SHORT_LABELS, **LONG_LABELS}
COUNTERS = (
    "product_calls",
    "supplement_calls",
    "model_errors",
    "fallbacks",
    "interrupted",
    "http_ok",
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def check_receipt(source):
    require(
        all(type(source.get(k)) is int and source[k] >= 0 for k in COUNTERS),
        "Invalid meter",
    )
    total = source["product_calls"] + source["supplement_calls"]
    require(
        0 < total <= source["http_ok"] and total == sum(source["tiers"].values()),
        "Missing verified response",
    )


def check_identity(result, key, meta):
    for name in ("batch", "version", "main_only"):
        require(result.get(name) == meta[name], f"{key}: mixed or missing {name}")
    require(
        not result.get("replay") and result.get("id") == key,
        f"{key}: replay or wrong ID",
    )
    start = datetime.fromisoformat(result["started"])
    require(
        datetime.fromisoformat(meta["started"])
        <= start
        <= datetime.fromisoformat(meta["ended"]),
        f"{key}: inconsistent start time",
    )
    require(
        isinstance(result.get("seconds"), (int, float)) and result["seconds"] > 0,
        f"{key}: incomplete attempt",
    )


def grade_case(meta, group, row, path):
    key = row["id"]
    raw = path.read_bytes()
    r = json.loads(raw)
    check_identity(r, key, meta)
    counts = Counter()
    old = group in product.GROUPS
    if old:
        statuses = r.get("statuses", [])
        tools = r.get("tools", [])
        passed = r["passed"] and not r.get("failure")
        failed = []
        user_turns = len(row["turns"])
        sources = [r]
        if passed:
            require(
                len(statuses) == user_turns and all(statuses), f"{key}: missing status"
            )
            require(
                r["product_calls"] or not r["model_errors"],
                f"{key}: failed product request",
            )
    else:
        audited = audit_record(r, group, row)
        passed = audited["passed"]
        failed = audited["failed_steps"]
        statuses = audited["statuses"]
        tools = audited["tools"]
        user_turns = audited["user_turns"]
        sources = [r["product"], r.get("review", {})]
        if passed:
            require(
                r["product"]["supplement_calls"] == 0
                and r["review"]["product_calls"] == 0,
                "Role mismatch",
            )
    for source in sources:
        if passed:
            check_receipt(source)
        counts.update({k: source.get(k, 0) for k in COUNTERS})
        counts["http_errors"] += sum(source.get("http_errors", {}).values())
    require(
        all(isinstance(x, str) and re.fullmatch(r"[\w -]{1,64}", x) for x in statuses),
        f"{key}: invalid status",
    )
    return {
        "id": key,
        "group": group,
        "batch": r["batch"],
        "version": r["version"],
        "started": r["started"],
        "seconds": r["seconds"],
        "passed": passed,
        "failed_steps": failed,
        "user_turns": user_turns,
        "workbench_actions": len(row["turns"]) - user_turns,
        "statuses": statuses,
        "tools": [
            [
                v
                for v in t
                if isinstance(v, str) and re.fullmatch(r"[a-z][a-z_0-9]{0,49}", v)
            ]
            for t in tools
        ],
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
        **dict(counts),
    }


def metrics(records):
    attr = ("user_turns", "workbench_actions", *COUNTERS, "http_errors")
    return {
        "total": len(records),
        "passed": sum(bool(r["passed"]) for r in records),
        "product_direct": sum(r["product_calls"] > 0 for r in records),
        "verified": sum(
            r["product_calls"] + r["supplement_calls"] > 0 for r in records
        ),
        **{k: sum(r[k] for r in records) for k in attr},
    }


def inspect(folder):
    meta = json.loads((folder / "run.json").read_text())
    files = json.loads((folder / "files.json").read_text())
    require(
        set(meta.get("exits", {})) == set(meta["jobs"]) == set(JOBS),
        "All processes must finish",
    )
    require(
        meta["unchanged"]
        and digest(files) == meta["version"]
        and hashes(ROOT) == files,
        "Version mismatch",
    )
    groups = catalog()
    require(
        meta["ids"] == [r["id"] for rows in groups.values() for r in rows],
        "Wrong suite",
    )
    found = {
        str(p.relative_to(folder))
        for name in JOBS
        for p in (folder / name).glob("*.json")
    }
    required = {
        f"{'product' if group in product.GROUPS else group}/{row['id']}.json"
        for group, rows in groups.items()
        for row in rows
    }
    require(found == required and len(found) == 228, "Missing or extra records")
    records = []
    for group, rows in groups.items():
        sub = folder / ("product" if group in product.GROUPS else group)
        records.extend(
            grade_case(meta, group, row, sub / (row["id"] + ".json")) for row in rows
        )
    overall = metrics(records)
    require(
        overall["user_turns"] == 867 and overall["workbench_actions"] == 38,
        "Unexpected step count",
    )
    success = overall["passed"] == overall["verified"] == 228 and not any(
        meta["exits"].values()
    )
    return {
        "run": meta,
        "success": success,
        "overall": overall,
        "groups": {g: metrics([r for r in records if r["group"] == g]) for g in groups},
        "supplement_only": [
            r["id"] for r in records if not r["product_calls"] and r["supplement_calls"]
        ],
        "failed": [r["id"] for r in records if not r["passed"]],
        "cases": records,
    }


def markdown(data):
    meta = data["run"]
    summary = data["overall"]
    lines = [
        "# Aegis-PA 228 场单批实测",
        "",
        f"**{summary['passed']}/228** 场通过。批次 `{meta['batch']}`，源码及评测文件摘要 `{meta['version']}`。",
        "",
        f"开始于 {meta['started']}，结束于 {meta['ended']}。共 867 轮自然语言输入，另有 38 次长对话工作台操作。",
        "",
        "| 分组 | 通过 | 用户输入 | 工作台操作 | 产品响应 | 独立检查响应 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for g, m in data["groups"].items():
        lines.append(
            f"| {LABELS[g]} | {m['passed']}/{m['total']} | {m['user_turns']} | {m['workbench_actions']} | {m['product_calls']} | {m['supplement_calls']} |"
        )
    lines.extend(
        [
            "",
            (
                f"真实产品模型响应 {summary['product_calls']} 次，独立模型检查响应 {summary['supplement_calls']} 次。"
                f"其中 {summary['product_direct']} 场有产品模型直接响应。另有 {len(data['supplement_only'])} 场仅在独立检查环节获得模型响应。"
            ),
            "",
            "仅独立检查的场景为 " + ("、".join(data["supplement_only"]) or "无") + "。",
            "",
            (
                "同一批次只执行每场一次。每场对话都要通过原有断言，长对话还需通过逐步语义评审和程序复核。"
                "工具数据采用隔离样本。检查会话不参与产品决策，也不代替失败的产品回答。"
            ),
            "",
            "| 编号 | 用户轮次 | 工作台操作 | 产品响应 | 独立检查响应 | 结果 |",
            "| --- | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for row in data["cases"]:
        lines.append(
            f"| {row['id']} | {row['user_turns']} | {row['workbench_actions']} | {row['product_calls']} | {row['supplement_calls']} | {'通过' if row['passed'] else '失败'} |"
        )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("--out", type=Path)
    req = p.parse_args()
    result = inspect(req.folder)
    if req.out:
        req.out.mkdir(parents=True, exist_ok=False)
        write(req.out / "summary.json", result)
        write(
            req.out / "files.json", json.loads((req.folder / "files.json").read_text())
        )
        (req.out / "summary.md").write_text(markdown(result))
    print(result["overall"], result["failed"])
    raise SystemExit(0 if result["success"] else 1)
