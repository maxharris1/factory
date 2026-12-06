from __future__ import annotations

import io
import itertools
import json
from pathlib import Path

import pytest

from lib.harnesses.resume_steer import (
    ALREADY_RESUMES,
    AMBIGUOUS_PROMPT,
    HARNESS,
    NOT_PRINT_MODE,
    Ack,
    Cancel,
    ChildExited,
    Launch,
    PauseBudget,
    Phase,
    Record,
    ResumeBudget,
    ResumeCommand,
    SetPaused,
    State,
    Steer,
    Terminate,
    Unsupported,
    resume_command,
    step,
)
from lib.role_router import routing_argv_for_detail
from lib.steer_control import OPS, SteerRequest
from lib.telemetry import stream_flags
from lib.telemetry import harness_session_id

from tests.test_telemetry import _assistant, _row, _session, _stream, fixture_lines

CURSOR_ID = "cursor-session-7f3a9"
AGY_ID = "agy-conversation-51d0e"


def _cursor_init(session_id: object) -> dict:
    return {"type": "system", "subtype": "init", "model": "gpt-5", "session_id": session_id}


def _agy_lines(conversation_id: str) -> list[str]:
    return [line.replace('"c3b6"', json.dumps(conversation_id)) for line in fixture_lines("agy_stream.jsonl")]


def _agy_init(conversation_id: object) -> dict:
    return {"event": "init", "conversation_id": conversation_id, "init": {"model": "gemini-3.1-pro"}}


def test_session_id_is_read_from_a_cursor_system_init_line(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="cursor")
    session.consume(io.BytesIO(_stream(_cursor_init("S-1"), _assistant("working"))))
    assert session.harness_session_id == "S-1"
    session.finish(0)


def test_session_id_is_read_from_the_agy_init_conversation_id(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="gemini")
    session.consume(io.BytesIO(("\n".join(fixture_lines("agy_stream.jsonl")) + "\n").encode()))
    assert session.harness_session_id == "c3b6"
    session.finish(0)


@pytest.mark.parametrize("bad", ["", " ", "has space", "a/b", "x" * 129, 7, None, ["S-1"]])
@pytest.mark.parametrize(("harness", "init"), [("cursor", _cursor_init), ("gemini", _agy_init)])
def test_session_id_that_is_empty_or_off_shape_counts_as_none(tmp_path: Path, harness: str, init, bad: object) -> None:
    session, _, _, _ = _session(tmp_path, harness=harness)
    session.consume(io.BytesIO(_stream(init(bad))))
    assert session.harness_session_id is None
    session.finish(0)


def test_session_id_accepts_the_whole_allowed_alphabet_up_to_128_characters(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="cursor")
    longest = ("Az09._:-" * 16)[:128]
    session.consume(io.BytesIO(_stream(_cursor_init(longest))))
    assert session.harness_session_id == longest
    session.finish(0)


def test_session_id_nested_inside_the_agy_init_payload_is_ignored(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="gemini")
    session.consume(io.BytesIO(_stream({"event": "init", "init": {"conversation_id": "nested", "model": "m"}})))
    assert session.harness_session_id is None
    session.finish(0)


_BAD_IDS = ["", " ", "has space", "a/b", "x" * 129, 7, None, ["S-1"]]


@pytest.mark.parametrize(
    ("harness", "event", "expected"),
    [
        ("cursor", _cursor_init("S-1"), "S-1"),
        ("gemini", json.loads(fixture_lines("agy_stream.jsonl")[0]), "c3b6"),
        *[("cursor", _cursor_init(bad), None) for bad in _BAD_IDS],
        *[("gemini", _agy_init(bad), None) for bad in _BAD_IDS],
        ("claude", {"type": "system", "subtype": "init", "model": "opus", "session_id": "S-1"}, None),
        ("gemini", _cursor_init("S-1"), None),
        ("cursor", _agy_init("S-1"), None),
        ("cursor", _assistant("x"), None),
        ("gemini", json.loads(fixture_lines("agy_stream.jsonl")[1]), None),
        ("gemini", {"event": "init", "init": {"conversation_id": "nested", "model": "m"}}, None),
    ],
)
def test_harness_session_id_reads_only_the_harness_init_line(harness: str, event: dict, expected: str | None) -> None:
    assert harness_session_id(harness, event) == expected


@pytest.mark.parametrize(
    ("harness", "lines"),
    [
        ("cursor", [json.dumps(_cursor_init("S-1")), json.dumps(_assistant("working"))]),
        ("gemini", fixture_lines("agy_stream.jsonl")),
    ],
)
def test_harness_session_id_agrees_with_the_session_feed(tmp_path: Path, harness: str, lines: list[str]) -> None:
    session, _, _, _ = _session(tmp_path, harness=harness)
    session.consume(io.BytesIO(("\n".join(lines) + "\n").encode()))
    assert session.harness_session_id == harness_session_id(harness, json.loads(lines[0])) is not None
    session.finish(0)


