"""review.pre_ready is not run where required CI already passed at the ready's head.

Real `orch job done` and waiter, real adapter, fake gh (tests/fake_gh.py). The
pre_ready command leaves a file, so each test sees whether it ran.
"""

from __future__ import annotations

import base64
import copy
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from lib.dispatch.types import ACTIONS_READ_MISSING, NEEDS_APPROVAL, CheckRow, CIResult, FailedCheck
from lib.factory_md import CheckCommand
from lib.github_actions import (
    WORKFLOW_RUNS_UNREAD,
    GitHubAdapterError,
    GitHubReviewActions,
    PullHead,
)
from lib.pre_ready import planned
from lib.pre_ready_ci import deferred_ci_state
from lib.queue import PRE_READY_FAILED, PRE_READY_PASSED, passed_detail
from tests import test_pre_ready_remote as remote
from tests.handoff_store import env_store, serve, serve_handoff
from tests.merge_queue_support import sha
from tests.test_ci_unlisted_runs import app_check, ok, run, shard
from tests.test_dispatcher import factory, setup
from tests.test_factory_md import VALID
from tests.test_local_gate import COMMENT, REPO, Box, _events
from tests.test_pre_ready_t6 import _failed_build, _ready, _reviews, _settle, _state, _with_pre_ready
from tests.test_update_from_main import died_after_push

NOT_RUN = "not run, required CI passed: test (*)"
PULL = f"repos/{REPO}/pulls/7"
BRANCH = "factory/issue-42"
REQUIRED = {"required_checks": ["test (*)"]}
origin = remote.origin


def factory_text(command: str, ci: dict | None, **front: object) -> str:
    data = {**copy.deepcopy(VALID), **front}
    data["review"]["pre_ready"] = {"command": command, "timeout_seconds": 30}
    if ci is not None:
        data["ci"] = ci
    return f"---\n{yaml.safe_dump(data, sort_keys=False)}---\n"


def serve_ci(store: Path, head: str, checks: list[dict], runs: list[dict], files=("lib/x.py",)) -> None:
    commit = f"repos/{REPO}/commits/{head}"
    runs = [{**item, "head_sha": head if item["head_sha"] == "a" * 40 else item["head_sha"]} for item in runs]
    serve(store, f"{commit}/check-runs?per_page=100", {"total_count": len(checks), "check_runs": checks})
    serve(store, f"{commit}/status?per_page=100", {"total_count": 0, "state": "pending", "statuses": []})
    serve(
        store, f"repos/{REPO}/actions/runs?head_sha={head}&per_page=100",
        {"total_count": len(runs), "workflow_runs": runs},
    )
    serve(store, f"repos/{REPO}/issues/7/events?per_page=100", [{"event": "labeled"}])
    serve(store, f"{PULL}/files?per_page=100", [{"filename": name, "status": "modified"} for name in files])


def serve_pull(store: Path, at: str, **changes: object) -> None:
    pull = {
        "number": 7, "state": "open", "base": {"ref": "main"}, "changed_files": 1,
        "head": {"sha": at, "ref": BRANCH, "repo": {"full_name": REPO}},
    }
    serve(store, PULL, {**pull, **changes})


def mine(make: Callable[..., dict], *args, **kwargs) -> dict:
    return make(*args, **{"branch": BRANCH, "repo": REPO, **kwargs})


class CiBox(Box):
    """A ready on an open PR into main whose required CI is green at its head."""

    def green(self, ci: dict | None = REQUIRED, command: str = "", **front) -> None:
        self.command = command or f"touch {self.base_ran}"
        self.ready(factory_text(self.command, ci, **front), base="main")
        serve_pull(self.store, self.head)
        self.ci([shard(1), shard(2)], [mine(ok, 1)])

    def ci(self, checks: list[dict], runs: list[dict], **kwargs) -> None:
        serve_ci(self.store, self.head, checks, runs, **kwargs)

    def ran(self) -> bool:
        """Finish the job, check the record tells the truth, and say if the check ran."""
        assert self.done() == 0
        assert self.state() == ("done", COMMENT)
        ran = self.base_ran.exists()
        detail = passed_detail(COMMENT, self.head, self.command) + ("" if ran else f": {NOT_RUN}")
        assert _events(self.db, self.job.id) == [(PRE_READY_PASSED, detail)]
        return ran


