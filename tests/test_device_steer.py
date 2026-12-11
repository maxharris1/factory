from __future__ import annotations

import array
import fcntl
import json
import os
import signal
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

import pytest

from lib import cli, device_steer
from lib.device_steer import transition_line
from lib.harnesses import codex_steer
from lib.harnesses.claude_steer import continuation, interrupt_frame, steer_argv, user_frame
from lib.harnesses.resume_steer import RESUME_TEXT, ChildExited, Phase, State, Steer, resume_command, step
from lib.steer_control import enqueue_request, new_request, poll_requests

REPO = Path(__file__).resolve().parent.parent

CURSOR = resume_command("cursor", ("cursor-agent", "--output-format", "stream-json", "-p", "--force"))
UNSUPPORTED = resume_command("cursor", ("cursor-agent",))
KEYS = ["type", "phase", "request_id", "op", "actor", "status", "detail", "text", "pinned_to_pr", "budget", "paused",
        "cancel"]
QUIET = {"budget": None, "paused": None, "cancel": False}


def _request(phase, op, *, text=None, resume=CURSOR, session_id="S-1", pin_to_pr=False):
    return State(phase, resume), Steer(new_request("job1", op, "max", text=text, pin_to_pr=pin_to_pr), session_id)


def _fields(op, text, status, detail, pinned_to_pr=False):
    return {"op": op, "actor": "max", "status": status, "detail": detail, "text": text, "pinned_to_pr": pinned_to_pr}


