from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.constants import PRE_READY_WAITING, UPDATE_CI_WAIT_SECONDS
from lib.dispatch.types import ACTIONS_READ_MISSING, CIResult
from lib.queue import LOCAL_GATE_PASSED, PRE_READY_DEFERRED, PRE_READY_PASSED, PRE_READY_UNAVAILABLE
from lib.update_check import UpdateClass
from tests.merge_queue_support import PR, Board, sha
from tests.test_dispatcher import setup
from tests.test_local_gate_unavailable import _wait
from tests.test_pre_ready_ci import CANCELLED, GREEN, SKIPPED, read_ci, row
from tests.test_pre_ready_t6 import _failed_build, _ready, _settle, _state, _with_pre_ready
from tests.test_unavailable_check_waits import MAKE_CHECK, _hand_over, _retry

CLEAN = UpdateClass(True, "clean merge of base", clean=True)
RUNNING = read_ci("pending", row(None))
MISSING = CIResult("pending", reported=False)
NOT_OWN = read_ci("success", row(own_run=False))
FAILED = read_ci("failure", row("failure"))
CARRIED = f"approval-carried:{sha(1)[:12]}->{sha(2)[:12]}"


def deferral_board(tmp_path: Path, **options) -> Board:
    """A Board whose cached polls, like GitHub's, never say which checks are the PR's own."""
    board = Board(tmp_path, **options)
    snapshot = board.snapshot

    def as_read(pr: PR, *, fresh: bool = False):
        ticket = replace(snapshot(pr, fresh=fresh), pr_base="main")
        if fresh:
            return ticket
        return replace(ticket, ci={
            head: replace(ci, checks=tuple(replace(item, own_run=False) for item in ci.checks))
            for head, ci in ticket.ci.items()
        })

    board.snapshot = as_read
    return board


def deferred_update(
    tmp_path: Path, ci: CIResult, *, verdict: UpdateClass = CLEAN, **factory
) -> tuple[Board, PR, str]:
    board = deferral_board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    board.factory = replace(board.factory, pre_ready=MAKE_CHECK, **factory)
    board.verdict = verdict
    job = board.claim("claude")
    assert job.request.action == "update-from-main"
    pr.push(sha(2))
    pr.ci[sha(2)] = ci
    ready = board.ready(pr, sha(2), "r2")
    board.queue.record_head_check(
        job.id, event=PRE_READY_DEFERRED, comment_id=ready, head=sha(2), reason="deferred to GitHub CI"
    )
    board.queue.finish(job.id, owner="claude", handoff_comment_id=ready)
    board.poll()
    return board, pr, job.id


def events(board: Board, job_id: str) -> list[str]:
    with board.queue.connect() as connection:
        return [
            item["event"] for item in connection.execute(
                "SELECT event FROM job_events WHERE job_id = ? AND event LIKE 'pre-ready-%' ORDER BY id",
                (job_id,),
            )
        ]


def assert_waits_for_a_local_run(board: Board, job_id: str) -> None:
    for _ in range(3):
        board.poll()
    assert events(board, job_id) == [PRE_READY_DEFERRED, PRE_READY_UNAVAILABLE]
    assert _wait(board.queue) == ("r2", PRE_READY_WAITING, ["check unavailable"])
    assert board.outcome("r2") is None
    assert board.state("42")["approved_head"] == sha(1)
    assert board.actions.merges == []


@pytest.mark.parametrize(
    "ci", [RUNNING, NOT_OWN, replace(GREEN, unsettled=("lint.yml (queued)",))],
    ids=["running", "success of another run", "a run to come"],
)
def test_pending_ci_holds_the_update(tmp_path: Path, ci: CIResult) -> None:
    board, pr, job_id = deferred_update(tmp_path, ci)
    board.poll()

    assert _wait(board.queue)[:2] == ("r2", "ci-pending")
    assert board.outcome("r2") is None
    assert (board.state("42")["workflow_state"], board.state("42")["approved_head"]) == ("updating", sha(1))
    assert board.actions.merges == []

    pr.ci[sha(2)] = GREEN
    board.poll()
    assert board.outcome("r2") == CARRIED
    assert events(board, job_id) == [PRE_READY_DEFERRED]


def test_missing_ci_within_the_wait_keeps_waiting(tmp_path: Path) -> None:
    board, _pr, job_id = deferred_update(tmp_path, MISSING)
    board.now[0] += UPDATE_CI_WAIT_SECONDS - 60
    board.poll()

    assert _wait(board.queue)[:2] == ("r2", "ci-pending")
    assert events(board, job_id) == [PRE_READY_DEFERRED]


def test_green_ci_carries_a_clean_deferred_update(tmp_path: Path) -> None:
    board, _pr, job_id = deferred_update(tmp_path, GREEN)
    for _ in range(3):
        board.poll()

    assert board.outcome("r2") == CARRIED
    assert board.actions.merges == [(True, sha(2))]
    assert events(board, job_id) == [PRE_READY_DEFERRED]


