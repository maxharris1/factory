from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from lib import cli, device_steer
from lib.device_steer import transition_line
from lib.harnesses.resume_steer import RESUME_TEXT, ChildExited, Phase, State, Steer, resume_command, step
from lib.steer_control import enqueue_request, new_request, poll_requests

REPO = Path(__file__).resolve().parent.parent

CURSOR = resume_command("cursor", ("cursor-agent", "--output-format", "stream-json", "-p", "--force"))
UNSUPPORTED = resume_command("cursor", ("cursor-agent",))
KEYS = ["type", "phase", "request_id", "op", "actor", "status", "detail", "text", "budget", "paused", "cancel"]
QUIET = {"budget": None, "paused": None, "cancel": False}


def _request(phase, op, *, text=None, resume=CURSOR, session_id="S-1"):
    return State(phase, resume), Steer(new_request("job1", op, "max", text=text), session_id)


def _fields(op, text, status, detail):
    return {"op": op, "actor": "max", "status": status, "detail": detail, "text": text}


CASES = {
    "running-nudge": (_request(Phase.RUNNING, "nudge", text="rebase"),
                      {"phase": "running", **_fields("nudge", "rebase", "applied", ""), **QUIET}),
    "running-pause": (_request(Phase.RUNNING, "pause"),
                      {"phase": "paused", **_fields("pause", None, "applied", ""),
                       "budget": "pause", "paused": True, "cancel": False}),
    "paused-resume": (_request(Phase.PAUSED, "resume"),
                      {"phase": "running", **_fields("resume", None, "applied", ""),
                       "budget": "resume", "paused": False, "cancel": False}),
    "paused-nudge": (_request(Phase.PAUSED, "nudge", text="look"),
                     {"phase": "paused_turn", **_fields("nudge", "look", "applied", ""),
                      "budget": "resume", "paused": None, "cancel": False}),
    "running-stop": (_request(Phase.RUNNING, "stop"),
                     {"phase": "stopping", **_fields("stop", None, "applied", ""), **QUIET, "cancel": True}),
    "stopping-nudge": (_request(Phase.STOPPING, "nudge", text="hi"),
                       {"phase": "stopping", **_fields("nudge", "hi", "rejected", "stopping"), **QUIET}),
    "unsupported-resume": (_request(Phase.PAUSED, "resume", resume=UNSUPPORTED),
                           {"phase": "paused", **_fields("resume", None, "rejected", "steer-unsupported"), **QUIET}),
    "no-session-id": (_request(Phase.RUNNING, "nudge", text="hi", session_id=None),
                      {"phase": "running", **_fields("nudge", "hi", "failed", "no-session-id-yet"), **QUIET}),
    "exit-paused-turn": ((State(Phase.PAUSED_TURN, CURSOR), ChildExited()),
                         {"phase": "paused", "budget": "pause", "paused": None, "cancel": False}),
    "exit-running": ((State(Phase.RUNNING, CURSOR), ChildExited()), {"phase": "stopping", **QUIET}),
}


def _line(prior: State, event: Steer | ChildExited) -> bytes:
    state, actions = step(prior, event)
    return transition_line(state, event, actions)


@pytest.mark.parametrize(("transition", "expected"), CASES.values(), ids=CASES.keys())
def test_transition_line_encodes_one_reducer_step(transition, expected) -> None:
    prior, event = transition
    line = _line(prior, event)
    request = getattr(event, "request", None)
    want = dict.fromkeys(KEYS) | {"type": "orch_steer", "request_id": request and request.id} | expected
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    decoded = json.loads(line)
    assert decoded == want
    assert list(decoded) == KEYS
    assert b"S-1" not in line


def test_transition_line_keeps_multi_line_unicode_text_on_one_line() -> None:
    text = "first\nsecond é日本 \U0001f600"
    line = _line(*_request(Phase.RUNNING, "nudge", text=text))
    assert line.count(b"\n") == 1 and line.isascii()
    assert json.loads(line)["text"] == text


FAKE_HARNESS = """#!{python}
import json, os, signal, subprocess, sys, time
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
if os.environ.get("FAKE_IGNORE_TERM"):
    signal.signal(signal.SIGTERM, lambda *_: (state / "term").write_text("SIGTERM"))
name = os.path.basename(sys.argv[0])
with (state / "argv.log").open("a") as log:
    log.write(json.dumps([name, *sys.argv[1:]]) + "\\n")
n = len((state / "argv.log").read_text().splitlines())
with (state / "pids").open("a") as pids:
    pids.write(f"{{os.getpid()}}\\n")
helper = os.environ.get("FAKE_HELPER")
if helper:
    out = None if helper == "inherit" else subprocess.DEVNULL
    sleeper = subprocess.Popen(["sleep", "90"], stdout=out)
    with (state / "helpers").open("a") as helpers:
        helpers.write(f"{{sleeper.pid}}\\n")
init = ({{"type": "system", "subtype": "init", "session_id": "S-1"}} if name == "cursor-agent"
        else {{"event": "init", "init": {{}}, "conversation_id": "c3b6"}})
printed = json.dumps(init).encode() + b"\\n" + {marker!r} + f"tail-{{n}}".encode()
(state / f"out-{{n}}").write_bytes(printed)
sys.stdout.buffer.write(printed)
sys.stdout.buffer.flush()
if os.environ.get("FAKE_EXIT"):
    sys.exit(0)
while True:
    time.sleep(60)
"""
MARKER = b"\xff\xfe not utf-8\n"
JOB = "job1"
HARNESSES = {
    "cursor": (["cursor-agent", "--output-format", "stream-json", "-p", "hello", "--force"],
               lambda sid, text: ["cursor-agent", "--resume", sid, "--output-format", "stream-json", "-p", text,
                                  "--force"],
               "S-1"),
    "gemini": (["agy", "-p", "hello", "--output-format", "stream-json"],
               lambda sid, text: ["agy", "--conversation", sid, "-p", text, "--output-format", "stream-json"],
               "c3b6"),
}