CASES = {
    "running-nudge": (_request(Phase.RUNNING, "nudge", text="rebase"),
                      {"phase": "running", **_fields("nudge", "rebase", "applied", ""), **QUIET}),
    "running-nudge-pinned": (_request(Phase.RUNNING, "nudge", text="rebase", pin_to_pr=True),
                             {"phase": "running", **_fields("nudge", "rebase", "applied", "", True), **QUIET}),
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
if os.environ.get("FAKE_RECORD_SIGNALS"):
    def _record(sig, _):
        with (state / "signals").open("a") as log:
            log.write(f"{{signal.Signals(sig).name}}\\n")
        os._exit(128 + sig)
    for _sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(_sig, _record)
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


def _steer(spool: Path, op: str, text: str | None = None, *, pin_to_pr: bool = False) -> Path:
    path = enqueue_request(spool, new_request(JOB, op, "max", text=text, pin_to_pr=pin_to_pr))
    _wait(lambda: _ack(path), f"{op} ack")
    body = json.loads(path.read_bytes())
    assert body["ack"]["status"] == "applied"
    assert body["id"] not in {request.id for request in poll_requests(spool, JOB)}
    return path


def _steer_run(bin_dir: Path, state: Path, spool: Path, harness: str, argv: list[str], stdin=subprocess.DEVNULL,
               **env: str):
    return subprocess.Popen(
        [sys.executable, str(REPO / "bin" / "orch"), "steer-run", "--spool", str(spool), "--job-id", JOB,
         "--harness", harness, "--", *argv],
        stdin=stdin,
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


def _read_until(proc: subprocess.Popen[bytes], marker: bytes) -> None:
    data = b""
    while marker not in data:
        chunk = os.read(proc.stdout.fileno(), 65536)
        assert chunk, "steer-run output ended early"
        data += chunk


@pytest.mark.parametrize("phase", ["running", "paused"])
def test_steer_run_stops_the_harness_after_its_reader_goes_away(tmp_path: Path, phase: str) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "cursor", HARNESSES["cursor"][0])
    try:
        _read_until(proc, MARKER)
        if phase == "paused":
            _steer(spool, "pause")
        proc.stdout.close()
        stop = enqueue_request(spool, new_request(JOB, "stop", "max"))
        assert proc.wait(10) == 143
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for pid in _lines(state / "pids"):
            if not _gone(int(pid)):
                os.kill(int(pid), 9)
    assert _outcomes(spool, [stop]) == [("applied", "")]
    assert all(_gone(int(pid)) for pid in _lines(state / "pids"))
    assert b"Traceback" not in proc.stderr.read()


@pytest.mark.parametrize("closed", ["stdout", "stderr"])
def test_steer_run_settles_requests_after_its_reader_goes_away(tmp_path: Path, closed: str) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    queued = [enqueue_request(spool, new_request(JOB, "nudge", "max", text="early"))]
    proc = _steer_run(bin_dir, state, spool, "cursor", ["no-such-harness"])
    getattr(proc, closed).close()
    assert proc.wait(10) == 127
    assert _outcomes(spool, queued) == [("rejected", "stopping")]


def test_steer_run_waits_for_a_slow_reader_to_take_all_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    printed = tmp_path / "printed"
    printed.write_bytes(b"x" * 262144 + b"\n" + b"hello\n" * 2000)
    read_end, write_end = os.pipe()
    monkeypatch.setattr(device_steer, "OUTPUT_GRACE_SECONDS", 0.2)
    with open(write_end, "w") as stdout, open(read_end, "rb") as pipe:
        monkeypatch.setattr(sys, "stdout", stdout)
        result: list[int] = []
        worker = threading.Thread(
            target=lambda: result.append(device_steer.run(tmp_path / "spool", JOB, "cursor", ["cat", str(printed)])),
            daemon=True,
        )
        worker.start()
        time.sleep(1.0)
        assert worker.is_alive(), "steer-run returned before its reader took the output"
        reader = _Reader(pipe)
        worker.join(10)
        monkeypatch.undo()
        stdout.close()
        out = reader.join()
    assert result == [0]
    assert out.startswith(printed.read_bytes())
    assert json.loads(out[len(printed.read_bytes()) :])["type"] == "orch_steer"


def test_steer_run_returns_while_an_escaped_process_holds_the_output_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    pidfile = tmp_path / "escaped"
    script = tmp_path / "escape"
    script.write_text(
        f"#!{sys.executable}\nimport subprocess, sys\n"
        "sleeper = subprocess.Popen(['sleep', '30'], start_new_session=True)\n"
        f"open({str(pidfile)!r}, 'w').write(str(sleeper.pid))\n"
        "sys.stdout.write('hi\\n')\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(device_steer, "OUTPUT_GRACE_SECONDS", 0.2)
    try:
        started = time.monotonic()
        assert device_steer.run(tmp_path / "spool", JOB, "cursor", [str(script)]) == 0
        assert time.monotonic() - started < 5
    finally:
        if pidfile.exists() and not _gone(int(pidfile.read_text())):
            os.kill(int(pidfile.read_text()), 9)
    out, err = capfdbinary.readouterr()
    assert out.startswith(b"hi\n")
    assert b"output is still open" in err


STALLED = """#!{python}
import os, signal, sys, time
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
signal.signal(signal.SIGTERM, lambda *_: ((state / "term").touch(), os._exit(0)))
(state / "pids").write_text(f"{{os.getpid()}}\\n")
sys.stdout.buffer.write(b'{{"type":"system","subtype":"init","session_id":"S-1"}}\\n' + b"x" * 262144 + b"\\n")
sys.stdout.buffer.flush()
(state / "printed").touch()
while True:
    time.sleep(60)
"""


@pytest.mark.parametrize("ending", ["stop", "pause"])
def test_steer_run_ends_the_harness_while_its_reader_is_stalled(tmp_path: Path, ending: str) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    (bin_dir / "cursor-agent").write_text(STALLED.format(python=sys.executable))
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "cursor", HARNESSES["cursor"][0])
    try:
        _wait(lambda: (state / "printed").exists(), "the child to finish printing")
        [pid] = [int(pid) for pid in _lines(state / "pids")]
        if ending == "pause":
            _steer(spool, "pause")
            assert _gone(pid), "no child runs once the pause is acked"
        stop = enqueue_request(spool, new_request(JOB, "stop", "max"))
        assert proc.wait(20) == 143
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for pid in _lines(state / "pids"):
            if not _gone(int(pid)):
                os.kill(int(pid), 9)
    assert (state / "term").exists()
    assert _outcomes(spool, [stop]) == [("applied", "")]


CHATTY = """#!{python}
import subprocess, sys, time

helper = subprocess.Popen(
    [sys.executable, "-c", "import time\\nwhile True:\\n    print('helper', flush=True)\\n    time.sleep(0.2)"],
    start_new_session=True,
)
sys.stdout.write('{{"type":"system","subtype":"init","session_id":"S-1"}}\\n')
sys.stdout.flush()
open({pidfile!r}, "w").write(str(helper.pid))
time.sleep(60)
"""


def _run_in_thread(argv: list[str]) -> tuple[threading.Thread, list[int]]:
    result: list[int] = []
    worker = threading.Thread(target=lambda: result.append(cli.main(
        ["steer-run", "--spool", str(argv[0]), "--job-id", JOB, "--harness", "cursor", "--", *argv[1:]]
    )), daemon=True)
    worker.start()
    return worker, result


def test_steer_run_stops_while_an_escaped_process_keeps_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    pidfile = tmp_path / "helper"
    script = tmp_path / "cursor-agent"
    script.write_text(CHATTY.format(python=sys.executable, pidfile=str(pidfile)))
    script.chmod(0o755)
    spool = tmp_path / "spool"
    monkeypatch.setattr(device_steer, "OUTPUT_GRACE_SECONDS", 0.5)
    try:
        worker, result = _run_in_thread([str(spool), str(script), "-p", "hello"])
        _wait(pidfile.exists, "the helper's pid")
        stopped_at = time.monotonic()
        enqueue_request(spool, new_request(JOB, "stop", "max"))
        worker.join(10)
        assert result == [143]
        assert time.monotonic() - stopped_at < 5
        assert not _gone(int(pidfile.read_text()))
    finally:
        if pidfile.exists() and not _gone(int(pidfile.read_text())):
            os.kill(int(pidfile.read_text()), 9)
    assert b'"op":"stop"' in capfdbinary.readouterr().out


RELAUNCHED = """#!{python}
import subprocess, sys, time

if "--resume" in sys.argv:
    sys.stdout.write("SECOND-LAUNCH\\n")
    sys.exit(0)
sleeper = subprocess.Popen(["sleep", "25"], start_new_session=True)
sys.stdout.write('{{"type":"system","subtype":"init","session_id":"S-1"}}\\n')
sys.stdout.flush()
open({pidfile!r}, "w").write(str(sleeper.pid))
time.sleep(60)
"""


def test_steer_run_copies_a_relaunch_after_an_escaped_process_held_the_last_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    pidfile = tmp_path / "escaped"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "cursor-agent").write_text(RELAUNCHED.format(python=sys.executable, pidfile=str(pidfile)))
    (bin_dir / "cursor-agent").chmod(0o755)
    spool = tmp_path / "spool"
    monkeypatch.setattr(device_steer, "OUTPUT_GRACE_SECONDS", 0.2)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    try:
        worker, result = _run_in_thread([str(spool), *HARNESSES["cursor"][0]])
        _wait(pidfile.exists, "the escaped pid")
        _steer(spool, "nudge", "again")
        worker.join(10)
        assert result == [0]
    finally:
        if pidfile.exists() and not _gone(int(pidfile.read_text())):
            os.kill(int(pidfile.read_text()), 9)
    out, err = capfdbinary.readouterr()
    assert b"\nSECOND-LAUNCH\n" in out
    assert b"output is still open" in err


@pytest.mark.parametrize("op", ["nudge", "stop"])
def test_steer_run_settles_queued_requests_when_its_output_breaks(tmp_path: Path, op: str) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    queued = enqueue_request(spool, new_request(JOB, op, "max", text="early" if op == "nudge" else None))
    proc = _steer_run(bin_dir, state, spool, "cursor", ["printf", "done\\n"])
    proc.stdout.close()
    proc.wait(10)
    assert _ack(queued) is not None
    assert poll_requests(spool, JOB) == []


