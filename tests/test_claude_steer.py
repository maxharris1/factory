import io
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from lib import steer_control
from lib.harnesses.claude import ClaudeDriver
from lib.harnesses.claude_steer import (
    ClaudeSteer, Tee, TurnLedger, continuation, interrupt_frame, requested, steer_argv, tee_output, user_frame,
)
from lib.telemetry import MAX_LINE_BYTES, Scrubber, Session, stream_flags

PLAN = Path(__file__).resolve().parents[1] / "docs/plans/live-steering-cli-measurements.md"


def trace(pid: str) -> list[tuple[str, str]]:
    doc = PLAN.read_text(encoding="utf-8")
    block = doc.split(f"\nPID {pid},", 1)[1].split("```text\n", 1)[1].split("\n```", 1)[0]
    return [tuple(line.split(" ", 1)) for line in block.splitlines()]


def replay(pid: str) -> tuple[TurnLedger, list[bool]]:
    ledger = TurnLedger()
    closes = []
    for direction, payload in trace(pid):
        frame = json.loads(payload)
        if direction == ">" and frame["type"] == "user":
            ledger.wrote_user()
        elif direction == ">":
            ledger.sent_interrupt(frame["request_id"])
        elif frame["type"] == "result":
            closes.append(ledger.observe(frame))
        else:
            ledger.observe(frame)
    return ledger, closes


def stdout_bytes(pid: str) -> bytes:
    return b"".join(payload.encode() + b"\n" for direction, payload in trace(pid) if direction == "<")


def test_frames_match_the_measured_stdin_writes():
    writes = [payload.encode() + b"\n" for direction, payload in trace("8586") if direction == ">"]
    assert writes == [
        user_frame("Write 1200 numbers in words. End with INTERRUPT-DONE."),
        interrupt_frame("interrupt-2967"),
        user_frame("Reply only FOLLOWUP-2967."),
    ]


@pytest.mark.parametrize(("owner", "environment", "expected"), [
    ("claude", {steer_control.SPOOL_ENV: "/spool"}, True),
    ("claude", {steer_control.SPOOL_ENV: ""}, True),
    ("claude", {}, False),
    ("codex", {steer_control.SPOOL_ENV: "/spool"}, False),
    ("codex", {}, False),
])
def test_steering_requested_only_for_claude_owner_with_spool_set(owner, environment, expected):
    assert requested(owner, environment) is expected


@pytest.mark.parametrize(("argv", "expected"), [
    (["claude", "-p", "hi"], ["claude", "--input-format", "stream-json", "-p", "hi"]),
    (["/opt/bin/claude-harness", "--print"], ["/opt/bin/claude-harness", "--input-format", "stream-json", "--print"]),
    (["claude", "hi"], ["claude", "hi"]),
    (["codex", "-p"], ["codex", "-p"]),
    ([], []),
])
def test_steer_argv_adds_stream_json_input_to_claude_print_only(argv, expected):
    assert steer_argv(argv) == expected


