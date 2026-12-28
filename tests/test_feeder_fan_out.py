"""The feeder's per-project GitHub reads run through the poller's ordered
fan-out (issue #2641): the report, rows, log lines and writes match the
serial run whatever the workers and read latency."""

from __future__ import annotations

import base64
import json
import random
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from lib.commands.poll import _feeder
from lib.dispatch.types import BaseCheck
from lib.feeder import Feeder, FeedReport, inline_fan_out
from lib.github_actions import GhResult
from lib.poll_source import LivePollSource
from lib.queue import SQLiteJobQueue
from tests.test_feeder import (
    FACTORY_MD,
    GITHUB_ORCH,
    REQUIRED_MD,
    FakeGitHub,
    FakeLinear,
    context_for,
    issue,
    machines,
    orch_config,
    rows,
)
from tests.test_feeder_template import body
from tests.test_github_quota import limited
from tests.test_poll_fan_out import source

REPOS = ("owner/app", "owner/lib", "owner/tools", "owner/docs")
HEAD = "d" * 40

ORCH = """
poll_seconds: 60
grok:
  webhook_url_env: FACTORY_WEBHOOK_URL
  webhook_key_env: FACTORY_WEBHOOK_KEY
trusted_logins:
  maxharris1: [grok-bot, claude-bot, codex-bot]
projects:
""" + "".join(
    f"""  - repo: {repo}
    factory_ref: main
    intake:
      label: factory:ready
      natural_label: factory:idea
"""
    for repo in REPOS
)

READS = frozenset(
    {"github_intake", "branch_sha", "base_checks", "closed_issues_since", "issue_record"}
)


class SlowGitHub:
    """FakeGitHub whose reads take a random time and may fail for one repo or branch."""

    def __init__(self, github: FakeGitHub, latency: float, failing: Callable[[str, tuple], bool]):
        self.github = github
        self.latency = latency
        self.failing = failing
        self.live = 0
        self.peak = 0
        self.lock = threading.Lock()

    def __getattr__(self, name: str):
        method = getattr(self.github, name)
        if name not in READS:
            return method

        def read(*args, **kwargs):
            with self.lock:
                self.live += 1
                self.peak = max(self.peak, self.live)
            try:
                time.sleep(random.uniform(0, self.latency))
                if self.failing(name, args):
                    raise RuntimeError(f"{name} unreadable for {args[0]}")
                return method(*args, **kwargs)
            finally:
                with self.lock:
                    self.live -= 1

        return read


def board() -> FakeGitHub:
    github = FakeGitHub()
    for index, repo in enumerate(REPOS):
        target = f"feature/{index}"
        if index % 2 == 0:
            github.branches[(repo, target)] = f"{index + 1}" * 40
        github.issues[repo] = [
            issue(10 * index + 1, repo=repo, created_at=100.0 + index),
            issue(10 * index + 2, repo=repo, created_at=200.0 + index,
                  body=body(extra=f"Target branch: {target}"), template=False),
            issue(10 * index + 3, repo=repo, labels=("factory:idea",), created_at=300.0 + index),
        ]
        conclusion = "failure" if repo == "owner/tools" else "success"
        github.main_checks[(repo, "main")] = {
            "test (1/1)": BaseCheck("test (1/1)", conclusion, "77", "1", HEAD)
        }
    github.filed[("owner/app", 50)] = {
        "title": "Parent", "body": "Big ticket.", "labels": ("factory:ready",), "state": "open",
    }
    github.filed[("owner/app", 51)] = {
        "title": "Part", "body": "Split from #50 (plan https://github.com/owner/app/pull/1#issuecomment-7).\n",
        "labels": (), "state": "closed", "reason": "completed", "closed_at": 20_000.0,
    }
    return github


def never(name: str, args: tuple) -> bool:
    return False


peaks: list[int] = []


