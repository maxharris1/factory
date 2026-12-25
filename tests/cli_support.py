"""Run an `orch` command inside the test process, so a test skips the second or more a new one spends importing."""

from __future__ import annotations

import contextlib
import io
import subprocess
from pathlib import Path

from lib import cli

ROOT = Path(__file__).resolve().parents[1]


def run_orch(args: list[str]) -> subprocess.CompletedProcess[str]:
    """The exit code and output `bin/orch ARGS` gives when started from the checkout root."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.chdir(ROOT), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(args)
    return subprocess.CompletedProcess(["orch", *args], code, stdout.getvalue(), stderr.getvalue())