@pytest.mark.parametrize("input_format", [
    ["--input-format", "text"],
    ["--input-format=text"],
    ["--input-format", "stream-json"],
    ["--input-format=stream-json", "--input-format", "text"],
    ["--input-format"],
])
@pytest.mark.parametrize("harness", ["claude", "claude-harness"])
def test_a_flagged_print_argv_always_reads_stream_json_input(input_format, harness):
    flags = stream_flags([harness, "-p", "--model", "opus", *input_format], "claude")
    assert flags.added
    argv = steer_argv(flags.argv)
    assert argv == [harness, "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                    "-p", "--model", "opus"]


def test_interrupt_then_follow_up_closes_only_after_the_follow_up_result():
    ledger, closes = replay("8586")
    assert closes == [False, True]
    assert ledger.interrupt_acked.is_set() and ledger.pending_interrupt is None


def test_queued_second_input_closes_only_after_its_own_result():
    assert replay("4727")[1] == [False, True]


def test_paused_or_steering_holds_stdin_open():
    completed = {"type": "result", "terminal_reason": "completed"}
    for field in ("paused", "steering"):
        ledger = TurnLedger()
        ledger.wrote_user()
        setattr(ledger, field, True)
        assert ledger.observe(completed) is False
        setattr(ledger, field, False)
        ledger.wrote_user()
        assert ledger.observe(completed) is True
        assert ledger.observe(completed) is False


def test_a_control_response_for_another_request_is_not_the_ack():
    ledger = TurnLedger()
    ledger.sent_interrupt("interrupt-1")
    ledger.observe({"type": "control_response", "response": {"subtype": "success", "request_id": "other"}})
    assert not ledger.interrupt_acked.is_set() and ledger.pending_interrupt == "interrupt-1"


def test_tee_returns_every_byte_and_observes_only_whole_json_lines():
    long_line = b"x" * 24 + b'{"type":"user"}\n'
    data = b'{"type":"result"}\nplain text\n' + long_line + b'{"type":"system"}\n[1]\n'
    seen = []
    tee = Tee(io.BytesIO(data), seen.append)
    chunks = iter(lambda: tee.readline(24), b"")
    assert b"".join(chunks) == data
    assert seen == [{"type": "result"}, {"type": "system"}]


def test_tee_observes_a_json_line_split_across_chunks():
    data = json.dumps({"type": "result", "terminal_reason": "completed", "result": "x" * 100}).encode() + b"\n"
    seen = []
    tee = Tee(io.BytesIO(data + b'{"type":"system"}\n'), seen.append)
    assert b"".join(iter(lambda: tee.readline(24), b"")) == data + b'{"type":"system"}\n'
    assert seen == [json.loads(data), {"type": "system"}]


def test_an_oversized_result_still_closes_stdin_through_the_session(tmp_path):
    ledger = TurnLedger()
    ledger.wrote_user()
    run, _ = session(tmp_path)
    oversized = {"type": "result", "terminal_reason": "completed", "result": "x" * MAX_LINE_BYTES}
    tee_output(run.consume, ledger.observe)(io.BytesIO(json.dumps(oversized).encode() + b"\n"))
    assert ledger.outstanding == 0 and ledger.closed


def session(tmp_path: Path) -> tuple[Session, io.BytesIO]:
    out = io.BytesIO()
    ticks = iter(range(2000, 100000))
    return Session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"), job_id="job-abc", bot="claude-bot",
        repo="acme/widgets", harness="claude", flags=stream_flags(["claude"]), raw_log=None,
        scrub=Scrubber({}), log=lambda _m: None, stdout=out, clock=lambda: float(next(ticks)),
    ), out


def with_results(*texts: str) -> bytes:
    lines, results = [], iter(texts)
    for line in stdout_bytes("8586").splitlines():
        event = json.loads(line)
        if event["type"] == "result":
            event["result"] = next(results)
        lines.append(json.dumps(event).encode() + b"\n")
    return b"plain text\n" + b"".join(lines)


def test_tee_leaves_the_session_stdout_unchanged(tmp_path):
    data = with_results("1,\nORCH-HANDOFF: 123", "FOLLOWUP-2967\nORCH-HANDOFF: 456")
    plain, plain_out = session(tmp_path)
    plain.consume(io.BytesIO(data))
    plain.finish(0)
    (tmp_path / "tee").mkdir()
    teed, teed_out = session(tmp_path / "tee")
    ledger = TurnLedger()
    ledger.wrote_user()
    ledger.wrote_user()
    tee_output(teed.consume, ledger.observe)(io.BytesIO(data))
    teed.finish(0)
    assert teed_out.getvalue() == plain_out.getvalue() == b"plain text\nORCH-HANDOFF: 456\n"
    assert ledger.closed


def test_an_aborted_result_never_becomes_the_handoff(tmp_path):
    assert ClaudeDriver().handoff_marker({"type": "result", "terminal_reason": "aborted_streaming", "result": "x"}) is None
    run, out = session(tmp_path)
    run.consume(io.BytesIO(with_results("1,\nORCH-HANDOFF: 123", "FOLLOWUP-2967")))
    run.finish(0)
    assert out.getvalue() == b"plain text\n"


