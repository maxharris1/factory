"""A separately authorized fixed browser control via the 2.0.25 cloud composer."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import time

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.qa_runners import LaunchFailed, grok_composer as composer
from lib.qa_runners.grok_cli_plan import ChildProfile, Refusal, child_env
from lib.qa_runners.grok_cli_send import SendCommand
from scripts import qa_cursor_once as control
from scripts import qa_cursor_subscription as pilot

HEAD = "9845b22cf4d7300cb8c10e3818019da7cfaa81f5"
BRANCH = "cursor-control-receipts"


def _previous(old: Path, packet: dict) -> bool:
    # A local failure is only a prerequisite. The operator must independently
    # reconcile the hosted account and billing before authorizing this control.
    original = json.loads((old / "plan.json").read_bytes(), object_pairs_hook=pilot._unique)
    result = json.loads((old / "exit.json").read_bytes(), object_pairs_hook=pilot._unique)
    return (type(result["local_exit"]) is int and result["local_exit"] == 1
            and (old / "reply.json").read_bytes() == b""
            and original["account"] == packet["account"] and original["head"] == HEAD)


def run(packet: dict, binary: Path, home: Path, grok_home: Path, root: Path,
        operator: Path, *, submit: bool) -> str:
    old = operator / ".factory-cursor-browser-once"
    state = operator / ".factory-cursor-composer-once"
    profile = ChildProfile(home, grok_home)
    env = child_env(profile, os.environ, checkout_cwd=root)
    if isinstance(env, Refusal) or not composer.installed():
        return "environment-refused"
    if state.exists():
        return "already-reserved"

    def check() -> None:
        selected = pilot.select(packet, int(time.time()))
        if (selected.model != control.MODEL or selected.transport != "direct-cli"
                or packet["cli"].get("monitor_only") is not True
                or packet["ranking"] != [control.MODEL] or packet["head"] != HEAD
                or packet["checkout"]["branch"] != BRANCH or not _previous(old, packet)
                or control.profile_tag(profile) != packet["account"]
                or not binary.is_absolute() or not os.access(binary, os.X_OK)
                or not control.published(root, packet["checkout"], dict(env))):
            raise LaunchFailed("control-preflight")
        with binary.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != control.DIGEST:
                raise LaunchFailed("control-binary")

    def reserve() -> None:
        check()
        state.mkdir(mode=0o700)
        with (state / "plan.json").open("x") as out:
            json.dump(packet, out)
            out.flush()
            os.fsync(out.fileno())
        for directory in (state, operator):
            fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    try:
        check()
        command = SendCommand((str(binary),), str(root), dict(env), control.TASK.format(head=HEAD).encode())
        if not submit:
            return composer.check_composer(command)
        remote = composer.submit(command, reserve=reserve, timeout=90)
        with (state / "reply.json").open("x") as out:
            json.dump({"bcId": remote}, out)
        return "reconcile-reply"
    except (LaunchFailed, KeyError, OSError, ValueError, TypeError, subprocess.SubprocessError):
        return "reconcile-uncertain" if state.exists() else "pre-submit-refused"


def main() -> int:
    if len(sys.argv) != 5 or sys.argv[1] not in ("check", "authorized-once"):
        print("usage: qa_composer_control.py check|authorized-once BINARY PROFILE_HOME GROK_HOME")
        return 2
    os.umask(0o077)
    send = sys.argv[1] == "authorized-once"
    try:
        packet = json.load(sys.stdin, object_pairs_hook=pilot._unique)
        if send:
            # One explicit invocation only. No stored approval, no automatic retry.
            authorizations = packet.pop("authorized_control", None)
            if (not isinstance(authorizations, dict) or set(authorizations) != {
                "previous_reconciled_no_submission", "separate_owner_approval",
                "no_active_cloud_runs", "included_headroom_available",
            } or not all(value is True for value in authorizations.values())):
                raise ValueError
        binary, home, grok_home = map(Path, sys.argv[2:])
        status = run(packet, binary, home, grok_home, root=Path.cwd(),
                     operator=Path(pwd.getpwuid(os.getuid()).pw_dir), submit=send)
    except (OSError, KeyError, TypeError, ValueError, RecursionError, AttributeError):
        status = "check-failed"
    print(status)
    return 0 if status in ("composer-visible", "reconcile-reply") else 2


if __name__ == "__main__":
    raise SystemExit(main())
