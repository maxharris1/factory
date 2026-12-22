"""A finished job wakes the poll loop instead of waiting for the next full cycle."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import test_dispatcher as helpers
from lib.commands.common import StopAtBoundary
from lib.dispatcher import PollLoop
from lib.poll.cache import Pacing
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


def test_a_ready_whose_pushed_head_lags_waits_for_the_full_cycle(tmp_path: Path) -> None:
    """_ready settles a ready at another head for good, so the early re-read must not reach it."""
    now = [100.0]
    dispatcher, queue = helpers.setup(tmp_path, now)
    helpers.track(queue)
    helpers._done_build(queue, "ready-x")
    now[0] = 200.0
    green = {HEAD: helpers.CIResult("success")}
    lagging = _Source(helpers.ticket(), helpers.ticket(_ready(), head="b" * 40))
    dispatcher.poll_nudged(lagging, [KEY], {KEY})
    assert helpers._handoff_events(queue) == []
    with queue.connect() as connection:
        assert connection.execute("SELECT count(*) FROM handled_comments").fetchone()[0] == 0

    caught_up = helpers.ticket(_ready(), head=HEAD, ci=green)
    dispatcher.poll_nudged(_Source(caught_up, caught_up), [KEY], {KEY})
    assert helpers.job_count(queue, "review") == 1


@pytest.mark.parametrize("recipient", ["grok", "qa"])
def test_the_reader_leaves_grok_and_qa_jobs_to_the_cycle(tmp_path: Path, recipient: str) -> None:
    now = [100.0]
    _, queue = helpers.setup(tmp_path, now)
    reader = FinishedReader(queue.path, clock=lambda: now[0])
    helpers._done_build(queue, "ready-x")
    with queue.connect() as connection:
        connection.execute("UPDATE jobs SET recipient = ?", (recipient,))
    assert reader.take() == ()


def test_the_reader_follows_a_replaced_database(tmp_path: Path) -> None:
    now = [100.0]
    (tmp_path / "live").mkdir()
    (tmp_path / "restored").mkdir()
    _, live = helpers.setup(tmp_path / "live", now)
    reader = FinishedReader(live.path, clock=lambda: now[0])
    assert reader.take() == ()
    _, restored = helpers.setup(tmp_path / "restored", now)
    helpers._done_build(restored, "ready-x")
    with sqlite3.connect(restored.path) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for suffix in ("-wal", "-shm"):
        live.path.with_name(live.path.name + suffix).unlink(missing_ok=True)
    restored.path.replace(live.path)
    assert reader.take() == (KEY,)


def test_the_dispatcher_schema_adds_the_finished_index_to_an_existing_queue(tmp_path: Path) -> None:
    """`orch poll` opens the queue with ExistingJobQueue, which makes no index."""
    dispatcher, queue = helpers.setup(tmp_path)
    with queue.connect() as connection:
        connection.execute("DROP INDEX idx_jobs_finished_at")
    dispatcher.schema.initialize()
    with queue.connect() as connection:
        found = connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_jobs_finished_at'").fetchone()
    assert found is not None


def test_a_failed_early_read_is_left_to_the_cycle_without_a_poll_error(tmp_path: Path) -> None:
    now = [100.0]
    dispatcher, queue = helpers.setup(tmp_path, now)
    helpers.track(queue)
    source = _Source(helpers.ticket(), None)

    def refuse(ref):
        raise RuntimeError("Linear poll budget is exhausted")

    source.fresh_ticket = refuse
    dispatcher.poll_nudged(source, [KEY], {KEY})
    with queue.connect() as connection:
        assert connection.execute("SELECT count(*) FROM poll_errors").fetchone()[0] == 0
    dispatcher.poll_nudged(source, [KEY])
    with queue.connect() as connection:
        assert connection.execute("SELECT count(*) FROM poll_errors").fetchone()[0] == 1


class _Recorder:
    def __init__(self) -> None:
        self.cycle_clock = None
        self.events: list[str] = []
        self.on_cycle = lambda: None

    def poll_once(self, source: object) -> None:
        self.events.append("cycle")
        self.on_cycle()

    def poll_nudged(self, source: object, keys, finished=()) -> None:
        self.events.append("early")
        self.cycle_clock.add_call("fresh", "billed", 7)


class _Finished:
    def __init__(self) -> None:
        self.keys: tuple = (KEY,)

    def take(self):
        keys, self.keys = self.keys, ()
        return keys


class _Paced:
    def __init__(self, reason: str, shed: bool) -> None:
        self.reason, self.shed, self.billed = reason, shed, []

    def pacing(self, interval, billed, cycle_seconds):
        self.billed.append(billed)
        return Pacing(interval, self.shed, self.reason)


@pytest.mark.parametrize(("reason", "shed"), [("normal", False), ("stretch", False), ("shed", True), ("pause", True)])
def test_finished_jobs_wake_only_with_quota_to_spare_and_their_calls_count(reason: str, shed: bool) -> None:
    dispatcher, source = _Recorder(), _Paced(reason, shed)
    PollLoop(dispatcher, source, sleep=_sleep, interval_seconds=60, finished=_Finished()).run(max_polls=3)
    assert dispatcher.events == (["cycle"] * 3 if shed else ["cycle", "early", "cycle", "cycle"])
    assert source.billed == ([0, 0] if shed else [0, 7])


def test_a_stop_during_the_cycle_exits_before_an_early_reread() -> None:
    dispatcher = _Recorder()
    stopper = StopAtBoundary(sleep=_sleep)
    dispatcher.on_cycle = lambda: stopper.on_term(15, None)
    with pytest.raises(SystemExit) as stopped:
        PollLoop(dispatcher, object(), sleep=stopper.sleep, interval_seconds=60, finished=_Finished()).run()
    assert stopped.value.code == 143
    assert dispatcher.events == ["cycle"]