@pytest.fixture
def box(tmp_path: Path, _fake_gh_store: Path, monkeypatch: pytest.MonkeyPatch) -> CiBox:
    return CiBox(tmp_path, _fake_gh_store, monkeypatch)


def test_required_ci_green_at_the_head_replaces_the_check(box: CiBox, capsys) -> None:
    box.green()
    assert not box.ran()
    assert f"pre_ready at {box.head}: {NOT_RUN}" in capsys.readouterr().err


CI_NOT_PROVEN = {
    "nothing reported": ([], []),
    "running": ([shard(1), shard(2, None)], [mine(run, "in_progress")]),
    "jobs to come": ([shard(1)], [mine(run, "in_progress")]),
    "failed": ([shard(1), shard(2, "failure")], [mine(run, "completed", "failure")]),
    "skipped": ([shard(1, "skipped")], [mine(ok, 1)]),
    "one neutral": ([shard(1), shard(2, "neutral")], [mine(ok, 1)]),
    "other checks only": ([{**shard(1), "name": "lint"}], [mine(ok, 1)]),
    "dispatched": ([shard(1)], [mine(ok, 1, event="workflow_dispatch")]),
    "another branch": ([shard(1)], [mine(ok, 1, branch="other")]),
    "a fork's branch": ([shard(1)], [mine(ok, 1, repo="someone/repo")]),
    "another commit": ([shard(1)], [{**mine(ok, 1), "head_sha": "b" * 40}]),
    "another app": ([app_check("test (1)")], [mine(ok, 1)]),
    "run not listed": ([shard(1)], []),
}


@pytest.mark.parametrize("case", CI_NOT_PROVEN)
def test_ci_that_proves_nothing_runs_the_check(box: CiBox, case: str) -> None:
    box.green()
    box.ci(*CI_NOT_PROVEN[case])
    assert box.ran()


@pytest.mark.parametrize("ci", [
    None, {"branches": ["main"]}, {"branches": ["main"], "required_checks": []},
])
def test_no_required_checks_reads_nothing_and_runs_the_check(box: CiBox, monkeypatch, ci) -> None:
    box.green(ci, feeder={"required_checks": ["test (*)"]})
    monkeypatch.setattr(GitHubReviewActions, "_gh", lambda *args, **kwargs: pytest.fail("read GitHub"))
    assert box.ran()


@pytest.mark.parametrize("path", [
    ".github/workflows/ci.yml", ".github/actions/setup/action.yml", "factory.md", "orch.yml",
    "ci/run.sh", "deploy/key.py", "ci/setup/action.yml", "action.yaml", "conftest.py", "tests/conftest.py",
    "pytest.ini", "pkg/pyproject.toml", "setup.cfg", "tox.ini",
])
def test_a_pr_that_can_change_what_green_means_runs_the_check(box: CiBox, path: str) -> None:
    box.green(
        {"required_checks": ["test (*)"], "force_rerun_paths": ["ci/**"]},
        hold={"approver": "someone", "paths": ["deploy/**"]},
    )
    box.ci([shard(1)], [mine(ok, 1)], files=("lib/x.py", path))
    serve_pull(box.store, box.head, changed_files=2)
    assert box.ran()


@pytest.mark.parametrize("ci", [
    {"required_checks": ["test (*)"]}, {"branches": ["main", "feature/x"], "required_checks": ["test (*)"]},
])
def test_a_stacked_pr_runs_the_check(box: CiBox, ci: dict) -> None:
    box.green(ci)
    serve_pull(box.store, box.head, base={"ref": "feature/x"})
    assert box.ran()


