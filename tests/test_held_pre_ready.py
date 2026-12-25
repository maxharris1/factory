"""An ok never ships a held PR whose newest fix round failed its pre_ready check."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lib.factory_md import CheckCommand, HoldConfig
from lib.queue import PRE_READY_FAILED, PRE_READY_PASSED
from tests.merge_queue_support import PR, Board, sha
from tests.test_hold_merge_queue import APPROVER, OK, relabel
from tests.test_review_before_ci import board_with

# Real registration: conftest stubs it for every test without this mark.
pytestmark = pytest.mark.job_bound


def settle(board: Board, pr: PR, head: str, ready: str, event: str) -> None:
    """The claimed fix posts ready at head and its pre_ready check gives event."""
    job = board.claim("claude")
    assert job.request.action == "fix"
    if head != pr.head:
        pr.push(head, ci="success")
    board.ready(pr, head, ready)
    if event == PRE_READY_PASSED:
        board.queue.record_head_check(job.id, event=event, comment_id=ready, head=head)
        board.queue.finish(job.id, owner="claude", handoff_comment_id=ready)
        return
    # What `orch job done` and the waiter record for a failed check.
    board.queue.record_invalid_handoff(
        job.id, owner="claude", comment_id=ready, detail="pre_ready failed: exit 1", event=event
    )
    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)


def held_round_2(
    tmp_path: Path, ship: str, finish: str | None, by: str, when: str, parks: str = "awaiting-ok"
) -> tuple[Board, PR]:
    board = board_with(tmp_path, on=True)
    paths = ("src/**",) if by == "path" else ()
    board.factory = replace(
        board.factory,
        ship=ship,
        finish_line=finish,
        pre_ready=CheckCommand("make check", 60),
        hold=HoldConfig(approver=APPROVER, paths=paths),
    )
    board.actions.patch_ids.update({sha(n): "a" * 40 for n in range(1, 6)})
    pr = board.open("42", sha(1))
    pr.ci[sha(1)] = "pending"
    board.go(pr, "go")
    board.poll()
    build = board.claim("claude")

    def hold() -> None:
        if by == "path":
            pr.changed_files = ("src/a.py",)
        else:
            pr.labels = ("factory:hold",)
            pr.label_events = (relabel(board, "e1"),)

    if when == "held-first":
        hold()
    board.ready(pr, sha(1), "ready-1")
    board.queue.record_head_check(
        build.id, event=PRE_READY_PASSED, comment_id="ready-1", head=sha(1)
    )
    board.queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")
    board.poll()
    review = board.claim("codex")
    pr.ci[sha(1)] = "failure"
    approve = board.approve(pr, "1/3", "approve-red")
    board.queue.finish(review.id, owner="codex", handoff_comment_id=approve)
    board.poll()
    if when == "held-first":
        assert board.outcome(approve) is None  # the held APPROVE itself stays open (T4)
    else:
        assert board.outcome(approve) == "approve-ci-red-fix"  # a covering ready ships it (T2)
        hold()
    settle(board, pr, sha(2), "ready-2", PRE_READY_PASSED)
    board.poll()
    assert board.state("42")["workflow_state"] == parks
    if parks != "awaiting-ok":
        return board, pr
    assert board.outcome("ready-2") == ("held-ci-fix-ready" if when == "held-first" else None)
    return board, pr


SHIPS = [
    ("merge", None),
    ("merge", "merge"),
    ("handoff", None),
    ("handoff", "merge"),
]


def run(tmp_path, ship, finish, by, when, event, polls_before_ok) -> Board:
    board, pr = held_round_2(tmp_path, ship, finish, by, when)
    pr.ci[sha(2)] = "failure"
    board.poll()
    assert board.state("42")["workflow_state"] == "awaiting-ok"
    settle(board, pr, sha(3), "ready-3", event)
    for _ in range(polls_before_ok):
        board.poll()
    assert board.actions.merges == [] and board.actions.handoffs == []
    board.post(pr, "ok-1", OK.format(head=sha(3)), APPROVER)
    for _ in range(3):
        board.poll()
    return board


def shipped(board: Board) -> bool:
    return bool(board.actions.merges or board.actions.handoffs) or board.state("42")[
        "workflow_state"
    ] in ("merged", "merge-queue", "handed-off", "waiting-external")


@pytest.mark.parametrize("polls_before_ok", [0, 2])
@pytest.mark.parametrize("when", ["held-first", "held-later"])
@pytest.mark.parametrize("by", ["label", "path"])
@pytest.mark.parametrize("ship,finish", SHIPS)
def test_an_ok_does_not_ship_a_head_whose_pre_ready_failed(
    tmp_path: Path, ship, finish, by, when, polls_before_ok
) -> None:
    board = run(tmp_path, ship, finish, by, when, PRE_READY_FAILED, polls_before_ok)
    assert not shipped(board)


@pytest.mark.parametrize("when", ["held-first", "held-later"])
@pytest.mark.parametrize("by", ["label", "path"])
@pytest.mark.parametrize("ship,finish", SHIPS)
def test_control_an_ok_ships_a_head_whose_pre_ready_passed(
    tmp_path: Path, ship, finish, by, when
) -> None:
    board = run(tmp_path, ship, finish, by, when, PRE_READY_PASSED, 1)
    assert shipped(board)


def fix_round(board: Board, pr: PR, *, posts: bool) -> None:
    if posts:
        settle(board, pr, sha(3), "ready-3", PRE_READY_FAILED)
        return
    job = board.claim("claude")
    pr.push(sha(3), ci="success")
    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)


@pytest.mark.parametrize("when", ["held-first", "held-later"])
def test_an_ok_does_not_ship_a_head_whose_fix_never_posted_a_ready(tmp_path: Path, when) -> None:
    board, pr = held_round_2(tmp_path, "merge", "merge", "label", when)
    pr.ci[sha(2)] = "failure"
    board.poll()
    fix_round(board, pr, posts=False)
    board.poll()
    board.post(pr, "ok-1", OK.format(head=sha(3)), APPROVER)
    board.poll()
    assert not shipped(board)


@pytest.mark.parametrize("dies", ["running", "failed"])
@pytest.mark.parametrize("when", ["held-first", "held-later"])
def test_an_ok_waits_for_a_fix_with_no_ready(tmp_path: Path, when, dies) -> None:
    board, pr = held_round_2(tmp_path, "merge", "merge", "label", when)
    pr.ci[sha(2)] = "failure"
    board.poll()
    job = board.claim("claude")
    pr.push(sha(3), ci="success")
    if dies == "failed":
        board.queue.finish(job.id, owner="claude", handoff_comment_id=None)
    board.post(pr, "ok-1", OK.format(head=sha(3)), APPROVER)
    for _ in range(3):
        board.poll()
    assert not shipped(board)
    if dies == "failed":
        settle(board, pr, sha(3), "ready-3", PRE_READY_PASSED)
    else:
        board.ready(pr, sha(3), "ready-3")
        board.queue.record_head_check(
            job.id, event=PRE_READY_PASSED, comment_id="ready-3", head=sha(3)
        )
        board.queue.finish(job.id, owner="claude", handoff_comment_id="ready-3")
    board.poll()
    board.poll()
    assert shipped(board)


@pytest.mark.parametrize("ship,finish", SHIPS)
@pytest.mark.parametrize("when", ["held-first", "held-later"])
def test_the_passing_round_ships(
    tmp_path: Path, ship, finish, when
) -> None:
    assert shipped(run(tmp_path, ship, finish, "label", when, PRE_READY_PASSED, 1))


@pytest.mark.parametrize("retry_head", [3, 4])
@pytest.mark.parametrize("when", ["held-first", "held-later"])
@pytest.mark.parametrize("ship,finish", SHIPS)
def test_a_passing_retry_ships(
    tmp_path: Path, ship, finish, when, retry_head
) -> None:
    board = run(tmp_path, ship, finish, "label", when, PRE_READY_FAILED, 2)
    assert not shipped(board)
    assert [j["head"] for j in board.jobs("awaiting-ok")] == [sha(2)]
    pr = board.pr("42")
    settle(board, pr, sha(retry_head), "ready-4", PRE_READY_PASSED)
    board.poll()
    board.post(pr, "ok-2", OK.format(head=sha(retry_head)), APPROVER)
    board.poll()
    board.poll()
    assert shipped(board)
    assert len(board.jobs("review")) == 1


def test_a_pass_counts_only_at_the_head_it_checked(tmp_path: Path) -> None:
    board, pr = held_round_2(tmp_path, "merge", "merge", "label", "held-first")
    pr.ci[sha(2)] = "failure"
    board.poll()
    board.claim("claude")
    pr.push(sha(3), ci="success")
    pr.comments = type(pr.comments)(
        replace(item, body=item.body.replace(sha(2), sha(3)), edited_at=item.created_at + 1)
        if item.id == "ready-2" else item
        for item in pr.comments
    )
    board.post(pr, "ok-1", OK.format(head=sha(3)), APPROVER)
    for _ in range(3):
        board.poll()
    assert not shipped(board)


def test_an_ok_does_not_wait_for_a_fix_that_never_started(tmp_path: Path) -> None:
    board, pr = held_round_2(tmp_path, "merge", "merge", "label", "held-first")
    pr.ci[sha(2)] = "failure"
    board.poll()
    assert [job["state"] for job in board.jobs("fix")][-1] == "queued"
    pr.push(sha(3), ci="success")
    board.post(pr, "ok-1", OK.format(head=sha(3)), APPROVER)
    for _ in range(3):
        board.poll()
    assert shipped(board)


@pytest.mark.parametrize("reason", [None, "not run, required CI passed: test (*)"])
def test_a_pass_ships_the_head_whatever_reason_it_records(tmp_path: Path, reason: str | None) -> None:
    board = run(tmp_path, "merge", "merge", "label", "held-first", PRE_READY_FAILED, 2)
    pr = board.pr("42")
    job = board.claim("claude")
    board.ready(pr, sha(3), "ready-4")
    board.queue.record_head_check(
        job.id, event=PRE_READY_PASSED, comment_id="ready-4", head=sha(3), reason=reason
    )
    board.queue.finish(job.id, owner="claude", handoff_comment_id="ready-4")
    board.poll()
    board.post(pr, "ok-2", OK.format(head=sha(3)), APPROVER)
    for _ in range(3):
        board.poll()
    assert shipped(board)
