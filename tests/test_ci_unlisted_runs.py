"""A green check merges a PR only once the PR's own workflow runs have told their result."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot
from lib.dashboard_pages.tickets import merge_rows
from lib.dispatch.constants import CI_STALE_REASON, CI_STALE_SECONDS
from lib.dispatch.types import CheckRow, CIResult, required_ci_proven
from lib.dispatcher import TicketRef
from lib.github_actions import GhResult
from lib.poll_source import LivePollSource
from tests.merge_queue_support import Board
from tests.test_ci_workflow_dispatch import check_run, wf_run
from tests.test_live_poll import FACTORY, FakeGh, config

HEAD = "a" * 40
REPO = "acme/widgets"
FORK = "someone/widgets"
CI = ".github/workflows/ci.yml"
LINT = ".github/workflows/lint.yml"
REQUIRED = 'ci:\n  required_checks: ["test (*)"]\n'
AT = "2026-11-11T12:00:00Z"
FORBIDDEN = GhResult(1, "", "gh: Resource not accessible by personal access token (HTTP 403)")
BAD_GATEWAY = GhResult(1, "", "gh: Bad Gateway (HTTP 502)")
LIMITED = GhResult(1, "", "gh: API rate limit exceeded for user (HTTP 403)")
MALFORMED = GhResult(0, '{"total_count": 1, "workflow_runs": [{"event": "push"}]}', "")
SHORT = GhResult(0, '{"total_count": 2, "workflow_runs": []}', "")


def run(
    status: str,
    conclusion: str | None = None,
    *,
    run_id: int = 1,
    event: str = "pull_request",
    path: str = CI,
    number: int | None = None,
    branch: str = "topic",
    repo: str = REPO,
) -> dict:
    return {
        **wf_run(run_id, event, path, run_number=number),
        "status": status,
        "conclusion": conclusion,
        "head_sha": HEAD,
        "head_branch": branch,
        "head_repository": {"full_name": repo},
    }


def ok(run_id: int, **kwargs) -> dict:
    return run("completed", "success", run_id=run_id, **kwargs)


def check(name: str, conclusion: str | None = "success", run_id: int = 1, *, job: int = 1) -> dict:
    return check_run(run_id * 100 + job, name, conclusion, AT, run_id)


def lint(run_id: int = 9) -> dict:
    return check("lint", run_id=run_id)


def shard(number: int, conclusion: str | None = "success", run_id: int = 1) -> dict:
    return check(f"test ({number})", conclusion, run_id, job=number)


def app_check(name: str = "vendor", conclusion: str | None = "success") -> dict:
    return {
        **check_run(77, name, conclusion, AT, 0),
        "app": {"slug": "vendor-ci", "id": 5},
        "check_suite": {"id": 5555},
        "details_url": "https://ci.example.com/7",
    }


LINT_RUN = ok(9, path=LINT)


class RunsGh(FakeGh):
    def __init__(
        self, extra: str, checks: list[dict], runs: list[dict] | GhResult, *,
        statuses: tuple[str, ...] = (), ship: str = "handoff\nfinish_line: merge", repo: str = REPO,
    ) -> None:
        super().__init__(FACTORY.format(tickets="github", ship=ship).replace("skills: []\n", f"skills: []\n{extra}"))
        self.checks = checks
        self.runs = runs
        self.statuses = [{"context": name, "state": "success"} for name in statuses]
        self.pull = {"head": {"ref": "topic", "repo": {"full_name": repo}}}

    def reads(self) -> int:
        return sum("/actions/runs?head_sha=" in part for call in self.calls for part in call)

    def __call__(self, argv, timeout):
        endpoint = next((part for part in argv if part.startswith("repos/")), "")
        value: dict
        if endpoint.endswith("/check-runs?per_page=100"):
            value = {"total_count": len(self.checks), "check_runs": self.checks}
        elif endpoint.endswith("/status?per_page=100") and self.statuses:
            value = {"total_count": len(self.statuses), "state": "success", "statuses": self.statuses}
        elif "/actions/runs?head_sha=" in endpoint:
            self.calls.append(list(argv))
            if isinstance(self.runs, GhResult):
                return self.runs
            value = {"total_count": len(self.runs), "workflow_runs": self.runs}
        else:
            return super().__call__(argv, timeout)
        return GhResult(0, json.dumps(value), "")


class LiveCiBoard(Board):
    """The queue's fresh read takes its CI from the real source and adapter."""

    def __init__(self, tmp_path: Path, gh: RunsGh) -> None:
        super().__init__(tmp_path)
        self.source = LivePollSource(config(), gh_runner=gh)

    def snapshot(self, pr, *, fresh: bool = False):
        ticket = super().snapshot(pr, fresh=fresh)
        return replace(ticket, ci=live_ci(self.source)) if fresh else ticket