SLOW_EXIT = """#!{python}
import os, signal, sys, time

def shut_down(*_):
    time.sleep({delay})
    sys.stdout.buffer.write({payload!r})
    sys.stdout.buffer.flush()
    os._exit(0)

signal.signal(signal.SIGTERM, shut_down)
sys.stdout.write('{{"type":"system","subtype":"init","session_id":"S-1"}}\\n')
sys.stdout.flush()
open({ready!r}, "w").close()
while True:
    time.sleep(60)
"""


SHUTDOWN_OUTPUT = {
    "slow-shutdown": (0.6, (b"T" * 1023 + b"\n") * 2048 + b"TAIL-END\n", 65536, 0.005),
    "slow-reader": (0.0, (b"T" * 1023 + b"\n") * 2048 + b"TAIL-END\n", 65536, 0.02),
    "one-long-line": (0.6, b"T" * (4 << 20) + b"TAIL-END", 16384, 0.004),
    "long-line-slow-reader": (0.0, b"Y" * (1 << 20) + b"\nTAIL-END\n", 8192, 0.01),
}


@pytest.mark.parametrize(("delay", "payload", "size", "pause"), SHUTDOWN_OUTPUT.values(), ids=SHUTDOWN_OUTPUT.keys())
def test_steer_run_keeps_a_stopped_childs_shutdown_output_while_its_reader_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delay: float, payload: bytes, size: int, pause: float
) -> None:
    ready = tmp_path / "ready"
    script = tmp_path / "cursor-agent"
    script.write_text(SLOW_EXIT.format(python=sys.executable, delay=delay, payload=payload, ready=str(ready)))
    script.chmod(0o755)
    spool = tmp_path / "spool"
    monkeypatch.setattr(device_steer, "OUTPUT_GRACE_SECONDS", 0.3)
    read_end, write_end = os.pipe()
    received = bytearray()

    def read() -> None:
        while chunk := os.read(read_end, size):
            received.extend(chunk)
            time.sleep(pause)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    with open(write_end, "w") as stdout:
        monkeypatch.setattr(sys, "stdout", stdout)
        worker, result = _run_in_thread([str(spool), str(script), "-p", "hello"])
        _wait(ready.exists, "the child's SIGTERM handler")
        stop = enqueue_request(spool, new_request(JOB, "stop", "max"))
        worker.join(30)
        monkeypatch.undo()
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, write_end)
        os.close(devnull)
    reader.join(10)
    os.close(read_end)
    assert result == [143]
    assert _outcomes(spool, [stop]) == [("applied", "")]
    assert payload in received


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_steer_run_forwards_a_signal_to_the_harness_and_exits(tmp_path: Path, signum: signal.Signals) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "cursor", HARNESSES["cursor"][0], FAKE_RECORD_SIGNALS="1")
    reader = _Reader(proc.stdout)
    try:
        _wait(lambda: MARKER in reader.data, "launch output")
        [child_pid] = [int(pid) for pid in _lines(state / "pids")]
        proc.send_signal(signum)
        assert proc.wait(10) == 128 + signum
        assert _lines(state / "signals")[:1] == [signum.name]
        assert _gone(child_pid)
        assert len(_lines(state / "argv.log")) == 1
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for pid in _lines(state / "pids"):
            if not _gone(int(pid)):
                os.kill(int(pid), 9)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_steer_run_exits_on_signal_while_paused(tmp_path: Path, signum: signal.Signals) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "cursor", HARNESSES["cursor"][0])
    reader = _Reader(proc.stdout)
    try:
        _wait(lambda: MARKER in reader.data, "launch output")
        _steer(spool, "pause")
        proc.send_signal(signum)
        assert proc.wait(10) == 128 + signum
        assert len(_lines(state / "argv.log")) == 1
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for pid in _lines(state / "pids"):
            if not _gone(int(pid)):
                os.kill(int(pid), 9)


def test_steer_run_runs_an_unsupported_argv_unchanged_and_rejects_steering(tmp_path: Path) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    argv = ["cursor-agent", "--output-format", "stream-json", "--force"]
    proc = _steer_run(bin_dir, state, spool, "cursor", argv)
    reader = _Reader(proc.stdout)
    try:
        _wait(lambda: MARKER in reader.data, "launch output")
        nudge = enqueue_request(spool, new_request(JOB, "nudge", "max", text="rebase"))
        pause = enqueue_request(spool, new_request(JOB, "pause", "max"))
        resume = enqueue_request(spool, new_request(JOB, "resume", "max"))
        _wait(lambda: all(_ack(p) for p in (nudge, pause, resume)), "unsupported steer acks")
        stop = enqueue_request(spool, new_request(JOB, "stop", "max"))
        assert proc.wait(10) == 143
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for pid in _lines(state / "pids"):
            if not _gone(int(pid)):
                os.kill(int(pid), 9)
    assert _outcomes(spool, [nudge, pause, resume, stop]) == [
        ("rejected", "steer-unsupported"),
        ("rejected", "steer-unsupported"),
        ("rejected", "steer-unsupported"),
        ("applied", ""),
    ]
    assert [json.loads(line) for line in _lines(state / "argv.log")] == [argv]
    stdout = reader.join()
    stripped = b"".join(
        line for line in stdout.splitlines(keepends=True) if not line.startswith(b'{"type":"orch_steer"')
    )
    assert stripped == (state / "out-1").read_bytes()


