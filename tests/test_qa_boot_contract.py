from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from lib.brief import qa as qa_brief, render_qa_brief
from lib.brief.qa import BOOT_PROBE_SLOTS, WORKTREE, LaneFacts, LaneKind, _probe_folder
from lib.qa_cloud import _startup_receipt
from lib.qa_lane_progress import Milestone
from tests.loopback import port_of, reserved_port
from tests.procs import alive, kill
from tests.regenerate_brief_snapshots import QA_FACTS
from tests.test_qa_brief import (
    _clone_without_remotes,
    _gone,
    _lane_row,
    _v4_stranger,
    _with_startup,
    brief_block,
    recording_env,
    run_script,
)

DELETION_COMMAND = re.compile(r"\b(?:rm|rmdir|unlink|mv|truncate)\b|(?<!\w)-delete\b")

_LOOPBACK_SERVER = (
    "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
    "import signal, socket, sys\n"
    "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
    "class H(BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        self.send_response(200)\n"
    "        self.send_header('Content-Length', '2')\n"
    "        self.end_headers()\n"
    "        self.wfile.write(b'ok')\n"
    "    def log_message(self, *args): pass\n"
    "if len(sys.argv) > 2 and sys.argv[2] == 'fd':\n"
    "    sock = socket.socket(fileno=int(sys.argv[1]))\n"
    "    server = HTTPServer(sock.getsockname(), H, bind_and_activate=False)\n"
    "    server.socket.close()\n"
    "    server.socket = sock\n"
    "    server.server_activate()\n"
    "    server.serve_forever()\n"
    "else:\n"
    "    HTTPServer.allow_reuse_address = True\n"
    "    HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n"
)

