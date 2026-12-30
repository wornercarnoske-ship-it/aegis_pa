"""Frozen, product-first user journeys. Each step has its own acceptance criterion."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
GROUPS = {
    "journeys": ("J", 30),
    "tasks": ("P", 25),
    "actions": ("W", 25),
    "memory": ("M", 20),
}


def cases(group):
    for entry in (ROOT / "SHA256SUMS").read_text().splitlines():
        expected, name = entry.split()
        if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"Frozen input changed: {name}")
    prefix, count = GROUPS[group]
    rows = [
        json.loads(line) for line in (ROOT / f"{group}.jsonl").read_text().splitlines()
    ]
    if len(rows) != count:
        raise ValueError("Incomplete suite")
    for i, row in enumerate(rows, 1):
        if row["id"] != f"{prefix}{i:02}" or not row["title"] or not row["given"]:
            raise ValueError("Invalid case")
        if sum(not q.startswith("[工作台]") for q, _ in row["turns"]) < 5:
            raise ValueError("Short dialogue")
        if not all(q and expected for q, expected in row["turns"]):
            raise ValueError("Missing acceptance criterion")
    return rows
