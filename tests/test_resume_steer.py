from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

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
