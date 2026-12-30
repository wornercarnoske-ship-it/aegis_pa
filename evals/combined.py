"""Run all 228 real-model conversations once, in fresh processes on one source snapshot."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event

from evals import long_dialog, product

ROOT = Path(__file__).resolve().parents[1]
JOBS = {"product": 4, "journeys": 4, "tasks": 4, "actions": 4, "memory": 3}
GROUP_COUNT = len(JOBS)
SOURCES = (
    "backend/src",
    "backend/tests",
    "evals/product",
    "evals/long_dialog",
    "skills",
)
FILES = (
    "evals/__init__.py",
    "evals/combined.py",
    "evals/combined_report.py",
    "workspace/AGENTS.md",
    "workspace/kb/halliday_product_faq.json",
    "docker-compose.yml",
    "backend/pyproject.toml",
)


def now():
    return datetime.now().astimezone().isoformat()


def catalog():
    groups = {k: product.cases(k) for k in product.GROUPS}
    groups.update({k: long_dialog.cases(k) for k in long_dialog.GROUPS})
    ids = [r["id"] for g in groups.values() for r in g]
    if [len(g) for g in groups.values()] != [40, 32, 30, 26, 30, 25, 25, 20] or len(
        set(ids)
    ) != 228:
        raise ValueError("Unexpected scenario catalog")
    return groups


def hashes(root):
    files = [root / item for item in FILES]
    for folder in SOURCES:
        files += [
            p
            for p in (root / folder).rglob("*")
            if p.is_file()
            and p.suffix
            in {
                ".py",
                ".jsonl",
                ".json",
                ".toml",
                ".yaml",
                ".yml",
                ".md",
                ".txt",
                ".j2",
                ".sql",
            }
            and not any(s.startswith(".") for s in p.relative_to(root).parts)
        ]
        if (root / folder / "SHA256SUMS").exists():
            files.append(root / folder / "SHA256SUMS")
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(files)
    }


def digest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def write(path, record):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def run_groups(jobs, parallel_groups, execute):
    """Limit entire suite processes before their case and user deadlines start."""
    stopped = Event()

    def run(group):
        if stopped.is_set():
            return -1
        code = execute(group, jobs[group])
        if code < 0:
            stopped.set()
        return code

    with ThreadPoolExecutor(max_workers=parallel_groups) as pool:
        return dict(zip(jobs, pool.map(run, jobs), strict=True))


def batch(out, jobs, configured=False, parallel_groups=GROUP_COUNT):
    if not __debug__:
        raise RuntimeError("Cannot evaluate without assertions")
    groups = catalog()
    out = out.resolve()
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    files = hashes(ROOT)
    meta = {
        "batch": uuid.uuid4().hex,
        "version": digest(files),
        "started": now(),
        "main_only": not configured,
        "jobs": jobs,
        "parallel_groups": parallel_groups,
        "ids": [r["id"] for g in groups.values() for r in g],
    }
    write(out / "files.json", files)
    write(out / "run.json", meta)
    print(meta["batch"], meta["version"], flush=True)
    with tempfile.TemporaryDirectory(prefix="aegis-source-") as folder:
        snapshot = Path(folder)
        for name in files:
            (snapshot / name).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / name, snapshot / name)
        if (ROOT / ".env").is_file():
            (snapshot / ".env").symlink_to(ROOT / ".env")
        if hashes(snapshot) != files:
            raise RuntimeError("Source changed during snapshot")
        env = dict(
            os.environ,
            PYTHONPATH=os.pathsep.join([str(snapshot / "backend/src"), str(snapshot)]),
            PYTHONDONTWRITEBYTECODE="1",
            AEGIS_EVAL_BATCH=meta["batch"],
            AEGIS_EVAL_VERSION=meta["version"],
        )
        (out / "diagnostics").mkdir(mode=0o700)
        env["AEGIS_EVAL_DIAGNOSTICS"] = str(out / "diagnostics")

        def execute(group, limit):
            if group == "product":
                args = ["evals.product.model_run", str(out / group)]
                if not configured:
                    args.append("--main-only")
            else:
                args = ["evals.long_dialog", group, "--out", str(out / group)]
                if configured:
                    args.append("--configured")
            with (out / (group + ".log")).open("x") as log:
                return subprocess.run(
                    [sys.executable, "-m", *args, "--concurrency", str(limit)],
                    cwd=snapshot,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                ).returncode

        meta["exits"] = run_groups(jobs, parallel_groups, execute)
        meta["unchanged"] = hashes(snapshot) == files and hashes(ROOT) == files
        meta["ended"] = now()
        write(out / "run.json", meta)
    print(meta["exits"], "unchanged", meta["unchanged"], flush=True)
    return meta["unchanged"] and not any(meta["exits"].values())


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--configured", action="store_true")
    p.add_argument(
        "--parallel-groups",
        type=int,
        default=len(JOBS),
        choices=range(1, len(JOBS) + 1),
    )
    for g, num in JOBS.items():
        p.add_argument("--" + g, type=int, default=num, choices=range(1, 7))
    options = p.parse_args()
    raise SystemExit(
        0
        if batch(
            options.out,
            {g: getattr(options, g) for g in JOBS},
            options.configured,
            options.parallel_groups,
        )
        else 1
    )