def _install_fakes(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir, state = tmp_path / "bin", tmp_path / "state"
    bin_dir.mkdir()
    state.mkdir()
    script = FAKE_HARNESS.format(python=sys.executable, marker=MARKER)
    for name in ("cursor-agent", "agy"):
        (bin_dir / name).write_text(script)
        (bin_dir / name).chmod(0o755)
    return bin_dir, state


def _wait(predicate, what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class _Reader:
    def __init__(self, stream) -> None:
        self.data = b""
        self._stream = stream
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        while chunk := os.read(self._stream.fileno(), 65536):
            self.data += chunk

    def join(self) -> bytes:
        self._thread.join(10)
        return self.data


def _ack(path: Path) -> dict | None:
    return json.loads(path.read_bytes()).get("ack")


def _steer(spool: Path, op: str, text: str | None = None) -> Path:
    path = enqueue_request(spool, new_request(JOB, op, "max", text=text))
    _wait(lambda: _ack(path), f"{op} ack")
    body = json.loads(path.read_bytes())
    assert body["ack"]["status"] == "applied"
    assert body["id"] not in {request.id for request in poll_requests(spool, JOB)}
    return path


def _steer_run(bin_dir: Path, state: Path, spool: Path, harness: str, argv: list[str], **env: str):
    return subprocess.Popen(
        [sys.executable, str(REPO / "bin" / "orch"), "steer-run", "--spool", str(spool), "--job-id", JOB,
         "--harness", harness, "--", *argv],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_STATE": str(state), **env},
    )


@pytest.mark.parametrize("harness", HARNESSES)
def test_steer_run_relaunches_pauses_resumes_and_stops_the_harness(tmp_path: Path, harness: str) -> None:
    argv, resumed, session_id = HARNESSES[harness]
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, harness, argv)
    reader = _Reader(proc.stdout)
    try:
        def launched(n: int) -> None:
            _wait(lambda: reader.data.count(MARKER) == n, f"launch {n} output")

        launched(1)
        _steer(spool, "nudge", "rebase")
        launched(2)
        _steer(spool, "pause")
        pids = [int(pid) for pid in _lines(state / "pids")]
        assert _gone(pids[1]), "no child runs once the pause is acked"
        time.sleep(3 * device_steer.POLL_SECONDS)
        assert len(_lines(state / "argv.log")) == 2, "a paused run launches nothing"
        _steer(spool, "resume")
        launched(3)
        _steer(spool, "stop")
        assert proc.wait(10) == 143
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stdout = reader.join()

    assert [json.loads(line) for line in _lines(state / "argv.log")] == [
        argv, resumed(session_id, "rebase"), resumed(session_id, RESUME_TEXT)
    ]
    pids = [int(pid) for pid in _lines(state / "pids")]
    assert len(pids) == 3 and all(_gone(pid) for pid in pids)
    steer = [line + b"\n" for line in stdout.split(b"\n") if line.startswith(b'{"type":"orch_steer"')]
    assert [(json.loads(line)["op"], json.loads(line)["phase"]) for line in steer] == [
        ("nudge", "running"), ("pause", "paused"), ("resume", "running"), ("stop", "stopping")
    ]
    nudge, pause, resume, stop = steer
    printed = [(state / f"out-{n}").read_bytes() for n in (1, 2, 3)]
    heads, tails = zip(*((out[: out.rindex(b"\n") + 1], out[out.rindex(b"\n") + 1 :]) for out in printed))
    assert all(tail.startswith(b"tail-") for tail in tails)
    assert stdout == (
        heads[0] + nudge + tails[0]
        + heads[1] + pause + tails[1]
        + b"\n" + resume
        + heads[2] + stop + tails[2]
    )


def test_steer_run_kills_a_child_that_ignores_sigterm_after_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    monkeypatch.setattr(device_steer, "KILL_GRACE_SECONDS", 0.5)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_STATE", str(state))
    monkeypatch.setenv("FAKE_IGNORE_TERM", "1")
    result: list[int] = []
    worker = threading.Thread(target=lambda: result.append(cli.main(
        ["steer-run", "--spool", str(spool), "--job-id", JOB, "--harness", "cursor", "--",
         *HARNESSES["cursor"][0]]
    )))
    worker.start()
    _wait(lambda: _lines(state / "pids"), "the child's pid")
    pid = int(_lines(state / "pids")[0])
    stopped_at = time.monotonic()
    enqueue_request(spool, new_request(JOB, "stop", "max"))
    worker.join(10)

    assert result == [143]
    assert time.monotonic() - stopped_at >= 0.5
    assert (state / "term").read_text() == "SIGTERM"
    assert _gone(pid)
    assert b'"op":"stop"' in capfdbinary.readouterr().out


@pytest.mark.parametrize(
    ("ending", "helper"), [("stop", "inherit"), ("pause", "devnull"), ("exit", "inherit")]
)
def test_steer_run_leaves_none_of_the_harness_running(tmp_path: Path, ending: str, helper: str) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    env = {"FAKE_HELPER": helper} | ({"FAKE_EXIT": "1"} if ending == "exit" else {})
    proc = _steer_run(bin_dir, state, spool, "cursor", HARNESSES["cursor"][0], **env)
    reader = _Reader(proc.stdout)
    try:
        _wait(lambda: _lines(state / "helpers"), "the helper's pid")
        [helper_pid] = [int(pid) for pid in _lines(state / "helpers")]
        if ending == "exit":
            assert proc.wait(10) == 0
        else:
            _steer(spool, ending)
            assert _gone(helper_pid), f"the helper still runs once the {ending} is acked"
            if ending == "pause":
                _steer(spool, "stop")
            assert proc.wait(10) == 143
        _wait(lambda: _gone(helper_pid), "the helper to be reaped", timeout=2)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for pid in _lines(state / "helpers"):
            if not _gone(int(pid)):
                os.kill(int(pid), 9)
    assert MARKER in reader.join()


DEEP = b'{"nested":' + b"[" * 10000 + b"0" + b"]" * 10000 + b"}\n"
UNPARSED = DEEP + b'{"type":"system","subtype":"init","session_id":"S-1"}\n' + b"then\xff\n"


def test_steer_run_copies_lines_its_session_parser_cannot_read(tmp_path: Path) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    (bin_dir / "cursor-agent").write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write({UNPARSED!r})\n"
    )
    proc = _steer_run(bin_dir, state, tmp_path / "spool", "cursor", HARNESSES["cursor"][0])
    stdout, stderr = proc.communicate(timeout=10)
    assert (proc.returncode, stdout[: len(UNPARSED)]) == (0, UNPARSED)
    assert json.loads(stdout[len(UNPARSED) :])["type"] == "orch_steer"
    assert b"Traceback" not in stderr


