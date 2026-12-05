from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from lib.ci_lane import ci_lane
from lib.dashboard import _ci_pool, _ci_runs, _tables, collect_snapshot
from lib.dashboard_pages.ci import ci_popup
from lib.dashboard_pages.machine import needs_model
from lib.dispatch.ci_board import _forbidden_backoff_seconds
from lib.dispatch.cycle_clock import CycleClock
from lib.dispatch.types import (
    CheckRow,
    CIResult,
    PoolRunner,
    RunJob,
    TicketRef,
    TrackedTicket,
)
from lib.dispatcher import Dispatcher
from lib.github_actions import GitHubAdapterError, GitHubReviewActions
from lib.poll_source import QuotaDeferred
from lib.project_rules import FactoryRead
from lib.queue import JobRequest, SQLiteJobQueue
from tests.test_dispatcher import (
    TRUSTED_LOGINS,
    FakeGrokDelivery,
    FakeReviewActions,
    FakeSource,
    factory,
)

REPO = "Owner/Repo"
HEAD = "a" * 40
NEW_HEAD = "b" * 40
DAY = 24 * 60 * 60


def _popup(dashboard: dict, ticket: str) -> str:
    row = {"repo": REPO, "ticket_id": ticket, "source": None, "tracker": "github"}
    return ci_popup({"ci_runs": dashboard}, f"{REPO}#{ticket}", row)


def check(
    name: str,
    status: str,
    conclusion: str | None = None,
    *,
    run: str = "900",
    job: str = "1",
    started: float | None = 50.0,
    completed: float | None = 60.0,
) -> CheckRow:
    return CheckRow(
        name=name,
        status=status,
        conclusion=conclusion,
        started_at=None if status == "queued" else started,
        completed_at=completed if status == "completed" else None,
        log_url=f"https://github.com/owner/repo/actions/runs/{run}/job/{job}",
        run_id=run,
        job_id=job,
        workflow=f"actions-run:{run}",
    )


def pr(ticket_id: str, head: str | None, *checks: CheckRow) -> TrackedTicket:
    return TrackedTicket(
        repo=REPO,
        ticket_id=ticket_id,
        factory=factory(),
        comments=(),
        current_head=head,
        ci={} if head is None else {head: CIResult("pending", checks=checks)},
        risk="high",
        pr_number=ticket_id,
    )


def hosted(job: str, name: str = "pytest") -> RunJob:
    return RunJob(
        job,
        name,
        "in_progress",
        created_at=40.0,
        started_at=50.0,
        runner_name=f"GitHub Actions {job}",
        runner_kind="github-hosted",
    )


class GitHub:
    def __init__(self) -> None:
        self.jobs: dict[str, Sequence[RunJob] | Exception] = {}
        self.logs: dict[str, str | Exception] = {}
        self.job_reads: list[str] = []
        self.log_reads: list[str] = []
        self.pool: dict[str, Sequence[PoolRunner] | Exception] = {}
        self.pool_reads: list[str] = []

    def run_jobs(self, repo: str, run_id: str) -> Sequence[RunJob]:
        assert repo.lower() == REPO.lower()
        self.job_reads.append(run_id)
        answer = self.jobs.get(run_id, ())
        if isinstance(answer, Exception):
            raise answer
        return answer

    def job_log(self, repo: str, job_id: str) -> str:
        assert repo.lower() == REPO.lower()
        self.log_reads.append(job_id)
        answer = self.logs.get(job_id, "")
        if isinstance(answer, Exception):
            raise answer
        return answer

    def runners(self, repo: str) -> Sequence[PoolRunner]:
        self.pool_reads.append(repo)
        answer = self.pool[repo]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def spent(self) -> int:
        spent = len(self.job_reads) + len(self.log_reads)
        self.job_reads.clear()
        self.log_reads.clear()
        return spent


class ProjectSource(FakeSource):
    def __init__(self, reads: Sequence[FactoryRead]) -> None:
        super().__init__()
        self.reads = tuple(reads)

    def factory_reads(self) -> tuple[FactoryRead, ...]:
        return self.reads


class Board:
    def __init__(self, tmp_path: Path) -> None:
        self.now = [1000.0]
        path = tmp_path / "d.db"
        self.queue = SQLiteJobQueue(path, clock=lambda: self.now[0])
        self.github = GitHub()
        self.lines: list[str] = []
        self.dispatcher = Dispatcher(
            path,
            self.queue,
            trusted_logins=TRUSTED_LOGINS,
            review_actions=FakeReviewActions(),
            grok_delivery=FakeGrokDelivery(),
            log=self.lines.append,
            ci_runs=self.github.run_jobs,
            ci_job_log=self.github.job_log,
            ci_pool=self.github.runners,
        )
        self.dispatcher.cycle_clock = CycleClock()

    def track(self, *ticket_ids: str) -> None:
        with self.queue.connect() as connection:
            connection.executemany(
                "INSERT INTO tracked_tickets VALUES (?, ?, 'github', 0)",
                [(REPO.lower(), ticket_id) for ticket_id in ticket_ids],
            )

    def cycle(self, *tickets: TrackedTicket) -> None:
        self.dispatcher.poll_once(FakeSource(*tickets))

    def pool_cycle(self, *reads: FactoryRead) -> None:
        self.dispatcher.poll_once(ProjectSource(reads))

    def pool(self) -> dict:
        with self.queue.connect() as connection:
            return _ci_pool(connection, self.now[0], _tables(connection))

    def rows(self) -> list[dict[str, object]]:
        with self.queue.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM ci_jobs ORDER BY ticket_id, head, check_name"
                )
            ]

    def history(self) -> list[dict[str, object]]:
        with self.queue.connect() as connection:
            return [
                dict(row)
                for row in connection.execute("SELECT * FROM ci_job_history ORDER BY job_id")
            ]

    def dashboard(self) -> dict:
        with self.queue.connect() as connection:
            return _ci_runs(connection, self.now[0], {}, {})

    def row(self, ticket_id: str, name: str) -> dict[str, object]:
        (row,) = [
            row
            for row in self.rows()
            if row["ticket_id"] == ticket_id and row["check_name"] == name
        ]
        return row