def live_ci(source: LivePollSource) -> dict[str, CIResult]:
    source.begin_cycle()
    live = source.fresh_ticket(TicketRef(REPO, "12", "github"))
    assert live is not None
    return live.ci


def approved(tmp_path: Path, gh: RunsGh):
    board = LiveCiBoard(tmp_path, gh)
    pr = board.open("42", gh.head)
    board.build_and_approve(pr)
    board.poll()
    return board, pr


WAITS = {
    "tests-running": ("", [lint()], [LINT_RUN, run("in_progress")]),
    "tests-queued": ("", [lint()], [LINT_RUN, run("queued")]),
    "tests-requested": ("", [lint()], [LINT_RUN, run("requested")]),
    "tests-pending": ("", [lint()], [LINT_RUN, run("pending")]),
    "tests-await-an-environment": ("", [lint()], [LINT_RUN, run("waiting")]),
    "a-status-github-adds-later": ("", [lint()], [LINT_RUN, run("brewing")]),
    "completed-without-a-conclusion": ("", [lint()], [LINT_RUN, run("completed")]),
    "tests-never-started": ("", [lint()], [LINT_RUN, run("completed", "startup_failure")]),
    "tests-await-a-person": ("", [lint()], [LINT_RUN, run("completed", "action_required")]),
    "tests-cancelled-before-a-job": ("", [lint()], [LINT_RUN, run("completed", "cancelled")]),
    "an-ending-github-adds-later": ("", [lint()], [LINT_RUN, run("completed", "mystery")]),
    "plan-job-alone": ("", [check("plan")], [run("in_progress")]),
    "required-shard-to-come": (REQUIRED, [shard(1)], [run("in_progress")]),
    "required-shard-lost": (REQUIRED, [shard(1)], [run("completed", "failure")]),
    "rerun-just-asked-for": ("", [shard(1)], [run("queued")]),
    "another-runs-pending-check": (
        REQUIRED, [shard(1), check("e2e", None, 9)], [run("in_progress"), run("in_progress", run_id=9, path=LINT)],
    ),
    "another-runs-failed-check": (
        REQUIRED, [shard(1), check("e2e", "failure", 9)],
        [run("completed", "failure"), run("completed", "failure", run_id=9, path=LINT)],
    ),
    "optional-job-running": (REQUIRED, [shard(1), check("e2e", None, job=9)], [run("in_progress")]),
    "optional-job-failed-shards-to-come": (
        REQUIRED, [shard(1), check("e2e", "failure", job=9)], [run("in_progress")],
    ),
    "newer-run-only-planned": (REQUIRED, [shard(1), check("plan", None, 2)], [ok(1), run("in_progress", run_id=2)]),
    "rerun-only-planned": (REQUIRED, [shard(1), check("plan", None)], [run("in_progress")]),
    "second-workflow-still-building": (
        REQUIRED, [shard(1), check("build", None, 9)], [ok(1), run("in_progress", run_id=9, path=LINT)],
    ),
    "push-run-beside-the-pull-run": ("", [shard(1, run_id=2)], [run("in_progress", event="push"), ok(2)]),
    "push-green-pull-never-started": (
        "", [shard(1, run_id=2)], [run("completed", "startup_failure"), ok(2, event="push")],
    ),
    "same-number-newest-by-id": (
        "", [shard(1)], [ok(1, number=7), run("completed", "startup_failure", run_id=2, number=7)],
    ),
    "a-skipped-run-replaces-nothing": (
        "", [lint()], [LINT_RUN, run("completed", "startup_failure"), run("completed", "skipped", run_id=2)],
    ),
    "only-a-manual-run": ("", [shard(1)], [ok(1, event="workflow_dispatch")]),
    "only-a-scheduled-run": ("", [shard(1)], [ok(1, event="schedule", branch="main")]),
    "only-a-comment-run": ("", [shard(1)], [ok(1, event="issue_comment")]),
    "only-another-branchs-push": ("", [shard(1)], [ok(1, event="push", branch="other")]),
    "only-another-branchs-pull": ("", [shard(1)], [ok(1, branch="other")]),
    "only-a-forks-pull": ("", [shard(1)], [ok(1, repo=FORK)]),
    "required-from-another-branch": (
        REQUIRED, [lint(), shard(1)], [LINT_RUN, ok(1, event="push", branch="other")],
    ),
    "required-from-another-branchs-manual-run": (
        REQUIRED, [lint(), shard(1)], [LINT_RUN, ok(1, event="workflow_dispatch", branch="other")],
    ),
    "required-from-a-merge-group": (
        REQUIRED, [lint(), shard(1)], [LINT_RUN, ok(1, event="merge_group", branch="gh-readonly-queue/main/pr-1")],
    ),
    "required-from-another-branchs-workflow-run": (
        REQUIRED, [lint(), shard(1)], [LINT_RUN, ok(1, event="workflow_run", branch="main")],
    ),
    "list-lags-the-check": ("", [lint(), shard(1)], [LINT_RUN]),
    "empty-list-lags-the-check": ("", [shard(1)], []),
    "forbidden": ("", [lint()], FORBIDDEN),
    "bad-gateway": ("", [lint()], BAD_GATEWAY),
    "rate-limited": ("", [lint()], LIMITED),
    "malformed": ("", [lint()], MALFORMED),
    "short": ("", [lint()], SHORT),
    "forbidden-with-required-checks": (REQUIRED, [shard(1)], FORBIDDEN),
}


