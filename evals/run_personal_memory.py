"""Run the direct memory corpus in isolated workbenches. No live accounts or external models."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TESTS = (
    "test_profile_dreaming",
    "test_personal_notes",
    "test_personal_notes_eval",
    "test_meeting_history_eval",
    "test_direct_memory",
    "test_direct_history_privacy",
    "test_qwen_memory_guards",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("rounds must be positive")
    for dataset in ("profile_dreaming", "personal_notes", "meeting_history"):
        records = [
            json.loads(line)
            for line in (ROOT / "evals" / f"{dataset}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        if not records or len({case["id"] for case in records}) != len(records):
            raise ValueError(f"Empty dataset or duplicate case in {dataset}")
        turns = sum(len(case["turns"]) if "turns" in case else 1 for case in records)
        print(f"{dataset}  {len(records)} cases, {turns} utterances", flush=True)
    for index in range(1, args.rounds + 1):
        print(f"Round {index}/{args.rounds}", flush=True)
        with tempfile.TemporaryDirectory(prefix="pa-memory-") as tmp:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "--tb=short",
                    "--show-capture=no",
                    "-p",
                    "no:cacheprovider",
                    "--basetemp",
                    str(Path(tmp) / "workbenches"),
                    *(f"backend/tests/{name}.py" for name in TESTS),
                ],
                cwd=ROOT,
                env={
                    **os.environ,
                    "PYTHONPATH": os.pathsep.join(
                        (str(ROOT), str(ROOT / "backend/src"))
                    ),
                    "PYTEST_ADDOPTS": "",
                },
                check=True,
            )


if __name__ == "__main__":
    main()
