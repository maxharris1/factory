from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.constants import PRE_READY_WAITING, UPDATE_CI_WAIT_SECONDS
from lib.dispatch.ship import ReviewShipper
from lib.dispatch.types import ACTIONS_READ_MISSING, CIResult, TrackedTicket
from lib.factory_md import HoldConfig
from lib.hook_t8 import T8Hook
from lib.queue import (
    LOCAL_GATE_PASSED,
    PRE_READY_DEFERRED,
    PRE_READY_FAILED,
    PRE_READY_PASSED,
    PRE_READY_UNAVAILABLE,
)
from lib.update_check import UpdateClass
from tests.merge_queue_support import PR, Board, sha
from tests.test_dispatcher import setup
from tests.test_local_gate_unavailable import _wait
from tests.test_merge_queue_gate import post_ok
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
    tmp_path: Path, ci: CIResult, *, verdict: UpdateClass = CLEAN, ship: str = "handoff", **factory
) -> tuple[Board, PR, str]:
    board = deferral_board(tmp_path, ship=ship)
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


def deferred_build(tmp_path: Path, ci: CIResult, **options) -> tuple[Board, PR, str]:
    """A PR at review whose build left its check to CI."""
    board = deferral_board(tmp_path, ship="merge", **options)
    board.factory = replace(board.factory, pre_ready=MAKE_CHECK)
    pr = board.open("42", sha(1))
    pr.ci[sha(1)] = ci
    board.go(pr, "go")
    board.poll()
    job_id, _ready = _hand_over(board, pr, sha(1), "r1", PRE_READY_DEFERRED)
    board.poll()
    board.finish("codex")
    return board, pr, job_id


def ci_wait_ends_between_reads(board: Board, monkeypatch: pytest.MonkeyPatch, job_id: str) -> None:
    """The first look at the deferral falls inside UPDATE_CI_WAIT_SECONDS, every later one past it."""
    with board.queue.connect() as connection:
        deferred_at = connection.execute(
            "SELECT recorded_at FROM job_events WHERE job_id = ? AND event = ?", (job_id, PRE_READY_DEFERRED)
        ).fetchone()[0]
    look, looks = board.dispatcher._deferred_pre_ready, []

    def crossing(ticket: TrackedTicket, comment_id: str, head: str):
        looks.append(head)
        board.now[0] = deferred_at + UPDATE_CI_WAIT_SECONDS + (-0.5 if len(looks) == 1 else 0.5)
        return look(ticket, comment_id, head)

    monkeypatch.setattr(board.dispatcher, "_deferred_pre_ready", crossing)


@pytest.fixture
def previewed(tmp_path: Path) -> tuple[Board, PR, str]:
    """A clean deferred update CI proved, now waiting for the approver's ok."""
    board, pr, job_id = deferred_update(tmp_path, GREEN, ship="after:tracy-site")
    board.dispatcher.trusted_logins["github"]["tracy-login"] = {"tracy-site"}
    hook = T8Hook(ReviewShipper(board.dispatcher, board))
    hook.initialize(board.dispatcher)
    board.dispatcher.hooks = (hook,)
    shipped = board.actions.fast_forwards
    board.actions.branch_tip = lambda ticket, branch: shipped[-1][1] if shipped else sha(0)
    assert board.state("42")["workflow_state"] == "waiting-external"
    return board, pr, job_id


def test_an_ok_ships_a_deferral_ci_proves(previewed: tuple[Board, PR, str]) -> None:
    board, pr, job_id = previewed
    assert board.outcome(post_ok(board, pr)) == "shipped"
    assert board.actions.fast_forwards == [("main", sha(2))]
    assert events(board, job_id) == [PRE_READY_DEFERRED]


def test_an_ok_waits_for_ci_of_its_own_to_turn_green(previewed: tuple[Board, PR, str]) -> None:
    board, pr, _job_id = previewed
    pr.ci[sha(2)] = NOT_OWN
    ok = post_ok(board, pr)
    assert (board.outcome(ok), board.actions.fast_forwards) == (None, [])

    pr.ci[sha(2)] = GREEN
    board.poll()
    assert (board.outcome(ok), board.actions.fast_forwards) == ("shipped", [("main", sha(2))])


