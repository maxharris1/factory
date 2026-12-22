"""A finished job wakes the poll loop instead of waiting for the next full cycle."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import test_dispatcher as helpers
from lib.dispatcher import PollLoop
from lib.poll_nudge import FINISHED_JOBS, FINISHED_WINDOW_SECONDS, FinishedReader

HEAD = "a" * 40
KEY = ("owner/repo", "42")


class _Source(helpers.FakeSource):
    def __init__(self, stale, fresh) -> None:
        super().__init__(stale)
        self.fresh = fresh
        self.fresh_reads: list[tuple[str, str]] = []

    def fresh_ticket(self, ref):
        self.fresh_reads.append((ref.repo, ref.ticket_id))
        return self.fresh


def _ready():
    return helpers.comment("ready-x", helpers.READY.format(head=HEAD), author="claude-login", created_at=150)


def _sleep(seconds: float, wake=None) -> None:
    if wake is not None:
        wake()


def test_the_reader_gives_each_finished_job_once(tmp_path: Path) -> None:
    now = [100.0]
    _, queue = helpers.setup(tmp_path, now)
    reader = FinishedReader(queue.path, clock=lambda: now[0])
    assert reader.take() == ()
    now[0] = 110.0
    helpers._done_build(queue, "ready-x")
    assert reader.take() == (KEY,)
    assert reader.take() == ()


def test_the_reader_skips_jobs_done_before_it_and_jobs_not_done(tmp_path: Path) -> None:
    now = [100.0]
    _, queue = helpers.setup(tmp_path, now)
    helpers._done_build(queue, "ready-x")
    now[0] = 110.0
    reader = FinishedReader(queue.path, clock=lambda: now[0])
    assert reader.take() == ()
    with queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'failed', finished_at = 111")
    assert reader.take() == ()


def test_the_reader_takes_a_finish_that_commits_late(tmp_path: Path) -> None:
    """finished_at is stamped before the write lock is won."""
    now = [100.0]
    _, queue = helpers.setup(tmp_path, now)
    reader = FinishedReader(queue.path, clock=lambda: now[0])
    helpers._done_build(queue, "ready-x")
    now[0] = 100.0 + FINISHED_WINDOW_SECONDS - 1
    assert reader.take() == (KEY,)


def test_the_reader_skips_a_job_the_cycle_verified(tmp_path: Path) -> None:
    now = [100.0]
    dispatcher, queue = helpers.setup(tmp_path, now)
    reader = FinishedReader(queue.path, clock=lambda: now[0])
    helpers._done_build(queue, "ready-x")
    now[0] = 200.0
    helpers._poll_with(dispatcher, _ready())
    assert reader.take() == ()


def test_a_failed_read_is_quiet_and_the_next_one_recovers(tmp_path: Path) -> None:
    now = [100.0]
    reader = FinishedReader(tmp_path / "d.db", clock=lambda: now[0])
    assert reader.take() == ()
    _, queue = helpers.setup(tmp_path, now)
    helpers._done_build(queue, "ready-x")
    assert reader.take() == (KEY,)


def test_the_reader_searches_the_finished_at_index(tmp_path: Path) -> None:
    _, queue = helpers.setup(tmp_path)
    with sqlite3.connect(queue.path) as connection:
        plan = " ".join(row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {FINISHED_JOBS}", (1.0,)))
    assert "idx_jobs_finished_at (finished_at>?)" in plan


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "not-listed-yet"])
def test_a_finish_moves_its_ticket_before_the_next_cycle(tmp_path: Path, listed: bool) -> None:
    now = [100.0]
    dispatcher, queue = helpers.setup(tmp_path, now)
    helpers.track(queue)
    green = {HEAD: helpers.CIResult("success")}
    source = _Source(
        helpers.ticket(head=HEAD, ci=green),
        helpers.ticket(*([_ready()] if listed else []), head=HEAD, ci=green),
    )
    reader = FinishedReader(queue.path, clock=lambda: now[0])
    seen: list[tuple[list[str], int]] = []

    def push() -> None:
        seen.append((helpers._handoff_events(queue), helpers.job_count(queue, "review")))
        if len(seen) == 1:
            helpers._done_build(queue, "ready-x")
            now[0] = 200.0

    PollLoop(dispatcher, source, sleep=_sleep, interval_seconds=60, finished=reader).run(
        max_polls=2, after_poll=push
    )
    assert source.fresh_reads[0] == KEY
    assert seen[0] == ([], 0)
    # An unlisted comment is a lagging read: nothing is flagged until the full cycle.
    assert seen[1] == ((["handoff-verified"], 1) if listed else ([], 0))
