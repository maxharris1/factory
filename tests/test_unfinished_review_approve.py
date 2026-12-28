"""An APPROVE counts only through its review job's own `orch job done`."""

from pathlib import Path

import pytest

from lib.handoff_check import turned_down
from lib.queue import Proof
from tests.merge_queue_support import Board, sha
from tests.pool_helpers import CLAIM_PROOF

pytestmark = [pytest.mark.job_bound, pytest.mark.usefixtures("every_wake_reaches_grok")]
PROOF = Proof(CLAIM_PROOF)


def _in_review(board: Board):
    pr = board.open("42", sha(1))
    board.go(pr, "go")
    board.poll()
    board.queue.finish(board.claim("claude").id, owner="claude", handoff_comment_id="r1")
    board.ready(pr, pr.head, "r1")
    board.poll()
    board.poll()
    return pr, board.claim("codex")


@pytest.mark.parametrize("seen_while_running", [True, False])
def test_an_approve_whose_job_never_finished_is_reviewed_again(
    tmp_path: Path, seen_while_running: bool
) -> None:
    """No refusal is on record: `done` never ran, or a restore lost the event."""
    board = Board(tmp_path)
    pr, job = _in_review(board)
    board.approve(pr)
    if seen_while_running:
        board.poll()
    assert board.queue.mark_timed_out(job)
    for _ in range(4):
        board.poll()

    assert board.actions.merges == []
    assert [row["state"] for row in board.jobs("review")] == ["failed", "queued"]

    retried = board.claim("codex")
    again = board.approve(pr, comment_id="approve-again")
    board.queue.finish(retried.id, owner="codex", handoff_comment_id=again, proof=PROOF)
    for _ in range(2):
        board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_a_revise_whose_job_never_finished_still_counts(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr, job = _in_review(board)
    board.revise(pr, "1/3")
    assert board.queue.mark_timed_out(job)
    for _ in range(3):
        board.poll()

    assert [row["state"] for row in board.jobs("review")] == ["done"]
    assert board.state("42")["workflow_state"] == "fixing"


def test_the_next_review_cannot_hand_in_the_approve_of_the_unfinished_one(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr, job = _in_review(board)
    old = board.approve(pr)
    board.poll()
    with board.queue.connect() as connection:
        assert turned_down(connection, job, old) is None
    assert board.queue.mark_timed_out(job)
    for _ in range(3):
        board.poll()

    retried = board.claim("codex")
    again = board.approve(pr, comment_id="approve-again")
    board.poll()
    with board.queue.connect() as connection:
        assert "post a new verdict" in (turned_down(connection, retried, old) or "")
        assert turned_down(connection, retried, again) is None
