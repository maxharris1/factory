from __future__ import annotations

import io
import sqlite3
from dataclasses import replace
from pathlib import Path

from lib.poll_source import RetryablePollSourceError
from lib.status import main as status_main
from tests.pool_helpers import LOCAL_BOX_MACHINES
from tests.test_feeder import FeederSource, dispatcher_for, issue, make_feeder, rows


class FlakySource(FeederSource):
    def __init__(self, github, *, failures: int = 0, closed: bool = False):
        super().__init__(github)
        self.failures = failures
        self.closed = closed
        self.reads: list[str] = []

    def fresh_ticket(self, ref):
        self.reads.append(ref.ticket_id)
        if self.failures:
            self.failures -= 1
            raise RetryablePollSourceError("GitHub returned HTTP 502")
        ticket = super().fresh_ticket(ref)
        return replace(ticket, closed=True) if self.closed and ticket is not None else ticket


def _tracked(tmp_path: Path) -> set[tuple[str, str]]:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        return {tuple(row) for row in connection.execute("SELECT repo, ticket_id FROM tracked_tickets")}


def _builds(queue) -> list[str]:
    return [job.request.ticket_id for job in queue.outstanding() if job.request.recipient == "claude"]


def test_a_retryable_fresh_read_is_retried_on_the_next_poll(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues["owner/app"] = [issue(85)]
    dispatcher = dispatcher_for(tmp_path, queue, feeder)
    source = FlakySource(github, failures=1)

    dispatcher.poll_once(source)

    assert _tracked(tmp_path) == set()
    assert _builds(queue) == []
    assert rows(tmp_path / "orch.db")["85"]["state"] == "fed"

    dispatcher.poll_once(source)

    assert _tracked(tmp_path) == {("owner/app", "501")}
    assert _builds(queue) == ["501"]
    assert source.reads == ["501", "501"]


def test_a_fed_row_left_untracked_before_the_deploy_is_recovered(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues["owner/app"] = [issue(85)]
    feeder.feed_once()
    assert rows(tmp_path / "orch.db")["85"]["state"] == "fed"

    dispatcher_for(tmp_path, queue, feeder).poll_once(FlakySource(github))

    assert _tracked(tmp_path) == {("owner/app", "501")}
    assert _builds(queue) == ["501"]


def test_a_closed_untracked_ticket_is_no_longer_read(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues["owner/app"] = [issue(85)]
    dispatcher = dispatcher_for(tmp_path, queue, feeder)
    source = FlakySource(github, closed=True)

    dispatcher.poll_once(source)
    dispatcher.poll_once(source)

    assert _tracked(tmp_path) == set()
    assert rows(tmp_path / "orch.db")["85"]["state"] == "closed"
    assert source.reads == ["501"]


def _status(tmp_path: Path, at: float) -> str:
    stdout = io.StringIO()
    assert status_main(["--db", str(tmp_path / "orch.db"), "--machines", str(LOCAL_BOX_MACHINES)],
                       stdout=stdout, clock=lambda: at) == 0
    return stdout.getvalue()


def test_orch_status_flags_a_ticket_fed_but_untracked_for_over_15_minutes(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    dispatcher_for(tmp_path, queue)
    github.issues["owner/app"] = [issue(85)]
    feeder.feed_once()
    fed_at = rows(tmp_path / "orch.db")["85"]["fed_at"]

    assert "fed-untracked" not in _status(tmp_path, fed_at + 15 * 60)

    text = _status(tmp_path, fed_at + 16 * 60)
    assert "Needs attention (1)" in text
    assert "fed-untracked: fed 16m ago, not tracked yet" in text


def test_orch_status_does_not_flag_a_tracked_ticket(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues["owner/app"] = [issue(85)]
    dispatcher_for(tmp_path, queue, feeder).poll_once(FlakySource(github))
    fed_at = rows(tmp_path / "orch.db")["85"]["fed_at"]

    assert "fed-untracked" not in _status(tmp_path, fed_at + 60 * 60)