@pytest.mark.job_bound
def test_a_job_that_died_after_its_deferred_ready_settles_with_it(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    build = _failed_build(queue, refused=None)
    snapshot = _with_pre_ready(_ready("ready-1"))
    assert snapshot.current_head is not None
    queue.record_head_check(
        build.id, event=PRE_READY_DEFERRED, comment_id="ready-1", head=snapshot.current_head
    )

    _settle(dispatcher, snapshot)

    assert _state(queue, build.id) == ("done", "ready-1")


def test_failed_ci_queues_the_ci_fix(tmp_path: Path) -> None:
    board, _pr, job_id = deferred_update(tmp_path, FAILED)
    board.poll()

    assert board.outcome("r2") == "queued-ci-fix"
    assert [job["head"] for job in board.jobs("fix")] == [sha(2)]
    assert events(board, job_id) == [PRE_READY_DEFERRED]
    assert board.actions.merges == []


@pytest.mark.parametrize("ci, waited", [
    (MISSING, UPDATE_CI_WAIT_SECONDS),
    (NOT_OWN, UPDATE_CI_WAIT_SECONDS),
    (CIResult("not-run", reported=False), 0),
    (read_ci("failure", row(), CANCELLED), 0),
    (read_ci("pending", SKIPPED), 0),
    (replace(GREEN, observation_complete=False), 0),
    (replace(GREEN, unsettled=(ACTIONS_READ_MISSING,)), 0),
], ids=["missing", "no run of its own", "not run", "cancelled", "skipped", "short read", "runs forbidden"])
def test_ci_that_cannot_decide_runs_the_deferred_check(tmp_path: Path, ci: CIResult, waited: float) -> None:
    board, _pr, job_id = deferred_update(tmp_path, ci)
    board.now[0] += waited

    assert_waits_for_a_local_run(board, job_id)
    assert _retry(board, "unavailable") == [("pre_ready", sha(2))]


def test_a_failed_read_decides_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board, _pr, job_id = deferred_update(tmp_path, RUNNING)
    board.now[0] += UPDATE_CI_WAIT_SECONDS

    def unread(_ref):
        raise OSError("GitHub is away")

    monkeypatch.setattr(board, "fresh_ticket", unread)
    board.poll()

    assert events(board, job_id) == [PRE_READY_DEFERRED]
    assert board.outcome("r2") is None


@pytest.mark.parametrize("verdict, outcome", [
    (UpdateClass(True, "each hunk took one side"), CARRIED),
    (UpdateClass(False, "edits outside conflict resolution"), "queued-review"),
], ids=["conflict resolution", "nontrivial"])
def test_a_conflict_resolution_or_nontrivial_update_runs_the_deferred_check(
    tmp_path: Path, verdict: UpdateClass, outcome: str
) -> None:
    board, _pr, job_id = deferred_update(tmp_path, GREEN, verdict=verdict)
    assert_waits_for_a_local_run(board, job_id)

    assert _retry(board, "passed") == [("pre_ready", sha(2))]
    board.poll()
    assert board.outcome("r2") == outcome


def test_a_no_ci_base_never_honours_a_deferral(tmp_path: Path) -> None:
    board, _pr, job_id = deferred_update(tmp_path, GREEN, ci_branches=("release",), ci_local_gate=MAKE_CHECK)
    board.queue.record_head_check(job_id, event=LOCAL_GATE_PASSED, comment_id="r2", head=sha(2))
    assert_waits_for_a_local_run(board, job_id)

    assert _retry(board, "passed") == [("pre_ready", sha(2))]
    for _ in range(2):
        board.poll()
    assert board.actions.merges == [(True, sha(2))]


def test_a_deferral_never_ships_without_green_ci(tmp_path: Path) -> None:
    board = deferral_board(tmp_path, ship="merge")
    board.factory = replace(board.factory, pre_ready=MAKE_CHECK)
    pr = board.open("42", sha(1))
    pr.ci[sha(1)] = NOT_OWN
    board.go(pr, "go")
    board.poll()
    _hand_over(board, pr, sha(1), "r1", PRE_READY_DEFERRED)
    board.poll()
    board.finish("codex")
    approve = board.approve(pr)
    for _ in range(3):
        board.poll()
    assert board.outcome(approve) is None
    assert board.actions.merges == []

    unmet = {}
    for name, ci in {"pending": RUNNING, "failed": FAILED, "missing": MISSING, "green": GREEN}.items():
        pr.ci[sha(1)] = ci
        board.dispatcher._fresh_reads.clear()
        unmet[name] = board.dispatcher._pre_ready_unmet(board.snapshot(pr), sha(1))
    assert unmet == {"pending": True, "failed": True, "missing": True, "green": False}

    for _ in range(2):
        board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_a_normal_build_ready_is_unchanged(tmp_path: Path) -> None:
    board = deferral_board(tmp_path)
    board.factory = replace(board.factory, pre_ready=MAKE_CHECK)
    pr = board.open("42", sha(1))
    board.go(pr, "go")
    board.poll()
    job_id, ready = _hand_over(board, pr, sha(1), "r1", PRE_READY_UNAVAILABLE)
    board.poll()
    assert _wait(board.queue)[:2] == (ready, PRE_READY_WAITING)

    _retry(board, "passed")
    board.poll()
    assert board.outcome(ready) == "queued-review"
    assert PRE_READY_DEFERRED not in events(board, job_id)
    assert events(board, job_id)[-1] == PRE_READY_PASSED