FAKE_CLAUDE = """#!{python}
import json, os, signal, subprocess, sys
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
(state / "argv.log").write_text(json.dumps(sys.argv[1:]))
with (state / "pids").open("a") as pids:
    pids.write(f"{{os.getpid()}}\\n")

def emit(event):
    data = event if isinstance(event, bytes) else json.dumps(event).encode() + b"\\n"
    with (state / "printed").open("ab") as printed:
        printed.write(data)
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()

if os.environ.get("FAKE_HELPER"):
    sleeper = subprocess.Popen(["sleep", "90"], stdout=subprocess.DEVNULL)
    (state / "helpers").write_text(f"{{sleeper.pid}}\\n")
if os.environ.get("FAKE_RECORD_SIGNALS"):
    def _record(sig, _):
        with (state / "signals").open("a") as log:
            log.write(f"{{signal.Signals(sig).name}}\\n")
        emit({{"type": "system", "subtype": "shutdown", "payload": "z" * 200000}})
        os._exit(128 + sig)
    for _sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(_sig, _record)
emit({{"type": "system", "subtype": "init", "session_id": "S-1"}})
emit(b"not json \\xff\\n")
if os.environ.get("FAKE_HOLD_STDIN"):
    with (state / "stdin.log").open("ab") as log:
        log.write(sys.stdin.buffer.readline())
    holder = subprocess.Popen(["sleep", "90"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              start_new_session=True)
    (state / "helpers").write_text(f"{{holder.pid}}\\n")
    signal.pause()
for frame in sys.stdin.buffer:
    with (state / "stdin.log").open("ab") as log:
        log.write(frame)
    event = json.loads(frame)
    if event["type"] == "control_request":
        emit({{"type": "control_response", "response": {{"subtype": "success", "request_id": event["request_id"]}}}})
    else:
        emit({{"type": "assistant", "message": {{"content": event["message"]["content"]}}}})
        if os.environ.get("FAKE_FINISH"):
            emit({{"type": "result", "subtype": "success"}})
emit({{"type": "system", "subtype": "eof"}})
"""
CLAUDE_ARGV = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
BRIEF = "Build ticket 7.\nUnicode \u00e9\u65e5"


def _claude_steer_run(tmp_path: Path, **env: str) -> tuple[subprocess.Popen, _Reader, Path, Path]:
    bin_dir, state = _install_fakes(tmp_path)
    (bin_dir / "claude").write_text(FAKE_CLAUDE.format(python=sys.executable))
    (bin_dir / "claude").chmod(0o755)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "claude", CLAUDE_ARGV, stdin=subprocess.PIPE, **env)
    proc.stdin.write(BRIEF.encode())
    proc.stdin.close()
    return proc, _Reader(proc.stdout), state, spool


def _split_steer(stdout: bytes) -> tuple[bytes, list[dict]]:
    child, steer = b"", []
    for line in stdout.splitlines(keepends=True):
        if line.startswith(b'{"type":"orch_steer"'):
            assert line.endswith(b"\n") and line.isascii()
            steer.append(json.loads(line))
        else:
            child += line
    return child, steer


def test_steer_run_starts_claude_with_stream_json_input_and_forwards_the_brief(tmp_path: Path) -> None:
    proc, reader, state, _ = _claude_steer_run(tmp_path, FAKE_FINISH="1")
    try:
        assert proc.wait(10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stdout = reader.join()

    assert json.loads((state / "argv.log").read_text()) == steer_argv(CLAUDE_ARGV)[1:]
    assert steer_argv(CLAUDE_ARGV)[1:3] == ["--input-format", "stream-json"]
    assert (state / "stdin.log").read_bytes() == user_frame(BRIEF)
    assert stdout == (state / "printed").read_bytes()


def test_steer_run_drives_claude_nudge_pause_resume_and_stop(tmp_path: Path) -> None:
    proc, reader, state, spool = _claude_steer_run(tmp_path)
    try:
        _wait(lambda: (state / "stdin.log").exists(), "the brief frame")
        nudge = _steer(spool, "nudge", "rebase", pin_to_pr=True)
        pause = _steer(spool, "pause")
        resume = _steer(spool, "resume")
        stop = _steer(spool, "stop")
        assert proc.wait(10) == 143
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stdout = reader.join()
    ids = [json.loads(path.read_bytes())["id"] for path in (nudge, pause, resume, stop)]

    assert (state / "stdin.log").read_bytes() == (
        user_frame(BRIEF)
        + interrupt_frame(f"interrupt-{ids[0]}") + user_frame("rebase")
        + interrupt_frame(f"interrupt-{ids[1]}")
        + user_frame(continuation(None))
        + interrupt_frame(f"interrupt-{ids[3]}")
    )
    child, steer = _split_steer(stdout)
    assert child == (state / "printed").read_bytes()
    assert child.endswith(b'{"type": "system", "subtype": "eof"}\n')
    assert all(list(line) == KEYS for line in steer)

    def line(request_id, op, text=None, pinned=False, budget=None, paused=None):
        return {"type": "orch_steer", "phase": None, "request_id": request_id, "op": op, "actor": "max",
                "status": "applied", "detail": "", "text": text, "pinned_to_pr": pinned, "budget": budget,
                "paused": paused, "cancel": False}

    assert steer == [
        line(ids[0], "nudge", "rebase", pinned=True),
        line(ids[1], "pause", budget="pause", paused=True),
        line(ids[2], "resume", budget="resume", paused=False),
        line(ids[3], "stop"),
    ]


FLOODING_CLAUDE = """#!{python}
import json, os, sys
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
sys.stdin.buffer.readline()
(state / "pids").write_text(f"{{os.getpid()}}\\n")
record = json.dumps({{"type": "assistant", "message": {{"content": "x" * 4096}}}}).encode() + b"\\n"
(state / "printed").touch()
for _ in range(1024):
    sys.stdout.buffer.write(record)
sys.stdout.buffer.flush()
for _ in sys.stdin.buffer:
    pass
"""


def test_steer_run_stops_claude_while_its_reader_is_stalled(tmp_path: Path) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    (bin_dir / "claude").write_text(FLOODING_CLAUDE.format(python=sys.executable))
    (bin_dir / "claude").chmod(0o755)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "claude", CLAUDE_ARGV, stdin=subprocess.PIPE)
    proc.stdin.write(BRIEF.encode())
    proc.stdin.close()
    try:
        _wait(lambda: (state / "printed").exists(), "the child to start flooding")
        stop = enqueue_request(spool, new_request(JOB, "stop", "max"))
        assert proc.wait(20) == 143
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for pid in _lines(state / "pids"):
            if not _gone(int(pid)):
                os.kill(int(pid), 9)
    assert _outcomes(spool, [stop]) == [("applied", "")]


