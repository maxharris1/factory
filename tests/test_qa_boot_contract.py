from __future__ import annotations

import os
import re
import shutil
import signal
import sys
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from lib.brief import render_qa_brief
from lib.brief.qa import BOOT_PROBE_SLOTS, WORKTREE, LaneFacts, LaneKind, _probe_folder
from lib.qa_cloud import _startup_receipt
from lib.qa_lane_progress import Milestone
from tests.procs import alive
from tests.regenerate_brief_snapshots import QA_FACTS
from tests.test_qa_brief import (
    _clone_without_remotes,
    _gone,
    _lane_row,
    _with_startup,
    brief_block,
    free_port,
    recording_env,
    run_script,
)

DELETION_COMMAND = re.compile(r"\b(?:rm|rmdir|unlink|mv|truncate)\b|(?<!\w)-delete\b")

_LOOPBACK_SERVER = (
    "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
    "import signal, sys\n"
    "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
    "class H(BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        self.send_response(200)\n"
    "        self.send_header('Content-Length', '2')\n"
    "        self.end_headers()\n"
    "        self.wfile.write(b'ok')\n"
    "    def log_message(self, *args): pass\n"
    "HTTPServer.allow_reuse_address = True\n"
    "HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n"
)

_FAKE_NPM = (
    "#!/bin/bash\n"
    'case "$1 $2" in\n'
    '  "run qa:boot")\n'
    '    echo boot >> "$NPM_LOG"\n'
    '    echo $$ > "$SERVER_PID"\n'
    '    exec "$PYTHON" "$SERVER_SCRIPT" "$PORT"\n'
    "    ;;\n"
    '  "run qa:doctor")\n'
    '    echo doctor >> "$NPM_LOG"\n'
    '    exec "$PYTHON" -c '
    "'import sys, urllib.request; sys.exit(0 if urllib.request.urlopen(sys.argv[1], timeout=5).status == 200 else 1)' "
    '"$BASE_URL"\n'
    "    ;;\n"
    "  *)\n"
    '    echo "unexpected npm call: $*" >&2\n'
    "    exit 2\n"
    "    ;;\n"
    "esac\n"
)


@dataclass(frozen=True)
class ReportedFixture:
    clone: Path
    sha: str
    facts: LaneFacts
    paths: dict[str, Path]
    env: dict[str, str]
    swarm: Path
    worktree: Path
    npm_log: Path
    server_pid: Path

    def probe_dir(self) -> Path:
        return self.swarm / f"probe-{self.facts.run_id}-{self.facts.lane}-{self.facts.attempt}"

    def startup_dir(self) -> Path:
        return self.swarm / f"startup-{self.facts.lane}"

    def cleanup_server(self) -> int | None:
        pid = self.read_server_pid()
        if pid is None:
            return None
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, sig)
            if _gone(pid):
                break
        return pid

    def read_server_pid(self) -> int | None:
        for path in (self.startup_dir() / "owner", self.server_pid):
            if not path.exists():
                continue
            lines = path.read_text().splitlines()
            raw = lines[1] if path.name == "owner" and len(lines) >= 2 else (lines[0] if lines else "")
            if raw.isdigit():
                return int(raw)
        return None


def make_reported_fixture(
    tmp_path: Path, *, kind: LaneKind = "head", port: int | None = None,
) -> ReportedFixture:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    listen_port = free_port() if port is None else port
    base_url = f"http://127.0.0.1:{listen_port}/"
    facts = _with_startup(
        kind=kind,
        commit=sha,
        base_commit=sha,
        verify=None,
        lane_config=replace(
            QA_FACTS.lane_config,
            boot="npm run qa:boot",
            doctor=("npm run qa:doctor",),
            recover=None,
            base_url=base_url,
        ),
    )
    env = recording_env(tmp_path)
    bin_dir = tmp_path / "bin"
    server_script = tmp_path / "server.py"
    server_script.write_text(_LOOPBACK_SERVER)
    npm = bin_dir / "npm"
    npm.write_text(_FAKE_NPM)
    npm.chmod(0o755)
    npm_log = tmp_path / "npm.log"
    server_pid = tmp_path / "server.pid"
    env.update({
        "PYTHON": sys.executable,
        "SERVER_SCRIPT": str(server_script),
        "PORT": str(listen_port),
        "BASE_URL": base_url,
        "NPM_LOG": str(npm_log),
        "SERVER_PID": str(server_pid),
    })
    swarm = tmp_path / "swarm"
    worktree = tmp_path / "wt"
    paths = {f"/tmp/swarm-{facts.pr}": swarm, WORKTREE: worktree}
    return ReportedFixture(
        clone=clone, sha=sha, facts=facts, paths=paths, env=env,
        swarm=swarm, worktree=worktree, npm_log=npm_log, server_pid=server_pid,
    )