def feed(
    tmp_path: Path,
    fan_out,
    *,
    latency: float = 0.0,
    failing: Callable[[str, tuple], bool] = never,
    unreadable: str | None = None,
) -> tuple[list[FeedReport], dict, list[str], list[tuple], dict]:
    clock = [10_000.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: clock[0])
    github = board()

    def factory_for(project):
        time.sleep(random.uniform(0, latency))
        if project.repo == unreadable:
            raise RuntimeError(f"factory.md unreadable for {project.repo}")
        return context_for(REQUIRED_MD)

    logs: list[str] = []
    slow = SlowGitHub(github, latency, failing)
    feeder = Feeder(
        queue,
        orch_config(tmp_path, ORCH),
        machines(tmp_path, box=8),
        github=slow,
        linear=FakeLinear(),
        factory_for=factory_for,
        head=lambda: None,
        log=logs.append,
        **({} if fan_out is None else {"fan_out": fan_out}),
    )
    reports = []
    for _ in range(2):
        reports.append(feeder.feed_once())
        clock[0] += 60
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        jobs = connection.execute(
            "SELECT repo, ticket_id, action, dedupe_key, detail FROM jobs ORDER BY rowid"
        ).fetchall()
    writes = {
        "pulls": github.pulls,
        "posted": github.posted,
        "commits": github.commits,
        "labels": github.labels,
        "filed": github.filed,
    }
    peaks.append(slow.peak)
    return reports, rows(tmp_path / "orch.db"), logs, jobs, writes


FAN_OUTS = {
    "inline": lambda: inline_fan_out,
    "1 worker": lambda: source(1).fan_out,
    "6 workers": lambda: source(6).fan_out,
}

FAILURES = {
    "none": {},
    "factory.md": {"unreadable": "owner/lib"},
    "intake": {"failing": lambda name, args: name == "github_intake" and args[0] == "owner/lib"},
    "main CI": {"failing": lambda name, args: name == "base_checks" and args[0] == "owner/docs"},
    "closed issues": {"failing": lambda name, args: name == "closed_issues_since" and args[0] == "owner/app"},
    "one target": {"failing": lambda name, args: name == "branch_sha" and args[1] == "feature/2"},
}


@pytest.mark.parametrize("failure", FAILURES)
def test_feed_once_matches_the_serial_run_at_1_and_6_workers(tmp_path: Path, failure: str) -> None:
    serial = feed(tmp_path / "serial", None, **FAILURES[failure])

    for name, fan_out in FAN_OUTS.items():
        run = feed(tmp_path / name, fan_out(), latency=0.005, **FAILURES[failure])
        assert run == serial, f"{name} differs from the serial run"


def test_six_workers_overlap_the_reads(tmp_path: Path) -> None:
    peaks.clear()
    feed(tmp_path / "one", source(1).fan_out, latency=0.01)
    feed(tmp_path / "six", source(6).fan_out, latency=0.01)

    assert peaks[0] == 1
    assert peaks[1] > 1


def test_the_fixture_feeds_holds_and_queues(tmp_path: Path) -> None:
    reports, fed_rows, logs, jobs, writes = feed(tmp_path, source(6).fan_out, latency=0.01)

    assert reports[0].fed and reports[0].blocked and reports[0].natural_queued
    assert reports[0].errors == 0
    assert {row["state"] for row in fed_rows.values()} >= {"fed", "waiting-blocked"}
    assert any("held: target branch feature/1 does not exist" in line for line in logs)
    assert "feeder: closed split parent owner/app#50 (all parts merged)" in logs
    assert writes["filed"][("owner/app", 50)]["state"] == "closed"
    assert {action for _, _, action, _, _ in jobs} >= {"intake-clarify", "blocked"}


@pytest.mark.parametrize(
    ("failure", "line"),
    [
        ("factory.md", "feeder: cannot read intake for owner/lib: "),
        ("intake", "feeder: cannot read intake for owner/lib: "),
        ("main CI", "feeder: cannot read main CI for owner/docs@main: "),
        ("closed issues", "feeder: cannot read closed issues for owner/app: "),
        ("one target", "feeder: cannot read target branch owner/tools@feature/2: "),
    ],
)
def test_a_failed_read_is_logged_counted_and_the_other_projects_still_feed(
    tmp_path: Path, failure: str, line: str
) -> None:
    reports, fed_rows, logs, _, _ = feed(tmp_path, source(6).fan_out, latency=0.01, **FAILURES[failure])

    assert reports[0].errors >= 1
    assert any(entry.startswith(line) for entry in logs)
    assert len({ref.repo.lower() for ref in reports[0].fed}) >= 2