def _outcomes(spool: Path, paths: list[Path]) -> list[tuple[str, str] | None]:
    acks = [_ack(path) for path in paths]
    assert poll_requests(spool, JOB) == []
    return [ack and (ack["status"], ack["detail"]) for ack in acks]


@pytest.mark.parametrize("phase", ["running", "paused"])
def test_steer_run_rejects_requests_queued_behind_a_stop(tmp_path: Path, phase: str) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "cursor", HARNESSES["cursor"][0])
    reader = _Reader(proc.stdout)
    try:
        _wait(lambda: MARKER in reader.data, "launch output")
        if phase == "paused":
            _steer(spool, "pause")
        queued = [enqueue_request(spool, new_request(JOB, "stop", "max")),
                  enqueue_request(spool, new_request(JOB, "nudge", "max", text="late"))]
        assert proc.wait(10) == 143
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert _outcomes(spool, queued) == [("applied", ""), ("rejected", "stopping")]
    steer = [json.loads(line) for line in reader.join().split(b"\n") if line.startswith(b'{"type":"orch_steer"')]
    assert [(line["op"], line["status"]) for line in steer][-2:] == [("stop", "applied"), ("nudge", "rejected")]


def test_steer_run_rejects_queued_requests_when_the_harness_cannot_start(tmp_path: Path) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    queued = [enqueue_request(spool, new_request(JOB, "nudge", "max", text="early"))]
    proc = _steer_run(bin_dir, state, spool, "cursor", ["no-such-harness"])
    proc.communicate(timeout=10)
    assert proc.returncode == 127
    assert _outcomes(spool, queued) == [("rejected", "stopping")]


def test_steer_run_ends_the_harness_when_its_output_breaks(tmp_path: Path) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    proc = _steer_run(bin_dir, state, tmp_path / "spool", "cursor", HARNESSES["cursor"][0])
    proc.stdout.close()
    try:
        _wait(lambda: _lines(state / "pids"), "the child's pid")
        assert proc.wait(10) != 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    _wait(lambda: _gone(int(_lines(state / "pids")[0])), "the child to be reaped", timeout=2)
    assert b"steer-run: copying cursor-agent output failed" in proc.stderr.read()