def test_a_stacked_pr_without_ci_runs_both_checks(box: CiBox) -> None:
    box.green({
        "branches": ["main"], "required_checks": ["test (*)"],
        "local_gate": {"command": f"touch {box.base_ran}-gate", "timeout_seconds": 30},
    })
    serve_pull(box.store, box.head, base={"ref": "feature/x"})
    assert box.done() == 0
    assert box.base_ran.exists() and Path(f"{box.base_ran}-gate").exists()
    assert [event for event, _ in _events(box.db, box.job.id)] == [PRE_READY_PASSED, "local-gate-passed"]


@pytest.mark.parametrize("event", ["base_ref_changed", "automatic_base_change_succeeded"])
def test_a_pr_that_changed_its_base_runs_the_check(box: CiBox, event: str) -> None:
    box.green()
    serve(
        box.store, f"repos/{REPO}/issues/7/events?per_page=100",
        [{"event": "labeled"}, {"event": event}],
    )
    assert box.ran()


@pytest.mark.parametrize("base, runs", [("main", False), ("feature/x", True)])
def test_a_run_shared_with_a_pr_into_another_base_runs_the_check(box: CiBox, base: str, runs: bool) -> None:
    box.green()
    pulls = [{"number": 7, "base": {"ref": "main"}}, {"number": 8, "base": {"ref": base}}]
    box.ci([shard(1)], [{**mine(ok, 1), "pull_requests": pulls}])
    assert box.ran() is runs


def test_a_faulty_hold_block_runs_the_check(box: CiBox) -> None:
    box.green(hold={"approver": "someone", "paths": "deploy/**"})
    box.ci([shard(1)], [mine(ok, 1)], files=("deploy/key.py",))
    assert box.ran()


def test_workflow_runs_the_token_may_not_read_are_logged(box: CiBox, monkeypatch, capsys) -> None:
    pages = GitHubReviewActions._pages

    def refused(self, endpoint: str, **kwargs: bool) -> list[object]:
        if "/actions/runs?" in endpoint:
            raise GitHubAdapterError("no", http_status=403)
        return pages(self, endpoint, **kwargs)

    box.green()
    monkeypatch.setattr(GitHubReviewActions, "_pages", refused)
    assert box.ran()
    assert "pre_ready runs: required CI not read (" in capsys.readouterr().err


@pytest.mark.parametrize("count", [None, 2, 0])
def test_a_file_list_that_may_be_short_runs_the_check(box: CiBox, count: int | None) -> None:
    box.green()
    serve_pull(box.store, box.head, changed_files=count)
    assert box.ran()


@pytest.mark.parametrize("read", ["check-runs", "/status?", "/actions/runs?", "/files?", "/events?"])
@pytest.mark.parametrize("answer", [None, {"total_count": 3}, "text"])
def test_a_failed_or_malformed_read_runs_the_check(box: CiBox, read: str, answer: object) -> None:
    box.green()
    answers = json.loads(box.store.read_text(encoding="utf-8"))
    [path] = [path for path in answers if read in path]
    if answer is None:
        del answers[path]
    else:
        answers[path] = answer
    box.store.write_text(json.dumps(answers), encoding="utf-8")
    assert box.ran()


def test_a_gh_that_cannot_answer_does_not_hide_a_failing_check(box: CiBox, monkeypatch, capsys) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("anything")

    box.green(command="exit 3")
    monkeypatch.setattr(GitHubReviewActions, "ci_status", broken)
    assert box.done() == 1
    assert "pre_ready runs: required CI not read (RuntimeError)" in capsys.readouterr().err
    assert [event for event, _ in _events(box.db, box.job.id)] == [PRE_READY_FAILED]


@pytest.mark.parametrize("change", [
    {"head": {"sha": "b" * 40, "ref": BRANCH, "repo": {"full_name": REPO}}},
    {"base": {"ref": "feature/x"}},
    {"state": "closed", "merged": True},
])
def test_a_pr_that_moves_while_it_is_read_runs_the_check(box: CiBox, monkeypatch, change: dict) -> None:
    listed = GitHubReviewActions.pull_files

    def moving(self, repo: str, number: str, count: object) -> tuple[str, ...]:
        serve_pull(box.store, box.head, **change)
        return listed(self, repo, number, count)

    box.green()
    monkeypatch.setattr(GitHubReviewActions, "pull_files", moving)
    assert box.ran()


