"""#2400: a finished update's ready that waits on CI past
UPDATE_CI_WAIT_SECONDS raises one needs-attention row and one Grok wake."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.dispatch.constants import UPDATE_CI_WAIT_REASON, UPDATE_CI_WAIT_SECONDS
from lib.dispatch.types import CIResult
from tests.merge_queue_support import Board, sha


pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")
PENDING = CIResult("pending", pending=("pytest", "check-config"))


def attention(board: Board) -> list[str]:
    with board.queue.connect() as connection:
        return [
            str(row["detail"])
            for row in connection.execute(
                "SELECT detail FROM needs_attention WHERE ticket_id = '42' AND reason = ?",
                (UPDATE_CI_WAIT_REASON,),
            )
        ]


def waiting_update(tmp_path: Path) -> tuple[Board, object, str]:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    job = board.claim("claude")
    pr.push(sha(2))
    pr.ci[sha(2)] = PENDING
    ready = board.ready(pr, sha(2))
    board.queue.finish(job.id, owner="claude", handoff_comment_id=ready)
    board.poll()
    assert board.outcome(ready) is None
    assert board.state("42")["workflow_state"] == "updating"
    return board, pr, ready


def at(board: Board, ready: str, waited: float) -> None:
    posted = next(c for c in board.pr("42").comments if c.id == ready).created_at
    board.now[0] = posted + waited - 1


def test_a_wait_below_the_limit_raises_nothing(tmp_path: Path) -> None:
    board, _pr, ready = waiting_update(tmp_path)
    at(board, ready, UPDATE_CI_WAIT_SECONDS - 1)
    board.poll()

    assert board.outcome(ready) is None
    assert attention(board) == []
    assert board.wakes(UPDATE_CI_WAIT_REASON) == []


def test_a_wait_past_the_limit_raises_one_row_and_one_wake(tmp_path: Path) -> None:
    board, pr, ready = waiting_update(tmp_path)
    at(board, ready, UPDATE_CI_WAIT_SECONDS + 1)
    for _ in range(3):
        board.poll()

    assert board.outcome(ready) is None
    [row] = attention(board)
    [wake] = board.jobs(UPDATE_CI_WAIT_REASON)
    detail = json.loads(wake["detail"])["detail"]
    for text in (row, detail):
        assert sha(2) in text
        assert "pytest" in text and "check-config" in text
    assert wake["head"] == sha(2)
    assert wake["source_comment_id"] == ready

    row = board.state("42")
    assert (row["workflow_state"], row["update_failures"], row["stuck"]) == ("updating", 0, 0)


@pytest.mark.parametrize(("ci", "settled"), [("success", "merged"), ("failure", "fixing")])
def test_the_row_clears_once_the_update_settles(tmp_path: Path, ci: str, settled: str) -> None:
    board, pr, ready = waiting_update(tmp_path)
    at(board, ready, UPDATE_CI_WAIT_SECONDS + 1)
    board.poll()
    assert len(attention(board)) == 1

    pr.ci[sha(2)] = ci
    for _ in range(3):
        board.poll()
    assert board.state("42")["workflow_state"] == settled
    assert attention(board) == []
    assert len(board.wakes(UPDATE_CI_WAIT_REASON)) == 1


def test_a_running_update_job_raises_nothing(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    board.claim("claude")
    pr.push(sha(2))
    pr.ci[sha(2)] = PENDING
    ready = board.ready(pr, sha(2))
    board.poll()
    at(board, ready, UPDATE_CI_WAIT_SECONDS + 1)
    board.poll()

    assert attention(board) == []
    assert board.wakes(UPDATE_CI_WAIT_REASON) == []