FAKE_CLI = textwrap.dedent(r'''
    import json, os, queue, sys, threading, time

    transcript = open(sys.argv[1], "a", buffering=1)
    deaf = "--deaf" in sys.argv
    delay = float(sys.argv[sys.argv.index("--delay") + 1]) if "--delay" in sys.argv else 0.0
    startup = float(sys.argv[sys.argv.index("--startup") + 1]) if "--startup" in sys.argv else 0.0
    lock = threading.Lock()
    inbox = queue.Queue()

    def note(line):
        with lock:
            transcript.write(f"{time.monotonic():.6f} {line}\n")

    def emit(*events):
        lines = [json.dumps(event) for event in events]
        for line in lines:
            note("< " + line)
        print("\n".join(lines), flush=True)

    def result(reason):
        return {"type": "result", "terminal_reason": reason}

    def read():
        for raw in sys.stdin:
            note("> " + raw.rstrip("\n"))
            inbox.put(json.loads(raw))
        note("> EOF")
        inbox.put(None)

    time.sleep(startup)
    threading.Thread(target=read, daemon=True).start()
    active = False
    while (frame := inbox.get()) is not None:
        if frame["type"] == "control_request":
            if not deaf:
                time.sleep(delay)
                ack = {"type": "control_response", "response": {"subtype": "success", "request_id": frame["request_id"]}}
                emit(ack, result("aborted_streaming")) if active else emit(ack)
                active = False
            continue
        content = frame["message"]["content"]
        if content == "EXIT":
            os._exit(0)
        if active:
            emit(result("completed"))
        active = content.startswith("LONG")
        if not active:
            emit(result("completed"))
''')

JOB = "job-steer"


def tag(line: str) -> str:
    direction, payload = line.split(" ", 1)
    if payload == "EOF":
        return line
    frame = json.loads(payload)
    detail = {
        "user": lambda: frame["message"]["content"],
        "control_request": lambda: frame["request"]["subtype"],
        "control_response": lambda: frame["response"]["request_id"],
        "result": lambda: frame["terminal_reason"],
    }[frame["type"]]()
    return f"{direction} {frame['type']}:{detail}"


def drain(tee: Tee) -> None:
    while tee.readline():
        pass


class StampedPipe:
    def __init__(self, pipe, writes: list[tuple[float, bytes]]) -> None:
        self._pipe = pipe
        self._writes = writes
        self._pending = b""

    def write(self, data: bytes) -> None:
        self._pipe.write(data)
        self._pending += data

    def flush(self) -> None:
        self._pipe.flush()
        self._writes.append((time.monotonic(), self._pending))
        self._pending = b""

    def close(self) -> None:
        self._pipe.close()


@dataclass
class Recorder:
    calls: list[str]

    def pause(self) -> None:
        self.calls.append("Budget.pause")

    def resume(self) -> None:
        self.calls.append("Budget.resume")

    def set_paused(self, paused: bool) -> None:
        self.calls.append(f"Session.set_paused({paused})")


@dataclass
class Live:
    proc: subprocess.Popen
    spool: Path
    transcript: Path
    records: list[tuple] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    writes: list[tuple[float, bytes]] = field(default_factory=list)
    feeder: threading.Thread | None = None

    def enqueue(self, op: str, text: str | None = None) -> str:
        request = steer_control.new_request(JOB, op, "ops", text=text)
        steer_control.enqueue_request(self.spool, request)
        return request.id

    def finish(self) -> list[tuple[float, str]]:
        self.feeder.join(10)
        assert not self.feeder.is_alive(), "feed returned"
        assert self.proc.wait(10) == 0
        return self.seen()

    def seen(self) -> list[tuple[float, str]]:
        text = self.transcript.read_text() if self.transcript.exists() else ""
        rows = (row.split(" ", 1) for row in text.splitlines())
        return [(float(stamp), tag(line)) for stamp, line in rows]

    def lines(self) -> list[str]:
        return [line for _, line in self.finish()]

    def acks(self) -> dict[str, str]:
        bodies = [json.loads(path.read_text()) for path in self.spool.glob("*.json")]
        return {body["id"]: body["ack"]["status"] for body in bodies if "ack" in body}