@pytest.mark.parametrize(("extra", "checks", "runs"), WAITS.values(), ids=WAITS)
def test_a_green_check_waits_until_the_prs_own_runs_have_told(
    tmp_path: Path, extra: str, checks: list[dict], runs: list[dict] | GhResult
) -> None:
    gh = RunsGh(extra, checks, runs)
    board, pr = approved(tmp_path, gh)
    assert not pr.merged

    gh.checks = [shard(1, run_id=30), shard(2, run_id=30)]
    gh.runs = [ok(30)]
    board.poll()
    assert pr.merged


MERGES = {
    "own-run-passed": ("", [shard(1)], [ok(1)]),
    "push-only-ci-on-the-prs-branch": ("", [shard(1)], [ok(1, event="push")]),
    "skipped-workflow": ("", [lint()], [LINT_RUN, run("completed", "skipped")]),
    "a-manual-run-going": ("", [lint()], [LINT_RUN, run("in_progress", event="workflow_dispatch")]),
    "a-manual-run-failed": (
        "", [lint(), shard(1, "failure")], [LINT_RUN, run("completed", "failure", event="workflow_dispatch")],
    ),
    "a-manual-runs-check-going": (
        "", [lint(), shard(1, None)], [LINT_RUN, run("in_progress", event="workflow_dispatch")],
    ),
    "another-branchs-run-going": ("", [lint()], [LINT_RUN, run("in_progress", branch="other")]),
    "another-branchs-check-going": (
        "", [lint(), shard(1, None)], [LINT_RUN, run("in_progress", event="push", branch="other")],
    ),
    "another-branchs-run-failed": (
        "", [lint(), shard(1, "failure")], [LINT_RUN, run("completed", "failure", event="push", branch="other")],
    ),
    "another-branchs-required-check-failed": (
        REQUIRED, [shard(1), shard(1, "failure", 2)],
        [ok(1), run("completed", "failure", run_id=2, event="push", branch="other")],
    ),
    "superseded-run-cancelled": ("", [shard(1, run_id=2)], [run("completed", "cancelled"), ok(2)]),
    "push-run-cancelled-for-the-pull-run": (
        "", [shard(1, run_id=2)], [run("completed", "cancelled", event="push"), ok(2)],
    ),
    "same-event-run-again": ("", [shard(1, run_id=2)], [run("completed", "startup_failure"), ok(2)]),
    "optional-job-failed": (REQUIRED, [shard(1), check("e2e", "failure", job=9)], [run("completed", "failure")]),
    "required-check-only-dispatched": (
        REQUIRED, [lint(), shard(1)], [LINT_RUN, ok(1, event="workflow_dispatch")],
    ),
    "another-app-and-no-runs": ("", [app_check()], []),
    "another-app-beside-a-manual-run": ("", [app_check()], [ok(1, event="workflow_dispatch")]),
}


@pytest.mark.parametrize(("extra", "checks", "runs"), MERGES.values(), ids=MERGES)
def test_a_green_check_merges_when_no_run_of_the_pr_is_short(
    tmp_path: Path, extra: str, checks: list[dict], runs: list[dict]
) -> None:
    gh = RunsGh(extra, checks, runs)
    assert approved(tmp_path, gh)[1].merged


def test_a_commit_status_in_a_repo_without_runs_merges(tmp_path: Path) -> None:
    assert approved(tmp_path, RunsGh("", [], [], statuses=("vendor",)))[1].merged