@pytest.mark.parametrize("kind", ["head", "base-check", "regression"])
def test_reported_fixture_boot_needs_no_deletion(kind: LaneKind) -> None:
    facts = _with_startup(
        kind=kind,
        verify=None,
        lane_config=replace(
            QA_FACTS.lane_config,
            boot="npm run qa:boot",
            doctor=("npm run qa:doctor",),
            recover=None,
            base_url="http://127.0.0.1:4173/",
        ),
    )
    claude = brief_block(render_qa_brief(facts, "claude-cloud"), "Boot")
    cursor = brief_block(render_qa_brief(facts, "cursor-cloud"), "Boot")
    assert claude == cursor
    assert not DELETION_COMMAND.search(claude), claude
    expected_probe = f"/tmp/swarm-{facts.pr}/probe-{facts.run_id}-{facts.lane}-{facts.attempt}"
    assert _probe_folder(facts) == expected_probe
    assert expected_probe in claude


def test_reported_fixture_receipts_keep_checkout_boot_ready_doctor_order(tmp_path: Path) -> None:
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    fixture = make_reported_fixture(tmp_path)
    brief = render_qa_brief(fixture.facts, "claude-cloud")
    script = "\n".join((
        brief_block(brief, "Exact commit"),
        f"cd {WORKTREE}",
        brief_block(brief, "Boot"),
        brief_block(brief, "Health check"),
        brief_block(brief, "Health check", 1),
    ))
    pid: int | None = None
    try:
        proc = run_script(script, fixture.clone, fixture.paths, env=fixture.env, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert re.search(r"^boot_seconds=\d+$", proc.stdout, re.M), proc.stdout
        phases = ["checkout-start", "checkout", "boot", "ready", "doctor-passed"]
        assert (tmp_path / "posted").read_text().splitlines() == phases
        assert fixture.npm_log.read_text().splitlines() == ["boot", "doctor"]
        assert sorted(p.name for p in fixture.startup_dir().iterdir()) == sorted(
            ["boot.log", "owner", *(f"{phase}.json" for phase in phases)]
        )
        assert (fixture.probe_dir() / "0").is_dir()
        pid = fixture.read_server_pid()
        assert pid is not None and alive(pid)
    finally:
        fixture.cleanup_server()
    assert pid is not None and _gone(pid)


@pytest.mark.parametrize("case", ["file-in-the-way", "slots-used-up"])
def test_unclaimable_probe_state_blocks_before_launch(tmp_path: Path, case: str) -> None:
    fixture = make_reported_fixture(tmp_path)
    fixture.worktree.mkdir()
    probe_dir = fixture.probe_dir()
    probe_dir.parent.mkdir(parents=True, exist_ok=True)
    if case == "file-in-the-way":
        probe_dir.write_text("not a directory")
    else:
        for slot in range(BOOT_PROBE_SLOTS):
            (probe_dir / str(slot)).mkdir(parents=True)

    block = brief_block(render_qa_brief(fixture.facts, "claude-cloud"), "Boot")
    try:
        proc = run_script(block, fixture.worktree, fixture.paths, env=fixture.env, errexit=False, timeout=20)
        assert proc.returncode == 1, proc
        assert "boot_seconds" not in proc.stdout
        assert not fixture.npm_log.exists()
        assert not (fixture.startup_dir() / "owner").exists()
        assert not (tmp_path / "posted").exists()
    finally:
        fixture.cleanup_server()


def test_boot_never_run_leaves_no_ready_milestone(tmp_path: Path) -> None:
    fixture = make_reported_fixture(tmp_path)
    brief = render_qa_brief(fixture.facts, "claude-cloud")
    exact = run_script(brief_block(brief, "Exact commit"), fixture.clone, fixture.paths, env=fixture.env, timeout=20)
    assert exact.returncode == 0, exact.stderr

    posted = (tmp_path / "posted").read_text().splitlines()
    assert posted == ["checkout-start", "checkout"]
    assert not fixture.npm_log.exists()
    assert not (fixture.startup_dir() / "owner").exists()
    assert not (fixture.startup_dir() / "boot.json").exists()
    assert not (fixture.startup_dir() / "ready.json").exists()

    row = _lane_row(fixture.facts)
    milestones = [
        _startup_receipt((tmp_path / f"posted.{phase}.json").read_bytes(), row, phase)
        for phase in posted
    ]
    assert milestones == [Milestone.CHECKOUT_STARTED, Milestone.CHECKOUT_DONE]
    assert all(m is not None and m < Milestone.APP_READY for m in milestones)