def test_a_cycle_writes_each_tracked_heads_checks_with_their_status(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1", "2", "3")

    board.cycle(
        pr("1", HEAD, check("pytest", "queued", run="901", job="11")),
        pr("2", HEAD, check("pytest", "in_progress", run="902", job="12")),
        pr("3", HEAD, check("pytest", "completed", "success", run="903", job="13")),
    )

    assert [
        (row["ticket_id"], row["status"], row["conclusion"], row["started_at"], row["completed_at"])
        for row in board.rows()
    ] == [
        ("1", "queued", None, None, None),
        ("2", "in_progress", None, 50.0, None),
        ("3", "completed", "success", 50.0, 60.0),
    ]
    first = board.row("1", "pytest")
    assert first == {
        **first,
        "repo": "owner/repo",
        "head": HEAD,
        "pr": "1",
        "run_id": "901",
        "job_id": "11",
        "log_url": "https://github.com/owner/repo/actions/runs/901/job/11",
        "runner_kind": None,
        "failing_tests": None,
        "seen_at": 1000.0,
    }


def test_a_ticket_without_a_head_or_checks_writes_nothing(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1", "2")

    board.cycle(pr("1", None), pr("2", HEAD))

    assert board.rows() == []
    assert board.github.spent() == 0


def test_runner_reads_take_three_runs_a_cycle_until_each_started_run_has_its_runner(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    ids = [str(n) for n in range(1, 6)]
    board.track(*ids)
    tickets = [pr(n, HEAD, check("pytest", "in_progress", run=f"90{n}", job=f"1{n}")) for n in ids]
    for n in ids:
        board.github.jobs[f"90{n}"] = (hosted(f"1{n}"),)

    board.cycle(*tickets)
    assert len(board.github.job_reads) == 3
    assert board.github.spent() == 3
    board.cycle(*tickets)
    assert board.github.spent() == 2
    board.cycle(*tickets)
    assert board.github.spent() == 0

    for n in ids:
        row = board.row(n, "pytest")
        assert (row["runner_name"], row["runner_kind"], row["created_at"]) == (
            f"GitHub Actions 1{n}",
            "github-hosted",
            40.0,
        )


def test_a_queued_check_spends_no_runner_read(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")

    board.cycle(pr("1", HEAD, check("pytest", "queued")))

    assert board.github.spent() == 0


def test_a_check_keeps_its_first_seen_time_until_a_rerun_replaces_it(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")

    board.cycle(pr("1", HEAD, check("pytest", "queued", job="1")))
    board.now[0] = 1100.0
    board.cycle(pr("1", HEAD, check("pytest", "in_progress", job="1")))
    assert (board.row("1", "pytest")["first_seen_at"], board.row("1", "pytest")["seen_at"]) == (1000.0, 1100.0)

    board.now[0] = 1200.0
    board.cycle(pr("1", HEAD, check("pytest", "queued", job="2")))
    assert board.row("1", "pytest")["first_seen_at"] == 1200.0


def test_a_check_without_a_job_id_keeps_its_first_seen_time_only_for_its_own_check_run(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")

    def external(check_id: str, status: str) -> CheckRow:
        return replace(check("external", status), log_url=None, run_id=None, job_id=None, check_id=check_id)

    board.cycle(pr("1", HEAD, external("3", "completed")))
    board.now[0] = 1100.0
    board.cycle(pr("1", HEAD, external("3", "completed")))
    assert board.row("1", "external")["first_seen_at"] == 1000.0

    board.now[0] = 1200.0
    board.cycle(pr("1", HEAD, external("4", "queued")))
    assert board.row("1", "external")["first_seen_at"] == 1200.0


def test_a_job_that_ran_without_a_runner_is_read_once(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    skipped = pr("1", HEAD, check("deploy", "completed", "skipped"))
    board.github.jobs["900"] = (RunJob("1", "deploy", "completed", runner_kind="none"),)

    board.cycle(skipped)
    board.cycle(skipped)

    assert board.github.job_reads == ["900"]
    assert board.row("1", "deploy")["runner_kind"] == "none"


def test_each_failed_job_costs_one_log_read_once(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    failed = pr(
        "1",
        HEAD,
        check("pytest", "completed", "failure", job="1"),
        check("lint", "completed", "failure", job="2"),
        check("build", "completed", "success", job="3"),
    )
    board.github.logs["1"] = "collected 3 items\nFAILED tests/test_a.py::test_b - assert 1 == 2\n1 failed"

    reads = []
    for _ in range(3):
        board.cycle(failed)
        reads.append(list(board.github.log_reads))
        board.github.spent()

    assert reads == [["1"], ["2"], []]
    assert json.loads(str(board.row("1", "pytest")["failing_tests"])) == ["tests/test_a.py::test_b"]
    assert json.loads(str(board.row("1", "lint")["failing_tests"])) == []
    assert board.row("1", "build")["failing_tests"] is None


def test_a_log_that_cannot_be_read_never_starves_the_older_failures(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    failed = pr(
        "1",
        HEAD,
        check("pytest", "completed", "failure", job="1"),
        check("lint", "completed", "cancelled", job="2", started=None),
    )
    board.github.logs["1"] = "FAILED tests/test_a.py::test_b"
    board.github.logs["2"] = RuntimeError("HTTP 404")

    reads = []
    for _ in range(3):
        board.cycle(failed)
        reads.append(list(board.github.log_reads))
        board.github.spent()

    assert sorted(sum(reads, [])) == ["1", "2"]
    assert any("job 2" in line and "RuntimeError" in line for line in board.lines)
    assert json.loads(str(board.row("1", "pytest")["failing_tests"])) == ["tests/test_a.py::test_b"]
    assert json.loads(str(board.row("1", "lint")["failing_tests"])) == []


def test_a_failed_jobs_log_is_read_while_the_rest_of_its_run_still_runs(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.github.logs["1"] = "FAILED tests/test_a.py::test_b"

    board.cycle(
        pr(
            "1",
            HEAD,
            check("pytest", "completed", "failure", job="1"),
            check("e2e", "in_progress", job="2"),
        )
    )

    assert board.github.log_reads == ["1"]
    assert json.loads(str(board.row("1", "pytest")["failing_tests"])) == ["tests/test_a.py::test_b"]


def fix_job_with_log(board: Board, log_tail: str | None) -> None:
    evidence = {
        "ci": {
            "failed_checks": ["pytest"],
            "runs": [["900", "https://github.com/owner/repo/actions/runs/900"]],
            "jobs": [
                {
                    "check": "pytest",
                    "run_id": "900",
                    "run_url": "https://github.com/owner/repo/actions/runs/900",
                    "log_tail": log_tail,
                    "cut": None,
                }
            ],
        }
    }
    board.queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id="1",
            action="fix",
            recipient="claude",
            source_comment_id="verdict-1",
            timeout_seconds=600,
            head=HEAD,
            detail=json.dumps({"evidence": evidence}),
        ),
        dedupe_key="fix-1",
    )


def test_a_busy_board_never_spends_more_than_four_requests_a_cycle(tmp_path: Path) -> None:
    board = Board(tmp_path)
    ids = [str(n) for n in range(10, 22)]
    board.track(*ids)
    tickets = []
    for n in ids:
        failed = int(n) % 3 == 0
        tickets.append(
            pr(
                n,
                HEAD,
                check(
                    "pytest",
                    "completed" if failed else "in_progress",
                    "failure" if failed else None,
                    run=f"9{n}",
                    job=n,
                ),
            )
        )
        board.github.jobs[f"9{n}"] = (hosted(n),)
        board.github.logs[n] = f"FAILED tests/test_{n}.py::test_x"

    spent = []
    for _ in range(6):
        board.cycle(*tickets)
        spent.append((len(board.github.job_reads), len(board.github.log_reads)))
        board.github.spent()

    assert spent == [(3, 1), (3, 1), (3, 1), (3, 1), (0, 0), (0, 0)]
    assert all(row["runner_kind"] == "github-hosted" for row in board.rows())


def test_a_new_head_drops_every_row_of_the_old_head(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.cycle(
        pr(
            "1",
            HEAD,
            check("pytest", "completed", "failure", job="1"),
            check("lint", "completed", "success", job="2"),
        )
    )

    board.now[0] += 60
    board.cycle(pr("1", NEW_HEAD, check("pytest", "queued", run="901", job="3")))

    assert [(row["head"], row["check_name"], row["status"]) for row in board.rows()] == [
        (NEW_HEAD, "pytest", "queued"),
    ]


def test_a_ticket_with_no_head_keeps_its_last_failure(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))

    board.now[0] += 60
    board.cycle(pr("1", None))

    assert [(row["head"], row["conclusion"]) for row in board.rows()] == [(HEAD, "failure")]
    assert [failure["job_id"] for failure in board.dashboard()["failures"]] == ["1"]


def assert_no_stale_ci(board: Board) -> None:
    dashboard = board.dashboard()
    assert dashboard["failures"] == []
    cards = ci_lane({"ci_runs": dashboard, "tickets": []})["cards"]
    assert [
        card
        for card in cards.values()
        if card["status"] == "failed" or card["head_short"] == HEAD[:7]
    ] == []
    assert [row for row in board.rows() if row["head"] == HEAD] == []
    section = _popup(dashboard, "1")
    assert "no CI failures in the last 24 h" in section
    assert "actions/runs/900/job/1" not in section


def red_then_green(board: Board) -> TrackedTicket:
    board.track("1")
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))
    red = board.dashboard()
    assert [failure["job_id"] for failure in red["failures"]] == ["1"]
    assert [
        (card["status"], card["head_short"])
        for card in ci_lane({"ci_runs": red, "tickets": []})["cards"].values()
    ] == [("failed", HEAD[:7])]
    green = pr("1", NEW_HEAD, check("pytest", "completed", "success", run="901", job="2"))
    board.now[0] += 60
    board.cycle(green)
    assert_no_stale_ci(board)
    return green


def test_a_merged_pr_never_shows_the_failure_of_a_head_it_replaced(tmp_path: Path) -> None:
    board = Board(tmp_path)
    green = red_then_green(board)
    with board.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, '1', 'merged')
            ON CONFLICT (repo, ticket_id) DO UPDATE SET workflow_state = 'merged'
            """,
            (REPO.lower(),),
        )

    board.now[0] += 60
    board.cycle(green)

    assert_no_stale_ci(board)


def test_an_open_pr_never_shows_the_failure_of_a_head_it_replaced(tmp_path: Path) -> None:
    board = Board(tmp_path)
    green = red_then_green(board)

    board.now[0] += 60
    board.cycle(green)

    assert_no_stale_ci(board)


class FreshSource(FakeSource):
    def __init__(self, fresh: TrackedTicket, *tickets: TrackedTicket) -> None:
        super().__init__(*tickets)
        self.fresh = fresh

    def fresh_ticket(self, ref: TicketRef) -> TrackedTicket | None:
        return self.fresh


@pytest.mark.parametrize(
    ("observed", "state", "rows"),
    [
        ("new head", "merge-queue", [(NEW_HEAD, "success")]),
        ("merged", "merged", []),
        ("closed", "abandoned", []),
    ],
)
def test_a_head_or_end_seen_late_in_the_cycle_replaces_the_old_heads_failure(
    tmp_path: Path, observed: str, state: str, rows: list[tuple[str, str]]
) -> None:
    board = Board(tmp_path)
    board.track("1")
    red = pr("1", HEAD, check("pytest", "completed", "failure"))
    red = replace(red, factory=replace(red.factory, finish_line="merge"))
    green = replace(
        pr("1", NEW_HEAD, check("pytest", "completed", "success", run="901", job="2")),
        factory=red.factory,
        merged=observed == "merged",
        closed=observed == "closed",
    )
    with board.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO ticket_state
                (repo, ticket_id, workflow_state, approved_head, approved_at, approve_comment_id)
            VALUES (?, '1', 'merge-queue', ?, 0, 'approval')
            """,
            (REPO.lower(), HEAD),
        )

    board.dispatcher.poll_once(FreshSource(green, red))

    snapshot = collect_snapshot(tmp_path / "d.db", tmp_path / "poll.log", now=board.now[0])
    assert [ticket["state"] for ticket in snapshot["tickets"]] == [state]
    assert snapshot["ci_runs"]["failures"] == []
    assert ci_lane(snapshot)["cards"] == {}
    assert [(row["head"], row["conclusion"]) for row in board.rows()] == rows


class UntrackedFreshSource(FakeSource):
    def __init__(self, fresh: TrackedTicket | None) -> None:
        super().__init__()
        self.fresh = fresh
        self.fresh_reads: list[str] = []

    def fresh_ticket(self, ref: TicketRef) -> TrackedTicket | None:
        self.fresh_reads.append(ref.ticket_id)
        return self.fresh


@pytest.mark.parametrize("fresh_read", [True, False])
def test_a_ticket_only_a_fresh_read_saw_this_cycle_drops_its_old_heads_failure(
    tmp_path: Path, fresh_read: bool
) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))
    board.queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id="1",
            action="plan",
            recipient="claude",
            source_comment_id="go-1",
            timeout_seconds=600,
            head=HEAD,
        ),
        dedupe_key="plan-1",
    )
    plan = board.queue.claim("claude")
    assert plan is not None
    board.queue.finish(plan.id, owner="claude", handoff_comment_id=None)
    green = pr("1", NEW_HEAD, check("pytest", "completed", "success", run="901", job="2"))
    source = UntrackedFreshSource(green if fresh_read else None)

    board.now[0] += 60
    board.dispatcher.poll_once(source)

    assert source.fresh_reads == ["1"]
    if fresh_read:
        assert_no_stale_ci(board)
        assert [(row["head"], row["conclusion"]) for row in board.rows()] == [
            (NEW_HEAD, "success")
        ]
    else:
        assert [(row["head"], row["conclusion"]) for row in board.rows()] == [(HEAD, "failure")]
        assert [failure["job_id"] for failure in board.dashboard()["failures"]] == ["1"]


