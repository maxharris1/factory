#!/usr/bin/env python3
"""Run `tests.conftest.FAST_TEST_FILES` directly without collecting all 556 test files."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.conftest import FAST_TEST_FILES


def fast_test_paths(root: Path = ROOT) -> list[str]:
    return [f"tests/{name}" for name in sorted(FAST_TEST_FILES)]


def main(argv: list[str] | None = None) -> int:
    extra = list(sys.argv[1:] if argv is None else argv)
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-m",
        "fast",
        *extra,
        *fast_test_paths(ROOT),
    ]
    return subprocess.run(cmd, cwd=ROOT).returncode


if __name__ == "__main__":
    raise SystemExit(main())