def test_an_ok_waits_for_the_local_run_ci_cannot_replace(previewed: tuple[Board, PR, str]) -> None:
    board, pr, job_id = previewed
    pr.ci[sha(2)] = replace(GREEN, observation_complete=False)
    ok = post_ok(board, pr)
    assert (board.outcome(ok), board.actions.fast_forwards) == (None, [])
    assert events(board, job_id) == [PRE_READY_DEFERRED, PRE_READY_UNAVAILABLE]

    assert _retry(board, "passed") == [("pre_ready", sha(2))]
    board.poll()
    assert (board.outcome(ok), board.actions.fast_forwards) == ("shipped", [("main", sha(2))])


def test_an_ok_never_ships_a_deferred_check_that_then_failed(previewed: tuple[Board, PR, str]) -> None:
    board, pr, job_id = previewed
    board.queue.record_head_check(
        job_id, event=PRE_READY_FAILED, comment_id="r2", head=sha(2), reason="pre_ready failed: exit 1"
    )
    post_ok(board, pr)
    for _ in range(3):
        board.poll()
    assert board.actions.fast_forwards == []
    assert [job["head"] for job in board.jobs("fix")] == [sha(2)]


def test_green_ci_on_another_base_never_ships_a_deferral(tmp_path: Path) -> None:
    board, pr, _job_id = deferred_build(tmp_path, NOT_OWN, finish_line="handoff")
    approve = board.approve(pr)
    fresh_ticket = board.fresh_ticket
    board.fresh_ticket = lambda ref: replace(fresh_ticket(ref), pr_base="other", ci={sha(1): GREEN})
    for _ in range(2):
        board.poll()
    assert (board.outcome(approve), board.actions.merges) == (None, [])

    board.fresh_ticket = fresh_ticket
    pr.ci[sha(1)] = GREEN
    board.poll()
    assert (board.outcome(approve), board.actions.merges) == ("merged", [(True, sha(1))])


def test_the_queue_never_merges_a_deferral_whose_ci_wait_ends_mid_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board, pr, job_id = deferred_build(tmp_path, GREEN)
    pr.mergeable = None
    board.approve(pr)
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    pr.mergeable, pr.ci[sha(1)] = True, NOT_OWN
    ci_wait_ends_between_reads(board, monkeypatch, job_id)

    for _ in range(3):
        board.poll()
    assert board.actions.merges == []
    assert events(board, job_id) == [PRE_READY_DEFERRED, PRE_READY_UNAVAILABLE]

    assert _retry(board, "passed") == [("pre_ready", sha(1))]
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_an_update_whose_ci_wait_ends_mid_check_carries_no_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board, _pr, job_id = deferred_update(tmp_path, NOT_OWN)
    ci_wait_ends_between_reads(board, monkeypatch, job_id)
    assert_waits_for_a_local_run(board, job_id)


@pytest.mark.parametrize("ship", ["merge", "handoff"])
def test_a_ship_retry_waits_for_the_deferral(tmp_path: Path, ship: str) -> None:
    board, pr, _job_id = deferred_build(tmp_path, GREEN, finish_line="handoff")
    board.factory = replace(board.factory, ship=ship)
    write = "merge" if ship == "merge" else "handoff"
    real, calls = getattr(board.actions, write), []

    def fails_once(ticket: TrackedTicket, *args, **kwargs):
        calls.append(ticket.current_head)
        if len(calls) == 1:
            raise RuntimeError("GitHub is away")
        return real(ticket, *args, **kwargs)

    setattr(board.actions, write, fails_once)
    approve = board.approve(pr)
    board.poll()
    assert calls == [sha(1)]
    with board.queue.connect() as connection:
        connection.execute("UPDATE ship_intents SET redrive = 'eligible' WHERE comment_id = ?", (approve,))

    pr.ci[sha(1)] = NOT_OWN
    for _ in range(2):
        board.poll()
    assert calls == [sha(1)]

    pr.ci[sha(1)] = GREEN
    board.poll()
    assert calls == [sha(1), sha(1)]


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


def orphaned_deferred_update(
    tmp_path: Path, ci: CIResult, *, verdict: UpdateClass = CLEAN, deferred_at: str = sha(2),
    ship: str = "handoff", **factory
) -> tuple[Board, str]:
    board = deferral_board(tmp_path, ship=ship)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    board.factory = replace(board.factory, pre_ready=MAKE_CHECK, **factory)
    board.verdict = verdict
    job = board.claim("claude")
    assert job.request.action == "update-from-main"
    pr.push(sha(2))
    pr.ci[sha(2)] = ci
    board.queue.record_head_check(
        job.id, event=PRE_READY_DEFERRED, comment_id="r2", head=deferred_at, reason="deferred to GitHub CI"
    )
    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)
    return board, job.id


