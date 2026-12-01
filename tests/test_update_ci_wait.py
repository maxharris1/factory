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


def ci_wait(board: Board):
    with board.queue.connect() as connection:
        return connection.execute("SELECT * FROM ci_waits WHERE ticket_id = '42'").fetchone()


def at(board: Board, waited: float) -> None:
    board.now[0] = float(ci_wait(board)["since"]) + waited - 1


def test_a_wait_below_the_limit_raises_nothing(tmp_path: Path) -> None:
    board, _pr, ready = waiting_update(tmp_path)
    at(board, UPDATE_CI_WAIT_SECONDS - 1)
    board.poll()

    assert board.outcome(ready) is None
    assert attention(board) == []
    assert board.wakes(UPDATE_CI_WAIT_REASON) == []


def test_a_wait_past_the_limit_raises_one_row_and_one_wake(tmp_path: Path) -> None:
    board, pr, ready = waiting_update(tmp_path)
    at(board, UPDATE_CI_WAIT_SECONDS + 1)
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
    at(board, UPDATE_CI_WAIT_SECONDS + 1)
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
    at(board, UPDATE_CI_WAIT_SECONDS + 1)
    board.poll()

    assert board.outcome(ready) is None
    assert attention(board) == []
    assert board.wakes(UPDATE_CI_WAIT_REASON) == []


def test_a_wait_on_mergeability_does_not_count_toward_the_limit(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    job = board.claim("claude")
    pr.push(sha(2))
    pr.mergeable, pr.mergeable_state = None, None
    ready = board.ready(pr, sha(2))
    board.queue.finish(job.id, owner="claude", handoff_comment_id=ready)
    board.poll()
    board.now[0] += UPDATE_CI_WAIT_SECONDS + 1
    board.poll()
    assert board.outcome(ready) is None
    assert ci_wait(board) is None

    pr.mergeable, pr.mergeable_state = True, "clean"
    pr.ci[sha(2)] = PENDING
    board.poll()
    assert ci_wait(board)["reason"] == "ci-pending"
    assert attention(board) == []
    assert board.wakes(UPDATE_CI_WAIT_REASON) == []

    at(board, UPDATE_CI_WAIT_SECONDS - 1)
    board.poll()
    assert attention(board) == []
    assert board.wakes(UPDATE_CI_WAIT_REASON) == []

    at(board, UPDATE_CI_WAIT_SECONDS)
    board.poll()
    assert len(attention(board)) == 1
    assert len(board.wakes(UPDATE_CI_WAIT_REASON)) == 1


def test_a_superseded_update_raises_nothing_while_its_retry_runs(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    first = board.claim("claude")
    board.ready(pr, sha(1), "first-old-ready")
    board.poll()
    board.queue.finish(first.id, owner="claude", handoff_comment_id="first-late-ready")
    board.poll()
    board.claim("claude")
    pr.push(sha(2))
    pr.ci[sha(2)] = PENDING
    ready = board.ready(pr, sha(2), "first-late-ready")
    board.poll()
    at(board, UPDATE_CI_WAIT_SECONDS + 1)
    board.poll()

    states = [job["state"] for job in board.jobs("update-from-main")]
    assert states == ["done", "running"]
    assert board.outcome(ready) is None
    assert attention(board) == []
    assert board.wakes(UPDATE_CI_WAIT_REASON) == []


def test_the_current_ready_alarms_beside_a_superseded_ready_on_the_same_head(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    first = board.claim("claude")
    board.ready(pr, sha(1), "first-old-ready")
    board.poll()
    board.queue.finish(first.id, owner="claude", handoff_comment_id="first-late-ready")
    board.poll()
    retry = board.claim("claude")
    pr.push(sha(2))
    pr.ci[sha(2)] = PENDING
    board.ready(pr, sha(2), "first-late-ready")
    board.poll()
    ready = board.ready(pr, sha(2), "retry-ready")
    board.queue.finish(retry.id, owner="claude", handoff_comment_id=ready)
    board.poll()
    assert (ci_wait(board)["comment_id"], ci_wait(board)["head"]) == (ready, sha(2))

    board.now[0] += UPDATE_CI_WAIT_SECONDS + 1
    for _ in range(3):
        board.poll()

    assert board.state("42")["workflow_state"] == "updating"
    assert len(attention(board)) == 1
    [wake] = board.jobs(UPDATE_CI_WAIT_REASON)
    assert (wake["source_comment_id"], wake["head"]) == (ready, sha(2))