_FAKE_NPM = (
    "#!/bin/bash\n"
    'case "$1 $2" in\n'
    '  "run qa:boot")\n'
    '    echo boot >> "$NPM_LOG"\n'
    '    echo $$ > "$SERVER_PID"\n'
    '    if [ -n "$LISTEN_FD" ]; then\n'
    '      exec "$PYTHON" "$SERVER_SCRIPT" "$LISTEN_FD" fd\n'
    "    fi\n"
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
    listen_sock: socket.socket | None = None
    listen_hold: object | None = None

    def listen_fds(self) -> tuple[int, ...]:
        return () if self.listen_sock is None else (self.listen_sock.fileno(),)

    def probe_dir(self) -> Path:
        return self.swarm / f"probe-{self.facts.run_id}-{self.facts.lane}-{self.facts.attempt}"

    def startup_dir(self) -> Path:
        return self.swarm / f"startup-{self.facts.lane}"

    def boot(self) -> subprocess.CompletedProcess[str]:
        block = brief_block(render_qa_brief(self.facts, "claude-cloud"), "Boot")
        return run_script(
            block, self.worktree, self.paths, env=self.env, errexit=False, timeout=30, pass_fds=self.listen_fds(),
        )

    def _recorded_pids(self) -> list[int]:
        pids: list[int] = []
        for path in (self.startup_dir() / "owner", self.server_pid):
            if not path.exists():
                continue
            lines = path.read_text().splitlines()
            raw = lines[1] if path.name == "owner" and len(lines) >= 2 else (lines[0] if lines else "")
            if raw.isdigit() and int(raw) not in pids:
                pids.append(int(raw))
        return pids

    def cleanup_server(self) -> int | None:
        pids = self._recorded_pids()
        my_pgid = os.getpgid(0)
        for pid in pids:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                with suppress(ProcessLookupError, PermissionError):
                    pgid = os.getpgid(pid)
                    if pgid != my_pgid:
                        os.killpg(pgid, sig)
                    else:
                        os.kill(pid, sig)
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(pid, sig)
                if _gone(pid):
                    break
        if self.listen_hold is not None:
            self.listen_hold.__exit__(None, None, None)
        elif self.listen_sock is not None:
            self.listen_sock.close()
        return pids[0] if pids else None

    def read_server_pid(self) -> int | None:
        pids = self._recorded_pids()
        return pids[0] if pids else None


def make_reported_fixture(
    tmp_path: Path, *, kind: LaneKind = "head", port: int | None = None, shared: bool = False,
) -> ReportedFixture:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    options = [(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)] if shared else []
    listen_hold = None if port is not None else reserved_port(inheritable=True, options=options)
    listen_sock = None if listen_hold is None else listen_hold.__enter__()
    listen_port = port if port is not None else port_of(listen_sock)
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
        "LISTEN_FD": "" if listen_sock is None else str(listen_sock.fileno()),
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
        listen_sock=listen_sock, listen_hold=listen_hold,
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
    assert not re.search(r"\b(?:pkill|killall|sudo)\b", claude)
    assert "npm run qa:boot" in claude and "npm run qa:doctor" in claude
    expected_probe = f"/tmp/swarm-{facts.pr}/probe-{facts.run_id}-{facts.lane}-{facts.attempt}"
    assert _probe_folder(facts) == expected_probe
    assert expected_probe in claude


def _replay(tmp_path: Path, *, shared: bool = False) -> Iterator[ReportedFixture]:
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    fixture = make_reported_fixture(tmp_path, shared=shared)
    fixture.worktree.mkdir()
    try:
        yield fixture
    finally:
        fixture.cleanup_server()


@pytest.fixture
def replay(tmp_path: Path) -> Iterator[ReportedFixture]:
    yield from _replay(tmp_path)


@pytest.fixture
def shared_replay(tmp_path: Path) -> Iterator[ReportedFixture]:
    yield from _replay(tmp_path, shared=True)


def test_repeated_starts_claim_fresh_bounded_slots(replay: ReportedFixture) -> None:
    area = replay.probe_dir()
    assert BOOT_PROBE_SLOTS == 8
    inodes = set()
    for index in range(BOOT_PROBE_SLOTS):
        started = replay.boot()
        assert started.returncode == 0, started
        assert ("reused" in started.stdout) == (index > 0)
        slot = area / str(index)
        assert {p.name for p in slot.iterdir()} == {"probe", "req", "answer"}
        assert (slot / "probe").is_fifo()
        assert (slot / "req").read_bytes().startswith(b"GET / HTTP/1.0\r\n")
        assert (slot / "answer").read_bytes().endswith(b"\r\n\r\nok")
        inodes.update(p.stat().st_ino for p in slot.iterdir())
        assert len(inodes) == 3 * (index + 1)

    full = replay.boot()
    assert full.returncode == 1 and "probe slots full" in full.stderr, full
    assert "boot_seconds" not in full.stdout
    assert {p.name for p in area.iterdir()} == {str(i) for i in range(BOOT_PROBE_SLOTS)}
    assert replay.npm_log.read_text().splitlines() == ["boot"] + ["doctor"] * (BOOT_PROBE_SLOTS - 1)
    assert Path(replay.env["LOG"]).read_text().splitlines() == ["boot", "ready"]


def test_interrupted_probe_never_feeds_a_later_start(shared_replay: ReportedFixture) -> None:
    replay = shared_replay
    block = brief_block(render_qa_brief(replay.facts, "claude-cloud"), "Boot")
    for old, new in replay.paths.items():
        block = block.replace(old, str(new))
    subshell_body = block.removeprefix("(\n").removesuffix("\n)")
    abandoned = replay.probe_dir() / "0" / "answer"
    fresh = replay.probe_dir() / "1" / "answer"
    late = b"HTTP/1.0 200 OK\r\nContent-Length: 4\r\n\r\nlate"
    assert replay.listen_sock is not None
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        listener.bind(("127.0.0.1", port_of(replay.listen_sock)))
        listener.listen(1)
        listener.settimeout(10)
        with subprocess.Popen(
            ["bash", "-c", subshell_body], cwd=replay.worktree, env=replay.env, start_new_session=True,
        ) as shell:
            try:
                conn, _ = listener.accept()
                with conn, conn.makefile("rb") as request:
                    listener.close()
                    conn.settimeout(10)
                    assert request.readline() == b"GET / HTTP/1.0\r\n"
                    shell.kill()
                    assert shell.wait(timeout=5) == -signal.SIGKILL
                    assert not replay.npm_log.exists() and not Path(replay.env["LOG"]).exists()

                    retry = replay.boot()
                    assert retry.returncode == 0 and "reused" not in retry.stdout, retry
                    assert abandoned.read_bytes() == b""
                    answer = fresh.read_bytes()
                    assert answer.endswith(b"\r\n\r\nok")
                    conn.sendall(late)
                    conn.shutdown(socket.SHUT_WR)
                    request.read()
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(shell.pid, signal.SIGKILL)

    assert abandoned.read_bytes() == late
    assert fresh.read_bytes() == answer
    assert replay.npm_log.read_text().splitlines() == ["boot"]


def test_seeded_stale_probe_state_is_never_read(replay: ReportedFixture) -> None:
    current = replace(replay, facts=replace(replay.facts, attempt=2))
    stale = [replay.probe_dir() / "0", current.probe_dir() / "0", replay.startup_dir()]
    old_answer = b"HTTP/1.0 200 OK\r\nContent-Length: 3\r\n\r\nold"
    for slot in stale:
        slot.mkdir(parents=True)
        os.mkfifo(slot / "probe")
        (slot / "req").write_bytes(b"GET /stale HTTP/1.0\r\n\r\n")
        (slot / "answer").write_bytes(old_answer)
    before = {p: p.stat().st_ino for slot in stale for p in slot.iterdir()}
    for path in before:
        os.utime(path, (0, 0))

    started = current.boot()
    assert started.returncode == 0 and "reused" not in started.stdout, started
    assert replay.npm_log.read_text().splitlines() == ["boot"]
    assert list(replay.probe_dir().iterdir()) == [stale[0]]
    assert {p: p.stat().st_ino for p in before} == before
    for path in before:
        assert path.stat().st_atime_ns == 0, path
    for slot in stale:
        assert (slot / "probe").is_fifo()
        assert (slot / "req").read_bytes() == b"GET /stale HTTP/1.0\r\n\r\n"
        assert (slot / "answer").read_bytes() == old_answer
    fresh = current.probe_dir() / "1"
    assert (fresh / "req").read_bytes().startswith(b"GET / HTTP/1.0\r\n")
    assert (fresh / "answer").read_bytes().endswith(b"\r\n\r\nok")


@pytest.mark.parametrize("marker", ["another-attempt", "dead-pid", "empty"])
def test_stale_ownership_markers_never_reuse_or_stop_unrelated(replay: ReportedFixture, marker: str) -> None:
    first = replay.boot()
    assert first.returncode == 0, first
    owner = replay.startup_dir() / "owner"
    bystander = replay.read_server_pid()
    assert bystander is not None and alive(bystander)
    current = replace(replay, facts=replace(replay.facts, attempt=2))
    if marker == "dead-pid":
        with subprocess.Popen(["true"], start_new_session=True) as dead:
            assert dead.wait() == 0
        facts = current.facts
        owner.write_text(f"{facts.run_id} {facts.lane} {facts.attempt} {facts.commit}\n{dead.pid}\n")
    elif marker == "empty":
        owner.write_bytes(b"")
    before = owner.read_bytes()

    refused = current.boot()
    assert refused.returncode == 1 and "already answers" in refused.stderr, refused
    assert "boot_seconds" not in refused.stdout
    assert owner.read_bytes() == (b"" if marker == "dead-pid" else before)
    assert replay.npm_log.read_text().splitlines() == ["boot"]
    assert Path(replay.env["LOG"]).read_text().splitlines() == ["boot", "ready", "boot"]
    assert json.loads((owner.parent / "boot.json").read_bytes())["outcome"] == "refused"
    assert alive(bystander)
    with urllib.request.urlopen(replay.facts.lane_config.base_url, timeout=5) as response:
        assert response.read() == b"ok"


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
        proc = run_script(
            script, fixture.clone, fixture.paths, env=fixture.env, timeout=30, pass_fds=fixture.listen_fds(),
        )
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
        proc = run_script(
            block, fixture.worktree, fixture.paths, env=fixture.env, errexit=False, timeout=20,
            pass_fds=fixture.listen_fds(),
        )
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
    fixture.cleanup_server()


def test_noclobber_refuses_foreign_listener_and_allows_clean_rerun(tmp_path: Path) -> None:
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    occupied_dir = tmp_path / "occupied"
    occupied_dir.mkdir()
    with _v4_stranger() as occupied_port:
        occupied = make_reported_fixture(occupied_dir, port=occupied_port)
        occupied.worktree.mkdir()
        block = "set -C\n" + brief_block(render_qa_brief(occupied.facts, "claude-cloud"), "Boot")
        refused = run_script(
            block, occupied.worktree, occupied.paths, env=occupied.env, errexit=False, timeout=20,
            pass_fds=occupied.listen_fds(),
        )
        with urllib.request.urlopen(occupied.facts.lane_config.base_url, timeout=5) as response:
            assert response.status == 200
        assert refused.returncode == 1, refused
        assert "already answers" in refused.stderr
        assert "boot_seconds" not in refused.stdout
        assert not occupied.npm_log.exists()
        assert not (occupied.startup_dir() / "owner").exists()
        assert (occupied_dir / "posted").read_text().splitlines() == ["boot"]
        assert json.loads((occupied_dir / "posted.boot.json").read_bytes())["outcome"] == "refused"

    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    clean = make_reported_fixture(clean_dir)
    clean.worktree.mkdir()
    flag = clean_dir / "healthy"
    facts = replace(
        clean.facts,
        lane_config=replace(clean.facts.lane_config, doctor=(f"test -f {flag}",)),
    )
    block = "set -C\n" + brief_block(render_qa_brief(facts, "claude-cloud"), "Boot")
    try:
        first = run_script(
            block, clean.worktree, clean.paths, env=clean.env, errexit=False, timeout=30, pass_fds=clean.listen_fds(),
        )
        assert first.returncode == 0, first
        pid1 = clean.read_server_pid()
        assert pid1 is not None and alive(pid1)
        rerun = run_script(
            block, clean.worktree, clean.paths, env=clean.env, errexit=False, timeout=30, pass_fds=clean.listen_fds(),
        )
        assert rerun.returncode == 0 and "reused" not in rerun.stdout, rerun
        pid2 = clean.read_server_pid()
        assert pid2 is not None and pid2 != pid1 and _gone(pid1) and alive(pid2)
        assert (clean.startup_dir() / "owner").read_text().splitlines()[1] == str(pid2)
    finally:
        clean.cleanup_server()


@pytest.mark.parametrize("shell", ["bash", "sh"])
@pytest.mark.parametrize("stage", ["before-launch", "after-launch"])
def test_probe_scratch_refusal_inside_answers_fails_closed(tmp_path: Path, shell: str, stage: str) -> None:
    if os.geteuid() == 0:
        pytest.skip("requires non-root to enforce read-only file permissions")
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    fixture = make_reported_fixture(tmp_path)
    fixture.worktree.mkdir()
    block = brief_block(render_qa_brief(fixture.facts, "claude-cloud"), "Boot")
    if stage == "before-launch":
        block = block.replace(
            "if answers; then",
            ': >"$R/answer"; chmod 0444 "$R/answer"\nif answers; then',
            1,
        )
    else:
        block = block.replace(
            "while :; do",
            'while [ ! -s "$SERVER_PID" ]; do sleep 0.05; done; chmod 0444 "$R/answer"\nwhile :; do',
            1,
        )
    try:
        proc = run_script(
            block, fixture.worktree, fixture.paths, env=fixture.env, errexit=False, timeout=20, shell=shell,
            pass_fds=fixture.listen_fds(),
        )
        assert proc.returncode == 1, proc
        assert "boot_seconds" not in proc.stdout
        assert not (fixture.startup_dir() / "owner").exists()
        posted = (tmp_path / "posted").read_text().splitlines() if (tmp_path / "posted").exists() else []
        assert "ready" not in posted
        if stage == "before-launch":
            assert not fixture.npm_log.exists()
            assert posted == []
        else:
            pid = fixture.read_server_pid()
            assert pid is not None and _gone(pid)
            assert posted == ["boot"]
    finally:
        for p in fixture.probe_dir().rglob("answer"):
            p.chmod(0o644)
        fixture.cleanup_server()


@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_late_start_after_launch_refusal_stops_child_and_allows_clean_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("requires non-root to enforce read-only file permissions")
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    monkeypatch.setattr(qa_brief, "BOOT_WAIT_SECONDS", 5)
    fixture = make_reported_fixture(tmp_path)
    fixture.worktree.mkdir()
    setsid = tmp_path / "bin" / "setsid"
    setsid.write_text(f'#!/bin/sh\nsleep 1.5\nexec {shutil.which("setsid")} "$@"\n')
    setsid.chmod(0o755)
    block = brief_block(render_qa_brief(fixture.facts, "claude-cloud"), "Boot")
    refused_block = block.replace("while :; do", 'chmod 0444 "$R/answer"\nwhile :; do', 1)
    try:
        proc = run_script(
            refused_block, fixture.worktree, fixture.paths, env=fixture.env, errexit=False, timeout=20, shell=shell,
            pass_fds=fixture.listen_fds(),
        )
        assert proc.returncode == 1, proc
        assert "boot_seconds" not in proc.stdout
        assert not (fixture.startup_dir() / "owner").exists()
        assert (tmp_path / "posted").read_text().splitlines() == ["boot"]

        time.sleep(2.0)
        assert not fixture.server_pid.exists()
        with pytest.raises(urllib.error.URLError):
            urllib.request.urlopen(fixture.facts.lane_config.base_url, timeout=1)

        setsid.unlink()
        retry = run_script(
            block, fixture.worktree, fixture.paths, env=fixture.env, errexit=False, timeout=20, shell=shell,
            pass_fds=fixture.listen_fds(),
        )
        assert retry.returncode == 0, retry
        assert re.search(r"^boot_seconds=\d+$", retry.stdout, re.M), retry.stdout
        with urllib.request.urlopen(fixture.facts.lane_config.base_url, timeout=5) as response:
            assert response.status == 200
        pid = fixture.read_server_pid()
        assert pid is not None and alive(pid)
    finally:
        for p in fixture.probe_dir().rglob("answer"):
            p.chmod(0o644)
        fixture.cleanup_server()


def test_failed_boot_command_stops_leaked_background_child(tmp_path: Path) -> None:
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    fixture = make_reported_fixture(tmp_path)
    fixture.worktree.mkdir()
    leaky_facts = replace(
        fixture.facts,
        lane_config=replace(
            fixture.facts.lane_config,
            boot='"$PYTHON" "$SERVER_SCRIPT" "$LISTEN_FD" fd & echo $! > "$SERVER_PID"; exit 1',
        ),
    )
    leaky_block = brief_block(render_qa_brief(leaky_facts, "claude-cloud"), "Boot")
    clean_block = brief_block(render_qa_brief(fixture.facts, "claude-cloud"), "Boot")
    try:
        failed = run_script(
            leaky_block, fixture.worktree, fixture.paths, env=fixture.env, errexit=False, timeout=20,
            pass_fds=fixture.listen_fds(),
        )
        assert failed.returncode == 1 and "the boot command failed" in failed.stderr, failed
        pid = fixture.read_server_pid()
        assert pid is not None and _gone(pid)
        assert not (fixture.startup_dir() / "owner").exists()

        fixture.server_pid.unlink()
        retry = run_script(
            clean_block, fixture.worktree, fixture.paths, env=fixture.env, errexit=False, timeout=20,
            pass_fds=fixture.listen_fds(),
        )
        assert retry.returncode == 0, retry
        restarted = fixture.read_server_pid()
        assert restarted is not None and alive(restarted)
    finally:
        fixture.cleanup_server()


@pytest.mark.parametrize("shell", ["bash", "sh"])
@pytest.mark.parametrize("case", ["invalidation", "replacement"])
def test_unwritable_owner_prevents_readiness(tmp_path: Path, shell: str, case: str) -> None:
    if os.geteuid() == 0:
        pytest.skip("requires non-root to enforce read-only file permissions")
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    fixture = make_reported_fixture(tmp_path)
    fixture.worktree.mkdir()
    healthy_flag = tmp_path / "healthy"
    facts = replace(
        fixture.facts,
        lane_config=replace(fixture.facts.lane_config, doctor=(f"test -f {healthy_flag}",)),
    )
    block = brief_block(render_qa_brief(facts, "claude-cloud"), "Boot")
    owner = fixture.startup_dir() / "owner"
    try:
        if case == "invalidation":
            first = run_script(
                block, fixture.worktree, fixture.paths, env=fixture.env, timeout=30, shell=shell,
                pass_fds=fixture.listen_fds(),
            )
            assert first.returncode == 0, first
            pid1 = fixture.read_server_pid()
            assert pid1 is not None and alive(pid1)
            owner_before = owner.read_bytes()
            owner.chmod(0o444)
            second = run_script(
                block, fixture.worktree, fixture.paths, env=fixture.env, errexit=False, timeout=20, shell=shell,
                pass_fds=fixture.listen_fds(),
            )
            assert second.returncode == 1, second
            assert "boot_seconds" not in second.stdout
            assert _gone(pid1)
            assert fixture.npm_log.read_text().splitlines() == ["boot"]
            assert (tmp_path / "posted").read_text().splitlines() == ["boot", "ready"]
            assert owner.read_bytes() == owner_before
        else:
            owner.parent.mkdir(parents=True, exist_ok=True)
            stale = f"{facts.run_id} {facts.lane} 0 {facts.commit}\n999999\n".encode()
            owner.write_bytes(stale)
            owner.chmod(0o444)
            proc = run_script(
                block, fixture.worktree, fixture.paths, env=fixture.env, errexit=False, timeout=20, shell=shell,
                pass_fds=fixture.listen_fds(),
            )
            assert proc.returncode == 1, proc
            assert "boot_seconds" not in proc.stdout
            assert (tmp_path / "posted").read_text().splitlines() == ["boot"]
            assert owner.read_bytes() == stale
            pid = int(fixture.server_pid.read_text().strip())
            assert _gone(pid)
    finally:
        if owner.exists():
            owner.chmod(0o644)
        fixture.cleanup_server()


_UNHEALTHY_CAPABLE_SERVER = "import os, pathlib\n" + _LOOPBACK_SERVER.replace(
    "send_response(200)",
    "send_response(503 if pathlib.Path(os.environ['UNHEALTHY_PID']).read_text() == str(os.getpid()) else 200)",
)
_DEAD_SERVICE_SERVER = "import time\ntime.sleep(60)\n"


def _seed_swarm_tree(swarm: Path, bystander: int) -> None:
    for name, text in {
        "unrelated.txt": "keep me\n",
        "startup-99/owner": f"other-run 99 1 {'0' * 40}\n{bystander}\n",
        "probe-other-run/0/answer": "HTTP/1.0 200 OK\r\n\r\n",
    }.items():
        path = swarm / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _swarm_manifest(fixture: ReportedFixture, slot: Path) -> dict[str, str]:
    manifest: dict[str, str] = {}

    def record(folder: Path) -> None:
        for path in folder.iterdir():
            if path in (fixture.startup_dir(), slot):
                continue
            name, mode = str(path.relative_to(fixture.swarm)), path.lstat().st_mode
            if stat.S_ISDIR(mode):
                if path != fixture.probe_dir():
                    manifest[name] = "dir"
                record(path)
            elif stat.S_ISREG(mode):
                manifest[name] = f"file:{hashlib.sha256(path.read_bytes()).hexdigest()}"
            elif stat.S_ISLNK(mode):
                manifest[name] = f"symlink:{path.readlink()}"
            else:
                manifest[name] = f"special:{stat.S_IFMT(mode):o}"

    record(fixture.swarm)
    return manifest


def _assert_owner(fixture: ReportedFixture) -> tuple[int, int]:
    facts = fixture.facts
    identity, owner = (fixture.startup_dir() / "owner").read_text().splitlines()
    assert identity == f"{facts.run_id} {facts.lane} {facts.attempt} {fixture.sha}"
    owner_pid, server_pid = int(owner), int(fixture.server_pid.read_text())
    assert alive(owner_pid) and alive(server_pid)
    assert os.getpgid(server_pid) == owner_pid
    return owner_pid, server_pid


@pytest.mark.parametrize(
    "case", ["first-boot", "healthy-reuse", "unhealthy-recovery", "dead-service", "foreign-listener"],
)
def test_reported_fixture_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    wait = 6
    if case == "dead-service":
        monkeypatch.setattr(qa_brief, "BOOT_WAIT_SECONDS", wait)
    launched: set[int] = set()
    bystander = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        with _v4_stranger() if case == "foreign-listener" else nullcontext() as occupied_port:
            fixture = make_reported_fixture(tmp_path, port=occupied_port)
            fixture.worktree.mkdir()
            _seed_swarm_tree(fixture.swarm, bystander.pid)
            unhealthy = tmp_path / "unhealthy.pid"
            unhealthy.write_text("")
            fixture.env["UNHEALTHY_PID"] = str(unhealthy)
            Path(fixture.env["SERVER_SCRIPT"]).write_text(
                _DEAD_SERVICE_SERVER if case == "dead-service" else _UNHEALTHY_CAPABLE_SERVER
            )
            assert brief_block(render_qa_brief(fixture.facts, "claude-cloud"), "Boot") == brief_block(
                render_qa_brief(fixture.facts, "cursor-cloud"), "Boot",
            )
            owner = fixture.startup_dir() / "owner"

            def boot(slot: int) -> subprocess.CompletedProcess[str]:
                claimed = fixture.probe_dir() / str(slot)
                before = _swarm_manifest(fixture, claimed)
                assert not claimed.exists()
                try:
                    proc = fixture.boot()
                finally:
                    if fixture.server_pid.exists():
                        launched.add(int(fixture.server_pid.read_text()))
                assert claimed.is_dir()
                assert _swarm_manifest(fixture, claimed) == before
                assert alive(bystander.pid)
                return proc

            def npm_calls() -> list[str]:
                return fixture.npm_log.read_text().splitlines() if fixture.npm_log.exists() else []

            def posted() -> list[str]:
                return (tmp_path / "posted").read_text().splitlines()

            def boot_outcome() -> str:
                return json.loads((tmp_path / "posted.boot.json").read_bytes())["outcome"]

            def assert_serving() -> None:
                with urllib.request.urlopen(fixture.facts.lane_config.base_url, timeout=5) as response:
                    assert response.status == 200

            first = boot(slot=0)

            if case == "dead-service":
                assert first.returncode == 1, first
                assert f"no answer within {wait} seconds" in first.stderr
                assert "boot_seconds" not in first.stdout
                assert not owner.exists()
                assert npm_calls() == ["boot"]
                assert posted() == ["boot"] and boot_outcome() == "ok"
                assert _gone(int(fixture.server_pid.read_text()))
                return

            if case == "foreign-listener":
                assert first.returncode == 1, first
                base_url = fixture.facts.lane_config.base_url
                assert f"something this lane did not start already answers at {base_url}" in first.stderr
                assert "boot_seconds" not in first.stdout
                assert not owner.exists()
                assert npm_calls() == []
                assert posted() == ["boot"] and boot_outcome() == "refused"
                assert_serving()
                return

            assert first.returncode == 0, first
            assert re.fullmatch(r"boot_seconds=\d+", first.stdout.strip()), first
            assert npm_calls() == ["boot"]
            assert posted() == ["boot", "ready"] and boot_outcome() == "ok"
            assert_serving()
            first_pids = _assert_owner(fixture)
            if case == "first-boot":
                return

            owner_before = owner.read_bytes()
            if case == "unhealthy-recovery":
                unhealthy.write_text(str(first_pids[1]))
                with pytest.raises(urllib.error.HTTPError, match="503"):
                    assert_serving()
            second = boot(slot=1)
            assert second.returncode == 0, second
            assert_serving()
            second_pids = _assert_owner(fixture)

            if case == "healthy-reuse":
                assert second.stdout.strip() == "boot_seconds=0 (reused the instance this lane started)"
                assert owner.read_bytes() == owner_before and second_pids == first_pids
                assert npm_calls() == ["boot", "doctor"]
                assert posted() == ["boot", "ready"]
            else:
                assert re.fullmatch(r"boot_seconds=\d+", second.stdout.strip()), second
                assert all(_gone(pid) for pid in first_pids)
                assert set(second_pids).isdisjoint(first_pids)
                assert npm_calls() == ["boot", "doctor", "boot"]
                assert posted() == ["boot", "ready", "boot", "ready"] and boot_outcome() == "ok"
    finally:
        bystander.kill()
        bystander.wait()
        kill(launched, launched)
        if "fixture" in locals():
            fixture.cleanup_server()