def assert_one_fix(board: Board, instruction: str) -> None:
    for _ in range(3):
        board.poll()
    [fix] = board.jobs("fix")
    assert fix["head"] == sha(2)
    assert instruction in json.loads(fix["detail"])["instruction"]
    assert board.state("42")["workflow_state"] == "fixing"
    assert board.actions.merges == []


NEVER_PASSED = "its pre_ready check never passed at that head"
CI_FAILED = f"CI failed on {sha(2)}"


@pytest.mark.parametrize("ci, instruction", [
    (GREEN, None),
    (FAILED, CI_FAILED),
    (read_ci("failure", row(), CANCELLED), CI_FAILED),
    (NOT_OWN, NEVER_PASSED),
    (read_ci("success", SKIPPED), NEVER_PASSED),
    (CIResult("not-run", reported=False), NEVER_PASSED),
    (replace(GREEN, observation_complete=False), NEVER_PASSED),
], ids=["green", "failed", "cancelled", "success of another run", "skipped", "not run", "short read"])
def test_an_orphaned_deferred_update_carries_only_on_green_ci(
    tmp_path: Path, ci: CIResult, instruction: str | None
) -> None:
    board, _job_id = orphaned_deferred_update(tmp_path, ci)
    if instruction is not None:
        assert_one_fix(board, instruction)
        return
    for _ in range(3):
        board.poll()
    assert board.jobs("fix") == []
    assert board.classified == [("owner/repo", "main", sha(1), sha(2))]
    assert board.actions.merges == [(True, sha(2))]


@pytest.mark.parametrize("ci", [RUNNING, MISSING], ids=["running", "missing"])
def test_an_orphaned_deferred_update_waits_for_ci(tmp_path: Path, ci: CIResult) -> None:
    board, _job_id = orphaned_deferred_update(tmp_path, ci)
    for _ in range(3):
        board.poll()
    assert board.jobs("fix") == []
    assert (board.state("42")["workflow_state"], board.state("42")["approved_head"]) == ("merge-queue", sha(1))
    assert board.actions.merges == []

    board.pr("42").ci[sha(2)] = GREEN
    for _ in range(2):
        board.poll()
    assert board.actions.merges == [(True, sha(2))]


@pytest.mark.parametrize("verdict, factory", [
    (UpdateClass(True, "each hunk took one side"), {}),
    (UpdateClass(False, "edits outside conflict resolution"), {}),
    (CLEAN, {"ci_branches": ("release",), "ci_local_gate": MAKE_CHECK}),
], ids=["conflict resolution", "nontrivial", "no-CI base"])
def test_an_orphaned_deferral_on_a_conflicted_merge_or_no_ci_base_runs_the_check(
    tmp_path: Path, verdict: UpdateClass, factory: dict[str, object]
) -> None:
    board, job_id = orphaned_deferred_update(tmp_path, GREEN, verdict=verdict, **factory)
    board.queue.record_head_check(job_id, event=LOCAL_GATE_PASSED, comment_id="r2", head=sha(2))
    assert_one_fix(board, NEVER_PASSED)


@pytest.mark.parametrize("event, instruction", [
    (PRE_READY_UNAVAILABLE, NEVER_PASSED),
    (PRE_READY_FAILED, "its pre_ready check failed"),
])
def test_an_orphaned_deferral_yields_to_a_later_result(
    tmp_path: Path, event: str, instruction: str
) -> None:
    board, job_id = orphaned_deferred_update(tmp_path, GREEN)
    board.queue.record_head_check(job_id, event=event, comment_id="r2", head=sha(2))
    assert_one_fix(board, instruction)


def test_an_orphaned_deferral_at_another_head_counts_for_nothing(tmp_path: Path) -> None:
    board, _job_id = orphaned_deferred_update(tmp_path, GREEN, deferred_at=sha(3))
    assert_one_fix(board, NEVER_PASSED)


VENDOR_ONLY = read_ci("success", SKIPPED, row(name="vendor", own_run=False))


def carried_orphan(tmp_path: Path, *, ship: str = "handoff", **factory) -> tuple[Board, str]:
    """An orphaned deferred update whose approval carried on green CI, its merge put off."""
    board, job_id = orphaned_deferred_update(tmp_path, GREEN, ship=ship, **factory)
    board.actions.base_error = OSError("temporary compare failure")
    board.poll()
    assert board.state("42")["approved_head"] == sha(2)
    assert board.actions.merges == []
    board.actions.base_error = None
    return board, job_id