@pytest.mark.parametrize(
    "end", [{"merged": True}, {"closed": True, "pr_commits": 0}], ids=["merged", "closed-empty"]
)
def test_an_ended_ticket_only_a_fresh_read_saw_leaves_no_failure(
    tmp_path: Path, end: dict[str, object]
) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))
    with board.queue.connect() as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, '1', 'planning')",
            (REPO.lower(),),
        )
    board.queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id="1",
            action="plan",
            recipient="claude",
            source_comment_id="go-1",
            timeout_seconds=600,
            head=HEAD,
        ),
        dedupe_key="plan-1",
    )
    plan = board.queue.claim("claude")
    assert plan is not None
    board.queue.finish(plan.id, owner="claude", handoff_comment_id=None)
    board.now[0] += DAY + 60
    ended = replace(
        pr(
            "1",
            NEW_HEAD,
            check(
                "optional",
                "completed",
                "failure",
                run="901",
                job="2",
                completed=board.now[0] - 5,
            ),
        ),
        **end,
    )
    source = UntrackedFreshSource(ended)

    board.dispatcher.poll_once(source)

    assert source.fresh_reads == ["1"]
    assert board.rows() == []
    assert_no_stale_ci(board)


def test_a_rerun_at_the_same_head_replaces_the_row_and_its_lookups(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.github.jobs["900"] = (
        RunJob(
            "1",
            "pytest",
            "completed",
            created_at=30.0,
            runner_name="pc-wsl-bots-2",
            runner_kind="self-hosted",
        ),
    )
    board.github.logs["1"] = "FAILED tests/test_a.py::test_b"
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))
    assert board.row("1", "pytest")["runner_name"] == "pc-wsl-bots-2"

    board.cycle(pr("1", HEAD, check("pytest", "queued", job="2")))

    row = board.row("1", "pytest")
    assert (row["job_id"], row["status"], row["conclusion"]) == ("2", "queued", None)
    assert (row["runner_name"], row["runner_kind"], row["created_at"], row["failing_tests"]) == (
        None,
        None,
        None,
        None,
    )

    board.github.jobs["900"] = (hosted("2"),)
    board.cycle(pr("1", HEAD, check("pytest", "in_progress", job="2", started=70.0)))

    row = board.row("1", "pytest")
    assert (row["job_id"], row["status"], row["conclusion"], row["started_at"]) == (
        "2",
        "in_progress",
        None,
        70.0,
    )
    assert (row["runner_name"], row["failing_tests"]) == ("GitHub Actions 2", None)