@pytest.mark.parametrize(
    ("harness", "job_id", "ticket", "stream", "session_id"),
    [
        ("cursor", "r-cursor-fix-overdue", "14",
         _stream(_cursor_init(CURSOR_ID), _assistant("working")).decode(), CURSOR_ID),
        ("gemini", "r-codex-review", "13", "\n".join(_agy_lines(AGY_ID)) + "\n", AGY_ID),
    ],
)
def test_session_id_never_reaches_the_row_status_json_or_stream_jsonl(
    tmp_path: Path, harness: str, job_id: str, ticket: str, stream: str, session_id: str
) -> None:
    from lib.dashboard import collect_snapshot, write_snapshot_pages
    from tests.test_dashboard import NOW, seeded
    from tests.test_dashboard_telemetry import _running, _strict

    db, log = seeded(tmp_path)
    session, _, _, _ = _session(tmp_path, harness=harness, job_id=job_id, clock=lambda: NOW)
    session.consume(io.BytesIO(stream.encode()))
    assert session.harness_session_id == session_id
    session.flush()
    status = write_snapshot_pages(tmp_path / "public", collect_snapshot(db, log, now=NOW))[0]
    assert _running(_strict(status.read_text()))[ticket]["telemetry"] is not None
    assert session_id not in status.read_text()
    session.finish(0)
    replay = tmp_path / "state" / "stream.jsonl"
    assert replay.read_text().strip()
    assert session_id not in replay.read_text()
    assert session_id not in json.dumps(_row(db, job_id))


WAITER_PROMPT = "Read the brief at $ORCH_JOB_BRIEF and follow it."


@pytest.mark.parametrize(
    ("driver", "base", "session_id", "expected"),
    [
        (
            "cursor",
            ("cursor-agent", "--output-format", "stream-json", "-p", "-"),
            "S-1",
            ("cursor-agent", "--resume", "S-1", "--output-format", "stream-json", "-p", "msg"),
        ),
        (
            "cursor",
            ("cursor-agent", "-p", "hello"),
            "S-1",
            ("cursor-agent", "--resume", "S-1", "-p", "msg"),
        ),
        (
            "cursor",
            ("cursor-agent", "--output-format", "stream-json", "-p", "--force"),
            "S-1",
            (
                "cursor-agent", "--resume", "S-1",
                "--output-format", "stream-json", "-p", "--force", "msg",
            ),
        ),
        (
            "cursor",
            ("cursor-agent", "--output-format", "stream-json", "-p", "--model", "gpt-5.4", "-"),
            "S-1",
            (
                "cursor-agent", "--resume", "S-1",
                "--output-format", "stream-json", "-p", "--model", "gpt-5.4", "msg",
            ),
        ),
        (
            "cursor",
            ("run-cursor.sh", "--output-format", "stream-json", "--print", "old", "--force"),
            "S-1",
            (
                "run-cursor.sh", "--resume", "S-1",
                "--output-format", "stream-json", "--print", "msg", "--force",
            ),
        ),
        (
            "gemini",
            (
                "agy", "--output-format", "stream-json",
                "-p", WAITER_PROMPT, "--dangerously-skip-permissions",
            ),
            "c3b6",
            (
                "agy", "--conversation", "c3b6",
                "--output-format", "stream-json", "-p", "msg", "--dangerously-skip-permissions",
            ),
        ),
        (
            "gemini",
            ("agy", "-o", "stream-json", "--prompt=old"),
            "c3b6",
            ("agy", "--conversation", "c3b6", "-o", "stream-json", "--prompt=msg"),
        ),
        (
            "gemini",
            ("agy", "--print=old", "--print-timeout", "25s", "--yolo"),
            "c3b6",
            ("agy", "--conversation", "c3b6", "--print=msg", "--print-timeout", "25s", "--yolo"),
        ),
        (
            "gemini",
            ("agy", "--model", "gemini-3", "--prompt", "-"),
            "c3b6",
            ("agy", "--conversation", "c3b6", "--model", "gemini-3", "--prompt", "msg"),
        ),
        (
            "gemini",
            ("agy", "-p", "-m", "gemini-3"),
            "c3b6",
            ("agy", "--conversation", "c3b6", "-p", "-m", "gemini-3", "msg"),
        ),
    ],
)
def test_resume_argv(
    driver: str, base: tuple[str, ...], session_id: str, expected: tuple[str, ...]
) -> None:
    command = resume_command(driver, base)
    assert isinstance(command, ResumeCommand)
    assert command.argv(session_id, "msg") == expected