def test_a_remote_run_records_the_skip_too(tmp_path: Path, origin: str, monkeypatch) -> None:
    def green(store: Path, job, comment: str, **kwargs) -> None:
        serve_handoff(store, job, comment, **kwargs)
        number = int(json.loads(job.request.detail or "{}").get("pr_number") or 1)
        serve(store, f"repos/{REPO}/pulls/{number}", {
            "number": number, "state": "open", "base": {"ref": "main"}, "changed_files": 1,
            "head": {"sha": origin, "ref": BRANCH, "repo": {"full_name": REPO}},
        })
        serve_ci(store, origin, [shard(1)], [mine(ok, 1)])
        serve(store, f"repos/{REPO}/issues/{number}/events?per_page=100", [])
        serve(store, f"repos/{REPO}/pulls/{number}/files?per_page=100", [{"filename": "a.py"}])

    ran = tmp_path / "ran"
    monkeypatch.setattr(remote, "serve_handoff", green)
    monkeypatch.setattr(remote, "_serve_factory_md", lambda command: remote.serve(
        env_store(), f"repos/{REPO}/contents/factory.md?ref=main", _content(
            factory_text(command, {"required_checks": ["test (*)"]})
        ),
    ))
    db, job_id, log = remote._remote_ready(tmp_path, origin, f"touch {ran}")
    assert remote._row(db, job_id) == ("done", remote.COMMENT)
    assert remote._events(db, job_id) == [
        (PRE_READY_PASSED, f"{passed_detail(remote.COMMENT, origin, f'touch {ran}')}: {NOT_RUN}")
    ]
    assert not ran.exists()
    assert any(f"pre_ready at {origin}: {NOT_RUN}" in line for line in log)


