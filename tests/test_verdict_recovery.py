"""An APPROVE that `orch job done` refused never approves, however its job ends."""

from pathlib import Path

import pytest

from lib.queue import MAX_INVALID_HANDOFFS, Job, Proof
from tests.merge_queue_support import PR, Board, sha
from tests.pool_helpers import CLAIM_PROOF
from tests.test_dispatcher import VERDICT

pytestmark = [pytest.mark.job_bound, pytest.mark.usefixtures("every_wake_reaches_grok")]
PROOF = Proof(CLAIM_PROOF)


def _in_review(board: Board) -> tuple[PR, Job]:
    pr = board.open("42", sha(1))
    board.go(pr, "go")
    board.poll()
    board.queue.finish(board.claim("claude").id, owner="claude", handoff_comment_id="r1")
    board.ready(pr, pr.head, "r1")
    board.poll()
    board.poll()
    return pr, board.claim("codex")


def _refuse(board: Board, job: Job, comment_id: str) -> None:
    board.queue.record_invalid_handoff(
        job.id, owner="codex", comment_id=comment_id, detail="names no ac-1", proof=PROOF
    )


@pytest.mark.parametrize("ends", ["no-handoff", "third-refusal", "timed-out"])
def test_a_refused_approve_is_not_adopted_when_its_job_fails(tmp_path: Path, ends: str) -> None:
    board = Board(tmp_path)
    pr, job = _in_review(board)
    refused = board.approve(pr)
    _refuse(board, job, refused)
    if ends == "third-refusal":
        for _ in range(MAX_INVALID_HANDOFFS - 1):
            _refuse(board, job, refused)
    elif ends == "timed-out":
        assert board.queue.mark_timed_out(job)
    else:
        board.queue.finish(job.id, owner="codex", handoff_comment_id=None, proof=PROOF)

    for _ in range(4):
        board.poll()

    assert board.actions.merges == []
    assert [row["state"] for row in board.jobs("review")] == ["failed", "queued"]

    retried = board.claim("codex")
    fixed = board.approve(pr, comment_id="approve-fixed")
    board.queue.finish(retried.id, owner="codex", handoff_comment_id=fixed, proof=PROOF)
    for _ in range(2):
        board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_a_comment_refused_once_and_then_accepted_still_approves(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr, job = _in_review(board)
    approve = board.approve(pr)
    _refuse(board, job, approve)
    board.queue.finish(job.id, owner="codex", handoff_comment_id=approve, proof=PROOF)

    for _ in range(2):
        board.poll()

    assert board.actions.merges == [(True, sha(1))]


@pytest.mark.parametrize(("verdict", "state"), [("REVISE", "fixing"), ("BLOCKED", "blocked")])
def test_a_refused_objection_still_counts_when_its_job_fails(tmp_path: Path, verdict: str, state: str) -> None:
    board = Board(tmp_path)
    pr, job = _in_review(board)
    body = VERDICT.format(round="1/3", head=pr.head, verdict=verdict, risk="high")
    board.post(pr, "objection", body, "codex-login")
    _refuse(board, job, "objection")
    assert board.queue.mark_timed_out(job)

    for _ in range(3):
        board.poll()

    assert board.state("42")["workflow_state"] == state
    assert [row["state"] for row in board.jobs("review")] == ["done"]
