"""#130: every merge of a finish_line: merge ticket passes one gate, and
every ship reads the approval the merge queue holds now.

One merge per repo per poll, oldest approval first, whatever path asks for
it (T4, the queue step, a re-drive, an approver's ok). An after:<approver>
ok ships the head the approval was carried to, and nothing once a go or a
re-review has cleared it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lib.dispatcher import ReviewShipper
from lib.hook_t8 import T8Hook
from lib.queue import Proof
from tests.merge_queue_support import Board, PR, sha
from tests.pool_helpers import CLAIM_PROOF
from tests.test_dispatcher import RETRY, VERDICT
from tests.test_verdict_recovery import _in_review


def approve_together(board: Board, *prs) -> None:
    """Build every PR, then post their APPROVEs in order before one poll."""
    for pr in prs:
        board.go(pr, "go-" + pr.number)
    board.poll()
    for _ in prs:
        board.finish("claude")
    for pr in prs:
        board.ready(pr, pr.head)
    board.poll()
    for _ in prs:
        board.finish("codex")
    for pr in prs:
        board.approve(pr)
    board.poll()


@pytest.mark.parametrize("ship", ["merge", "handoff"])
def test_approvals_in_one_poll_merge_one_at_a_time_oldest_first(
    tmp_path: Path, ship: str
) -> None:
    board = Board(tmp_path, ship=ship)
    older, younger = board.open("2", sha(2)), board.open("1", sha(1))
    approve_together(board, older, younger)
    assert board.actions.merges == [(True, sha(2))]
    assert board.state("1")["workflow_state"] == "merge-queue"

    board.poll()
    assert board.actions.merges == [(True, sha(2)), (True, sha(1))]


def test_a_merge_re_drive_on_a_watched_ticket_goes_through_the_queue(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="merge")
    board.build_and_approve(board.open("1", sha(1)), mergeable=None)
    approve = board.build_and_approve(board.open("2", sha(2)))
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE ship_intents SET status = 'failed', redrive = 'eligible' "
            "WHERE comment_id = ?",
            (approve,),
        )
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'ship', approved_head = NULL "
            "WHERE ticket_id = '2'"
        )

    board.poll()

    assert board.actions.merges == []
    row = board.state("2")
    assert (row["workflow_state"], row["approved_head"]) == ("merge-queue", sha(2))


def after_board(tmp_path: Path) -> Board:
    board = Board(tmp_path, ship="after:tracy-site")
    board.dispatcher.trusted_logins["github"]["tracy-login"] = {"tracy-site"}
    hook = T8Hook(ReviewShipper(board.dispatcher, board))
    hook.initialize(board.dispatcher)
    board.dispatcher.hooks = (hook,)
    board.actions.branch_tip = lambda ticket, branch: (
        board.actions.fast_forwards[-1][1] if board.actions.fast_forwards else sha(0)
    )
    return board


def post_ok(board: Board, pr, comment_id: str = "ok") -> str:
    board.post(
        pr,
        comment_id,
        "<!-- orch:v1 kind=ok from=tracy-site role=approver head=" + pr.head + " -->",
        "tracy-login",
    )
    board.poll()
    return comment_id


def test_an_ok_ships_the_head_a_trivial_update_carried_the_approval_to(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))
    board.poll()
    assert board.state("42")["approved_head"] == sha(2)
    assert board.actions.approvals[-1] == (sha(2), "tracy-site")

    assert board.outcome(post_ok(board, pr)) == "shipped"
    assert board.actions.fast_forwards[-1][1] == sha(2)
    assert board.state("42")["workflow_state"] == "merged"


def test_an_ok_at_the_old_head_after_a_carry_is_refused(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))
    board.poll()
    board.post(
        pr,
        "ok-old",
        "<!-- orch:v1 kind=ok from=tracy-site role=approver head=" + sha(1) + " -->",
        "tracy-login",
    )
    board.poll()
    assert board.outcome("ok-old") == "refused-ok-wrong-sha"
    assert board.actions.fast_forwards == []


def post_decline(board: Board, pr: PR, comment_id: str = "decline") -> None:
    board.post(
        pr,
        comment_id,
        "<!-- orch:v1 kind=decline from=tracy-site role=approver -->",
        "tracy-login",
    )


def test_a_decline_retires_the_queue_approval_when_it_queues_a_fix(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    approval = board.build_and_approve(pr, mergeable=False)
    board.fail("claude")
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    row = board.state("42")
    assert (row["workflow_state"], row["update_failures"]) == ("waiting-external", 1)
    assert (row["approved_head"], row["approve_comment_id"]) == (pr.head, approval)

    post_decline(board, pr)
    board.poll()
    assert board.outcome("decline") == "queued-decline-fix"
    assert [job["state"] for job in board.jobs("fix")] == ["queued"]
    row = board.state("42")
    assert row["approved_head"] is None
    assert row["approve_comment_id"] is None
    assert row["update_failures"] == 0
    assert row["workflow_state"] == "fixing"

    pr.conflict()
    board.poll()
    assert [job["state"] for job in board.jobs("update-from-main")] == ["failed"]


def test_decline_cancels_update_and_routes_fix_ready_to_review(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    assert board.state("42")["workflow_state"] == "updating"
    assert [job["state"] for job in board.jobs("update-from-main")] == ["queued"]

    post_decline(board, pr)
    board.poll()
    assert board.outcome("decline") == "queued-decline-fix"
    assert [job["state"] for job in board.jobs("update-from-main")] == ["cancelled"]
    assert board.state("42")["approved_head"] is None
    assert board.state("42")["workflow_state"] == "fixing"
    assert board.actions.states[-1] == "fixing"
    assert board.finish("claude").request.action == "fix"
    pr.push(sha(2), state="dirty")
    ready = board.ready(pr, pr.head)
    board.poll()

    assert board.outcome(ready) == "queued-review"
    assert board.state("42")["workflow_state"] == "review"
    assert board.claim("codex").request.head == pr.head


def test_third_decline_cancels_the_queued_update_and_retires_the_approval(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    for n in (1, 2):
        post_decline(board, pr, f"decline-{n}")
        board.poll()
        assert board.outcome(f"decline-{n}") == "queued-decline-fix"
        assert board.finish("claude").request.action == "fix"
        pr.push(sha(n + 1))
        board.ready(pr, pr.head)
        board.poll()
        assert board.finish("codex").request.action == "review"
        board.approve(pr)
        board.poll()

    pr.conflict()
    board.poll()
    assert board.fail("claude").request.action == "update-from-main"
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    row = board.state("42")
    assert (row["workflow_state"], row["update_failures"]) == ("waiting-external", 1)

    pr.conflict()
    board.poll()
    assert board.state("42")["workflow_state"] == "updating"
    assert [job["state"] for job in board.jobs("update-from-main")] == ["failed", "queued"]

    post_decline(board, pr, "decline-3")
    board.poll()
    assert board.outcome("decline-3") == "stuck-declined-3"
    row = board.state("42")
    assert row["stuck"] == 1
    assert row["stuck_reason"] == "declined-3"
    assert [job["state"] for job in board.jobs("update-from-main")] == ["failed", "cancelled"]
    assert row["approved_head"] is None
    assert row["approve_comment_id"] is None
    assert row["update_failures"] == 0
    assert row["workflow_state"] == "waiting-external"

    board.post(pr, "retry-declined", RETRY.format(reason="Max: retry."), "grok-login")
    board.dispatcher.poll_nudged(board, [(pr.repo, pr.number)])
    assert board.outcome("retry-declined") == "retried-no-job"
    assert [job["state"] for job in board.jobs("update-from-main")] == ["failed", "cancelled"]
    assert board.state("42")["workflow_state"] == "waiting-external"
    assert board.state("42")["approved_head"] is None


@pytest.mark.parametrize("mergeable", [True, False])
def test_decline_replay_after_commit_keeps_one_fix_without_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mergeable: bool
) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=mergeable)
    post_decline(board, pr)

    def crash(ticket, comment_id, outcome):
        assert (comment_id, outcome) == ("decline", "queued-decline-fix")
        raise SystemExit("before marking handled")

    with monkeypatch.context() as patch:
        patch.setattr(board.dispatcher, "_mark_handled", crash)
        with pytest.raises(SystemExit, match="before marking handled"):
            board.poll()
    assert board.outcome("decline") is None
    assert board.state("42")["approved_head"] is None
    assert [job["state"] for job in board.jobs("fix")] == ["queued"]

    board.poll()

    assert board.outcome("decline") == "queued-decline-fix"
    assert [job["state"] for job in board.jobs("fix")] == ["queued"]
    assert board.actions.notices == []
    with board.queue.connect() as connection:
        assert connection.execute("SELECT error FROM poll_errors").fetchall() == []
        assert connection.execute(
            "SELECT 1 FROM skipped_wakes WHERE reason = 'rejected' AND once_key = 'decline'"
        ).fetchone() is None


def test_a_go_clears_the_approval_an_ok_would_ship(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    board.go(pr, "go-again")
    board.poll()
    assert board.state("42")["approved_head"] is None

    assert board.outcome(post_ok(board, pr)) == "rejected-ok-not-waiting"
    assert board.actions.fast_forwards == []
    assert board.state("42")["workflow_state"] == "building"
    assert [row["state"] for row in board.jobs("build")][-1] == "queued"


def test_a_re_review_clears_the_approval_an_ok_would_ship(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    board.verdict = board.verdict.__class__(False, "a hand-edited hunk")
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))
    board.poll()
    assert board.state("42")["workflow_state"] == "review"

    assert board.outcome(post_ok(board, pr)) == "rejected-ok-not-waiting"
    assert board.actions.fast_forwards == []


@pytest.mark.parametrize(("older_number", "younger_number"), [("2", "1"), ("1", "2")])
def test_oks_in_one_poll_ship_the_oldest_approval_first(
    tmp_path: Path, older_number: str, younger_number: str
) -> None:
    board = after_board(tmp_path)
    older = board.open(older_number, sha(int(older_number)))
    younger = board.open(younger_number, sha(int(younger_number)))
    for pr in (older, younger):
        board.go(pr, "go-" + pr.number)
    board.poll()
    for _ in (older, younger):
        board.finish("claude")
    for pr in (older, younger):
        board.ready(pr, pr.head)
    board.poll()
    for _ in (older, younger):
        board.finish("codex")
    for pr in (older, younger):
        board.approve(pr)
    for pr in (older, younger):
        board.post(
            pr,
            "ok-" + pr.number,
            "<!-- orch:v1 kind=ok from=tracy-site role=approver head=" + pr.head + " -->",
            "tracy-login",
        )
    board.poll()
    assert board.actions.fast_forwards == [("main", older.head)]
    assert board.outcome("ok-" + younger.number) is None

    board.poll()
    assert board.actions.fast_forwards == [("main", older.head), ("main", younger.head)]


def test_an_ok_waits_its_turn_behind_an_older_approval(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    older = board.open("1", sha(1))
    board.build_and_approve(older, mergeable=None)
    pr = board.open("2", sha(2))
    board.build_and_approve(pr)

    ok = post_ok(board, pr)
    assert board.outcome(ok) is None
    assert board.actions.fast_forwards == []

    older.closed = True
    board.poll()
    assert board.state("1")["workflow_state"] == "abandoned"
    board.poll()
    assert board.outcome(ok) == "shipped"
    assert board.actions.fast_forwards == [("main", sha(2))]


@pytest.mark.parametrize("early_ci", ["success", "pending", "failure"])
@pytest.mark.parametrize(
    ("mergeable", "state"), [(False, "dirty"), (True, "behind"), (None, "unknown")]
)
def test_an_ok_while_the_pr_cannot_merge_waits_for_the_update(
    tmp_path: Path, mergeable: bool | None, state: str, early_ci: str
) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    pr.mergeable, pr.mergeable_state = mergeable, state
    pr.ci[sha(1)] = early_ci

    early = post_ok(board, pr, "ok-before-update")
    assert board.outcome(early) is None
    assert board.actions.fast_forwards == []

    pr.conflict()
    board.poll()
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))
    board.poll()
    assert board.state("42")["approved_head"] == sha(2)
    assert board.outcome(early) == "refused-ok-head-moved"

    assert board.outcome(post_ok(board, pr, "ok-after-update")) == "shipped"
    assert board.actions.fast_forwards == [("main", sha(2))]
    assert board.state("42")["workflow_state"] == "merged"


def _late_revise(board: Board, pr, comment_id: str = "late") -> None:
    body = VERDICT.format(round="1/3", head=pr.head, verdict="REVISE", risk="high")
    board.post(pr, comment_id, body, "codex-login")


@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_the_ok_an_after_wake_asks_for_ships_past_the_objection(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    _late_revise(board, pr)
    board.poll()
    board.poll()
    (wake,) = board.wakes("awaiting-ok")
    assert f"kind=ok from=tracy-site role=approver head={pr.head}" in wake["clears_with"]
    assert board.actions.fast_forwards == []

    post_ok(board, pr)
    board.poll()
    assert board.actions.fast_forwards == [("main", sha(1))]


@pytest.mark.job_bound
@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_an_after_ok_from_before_an_unregistered_objection_does_not_ship(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr, job = _in_review(board)
    approve = board.approve(pr)
    board.queue.finish(job.id, owner="codex", handoff_comment_id=approve, proof=Proof(CLAIM_PROOF))
    board.poll()
    pr.mergeable, pr.mergeable_state = None, None
    post_ok(board, pr)
    _late_revise(board, pr)
    board.poll()
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(3):
        board.poll()

    assert board.actions.fast_forwards == []
    assert len(board.wakes("awaiting-ok")) == 1


@pytest.mark.job_bound
@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_an_after_decline_counts_while_an_objection_stands(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr, job = _in_review(board)
    approve = board.approve(pr)
    board.queue.finish(job.id, owner="codex", handoff_comment_id=approve, proof=Proof(CLAIM_PROOF))
    board.poll()
    _late_revise(board, pr)
    board.poll()
    board.post(pr, "no", f"<!-- orch:v1 kind=decline from=tracy-site role=approver head={pr.head} -->\nNo.", "tracy-login")
    board.poll()

    assert board.outcome("no") == "queued-decline-fix"
    assert board.state("42")["workflow_state"] == "fixing"
    assert board.actions.fast_forwards == []


@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_an_after_decline_counts_past_a_second_approve(tmp_path: Path) -> None:
    board = after_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    _late_revise(board, pr)
    board.poll()
    board.approve(pr, "2/3")
    board.poll()
    board.post(pr, "no", f"<!-- orch:v1 kind=decline from=tracy-site role=approver head={pr.head} -->\nNo.", "tracy-login")
    for _ in range(2):
        board.poll()

    assert board.outcome("no") == "queued-decline-fix"
    assert board.actions.fast_forwards == []