@pytest.mark.parametrize("green", [True, False])
def test_a_waiting_check_ends_once_required_ci_passed(tmp_path: Path, origin: str, green: bool) -> None:
    from tests import test_local_gate as gate
    from tests.test_local_gate_unavailable import _age_events, _waiting

    text = factory_text("exit 75", REQUIRED)
    waiter, db, job_id, log = gate.remote_waiter(tmp_path, origin, text, "main")
    assert [event for event, _ in _events(db, job_id)] == ["pre-ready-unavailable"]
    _waiting(db, COMMENT, origin)
    with waiter.queue.connect() as connection:
        connection.execute("UPDATE ci_waits SET reason = 'pre-ready-waiting'")
        detail = connection.execute("SELECT detail FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]
    number = int(json.loads(detail or "{}").get("pr_number") or 1)
    store, pull = env_store(), f"repos/{REPO}/pulls/{number}"
    serve(store, pull, {
        "number": number, "state": "open", "base": {"ref": "main"}, "changed_files": 1,
        "head": {"sha": origin, "ref": BRANCH, "repo": {"full_name": REPO}},
    })
    serve_ci(store, origin, [shard(1, "success" if green else "failure")], [mine(ok, 1)])
    serve(store, f"repos/{REPO}/issues/{number}/events?per_page=100", [])
    serve(store, f"{pull}/files?per_page=100", [{"filename": "a.py"}])

    _age_events(db, 31)
    waiter.step()

    at = passed_detail(COMMENT, origin)
    assert _events(db, job_id)[-1] == (
        (PRE_READY_PASSED, f"{passed_detail(COMMENT, origin, 'exit 75')}: {NOT_RUN}") if green
        else ("pre-ready-unavailable", f"{at}: exit 75")
    ), log


def _content(text: str) -> dict:
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


def test_the_local_gate_is_never_replaced() -> None:
    both = replace(
        factory(), pre_ready=CheckCommand("a", 1), ci_local_gate=CheckCommand("b", 1),
        ci_branches=("main",), ci_required_checks=("test (*)",),
    )
    assert [(check.name, check.required_ci) for check in planned(both, "feature/x")] == [
        ("pre_ready", ()), ("local_gate", ()),
    ]
    assert [(check.name, check.required_ci) for check in planned(both, "main")] == [
        ("pre_ready", ("test (*)",)),
    ]
    assert planned(both, None)[0].required_ci == ()


@pytest.mark.job_bound
@pytest.mark.parametrize("recorded, settles", [("ready-1", True), ("ready-2", False)])
def test_a_ready_settles_only_with_its_own_skip(tmp_path: Path, recorded: str, settles: bool) -> None:
    dispatcher, queue = setup(tmp_path)
    build = _failed_build(queue, refused=None)
    queue.record_head_check(
        build.id, event=PRE_READY_PASSED, comment_id=recorded, head="a" * 40, reason=NOT_RUN
    )
    _settle(dispatcher, _with_pre_ready(_ready("ready-1")))
    assert (_state(queue, build.id)[0:2] == ("done", "ready-1")) is settles
    assert _reviews(queue) == int(settles)


@pytest.mark.parametrize("head, merged", [(sha(2), True), (sha(1), False)])
def test_a_dead_update_carries_the_approval_only_with_a_skip_at_its_head(
    tmp_path: Path, head: str, merged: bool
) -> None:
    board, pr = died_after_push(tmp_path)
    board.factory = replace(board.factory, pre_ready=CheckCommand("make check", 60))
    [update] = board.jobs("update-from-main")
    board.queue.record_head_check(
        update["id"], event=PRE_READY_PASSED, comment_id="9", head=head, reason=NOT_RUN
    )
    for _ in range(3):
        board.poll()
    assert board.actions.merges == ([(True, sha(2))] if merged else [])
    if not merged:
        [fix] = [job for job in board.jobs("fix") if job["head"] == sha(2)]
        assert "never passed" in json.loads(fix["detail"])["instruction"]


GLOB = ("test (*)",)


def row(conclusion: str | None = "success", name: str = "test (1)", **changes) -> CheckRow:
    done = conclusion is not None
    known = CheckRow(
        name, "completed" if done else "in_progress", conclusion,
        run_status="completed" if done else "in_progress", own_run=True,
    )
    return replace(known, **changes)


def read_ci(status: str, *checks: CheckRow, **changes) -> CIResult:
    failed = tuple(FailedCheck(item.name) for item in checks if item.conclusion in ("failure", "cancelled"))
    return replace(CIResult(status, checks=checks, failed=failed), **changes)


SKIPPED, NEUTRAL = row("skipped", "test (2)"), row("neutral", "test (2)")
CANCELLED = row("cancelled", "test (2)")
GREEN = read_ci("success", row())
DEFERRED_CI = {
    "required proven": (GREEN, GLOB, "green"),
    "own success, nothing required": (GREEN, (), "green"),
    "skipped beside a success, nothing required": (read_ci("success", row(), SKIPPED), (), "green"),
    "queued": (read_ci("pending", row(None, status="queued")), GLOB, "pending"),
    "in progress": (read_ci("pending", row(), row(None, "test (2)")), (), "pending"),
    "another app still runs": (
        read_ci("pending", row(), row(None, "vendor", own_run=False), pending=("vendor",)), GLOB, "pending"),
    "jobs to come": (replace(GREEN, unsettled=("ci.yml (in_progress)",)), (), "pending"),
    "skipped, jobs to come": (
        read_ci("pending", SKIPPED, unsettled=("ci.yml (in_progress)",)), (), "fallback"),
    "failure": (read_ci("failure", row("failure")), GLOB, "failed"),
    "failure beside a cancelled check": (read_ci("failure", row("failure"), CANCELLED), (), "failed"),
    "failure and cancelled under one name": (
        read_ci("failure", row("failure"), row("cancelled")), (), "failed"),
    "failed commit status": (
        read_ci("failure", row(), failed=(FailedCheck("commit status"),)), GLOB, "failed"),
    "failure that names no check": (read_ci("failure", row()), GLOB, "failed"),
    "cancelled": (read_ci("failure", row(), CANCELLED), GLOB, "fallback"),
    "all skipped": (read_ci("pending", SKIPPED), (), "fallback"),
    "neutral without success": (read_ci("pending", NEUTRAL), GLOB, "fallback"),
    "required success beside skipped": (read_ci("success", row(), SKIPPED), GLOB, "fallback"),
    "short read": (replace(GREEN, observation_complete=False), GLOB, "fallback"),
    "workflow runs error": (replace(GREEN, workflow_runs_error="HTTP 502"), GLOB, "fallback"),
    "no Actions permission": (replace(GREEN, unsettled=(ACTIONS_READ_MISSING,)), (), "fallback"),
    "workflow runs unread": (replace(GREEN, unsettled=(WORKFLOW_RUNS_UNREAD,)), (), "fallback"),
    "needs approval": (replace(GREEN, unsettled=(f"ci.yml (waiting){NEEDS_APPROVAL}",)), GLOB, "fallback"),
    "not run": (CIResult("not-run", reported=False), (), "fallback"),
    "no read": (None, GLOB, "fallback"),
}


@pytest.mark.parametrize("waited", [None, 0.0, 1e6])
@pytest.mark.parametrize("case", DEFERRED_CI)
def test_deferred_ci_state_classifies_exact_head_ci(case: str, waited: float | None) -> None:
    ci, required, state = DEFERRED_CI[case]
    assert deferred_ci_state(ci, required, waited=waited) == state


@pytest.mark.parametrize("ci, required", [
    (CIResult("pending", reported=False), ()),
    (CIResult("pending", reported=False), GLOB),
    (GREEN, (*GLOB, "lint")),
])
@pytest.mark.parametrize("waited, state", [
    (0.0, "pending"), (59.0, "pending"), (60.0, "fallback"), (None, "fallback"),
])
def test_missing_ci_is_pending_only_within_the_wait(ci, required, waited, state) -> None:
    assert deferred_ci_state(ci, required, waited=waited, wait_limit=60.0) == state


@pytest.mark.parametrize("required", [(), GLOB])
@pytest.mark.parametrize("waited", [None, 0.0, 1e6])
@pytest.mark.parametrize("ci", [
    read_ci("success", row(own_run=False)),
    read_ci("success", row(gates=False)),
    read_ci("success", statuses=(row(name="vendor", own_run=False),)),
    read_ci("success", row(run_status="in_progress")),
    replace(GREEN, unsettled=("lint.yml (queued)",)),
    replace(GREEN, status="pending"),
], ids=["dispatched or another app", "does not gate", "commit status", "run not finished", "unsettled", "pending"])
def test_deferred_ci_state_never_greens_without_own_pr_success(ci, required, waited) -> None:
    assert deferred_ci_state(ci, required, waited=waited) in ("pending", "fallback")


LINT = {"path": ".github/workflows/lint.yml", "run_id": 2}


@pytest.mark.parametrize("checks, runs, state", [
    ([shard(1)], [mine(ok, 1)], "green"),
    ([shard(1)], [mine(run, "in_progress")], "pending"),
    ([shard(1, None)], [mine(run, "in_progress")], "pending"),
    ([shard(1, "failure")], [mine(run, "completed", "failure")], "failed"),
    ([shard(1, "cancelled")], [mine(run, "completed", "cancelled")], "fallback"),
    ([shard(1, "skipped")], [mine(ok, 1)], "fallback"),
    ([shard(1)], [mine(ok, 1), mine(run, "completed", "action_required", **LINT)], "fallback"),
    ([shard(1)], [mine(ok, 1, event="workflow_dispatch")], "fallback"),
    ([], [], "fallback"),
])
def test_deferred_ci_state_reads_what_github_reports(_fake_gh_store: Path, checks, runs, state) -> None:
    head = sha(1)
    serve_ci(_fake_gh_store, head, checks, runs)
    ci = GitHubReviewActions().ci_status(REPO, head, pull=PullHead(BRANCH, REPO), settle=True)
    assert deferred_ci_state(ci) == state
