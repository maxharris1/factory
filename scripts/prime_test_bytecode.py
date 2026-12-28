#!/usr/bin/env python3
"""Write pytest's rewritten bytecode for a shard before xdist starts.

On a fresh checkout every xdist worker rewrites and compiles all of its shard's
test files itself, so four workers do the same work four times. This splits the
files between processes that only collect; the workers then load the .pyc files.

Takes the output of `scripts/shard_files.py --pytest-args` on argv. Always exits
0: a file that does not import fails the real run, with its report.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKERS = 4


def files_in(pytest_args: list[str]) -> list[str]:
    names = (arg.removeprefix("--only-file=") for arg in pytest_args)
    return sorted({name for name in names if name.endswith(".py") and not name.startswith("-")})


def partition(files: list[str], n: int, root: Path) -> list[list[str]]:
    sizes = {rel: (root / rel).stat().st_size for rel in files if (root / rel).is_file()}
    parts: list[list[str]] = [[] for _ in range(n)]
    loads = [0] * n
    for rel in sorted(sizes, key=lambda rel: (-sizes[rel], rel)):
        target = loads.index(min(loads))
        parts[target].append(rel)
        loads[target] += sizes[rel]
    return [part for part in parts if part]


def main(argv: list[str] | None = None) -> int:
    files = files_in(sys.argv[1:] if argv is None else argv)
    command = [sys.executable, "-m", "pytest", "--collect-only", "-qq", "-p", "no:cacheprovider"]
    running = [
        subprocess.Popen([*command, *part], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for part in partition(files, WORKERS, ROOT)
    ]
    codes = [process.wait() for process in running]
    print(f"Primed bytecode for {len(files)} test files (collection exit codes: {codes})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
