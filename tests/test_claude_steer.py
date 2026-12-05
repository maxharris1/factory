import io
import json
import sqlite3
from pathlib import Path

import pytest

from lib.harnesses.claude import ClaudeDriver
from lib.harnesses.claude_steer import Tee, TurnLedger, interrupt_frame, steer_argv, tee_output, user_frame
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
