"""#255: a builder's ready on a PR that conflicts with its base gets no CI
(GitHub skips pull_request workflows on a CONFLICTING PR). After a short
grace with no check run on the ready's head, the dispatcher queues one
merge-only base-update job at that head, charging no round."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.constants import CI_SILENT_SECONDS, CI_STALE_SECONDS
from lib.dispatch.types import CheckRow, CIResult, FailedCheck, RetryableStateError
from lib.dispatcher import BASE_UPDATE_GRACE_SECONDS
from lib.device_pool import DevicePool
from lib.factory_md import HoldConfig
from lib.job_state import LINK_DROP, LINK_DROP_BACKOFF_SECONDS, record_job_event
from lib.machines_yml import load_machines_yml
from lib.queue import JobRequest
from tests.merge_queue_support import Board, sha
from tests.test_claim_placement import box_machines
from tests.test_ready_ci_gate import _rebuild_dispatcher, ci_silent, needs_attention, on_base
from tests.test_review_before_ci import board_with, built_with_ci_pending


def _built(board: Board, head: str):
    pr = board.open("42", head)
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    return pr


def _merge_only_jobs(board: Board) -> list:
    return [
        row
        for row in board.jobs("fix", "42")
        if json.loads(row["detail"]).get("kind") == "merge-only"
    ]


def test_ready_on_a_conflicting_pr_with_no_ci_queues_one_merge_only_job(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    pr = _built(board, sha(1))
    pr.conflict()
    del pr.ci[sha(1)]  # GitHub ran nothing on the conflicting head
    ready = board.ready(pr, sha(1))

    board.poll()
    assert _merge_only_jobs(board) == []  # still inside the grace period
    assert board.outcome(ready) is None

    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    board.poll()

    [job] = _merge_only_jobs(board)
    assert job["recipient"] == "claude"
    assert job["head"] == sha(1)
    assert job["source_comment_id"] == ready
    assert job["dedupe_key"] == f"base-update:owner/repo\x1f42:{sha(1)}"
    detail = json.loads(job["detail"])
    assert detail["round"] == "1/3"  # the next round, not charged
    assert detail["instruction"] == (
        f"The PR conflicts with main, so GitHub ran no CI on {sha(1)}: merge main in."
    )
    assert board.jobs("review", "42") == []
    assert board.state("42")["review_round"] == 0

    # The merge-only job pushes a merge; its fresh ready gets CI and review.
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))
    board.poll()
    [review] = board.jobs("review", "42")
    assert review["head"] == sha(2)
    assert board.outcome(ready) == "stale-ready-head"
    assert len(_merge_only_jobs(board)) == 1


def test_no_base_update_while_ci_runs_or_the_pr_merges_cleanly(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = _built(board, sha(1))

    # Clean PR, CI not reported yet: just ci-pending.
    del pr.ci[sha(1)]
    ready = board.ready(pr, sha(1))
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    assert _merge_only_jobs(board) == []

    # Conflicting, but a check run exists on the head: CI is coming.
    pr.conflict()
    pr.ci[sha(1)] = "pending"
    board.poll()
    assert _merge_only_jobs(board) == []
    assert board.outcome(ready) is None


def _update_jobs(board: Board) -> list:
    return [
        (row["action"], row["head"])
        for row in board.jobs(number="42")
        if row["state"] == "queued" and row["action"] in ("fix", "update-from-main")
    ]


@pytest.mark.parametrize("ship", ["handoff", "after:Max"])
def test_a_conflicting_ready_on_an_approved_pr_queues_one_update(
    tmp_path: Path, ship: str
) -> None:
    board = Board(tmp_path, ship=ship)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    pr.push(sha(2), state="dirty")
    del pr.ci[sha(2)]
    board.ready(pr, sha(2))
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()

    assert _update_jobs(board) == [("update-from-main", sha(2))]
    assert _merge_only_jobs(board) == []


def test_the_merge_queue_skips_a_head_with_a_base_update_out(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = _built(board, sha(1))
    pr.conflict()
    del pr.ci[sha(1)]
    board.ready(pr, sha(1))
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    assert len(_merge_only_jobs(board)) == 1

    with board.queue.connect() as connection:
        connection.execute(
            """
            UPDATE ticket_state
            SET workflow_state = 'merge-queue', approved_head = ?, approved_at = 1
            WHERE ticket_id = '42'
            """,
            (sha(1),),
        )
        connection.commit()
    board.poll()

    assert _update_jobs(board) == [("fix", sha(1))]
    assert board.state("42")["workflow_state"] == "merge-queue"


def _active_updates(board: Board) -> list:
    return [
        (row["action"], row["attempt"], row["head"])
        for row in board.jobs(number="42")
        if row["state"] in ("queued", "running")
        and row["action"] in ("fix", "update-from-main")
    ]


def test_a_failed_update_on_an_approved_after_max_ticket_leaves_one_update(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, ship="after:Max")
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    assert board.state("42")["workflow_state"] == "waiting-external"
    pr.push(sha(2), state="dirty")
    del pr.ci[sha(2)]
    board.ready(pr, sha(2))
    board.now[0] += 120
    board.poll()
    board.fail("claude")
    board.poll()

    assert len(_active_updates(board)) <= 1
    assert _merge_only_jobs(board) == []


def _join_the_queue(board: Board, state: str, head: str) -> None:
    with board.queue.connect() as connection:
        connection.execute(
            """
            UPDATE ticket_state
            SET workflow_state = ?, approved_head = ?, approved_at = 1
            WHERE ticket_id = '42'
            """,
            (state, head),
        )
        connection.commit()


def _base_update_queued(board: Board):
    pr = _built(board, sha(1))
    pr.conflict()
    del pr.ci[sha(1)]
    board.ready(pr, sha(1))
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    assert len(_merge_only_jobs(board)) == 1
    return pr


@pytest.mark.parametrize("state", ["merge-queue", "waiting-external"])
def test_a_base_update_that_fails_once_queued_gets_no_retry_beside_the_queue_update(
    tmp_path: Path, state: str
) -> None:
    board = Board(tmp_path)
    _base_update_queued(board)
    _join_the_queue(board, state, sha(1))

    board.fail("claude")
    board.poll()

    assert _active_updates(board) == [("update-from-main", 1, sha(1))]


def test_a_link_dropped_base_update_is_not_requeued_beside_the_queue_update(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    config, findings = load_machines_yml(box_machines(tmp_path))
    assert config is not None, findings
    DevicePool(board.queue, config)
    _base_update_queued(board)
    _join_the_queue(board, "waiting-external", sha(1))

    job = board.fail("claude")
    with board.queue.connect() as connection:
        record_job_event(connection, job.id, LINK_DROP, "ssh link dropped", board.now[0])
        connection.commit()
    board.poll()
    board.now[0] += max(LINK_DROP_BACKOFF_SECONDS)
    board.poll()

    assert _active_updates(board) == [("update-from-main", 1, sha(1))]


def test_the_merge_queue_counts_a_retried_base_update(tmp_path: Path) -> None:
    board = Board(tmp_path)
    _base_update_queued(board)
    board.fail("claude")
    board.poll()
    assert _active_updates(board) == [("fix", 2, sha(1))]

    _join_the_queue(board, "waiting-external", sha(1))
    board.poll()

    assert _active_updates(board) == [("fix", 2, sha(1))]


def _active_harness_jobs(board: Board) -> list:
    return [
        row
        for row in board.jobs(number="42")
        if row["recipient"] not in ("grok", "qa")
        and row["state"] in ("queued", "running")
    ]


@pytest.mark.parametrize("timing", ["at_ready", "after_review_starts", "after_approve"])
def test_late_conflict_queues_one_merge_only_repair_across_timings_and_restart(
    tmp_path: Path, timing: str
) -> None:
    board = board_with(tmp_path, on=True)
    on_base(board, "main")
    pr = built_with_ci_pending(board, sha(1))

    if timing == "at_ready":
        pr.conflict()
        trigger = board.ready(pr, sha(1))
        expected_reviews = 0
        expected_state = "building"
        expected_outcome = None
    else:
        ready = board.ready(pr, sha(1))
        board.poll()
        assert board.outcome(ready) == "queued-review"
        review = board.claim("codex")
        if timing == "after_review_starts":
            pr.conflict()
            board.now[0] += CI_SILENT_SECONDS + 20
            board.poll()
            assert _merge_only_jobs(board) == []
            assert len(_active_harness_jobs(board)) == 1
            assert board.actions.pull_events == []
            assert ci_silent(board) == []
        trigger = board.approve(pr)
        board.queue.finish(review.id, owner="codex", handoff_comment_id=trigger)
        if timing == "after_approve":
            board.poll()
            assert _merge_only_jobs(board) == []
            assert board.outcome(trigger) is None
            pr.conflict()
        expected_reviews = 1
        expected_state = "fixing"
        expected_outcome = "approve-ci-base-update"

    board.poll()
    assert _merge_only_jobs(board) == []
    assert board.outcome(trigger) is None
    assert board.actions.pull_events == []
    assert ci_silent(board) == []

    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    board.poll()

    [job] = _merge_only_jobs(board)
    assert job["recipient"] == "claude"
    assert job["head"] == sha(1)
    assert job["source_comment_id"] == trigger
    assert job["dedupe_key"] == f"base-update:owner/repo\x1f42:{sha(1)}"
    detail = json.loads(job["detail"])
    assert detail["kind"] == "merge-only"
    assert detail["round"] == "1/3"
    assert board.outcome(trigger) == expected_outcome
    assert board.state("42")["workflow_state"] == expected_state
    assert board.state("42")["review_round"] == 0
    assert len(board.jobs("review", "42")) == expected_reviews
    assert len(_active_harness_jobs(board)) == 1
    assert board.actions.pull_events == []
    assert ci_silent(board) == []

    board.now[0] += CI_SILENT_SECONDS + 20
    board.poll()
    rebuilt_actions = _rebuild_dispatcher(board)
    board.poll()

    assert len(_merge_only_jobs(board)) == 1
    assert len(board.jobs("review", "42")) == expected_reviews
    assert len(_active_harness_jobs(board)) == 1
    assert rebuilt_actions.pull_events == []
    assert ci_silent(board) == []


def test_running_writer_blocks_conflict_repair_on_ready_and_approve(tmp_path: Path) -> None:
    board = board_with(tmp_path / "ready", on=True)
    on_base(board, "main")
    pr = board.open("42", sha(1))
    pr.ci[sha(1)] = "pending"
    board.go(pr, "go-42")
    board.poll()
    build = board.claim("claude")
    pr.conflict()
    ready = board.ready(pr, sha(1))
    board.now[0] += BASE_UPDATE_GRACE_SECONDS + 10
    board.poll()

    assert _merge_only_jobs(board) == []
    assert board.jobs("review", "42") == []
    assert board.outcome(ready) is None

    board.queue.finish(build.id, owner="claude", handoff_comment_id=ready)
    board.poll()
    assert len(_merge_only_jobs(board)) == 1
    assert board.jobs("review", "42") == []

    board2 = board_with(tmp_path / "approve", on=True)
    on_base(board2, "main")
    pr2 = built_with_ci_pending(board2, sha(1))
    board2.ready(pr2, sha(1))
    board2.poll()
    review = board2.claim("codex")
    pr2.conflict()
    approve = board2.approve(pr2)
    board2.now[0] += BASE_UPDATE_GRACE_SECONDS + 10
    board2.poll()

    assert _merge_only_jobs(board2) == []
    assert board2.outcome(approve) is None
    assert board2.state("42")["workflow_state"] == "review"

    board2.queue.finish(review.id, owner="codex", handoff_comment_id=approve)
    board2.poll()
    assert len(_merge_only_jobs(board2)) == 1
    assert board2.outcome(approve) == "approve-ci-base-update"
    assert board2.state("42")["workflow_state"] == "fixing"


@pytest.mark.parametrize(
    ("existing_action", "existing_state"),
    [
        ("fix", "queued"),
        ("fix", "running"),
        ("fix", "done"),
        ("fix", "failed"),
        ("update-from-main", "done"),
    ],
)
@pytest.mark.parametrize("trigger", ["ready", "approve"])
def test_existing_repair_blocks_second_update_and_inferred_approval(
    tmp_path: Path, existing_action: str, existing_state: str, trigger: str
) -> None:
    board = board_with(tmp_path, on=True)
    on_base(board, "main")
    pr = built_with_ci_pending(board, sha(1))

    if trigger == "ready" and existing_action == "fix":
        pr.conflict()
        first = board.ready(pr, sha(1), "ready-1")
        board.now[0] += BASE_UPDATE_GRACE_SECONDS
        board.poll()
        [job] = _merge_only_jobs(board)
        if existing_state == "running":
            board.claim("claude")
        elif existing_state == "done":
            board.finish("claude")
        elif existing_state == "failed":
            board.fail("claude")
        second = board.ready(pr, sha(1), "ready-2")
        board.now[0] += BASE_UPDATE_GRACE_SECONDS + 10
        board.poll()

        assert board.outcome(second) is None
        assert board.jobs("review", "42") == []
        assert len([row for row in _merge_only_jobs(board) if row["source_comment_id"] == second]) == 0
        assert job["source_comment_id"] == first
    else:
        if trigger == "approve":
            board.ready(pr, sha(1), "ready-1")
            board.poll()
            board.finish("codex")
        pr.conflict()
        detail = {"round": "1/3"}
        if existing_action == "fix":
            detail["kind"] = "merge-only"
        seeded = board.queue.enqueue(
            JobRequest(
                repo="owner/repo",
                ticket_id="42",
                action=existing_action,
                recipient="claude",
                source_comment_id="other-comment",
                timeout_seconds=600,
                generation=1,
                attempt=1,
                head=sha(1),
                detail=json.dumps(detail),
            ),
            dedupe_key=f"prior-base-update:owner/repo\x1f42:{sha(1)}",
        )
        if existing_state == "running":
            board.claim("claude")
        elif existing_state == "done":
            board.finish("claude")
        elif existing_state == "failed":
            board.fail("claude")
            board.queue.mark_failure_handled(seeded.id)
        comment_id = board.approve(pr) if trigger == "approve" else board.ready(pr, sha(1), "ready-2")
        board.now[0] += BASE_UPDATE_GRACE_SECONDS + 10
        board.poll()

        assert board.outcome(comment_id) is None
        if trigger == "approve":
            assert board.state("42")["workflow_state"] == "review"
        else:
            assert board.jobs("review", "42") == []
        expected_sources = ["other-comment"] if existing_action == "fix" else []
        assert [row["source_comment_id"] for row in _merge_only_jobs(board)] == expected_sources
        assert board.actions.merges == []


def test_approve_conflict_repair_recovers_idempotently_after_transient_state_error(
    tmp_path: Path,
) -> None:
    board = board_with(tmp_path, on=True)
    on_base(board, "main")
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, sha(1))
    board.poll()
    board.finish("codex")
    pr.conflict()
    approve = board.approve(pr)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS

    original = board.dispatcher._set_workflow_state
    failed_once = [False]

    def flaky_set_state(ticket, state):
        if state == "fixing" and not failed_once[0]:
            failed_once[0] = True
            raise RetryableStateError("temporary github label error")
        return original(ticket, state)

    board.dispatcher._set_workflow_state = flaky_set_state
    board.poll()
    assert failed_once == [True]
    assert len(_merge_only_jobs(board)) == 1
    assert board.outcome(approve) is None
    assert board.state("42")["workflow_state"] == "review"

    _rebuild_dispatcher(board)
    board.poll()
    assert len(_merge_only_jobs(board)) == 1
    assert board.outcome(approve) == "approve-ci-base-update"
    assert board.state("42")["workflow_state"] == "fixing"


def test_approve_conflict_repair_reconciles_after_handled_comments_abort(
    tmp_path: Path,
) -> None:
    board = board_with(tmp_path, on=True)
    on_base(board, "main")
    pr = built_with_ci_pending(board, sha(1))
    board.actions.patch_ids.update({sha(1): "a" * 40, sha(2): "a" * 40})
    board.ready(pr, sha(1), "ready-1")
    board.poll()
    review = board.claim("codex")
    pr.conflict()
    approve = board.approve(pr, "1/3", "approve-1")
    board.queue.finish(review.id, owner="codex", handoff_comment_id=approve)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS

    with board.queue.connect() as connection:
        connection.execute(
            """
            CREATE TRIGGER abort_approve_handled
            BEFORE INSERT ON handled_comments
            WHEN NEW.comment_id = 'approve-1'
            BEGIN
                SELECT RAISE(ABORT, 'inject handled_comments failure');
            END
            """
        )
        connection.commit()

    board.poll()

    assert board.state("42")["workflow_state"] == "fixing"
    assert board.outcome(approve) is None
    assert len(_merge_only_jobs(board)) == 1

    with board.queue.connect() as connection:
        connection.execute("DROP TRIGGER abort_approve_handled")
        connection.commit()

    _rebuild_dispatcher(board)
    board.poll()

    assert board.outcome(approve) == "approve-ci-base-update"
    assert board.state("42")["workflow_state"] == "fixing"
    assert len(_merge_only_jobs(board)) == 1

    fix = board.claim("claude")
    pr.push(sha(2), ci="success", state="clean")
    ready2 = board.ready(pr, sha(2), "ready-2")
    board.queue.finish(fix.id, owner="claude", handoff_comment_id=ready2)

    _rebuild_dispatcher(board)
    board.poll()

    assert board.outcome(ready2) == "approval-covers:merge-queue"
    assert len(board.jobs("review", "42")) == 1
    assert board.actions.merges == [(True, sha(2))]


def test_approve_ci_red_fix_reconciles_after_handled_comments_abort(
    tmp_path: Path,
) -> None:
    board = board_with(tmp_path, on=True)
    on_base(board, "main")
    pr = built_with_ci_pending(board, sha(1))
    board.actions.patch_ids.update({sha(1): "a" * 40, sha(2): "a" * 40})
    board.ready(pr, sha(1), "ready-1")
    board.poll()
    review = board.claim("codex")
    pr.ci[sha(1)] = "failure"
    approve = board.approve(pr, "1/3", "approve-red-1")
    board.queue.finish(review.id, owner="codex", handoff_comment_id=approve)

    with board.queue.connect() as connection:
        connection.execute(
            """
            CREATE TRIGGER abort_approve_red_handled
            BEFORE INSERT ON handled_comments
            WHEN NEW.comment_id = 'approve-red-1'
            BEGIN
                SELECT RAISE(ABORT, 'inject handled_comments failure');
            END
            """
        )
        connection.commit()

    board.poll()

    assert board.state("42")["workflow_state"] == "fixing"
    assert board.outcome(approve) is None

    with board.queue.connect() as connection:
        connection.execute("DROP TRIGGER abort_approve_red_handled")
        connection.commit()

    _rebuild_dispatcher(board)
    board.poll()

    assert board.outcome(approve) == "approve-ci-red-fix"
    assert board.state("42")["workflow_state"] == "fixing"

    fix = board.claim("claude")
    pr.push(sha(2), ci="success", state="clean")
    ready2 = board.ready(pr, sha(2), "ready-2")
    board.queue.finish(fix.id, owner="claude", handoff_comment_id=ready2)

    _rebuild_dispatcher(board)
    board.poll()

    assert board.outcome(ready2) == "approval-covers:merge-queue"
    assert len(board.jobs("review", "42")) == 1
    assert board.actions.merges == [(True, sha(2))]


def test_same_head_dirty_ready_after_finished_repair_raises_dedupe_dropped(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    pr = _built(board, sha(1))
    pr.conflict()
    del pr.ci[sha(1)]
    ready1 = board.ready(pr, sha(1), "ready-1")
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()

    fix = board.claim("claude")
    ready2 = board.ready(pr, sha(1), "ready-2")
    board.queue.finish(fix.id, owner="claude", handoff_comment_id=ready2)

    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    rebuilt_actions = _rebuild_dispatcher(board)
    board.poll()

    board.now[0] += 100_000
    rebuilt_actions = _rebuild_dispatcher(board)
    board.poll()

    assert [(row["action"], row["state"]) for row in board.jobs(number="42")] == [
        ("build", "done"),
        ("fix", "done"),
    ]
    assert len(_merge_only_jobs(board)) == 1
    assert board.outcome(ready1) is None
    assert board.outcome(ready2) is None
    assert board.state("42")["stuck"] == 0
    assert rebuilt_actions.pull_events == []
    assert ci_silent(board) == []
    [(reason, detail)] = needs_attention(board)
    assert reason == "dedupe-dropped"
    assert ready2 in detail
    assert fix.id in detail


BUGBOT = CheckRow("Cursor Bugbot", "completed", "neutral")
BUGBOT_ONLY = CIResult("pending", checks=(BUGBOT,))
NON_GATING_ONLY = CIResult("pending", checks=(CheckRow("nightly", "completed", "failure", gates=False),))
LINT_ONLY = CIResult("pending", checks=(CheckRow("lint", "completed", "success"),))
REQUIRED = ("test (*)",)


def _draft_waiting(
    tmp_path: Path,
    state: str,
    result: CIResult,
    *,
    required: tuple[str, ...] = (),
    hold: HoldConfig | None = None,
):
    board = Board(tmp_path, hold=hold)
    board.factory = replace(board.factory, ci_required_checks=required)
    snapshot = board.snapshot
    board.snapshot = lambda pr, *, fresh=False: replace(
        snapshot(pr, fresh=fresh), draft=True, pr_base="main"
    )
    pr = _built(board, sha(1))
    if state == "fixing":
        board.ready(pr, sha(1))
        board.poll()
        board.finish("codex")
        board.revise(pr, "1/3")
        board.poll()
        board.finish("claude")
        pr.push(sha(2))
    pr.ci[pr.head] = result
    ready = board.ready(pr, pr.head)
    return board, pr, ready


def _ci_wait(board: Board) -> list[tuple[str, str]]:
    with board.queue.connect() as connection:
        return [tuple(row) for row in connection.execute("SELECT reason, head FROM ci_waits")]


@pytest.mark.parametrize("state", ["building", "fixing"])
@pytest.mark.parametrize(
    ("result", "required"),
    [
        (BUGBOT_ONLY, ()),
        (BUGBOT_ONLY, REQUIRED),
        (NON_GATING_ONLY, ()),
        (LINT_ONLY, REQUIRED),
    ],
    ids=["bugbot", "bugbot-required-missing", "gates-false", "required-missing"],
)
def test_a_draft_that_turns_dirty_with_no_runnable_ci_queues_one_repair(
    tmp_path: Path, state: str, result: CIResult, required: tuple[str, ...]
) -> None:
    board, pr, ready = _draft_waiting(tmp_path, state, result, required=required)
    reviews = len(board.jobs("review", "42"))
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    assert _merge_only_jobs(board) == []
    assert _ci_wait(board) == [("ci-pending", pr.head)]
    assert board.state("42")["workflow_state"] == state

    pr.conflict()
    for _ in range(3):
        board.poll()
    _rebuild_dispatcher(board)
    board.poll()

    [job] = _merge_only_jobs(board)
    assert (job["head"], job["source_comment_id"]) == (pr.head, ready)
    assert len(board.jobs("review", "42")) == reviews
    assert needs_attention(board) == []
    assert board.jobs("ci-stale") == board.jobs("stuck") == []


@pytest.mark.parametrize(
    "result",
    [
        CIResult("pending", pending=("unit",), checks=(BUGBOT, CheckRow("unit", "in_progress"))),
        CIResult("pending", checks=(replace(BUGBOT, run_status="queued"),)),
        CIResult("pending", pending=("deploy",), checks=(BUGBOT,), statuses=(CheckRow("deploy", "queued"),)),
        CIResult("pending", checks=(CheckRow("nightly", "in_progress", gates=False),)),
        replace(BUGBOT_ONLY, observation_complete=False),
        replace(NON_GATING_ONLY, workflow_runs_error="unavailable"),
    ],
    ids=["running", "run-queued", "status-pending", "non-gating-running", "short-read", "runs-unread"],
)
def test_a_dirty_head_whose_ci_may_still_run_is_not_repaired(
    tmp_path: Path, result: CIResult
) -> None:
    board, pr, _ready = _draft_waiting(tmp_path, "building", result)
    pr.conflict()
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()

    assert _merge_only_jobs(board) == []
    assert _ci_wait(board) == [("ci-pending", pr.head)]


def test_a_repaired_bugbot_only_head_still_needs_ci_review_and_its_hold(tmp_path: Path) -> None:
    board, pr, _ready = _draft_waiting(
        tmp_path, "building", BUGBOT_ONLY, hold=HoldConfig(label="held")
    )
    pr.labels = ("held",)
    pr.conflict()
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    board.finish("claude")
    pr.push(sha(2), ci="pending")
    board.ready(pr, sha(2))
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    assert board.jobs("review", "42") == []
    assert _ci_wait(board) == [("ci-pending", sha(2))]
    assert board.state("42")["approved_head"] is None

    pr.ci[sha(2)] = "success"
    board.poll()
    [review] = board.jobs("review", "42")
    assert review["head"] == sha(2)
    assert board.state("42")["approved_head"] is None
    assert len(_merge_only_jobs(board)) == 1
    assert pr.labels == ("held",)
    assert board.actions.merges == []


def test_bugbot_only_repairs_stop_at_the_limit_and_stay_flagged(tmp_path: Path) -> None:
    board, pr, _ready = _draft_waiting(tmp_path, "building", BUGBOT_ONLY)
    pr.conflict()
    for number in (2, 3):
        board.now[0] += BASE_UPDATE_GRACE_SECONDS
        board.poll()
        board.finish("claude")
        pr.push(sha(number), state="dirty")
        pr.ci[sha(number)] = BUGBOT_ONLY
        board.ready(pr, sha(number))
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    assert board.state("42")["stuck_reason"] == "base-update-failed-2"

    for _ in range(3):
        board.now[0] += CI_STALE_SECONDS + 1
        board.poll()
    assert len(_merge_only_jobs(board)) == 2
    assert len(board.jobs("stuck")) == len(board.jobs("ci-stale")) == 1
    [(reason, detail)] = needs_attention(board)
    assert reason == "ci-stale"
    assert detail.startswith(f"CI base-update-failed-2 on {sha(3)[:12]}")


CODE_RED = CIResult(
    "failure",
    log="test (1) failed",
    failed=(FailedCheck("test (1)", cause="code"),),
    checks=(CheckRow("lint", "completed", "success"), CheckRow("test (1)", "completed", "failure")),
)


@pytest.mark.parametrize(
    ("state", "start_before_ci"), [("building", False), ("building", True), ("fixing", True)]
)
@pytest.mark.parametrize("repair", ["queued", "running", "link-dropped"])
@pytest.mark.parametrize(
    ("result", "mergeable_state"),
    [
        (CODE_RED, "dirty"),
        (CIResult("success"), "clean"),
        (LINT_ONLY, "unknown"),
        (CIResult("pending", pending=("test (1)",)), "dirty"),
    ],
    ids=["red", "green", "unknown", "ci-started"],
)
def test_a_ready_waits_for_its_repair_whatever_ci_and_mergeability_read(
    tmp_path: Path,
    state: str,
    start_before_ci: bool,
    repair: str,
    result: CIResult,
    mergeable_state: str,
) -> None:
    board, pr, ready = _draft_waiting(tmp_path, state, LINT_ONLY, required=REQUIRED)
    pr.conflict()
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    [job] = _merge_only_jobs(board)
    before = [row["id"] for row in board.jobs(number="42")]
    board.factory = replace(board.factory, start_before_ci=start_before_ci)
    if repair == "running":
        board.claim("claude")
    elif repair == "link-dropped":
        config, findings = load_machines_yml(box_machines(tmp_path))
        assert config is not None, findings
        DevicePool(board.queue, config)
        board.fail("claude")
        with board.queue.connect() as connection:
            record_job_event(connection, job["id"], LINK_DROP, "ssh link dropped", board.now[0])
            connection.commit()

    pr.ci[pr.head] = result
    pr.mergeable_state = mergeable_state
    for _ in range(2):
        board.poll()
    _rebuild_dispatcher(board)
    board.poll()

    assert [row["id"] for row in board.jobs(number="42")] == before
    assert board.outcome(ready) is None
    assert board.state("42")["workflow_state"] == state


@pytest.mark.parametrize(
    ("result", "action", "outcome"),
    [(CODE_RED, "fix", "queued-ci-fix"), (CIResult("success"), "review", "queued-review")],
    ids=["red", "green"],
)
def test_a_ready_is_routed_once_its_repair_ends_on_the_same_head(
    tmp_path: Path, result: CIResult, action: str, outcome: str
) -> None:
    board, pr, ready = _draft_waiting(tmp_path, "building", LINT_ONLY, required=REQUIRED)
    pr.conflict()
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    repair = board.claim("claude")
    pr.ci[pr.head] = result
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    assert [row["id"] for row in _active_harness_jobs(board)] == [repair.id]

    board.queue.finish(repair.id, owner="claude", handoff_comment_id=ready)
    board.poll()
    board.poll()

    assert board.outcome(ready) == outcome
    assert [row["action"] for row in _active_harness_jobs(board)] == [action]
