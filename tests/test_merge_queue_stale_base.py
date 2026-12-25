"""A PR merges only on CI that ran on top of the base branch's current tip."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.dispatch.constants import BASE_UNREAD_SECONDS, STALE_UPDATES_TO_STOP, UPDATE_CI_WAIT_SECONDS
from lib.dispatcher import ReviewShipper
from lib.factory_md import HoldConfig
from lib.github_actions import GitHubAdapterError
from lib.hold import MergeStep, MergeUpdate
from lib.hook_t8 import T8Hook
from lib.update_check import UpdateClass

from tests.merge_queue_support import PR, Board, sha
from tests.test_dispatcher import RETRY

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")


def queue_of(tmp_path: Path, *numbers: str, **options) -> tuple[Board, list[PR]]:
    board = Board(tmp_path, **options)
    prs = [board.open(number, sha(int(number))) for number in numbers]
    for pr in prs:
        pr.changed_files = (f"{pr.number}.py",)
        board.build_and_approve(pr, mergeable=None)
    board.base_commits = 0
    for pr in prs:
        pr.mergeable, pr.mergeable_state = True, "clean"
    return board, prs


def push_update(board: Board, pr: PR, head: str, *, ci: str = "success") -> str:
    assert board.base_commits is not None
    job = board.claim("claude")
    assert (job.request.action, job.request.ticket_id) == ("update-from-main", pr.number)
    pr.push(head, ci=ci)
    pr.base_at = board.base_commits
    ready = board.ready(pr, head)
    board.queue.finish(job.id, owner="claude", handoff_comment_id=ready)
    return ready


def updates(board: Board) -> list[str]:
    return [job["ticket_id"] for job in board.jobs("update-from-main")]


def reason(board: Board, number: str) -> str | None:
    with board.queue.connect() as connection:
        row = connection.execute(
            "SELECT reason FROM merge_queue_observations WHERE ticket_id = ?", (number,)
        ).fetchone()
    return None if row is None else str(row["reason"])


def test_three_approved_prs_each_merge_on_the_current_base(tmp_path: Path) -> None:
    board, (first, second, third) = queue_of(tmp_path, "1", "2", "3")
    board.poll()
    assert board.actions.merges == [(True, first.head)]
    assert updates(board) == []

    board.poll()
    assert board.actions.merges == [(True, first.head)]
    assert board.state("2")["workflow_state"] == "updating"
    [job] = board.jobs("update-from-main")
    assert job["head"] == sha(2)
    assert "main moved" in json.loads(job["detail"])["instruction"]

    reads = len(board.actions.base_reads)
    for _ in range(3):
        board.poll()
    assert updates(board) == ["2"], "the third PR waits its turn"
    assert board.actions.base_reads[reads:] == [], "a stale head is read once"

    push_update(board, second, sha(20))
    board.poll()
    assert board.actions.merges == [(True, sha(1)), (True, sha(20))]
    assert updates(board) == ["2"]

    board.poll()
    assert updates(board) == ["2", "3"]
    push_update(board, third, sha(30))
    board.poll()
    assert board.actions.merges == [(True, sha(1)), (True, sha(20)), (True, sha(30))]
    assert updates(board) == ["2", "3"]
    assert len(board.jobs("review")) == 3


def test_a_pr_on_the_current_base_merges_with_one_read_and_no_update(tmp_path: Path) -> None:
    board, (pr,) = queue_of(tmp_path, "42")
    board.poll()
    assert board.actions.merges == [(True, pr.head)]
    assert board.actions.base_reads == ["42"]
    assert updates(board) == []


@pytest.mark.parametrize("ci", ["pending", "failure"])
def test_the_updated_head_merges_only_on_its_own_ci(tmp_path: Path, ci: str) -> None:
    board, (pr,) = queue_of(tmp_path, "42")
    board.base_commits = 1
    board.poll()
    push_update(board, pr, sha(2), ci=ci)
    for _ in range(3):
        board.poll()
    assert board.actions.merges == []
    if ci == "pending":
        pr.ci[sha(2)] = "success"
        board.poll()
        assert board.actions.merges == [(True, sha(2))]
    else:
        assert board.state("42")["workflow_state"] == "fixing"


def test_a_base_read_waits_for_every_other_check(tmp_path: Path) -> None:
    board, (pr,) = queue_of(tmp_path, "42", hold=HoldConfig(approver="grok-login"))
    pr.labels = ("factory:hold",)
    pr.ci[pr.head] = "pending"
    board.poll()
    pr.ci[pr.head] = "success"
    board.poll()
    assert board.actions.base_reads == []


def test_an_unreadable_base_waits_visibly_and_merges_once_read(tmp_path: Path) -> None:
    board, (pr,) = queue_of(tmp_path, "42")
    board.actions.base_error = GitHubAdapterError("gh api GET compare failed")
    for _ in range(2):
        board.poll()
    assert board.actions.merges == []
    assert updates(board) == []
    assert board.state("42")["workflow_state"] == "merge-queue"
    assert reason(board, "42") == "base-unread"
    with board.queue.connect() as connection:
        errors = [row["error"] for row in connection.execute("SELECT error FROM poll_errors")]
    assert "merge-queue-base:GitHubAdapterError" in errors

    board.actions.base_error = None
    board.poll()
    assert board.actions.merges == [(True, pr.head)]


def test_an_unreadable_base_lets_others_pass_and_is_flagged(tmp_path: Path) -> None:
    board, (first, second) = queue_of(tmp_path, "1", "2")
    read = board.actions.base_moved

    def base_moved(ticket, *, base: str, head: str) -> bool:
        if ticket.ticket_id == "1":
            raise GitHubAdapterError("HTTP 404")
        return read(ticket, base=base, head=head)

    def flags() -> list[tuple[str, str]]:
        with board.queue.connect() as connection:
            return [
                tuple(row)
                for row in connection.execute(
                    "SELECT ticket_id, reason FROM needs_attention WHERE reason = 'base-unread'"
                )
            ]

    board.actions.base_moved = base_moved
    board.poll()
    assert board.actions.merges == [(True, second.head)]
    assert flags() == []
    board.now[0] += BASE_UNREAD_SECONDS
    for _ in range(2):
        board.poll()
    assert flags() == [("1", "base-unread")]
    assert board.state("1")["stuck"] == 0

    board.actions.base_moved = read
    first.base_at = board.base_commits
    board.poll()
    assert board.actions.merges == [(True, second.head), (True, first.head)]
    assert flags() == []


def test_a_base_forced_back_after_a_stale_reading_is_read_again(tmp_path: Path) -> None:
    board, (pr,) = queue_of(tmp_path, "42")
    board.base_commits = 1
    board.poll()
    assert updates(board) == ["42"]
    board.base_commits = 0
    job = board.claim("claude")
    board.queue.finish(job.id, owner="claude", handoff_comment_id=board.ready(pr, pr.head, "same"))
    for _ in range(2):
        board.poll()
    assert updates(board) == ["42"]
    assert board.actions.merges == [(True, pr.head)]


def test_the_head_is_not_passed_again_once_it_updates_a_second_time(tmp_path: Path) -> None:
    board, (head, *fresh) = queue_of(tmp_path, "1", "2", "3", "4")
    board.base_commits = fresh[0].base_at = 1
    for pr in fresh[1:]:
        pr.ci[pr.head] = "pending"
    board.poll()
    assert updates(board) == ["1"]
    assert board.actions.merges == [(True, sha(2))]

    push_update(board, head, sha(10))
    head.base_at = 1
    board.poll()
    assert board.actions.merges == [(True, sha(2))]
    assert updates(board) == ["1", "1"]

    for pr in fresh[1:]:
        pr.base_at = 2
        pr.ci[pr.head] = "success"
    for _ in range(3):
        board.poll()
    assert board.actions.merges == [(True, sha(2))], "the head no longer loses its turn"

    push_update(board, head, sha(11))
    board.poll()
    assert board.actions.merges == [(True, sha(2)), (True, sha(11))]


def test_a_base_that_never_rests_stops_the_pr_and_a_retry_resumes_it(tmp_path: Path) -> None:
    board, (pr,) = queue_of(tmp_path, "42")
    for n in range(STALE_UPDATES_TO_STOP):
        board.base_commits += 1
        board.poll()
        push_update(board, pr, sha(100 + n))
        board.base_commits += 1
        board.poll()
    row = board.state("42")
    assert (row["stuck"], row["stuck_reason"]) == (1, "update-failed-2")
    assert len(updates(board)) == STALE_UPDATES_TO_STOP
    assert f"main moved during {STALE_UPDATES_TO_STOP} updates" in json.dumps(
        [job["detail"] for job in board.jobs(number="42") if job["recipient"] == "grok"]
    )

    board.post(pr, "retry-1", RETRY.format(reason="Max: retry."), "grok-login")
    board.now[0] += 600
    board.poll()
    assert board.outcome("retry-1") == "queued-retry-update-from-main"
    push_update(board, pr, sha(200))
    board.poll()
    assert board.actions.merges == [(True, sha(200))]


def test_updates_that_each_need_a_review_still_reach_the_stop(tmp_path: Path) -> None:
    board, (pr,) = queue_of(tmp_path, "42")
    board.verdict = UpdateClass(False, "a hunk needed judgement")

    def review() -> None:
        board.finish("codex")
        board.approve(pr)
        board.base_commits += 1
        board.poll()

    def drain(limit: int) -> int:
        for done in range(limit):
            board.poll()
            if board.state("42")["stuck"]:
                return done
            push_update(board, pr, sha(100 + len(updates(board))))
            board.poll()
            review()
        raise AssertionError("no stop")

    board.base_commits = 1
    assert drain(12) == STALE_UPDATES_TO_STOP
    assert len(board.jobs("stuck")) == 1
    assert board.actions.merges == []

    board.post(pr, "retry-1", RETRY.format(reason="Max: retry."), "grok-login")
    board.now[0] += 600
    board.poll()
    assert board.outcome("retry-1") == "queued-retry-update-from-main"
    push_update(board, pr, sha(200))
    board.poll()
    review()
    assert drain(12) == STALE_UPDATES_TO_STOP
    assert len(board.jobs("stuck")) == 2


def test_a_stale_pr_passes_a_held_head_after_its_own_update(tmp_path: Path) -> None:
    board, (head, pr, last) = queue_of(tmp_path, "1", "2", "3", hold=HoldConfig(approver="grok-login"))
    head.labels = ("factory:hold",)
    board.base_commits = 1
    board.poll()
    assert updates(board) == ["2"]
    push_update(board, pr, sha(20))
    board.poll()
    assert board.actions.merges == [(True, sha(20))]
    board.poll()
    assert updates(board) == ["2", "3"]
    assert last.head == sha(3)


def test_a_stale_pr_behind_running_checks_updates_only_once_they_stall(tmp_path: Path) -> None:
    board, (head, pr) = queue_of(tmp_path, "1", "2")
    head.ci[head.head] = "pending"
    board.base_commits = 1
    for _ in range(3):
        board.poll()
    assert updates(board) == []
    assert reason(board, "2") == "update"

    board.now[0] += UPDATE_CI_WAIT_SECONDS
    board.poll()
    assert updates(board) == ["2"]
    push_update(board, pr, sha(20))
    board.poll()
    assert board.actions.merges == [(True, sha(20))]


def test_an_updated_head_whose_ci_never_reports_does_not_block_the_rest(tmp_path: Path) -> None:
    board, (head, pr) = queue_of(tmp_path, "1", "2")
    board.base_commits = 1
    board.poll()
    push_update(board, head, sha(10), ci="pending")
    for _ in range(3):
        board.poll()
    assert updates(board) == ["1"]
    board.now[0] += UPDATE_CI_WAIT_SECONDS
    board.poll()
    assert updates(board) == ["1", "2"]
    push_update(board, pr, sha(20))
    board.poll()
    assert board.actions.merges == [(True, sha(20))]


def test_an_update_that_cannot_run_stops_the_pr_and_the_next_moves_up(tmp_path: Path) -> None:
    board, (first, second) = queue_of(tmp_path, "1", "2")
    board.base_commits = second.base_at = 1
    second.ci[second.head] = "pending"
    board.poll()
    for _ in range(2):
        board.fail("claude")
        board.poll()
        board.poll()
    assert board.state("1")["stuck_reason"] == "update-failed-2"
    second.ci[second.head] = "success"
    board.poll()
    assert board.actions.merges == [(True, second.head)]


def test_an_ok_on_a_held_pr_survives_its_base_update(tmp_path: Path) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    pr = board.open("42", sha(1))
    pr.labels = ("factory:hold",)
    board.build_and_approve(pr)
    assert board.state("42")["workflow_state"] == "awaiting-ok"
    board.dispatcher.holds.hold_carry = lambda repo, base, ok, head: MergeUpdate(
        ok, (MergeStep(head, (ok, sha(9)), True, frozenset()),), frozenset(), frozenset()
    )
    board.base_commits = 1
    board.post(pr, "ok-1", f"<!-- orch:v1 kind=ok head={pr.head} -->", "grok-login")
    board.poll()
    assert updates(board) == ["42"]
    push_update(board, pr, sha(2))
    board.poll()
    assert board.actions.merges == [(True, sha(2))]


def test_an_ok_on_a_stale_head_waits_for_the_update(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="after:tracy-site")
    board.dispatcher.trusted_logins["github"]["tracy-login"] = {"tracy-site"}
    hook = T8Hook(ReviewShipper(board.dispatcher, board))
    hook.initialize(board.dispatcher)
    board.dispatcher.hooks = (hook,)
    board.actions.branch_tip = lambda ticket, branch: (
        board.actions.fast_forwards[-1][1] if board.actions.fast_forwards else sha(0)
    )
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    board.base_commits = 1

    def ok(comment_id: str) -> None:
        board.post(
            pr, comment_id,
            f"<!-- orch:v1 kind=ok from=tracy-site role=approver head={pr.head} -->", "tracy-login",
        )
        board.poll()

    ok("ok-early")
    assert board.outcome("ok-early") is None
    assert board.actions.fast_forwards == []
    assert updates(board) == ["42"]

    push_update(board, pr, sha(2))
    board.poll()
    assert board.actions.approvals[-1] == (sha(2), "tracy-site")
    ok("ok-updated")
    assert board.actions.fast_forwards == [("main", sha(2))]
    assert board.state("42")["workflow_state"] == "merged"
