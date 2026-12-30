from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot
from lib.feeder import feeder_counts, feeder_items
from lib.feeder_gates import github_ref
from lib.poll.errors import RetryablePollSourceError
from lib.poll_source import FedPulls, LivePollSource
from lib.status import SQLiteStatusReader
from tests.test_feeder import (
    GITHUB_ORCH,
    LINEAR_FACTORY_MD,
    LINEAR_ORCH,
    FakeGitHub,
    FakeLinear,
    context_for,
    dispatcher_for,
    headers,
    issue,
    linear_issue,
    make_feeder,
    rows,
)
from tests.test_feeder_target import LINEAR_REPO, TARGET, linear_ticket, targeted
from tests.test_linear_multi_project import transport_for
from tests.test_live_poll import FakeGh, config
from tests.test_live_poll import linear_issue as polled_issue

START = 10_000.0
TWO_REPO_ORCH = GITHUB_ORCH.replace("owner/app", "Owner/App") + """  - repo: Owner/Lib
    factory_ref: main
    intake:
      label: factory:ready
"""
NO_COUNTS = {"eligible": 0, "fed": 0, "waiting_capacity": 0, "waiting_blocked": 0}


class FlakyLinear(FakeLinear):
    error: Exception | None = None

    def linear_intake(self, project_ids, state, assignees):
        if self.error is not None:
            raise self.error
        return super().linear_intake(project_ids, state, assignees)


def blocked(key: str, *blockers: tuple[str, str]):
    return replace(linear_issue(key), blocked_by=blockers)


def linear_waiters(tmp_path: Path):
    now = [START]
    linear = FlakyLinear()
    linear.issues = [
        blocked("AUT-10", ("AUT-1", "started"), ("AUT-2", "unstarted")),
        blocked("AUT-11", ("AUT-3", "started")),
    ]
    feeder, queue, github, _ = make_feeder(
        tmp_path, orch=LINEAR_ORCH, linear=linear, factory_text=LINEAR_FACTORY_MD, now=now
    )
    dispatcher_for(tmp_path, queue)
    assert feeder.feed_once().blocked == 2
    return feeder, queue, github, linear, now


def fail_scan(feeder, linear: FlakyLinear, mode: str) -> None:
    if mode == "poll budget":
        linear.error = RetryablePollSourceError("Linear poll budget is exhausted")
        return

    def unread(project):
        raise RetryablePollSourceError("factory.md is unread")

    feeder.factory_for = unread


def restore_scan(feeder, linear: FlakyLinear) -> None:
    linear.error = None
    feeder.factory_for = lambda project: context_for(LINEAR_FACTORY_MD)


def two_repos(tmp_path: Path):
    now = [START]
    github = FakeGitHub()
    github.issues = {
        "Owner/App": [
            issue(1, repo="Owner/App", created_at=1.0),
            issue(2, repo="Owner/App", created_at=2.0, body="Depends on: #90"),
        ],
        "Owner/Lib": [issue(3, repo="Owner/Lib", created_at=3.0, body="Depends on: #91")],
    }
    feeder, queue, github, _ = make_feeder(tmp_path, orch=TWO_REPO_ORCH, github=github, now=now)
    dispatcher_for(tmp_path, queue)
    feeder.feed_once()
    before = rows(tmp_path / "orch.db")
    assert {key: row["state"] for key, row in before.items()} == {
        "1": "fed", "2": "waiting-blocked", "3": "waiting-blocked",
    }
    return feeder, queue, github, now, before


@pytest.mark.parametrize("mode", ["poll budget", "project context"])
def test_failed_linear_scans_retain_waiting_rows_without_acting(tmp_path: Path, mode: str) -> None:
    feeder, queue, github, linear, now = linear_waiters(tmp_path)
    before = rows(tmp_path / "orch.db")
    assert {key: row["waiting_reason"] for key, row in before.items()} == {
        "AUT-10": "waiting on AUT-1, AUT-2", "AUT-11": "waiting on AUT-3",
    }
    fail_scan(feeder, linear, mode)

    for _ in range(2):
        now[0] += 60
        report = feeder.feed_once()

        assert rows(tmp_path / "orch.db") == before
        assert (report.eligible, report.fed, report.waiting, report.blocked, report.errors) == (0, (), 0, 0, 1)

    with queue.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert (github.branches, github.commits, github.pulls, github.posted) == ({}, [], {}, {})
    assert linear.posted == {}