def test_a_seen_job_keeps_a_history_row_with_its_queue_and_run_times(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.github.jobs["900"] = (hosted("1"),)

    board.cycle(pr("1", HEAD, check("pytest", "completed", "success", job="1")))

    assert board.history() == [
        {
            "repo": "owner/repo",
            "job_id": "1",
            "ticket_id": "1",
            "head": HEAD,
            "run_id": "900",
            "queued_at": 40.0,
            "started_at": 50.0,
            "completed_at": 60.0,
            "conclusion": "success",
            "seen_at": 1000.0,
        }
    ]


def test_a_job_whose_run_was_never_read_has_no_queue_time(tmp_path: Path) -> None:
    board = Board(tmp_path)
    ids = [str(n) for n in range(1, 5)]
    board.track(*ids)
    for n in ids:
        board.github.jobs[f"90{n}"] = (hosted(f"1{n}"),)

    board.cycle(
        *[
            pr(n, HEAD, check("pytest", "completed", run=f"90{n}", job=f"1{n}", started=50 + int(n)))
            for n in ids
        ]
    )

    assert board.github.job_reads == ["904", "903", "902"]
    assert {row["run_id"]: row["queued_at"] for row in board.history()} == {
        "901": None,
        "902": 40.0,
        "903": 40.0,
        "904": 40.0,
    }


def test_a_job_seen_before_history_existed_keeps_the_queue_time_already_read(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.github.jobs["900"] = (hosted("1"),)
    board.cycle(pr("1", HEAD, check("pytest", "in_progress", job="1")))
    with board.queue.connect() as connection:
        connection.execute("DELETE FROM ci_job_history")
    board.github.job_reads.clear()

    board.now[0] += 60
    board.cycle(pr("1", HEAD, check("pytest", "completed", "success", job="1", completed=1050.0)))

    assert board.github.job_reads == []
    (row,) = board.history()
    assert (row["queued_at"], row["completed_at"]) == (40.0, 1050.0)


def test_a_rerun_never_takes_the_queue_time_of_the_attempt_it_replaced(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.github.jobs["900"] = (hosted("1"),)
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))

    board.now[0] += 60
    board.cycle(pr("1", HEAD, check("pytest", "queued", job="2")))

    assert {row["job_id"]: row["queued_at"] for row in board.history()} == {"1": 40.0, "2": None}


def test_a_rerun_at_the_same_head_adds_a_history_row_and_keeps_the_first_attempt(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))
    first = board.history()

    board.now[0] += 60
    board.cycle(pr("1", HEAD, check("pytest", "queued", job="2")))
    board.now[0] += 60
    board.cycle(
        pr("1", HEAD, check("pytest", "completed", "success", job="2", started=70.0, completed=80.0))
    )

    assert board.history()[0] == first[0]
    assert [
        (row["job_id"], row["head"], row["started_at"], row["completed_at"], row["conclusion"])
        for row in board.history()
    ] == [
        ("1", HEAD, 50.0, 60.0, "failure"),
        ("2", HEAD, 70.0, 80.0, "success"),
    ]