ESCAPING_CLAUDE = """#!{python}
import json, os, subprocess, sys
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
sys.stdin.buffer.readline()
sys.stdout.write(json.dumps({{"type": "system", "subtype": "init", "session_id": "S-1"}}) + "\\n")
sys.stdout.flush()
helper = subprocess.Popen(["sleep", "30"], start_new_session=True)
(state / "pids").write_text(f"{{os.getpid()}}\\n{{helper.pid}}\\n")
"""


@pytest.mark.parametrize("op", ["nudge", "pause", "stop"])
def test_steer_run_rejects_claude_requests_once_claude_has_exited(tmp_path: Path, op: str) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    (bin_dir / "claude").write_text(ESCAPING_CLAUDE.format(python=sys.executable))
    (bin_dir / "claude").chmod(0o755)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "claude", CLAUDE_ARGV, stdin=subprocess.PIPE)
    proc.stdin.write(BRIEF.encode())
    proc.stdin.close()
    reader = _Reader(proc.stdout)
    try:
        _wait(lambda: len(_lines(state / "pids")) == 2, "the helper to start")
        primary, helper = (int(pid) for pid in _lines(state / "pids"))
        _wait(lambda: _gone(primary), "the wrapper to reap Claude")
        request = enqueue_request(spool, new_request(JOB, op, "max", text="change"))
        _wait(lambda: _ack(request), f"{op} ack")
        assert proc.wait(20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for pid in _lines(state / "pids"):
            if not _gone(int(pid)):
                os.kill(int(pid), 9)
    assert _outcomes(spool, [request]) == [("rejected", "session ended")]
    _, steer = _split_steer(reader.join())
    assert [(line["op"], line["status"]) for line in steer] == [(op, "rejected")]


def _reap(proc: subprocess.Popen, state: Path) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.wait()
    for pid in _lines(state / "pids") + _lines(state / "helpers"):
        if not _gone(int(pid)):
            os.kill(int(pid), 9)


@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_steer_run_ends_claudes_process_group_on_signal_and_flushes_its_output(
    tmp_path: Path, signum: signal.Signals, paused: bool
) -> None:
    proc, reader, state, spool = _claude_steer_run(tmp_path, FAKE_HELPER="1", FAKE_RECORD_SIGNALS="1")
    try:
        _wait(lambda: (state / "stdin.log").exists() and (state / "helpers").exists(), "the brief and the helper")
        if paused:
            _steer(spool, "pause")
        [claude] = [int(pid) for pid in _lines(state / "pids")]
        [helper] = [int(pid) for pid in _lines(state / "helpers")]
        proc.send_signal(signum)
        assert proc.wait(10) == 128 + signum
        assert _lines(state / "signals") == [signum.name]
        assert _gone(claude) and _gone(helper)
    finally:
        _reap(proc, state)
    child, steer = _split_steer(reader.join())
    assert child == (state / "printed").read_bytes()
    assert child.endswith(b'"payload": "' + b"z" * 200000 + b'"}\n')
    assert [(line["op"], line["status"]) for line in steer] == ([("pause", "applied")] if paused else [])


def test_steer_run_rejects_queued_claude_requests_when_claude_cannot_start(tmp_path: Path) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    queued = enqueue_request(spool, new_request(JOB, "nudge", "max", text="early", pin_to_pr=True))
    proc = _steer_run(bin_dir, state, spool, "claude", ["no-such-claude", "-p"])
    stdout, _ = proc.communicate(timeout=10)
    assert proc.returncode == 127
    assert _outcomes(spool, [queued]) == [("rejected", "session ended")]
    _, steer = _split_steer(stdout)
    assert steer == [{
        "type": "orch_steer", "phase": None, "request_id": json.loads(queued.read_bytes())["id"], "op": "nudge",
        "actor": "max", "status": "rejected", "detail": "session ended", "text": "early", "pinned_to_pr": True,
        "budget": None, "paused": None, "cancel": False,
    }]


def _stdin_pipe_full(pid: int) -> bool:
    try:
        fd = os.open(f"/proc/{pid}/fd/0", os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        queued = array.array("i", [0])
        fcntl.ioctl(fd, termios.FIONREAD, queued)
        unmerged_tails = 2 * os.sysconf("SC_PAGE_SIZE")
        return queued[0] >= max(fcntl.fcntl(fd, fcntl.F_GETPIPE_SZ) - unmerged_tails, 1)
    finally:
        os.close(fd)


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc to see Claude's stdin fill")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_steer_run_ends_on_signal_while_a_detached_helper_holds_claudes_full_stdin(
    tmp_path: Path, signum: signal.Signals
) -> None:
    proc, reader, state, spool = _claude_steer_run(tmp_path, FAKE_HOLD_STDIN="1")
    try:
        _wait(lambda: (state / "stdin.log").exists() and (state / "helpers").exists(), "the brief and the holder")
        for _ in range(2):
            enqueue_request(spool, new_request(JOB, "nudge", "max", text="\U0001f600" * 4000))
        [claude] = [int(pid) for pid in _lines(state / "pids")]
        [holder] = [int(pid) for pid in _lines(state / "helpers")]
        _wait(lambda: _stdin_pipe_full(claude), "the feeder to fill Claude's stdin", timeout=20)
        proc.send_signal(signum)
        assert proc.wait(30) == 128 + signum
        assert not _gone(holder)
    finally:
        _reap(proc, state)
    reader.join()


FAKE_CODEX = """#!{python}
import json, os, signal, subprocess, sys, time
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
(state / "argv.log").write_text(json.dumps(sys.argv[1:]))
with (state / "pids").open("a") as pids:
    pids.write(f"{{os.getpid()}}\\n")

def send(frame):
    sys.stdout.buffer.write(json.dumps(frame, separators=(",", ":")).encode() + b"\\n")
    sys.stdout.buffer.flush()

if os.environ.get("FAKE_HELPER"):
    sleeper = subprocess.Popen(["sleep", "90"], stdout=subprocess.DEVNULL)
    (state / "helpers").write_text(f"{{sleeper.pid}}\\n")
if os.environ.get("FAKE_RECORD_SIGNALS"):
    def _record(sig, _):
        with (state / "signals").open("a") as log:
            log.write(f"{{signal.Signals(sig).name}}\\n")
        send({{"method": "item/completed", "params": {{
            "threadId": "thr-1", "item": {{"id": "bye", "type": "agentMessage", "text": "z" * 200000}},
        }}}})
        os._exit(128 + sig)
    for _sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(_sig, _record)

if "app-server" not in sys.argv:
    (state / "stdin.raw").write_bytes(sys.stdin.buffer.read())
    line = json.dumps({{"type": "thread.started", "thread_id": "exec-1"}}, separators=(",", ":")).encode() + b"\\n"
    (state / "printed").write_bytes(line)
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()
    while True:
        time.sleep(60)

turn_n = 0
for raw in sys.stdin.buffer:
    with (state / "stdin.log").open("ab") as log:
        log.write(raw)
    frame = json.loads(raw)
    method = frame.get("method")
    if method == "initialize":
        send({{"id": frame["id"], "result": {{}}}})
    elif method == "thread/start" and os.environ.get("FAKE_ABORT_THREAD"):
        send({{"id": frame["id"], "error": {{"code": -32600, "message": "no threads today"}}}})
        sys.exit(0)
    elif method == "thread/start":
        send({{"id": frame["id"], "result": {{"thread": {{"id": "thr-1"}}}}}})
    elif method == "turn/start":
        turn_n += 1
        turn_id = f"turn-{{turn_n}}"
        text = frame["params"]["input"][0]["text"]
        send({{"id": frame["id"], "result": {{"turn": {{"id": turn_id}}}}}})
        send({{"method": "turn/started", "params": {{"threadId": "thr-1", "turn": {{"id": turn_id}}}}}})
        if os.environ.get("FAKE_EXIT_MID_RUN"):
            sys.exit(0)
        if os.environ.get("FAKE_FLOOD"):
            (state / "flooding").touch()
            payload = "x" * 4096
            for i in range(1024):
                send({{"method": "item/completed", "params": {{
                    "threadId": "thr-1",
                    "item": {{"id": f"flood-{{i}}", "type": "agentMessage", "text": payload}},
                }}}})
        else:
            send({{"method": "item/completed", "params": {{
                "threadId": "thr-1",
                "item": {{"id": f"msg-{{turn_n}}", "type": "agentMessage", "text": f"echo:{{text}}"}},
            }}}})
        send({{"method": "thread/tokenUsage/updated", "params": {{
            "threadId": "thr-1",
            "tokenUsage": {{"total": {{
                "inputTokens": turn_n * 10, "cachedInputTokens": 0, "outputTokens": turn_n * 5,
            }}}},
        }}}})
        if os.environ.get("FAKE_FAIL_TURN"):
            send({{"method": "turn/completed", "params": {{
                "threadId": "thr-1",
                "turn": {{"id": turn_id, "status": "failed", "error": {{"message": "model melted"}}}},
            }}}})
            sys.exit(0)
        if os.environ.get("FAKE_FINISH") or text == os.environ.get("FAKE_COMPLETE_TEXT"):
            send({{"method": "turn/completed", "params": {{
                "threadId": "thr-1", "turn": {{"id": turn_id, "status": "completed"}},
            }}}})
    elif method == "turn/steer":
        text = frame["params"]["input"][0]["text"]
        send({{"id": frame["id"], "result": {{}}}})
        send({{"method": "item/completed", "params": {{
            "threadId": "thr-1",
            "item": {{"id": f"steer-{{turn_n}}", "type": "agentMessage", "text": f"steered:{{text}}"}},
        }}}})
    elif method == "turn/interrupt":
        send({{"method": "turn/completed", "params": {{
            "threadId": "thr-1", "turn": {{"id": frame["params"]["turnId"], "status": "interrupted"}},
        }}}})
        send({{"id": frame["id"], "result": {{}}}})
"""
CODEX_ARGV = ("codex", "exec", "--json", "-m", "gpt-5.3-codex", "-s", "workspace-write", "-")


def _codex_steer_run(
    tmp_path: Path,
    argv: tuple[str, ...] | list[str] = CODEX_ARGV,
    *,
    brief: str | None = BRIEF,
    close_stdin: bool = True,
    **env: str,
) -> tuple[subprocess.Popen, _Reader, Path, Path]:
    bin_dir, state = _install_fakes(tmp_path)
    (bin_dir / "codex").write_text(FAKE_CODEX.format(python=sys.executable))
    (bin_dir / "codex").chmod(0o755)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "codex", list(argv), stdin=subprocess.PIPE, **env)
    assert proc.stdin is not None
    if brief is not None:
        proc.stdin.write(brief.encode())
        proc.stdin.flush()
    if close_stdin:
        proc.stdin.close()
    return proc, _Reader(proc.stdout), state, spool