def test_recovery_refreshes_rows_reevaluates_blockers_and_retires_omissions(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    feeder, _, github, linear, now = linear_waiters(tmp_path)
    fail_scan(feeder, linear, "poll budget")
    for _ in range(2):
        now[0] += 60
        feeder.feed_once()

    restore_scan(feeder, linear)
    linear.issues = [
        blocked("AUT-10", ("AUT-1", "completed"), ("AUT-2", "started")),
        blocked("AUT-11", ("AUT-3", "completed")),
    ]
    now[0] += 60
    report = feeder.feed_once()

    assert [ref.ticket_id for ref in report.fed] == ["AUT-11"]
    recovered = rows(db)
    assert {key: (row["first_seen_at"], row["seen_at"]) for key, row in recovered.items()} == {
        "AUT-10": (START, now[0]), "AUT-11": (START, now[0]),
    }
    assert (recovered["AUT-10"]["state"], recovered["AUT-10"]["waiting_reason"]) == (
        "waiting-blocked", "waiting on AUT-2",
    )
    assert (recovered["AUT-11"]["state"], recovered["AUT-11"]["waiting_reason"]) == ("fed", None)

    listing, linear.issues = linear.issues, []
    now[0] += 60
    feeder.feed_once()
    assert rows(db) == {"AUT-11": recovered["AUT-11"]}

    linear.issues = listing[1:]
    now[0] += 60
    assert feeder.feed_once().fed == ()
    assert len(github.branches) == len(github.commits) == len(github.pulls) == 1
    assert {key: [item["kind"] for item in headers(posted)] for key, posted in linear.posted.items()} == {
        "uuid-AUT-11": ["brief", "go"],
    }


def test_a_feed_begun_but_unfinished_survives_recovery_and_omission(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    feeder, _, github, linear, now = linear_waiters(tmp_path)
    linear.issues = [blocked("AUT-11", ("AUT-3", "completed"))]
    github.fail["pull"] = 1
    now[0] += 60
    feeder.feed_once()
    begun = rows(db)["AUT-11"]
    assert begun["state"] == "error" and begun["branch"] is not None

    fail_scan(feeder, linear, "poll budget")
    now[0] += 60
    feeder.feed_once()
    restore_scan(feeder, linear)
    linear.issues = []
    now[0] += 60
    feeder.feed_once()

    kept = rows(db)["AUT-11"]
    assert (kept["branch"], kept["first_seen_at"]) == (begun["branch"], START)


def test_two_repo_cycle_retires_only_read_repo_and_preserves_unread_repo(tmp_path: Path) -> None:
    feeder, _, github, now, before = two_repos(tmp_path)
    github.issues = {}
    github.fail["intake:Owner/Lib"] = 1
    now[0] += 60

    report = feeder.feed_once()

    assert (report.eligible, report.errors) == (0, 1)
    assert rows(tmp_path / "orch.db") == {"1": before["1"], "3": before["3"]}

    now[0] += 60
    assert feeder.feed_once().errors == 0
    assert rows(tmp_path / "orch.db") == {"1": before["1"]}


def test_retained_rows_stay_out_of_current_poll_summaries_and_signals(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    feeder, _, github, now, before = two_repos(tmp_path)

    def summaries():
        with sqlite3.connect(db) as connection:
            connection.row_factory = sqlite3.Row
            counts = feeder_counts(connection)
            listed = [item["issue"] for item in feeder_items(connection)]
        published = collect_snapshot(db, tmp_path / "none.log", now=now[0])["feeder"]
        status = SQLiteStatusReader(db).feeder()
        assert status is not None
        assert [item["issue"] for item in published["items"]] == listed
        assert [item.issue for item in status.items] == listed
        assert {key: published[key] for key in counts} == counts
        return counts, listed

    github.issues["Owner/App"] = [issue(4, repo="Owner/App", created_at=4.0, body="Depends on: #92")]
    github.fail["intake:Owner/Lib"] = 2
    github.status_reads.clear()
    now[0] += 60
    report = feeder.feed_once()

    assert (report.eligible, report.blocked, report.fed) == (1, 1, ())
    assert summaries() == ({**NO_COUNTS, "eligible": 1, "waiting_blocked": 1}, ["4"])
    read = frozenset().union(*github.status_reads)
    assert github_ref("Owner/App", 92) in read
    assert read.isdisjoint({github_ref("Owner/Lib", 3), github_ref("Owner/Lib", 91)})

    github.fail["intake:Owner/App"] = 1
    now[0] += 60
    assert feeder.feed_once().errors == 2
    assert summaries() == (NO_COUNTS, [])
    assert rows(db)["3"] == before["3"]


def targeted_waiter(tmp_path: Path, github: FakeGitHub):
    now = [START]
    linear = FlakyLinear()
    linear.issues = [linear_ticket(targeted())]
    feeder, queue, _, _ = make_feeder(
        tmp_path, orch=LINEAR_ORCH, github=github, linear=linear, factory_text=LINEAR_FACTORY_MD, now=now
    )
    return feeder, queue, linear, now


def polled_source(tmp_path: Path) -> LivePollSource:
    base = config(linear=True)
    (project,) = base.projects
    project = replace(
        project, repo=LINEAR_REPO, factory_ref="dev", linear_project_ids=frozenset({"proj-1"})
    )
    gh = FakeGh(LINEAR_FACTORY_MD)
    gh.branch_pulls = []
    return LivePollSource(
        replace(base, projects=(project,)),
        environ={"LINEAR_KEY": "key"},
        gh_runner=gh,
        linear_transport=transport_for({"AUT-7": polled_issue(project="proj-1", identifier="AUT-7")}),
        fed_pulls=FedPulls(tmp_path / "orch.db"),
    )


def test_a_build_queued_during_a_failed_scan_ignores_the_retained_target(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    feeder, queue, linear, now = targeted_waiter(tmp_path, FakeGitHub())
    dispatcher = dispatcher_for(tmp_path, queue, feeder)
    dispatcher.trusted_logins["linear"] = {"linear:user-1": {"grok-bot"}}
    assert feeder.feed_once().blocked == 1
    before = rows(db)
    assert (before["AUT-7"]["branch"], before["AUT-7"]["base_branch"]) == (None, TARGET)

    fail_scan(feeder, linear, "poll budget")
    now[0] += 60
    dispatcher.poll_once(polled_source(tmp_path))

    assert rows(db) == before
    with sqlite3.connect(db) as connection:
        ((detail,),) = connection.execute("SELECT detail FROM jobs WHERE action = 'build'").fetchall()
    assert json.loads(detail)["base_branch"] == "dev"


def test_a_waiting_target_is_a_base_only_while_the_last_poll_listed_it(tmp_path: Path) -> None:
    feeder, _, linear, now = targeted_waiter(tmp_path, FakeGitHub())
    pulls = FedPulls(tmp_path / "orch.db")
    feeder.feed_once()
    assert pulls.base(LINEAR_REPO, "AUT-7") == TARGET

    fail_scan(feeder, linear, "project context")
    now[0] += 60
    feeder.feed_once()
    assert pulls.base(LINEAR_REPO, "AUT-7") is None

    restore_scan(feeder, linear)
    now[0] += 60
    feeder.feed_once()
    assert pulls.base(LINEAR_REPO, "AUT-7") == TARGET


@pytest.mark.parametrize("state", ["error", "fed"])
def test_a_begun_feed_keeps_its_frozen_base_through_a_failed_scan(tmp_path: Path, state: str) -> None:
    github = FakeGitHub()
    github.branches[(LINEAR_REPO, TARGET)] = "b" * 40
    feeder, _, linear, now = targeted_waiter(tmp_path, github)
    if state == "error":
        github.fail["pull"] = 1
    feeder.feed_once()
    assert rows(tmp_path / "orch.db")["AUT-7"]["state"] == state

    fail_scan(feeder, linear, "poll budget")
    now[0] += 60
    feeder.feed_once()

    assert FedPulls(tmp_path / "orch.db").base(LINEAR_REPO, "AUT-7") == TARGET


@pytest.mark.parametrize(
    "missing", [("poll",), ("state",), ("branch",), ("seen_at",), ("poll", "state", "branch", "seen_at")], ids="+".join
)
def test_a_base_reads_from_tables_that_cannot_show_a_retained_row(tmp_path: Path, missing: tuple[str, ...]) -> None:
    db = tmp_path / "orch.db"
    row = {
        "repo": "owner/app", "issue": "7", "base_branch": TARGET, "state": "eligible", "branch": None, "seen_at": START,
    }
    columns = [name for name in row if name not in missing]
    with sqlite3.connect(db) as connection:
        connection.execute(f"CREATE TABLE feeder_items ({', '.join(columns)})")
        connection.execute(
            f"INSERT INTO feeder_items VALUES ({', '.join('?' * len(columns))})", [row[name] for name in columns]
        )
        if "poll" not in missing:
            connection.execute("CREATE TABLE feeder_poll (id INTEGER PRIMARY KEY, at REAL NOT NULL)")
            connection.execute("INSERT INTO feeder_poll VALUES (1, ?)", (START + 60,))

    assert FedPulls(db).base("Owner/App", "7") == TARGET
