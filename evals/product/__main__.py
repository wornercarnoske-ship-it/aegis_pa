"""Run the product scenarios offline or with a real model in every case."""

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

LABELS = {
    "assistant": "日常助理",
    "boundary": "能力边界",
    "dialog": "主会话",
    "team": "复合查询",
}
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
        match = re.fullmatch(
            r"test_(?:boundary|personal_team|dialog)\[([BDT]\d{2})\]",
            test.attrib["name"],
        )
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


def report(out, data, results, *, live=False, main_only=False):
    if set(results) != {q["id"] for group in data.values() for q in group}:
        raise ValueError("Incomplete run")
    if live:
        for result in results.values():
            n = result["product_calls"] + result["supplement_calls"]
            if result["passed"] and not (0 < n <= result["http_ok"]):
                raise ValueError("Missing model receipt")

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
        mode = "真实模型与隔离数据" if live or group == "assistant" else "本地业务流程"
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
                    **{k: v for k, v in results[q["id"]].items() if k != "reason"},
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
    ]
    if live:
        receipts = sum(bool(r["product_calls"] + r["supplement_calls"]) for r in rows)
        native = sum(bool(r["product_calls"]) for r in rows)
        separate = [r["id"] for r in rows if not r["product_calls"] and r["supplement_calls"]]
        counts = {
            key: sum(r[key] for r in rows)
            for key in (
                "product_calls",
                "supplement_calls",
                "http_ok",
                "model_errors",
                "fallbacks",
                "interrupted",
            )
        }
        http_errors = sum(sum(r["http_errors"].values()) for r in rows)
        summary["model"] = {
            "http_errors": http_errors,
            "main_only": main_only,
            "cases_with_receipts": receipts,
            "product_cases": native,
            "supplement_only": separate,
            **counts,
        }
        lines += [
            "主模型同时承担快速路由与生成。" if main_only else "使用环境配置的主模型与快速模型。",
            "",
            (
                f"**{receipts}/{total}** 题有真实模型回执。{native} 题由产品直接调用模型，"
                f"{len(separate)} 题仅在独立检查中调用模型。"
            ),
            "",
            (
                f"产品收到 {counts['product_calls']} 次有效模型响应，独立检查收到 {counts['supplement_calls']} 次。"
                f"模型服务返回 HTTP 2xx 共 {counts['http_ok']} 次。"
                f"HTTP 非成功响应 {http_errors} 次，路由抛错 {counts['model_errors']} 次，"
                f"中断或到时取消 {counts['interrupted']} 次，使用备用端点 {counts['fallbacks']} 次。"
            ),
            "",
            (
                "有效响应必须同时有本次请求的 HTTP 成功回执和非空文本或工具调用。"
                "产品的权限拦截、取消与缺证分支保留原有行为。"
                "独立检查只验证模型能否理解用户意图或解释实际状态，不参与产品决策。"
                "部分多轮题同时包含两类调用。"
            ),
            "",
            "仅独立检查调用模型的题号为 " + ("、".join(separate) or "无") + "。",
            "",
            (
                "邮箱、日历、会议和外部数据使用隔离样本。审批在本地执行。"
                "复合查询使用 90 秒功能测试上限，耗时包含排队，不代表线上时延。"
            ),
            "",
            "## 逐题结果",
            "",
            "| 题号 | 检查项 | 轮数 | 产品响应 | 独立检查响应 | 路由抛错 | 结果 |",
            "| --- | --- | ---: | ---: | ---: | ---: | --- |",
        ]
    else:
        lines += [
            (
                "本地业务流程核对路由、证据、权限、状态和副作用。"
                "所有私人数据与实时来源均为合成样本。审批操作通过本地接口执行。"
            ),
            "",
            "## 逐题结果",
            "",
            "| 题号 | 检查项 | 轮数 | 结果 |",
            "| --- | --- | ---: | --- |",
        ]
    for row in rows:
        status = "通过" if row["passed"] else "未通过"
        extra = (
            f" {row['product_calls']} | {row['supplement_calls']} | {row['model_errors']} |"
            if live
            else ""
        )
        lines.append(f"| {row['id']} | {row['dimension']} | {row['turns']} |{extra} {status} |")
    out.mkdir(parents=True, exist_ok=False)
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    (out / "summary.md").write_text("\n".join(lines) + "\n")
    print(f"{passed}/{total}  {out / 'summary.md'}")
    return passed == total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--live", action="store_true", help="Use the configured model in all 128 cases"
    )
    mode.add_argument("--mixed", action="store_true", help="88 offline cases and 40 model cases")
    parser.add_argument(
        "--main-only", action="store_true", help="Use the main model for both tiers during --live"
    )
    parser.add_argument("--concurrency", type=int, default=4, choices=range(1, 7))
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT.parent / "reports" / f"product-{datetime.now():%Y%m%d-%H%M%S}",
    )
    args = parser.parse_args()
    if args.main_only and not args.live:
        parser.error("--main-only requires --live")
    if not __debug__ or sys.flags.optimize:
        parser.error("Assertions must be enabled")
    if args.out.exists():
        parser.error("Use a new report directory")
    data = {g: cases(g) for g in (GROUPS if args.live or args.mixed else OFFLINE)}
    prompts = [tuple(r["turns"]) for group in data.values() for r in group]
    if len(set(prompts)) != len(prompts):
        raise ValueError("Duplicate scenario")
    with TemporaryDirectory() as d:
        tmp = Path(d)
        if args.live:
            from evals.product.model_run import run

            logging.disable(logging.CRITICAL)
            rows = [r for group in data.values() for r in group]
            results = asyncio.run(
                run(rows, tmp / "raw", args.concurrency, main_only=args.main_only)
            )
        else:
            results = offline(tmp)
        if args.mixed:
            from evals.product.live import collect

            logging.disable(logging.CRITICAL)
            asyncio.run(collect(tmp / "raw", [], args.concurrency))
            results.update(score_live(tmp / "raw", data["assistant"]))
        return 0 if report(args.out, data, results, live=args.live, main_only=args.main_only) else 1


if __name__ == "__main__":
    sys.exit(main())
