from __future__ import annotations

import argparse
import hashlib
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "evals/reports/source.sha256"
SCOPE = (
    "backend/src",
    "backend/tests",
    "backend/pyproject.toml",
    "backend/uv.lock",
    "frontend/src",
    "frontend/index.html",
    "frontend/package.json",
    "frontend/package-lock.json",
    "frontend/tsconfig.json",
    "frontend/vite.config.ts",
    "evals",
    ":(exclude)evals/reports",
    ":(exclude)*.md",
)


def files(*args: str) -> list[str]:
    raw = subprocess.check_output(
        ["git", "ls-files", "-z", *args, "--", *SCOPE], cwd=ROOT
    )
    return sorted(set(name.decode() for name in raw.split(b"\0") if name))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="校验受版本控制的源码、测试、数据集与构建文件"
    )
    parser.add_argument(
        "--write", action="store_true", help="为已暂存、已验证的版本更新清单"
    )
    args = parser.parse_args()
    dirty = files("--modified", "--others", "--exclude-standard")
    if dirty:
        raise SystemExit("存在未暂存或未跟踪的文件，请先核对版本\n" + "\n".join(dirty))
    paths = files("--cached")
    lines = []
    for name in paths:
        path = ROOT / name
        if path.is_symlink() or not path.is_file() or any(c in name for c in "\r\n\\"):
            raise SystemExit(f"清单不支持此路径 {name!r}")
        lines.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}\n")
    data = "".join(lines).encode()
    if args.write:
        MANIFEST.write_bytes(data)
    elif not MANIFEST.is_file() or data != MANIFEST.read_bytes():
        raise SystemExit("源码清单与当前文件集合或内容不符")
    print(f"{len(paths)} files  SHA-256 {hashlib.sha256(data).hexdigest()}")


if __name__ == "__main__":
    main()
