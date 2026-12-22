from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from lib import wait
from lib.queue import JobRequest, SQLiteJobQueue
from lib.wait import IDLE_CLAIM_SECONDS, QueuedWork
from lib.waiter import Waiter
from tests.test_waiter_drain import draining_waiter


@pytest.fixture
def queue(tmp_path: Path) -> SQLiteJobQueue:
    return SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)


def add(queue: SQLiteJobQueue, name: str, recipient: str = "claude") -> str:
    request = JobRequest(
        repo="acme/app", ticket_id=name, action="build", recipient=recipient,
        source_comment_id="c", timeout_seconds=60,
    )
    return queue.enqueue(request, dedupe_key=name).id


def test_an_idle_waiter_claims_only_when_due(queue: SQLiteJobQueue) -> None:
    now = [0.0]
    work = QueuedWork(queue, "claude", lambda: now[0])
    assert work.claim_now()
    add(queue, "other", "codex")
    now[0] = IDLE_CLAIM_SECONDS - 1
    assert not work.claim_now()
    now[0] = IDLE_CLAIM_SECONDS
    assert work.claim_now()
    assert not work.claim_now()
    add(queue, "mine")
    assert work.claim_now()


def test_the_check_reads_while_another_connection_holds_the_write_lock(queue: SQLiteJobQueue) -> None:
    now = [0.0]
    work = QueuedWork(queue, "claude", lambda: now[0])
    assert work.claim_now()
    with queue.connect() as holder:
        holder.execute("PRAGMA journal_mode = WAL")
        holder.execute("BEGIN IMMEDIATE")
        assert not work.claim_now()
        holder.rollback()


def test_only_a_new_job_counts_as_arrived(queue: SQLiteJobQueue) -> None:
    work = QueuedWork(queue, "claude", lambda: 0.0)
    add(queue, "no-free-slot")
    assert work.claim_now()
    assert not work.arrived()
    add(queue, "new")
    assert work.arrived()


def test_an_unreadable_queue_goes_to_the_claim(queue: SQLiteJobQueue, monkeypatch: pytest.MonkeyPatch) -> None:
    work = QueuedWork(queue, "claude", lambda: 0.0)
    assert work.claim_now()

    def broken() -> sqlite3.Connection:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(queue, "connect", broken)
    assert work.claim_now()
    assert not work.arrived()


class _Stop:
    def __init__(self) -> None:
        self.waits: list[float] = []
        self.on_wait = lambda: None

    def is_set(self) -> bool:
        return False

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        self.on_wait()
        return False


def test_the_rest_ends_when_a_job_is_queued(queue: SQLiteJobQueue) -> None:
    waiter = object.__new__(Waiter)
    waiter._work = QueuedWork(queue, "claude", lambda: 0.0)
    waiter._work.claim_now()
    quiet = _Stop()
    waiter._rest(quiet, 1.0)
    assert quiet.waits == [0.25] * 4
    busy = _Stop()
    busy.on_wait = lambda: add(queue, "new") if len(busy.waits) == 2 else None
    waiter._rest(busy, 1.0)
    assert busy.waits == [0.25] * 2


def test_orch_wait_skips_the_claim_while_nothing_is_queued(
    queue: SQLiteJobQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims: list[str] = []

    class Done(Exception):
        pass

    def claim(_queue, recipient, _pool):
        claims.append(recipient)
        if len(claims) == 2:
            raise Done
        return None

    rests: list[float] = []

    def sleep(seconds: float) -> None:
        rests.append(seconds)
        if len(rests) == 4:
            add(queue, "mine")

    monkeypatch.setattr(wait, "claim_once", claim)
    with pytest.raises(Done):
        wait.wait_for_job(queue, "claude", None, sleep=sleep)
    assert (claims, rests) == (["claude"] * 2, [wait.POLL_SECONDS] * 4)


def test_a_draining_waiter_is_not_woken_by_the_jobs_it_leaves_queued(tmp_path: Path) -> None:
    _, queue, spawn, waiter = draining_waiter(tmp_path, [])
    waiter.drain.write_text("bbbbbbbbbbbb\n")
    add(queue, "left")
    stop = _Stop()
    stop.is_set = lambda: len(stop.waits) == 3
    waiter.serve(stop)
    assert (stop.waits, spawn.calls) == ([wait.POLL_SECONDS] * 3, [])


def test_jobs_seen_while_the_database_was_locked_do_not_count_as_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, queue, _, waiter = draining_waiter(tmp_path, [])
    answers = iter([wait.Locked("busy"), None])

    def claim(*_args, **_options):
        answer = next(answers)
        if answer is not None:
            raise answer
        return None

    monkeypatch.setattr("lib.waiter.claim_once", claim)
    add(queue, "one")
    assert waiter.step() is None and waiter._locked == 1
    add(queue, "two")
    assert waiter.step() is None and waiter._locked == 0
    assert not waiter._work.arrived()