def test_steer_run_translates_codex_exec_forwards_brief_and_relays_translated_jsonl(tmp_path: Path) -> None:
    proc, reader, state, _ = _codex_steer_run(tmp_path, FAKE_FINISH="1")
    try:
        assert proc.wait(10) == 0
    finally:
        _reap(proc, state)
    stdout = reader.join()
    expected_plan = codex_steer.launch(CODEX_ARGV, Path.cwd())
    assert isinstance(expected_plan, codex_steer.AppServerLaunch)
    assert json.loads((state / "argv.log").read_text()) == list(expected_plan.argv[1:])
    sent = [json.loads(line) for line in _lines(state / "stdin.log")]
    assert [frame.get("method") for frame in sent] == ["initialize", "initialized", "thread/start", "turn/start"]
    assert sent[2]["params"]["sandbox"] == "workspace-write"
    assert sent[2]["params"]["approvalPolicy"] == "never"
    assert sent[2]["params"]["ephemeral"] is False
    assert sent[3]["params"]["input"][0]["text"] == BRIEF
    child, steer = _split_steer(stdout)
    assert steer == []
    events = [json.loads(line) for line in child.splitlines()]
    assert events == [
        {"type": "thread.started", "thread_id": "thr-1"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "msg-1", "type": "agent_message", "text": f"echo:{BRIEF}"}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}},
    ]