def test_history_outlives_a_new_head_a_merge_and_the_day_long_board(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))
    board.now[0] += 60
    green = pr("1", NEW_HEAD, check("pytest", "completed", "success", run="901", job="2"))
    board.cycle(green)
    with board.queue.connect() as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, '1', 'merged')",
            (REPO.lower(),),
        )
    board.now[0] += 60
    board.cycle(green)
    board.now[0] += DAY + 1
    board.cycle()

    assert board.rows() == []
    assert [(row["job_id"], row["head"], row["conclusion"]) for row in board.history()] == [
        ("1", HEAD, "failure"),
        ("2", NEW_HEAD, "success"),
    ]


def test_a_history_row_is_dropped_once_it_is_more_than_29_days_old(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1", "2")
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))
    board.now[0] += 60
    board.cycle(pr("2", HEAD, check("pytest", "completed", "success", run="901", job="2")))

    board.now[0] = 1000.0 + 29 * DAY
    board.cycle()
    assert [row["job_id"] for row in board.history()] == ["1", "2"]

    board.now[0] += 1
    board.cycle()
    assert [row["job_id"] for row in board.history()] == ["2"]


def test_two_workflows_sharing_a_check_name_keep_both_jobs(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    shared = pr(
        "1",
        HEAD,
        check("build", "completed", "failure", run="901", job="1", started=10.0),
        check("build", "in_progress", run="902", job="2", started=20.0),
    )

    board.cycle(shared)
    board.cycle(shared)

    assert [(row["run_id"], row["status"], row["conclusion"]) for row in board.rows()] == [
        ("901", "completed", "failure"),
        ("902", "in_progress", None),
    ]
    dashboard = board.dashboard()
    (run,) = dashboard["runs"]
    assert run["status"] == "in_progress"
    assert sorted((job["run_id"], job["status"]) for job in run["jobs"]) == [
        ("901", "completed"),
        ("902", "in_progress"),
    ]
    assert [(failure["run_id"], failure["name"]) for failure in dashboard["failures"]] == [
        ("901", "build")
    ]
    section = _popup(dashboard, "1")
    assert "no CI queued or running" not in section
    assert "actions/runs/901/job/1" in section and "actions/runs/902/job/2" in section


def test_a_finished_ticket_keeps_no_rows(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1", "2", "3")
    board.cycle(
        pr("1", HEAD, check("pytest", "completed", "failure", run="901", job="1")),
        pr("2", HEAD, check("pytest", "completed", "success", run="902", job="2")),
        pr("3", HEAD, check("pytest", "in_progress", run="903", job="3")),
    )
    with board.queue.connect() as connection:
        connection.executemany(
            """
            INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, ?)
            ON CONFLICT (repo, ticket_id) DO UPDATE SET workflow_state = excluded.workflow_state
            """,
            [(REPO.lower(), "1", "merged"), (REPO.lower(), "2", "abandoned")],
        )

    board.cycle()

    assert [row["ticket_id"] for row in board.rows()] == ["3"]
    assert board.dashboard()["failures"] == []


def test_an_adapter_error_spends_its_read_and_the_cycle_goes_on(tmp_path: Path) -> None:
    board = Board(tmp_path)
    ids = ["1", "2", "3", "4"]
    board.track(*ids)
    tickets = [
        pr(n, HEAD, check("pytest", "in_progress", run=f"90{n}", job=n, started=float(n)))
        for n in ids
    ]
    for n in ids:
        board.github.jobs[f"90{n}"] = (hosted(n),)
    board.github.jobs["904"] = RuntimeError("HTTP 502")

    board.cycle(*tickets)

    assert board.github.job_reads == ["904", "903", "902"]
    assert any("904" in line and "RuntimeError" in line for line in board.lines)
    assert board.row("4", "pytest")["runner_kind"] is None
    assert board.row("3", "pytest")["runner_kind"] == "github-hosted"


def test_a_broken_board_never_fails_the_poll_cycle(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    with board.queue.connect() as connection:
        connection.execute("DROP TABLE ci_jobs")

    board.cycle(pr("1", HEAD, check("pytest", "in_progress")))

    with board.queue.connect() as connection:
        errors = connection.execute("SELECT repo, error FROM poll_errors").fetchall()
    assert [tuple(row) for row in errors] == [("ci-board", "OperationalError")]


class RecordingGh:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        endpoint = _endpoint(argv)
        runs = re.search(r"/actions/runs/([0-9]+)/jobs", endpoint)
        if runs:
            job = {
                "id": int(runs.group(1)) - 890,
                "name": "pytest",
                "status": "in_progress",
                "conclusion": None,
                "created_at": "2026-11-10T19:49:30Z",
                "started_at": "2026-11-10T19:50:00Z",
                "runner_name": "GitHub Actions 7",
                "runner_group_name": "GitHub Actions",
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps({"total_count": 1, "jobs": [job]}), "")
        if re.search(r"/actions/jobs/[0-9]+/logs$", endpoint):
            if "--allow-escape-sequences" not in argv:
                return subprocess.CompletedProcess(
                    argv, 1, "", "the response contains terminal escape sequences"
                )
            return subprocess.CompletedProcess(
                argv, 0, "\x1b[31mFAILED\x1b[0m tests/test_x.py::test_y - boom\n", ""
            )
        return subprocess.CompletedProcess(argv, 1, "", "unexpected gh call")


def _endpoint(argv: Sequence[str]) -> str:
    return next(arg for arg in argv if arg.startswith("repos/"))


def test_the_board_spends_at_most_four_single_gh_api_requests_a_cycle(tmp_path: Path) -> None:
    board = Board(tmp_path)
    gh = RecordingGh()
    actions = GitHubReviewActions(gh)
    board.dispatcher.ci_runs = actions.run_jobs
    board.dispatcher.ci_job_log = actions.job_log
    board.track("1", "2", "3", "4")

    board.cycle(
        pr("1", HEAD, check("pytest", "in_progress", run="901", job="11")),
        pr("2", HEAD, check("pytest", "in_progress", run="902", job="12")),
        pr("3", HEAD, check("pytest", "in_progress", run="903", job="13")),
        pr("4", HEAD, check("pytest", "completed", "failure", run="904", job="14")),
    )

    assert len(gh.calls) <= 4
    for argv in gh.calls:
        rest = argv[argv.index("gh") + 1 :]
        assert rest[0] == "api" and "--paginate" not in rest, argv
        assert "view" not in rest, argv
    assert sorted(map(_endpoint, gh.calls)) == [
        "repos/owner/repo/actions/jobs/14/logs",
        "repos/owner/repo/actions/runs/901/jobs?per_page=100",
        "repos/owner/repo/actions/runs/902/jobs?per_page=100",
        "repos/owner/repo/actions/runs/903/jobs?per_page=100",
    ]
    assert json.loads(str(board.row("4", "pytest")["failing_tests"])) == ["tests/test_x.py::test_y"]


def test_a_rerun_shows_the_failing_tests_of_its_own_attempt(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    fix_job_with_log(board, "FAILED tests/test_old.py::test_old")
    board.github.logs["1"] = "FAILED tests/test_old.py::test_old"
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))
    board.cycle(pr("1", HEAD, check("pytest", "queued", job="2")))
    board.github.logs["2"] = "FAILED tests/test_new.py::test_new"
    board.github.spent()

    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="2", completed=70.0)))

    assert board.github.log_reads == ["2"]
    assert [failure["tests"] for failure in board.dashboard()["failures"]] == [
        ["tests/test_new.py::test_new"]
    ]