@pytest.mark.parametrize(
    ("driver", "base", "reason"),
    [
        ("claude", ("claude", "-p", "hi"), HARNESS),
        ("codex", ("codex", "exec", "hi"), HARNESS),
        ("nope", ("nope", "-p", "hi"), HARNESS),
        ("cursor", ("cursor-agent", "--output-format", "stream-json", "--force"), NOT_PRINT_MODE),
        ("gemini", ("agy", "--output-format", "stream-json", "hello"), NOT_PRINT_MODE),
        ("cursor", ("cursor-agent", "-p", "--resume", "old", "-"), ALREADY_RESUMES),
        ("cursor", ("cursor-agent", "-p", "--continue", "-"), ALREADY_RESUMES),
        ("gemini", ("agy", "-p", "hi", "-r", "x"), ALREADY_RESUMES),
        ("gemini", ("agy", "--conversation=x", "-p", "hi"), ALREADY_RESUMES),
        ("gemini", ("agy", "-c", "-p", "hi"), ALREADY_RESUMES),
        ("gemini", ("agy", "-p", "hi", "--continue"), ALREADY_RESUMES),
        (
            "cursor",
            ("cursor-agent", "--output-format", "stream-json", "-p", "one", "two"),
            AMBIGUOUS_PROMPT,
        ),
        ("gemini", ("agy", "--prompt=a", "b"), AMBIGUOUS_PROMPT),
    ],
)
def test_unsupported(driver: str, base: tuple[str, ...], reason: str) -> None:
    assert resume_command(driver, base) == Unsupported(reason)


@pytest.mark.parametrize(
    ("driver", "waiter", "model", "expected"),
    [
        (
            "gemini",
            ["agy", "-p", WAITER_PROMPT, "--dangerously-skip-permissions"],
            "gemini-4-neon",
            (
                "agy", "--conversation", "S-1", "--output-format", "stream-json",
                "-p", "msg", "--dangerously-skip-permissions",
                "--model", "gemini-4-neon", "--effort", "high",
            ),
        ),
        (
            "cursor",
            ["cursor-agent", "-p", "--force"],
            "gpt-5.4",
            (
                "cursor-agent", "--resume", "S-1", "--output-format", "stream-json",
                "-p", "--force", "--model", "gpt-5.4", "msg",
            ),
        ),
    ],
)
def test_resume_argv_of_a_routed_stream_flagged_waiter(
    driver: str, waiter: list[str], model: str, expected: tuple[str, ...]
) -> None:
    detail = json.dumps(
        {
            "action": "build",
            "routing": {"builder": driver, "builder_model": model, "builder_effort": "high"},
        }
    )
    flags = stream_flags(routing_argv_for_detail(waiter, harness=driver, detail=detail), driver)
    command = resume_command(flags.harness, flags.argv)
    assert isinstance(command, ResumeCommand)
    assert command.argv("S-1", "msg") == expected


def test_stream_flagged_agy_continue_alias_is_already_resuming() -> None:
    flags = stream_flags(["agy", "-c", "-p", "old"], "gemini")
    assert resume_command(flags.harness, flags.argv) == Unsupported(ALREADY_RESUMES)


SUPPORTED = resume_command("cursor", ("cursor-agent", "--output-format", "stream-json", "-p", "-"))
UNSUPPORTED = Unsupported(HARNESS)
SID = "sid-7f3a9"
REQUESTS = {
    "nudge": SteerRequest(
        id="req-nudge-000000001", job_id="job-1", op="nudge", actor="alice",
        created_at=1.0, text="focus on tests", pin_to_pr=True,
    ),
    "pause": SteerRequest(id="req-pause-000000001", job_id="job-1", op="pause", actor="bob", created_at=2.0),
    "resume": SteerRequest(id="req-resume-00000001", job_id="job-1", op="resume", actor="bob", created_at=3.0),
    "stop": SteerRequest(
        id="req-stop-0000000001", job_id="job-1", op="stop", actor="carol",
        created_at=4.0, text="wrong ticket",
    ),
}
NUDGE_LAUNCH = Launch(
    ("cursor-agent", "--resume", "sid-7f3a9", "--output-format", "stream-json", "-p", "focus on tests")
)
RESUME_LAUNCH = Launch(
    (
        "cursor-agent", "--resume", "sid-7f3a9", "--output-format", "stream-json", "-p",
        "The operator resumed this job. Continue from where you stopped.",
    )
)
R, P, T, S = Phase.RUNNING, Phase.PAUSED, Phase.PAUSED_TURN, Phase.STOPPING
BOTH = (True, False)


def _tail(request: SteerRequest, status: str, detail: str) -> tuple[Ack | Record, ...]:
    return (
        Ack(request.id, status, detail),
        Record(request.actor, request.op, request.text, status, request.pin_to_pr),
    )


