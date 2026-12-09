from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import lib.queue
from lib.dispatch import bookkeeping
from lib.dispatch.constants import CI_SILENT_SECONDS, STOPPED_POLL_SECONDS
from tests.merge_queue_support import sha
from tests.test_poll_lock_defer import hold_lock
from tests.test_ready_ci_gate import ci_silent, on_base
from tests.test_review_before_ci import board_with, built_with_ci_pending


@pytest.fixture
def slept(monkeypatch) -> list[float]:
    monkeypatch.setattr(lib.queue, "BUSY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(bookkeeping, "BOOKKEEPING_BUSY_SECONDS", 0.01)
    calls: list[float] = []
    monkeypatch.setattr(bookkeeping, "time", SimpleNamespace(sleep=calls.append))
    return calls


def lock_during_watch(board, method: str = "_watch_ci_silence") -> list[str]:
    watch = getattr(board.dispatcher, method)
    connect = board.dispatcher._connect
    statements: list[str] = []

    def traced():
        connection = connect()
        connection.set_trace_callback(statements.append)
        return connection

    def locked(ticket) -> None:
        lock = hold_lock(board.queue.path)
        board.dispatcher._connect = traced
        try:
            watch(ticket)
        finally:
            del board.dispatcher._connect
            lock.execute("ROLLBACK")
            lock.close()

    setattr(board.dispatcher, method, locked)
    return statements


def writes(statements: list[str]) -> list[str]:
    return [sql for sql in statements if not sql.lstrip().upper().startswith("SELECT")]


def watch_errors(board) -> list[str]:
    with board.queue.connect() as connection:
        rows = connection.execute("SELECT error, detail FROM poll_errors").fetchall()
    return [row["error"] for row in rows if "_watch_ci_silence" in (row["detail"] or "")]


def watch_misses(board) -> list[str]:
    return [
        line
        for line in board.log
        if line.startswith("lock misses: ") and "_watch_ci_silence" in line
    ]


def test_a_silent_ticket_under_a_held_lock_defers_its_flag_to_the_next_cycle(
    tmp_path: Path, slept: list[float]
) -> None:
    board = board_with(tmp_path, on=False)
    on_base(board, "dev")
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    watch = board.dispatcher._watch_ci_silence
    lock_during_watch(board)

    board.poll()

    assert watch_errors(board) == []
    assert len(watch_misses(board)) == 1
    assert ci_silent(board) == []

    board.dispatcher._watch_ci_silence = watch
    board.poll()

    assert ci_silent(board) == [
        ("42", f"no check run or status on {sha(1)[:12]} after 10 minutes on CI base dev")
    ]


def test_a_flagged_ticket_writes_only_when_ci_reports(
    tmp_path: Path, slept: list[float]
) -> None:
    board = board_with(tmp_path, on=False)
    reported = on_base(board, "dev")
    board.factory = replace(board.factory, ci_silence_grace_minutes=60)
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert len(ci_silent(board)) == 1
    watch = board.dispatcher._watch_ci_silence
    statements = lock_during_watch(board)

    for _ in range(2):
        board.poll()

    assert statements
    assert writes(statements) == []
    assert watch_misses(board) == []
    assert slept == []
    assert len(ci_silent(board)) == 1

    reported.add(pr.head)
    board.poll()

    assert watch_errors(board) == []
    assert len(watch_misses(board)) == 1
    assert len(ci_silent(board)) == 1

    board.dispatcher._watch_ci_silence = watch
    board.poll()

    assert ci_silent(board) == []


def test_a_never_silent_ticket_takes_no_write_lock(
    tmp_path: Path, slept: list[float]
) -> None:
    board = board_with(tmp_path, on=False)
    on_base(board, "dev")
    built_with_ci_pending(board, sha(1))
    statements = lock_during_watch(board)

    board.poll()

    assert statements
    assert writes(statements) == []
    assert watch_errors(board) == []
    assert watch_misses(board) == []
    assert slept == []


def test_a_deferred_first_observation_keeps_its_start_time(
    tmp_path: Path, slept: list[float]
) -> None:
    board = board_with(tmp_path, on=False)
    on_base(board, "dev")
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head)
    start = board.now[0]
    watch = board.dispatcher._watch_ci_silence
    lock_during_watch(board)

    board.poll()

    assert len(watch_misses(board)) == 1
    board.dispatcher._watch_ci_silence = watch
    board.now[0] = start + 20
    board.poll()
    board.now[0] = start + CI_SILENT_SECONDS
    board.poll()

    assert len(ci_silent(board)) == 1


@pytest.mark.parametrize(
    ("ci_branches", "where"),
    [
        (("dev", "main"), "on CI base dev"),
        (None, "on base dev (factory.md sets no ci.branches)"),
    ],
)
def test_a_deferred_new_head_replaces_the_old_heads_flag(
    tmp_path: Path, slept: list[float], ci_branches: tuple[str, ...] | None, where: str
) -> None:
    old, new = "a" * 40, "b" * 40
    board = board_with(tmp_path, on=False)
    on_base(board, "dev", ci_branches=ci_branches)
    pr = built_with_ci_pending(board, old)
    board.ready(pr, pr.head)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert len(ci_silent(board)) == 1
    pr.push(new, ci="pending")
    board.ready(pr, new)
    watch = board.dispatcher._watch_ci_silence
    lock_during_watch(board)

    board.poll()

    assert len(watch_misses(board)) == 1
    board.dispatcher._watch_ci_silence = watch
    for _ in range(2):
        board.now[0] += CI_SILENT_SECONDS
        board.poll()

        assert ci_silent(board) == [
            ("42", f"no check run or status on {new[:12]} after 10 minutes {where}")
        ]


def test_ci_recovery_defers_under_lock_without_consuming_the_ready(
    tmp_path: Path, slept: list[float],
) -> None:
    from tests.test_ci_silence_grace import ready_on_dev

    board, pr = ready_on_dev(tmp_path, grace=1)
    ready = pr.comments[-1].id
    board.poll()
    board.now[0] += 60
    board.poll()
    board.now[0] += 60
    board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"

    reconcile = board.dispatcher._reconcile_ci_silence
    lock_during_watch(board, "_reconcile_ci_silence")
    pr.ci[pr.head] = "success"
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"
    assert board.outcome(ready) is None
    assert any("_reconcile_ci_silence" in line for line in board.log if line.startswith("lock misses:"))

    board.dispatcher._reconcile_ci_silence = reconcile
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.outcome(ready) == "queued-review"