def test_a_fork_prs_own_run_merges(tmp_path: Path) -> None:
    assert approved(tmp_path, RunsGh("", [shard(1)], [ok(1, repo=FORK)], repo=FORK))[1].merged


def test_the_wait_names_the_missing_permission(tmp_path: Path) -> None:
    board, pr = approved(tmp_path, RunsGh("", [lint()], FORBIDDEN))
    assert not pr.merged
    assert any("needs the Actions: read permission" in line for line in board.log)
    with board.queue.connect() as connection:
        [(reason,)] = connection.execute("SELECT reason FROM merge_queue_observations").fetchall()
    assert reason == "ci-unread"


def queue_wait(board: Board) -> dict:
    log = board.queue.path.with_suffix(".log")
    log.touch()
    [row] = merge_rows(collect_snapshot(board.queue.path, log, now=board.now[0]))
    return row["merge_queue"]


def alerts(board: Board) -> list[str]:
    with board.queue.connect() as connection:
        return [
            row["detail"]
            for row in connection.execute("SELECT detail FROM needs_attention WHERE reason = ?", (CI_STALE_REASON,))
        ]


STUCK = {
    "never-started": ([lint()], [LINT_RUN, run("completed", "startup_failure")], "ci-stuck", f"{CI} (startup_failure) needs a rerun"),
    "awaits-approval": (
        [lint()], [LINT_RUN, run("completed", "action_required")], "ci-stuck", f"{CI} (action_required) needs approval on GitHub",
    ),
    "awaits-an-environment": ([lint()], [LINT_RUN, run("waiting")], "ci-stuck", f"{CI} (waiting) needs approval on GitHub"),
    "newest-cancelled": (
        [shard(1)], [ok(1), run("completed", "cancelled", run_id=2)], "ci-stuck", f"{CI} (cancelled) needs a rerun",
    ),
    "review-event-only": (
        [shard(1)], [ok(1, event="pull_request_review")], "ci-stuck",
        "test (1) (not from this PR's CI) counts if named in ci.required_checks",
    ),
    "dynamic-only": (
        [check("Analyze")], [ok(1, event="dynamic", branch="refs/pull/12/head")], "ci-stuck",
        "Analyze (not from this PR's CI) counts if named in ci.required_checks",
    ),
    "forbidden": ([lint()], FORBIDDEN, "ci-unread", "needs the Actions: read permission"),
}


@pytest.mark.usefixtures("every_wake_reaches_grok")
@pytest.mark.parametrize(("checks", "runs", "code", "said"), STUCK.values(), ids=STUCK)
def test_a_run_only_a_person_can_move_is_named_and_raises_an_alert(
    tmp_path: Path, checks: list[dict], runs: list[dict] | GhResult, code: str, said: str
) -> None:
    gh = RunsGh("", checks, runs)
    board, pr = approved(tmp_path, gh)
    wait = queue_wait(board)
    assert wait["reason"] == code
    assert (said in wait["label"]) is (code == "ci-stuck")

    board.poll()
    board.now[0] += CI_STALE_SECONDS - 10
    board.poll()
    assert alerts(board) == [] and board.wakes(CI_STALE_REASON) == []
    board.now[0] += 20
    for _ in range(3):
        board.poll()
    [alert] = alerts(board)
    [wake] = board.wakes(CI_STALE_REASON)
    assert said in alert and said in wake["detail"]
    assert not pr.merged

    gh.checks, gh.runs = [shard(1, run_id=30)], [ok(30)]
    board.poll()
    assert pr.merged
    assert alerts(board) == []


@pytest.mark.parametrize(
    ("checks", "runs"),
    [
        ([lint()], [run("in_progress", run_id=9, path=LINT), run("completed", "startup_failure")]),
        ([lint(), app_check(conclusion=None)], [LINT_RUN, run("completed", "startup_failure")]),
        ([lint()], [LINT_RUN, run("queued")]),
        ([lint()], BAD_GATEWAY),
    ],
    ids=["another-run-going", "another-app-going", "queued", "unread"],
)
def test_a_wait_that_can_end_by_itself_is_plain(tmp_path: Path, checks: list[dict], runs: list[dict] | GhResult) -> None:
    board, _ = approved(tmp_path, RunsGh("", checks, runs))
    assert (queue_wait(board)["reason"], queue_wait(board)["label"]) == ("ci", "Waiting for CI")


def test_a_failed_check_stays_a_failure_when_the_runs_are_unread(tmp_path: Path) -> None:
    board, pr = approved(tmp_path, RunsGh("", [app_check(conclusion="failure")], FORBIDDEN))
    assert not pr.merged
    with board.queue.connect() as connection:
        [(reason,)] = connection.execute("SELECT reason FROM merge_queue_observations").fetchall()
    assert reason == "ci-failed"