def _requests(row, phase, op, ids, supports, after, effects, status, detail=""):
    return [
        (
            row,
            State(phase, SUPPORTED if supported else UNSUPPORTED),
            Steer(REQUESTS[op], SID if has_id else None),
            State(after, SUPPORTED if supported else UNSUPPORTED),
            (*effects, *_tail(REQUESTS[op], status, detail)),
        )
        for has_id, supported in itertools.product(ids, supports)
    ]


def _exits(row, phase, after, actions):
    return [
        (row, State(phase, resume), ChildExited(), State(after, resume), actions)
        for resume in (SUPPORTED, UNSUPPORTED)
    ]


def _unsupported(phase, op):
    return _requests(21, phase, op, BOTH, (False,), phase, (), "rejected", "steer-unsupported")


CASES = [
    *_requests(1, R, "nudge", (False,), (True,), R, (), "failed", "no-session-id-yet"),
    *_requests(2, R, "nudge", (True,), (True,), R, (Terminate(), NUDGE_LAUNCH), "applied"),
    *_requests(3, R, "pause", (False,), (True,), R, (), "failed", "no-session-id-yet"),
    *_requests(4, R, "pause", (True,), (True,), P, (Terminate(), PauseBudget(), SetPaused(True)), "applied"),
    *_requests(5, R, "resume", BOTH, (True,), R, (), "applied", "already"),
    *_requests(6, R, "stop", BOTH, BOTH, S, (Terminate(), Cancel()), "applied"),
    *_exits(7, R, S, ()),
    *_requests(8, P, "nudge", (True,), (True,), T, (ResumeBudget(), NUDGE_LAUNCH), "applied"),
    *_requests(9, P, "pause", BOTH, (True,), P, (), "applied", "already"),
    *_requests(
        10, P, "resume", (True,), (True,), R, (ResumeBudget(), SetPaused(False), RESUME_LAUNCH), "applied"
    ),
    *_requests(11, P, "stop", BOTH, BOTH, S, (Cancel(),), "applied"),
    *_exits(12, P, P, ()),
    *_requests(13, T, "nudge", (True,), (True,), T, (Terminate(), NUDGE_LAUNCH), "applied"),
    *_requests(14, T, "pause", BOTH, (True,), T, (), "applied", "already"),
    *_requests(15, T, "resume", (True,), (True,), R, (SetPaused(False),), "applied"),
    *_requests(16, T, "stop", BOTH, BOTH, S, (Terminate(), Cancel()), "applied"),
    *_exits(17, T, P, (PauseBudget(),)),
    *_requests(18, P, "nudge", (False,), (True,), P, (), "failed", "no-session-id-yet"),
    *_requests(18, P, "resume", (False,), (True,), P, (), "failed", "no-session-id-yet"),
    *_requests(18, T, "nudge", (False,), (True,), T, (), "failed", "no-session-id-yet"),
    *_requests(18, T, "resume", (False,), (True,), T, (), "failed", "no-session-id-yet"),
    *(
        case
        for op in OPS
        for case in _requests(19, S, op, BOTH, BOTH, S, (), "rejected", "stopping")
    ),
    *_exits(20, S, S, ()),
    *(case for phase in (R, P, T) for op in ("nudge", "pause", "resume") for case in _unsupported(phase, op)),
]


def _combo(state: State, event: Steer | ChildExited) -> tuple[Phase, str, bool | None, bool]:
    supported = isinstance(state.resume, ResumeCommand)
    if isinstance(event, ChildExited):
        return (state.phase, "exit", None, supported)
    return (state.phase, event.request.op, event.session_id is not None, supported)


def _case_id(case) -> str:
    row, state, event, _, _ = case
    phase, op, has_id, supported = _combo(state, event)
    parts = [f"row{row:02d}", phase.name, op]
    if has_id is not None:
        parts.append("id" if has_id else "noid")
    parts.append("supported" if supported else "unsupported")
    return "-".join(parts)


@pytest.mark.parametrize("case", CASES, ids=[_case_id(case) for case in CASES])
def test_step_row(case) -> None:
    _, state, event, expected_state, expected_actions = case
    assert step(state, event) == (expected_state, expected_actions)


def test_every_combination_has_one_case() -> None:
    combos = [_combo(state, event) for _, state, event, _, _ in CASES]
    expected = {
        *itertools.product(Phase, OPS, BOTH, BOTH),
        *itertools.product(Phase, ("exit",), (None,), BOTH),
    }
    assert len(combos) == len(set(combos))
    assert set(combos) == expected


def test_every_row_has_a_case() -> None:
    assert {row for row, *_ in CASES} == set(range(1, 22))