@pytest.mark.parametrize("ci", [
    VENDOR_ONLY,
    read_ci("success", SKIPPED),
    replace(GREEN, observation_complete=False),
], ids=["only a vendor check passed", "skipped", "short read"])
def test_a_carried_orphan_retry_runs_the_check_ci_no_longer_proves(tmp_path: Path, ci: CIResult) -> None:
    board, _job_id = carried_orphan(tmp_path)
    board.pr("42").ci[sha(2)] = ci
    assert_one_fix(board, NEVER_PASSED)


def test_a_carried_orphan_retry_waits_for_ci_of_its_own(tmp_path: Path) -> None:
    board, _job_id = carried_orphan(tmp_path)
    board.pr("42").ci[sha(2)] = NOT_OWN
    for _ in range(3):
        board.poll()
    assert board.jobs("fix") == []
    assert board.state("42")["approved_head"] == sha(2)
    assert board.actions.merges == []

    board.now[0] += UPDATE_CI_WAIT_SECONDS
    assert_one_fix(board, NEVER_PASSED)


def test_a_carried_orphan_retry_merges_on_green_ci(tmp_path: Path) -> None:
    board, _job_id = carried_orphan(tmp_path)
    board.poll()
    assert board.jobs("fix") == []
    assert board.actions.merges == [(True, sha(2))]


def test_a_carried_orphan_retry_merges_once_the_check_passed(tmp_path: Path) -> None:
    board, job_id = carried_orphan(tmp_path)
    board.pr("42").ci[sha(2)] = VENDOR_ONLY
    board.queue.record_head_check(job_id, event=PRE_READY_PASSED, comment_id="r2", head=sha(2))
    board.poll()
    assert board.jobs("fix") == []
    assert board.actions.merges == [(True, sha(2))]


@pytest.mark.parametrize("event", [PRE_READY_UNAVAILABLE, PRE_READY_FAILED])
def test_a_carried_orphan_retry_yields_to_a_later_result(tmp_path: Path, event: str) -> None:
    board, job_id = carried_orphan(tmp_path)
    board.queue.record_head_check(job_id, event=event, comment_id="r2", head=sha(2))
    assert_one_fix(board, NEVER_PASSED if event == PRE_READY_UNAVAILABLE else "its pre_ready check failed")


def test_a_carried_orphan_on_hold_is_never_edited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board, _job_id = carried_orphan(tmp_path)
    board.pr("42").ci[sha(2)] = VENDOR_ONLY
    monkeypatch.setattr(board.dispatcher.holds, "in_play", lambda ticket, head: True)
    for _ in range(3):
        board.poll()
    assert board.jobs("fix") == []
    assert board.actions.merges == []


HOLD = HoldConfig(approver="grok-login")


def test_an_orphaned_deferral_on_hold_gets_its_fix_when_it_settles(tmp_path: Path) -> None:
    board, _job_id = orphaned_deferred_update(tmp_path, VENDOR_ONLY, hold=HOLD)
    board.pr("42").labels = ("factory:hold",)
    assert board.dispatcher.holds.in_play(board.snapshot(board.pr("42"), fresh=True), sha(2))
    assert_one_fix(board, NEVER_PASSED)


def test_a_carried_orphan_gets_its_fix_once_the_hold_clears(tmp_path: Path) -> None:
    board, _job_id = carried_orphan(tmp_path, hold=HOLD)
    pr = board.pr("42")
    pr.labels = ("factory:hold",)
    pr.ci[sha(2)] = VENDOR_ONLY
    for _ in range(3):
        board.poll()
    assert board.jobs("fix") == []
    assert board.state("42")["workflow_state"] == "merge-queue"

    pr.labels = ()
    assert_one_fix(board, NEVER_PASSED)


def test_an_ok_never_ships_a_carried_orphan_ci_no_longer_proves(tmp_path: Path) -> None:
    board, _job_id = carried_orphan(tmp_path, ship="after:tracy-site")
    board.dispatcher.trusted_logins["github"]["tracy-login"] = {"tracy-site"}
    hook = T8Hook(ReviewShipper(board.dispatcher, board))
    hook.initialize(board.dispatcher)
    board.dispatcher.hooks = (hook,)
    board.actions.branch_tip = lambda ticket, branch: sha(0)
    assert board.state("42")["workflow_state"] == "waiting-external"
    pr = board.pr("42")
    pr.ci[sha(2)] = NOT_OWN
    ok = post_ok(board, pr)
    assert (board.outcome(ok), board.actions.fast_forwards) == (None, [])
