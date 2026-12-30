"""Probe an existing isolated profile's cloud composer without submitting anything."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.qa_runners import LaunchFailed
from lib.qa_runners.grok_cli_plan import ChildProfile, Refusal, child_env
from lib.qa_runners.grok_cli_send import SendCommand
from lib.qa_runners.grok_composer import check_composer, installed
from scripts.qa_cursor_once import DIGEST, profile_tag


def check(binary: Path, home: Path, grok_home: Path) -> str:
    if not installed():
        return "tmux-unavailable"
    if not binary.is_absolute() or not os.access(binary, os.X_OK):
        return "binary-unavailable"
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != DIGEST:
            return "binary-mismatch"
    profile = ChildProfile(home, grok_home)
    root = Path.cwd()
    env = child_env(profile, os.environ, checkout_cwd=root)
    if not profile_tag(profile) or isinstance(env, Refusal):
        return "profile-refused"
    try:
        return check_composer(SendCommand((str(binary),), str(root), dict(env), b""))
    except LaunchFailed as exc:
        category = str(exc)
        if category in (
            "grok-composer-prompt", "grok-composer-terminal", "grok-composer-ambiguous",
            "grok-composer-welcome-timeout", "grok-composer-cloud-timeout",
        ):
            return category
        return "composer-unconfirmed"


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("usage: qa_cursor_composer_check.py BINARY PROFILE_HOME GROK_HOME")
    try:
        status = check(*map(Path, sys.argv[1:]))
    except Exception:
        status = "composer-unconfirmed"
    print(status)
    sys.exit(0 if status == "composer-visible" else 2)
