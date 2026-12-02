from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from lib import intake_pause
from lib.feeder import Feeder
from lib.queue import JobRequest, SQLiteJobQueue
from tests.test_feeder import issue, make_feeder, machines, orch_config, rows
from tests.test_feeder_gates import HOME
from tests.test_feeder_idle import IDLE, _attention, _coo, _wakes
from tests.test_natural_intake import (
    FACTORY_MD,
    GITHUB_NATURAL_ORCH,
    LabelAwareFakeGitHub,
    _parse_context,
    _rough_github_issue,
)

SINCE = datetime(2026, 12, 2, 10, tzinfo=timezone.utc).timestamp()


def _pause(queue: SQLiteJobQueue, actor: str = "max", now: float = SINCE) -> intake_pause.Pause:
    with queue.connect() as connection:
        return intake_pause.pause(connection, actor=actor, now=now)


def _resume(queue: SQLiteJobQueue) -> None:
    with queue.connect() as connection:
        intake_pause.resume(connection)


def _read(queue: SQLiteJobQueue) -> intake_pause.Pause | None:
    with queue.connect() as connection:
        return intake_pause.read(connection)


def _jobs(queue: SQLiteJobQueue) -> list[tuple[str, str]]:
    with queue.connect() as connection:
        return [tuple(row) for row in connection.execute("SELECT action, state FROM jobs WHERE recipient != 'grok'")]


def test_a_missing_table_reads_as_not_paused() -> None:
    connection = sqlite3.connect(":memory:")
    assert intake_pause.read(connection) is None
    intake_pause.resume(connection)
    assert intake_pause.read(connection) is None


def test_pause_stores_who_and_since_and_keeps_the_first_pause() -> None:
    connection = sqlite3.connect(":memory:")
    first = intake_pause.pause(connection, actor="max", now=SINCE)
    assert first == intake_pause.Pause(actor="max", since=SINCE)
    assert intake_pause.pause(connection, actor="grok", now=SINCE + 60) == first
    assert intake_pause.read(connection) == first
    intake_pause.resume(connection)
    assert intake_pause.read(connection) is None


def test_change_records_each_request_and_replays_it(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    applied = intake_pause.change(db, request_id="a", actor="max", expect=False, value=True, now=SINCE)
    assert applied == intake_pause.Outcome(previous=False, error=None, at=SINCE)
    with closing(sqlite3.connect(db, isolation_level=None)) as connection:
        assert intake_pause.read(connection) == intake_pause.Pause(actor="max", since=SINCE)
        intake_pause.resume(connection)
    assert intake_pause.change(db, request_id="a", actor="max", expect=False, value=True, now=SINCE + 60) == applied
    stale = intake_pause.change(db, request_id="b", actor="max", expect=True, value=False, now=SINCE + 60)
    assert stale == intake_pause.Outcome(previous=False, error="changed", at=SINCE + 60)


def test_the_feeder_reads_the_flag_each_pass(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=2)
    with queue.connect() as connection:
        assert not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'feeder_pause'"
        ).fetchone()
    github.issues[HOME] = [issue(1)]
    assert len(feeder.feed_once().fed) == 1
    github.issues[HOME] = [issue(1), issue(2)]
    _pause(queue)
    assert feeder.feed_once().fed == ()
    assert rows(tmp_path / "orch.db")["2"]["state"] == "waiting-blocked"


def test_a_ready_ticket_with_free_capacity_is_not_fed_while_paused(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=2)
    github.issues[HOME] = [issue(1)]
    _pause(queue)
    report = feeder.feed_once()
    assert report.fed == ()
    assert report.blocked == 1
    assert github.pulls == {} and github.commits == []
    assert _jobs(queue) == []
    row = rows(tmp_path / "orch.db")["1"]
    assert row["state"] == "waiting-blocked"
    assert row["waiting_reason"] == "intake is paused by max since 2026-12-02 10:00 UTC"


