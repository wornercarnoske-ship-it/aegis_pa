"""Product-first scenarios. Keep prompts and acceptance criteria independent of adapters."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
GROUPS = {"assistant": "A", "boundary": "B", "dialog": "D", "team": "T"}


def cases(group: str) -> list[dict]:
    prefix = GROUPS[group]
    path = ROOT / f"{group}.jsonl"
    hashes = {
        name: digest
        for digest, name in (
            line.split() for line in (ROOT / "SHA256SUMS").read_text().splitlines()
        )
    }
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != hashes[path.name]:
        raise ValueError(f"Scenario file changed since review: {path.name}")
    rows = [json.loads(line) for line in raw.splitlines()]
    for i, row in enumerate(rows, 1):
        if row["id"] != f"{prefix}{i:02}" or not row["dimension"] or not row["expect"]:
            raise ValueError(f"Invalid scenario metadata in {path.name} line {i}")
        if (
            not isinstance(row["turns"], list)
            or not row["turns"]
            or not all(isinstance(t, str) and t.strip() for t in row["turns"])
        ):
            raise ValueError(f"Invalid user turns in {path.name} line {i}")
    return rows