def test_steer_run_uses_inline_codex_prompt_without_reading_stdin(tmp_path: Path) -> None:
    argv = ["codex", "exec", "--json", "-s", "workspace-write", "Fix the bug"]
    proc, reader, state, _ = _codex_steer_run(tmp_path, argv, brief=None, close_stdin=False, FAKE_FINISH="1")
    try:
        assert proc.wait(10) == 0
    finally:
        assert proc.stdin is not None
        proc.stdin.close()
        _reap(proc, state)
    sent = [json.loads(line) for line in _lines(state / "stdin.log")]
    assert sent[3]["params"]["input"][0]["text"] == "Fix the bug"
    child, steer = _split_steer(reader.join())
    assert steer == []
    events = [json.loads(line) for line in child.splitlines()]
    assert events[2] == {
        "type": "item.completed",
        "item": {"id": "msg-1", "type": "agent_message", "text": "echo:Fix the bug"},
    }


def test_steer_run_drives_codex_nudge_pause_resume_and_stop(tmp_path: Path) -> None:
    proc, reader, state, spool = _codex_steer_run(tmp_path, FAKE_COMPLETE_TEXT="check logs")
    try:
        _wait(lambda: b'"type":"turn.started"' in reader.data, "initial turn.started")
        nudge = _steer(spool, "nudge", "rebase", pin_to_pr=True)
        pause = _steer(spool, "pause")
        paused_nudge = _steer(spool, "nudge", "check logs")
        _wait(lambda: b'"type":"turn.completed"' in reader.data, "paused nudge turn.completed")
        resume = _steer(spool, "resume")
        _wait(lambda: reader.data.count(b'"type":"turn.started"') == 3, "resumed turn.started")
        stop = _steer(spool, "stop")
        assert proc.wait(10) == 143
    finally:
        _reap(proc, state)
    stdout = reader.join()
    ids = [json.loads(path.read_bytes())["id"] for path in (nudge, pause, paused_nudge, resume, stop)]
    assert _outcomes(spool, [nudge, pause, paused_nudge, resume, stop]) == [("applied", "")] * 5

    sent = [json.loads(line) for line in _lines(state / "stdin.log")]
    assert [frame.get("method") for frame in sent] == [
        "initialize",
        "initialized",
        "thread/start",
        "turn/start",
        "turn/steer",
        "turn/interrupt",
        "turn/start",
        "turn/start",
        "turn/interrupt",
    ]
    assert sent[4]["params"] == {
        "threadId": "thr-1",
        "expectedTurnId": "turn-1",
        "input": [{"type": "text", "text": "rebase", "text_elements": []}],
    }
    assert sent[5]["params"] == {"threadId": "thr-1", "turnId": "turn-1"}
    assert sent[6]["params"]["input"][0]["text"] == "check logs"
    assert sent[7]["params"]["input"][0]["text"] == continuation(None)
    assert sent[8]["params"] == {"threadId": "thr-1", "turnId": "turn-3"}

    child, steer = _split_steer(stdout)
    assert all(list(line) == KEYS for line in steer)

    def steer_event(request_id=None, op=None, actor=None, status=None, detail=None, text=None, pinned=None, budget=None,
                    paused=None):
        return {
            "type": "orch_steer", "phase": None, "request_id": request_id, "op": op, "actor": actor,
            "status": status, "detail": detail, "text": text, "pinned_to_pr": pinned, "budget": budget,
            "paused": paused, "cancel": False,
        }

    assert steer == [
        steer_event(ids[0], "nudge", "max", "applied", "", "rebase", True),
        steer_event(budget="pause", paused=True),
        steer_event(ids[1], "pause", "max", "applied", "", None, False),
        steer_event(ids[2], "nudge", "max", "applied", "", "check logs", False),
        steer_event(budget="resume", paused=False),
        steer_event(ids[3], "resume", "max", "applied", "", None, False),
        steer_event(ids[4], "stop", "max", "applied", "", None, False),
    ]
    events = [json.loads(line) for line in child.splitlines()]
    assert [event["type"] for event in events] == [
        "thread.started",
        "turn.started",
        "item.completed",
        "item.completed",
        "turn.started",
        "item.completed",
        "turn.completed",
        "turn.started",
        "item.completed",
    ]
    assert events[3]["item"]["text"] == "steered:rebase"
    assert events[5]["item"]["text"] == "echo:check logs"


def test_steer_run_falls_back_to_direct_codex_exec_on_refusal(tmp_path: Path) -> None:
    argv = ["codex", "exec", "--json", "--profile", "dev", "-"]
    proc, reader, state, spool = _codex_steer_run(tmp_path, argv)
    try:
        _wait(lambda: b'"thread_id":"exec-1"' in reader.data, "direct codex exec output")
        nudge = enqueue_request(spool, new_request(JOB, "nudge", "max", text="rebase"))
        pause = enqueue_request(spool, new_request(JOB, "pause", "max"))
        resume = enqueue_request(spool, new_request(JOB, "resume", "max"))
        _wait(lambda: all(_ack(p) for p in (nudge, pause, resume)), "unsupported steer acks")
        stop = enqueue_request(spool, new_request(JOB, "stop", "max"))
        assert proc.wait(10) == 143
    finally:
        _reap(proc, state)
    assert _outcomes(spool, [nudge, pause, resume, stop]) == [
        ("rejected", "steer-unsupported"),
        ("rejected", "steer-unsupported"),
        ("rejected", "steer-unsupported"),
        ("applied", ""),
    ]
    assert json.loads((state / "argv.log").read_text()) == argv[1:]
    assert (state / "stdin.raw").read_bytes() == BRIEF.encode()
    child, _ = _split_steer(reader.join())
    assert child == (state / "printed").read_bytes()
    assert proc.stderr is not None
    assert b"steer-run: steering off: --profile has no app-server form" in proc.stderr.read()