@pytest.fixture
def live(tmp_path):
    started: list[subprocess.Popen] = []
    fake = tmp_path / "fake_cli.py"
    fake.write_text(FAKE_CLI)

    def start(brief: str, *flags: str, queued: tuple[tuple[str, str | None], ...] = (),
              spool_ready: bool = True, interrupt_wait: float = 2.0) -> tuple[Live, list[str]]:
        transcript = tmp_path / "transcript.log"
        proc = subprocess.Popen([sys.executable, str(fake), str(transcript), *flags],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        started.append(proc)
        run = Live(proc, tmp_path / "spool", transcript)
        if spool_ready:
            run.spool.mkdir(mode=0o700)
        ids = [run.enqueue(op, text) for op, text in queued]
        steer = ClaudeSteer(brief=brief, spool=run.spool, job_id=JOB,
                            record_steer=lambda *args: run.records.append(args), log=run.logs.append,
                            budget=Recorder(run.calls), session=Recorder(run.calls),
                            poll_seconds=0.02, interrupt_wait=interrupt_wait)
        threading.Thread(target=tee_output(drain, steer.observe), args=(proc.stdout,), daemon=True).start()
        run.feeder = threading.Thread(target=steer.feed, args=(StampedPipe(proc.stdin, run.writes),), daemon=True)
        run.feeder.start()
        return run, ids

    yield start
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_the_brief_is_the_first_frame_and_its_result_closes_stdin(live):
    run, _ = live("short")
    assert run.lines() == ["> user:short", "< result:completed", "> EOF"]
    assert run.records == []


def test_a_mid_turn_nudge_waits_for_the_interrupt_response_before_the_follow_up(live):
    run, [nudge] = live("LONG brief", "--delay", "0.3", queued=(("nudge", "short"),))
    assert run.lines() == [
        "> user:LONG brief",
        "> control_request:interrupt",
        f"< control_response:interrupt-{nudge}",
        "< result:aborted_streaming",
        "> user:short",
        "< result:completed",
        "> EOF",
    ]
    assert run.records == [("ops", "nudge", "short", "applied", False)]
    assert run.acks() == {nudge: "applied"}


def test_a_deaf_cli_gets_the_follow_up_after_the_interrupt_wait(live):
    run, [nudge] = live("LONG brief", "--deaf", "--startup", "0.15", queued=(("nudge", "short"),), interrupt_wait=0.3)
    assert run.lines() == [
        "> user:LONG brief",
        "> control_request:interrupt",
        "> user:short",
        "< result:completed",
        "< result:completed",
        "> EOF",
    ]
    [(_, brief), (interrupted, interrupt), (followed, follow_up)] = run.writes
    assert (brief, interrupt, follow_up) == (user_frame("LONG brief"), interrupt_frame(f"interrupt-{nudge}"),
                                             user_frame("short"))
    assert followed - interrupted >= 0.3, f"follow-up held for the interrupt fallback, got {followed - interrupted:.3f}s"
    assert run.records == [("ops", "nudge", "short", "applied", False)]
    assert run.acks() == {nudge: "applied"}


def test_stop_interrupts_the_turn_then_closes_stdin_and_rejects_a_queued_nudge(live):
    run, [stop, nudge] = live("LONG brief", "--delay", "0.1", queued=(("stop", None), ("nudge", "late")))
    assert run.lines() == [
        "> user:LONG brief",
        "> control_request:interrupt",
        f"< control_response:interrupt-{stop}",
        "< result:aborted_streaming",
        "> EOF",
    ]
    assert run.records == [("ops", "stop", None, "applied", False), ("ops", "nudge", "late", "rejected", False)]
    assert run.acks() == {stop: "applied", nudge: "rejected"}


def test_pause_holds_stdin_open_through_a_chat_turn_until_resume(live):
    run, [pause, again] = live("LONG brief", "--delay", "0.1", queued=(("pause", None), ("pause", None)))
    wait_for(lambda: "< result:aborted_streaming" in [line for _, line in run.seen()])
    nudge = run.enqueue("nudge", "short")
    wait_for(lambda: [line for _, line in run.seen()][-2:] == ["> user:short", "< result:completed"])
    resume = run.enqueue("resume", "go on")
    assert run.lines() == [
        "> user:LONG brief",
        "> control_request:interrupt",
        f"< control_response:interrupt-{pause}",
        "< result:aborted_streaming",
        "> user:short",
        "< result:completed",
        f"> user:{continuation('go on')}",
        "< result:completed",
        "> EOF",
    ]
    assert continuation("go on").endswith("\n\ngo on") and continuation("  ") == continuation(None)
    assert run.records == [("ops", "pause", None, "applied", False), ("ops", "pause", None, "applied", False),
                           ("ops", "nudge", "short", "applied", False), ("ops", "resume", "go on", "applied", False)]
    assert run.acks() == {pause: "applied", again: "applied", nudge: "applied", resume: "applied"}
    assert run.calls == ["Budget.pause", "Session.set_paused(True)", "Budget.resume", "Session.set_paused(False)"]


def test_resume_while_running_is_rejected_without_a_frame(live):
    run, [resume, stop] = live("LONG brief", queued=(("resume", "go on"), ("stop", None)))
    assert [line for line in run.lines() if line.startswith("> user")] == ["> user:LONG brief"]
    assert run.records == [("ops", "resume", "go on", "rejected", False), ("ops", "stop", None, "applied", False)]
    assert run.acks() == {resume: "rejected", stop: "applied"}
    assert json.loads(next(run.spool.glob(f"*{resume}.json")).read_text())["ack"]["detail"] == "not paused"
    assert run.calls == []


def test_a_write_after_the_cli_exits_is_acked_failed(live):
    run, _ = live("EXIT")
    run.proc.wait(10)
    nudge = run.enqueue("nudge", "too late")
    run.finish()
    assert run.records == [("ops", "nudge", "too late", "failed", False)]
    assert run.acks() == {nudge: "failed"}


def test_a_spool_error_is_logged_once_and_polling_continues(live):
    run, _ = live("LONG brief", spool_ready=False)
    deadline = time.monotonic() + 5
    while not run.logs and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    run.spool.mkdir(mode=0o700)
    nudge = run.enqueue("nudge", "short")
    assert run.lines()[-3:] == ["> user:short", "< result:completed", "> EOF"]
    assert len(run.logs) == 1, run.logs
    assert run.records == [("ops", "nudge", "short", "applied", False)]
    assert run.acks() == {nudge: "applied"}


def failing_first_ack(monkeypatch, failures: int = 1) -> None:
    real = steer_control.ack_request
    left = [failures]

    def ack(spool, request_id, status, detail=""):
        if left[0]:
            left[0] -= 1
            raise OSError("spool is read-only")
        return real(spool, request_id, status, detail)

    monkeypatch.setattr(steer_control, "ack_request", ack)


def wait_for(predicate, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "condition never held"
        time.sleep(0.01)


def test_a_failed_ack_is_retried_without_replaying_the_nudge(live, monkeypatch):
    failing_first_ack(monkeypatch)
    run, [nudge] = live("LONG brief", queued=(("nudge", "LONG follow-up"),))
    wait_for(lambda: run.acks().get(nudge))
    stop = run.enqueue("stop")
    assert [line for line in run.lines() if line.startswith("> user")] == ["> user:LONG brief", "> user:LONG follow-up"]
    assert run.records == [("ops", "nudge", "LONG follow-up", "applied", False), ("ops", "stop", None, "applied", False)]
    assert run.acks() == {nudge: "applied", stop: "applied"}
    assert run.logs == [f"steer: ack {nudge} failed: spool is read-only"]


def test_a_failed_ack_keeps_its_outcome_after_a_stop_closes_stdin(live, monkeypatch):
    failing_first_ack(monkeypatch)
    run, [nudge, stop] = live("LONG brief", queued=(("nudge", "LONG follow-up"), ("stop", None)))
    assert [line for line in run.lines() if line.startswith("> user")] == ["> user:LONG brief", "> user:LONG follow-up"]
    assert run.records == [("ops", "nudge", "LONG follow-up", "applied", False), ("ops", "stop", None, "applied", False)]
    assert run.acks() == {nudge: "applied", stop: "applied"}


class Gate:
    def __init__(self, code, nth: int) -> None:
        self.code, self.nth = code, nth
        self.reached, self.release = threading.Event(), threading.Event()

    def run(self, target, *args) -> threading.Thread:
        def traced():
            sys.settrace(self._trace)
            try:
                target(*args)
            finally:
                sys.settrace(None)
        thread = threading.Thread(target=traced, daemon=True)
        thread.start()
        return thread

    def _trace(self, frame, event, arg):
        if frame.f_code is not self.code:
            return None
        if event == "call" and self.nth == 0:
            self._hold()
            return None
        return self._line

    def _line(self, frame, event, arg):
        if event == "line":
            self.nth -= 1
            if self.nth == 0:
                self._hold()
        return self._line

    def _hold(self) -> None:
        self.reached.set()
        assert self.release.wait(10)


def test_a_nudge_accepted_against_the_last_result_keeps_stdin_open(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    request = steer_control.new_request(JOB, "nudge", "ops", text="follow-up")
    steer_control.enqueue_request(spool, request)
    read_end, write_end = os.pipe()
    stdin = os.fdopen(write_end, "wb")
    records = []
    steer = ClaudeSteer(brief="brief", spool=spool, job_id=JOB, record_steer=lambda *args: records.append(args),
                        log=print, budget=Recorder([]), session=Recorder([]), interrupt_wait=0.05)
    steer._stdin = stdin
    steer.ledger.wrote_user()
    try:
        accepted = Gate(ClaudeSteer._nudge.__code__, nth=2)
        closing = Gate(ClaudeSteer._close.__code__, nth=0)
        feeder = accepted.run(steer._apply, request)
        assert accepted.reached.wait(10)
        observer = closing.run(steer.observe, {"type": "result", "terminal_reason": "completed"})
        wait_for(lambda: closing.reached.is_set() or not observer.is_alive())
        accepted.release.set()
        feeder.join(10)
        closing.release.set()
        observer.join(10)
        assert records == [("ops", "nudge", "follow-up", "applied", False)]
        assert (steer.ledger.outstanding, stdin.closed) == (1, False)
    finally:
        accepted.release.set()
        closing.release.set()
        stdin.close()
        os.close(read_end)


@dataclass
class PipeRun:
    spool: Path
    on_record: dict = field(default_factory=dict)
    on_log: list = field(default_factory=list)
    records: list = field(default_factory=list)
    logs: list = field(default_factory=list)

    def enqueue(self, op: str, text: str | None = None) -> str:
        request = steer_control.new_request(JOB, op, "ops", text=text)
        steer_control.enqueue_request(self.spool, request)
        return request.id

    def record(self, actor, op, text, status, pin_to_pr) -> None:
        self.records.append((op, status))
        if hook := self.on_record.pop((op, len(self.records)), None):
            hook()

    def log(self, message: str) -> None:
        self.logs.append(message)
        if self.on_log:
            self.on_log.pop(0)()

    def feed(self, ack_retry_seconds: float = 5.0) -> list[str]:
        read_end, write_end = os.pipe()
        frames = []
        reader = threading.Thread(target=lambda: frames.extend(os.fdopen(read_end, "rb")), daemon=True)
        reader.start()
        calls: list[str] = []
        steer = ClaudeSteer(brief="brief", spool=self.spool, job_id=JOB, record_steer=self.record, log=self.log,
                            budget=Recorder(calls), session=Recorder(calls), poll_seconds=0.01, interrupt_wait=0.01,
                            ack_retry_seconds=ack_retry_seconds)
        feeder = threading.Thread(target=steer.feed, args=(os.fdopen(write_end, "wb"),), daemon=True)
        feeder.start()
        feeder.join(10)
        assert not feeder.is_alive()
        reader.join(10)
        return [json.loads(frame)["message"]["content"] for frame in frames if json.loads(frame)["type"] == "user"]

    def entries(self) -> dict[str, dict]:
        bodies = (json.loads(path.read_text()) for path in sorted(self.spool.iterdir()))
        return {body["id"]: body for body in bodies}


@pytest.fixture
def pipe_run(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    run = PipeRun(spool)
    yield run
    spool.chmod(0o700)
    for path in spool.iterdir():
        path.chmod(0o640)


def test_an_ack_that_cannot_read_the_request_keeps_its_outcome_and_never_replays_it(pipe_run):
    nudge = pipe_run.enqueue("nudge", "send this once")
    pipe_run.enqueue("resume")
    [nudge_file] = [path for path in pipe_run.spool.iterdir() if nudge in path.name]
    pipe_run.on_record[("nudge", 1)] = lambda: nudge_file.chmod(0)
    pipe_run.on_record[("resume", 2)] = lambda: (nudge_file.chmod(0o640), pipe_run.enqueue("stop"))
    assert pipe_run.feed() == ["brief", "send this once"]
    assert pipe_run.records == [("nudge", "applied"), ("resume", "rejected"), ("stop", "applied")]
    assert [log.split(": ", 2)[:2] for log in pipe_run.logs] == [["steer", f"ack {nudge} failed"]]
    assert {body["op"]: body["ack"]["status"] for body in pipe_run.entries().values()} == {
        "nudge": "applied", "resume": "rejected", "stop": "applied"}


def test_an_ack_failure_on_the_final_drain_is_retried_before_feed_returns(pipe_run):
    pipe_run.enqueue("stop")
    pipe_run.on_record[("stop", 1)] = lambda: pipe_run.enqueue("nudge", "late")
    pipe_run.on_record[("nudge", 2)] = lambda: pipe_run.spool.chmod(0o500)
    pipe_run.on_log.append(lambda: pipe_run.spool.chmod(0o700))
    assert pipe_run.feed() == ["brief"]
    assert pipe_run.records == [("stop", "applied"), ("nudge", "rejected")]
    assert len(pipe_run.logs) == 1, pipe_run.logs
    assert {body["op"]: body.get("ack", {}).get("status") for body in pipe_run.entries().values()} == {
        "stop": "applied", "nudge": "rejected"}


def test_an_unreadable_request_on_the_final_scan_is_logged_and_rescanned_before_feed_returns(pipe_run):
    pipe_run.enqueue("stop")
    late = {}

    def enqueue_unreadable_nudge_then_pause():
        nudge = pipe_run.enqueue("nudge", "late")
        late["file"] = next(path for path in pipe_run.spool.iterdir() if nudge in path.name)
        late["file"].chmod(0)
        pipe_run.enqueue("pause")

    pipe_run.on_record[("stop", 1)] = enqueue_unreadable_nudge_then_pause
    pipe_run.on_record[("pause", 2)] = lambda: late["file"].chmod(0o640)
    assert pipe_run.feed() == ["brief"]
    assert pipe_run.records == [("stop", "applied"), ("pause", "rejected"), ("nudge", "rejected")]
    assert [log.split(": ", 2)[:2] for log in pipe_run.logs] == [["steer", "spool poll failed"]]
    assert {body["op"]: body.get("ack", {}).get("status") for body in pipe_run.entries().values()} == {
        "stop": "applied", "pause": "rejected", "nudge": "rejected"}


def test_an_ack_that_never_succeeds_stops_retrying_after_the_retry_window(pipe_run):
    stop = pipe_run.enqueue("stop")
    pipe_run.on_record[("stop", 1)] = lambda: pipe_run.spool.chmod(0o500)
    started = time.monotonic()
    assert pipe_run.feed(ack_retry_seconds=0.2) == ["brief"]
    assert 0.2 <= time.monotonic() - started < 5
    assert pipe_run.records == [("stop", "applied")]
    assert [log.split(": ", 2)[:2] for log in pipe_run.logs] == [["steer", f"ack {stop} failed"]]
    assert "ack" not in pipe_run.entries()[stop]
