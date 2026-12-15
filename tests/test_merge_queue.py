"""#130: a finish_line: merge ticket stays watched after APPROVE until its
PR merges or closes, and the poller merges approved PRs one at a time,
oldest approval first."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.device_pool import DevicePool
from lib.dispatch.constants import STOPPED_POLL_SECONDS, UPDATE_READY_GRACE_SECONDS
from lib.dispatch.types import CIChange, CIResult
from lib.dispatcher import Dispatcher, ShipError
from lib.factory_md import HoldConfig
from lib.queue import retire_requeued
from lib.update_check import UpdateClass
from tests.merge_queue_support import Board, sha
from tests.test_ready_ci_gate import NO_CI_BASE, ci_events, on_base
from tests.test_remote_start import config_of, machines_file


pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")


def test_approve_on_a_handoff_repo_enters_the_merge_queue_and_merges(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    approve = board.build_and_approve(pr, mergeable=None)

    assert board.outcome(approve) == "merge-queue"
    row = board.state("42")
    assert row["workflow_state"] == "merge-queue"
    assert row["approved_head"] == sha(1)
    assert row["approve_comment_id"] == approve
    assert board.actions.handoffs == [sha(1)]
    assert board.actions.merges == []
    assert board.wakes("done") == []
    assert board.actions.states[-1] == "merge-queue"

    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()

    assert board.actions.merges == [(True, sha(1))]
    assert board.state("42")["workflow_state"] == "merged"
    assert board.actions.states[-1] == "merged"
    [wake] = board.wakes("done")
    assert wake["outcome"] == "merged"


def test_an_approval_on_a_base_ci_never_runs_on_merges_through_the_queue(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    on_base(board, NO_CI_BASE)
    pr = board.open("42", sha(1))
    pr.ci[sha(1)] = "pending"
    approve = board.build_and_approve(pr, mergeable=None)
    assert board.outcome(approve) == "merge-queue"

    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()

    assert board.actions.merges == [(True, sha(1))]
    assert board.state("42")["workflow_state"] == "merged"


def test_a_watched_ticket_is_polled_every_cycle(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    for _ in range(3):
        board.poll()
        assert [ref.ticket_id for ref in board.last_refs] == ["42"]
    assert board.state("42")["workflow_state"] == "merge-queue"


def test_no_merge_while_ci_is_not_green_or_the_approval_does_not_cover(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)

    pr.mergeable, pr.mergeable_state = True, "clean"
    pr.ci[sha(1)] = "pending"
    board.poll()
    pr.ci[sha(1)] = "failure"
    board.poll()
    assert board.actions.merges == []

    pr.push(sha(2))
    board.poll()
    assert board.actions.merges == []
    assert board.state("42")["workflow_state"] == "merge-queue"


def test_merges_are_serialized_oldest_approval_first(tmp_path: Path) -> None:
    board = Board(tmp_path)
    older = board.open("50", sha(5))
    younger = board.open("43", sha(3))
    board.build_and_approve(older, mergeable=None)
    board.build_and_approve(younger, mergeable=None)
    assert board.state("50")["approved_at"] < board.state("43")["approved_at"]

    for pr in (older, younger):
        pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    assert board.actions.merges == [(True, sha(5))]
    assert board.state("43")["workflow_state"] == "merge-queue"

    board.poll()
    assert board.actions.merges == [(True, sha(5)), (True, sha(3))]
    assert board.state("43")["workflow_state"] == "merged"


def test_only_the_queue_head_is_read_fresh(tmp_path: Path) -> None:
    board = Board(tmp_path)
    first = board.open("1", sha(1))
    second = board.open("2", sha(2))
    board.build_and_approve(first, mergeable=None)
    board.build_and_approve(second, mergeable=None)
    board.fresh_reads.clear()
    board.poll()
    assert board.fresh_reads == ["1"]


def test_queues_in_two_repos_each_merge_in_the_same_cycle(tmp_path: Path) -> None:
    board = Board(tmp_path)
    one = board.open("1", sha(1), repo="owner/one")
    two = board.open("2", sha(2), repo="owner/two")
    board.build_and_approve(one, mergeable=None)
    board.build_and_approve(two, mergeable=None)
    for pr in (one, two):
        pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    assert sorted(board.actions.merges) == [(True, sha(1)), (True, sha(2))]


def test_ship_merge_merges_through_the_queue_in_the_approve_poll(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="merge", finish_line=None)
    assert board.factory.finish_line == "merge"
    pr = board.open("42", sha(1))
    approve = board.build_and_approve(pr)
    assert board.outcome(approve) == "merge-queue"
    assert board.actions.merges == [(True, sha(1))]
    assert board.state("42")["workflow_state"] == "merged"


def test_ship_merge_merges_past_an_older_approval_that_is_updating(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="merge")
    older = board.open("1", sha(1))
    younger = board.open("2", sha(2))
    assert board.outcome(board.build_and_approve(older, mergeable=False)) == "merge-queue"
    assert board.state("1")["workflow_state"] == "updating"

    assert board.outcome(board.build_and_approve(younger)) == "merge-queue"
    assert board.actions.merges == [(True, sha(2))]
    assert board.state("1")["workflow_state"] == "updating"


def _queue_of(board: Board, *numbers: str) -> list:
    prs = [board.open(number, sha(int(number))) for number in numbers]
    for pr in prs:
        board.build_and_approve(pr, mergeable=None)
    for pr in prs:
        pr.mergeable, pr.mergeable_state = True, "clean"
    return prs


@pytest.mark.parametrize("head_waits", ["update", "ci"])
def test_ready_entries_merge_one_a_cycle_past_a_head_waiting_on_its_update(
    tmp_path: Path, head_waits: str
) -> None:
    board = Board(tmp_path, hold=HoldConfig())
    head, *behind = _queue_of(board, "407", "418", "416", "391")
    for pr in (head, *behind):
        pr.changed_files = (f"lib/{pr.number}.py",)
    if head_waits == "update":
        head.conflict()
    else:
        head.ci[head.head] = "pending"

    merged = []
    for pr in behind:
        board.poll()
        merged.append((True, pr.head))
        assert board.actions.merges == merged
        assert board.state(pr.number)["workflow_state"] == "merged"
        assert board.state("407")["workflow_state"] == (
            "updating" if head_waits == "update" else "merge-queue"
        )
    assert len(board.jobs("update-from-main")) == (head_waits == "update")


@pytest.mark.parametrize("files_read", [True, False])
def test_an_updating_head_is_passed_once_by_entries_that_share_its_files(
    tmp_path: Path, files_read: bool
) -> None:
    board = Board(tmp_path, hold=HoldConfig() if files_read else None)
    head, first, second, apart = _queue_of(board, "1", "2", "3", "4")
    for pr in (head, first, second):
        pr.changed_files = ("lib/dispatch/merge_queue.py",)
    apart.changed_files = ("docs/other.md",)
    head.conflict()

    board.poll()
    assert board.actions.merges == [(True, first.head)]
    board.poll()
    board.poll()

    passed = [(True, first.head)] + ([(True, apart.head)] if files_read else [])
    assert board.actions.merges == passed
    assert board.state("3")["workflow_state"] == "merge-queue"
    assert board.state("1")["workflow_state"] == "updating"
    assert any("#3 waits at" in line and "behind #1" in line for line in board.log)

    board.finish("claude")
    head.push(sha(9))
    board.ready(head, sha(9))
    board.poll()
    board.poll()
    assert board.actions.merges[len(passed):] == [(True, sha(9)), (True, second.head)]


@pytest.mark.parametrize("grows", ["head", "entry"])
def test_files_a_push_adds_after_the_poll_still_hold_an_entry_behind_the_head(
    tmp_path: Path, grows: str
) -> None:
    board = Board(tmp_path, hold=HoldConfig())
    head, first, second = _queue_of(board, "1", "2", "3")
    head.changed_files = first.changed_files = ("shared.py",)
    second.changed_files = ("resolution.py",)
    head.conflict()
    board.poll()
    assert board.actions.merges == [(True, first.head)]
    board.claim("claude")
    polled_read = board.fresh_ticket
    pushed = {"head": head, "entry": second}[grows]

    def read_after_push(ref):
        if ref.ticket_id == pushed.number:
            pushed.changed_files = ("shared.py", "resolution.py")
        return polled_read(ref)

    board.fresh_ticket = read_after_push
    board.poll()

    assert board.actions.merges == [(True, first.head)]
    assert board.state("3")["workflow_state"] == "merge-queue"
    assert any("#3 waits at" in line and "behind #1" in line for line in board.log)


def test_only_a_ready_entry_merges_out_of_turn(tmp_path: Path) -> None:
    board = Board(tmp_path, hold=HoldConfig())
    head, held, red, pending, dirty, ready = _queue_of(board, "1", "2", "3", "4", "5", "6")
    head.conflict()
    held.labels = ("factory:hold",)
    red.ci[red.head] = "failure"
    pending.ci[pending.head] = "pending"
    dirty.conflict()

    board.poll()
    assert board.actions.merges == [(True, ready.head)]
    [update] = board.jobs("update-from-main")
    assert update["ticket_id"] == "1"

    board.poll()
    assert board.actions.merges == [(True, ready.head)]
    for number in ("2", "3", "4", "5"):
        assert board.state(number)["workflow_state"] == "merge-queue"


def test_no_entry_merges_past_an_updating_head_once_finish_line_is_not_merge(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    head, behind = _queue_of(board, "407", "418")
    behind.ci[behind.head] = "pending"
    head.conflict()
    board.poll()
    assert board.state("407")["workflow_state"] == "updating"

    board.factory = replace(board.factory, finish_line="ready-for-review")
    behind.ci[behind.head] = "success"
    board.poll()
    assert board.actions.merges == []
    assert board.state("418")["workflow_state"] == "merge-queue"


@pytest.mark.parametrize("head_waits", ["ci-red", "held-unread", "mergeability"])
def test_a_head_waiting_on_anything_but_its_update_holds_the_queue(
    tmp_path: Path, head_waits: str
) -> None:
    board = Board(tmp_path, hold=HoldConfig())
    head, behind = _queue_of(board, "1", "2")
    if head_waits == "ci-red":
        head.ci[head.head] = "failure"
    elif head_waits == "held-unread":
        head.labels = None  # type: ignore[assignment]
    else:
        head.mergeable, head.mergeable_state = None, None
    board.poll()
    assert board.actions.merges == []
    assert board.fresh_reads[-1] == "1"
    assert board.wakes("awaiting-ok") == []


def test_ready_entries_merge_past_a_held_head_even_when_files_overlap(tmp_path: Path) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, first, second = _queue_of(board, "1", "2", "3")
    for pr in (head, first, second):
        pr.changed_files = ("shared.py",)
    head.labels = ("factory:hold",)

    board.poll()
    assert board.actions.merges == [(True, first.head)]
    assert board.state("2")["workflow_state"] == "merged"
    assert board.state("1")["workflow_state"] == "merge-queue"
    assert board.state("1")["queue_hold_head"] == head.head
    assert [wake["head"] for wake in board.wakes("awaiting-ok")] == [head.head]
    assert any("#2 merges ahead of #1, which waits on its hold" in line for line in board.log)

    board.poll()
    assert board.actions.merges == [(True, first.head), (True, second.head)]
    assert board.state("3")["workflow_state"] == "merged"
    assert len(board.wakes("awaiting-ok")) == 1

    head.labels = ()
    board.poll()
    assert board.actions.merges == [(True, first.head), (True, second.head), (True, head.head)]
    assert board.state("1")["workflow_state"] == "merged"
    assert board.state("1")["queue_hold_head"] is None


def test_dirty_entries_behind_a_held_head_update_one_at_a_time_and_merge_past(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, first, second = _queue_of(board, "1", "2", "3")
    head.labels = ("factory:hold",)
    first.conflict()
    second.conflict()

    # Poll 1: queues one update-from-main for #2 (not #3).
    board.poll()
    assert board.state("1")["workflow_state"] == "merge-queue"
    assert board.state("2")["workflow_state"] == "updating"
    assert board.state("3")["workflow_state"] == "merge-queue"
    assert [job["ticket_id"] for job in board.jobs("update-from-main")] == ["2"]

    # Poll 2 while #2 is still updating: still at most one update in flight.
    board.poll()
    assert [job["ticket_id"] for job in board.jobs("update-from-main")] == ["2"]

    # #2 finishes update-from-main and merges past held #1; #3 does not queue on the merge poll.
    board.finish("claude")
    first.push(sha(20))
    board.ready(first, sha(20))
    board.poll()
    assert board.actions.merges == [(True, sha(20))]
    assert board.state("2")["workflow_state"] == "merged"
    assert board.state("3")["workflow_state"] == "merge-queue"
    assert [job["ticket_id"] for job in board.jobs("update-from-main")] == ["2"]

    # Next poll queues update-from-main for #3.
    board.poll()
    assert board.state("3")["workflow_state"] == "updating"
    assert [job["ticket_id"] for job in board.jobs("update-from-main")] == ["2", "3"]


def test_base_workflow_stale_entry_behind_a_held_head_updates_and_merges_past(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, stale = _queue_of(board, "1", "2")
    head.labels = ("factory:hold",)
    stale.ci[stale.head] = CIResult(
        "pending", stale=(CIChange("base-workflow", board.now[0]),)
    )

    board.poll()
    assert board.state("2")["workflow_state"] == "updating"
    [job] = board.jobs("update-from-main")
    assert job["ticket_id"] == "2"
    assert "changed a CI workflow" in job["detail"]

    board.finish("claude")
    stale.push(sha(21))
    board.ready(stale, sha(21))
    board.poll()
    assert board.actions.merges == [(True, sha(21))]
    assert board.state("2")["workflow_state"] == "merged"
    assert board.state("1")["workflow_state"] == "merge-queue"


def test_ready_entry_merges_ahead_of_dirty_entry_behind_a_held_head_before_updating(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, dirty, ready = _queue_of(board, "1", "2", "3")
    head.labels = ("factory:hold",)
    dirty.conflict()

    # Poll 1 merges #3 without queueing an update on #2 on the same poll.
    board.poll()
    assert board.actions.merges == [(True, ready.head)]
    assert board.state("3")["workflow_state"] == "merged"
    assert board.jobs("update-from-main") == []

    # Poll 2 queues the update on #2 against the post-merge base.
    board.poll()
    assert board.state("2")["workflow_state"] == "updating"
    assert [job["ticket_id"] for job in board.jobs("update-from-main")] == ["2"]


def test_unanswered_update_behind_a_held_head_still_settles_and_retries(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, dirty = _queue_of(board, "1", "2")
    head.labels = ("factory:hold",)
    dirty.conflict()

    board.poll()
    assert board.state("2")["workflow_state"] == "updating"
    job = board.claim("claude")
    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)

    board.now[0] += UPDATE_READY_GRACE_SECONDS + 1
    board.poll()
    row = board.state("2")
    assert (row["workflow_state"], row["update_failures"]) == ("merge-queue", 1)

    board.poll()
    assert board.state("2")["workflow_state"] == "updating"
    assert len(board.jobs("update-from-main")) == 2


def _active_updates(board: Board) -> list[tuple[str, str]]:
    return [
        (job["ticket_id"], job["state"])
        for job in board.jobs("update-from-main")
        if job["state"] in ("queued", "running")
    ]


def test_head_update_waits_while_an_update_behind_its_hold_is_out(tmp_path: Path) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, dirty = _queue_of(board, "1", "2")
    head.labels = ("factory:hold",)
    dirty.conflict()
    board.poll()
    board.claim("claude")

    head.conflict()
    board.poll()

    assert _active_updates(board) == [("2", "running")]
    assert board.queue.claim("claude") is None
    assert board.state("1")["workflow_state"] == "merge-queue"


@pytest.mark.parametrize("leaves", ["closed", "review"])
def test_update_job_still_running_after_its_entry_leaves_the_queue_blocks_the_next(
    tmp_path: Path, leaves: str
) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, first, second = _queue_of(board, "1", "2", "3")
    head.labels = ("factory:hold",)
    first.conflict()
    second.conflict()
    board.poll()
    job = board.claim("claude")

    if leaves == "closed":
        first.closed = True
    else:
        first.push(sha(23))
        board.verdict = UpdateClass(False, "not trivial")
        board.ready(first, sha(23))
    board.poll()

    assert board.state("2")["workflow_state"] != "updating"
    assert _active_updates(board) == [("2", "running")]
    assert board.queue.claim("claude") is None

    head.labels = ()
    head.conflict()
    board.poll()
    assert _active_updates(board) == [("2", "running")]

    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)
    board.poll()
    assert _active_updates(board) == [("1", "queued")]


@pytest.mark.parametrize(
    ("ready", "outcome"),
    [("new-dirty-head", "update-conflicts-anew"), ("old-head", "update-failed-1")],
)
def test_retry_behind_a_held_head_waits_for_its_own_running_update(
    tmp_path: Path, ready: str, outcome: str
) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, first, second = _queue_of(board, "1", "2", "3")
    head.labels = ("factory:hold",)
    first.conflict()
    second.conflict()
    board.poll()
    job = board.claim("claude")

    if ready == "new-dirty-head":
        second.mergeable, second.mergeable_state = True, "clean"
        board.poll()
        assert board.state("3")["workflow_state"] == "merged"
        first.push(sha(24), state="dirty")
        comment = board.ready(first, sha(24), "update-ready")
    else:
        comment = board.ready(first, first.head, "update-ready")
    board.poll()

    assert board.outcome(comment) == outcome
    assert _active_updates(board) == [("2", "running")]
    assert board.queue.claim("claude") is None

    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)
    board.poll()
    assert _active_updates(board) == [("2", "queued")]


def _fresh_override(board: Board, number: str, **changes) -> None:
    snapshot = board.snapshot

    def patched(pr, *, fresh: bool = False):
        ticket = snapshot(pr, fresh=fresh)
        return replace(ticket, **changes) if fresh and pr.number == number else ticket

    board.snapshot = patched


@pytest.mark.parametrize("change", ["dirty", "base-workflow"])
def test_update_behind_a_held_head_uses_the_fresh_read_of_the_oldest_entry(
    tmp_path: Path, change: str
) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, older, younger = _queue_of(board, "1", "2", "3")
    head.labels = ("factory:hold",)
    younger.conflict()
    if change == "dirty":
        _fresh_override(board, "2", mergeable=False, mergeable_state="dirty")
    else:
        stale = CIResult("pending", stale=(CIChange("base-workflow", board.now[0]),))
        _fresh_override(board, "2", ci={older.head: stale})

    board.poll()

    assert [(job["ticket_id"], job["state"]) for job in board.jobs("update-from-main")] == [
        ("2", "queued")
    ]
    assert board.state("3")["workflow_state"] == "merge-queue"


def test_no_update_behind_a_held_head_from_a_fresh_read_on_the_wrong_base(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, dirty = _queue_of(board, "1", "2")
    head.labels = ("factory:hold",)
    dirty.conflict()
    _fresh_override(board, "2", pr_base="release")

    board.poll()

    assert board.jobs("update-from-main") == []
    assert board.state("2")["workflow_state"] == "merge-queue"


def test_update_behind_a_held_head_goes_to_the_entrys_routed_builder(tmp_path: Path) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head = board.open("1", sha(1))
    board.build_and_approve(head, mergeable=None)
    routed = board.open("2", sha(2))
    routed.mergeable, routed.mergeable_state = None, None
    board.post(
        routed,
        "go-2",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator "
        "state=building builder=codex reviewer=claude -->\nGo.\n",
        "grok-login",
    )
    board.poll()
    board.finish("codex")
    board.post(
        routed,
        "ready-2",
        f"<!-- orch:v1 kind=ready from=codex-bot role=builder head={routed.head} -->\nReady.\n",
        "codex-login",
    )
    board.poll()
    board.finish("claude")
    board.post(
        routed,
        "approve-2",
        "<!-- orch:v1 kind=verdict from=claude-bot role=reviewer round=1/3 "
        f"head={routed.head} ac=met verdict=APPROVE risk=high -->\nApproved.",
        "claude-login",
    )
    board.poll()
    assert board.state("2")["workflow_state"] == "merge-queue"

    head.mergeable, head.mergeable_state = True, "clean"
    head.labels = ("factory:hold",)
    routed.conflict()
    board.poll()

    assert [(job["ticket_id"], job["recipient"]) for job in board.jobs("update-from-main")] == [
        ("2", "codex")
    ]


def test_update_behind_a_hold_settles_after_the_head_stops_being_held(tmp_path: Path) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    head, dirty = _queue_of(board, "1", "2")
    head.labels = ("factory:hold",)
    dirty.conflict()
    board.poll()
    job = board.claim("claude")
    dirty.push(sha(22))
    board.queue.finish(job.id, owner="claude", handoff_comment_id="missing-ready")
    head.labels = ()
    head.ci[head.head] = "pending"

    board.now[0] += UPDATE_READY_GRACE_SECONDS + 1
    for _ in range(3):
        board.poll()

    assert board.actions.merges == [(True, sha(22))]
    assert board.state("2")["workflow_state"] == "merged"


def test_hold_still_blocks_a_queued_ship_merge(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig())
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))
    pr.labels = ("factory:hold",)
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    assert board.actions.merges == []

    pr.labels = ()
    board.poll()
    assert board.actions.merges == [(True, sha(2))]


def test_after_approver_is_watched_but_never_merged_by_the_queue(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="after:tracy-site", finish_line="merge")
    pr = board.open("42", sha(1))
    approve = board.build_and_approve(pr)
    assert board.outcome(approve) == "waiting-external"
    assert board.state("42")["approved_head"] == sha(1)
    board.poll()
    assert board.actions.merges == []
    assert board.actions.fast_forwards == []

    pr.conflict()
    board.poll()
    [job] = board.jobs("update-from-main")
    assert job["recipient"] == "claude"
    assert board.state("42")["workflow_state"] == "updating"


def test_ready_for_review_hands_off_and_is_never_merged_or_updated(tmp_path: Path) -> None:
    board = Board(tmp_path, finish_line="ready-for-review")
    pr = board.open("42", sha(1))
    approve = board.build_and_approve(pr)
    assert board.outcome(approve) == "handed-off"
    assert board.state("42")["approved_head"] is None
    [wake] = board.wakes("done")
    assert wake["outcome"] == "handed-off"

    pr.conflict()
    for _ in range(3):
        board.poll()
    pr.push(sha(1))
    board.poll()
    assert board.actions.merges == []
    assert board.jobs("update-from-main") == []
    assert board.state("42")["workflow_state"] == "handed-off"


def test_handoff_default_finish_line_is_ready_for_review(tmp_path: Path) -> None:
    board = Board(tmp_path, finish_line=None)
    assert board.factory.finish_line == "ready-for-review"
    pr = board.open("42", sha(1))
    assert board.outcome(board.build_and_approve(pr)) == "handed-off"
    assert board.actions.merges == []


def test_a_pr_closed_unmerged_ends_the_watch(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    assert board.state("42")["workflow_state"] == "updating"
    assert board.jobs("update-from-main")[0]["state"] == "queued"
    pr.closed = True
    board.poll()

    assert board.state("42")["workflow_state"] == "abandoned"
    assert board.jobs("update-from-main")[0]["state"] == "cancelled"
    assert board.actions.states[-1] == "abandoned"
    board.poll()
    assert board.last_refs == ()


def test_a_closed_pr_never_restarts_its_claimed_update(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pool = DevicePool(board.queue, config_of(machines_file(tmp_path, box_enabled=False)))
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    job, _ = pool.claim("claude")
    assert job.request.action == "update-from-main"
    pr.closed = True
    board.poll()
    assert board.state("42")["workflow_state"] == "abandoned"

    board.now[0] += 301
    board.poll()
    assert pool.claim("claude") is None
    assert board.jobs("update-from-main")[0]["state"] == "cancelled"


def test_an_update_that_fails_after_its_pr_closed_is_not_retried(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    job = board.claim("claude")
    pr.closed = True
    board.poll()
    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)
    board.poll()
    board.poll()

    row = board.state("42")
    assert (row["workflow_state"], row["update_failures"]) == ("abandoned", 0)
    assert [job["state"] for job in board.jobs("update-from-main")] == ["failed"]


@pytest.mark.parametrize("state", ["merged", "done", "abandoned"])
def test_a_released_job_of_a_finished_ticket_is_cancelled(tmp_path: Path, state: str) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    job = board.queue.claim("claude")
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = ? WHERE ticket_id = '42'", (state,)
        )
        connection.execute("UPDATE jobs SET state = 'queued' WHERE id = ?", (job.id,))
        assert retire_requeued(connection, job.id, "released", now=board.now[0])
    assert board.jobs("update-from-main")[0]["state"] == "cancelled"


def test_a_merge_by_hand_is_observed(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    pr.merged = True
    board.poll()
    assert board.state("42")["workflow_state"] == "merged"
    assert board.actions.merges == []


def test_a_refused_merge_marks_the_head_stuck_and_the_next_moves_up(tmp_path: Path) -> None:
    board = Board(tmp_path)
    first = board.open("1", sha(1))
    second = board.open("2", sha(2))
    board.build_and_approve(first, mergeable=None)
    board.build_and_approve(second, mergeable=None)
    for pr in (first, second):
        pr.mergeable, pr.mergeable_state = True, "clean"
    board.actions.merge_error = ShipError("merge refused: 422")
    board.poll()
    row = board.state("1")
    assert row["stuck"] == 1
    assert row["stuck_reason"] == "merge-failed"

    board.actions.merge_error = None
    board.poll()
    assert board.actions.merges == [(True, sha(2))]


def test_a_retryable_merge_refusal_waits_for_the_next_poll(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    pr.mergeable, pr.mergeable_state = True, "clean"
    error = ShipError("405 not mergeable yet")
    error.retryable = True
    board.actions.merge_error = error
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    assert board.state("42")["stuck"] == 0

    board.actions.merge_error = None
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


NEW = "c0ffee" + sha(3)[6:]


def _uncovered_pair(board: Board, *, proven: bool = True):
    older = board.open("1", sha(1))
    younger = board.open("2", sha(2))
    board.build_and_approve(older, mergeable=None)
    board.build_and_approve(younger, mergeable=None)
    older.push(NEW)
    if proven:
        board.actions.patch_ids.update({sha(1): "a" * 40, NEW: "b" * 40})
    younger.mergeable, younger.mergeable_state = True, "clean"
    return older, younger


def test_uncovered_green_head_releases_unrelated_pr_and_routes_to_review(tmp_path: Path) -> None:
    board = Board(tmp_path)
    older, younger = _uncovered_pair(board)

    for _ in range(5):
        board.poll()

    assert board.actions.merges == [(True, sha(2))]
    assert not older.closed
    row = board.state("1")
    assert row["workflow_state"] == "review"
    assert row["approved_head"] is None
    [review] = [job for job in board.jobs("review", "1") if job["head"] == NEW]
    assert json.loads(review["detail"])["round"] == "2/3"
    assert (True, sha(1)) not in board.actions.merges
    assert (True, NEW) not in board.actions.merges


def _restart(board: Board) -> None:
    board.dispatcher = Dispatcher(
        board.queue.path,
        board.queue,
        trusted_logins=board.dispatcher.trusted_logins,
        review_actions=board.actions,
        grok_delivery=board.grok,
        update_classifier=board.dispatcher.update_classifier,
    )


def _attention(board: Board, number: str) -> list[tuple[str, str]]:
    with board.queue.connect() as connection:
        return [
            (str(row["reason"]), str(row["detail"]))
            for row in connection.execute(
                "SELECT reason, detail FROM needs_attention "
                "WHERE ticket_id = ? AND reason != 'unverified-handoff'",
                (number,),
            )
        ]


@pytest.mark.parametrize("unread", ["malformed", "error"])
def test_uncovered_head_with_unread_patch_ids_passes_unrelated_prs_behind_overlap(
    tmp_path: Path, unread: str
) -> None:
    board = Board(tmp_path, hold=HoldConfig())
    older, middle, overlapping = _queue_of(board, "1", "2", "3")
    older.changed_files = overlapping.changed_files = ("lib/shared.py",)
    middle.changed_files = ("lib/apart.py",)
    older.push(sha(9))
    board.actions.patch_ids[sha(1)] = "a" * 40
    if unread == "malformed":
        board.actions.patch_ids[sha(9)] = "not-a-patch-id"
    else:
        board.actions.patch_errors.add(sha(9))

    for _ in range(3):
        board.poll()

    assert board.actions.merges == [(True, sha(2))]
    row = board.state("1")
    assert (row["workflow_state"], row["approved_head"]) == ("merge-queue", sha(1))
    assert board.state("3")["workflow_state"] == "merge-queue"
    assert [job["head"] for job in board.jobs("review", "1")] == [sha(1)]


def test_uncovered_head_routes_to_next_round_once_across_polls_restart_and_racing_ready(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    older, _younger = _uncovered_pair(board)
    board.poll()
    board.poll()
    _restart(board)
    board.poll()
    assert board.state("1")["workflow_state"] == "review"
    assert board.actions.merges == [(True, sha(2))]
    racing = board.ready(older, NEW)
    board.poll()
    _restart(board)
    board.poll()

    reviews = [job for job in board.jobs("review", "1") if job["head"] == NEW]
    assert [json.loads(job["detail"])["round"] for job in reviews] == ["2/3"]
    assert board.outcome(racing) is not None
    assert board.state("1")["workflow_state"] == "review"
    assert board.state("1")["review_round"] == 1

    board.finish("codex")
    board.approve(older, "2/3")
    board.poll()
    board.poll()
    assert board.actions.merges == [(True, sha(2)), (True, NEW)]
    assert board.state("1")["workflow_state"] == "merged"


def test_uncovered_head_racing_ready_in_the_same_poll_queues_one_review(tmp_path: Path) -> None:
    board = Board(tmp_path)
    older, _younger = _uncovered_pair(board)
    board.ready(older, NEW)
    for _ in range(3):
        board.poll()

    reviews = [job for job in board.jobs("review", "1") if job["head"] == NEW]
    assert [json.loads(job["detail"])["round"] for job in reviews] == ["2/3"]
    assert board.actions.merges == [(True, sha(2))]


@pytest.mark.parametrize("racing_ready", [False, True])
def test_uncovered_head_past_the_cap_stops_once_and_resumes_on_go(
    tmp_path: Path, racing_ready: bool
) -> None:
    board = Board(tmp_path)
    board.factory = replace(board.factory, rounds_high=1)
    older, _younger = _uncovered_pair(board)
    if racing_ready:
        ready = board.ready(older, NEW)
    for _ in range(2):
        board.poll()
    _restart(board)
    board.poll()

    assert board.actions.merges == [(True, sha(2))]
    row = board.state("1")
    assert (row["workflow_state"], row["approved_head"], row["review_round"]) == ("capped", None, 1)
    assert [job["head"] for job in board.jobs("review", "1")] == [sha(1)]
    flags = _attention(board, "1")
    assert len(flags) == 1
    assert NEW[:12] in flags[0][1]
    if racing_ready:
        assert board.outcome(ready) == "ready-after-cap"
        assert flags[0][0] == "ready-after-cap"
    else:
        assert flags[0][0] == "unannounced-head-after-cap"
        assert "1/1" in flags[0][1]
    [wake] = board.wakes("capped")
    assert NEW[:12] in wake["detail"]

    board.go(older, "go-extra")
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.outcome("go-extra") == "queued-fix"
    assert board.state("1")["workflow_state"] == "fixing"
    assert board.state("1")["review_round"] == 1
    assert len(board.wakes("capped")) == 1


def test_stable_patch_carry_still_waits_on_ci_and_merges_without_review(tmp_path: Path) -> None:
    board = Board(tmp_path)
    older, _younger = _uncovered_pair(board, proven=False)
    board.actions.patch_ids.update({sha(1): "a" * 40, NEW: "A" * 40})
    older.ci[NEW] = "pending"
    board.poll()
    assert board.actions.merges == [(True, sha(2))]

    older.ci[NEW] = "success"
    board.poll()
    assert board.actions.merges == [(True, sha(2)), (True, NEW)]
    assert [job["head"] for job in board.jobs("review", "1")] == [sha(1)]


def test_an_updating_member_is_not_moved_to_review_by_a_new_patch(tmp_path: Path) -> None:
    board = Board(tmp_path)
    older = board.open("1", sha(1))
    board.build_and_approve(older, mergeable=False)
    board.poll()
    assert board.state("1")["workflow_state"] == "updating"
    older.push(NEW)
    board.actions.patch_ids.update({sha(1): "a" * 40, NEW: "b" * 40})
    board.poll()

    assert board.state("1")["workflow_state"] == "updating"
    assert [job["head"] for job in board.jobs("review", "1")] == [sha(1)]


def _capped_notices(board: Board, number: str) -> list[tuple[str, str]]:
    return [
        flag
        for flag in _attention(board, number)
        if flag[0] in ("ready-after-cap", "unannounced-head-after-cap")
    ]


def test_a_ready_after_an_uncovered_head_capped_adds_no_second_notice(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.factory = replace(board.factory, rounds_high=1)
    older, _younger = _uncovered_pair(board)
    board.poll()
    assert board.state("1")["workflow_state"] == "capped"
    _restart(board)
    ready = board.ready(older, NEW)
    board.now[0] += STOPPED_POLL_SECONDS + 1
    board.poll()

    assert board.outcome(ready) == "capped-ready"
    [notice] = _capped_notices(board, "1")
    assert notice[0] == "unannounced-head-after-cap"
    assert len(board.wakes("capped")) == 1


def test_an_uncovered_head_capped_by_a_crashed_poll_is_announced_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = Board(tmp_path)
    board.factory = replace(board.factory, rounds_high=1)
    _older, _younger = _uncovered_pair(board)
    leave = Dispatcher._leave_queue_uncovered

    def crash_after(self, *args, **kwargs):
        leave(self, *args, **kwargs)
        raise SystemExit("simulated exit")

    monkeypatch.setattr(Dispatcher, "_leave_queue_uncovered", crash_after)
    with pytest.raises(SystemExit):
        board.poll()
    monkeypatch.setattr(Dispatcher, "_leave_queue_uncovered", leave)
    _restart(board)
    for _ in range(3):
        board.now[0] += STOPPED_POLL_SECONDS + 1
        board.poll()

    row = board.state("1")
    assert (row["workflow_state"], row["approved_head"]) == ("capped", None)
    [notice] = _capped_notices(board, "1")
    assert NEW[:12] in notice[1]
    [wake] = board.wakes("capped")
    assert NEW[:12] in wake["detail"]


def test_a_stale_ready_does_not_suppress_review_of_the_uncovered_head(tmp_path: Path) -> None:
    board = Board(tmp_path)
    older = board.open("1", sha(1))
    younger = board.open("2", sha(2))
    board.build_and_approve(older, mergeable=None)
    board.build_and_approve(younger, mergeable=None)
    racing = board.ready(older, NEW)
    board.poll()
    assert board.outcome(racing) == "stale-ready-head"

    older.push(NEW)
    board.actions.patch_ids.update({sha(1): "a" * 40, NEW: "b" * 40})
    younger.mergeable, younger.mergeable_state = True, "clean"
    board.poll()
    board.poll()
    _restart(board)
    for _ in range(3):
        board.poll()

    row = board.state("1")
    assert (row["workflow_state"], row["approved_head"]) == ("review", None)
    reviews = [job for job in board.jobs("review", "1") if job["head"] == NEW]
    assert [json.loads(job["detail"])["round"] for job in reviews] == ["2/3"]
    assert board.actions.merges == [(True, sha(2))]


def test_a_push_back_to_an_earlier_revised_head_gets_the_next_round(tmp_path: Path) -> None:
    board = Board(tmp_path)
    older = board.open("1", sha(1))
    older.mergeable, older.mergeable_state = None, None
    board.go(older, "go-1")
    board.poll()
    board.finish("claude")
    board.ready(older, sha(1))
    board.poll()
    board.finish("codex")
    board.revise(older, "1/3")
    board.poll()
    board.finish("claude")
    older.push(sha(4), state="unknown")
    older.mergeable = None
    board.ready(older, sha(4))
    board.poll()
    board.finish("codex")
    board.approve(older, "2/3")
    board.poll()
    assert board.state("1")["workflow_state"] == "merge-queue"

    older.push(sha(1), state="unknown")
    older.mergeable = None
    board.actions.patch_ids.update({sha(4): "a" * 40, sha(1): "b" * 40})
    for _ in range(3):
        board.poll()

    row = board.state("1")
    assert (row["workflow_state"], row["approved_head"]) == ("review", None)
    reviews = [job for job in board.jobs("review", "1") if job["head"] == sha(1)]
    assert [json.loads(job["detail"])["round"] for job in reviews] == ["1/3", "3/3"]
    assert board.actions.merges == []


@pytest.mark.parametrize("cap", [3, 1])
def test_an_uncovered_head_on_a_base_ci_never_runs_on_is_routed(
    tmp_path: Path, cap: int
) -> None:
    board = Board(tmp_path)
    on_base(board, NO_CI_BASE)
    board.factory = replace(board.factory, rounds_high=cap)
    older = board.open("1", sha(1))
    older.ci[sha(1)] = "pending"
    board.build_and_approve(older, mergeable=None)
    assert board.state("1")["workflow_state"] == "merge-queue"
    older.push(NEW, ci="pending", state="unknown")
    older.mergeable = None
    board.actions.patch_ids.update({sha(1): "a" * 40, NEW: "b" * 40})
    for _ in range(5):
        board.poll()

    row = board.state("1")
    assert row["approved_head"] is None
    reviews = [job for job in board.jobs("review", "1") if job["head"] == NEW]
    if cap == 3:
        assert row["workflow_state"] == "review"
        assert [json.loads(job["detail"])["round"] for job in reviews] == ["2/3"]
    else:
        assert (row["workflow_state"], reviews) == ("capped", [])
        [notice] = _capped_notices(board, "1")
        assert NEW[:12] in notice[1]
        [wake] = board.wakes("capped")
    assert (NEW, "success") not in ci_events(board)
    assert board.actions.merges == []


@pytest.mark.parametrize("length", [7, 9, 11, 12, 40])
def test_a_short_ready_head_and_its_unannounced_push_share_one_cap_notice(
    tmp_path: Path, length: int
) -> None:
    board = Board(tmp_path)
    board.factory = replace(board.factory, rounds_high=1)
    older, _younger = _uncovered_pair(board)
    board.ready(older, NEW[:length])
    board.poll()
    _restart(board)
    for _ in range(2):
        board.now[0] += STOPPED_POLL_SECONDS + 1
        board.poll()

    assert board.state("1")["workflow_state"] == "capped"
    [notice] = _capped_notices(board, "1")
    assert NEW[:12] in notice[1]


@pytest.mark.parametrize("length", [7, 9, 11, 12, 40])
def test_a_short_ready_head_capped_before_its_push_shows_shares_one_cap_notice(
    tmp_path: Path, length: int
) -> None:
    board = Board(tmp_path)
    board.factory = replace(board.factory, rounds_high=1)
    older = board.open("1", sha(1))
    younger = board.open("2", sha(2))
    board.build_and_approve(older, mergeable=None)
    board.build_and_approve(younger, mergeable=None)
    board.actions.patch_ids.update({sha(1): "a" * 40, NEW: "b" * 40})
    ready = board.ready(older, NEW[:length])
    board.poll()
    assert board.outcome(ready) == "ready-after-cap"

    _restart(board)
    older.push(NEW)
    younger.mergeable, younger.mergeable_state = True, "clean"
    for _ in range(2):
        board.now[0] += STOPPED_POLL_SECONDS + 1
        board.poll()

    assert board.state("1")["workflow_state"] == "capped"
    [notice] = _capped_notices(board, "1")
    assert NEW[:7] in notice[1]


def _crash_after_leaving_the_queue(monkeypatch: pytest.MonkeyPatch, board: Board) -> None:
    leave = Dispatcher._leave_queue_uncovered

    def crash_after(self, *args, **kwargs):
        leave(self, *args, **kwargs)
        raise SystemExit("simulated exit")

    monkeypatch.setattr(Dispatcher, "_leave_queue_uncovered", crash_after)
    with pytest.raises(SystemExit):
        for _ in range(3):
            board.poll()
    monkeypatch.setattr(Dispatcher, "_leave_queue_uncovered", leave)
    _restart(board)


def test_a_review_lost_to_an_exit_after_the_queue_exit_is_queued_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = Board(tmp_path)
    older = board.open("1", sha(1))
    younger = board.open("2", sha(2))
    board.build_and_approve(older, mergeable=None)
    board.build_and_approve(younger, mergeable=None)
    racing = board.ready(older, NEW)
    board.poll()
    assert board.outcome(racing) == "stale-ready-head"
    older.push(NEW)
    board.actions.patch_ids.update({sha(1): "a" * 40, NEW: "b" * 40})
    younger.mergeable, younger.mergeable_state = True, "clean"

    _crash_after_leaving_the_queue(monkeypatch, board)
    assert board.state("1")["workflow_state"] == "review"
    for _ in range(5):
        board.now[0] += STOPPED_POLL_SECONDS + 1
        board.poll()

    row = board.state("1")
    assert (row["workflow_state"], row["approved_head"]) == ("review", None)
    reviews = [job for job in board.jobs("review", "1") if job["head"] == NEW]
    assert [json.loads(job["detail"])["round"] for job in reviews] == ["2/3"]
    assert (True, NEW) not in board.actions.merges


def test_a_push_back_review_lost_to_an_exit_is_queued_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = Board(tmp_path)
    older = board.open("1", sha(1))
    older.mergeable, older.mergeable_state = None, None
    board.go(older, "go-1")
    board.poll()
    board.finish("claude")
    board.ready(older, sha(1))
    board.poll()
    board.finish("codex")
    board.revise(older, "1/3")
    board.poll()
    board.finish("claude")
    older.push(sha(4), state="unknown")
    older.mergeable = None
    board.ready(older, sha(4))
    board.poll()
    board.finish("codex")
    board.approve(older, "2/3")
    board.poll()
    older.push(sha(1), state="unknown")
    older.mergeable = None
    board.actions.patch_ids.update({sha(4): "a" * 40, sha(1): "b" * 40})

    _crash_after_leaving_the_queue(monkeypatch, board)
    for _ in range(3):
        board.poll()

    reviews = [job for job in board.jobs("review", "1") if job["head"] == sha(1)]
    assert [json.loads(job["detail"])["round"] for job in reviews] == ["1/3", "3/3"]
    assert board.actions.merges == []


def test_a_no_ci_review_lost_to_an_exit_is_queued_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = Board(tmp_path)
    on_base(board, NO_CI_BASE)
    older = board.open("1", sha(1))
    older.ci[sha(1)] = "pending"
    board.build_and_approve(older, mergeable=None)
    older.push(NEW, ci="pending", state="unknown")
    older.mergeable = None
    board.actions.patch_ids.update({sha(1): "a" * 40, NEW: "b" * 40})

    _crash_after_leaving_the_queue(monkeypatch, board)
    for _ in range(5):
        board.poll()

    row = board.state("1")
    assert (row["workflow_state"], row["approved_head"]) == ("review", None)
    reviews = [job for job in board.jobs("review", "1") if job["head"] == NEW]
    assert [json.loads(job["detail"])["round"] for job in reviews] == ["2/3"]
    assert (NEW, "success") not in ci_events(board)
    assert board.actions.merges == []