def test_steer_run_stops_codex_while_its_reader_is_stalled(tmp_path: Path) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    (bin_dir / "codex").write_text(FAKE_CODEX.format(python=sys.executable))
    (bin_dir / "codex").chmod(0o755)
    spool = tmp_path / "spool"
    proc = _steer_run(bin_dir, state, spool, "codex", list(CODEX_ARGV), stdin=subprocess.PIPE, FAKE_FLOOD="1")
    assert proc.stdin is not None
    proc.stdin.write(BRIEF.encode())
    proc.stdin.close()
    try:
        _wait(lambda: (state / "flooding").exists(), "codex to start flooding")
        time.sleep(1.0)
        stop = enqueue_request(spool, new_request(JOB, "stop", "max"))
        assert proc.wait(20) == 143
    finally:
        _reap(proc, state)
    assert _outcomes(spool, [stop]) == [("applied", "")]
    assert all(_gone(int(pid)) for pid in _lines(state / "pids"))


@pytest.mark.parametrize("knob", ["FAKE_FAIL_TURN", "FAKE_ABORT_THREAD", "FAKE_EXIT_MID_RUN"],
                         ids=["turn-failed", "protocol-abort", "mid-run-exit"])
def test_steer_run_propagates_codex_failure_on_zero_child_exit(tmp_path: Path, knob: str) -> None:
    proc, reader, state, _ = _codex_steer_run(tmp_path, **{knob: "1"})
    try:
        assert proc.wait(10) == 1
    finally:
        _reap(proc, state)
    assert proc.stderr is not None
    assert b"codex app-server exited 0 but the job failed" in proc.stderr.read()
    child, steer = _split_steer(reader.join())
    assert steer == []
    events = [json.loads(line) for line in child.splitlines()]
    if knob != "FAKE_ABORT_THREAD":
        assert events[:2] == [{"type": "thread.started", "thread_id": "thr-1"}, {"type": "turn.started"}]


def _rejected_line(queued: Path) -> dict:
    return {
        "type": "orch_steer", "phase": None, "request_id": json.loads(queued.read_bytes())["id"], "op": "nudge",
        "actor": "max", "status": "rejected", "detail": "session ended", "text": "early", "pinned_to_pr": True,
        "budget": None, "paused": None, "cancel": False,
    }


def test_steer_run_rejects_queued_codex_requests_when_codex_cannot_start(tmp_path: Path) -> None:
    bin_dir, state = _install_fakes(tmp_path)
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    queued = enqueue_request(spool, new_request(JOB, "nudge", "max", text="early", pin_to_pr=True))
    proc = _steer_run(bin_dir, state, spool, "codex", ["/nonexistent/codex", "exec", "-"])
    stdout, stderr = proc.communicate(timeout=10)
    assert proc.returncode == 127, stderr
    assert _outcomes(spool, [queued]) == [("rejected", "session ended")]
    assert _split_steer(stdout)[1] == [_rejected_line(queued)]


def _catches_forwarded_signals(pid: int) -> bool:
    status = Path(f"/proc/{pid}/status").read_text()
    caught = int(next(line for line in status.splitlines() if line.startswith("SigCgt:")).split()[1], 16)
    return all(caught & (1 << (signum - 1)) for signum in device_steer.FORWARDED_SIGNALS)


@pytest.mark.skipif(not Path("/proc/self/status").is_file(), reason="needs /proc to see the signal handlers")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_steer_run_rejects_queued_codex_requests_on_pre_spawn_signal(tmp_path: Path, signum: signal.Signals) -> None:
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    queued = enqueue_request(spool, new_request(JOB, "nudge", "max", text="early", pin_to_pr=True))
    proc, reader, state, _ = _codex_steer_run(tmp_path, brief="half a brief", close_stdin=False)
    try:
        _wait(lambda: _catches_forwarded_signals(proc.pid), "steer-run to catch its signals")
        proc.send_signal(signum)
        assert proc.wait(10) == 128 + signum
    finally:
        assert proc.stdin is not None
        proc.stdin.close()
        _reap(proc, state)
    assert not (state / "pids").exists(), "codex must not start after the signal"
    assert _outcomes(spool, [queued]) == [("rejected", "session ended")]
    assert _split_steer(reader.join())[1] == [_rejected_line(queued)]


@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_steer_run_ends_codexs_process_group_on_signal_and_flushes_its_output(
    tmp_path: Path, signum: signal.Signals, paused: bool
) -> None:
    proc, reader, state, spool = _codex_steer_run(tmp_path, FAKE_HELPER="1", FAKE_RECORD_SIGNALS="1")
    try:
        _wait(lambda: b'"type":"turn.started"' in reader.data and (state / "helpers").exists(), "the turn and helper")
        if paused:
            _steer(spool, "pause")
        [codex] = [int(pid) for pid in _lines(state / "pids")]
        [helper] = [int(pid) for pid in _lines(state / "helpers")]
        proc.send_signal(signum)
        assert proc.wait(10) == 128 + signum
        assert _lines(state / "signals") == [signum.name]
        assert _gone(codex) and _gone(helper)
    finally:
        _reap(proc, state)
    child, steer = _split_steer(reader.join())
    last = json.loads(child.splitlines()[-1])
    assert last == {"type": "item.completed", "item": {"id": "bye", "type": "agent_message", "text": "z" * 200000}}
    assert [(line["op"], line["budget"], line["paused"]) for line in steer] == (
        [(None, "pause", True), ("pause", None, None)] if paused else []
    )