def test_a_log_read_lands_only_on_the_attempt_it_read(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    read = board.github.job_log

    def rerun_while_reading(repo: str, job_id: str) -> str:
        board.dispatcher.ci_job_log = read
        board.cycle(pr("1", HEAD, check("pytest", "queued", job="2")))
        return "FAILED tests/test_old.py::test_old"

    board.dispatcher.ci_job_log = rerun_while_reading
    board.cycle(pr("1", HEAD, check("pytest", "completed", "failure", job="1")))

    row = board.row("1", "pytest")
    assert (row["job_id"], row["failing_tests"]) == ("2", None)


def test_a_failure_leaves_the_dashboard_a_day_after_it_completed_though_still_polled(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.github.jobs["900"] = (
        RunJob("1", "pytest", "completed", created_at=40.0, runner_kind="none"),
    )
    board.github.logs["1"] = "FAILED tests/test_a.py::test_b"
    failed = pr("1", HEAD, check("pytest", "completed", "failure", job="1", completed=None))
    board.cycle(failed)
    assert [failure["age_seconds"] for failure in board.dashboard()["failures"]] == [0]
    board.github.spent()

    board.now[0] += 23 * 60 * 60
    board.cycle(failed)
    assert [failure["age_seconds"] for failure in board.dashboard()["failures"]] == [23 * 60 * 60]

    board.now[0] += 2 * DAY + 60 * 60
    board.cycle(failed)
    dashboard = board.dashboard()
    assert dashboard["failures"] == []
    section = _popup(dashboard, "1")
    assert "no CI failures in the last 24 h" in section and "actions/runs/900/job/1" not in section
    assert board.github.spent() == 0


POOL_REPO = REPO.lower()
LINUX = ("self-hosted", "Linux", "X64")
POOL = (
    PoolRunner("pc-wsl-bots-2", "Linux", "online", True, LINUX),
    PoolRunner("pc-wsl-bots-1", "Linux", "online", False, LINUX),
    PoolRunner("maxs-macbook-pro", "macOS", "online", False, ("self-hosted", "factory-mac")),
    PoolRunner("box-1", "Linux", "offline", False, LINUX),
)


def project(repo: str = REPO, ci_runner: str | None = "self-hosted") -> FactoryRead:
    return FactoryRead(repo, replace(factory(), ci_runner=ci_runner), None)


def names(board: Board) -> list[str]:
    return [runner["name"] for runner in board.pool()["runners"]]


def test_a_ci_runner_project_shows_one_slot_per_runner_in_its_pool(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = POOL

    board.pool_cycle(project())

    assert board.pool() == {
        "state": "live",
        "age_seconds": 0,
        "reads": [{"repo": POOL_REPO, "read_at": 1000.0, "age_seconds": 0, "ok": True, "error": None}],
        "runners": [
            {"repo": POOL_REPO, "name": "box-1", "os": "Linux", "status": "offline",
             "busy": False, "labels": list(LINUX)},
            {"repo": POOL_REPO, "name": "maxs-macbook-pro", "os": "macOS", "status": "online",
             "busy": False, "labels": ["self-hosted", "factory-mac"]},
            {"repo": POOL_REPO, "name": "pc-wsl-bots-1", "os": "Linux", "status": "online",
             "busy": False, "labels": list(LINUX)},
            {"repo": POOL_REPO, "name": "pc-wsl-bots-2", "os": "Linux", "status": "online",
             "busy": True, "labels": list(LINUX)},
        ],
    }


def test_a_project_without_ci_runner_never_reads_the_pool(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = POOL

    board.pool_cycle(project(ci_runner=None), FactoryRead("Owner/Broken", None, "unreadable"))

    assert board.github.pool_reads == []
    assert board.pool() == {"state": "unread", "age_seconds": None, "reads": [], "runners": []}


def test_a_failed_read_keeps_the_last_pool_until_a_good_read_replaces_it(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = POOL
    board.pool_cycle(project())

    board.github.pool[POOL_REPO] = RuntimeError("HTTP 502")
    board.now[0] += 60
    board.pool_cycle(project())

    assert len(names(board)) == 4
    assert board.pool()["age_seconds"] == 60
    assert f"ci board: {POOL_REPO} runners unavailable: RuntimeError" in board.lines

    board.github.pool[POOL_REPO] = POOL[:2]
    board.pool_cycle(project())

    assert names(board) == ["pc-wsl-bots-1", "pc-wsl-bots-2"]
    assert board.pool()["age_seconds"] == 0


def test_a_failed_read_carries_its_error_and_time_until_a_good_read_clears_it(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = RuntimeError("HTTP 502")
    board.pool_cycle(project())

    board.now[0] += 30
    assert board.pool() == {
        "state": "unread",
        "age_seconds": None,
        "reads": [{"repo": POOL_REPO, "read_at": 1000.0, "age_seconds": 30, "ok": False,
                   "error": "RuntimeError: HTTP 502"}],
        "runners": [],
    }

    board.github.pool[POOL_REPO] = POOL
    board.pool_cycle(project())

    assert board.pool()["reads"] == [
        {"repo": POOL_REPO, "read_at": 1030.0, "age_seconds": 0, "ok": True, "error": None}
    ]


def test_a_read_error_is_redacted_and_capped(tmp_path: Path) -> None:
    token = "ghp_" + "Q7x" * 8
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = RuntimeError(
        f"gh api https://api.github.com/repos/owner/repo/actions/runners with {token} " + "x" * 600
    )
    board.pool_cycle(project())

    (read,) = board.pool()["reads"]
    assert token not in read["error"] and "api.github.com" not in read["error"]
    assert read["error"].startswith("RuntimeError: gh api [redacted-url] with [redacted-token] x")
    with board.queue.connect() as connection:
        (stored,) = connection.execute("SELECT error FROM ci_pool_reads").fetchone()
    assert len(stored) == 500


def test_a_pool_goes_stale_after_five_minutes_and_drops_after_a_day(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = POOL
    board.pool_cycle(project())

    board.now[0] += 301
    assert board.pool()["state"] == "stale"

    board.pool_cycle(project(ci_runner=None))
    assert len(names(board)) == 4

    board.now[0] += DAY
    board.pool_cycle(project(ci_runner=None))
    assert board.pool() == {"state": "unread", "age_seconds": None, "reads": [], "runners": []}


def test_a_broken_pool_never_fails_the_poll_cycle(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = POOL
    with board.queue.connect() as connection:
        connection.execute("DROP TABLE ci_runners")

    board.pool_cycle(project())

    with board.queue.connect() as connection:
        errors = connection.execute("SELECT repo, error FROM poll_errors").fetchall()
    assert [tuple(row) for row in errors] == [("ci-pool", "OperationalError")]


def _forbidden_403(api_message: str | None = "Must have admin rights to Repository.") -> GitHubAdapterError:
    return GitHubAdapterError(
        "gh exited 1: HTTP 403",
        http_status=403,
        api_message=api_message,
        rate_limited=False,
    )


def _backoff_rows(board: Board) -> list[dict[str, object]]:
    with board.queue.connect() as connection:
        return [
            dict(row)
            for row in connection.execute("SELECT repo, retry_at, failures FROM ci_pool_backoff ORDER BY repo")
        ]


def test_permission_403_logs_once_records_clear_error_and_backs_off_with_cap(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = _forbidden_403()

    board.pool_cycle(project())
    assert board.github.pool_reads == [POOL_REPO]
    assert board.lines == [
        f"ci board: {POOL_REPO} runners unreadable (HTTP 403, missing administration:read); backing off 15m"
    ]
    assert board.pool()["reads"] == [
        {
            "repo": POOL_REPO,
            "read_at": 1000.0,
            "age_seconds": 0,
            "ok": False,
            "error": (
                "HTTP 403: missing administration:read permission for actions/runners "
                "(Must have admin rights to Repository.)"
            ),
        }
    ]
    assert _backoff_rows(board) == [{"repo": POOL_REPO, "retry_at": 1900.0, "failures": 1}]

    board.now[0] = 1899.0
    board.pool_cycle(project())
    assert len(board.github.pool_reads) == 1
    assert len(board.lines) == 1
    assert board.pool()["reads"][0]["read_at"] == 1000.0

    board.now[0] = 1900.0
    board.pool_cycle(project())
    assert len(board.github.pool_reads) == 2
    assert len(board.lines) == 1
    assert board.pool()["reads"][0]["read_at"] == 1900.0
    assert _backoff_rows(board) == [{"repo": POOL_REPO, "retry_at": 3700.0, "failures": 2}]

    board.now[0] = 3699.0
    board.pool_cycle(project())
    assert len(board.github.pool_reads) == 2

    board.now[0] = 3700.0
    board.pool_cycle(project())
    assert len(board.github.pool_reads) == 3
    assert len(board.lines) == 1
    assert board.pool()["reads"][0]["read_at"] == 3700.0
    assert _backoff_rows(board) == [{"repo": POOL_REPO, "retry_at": 7300.0, "failures": 3}]

    board.now[0] = 7299.0
    board.pool_cycle(project())
    assert len(board.github.pool_reads) == 3

    board.now[0] = 7300.0
    board.pool_cycle(project())
    assert len(board.github.pool_reads) == 4
    assert len(board.lines) == 1
    assert board.pool()["reads"][0]["read_at"] == 7300.0
    assert _backoff_rows(board) == [{"repo": POOL_REPO, "retry_at": 10900.0, "failures": 4}]


def test_permission_403_backoff_persists_across_dispatcher_restart(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = _forbidden_403()
    board.pool_cycle(project())
    assert len(board.lines) == 1

    restarted_lines: list[str] = []
    restarted_github = GitHub()
    restarted_github.pool[POOL_REPO] = _forbidden_403()
    restarted = Dispatcher(
        tmp_path / "d.db",
        board.queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
        log=restarted_lines.append,
        ci_runs=restarted_github.run_jobs,
        ci_job_log=restarted_github.job_log,
        ci_pool=restarted_github.runners,
    )

    board.now[0] = 1500.0
    restarted.poll_once(ProjectSource([project()]))
    assert restarted_github.pool_reads == []
    assert restarted_lines == []

    board.now[0] = 1900.0
    restarted.poll_once(ProjectSource([project()]))
    assert restarted_github.pool_reads == [POOL_REPO]
    assert restarted_lines == []
    assert _backoff_rows(board) == [{"repo": POOL_REPO, "retry_at": 3700.0, "failures": 2}]


def test_transient_error_on_reprobe_preserves_backoff_retries_immediately_and_avoids_duplicate_403_log(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = _forbidden_403()
    board.pool_cycle(project())
    assert len(board.lines) == 1

    board.now[0] = 1900.0
    board.github.pool[POOL_REPO] = RuntimeError("HTTP 502")
    board.pool_cycle(project())
    assert board.github.pool_reads == [POOL_REPO, POOL_REPO]
    assert board.lines[-1] == f"ci board: {POOL_REPO} runners unavailable: RuntimeError"
    assert _backoff_rows(board) == [{"repo": POOL_REPO, "retry_at": 1900.0, "failures": 1}]

    board.now[0] = 1901.0
    board.github.pool[POOL_REPO] = _forbidden_403()
    board.pool_cycle(project())
    assert len(board.github.pool_reads) == 3
    assert sum("missing administration:read" in line for line in board.lines) == 1
    assert _backoff_rows(board) == [{"repo": POOL_REPO, "retry_at": 3701.0, "failures": 2}]


def test_pool_recovery_after_403_clears_backoff_populates_runners_and_clears_machine_fault(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = _forbidden_403(api_message=None)
    board.pool_cycle(project())
    assert board.pool()["reads"][0]["error"] == (
        "HTTP 403: missing administration:read permission for actions/runners"
    )
    failing_snapshot = collect_snapshot(tmp_path / "d.db", tmp_path / "poll.log", now=board.now[0])
    assert [fault.kind for fault in needs_model(failing_snapshot).faults] == ["ci-pool"]

    board.now[0] = 1900.0
    board.github.pool[POOL_REPO] = POOL
    board.pool_cycle(project())

    assert _backoff_rows(board) == []
    pool = board.pool()
    assert pool["state"] == "live"
    assert pool["reads"] == [
        {"repo": POOL_REPO, "read_at": 1900.0, "age_seconds": 0, "ok": True, "error": None}
    ]
    assert len(pool["runners"]) == len(POOL)
    recovered_snapshot = collect_snapshot(tmp_path / "d.db", tmp_path / "poll.log", now=board.now[0])
    assert [fault.kind for fault in needs_model(recovered_snapshot).faults] == []


@pytest.mark.parametrize(
    ("exc", "expected_name"),
    [
        (
            GitHubAdapterError(
                "gh exited 1: API rate limit exceeded (HTTP 403)",
                http_status=403,
                api_message="API rate limit exceeded",
                rate_limited=True,
            ),
            "GitHubAdapterError",
        ),
        (
            GitHubAdapterError(
                "gh exited 1: HTTP 502",
                http_status=502,
                rate_limited=False,
            ),
            "GitHubAdapterError",
        ),
        (TimeoutError("timed out"), "TimeoutError"),
        (QuotaDeferred("GitHub rate-limit backoff is active"), "QuotaDeferred"),
    ],
    ids=["rate-limit-403", "http-502", "timeout", "quota-deferred"],
)
def test_rate_limit_403_and_transient_errors_never_enter_backoff(
    tmp_path: Path, exc: Exception, expected_name: str
) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = exc

    board.pool_cycle(project())
    board.now[0] += 30.0
    board.pool_cycle(project())

    assert board.github.pool_reads == [POOL_REPO, POOL_REPO]
    assert _backoff_rows(board) == []
    assert board.lines == [
        f"ci board: {POOL_REPO} runners unavailable: {expected_name}",
        f"ci board: {POOL_REPO} runners unavailable: {expected_name}",
    ]


def test_orphan_backoff_row_is_pruned_when_pool_read_ages_out(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.github.pool[POOL_REPO] = _forbidden_403()
    board.pool_cycle(project())
    assert len(_backoff_rows(board)) == 1

    board.now[0] += DAY + 1
    board.pool_cycle(project(ci_runner=None))

    assert board.pool()["reads"] == []
    assert _backoff_rows(board) == []


def test_forbidden_backoff_seconds_is_bounded_for_large_failure_counts() -> None:
    assert _forbidden_backoff_seconds(1024) == 3600.0
    assert _forbidden_backoff_seconds(1025) == 3600.0
    assert _forbidden_backoff_seconds(10_000) == 3600.0
    assert _forbidden_backoff_seconds(1) == 900.0
    assert _forbidden_backoff_seconds(0) == 900.0


def test_sustained_403_backoff_stays_bounded_and_isolates_healthy_repos(tmp_path: Path) -> None:
    denied = "aaa/denied"
    healthy = "zzz/healthy"
    board = Board(tmp_path)
    board.github.pool[denied] = _forbidden_403()
    board.github.pool[healthy] = POOL

    board.pool_cycle(project(denied), project(healthy))
    assert board.github.pool_reads == [denied, healthy]
    assert _backoff_rows(board) == [{"repo": denied, "retry_at": 1900.0, "failures": 1}]
    assert sum("missing administration:read" in line for line in board.lines) == 1

    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE ci_pool_backoff SET retry_at = 2000.0, failures = 1024 WHERE repo = ?",
            (denied,),
        )

    board.github.pool_reads.clear()
    board.now[0] = 2000.0
    board.pool_cycle(project(denied), project(healthy))

    with board.queue.connect() as connection:
        errors = connection.execute("SELECT repo, error FROM poll_errors").fetchall()
    assert errors == []
    assert board.github.pool_reads == [denied, healthy]
    assert _backoff_rows(board) == [{"repo": denied, "retry_at": 5600.0, "failures": 1025}]
    pool = board.pool()
    assert pool["state"] == "live" and pool["age_seconds"] == 0
    assert [runner["repo"] for runner in pool["runners"]] == [healthy] * len(POOL)

    board.github.pool_reads.clear()
    board.now[0] = 2030.0
    board.pool_cycle(project(denied), project(healthy))
    assert board.github.pool_reads == [healthy]
    pool = board.pool()
    assert pool["state"] == "live" and pool["age_seconds"] == 0
    assert [runner["repo"] for runner in pool["runners"]] == [healthy] * len(POOL)

    board.github.pool_reads.clear()
    board.now[0] = 5600.0
    board.pool_cycle(project(denied), project(healthy))
    with board.queue.connect() as connection:
        errors = connection.execute("SELECT repo, error FROM poll_errors").fetchall()
    assert errors == []
    assert board.github.pool_reads == [denied, healthy]
    assert _backoff_rows(board) == [{"repo": denied, "retry_at": 9200.0, "failures": 1026}]
    pool = board.pool()
    assert pool["state"] == "live" and pool["age_seconds"] == 0
    assert [runner["repo"] for runner in pool["runners"]] == [healthy] * len(POOL)
    assert sum("missing administration:read" in line for line in board.lines) == 1