def _natural_feeder(tmp_path: Path):
    github = LabelAwareFakeGitHub()
    github.issues[HOME] = [_rough_github_issue("42")]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 1000.0)
    context = _parse_context(FACTORY_MD)
    feeder = Feeder(
        queue, orch_config(tmp_path, GITHUB_NATURAL_ORCH), machines(tmp_path),
        github=github, linear=None, factory_for=lambda _p: context, head=lambda: "h" * 40,
    )
    return feeder, queue, github


def test_natural_label_intake_is_skipped_while_paused(tmp_path: Path) -> None:
    feeder, queue, github = _natural_feeder(tmp_path)
    _pause(queue)
    paused = feeder.feed_once()
    assert (paused.natural_queued, paused.errors) == (0, 0)
    assert github.pulls == {}
    with queue.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

    _resume(queue)
    assert feeder.feed_once().natural_queued == 1


def test_a_feed_that_recorded_its_branch_before_the_pause_completes(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=2)
    github.issues[HOME] = [issue(85)]
    github.fail["comment"] = 1
    assert feeder.feed_once().fed == ()
    assert rows(tmp_path / "orch.db")["85"]["branch"] is not None
    _pause(queue)
    report = feeder.feed_once()
    assert [ref.ticket_id for ref in report.fed] == ["501"]
    assert rows(tmp_path / "orch.db")["85"]["state"] == "fed"
    assert len(github.pulls) == 1


def test_a_running_job_and_a_queued_fix_round_proceed_while_paused(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=2)
    for action, key in (("build", "7"), ("fix", "8")):
        queue.enqueue(
            JobRequest(repo=HOME, ticket_id=key, action=action, recipient="claude",
                       source_comment_id=key, timeout_seconds=600),
            dedupe_key=key,
        )
    running = queue.claim("claude")
    assert running is not None
    github.issues[HOME] = [issue(1)]
    _pause(queue)
    before = _jobs(queue)
    assert feeder.feed_once().fed == ()
    assert _jobs(queue) == before
    assert sorted(state for _, state in before) == ["queued", "running"]

    waiting = queue.claim("claude")
    assert waiting is not None
    assert {running.request.action, waiting.request.action} == {"build", "fix"}
    assert queue.finish(running.id, owner="claude", handoff_comment_id="c1").state == "done"
    assert queue.finish(waiting.id, owner="claude", handoff_comment_id="c2").state == "done"


def test_the_pause_raises_no_idle_flag_and_no_grok_wake(tmp_path: Path) -> None:
    feeder, queue, _, _ = _coo(tmp_path)
    _pause(queue)
    assert feeder.feed_once().fed == ()
    assert _attention(tmp_path, IDLE) == {}
    assert _wakes(queue) == []


def test_a_stall_flag_from_before_the_pause_clears(tmp_path: Path) -> None:
    feeder, queue, _, _ = _coo(tmp_path)
    feeder.feed_once()
    assert list(_attention(tmp_path, IDLE)) == [(HOME, "19")]
    _pause(queue)
    feeder.feed_once()
    assert _attention(tmp_path, IDLE) == {}


def test_clearing_the_flag_lets_the_next_pass_feed(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=2)
    github.issues[HOME] = [issue(1)]
    _pause(queue)
    assert feeder.feed_once().fed == ()
    _resume(queue)
    assert len(feeder.feed_once().fed) == 1
    assert rows(tmp_path / "orch.db")["1"]["state"] == "fed"


def test_the_pause_survives_a_poller_restart(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=2)
    github.issues[HOME] = [issue(1)]
    _pause(queue)
    assert feeder.feed_once().fed == ()

    restarted, queue, github, _ = make_feeder(tmp_path, box=2)
    github.issues[HOME] = [issue(1)]
    assert restarted.feed_once().fed == ()
    assert github.pulls == {}
    assert _read(queue) == intake_pause.Pause(actor="max", since=SINCE)
