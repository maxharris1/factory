from __future__ import annotations

import io
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatcher import Dispatcher
from lib.poll_source import LivePollSource, RetryablePollSourceError
from lib.status import main as status_main
from tests.pool_helpers import LOCAL_BOX_MACHINES
from tests.test_dispatcher import FakeReviewActions
from tests.test_feeder import (
    FakeGrokDelivery, FeederSource, dispatcher_for, issue, make_feeder, rows,
)
from tests.test_live_poll import (
    FACTORY, FakeGh, config, linear_issue, linear_search_page, linear_transport_for,
)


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


def _linear_ticket_source(state_type: str, reads: list[str]):
    gh = FakeGh(FACTORY.format(tickets="linear", ship="handoff"))
    gh.pull = {"state": "open", "draft": True}
    gh.comments = [
        {"id": 1, "user": {"login": "grok-login"}, "created_at": "2026-11-11T12:00:00Z",
         "html_url": "https://github.test/comment/1",
         "body": "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->\nBuild it."},
    ]
    issue_doc = {**linear_issue(identifier="AUT-999"),
                 "state": {"id": "state-done", "name": "Done", "type": state_type}}
    transport = linear_transport_for(issue_doc)

    def counting(url, headers, body, timeout):
        query = json.loads(body)["query"]
        if query.startswith("query FactoryPoll"):
            return linear_search_page([])
        if query.startswith("query FactoryIssue"):
            reads.append("AUT-999")
        return transport(url, headers, body, timeout)

    return LivePollSource(
        config(linear=True), environ={"LINEAR_KEY": "test-placeholder"},
        gh_runner=gh, linear_transport=counting,
    )


@pytest.mark.parametrize("state_type", ["completed", "canceled"])
def test_a_fed_linear_ticket_closed_in_linear_is_closed_not_tracked(
    tmp_path: Path, state_type: str
) -> None:
    feeder, queue, _, _ = make_feeder(tmp_path)
    database = tmp_path / "orch.db"
    dispatcher = Dispatcher(
        database, queue,
        trusted_logins={"github": {"grok-login": {"grok-bot"}},
                        "linear": {"user-1": {"grok-bot"}}},
        review_actions=FakeReviewActions(), grok_delivery=FakeGrokDelivery(),
        feeder=feeder,
    )
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, pr_number, ticket_id, first_seen_at, seen_at, fed_at) "
            "VALUES ('acme/widgets', 'AUT-999', 'linear', 't', 'claude', 'fed', 'low', 0, '12', "
            "'AUT-999', 0, 0, 0)"
        )
    reads: list[str] = []
    source = _linear_ticket_source(state_type, reads)

    dispatcher.poll_once(source)
    dispatcher.poll_once(source)

    with sqlite3.connect(database) as connection:
        feed = connection.execute("SELECT state FROM feeder_items").fetchall()
        jobs = connection.execute("SELECT ticket_id FROM jobs").fetchall()
    assert feed == [("closed",)]
    assert _tracked(tmp_path) == set()
    assert jobs == []
    assert reads == ["AUT-999"]


def test_fed_ticket_reads_run_in_the_discovery_lane(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues["owner/app"] = [issue(85)]
    lanes: list[bool] = []

    class LaneSource(FlakySource):
        lane = False

        @contextmanager
        def discovery(self):
            self.lane = True
            try:
                yield
            finally:
                self.lane = False

        def fresh_ticket(self, ref):
            lanes.append(self.lane)
            return super().fresh_ticket(ref)

    dispatcher_for(tmp_path, queue, feeder).poll_once(LaneSource(github))

    assert lanes == [True]
    assert _tracked(tmp_path) == {("owner/app", "501")}
