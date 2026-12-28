"""Run offline scenarios, optionally including real-model assistant scenarios."""

import argparse
import asyncio
import json
import logging
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from evals.product import GROUPS, ROOT, cases
from evals.product.grade import grade

LABELS = {"assistant": "日常助理", "boundary": "能力边界", "dialog": "主会话", "team": "复合查询"}
OFFLINE = ("boundary", "dialog", "team")


def offline(tmp):
    xml = tmp / "pytest.xml"
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "--tb=short",
        "--disable-warnings",
        f"--junitxml={xml}",
        *(str(ROOT / f"test_{g}.py") for g in OFFLINE),
    ]
    proc = subprocess.run(cmd, cwd=ROOT.parents[1], check=False)
    if not xml.is_file() or proc.returncode not in (0, 1):
        raise RuntimeError("Offline test collection or execution failed")
    results = {}
    for test in ElementTree.parse(xml).iter("testcase"):
        match = re.fullmatch(r"test_(?:boundary|personal_team|dialog)\[([BDT]\d{2})\]", test.attrib["name"])
        if not match or match[1] in results:
            raise RuntimeError("Unexpected or duplicate pytest item")
        results[match[1]] = {
            "passed": not any(test.find(tag) is not None for tag in ("skipped", "failure", "error"))
        }
    if set(results) != {r["id"] for g in OFFLINE for r in cases(g)}:
        raise RuntimeError("Incomplete offline run")
    return results


def score_live(raw, rows):
    results = {}
    for row in rows:
        key = row["id"]
        record = json.loads((raw / f"{key}.json").read_text())
        turns = record.get("turns", [])
        result = {
            "passed": False,
            "seconds": record["seconds"],
            "statuses": [turn["status"] for turn in turns],
            "tools": [[call["name"] for call in turn["calls"]] for turn in turns],
        }
        try:
            grade(row, record)
        except (AssertionError, KeyError, TypeError, ValueError, IndexError) as exc:
            result["failure"] = (
                str(exc) if isinstance(exc, AssertionError) and str(exc) else type(exc).__name__
            )
            print(key, result["failure"])
        else:
            result["passed"] = True
        results[key] = result
    return results


def report(out, data, results):
    rows = []
    lines = [
        "# Aegis-PA 产品场景评测",
        "",
        "同一场景的所有轮次都满足断言才计为通过。未执行的分组不进分母。",
        "",
        "| 分组 | 验证方式 | 单轮 | 多轮 | 输入轮数 | 通过 / 执行 |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for group, questions in data.items():
        count = len(questions)
        single = sum(len(q["turns"]) == 1 for q in questions)
        turns = sum(len(q["turns"]) for q in questions)
        passed = sum(results[q["id"]]["passed"] for q in questions)
        mode = "真实模型与隔离数据" if group == "assistant" else "本地业务流程"
        lines.append(
            f"| {LABELS[group]} | {mode} | {single} | {count - single} | {turns} | {passed} / {count} |"
        )
        for q in questions:
            rows.append(
                {
                    "id": q["id"],
                    "group": group,
                    "dimension": q["dimension"],
                    "turns": len(q["turns"]),
                    **results[q["id"]],
                }
            )
    total = len(rows)
    passed = sum(r["passed"] for r in rows)
    summary = {
        "total": total,
        "passed": passed,
        "multi_turn": sum(r["turns"] > 1 for r in rows),
        "turns": sum(r["turns"] for r in rows),
        "generated_at": datetime.now().astimezone().isoformat(),
        "cases": rows,
    }
    lines += [
        "",
        f"合计 **{passed}/{total}**，其中 {summary['multi_turn']} 个多轮场景，共 {summary['turns']} 轮输入。",
        "",
        ("真实模型组核对答复、实际调用和本地写入。其余分组核对路由、证据、权限、状态和副作用。"
        "所有私人数据与实时来源均为合成样本。审批操作通过本地接口执行。"),
        "",
        "## 逐题结果",
        "",
        "| 题号 | 检查项 | 轮数 | 结果 |",
        "| --- | --- | ---: | --- |",
    ]
    for row in rows:
        status = "通过" if row["passed"] else "未通过"
        lines.append(f"| {row['id']} | {row['dimension']} | {row['turns']} | {status} |")
    out.mkdir(parents=True, exist_ok=False)
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    (out / "summary.md").write_text("\n".join(lines) + "\n")
    print(f"{passed}/{total}  {out / 'summary.md'}")
    return passed == total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live", action="store_true", help="Also run 40 cases with the configured LLM"
    )
    parser.add_argument("--concurrency", type=int, default=4, choices=range(1, 7))
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT.parent / "reports" / f"product-{datetime.now():%Y%m%d-%H%M%S}",
    )
    args = parser.parse_args()
    if not __debug__ or sys.flags.optimize:
        parser.error("Assertions must be enabled")
    if args.out.exists():
        parser.error("Use a new report directory")
    data = {g: cases(g) for g in (GROUPS if args.live else OFFLINE)}
    prompts = [tuple(r["turns"]) for group in data.values() for r in group]
    if len(set(prompts)) != len(prompts):
        raise ValueError("Duplicate scenario")
    with TemporaryDirectory() as d:
        tmp = Path(d)
        results = offline(tmp)
        if args.live:
            from evals.product.live import collect

            logging.disable(logging.CRITICAL)
            asyncio.run(collect(tmp / "raw", [], args.concurrency))
            results.update(score_live(tmp / "raw", data["assistant"]))
        return 0 if report(args.out, data, results) else 1


if __name__ == "__main__":
    sys.exit(main())