SPLIT_PART = {
    "number": 51,
    "title": "Part",
    "state": "closed",
    "state_reason": "completed",
    "closed_at": "2100-01-01T00:00:00Z",
    "user": {"login": "maxharris1"},
    "body": "Split from #50 (plan https://github.com/owner/app/pull/1#issuecomment-7).\n",
    "labels": [],
}

NATURAL_ISSUE = {
    "repos/owner/app/issues?state=open&labels=idea": [
        {"number": 1, "labels": [{"name": "idea"}], "title": "rough issue"}
    ],
    "repos/owner/app/issues/1/events?": [
        {"event": "labeled", "label": {"name": "idea"}, "actor": {"login": "maxharris1"}}
    ],
    "repos/owner/app/pulls?": [{"number": 50, "state": "open", "head": {"ref": "factory/issue-1"}}],
}

MERGED_SPLIT = {
    "repos/owner/app/issues?state=closed": [SPLIT_PART],
    "repos/owner/app/issues/50?": {"number": 50, "state": "open", "body": "Big ticket.", "labels": []},
    "search/issues?": {"total_count": 1, "incomplete_results": False, "items": [SPLIT_PART]},
}


def live_feed(
    tmp_path: Path, workers: int, app: dict[str, object], throttled: str
) -> tuple[FeedReport, list[str], list[tuple]]:
    app_project = GITHUB_ORCH.replace("label: factory:ready", "label: factory:ready\n      natural_label: idea")
    lib_project = app_project[app_project.index("  - repo:"):].replace("owner/app", "owner/lib")
    config = orch_config(tmp_path, app_project + lib_project)

    def gh(argv: list[str], timeout: float) -> GhResult:
        route = next((arg for arg in argv if arg.startswith(("repos/", "search/"))), "")
        if route.startswith(f"repos/owner/lib/{throttled}"):
            time.sleep(0.05)
            return limited(429, retry_after="120")
        value: object = {"id": 1} if "POST" in argv else []
        if route.endswith("/contents/factory.md"):
            value = {"encoding": "base64", "content": base64.b64encode(FACTORY_MD.encode()).decode()}
        for prefix, answer in app.items():
            if f"{route}?".startswith(prefix):
                value = answer
        return GhResult(0, json.dumps(value), "")

    logs: list[str] = []
    with LivePollSource(config, environ={}, gh_runner=gh, read_workers=workers) as live:
        queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 10_000.0)
        feeder = _feeder(config, queue, None, live)
        feeder.log = logs.append
        live.begin_cycle()
        report = feeder.feed_once()
    with queue.connect() as connection:
        jobs = [tuple(row) for row in connection.execute("SELECT repo, ticket_id, action FROM jobs")]
    return report, logs, jobs


def logged_before(logs: list[str], line: str, later: str) -> bool:
    return line in logs and logs.index(line) < next(
        index for index, entry in enumerate(logs) if entry.startswith(later)
    )


@pytest.mark.parametrize("workers", [1, 6])
def test_a_later_projects_rate_limited_natural_read_keeps_the_earlier_projects_intake(
    tmp_path: Path, workers: int
) -> None:
    report, logs, jobs = live_feed(
        tmp_path, workers, NATURAL_ISSUE, throttled="issues?state=open&labels=idea"
    )

    assert (report.natural_queued, report.errors) == (1, 1)
    assert jobs == [("owner/app", "50", "intake-clarify")]
    assert logged_before(
        logs,
        "feeder: queued intake-clarify for owner/app#1 (idea)",
        "feeder: cannot read natural intake for owner/lib: ",
    )


@pytest.mark.parametrize("workers", [1, 6])
def test_a_later_projects_rate_limited_closed_issues_read_keeps_the_earlier_split_close(
    tmp_path: Path, workers: int
) -> None:
    _, logs, _ = live_feed(tmp_path, workers, MERGED_SPLIT, throttled="issues?state=closed")

    assert logged_before(
        logs,
        "feeder: closed split parent owner/app#50 (all parts merged)",
        "feeder: cannot read closed issues for owner/lib: ",
    )
