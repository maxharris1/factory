import re

import pytest

from tests.merge_queue_support import Board, sha




@pytest.mark.parametrize(
    ("finish_line", "shipped_state"), [("ready-for-review", "handed-off"), ("merge", "merge-queue")]
)
def test_ready_after_handoff_skips_only_the_approved_commit(tmp_path, finish_line, shipped_state):
    board = Board(tmp_path, finish_line=finish_line)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    assert board.state("42")["workflow_state"] == shipped_state

    same = board.ready(pr, sha(1), "ready-again")
    board.now[0] += 1000
    board.poll()
    assert board.outcome(same) == "ready-already-shipped"
    assert len(board.jobs("review")) == 1

    board.actions.patch_ids = {sha(1): "a" * 40, sha(2): "a" * 40}
    pr.push(sha(2))
    assert board.dispatcher._approval_covers(board.snapshot(pr), sha(1), sha(2))
    equal_patch = board.ready(pr, sha(2))
    board.now[0] += 1000
    board.poll()
    assert board.outcome(equal_patch) == "queued-review"
    assert board.state("42")["workflow_state"] == "review"
    assert len(board.jobs("review")) == 2