@pytest.mark.parametrize("answer", [BAD_GATEWAY, LIMITED, SHORT], ids=["bad-gateway", "rate-limited", "short"])
def test_a_passing_read_error_does_not_blame_the_token(tmp_path: Path, answer: GhResult) -> None:
    board, _ = approved(tmp_path, RunsGh("", [lint()], answer))
    # After a rate limit the next read stops before it gets this far.
    assert answer is LIMITED or any("workflow runs (unread)" in line for line in board.log)
    assert not any("permission" in line for line in board.log)


def test_the_wait_names_the_run_it_waits_for(tmp_path: Path) -> None:
    board, _ = approved(tmp_path, RunsGh("", [lint()], [LINT_RUN, run("waiting")]))
    assert any(f"{CI} (waiting)" in line for line in board.log)


@pytest.mark.parametrize("required", ["", REQUIRED])
def test_a_merge_read_reads_the_runs_once_and_a_handoff_read_never_waits_on_them(required: str) -> None:
    gh = RunsGh(required, [shard(1)], [run("in_progress")])
    assert live_ci(LivePollSource(config(), gh_runner=gh))[HEAD].status == "pending"
    assert gh.reads() == 1

    handoff = RunsGh("", [shard(1)], [run("in_progress")], ship="handoff")
    assert live_ci(LivePollSource(config(), gh_runner=handoff))[HEAD].status == "success"
    assert handoff.reads() == 0

    after = RunsGh("", [shard(1)], [run("in_progress")], ship="after:owner-login")
    assert live_ci(LivePollSource(config(), gh_runner=after))[HEAD].status == "pending"


GLOB = ("test (*)",)


def proven(checks: list[dict], runs: list[dict] | GhResult, extra: str = REQUIRED, **kwargs) -> bool:
    gh = RunsGh(extra, checks, runs, **kwargs)
    return required_ci_proven(live_ci(LivePollSource(config(), gh_runner=gh))[HEAD], GLOB if extra else ())


def test_required_ci_is_proven_by_the_prs_own_finished_run() -> None:
    assert proven([shard(1), shard(2)], [ok(1)])
    assert proven([shard(1)], [ok(1, event="push")])
    assert proven([shard(1), check("e2e", "failure", job=9)], [run("completed", "failure")])


@pytest.mark.parametrize(
    ("checks", "runs", "extra"),
    [
        ([shard(1)], [ok(1)], ""),
        ([lint()], [LINT_RUN], REQUIRED),
        ([shard(1), shard(2, "skipped")], [ok(1)], REQUIRED),
        ([shard(1), check("e2e", None, job=9)], [run("in_progress")], REQUIRED),
        ([shard(1), check("plan", None, 2)], [ok(1), run("in_progress", run_id=2)], REQUIRED),
        ([shard(1), check("plan", None)], [run("in_progress")], REQUIRED),
        ([shard(1), check("build", None, 9)], [ok(1), run("in_progress", run_id=9, path=LINT)], REQUIRED),
        ([shard(1)], [ok(1), run("completed", "cancelled", run_id=2)], REQUIRED),
        ([shard(1)], [ok(1, event="workflow_dispatch")], REQUIRED),
        ([shard(1)], [ok(1, event="pull_request_target")], REQUIRED),
        ([app_check("test (1)")], [], REQUIRED),
        ([shard(1)], [{**ok(1), "head_sha": None}], REQUIRED),
        ([shard(1)], [{**ok(1), "head_branch": None}], REQUIRED),
        ([shard(1)], FORBIDDEN, REQUIRED),
    ],
    ids=[
        "none-required", "not-reported", "one-skipped", "run-not-finished", "newer-run-only-planned",
        "rerun-only-planned", "second-workflow-still-building", "newest-run-cancelled", "dispatched", "base-checkout", "another-app",
        "head-unknown", "branch-unknown", "runs-unread",
    ],
)
def test_required_ci_is_not_proven(checks: list[dict], runs: list[dict] | GhResult, extra: str) -> None:
    assert not proven(checks, runs, extra)


def test_an_ordinary_poll_read_proves_nothing() -> None:
    row = CheckRow("test (1)", "completed", "success", run_status="completed")
    assert not required_ci_proven(CIResult("success", checks=(row,)), GLOB)
    assert required_ci_proven(CIResult("success", checks=(replace(row, own_run=True),)), GLOB)
    assert not required_ci_proven(None, GLOB)
