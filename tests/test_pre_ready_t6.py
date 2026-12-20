from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatcher import CIResult, Dispatcher, TrackedTicket
from lib.factory_md import CheckCommand, HoldConfig
from lib.queue import PRE_READY_FAILED, PRE_READY_PASSED, Job, JobRequest, SQLiteJobQueue
from tests.merge_queue_support import APPROVE, PR, sha
from tests.qa_support import qa_config, scenarios
from tests.test_ci_rerun import RerunBoard, stopped_poll
from tests.test_dispatcher import READY, RETRY, TRUSTED_LOGINS, comment, handled_outcome, setup, ticket
from tests.test_hold_merge_queue import APPROVER

pytestmark = pytest.mark.job_bound

HEAD = "a" * 40


def _failed_build(
    queue: SQLiteJobQueue, *, refused: str | None, passed: str | None = None
) -> Job:
    queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="build",
            recipient="claude",
            source_comment_id="build-source",
            timeout_seconds=5400,
            detail="{}",
        ),
        dedupe_key="build-seed",
    )
    build = queue.claim("claude")
    assert build is not None
    if refused is not None:
        queue.record_invalid_handoff(
            build.id,
            owner="claude",
            comment_id=refused,
            detail="pre_ready failed: exit 1",
            event=PRE_READY_FAILED,
        )
    if passed is not None:
        queue.record_head_check(build.id, event=PRE_READY_PASSED, comment_id=passed, head=HEAD)
    queue.finish(build.id, owner="claude", handoff_comment_id=None)
    return build


def _ready(comment_id: str) -> TrackedTicket:
    return ticket(
        comment(comment_id, READY.format(head=HEAD), author="claude-login", created_at=200),
        head=HEAD,
        ci={HEAD: CIResult("success")},
    )


def _with_pre_ready(snapshot: TrackedTicket) -> TrackedTicket:
    return replace(
        snapshot, factory=replace(snapshot.factory, pre_ready=CheckCommand("make check", 60))
    )


def _state(queue: SQLiteJobQueue, job_id: str) -> tuple[str, str | None]:
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT state, handoff_comment_id FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
    return str(row["state"]), row["handoff_comment_id"]


def _reviews(queue: SQLiteJobQueue) -> int:
    with queue.connect() as connection:
        return connection.execute("SELECT count(*) FROM jobs WHERE action = 'review'").fetchone()[0]


def _settle(dispatcher, snapshot: TrackedTicket) -> None:
    dispatcher.process(snapshot)
    dispatcher.reconcile_jobs()
    dispatcher.process(snapshot)


def test_a_failed_build_whose_ready_pre_ready_refused_is_not_done_from_it(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    build = _failed_build(queue, refused="ready-1")
    snapshot = _ready("ready-1")

    _settle(dispatcher, snapshot)

    assert dispatcher._handoff_candidate(build, snapshot) is None
    assert _state(queue, build.id)[1] is None
    assert handled_outcome(queue, "ready-1") == "rejected-unregistered-ready"
    assert _reviews(queue) == 0


def test_a_failed_build_with_the_same_ready_unrefused_is_done_from_it(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    build = _failed_build(queue, refused=None)
    snapshot = _ready("ready-1")

    _settle(dispatcher, snapshot)

    assert _state(queue, build.id) == ("done", "ready-1")
    assert handled_outcome(queue, "ready-1") == "queued-review"
    assert _reviews(queue) == 1


def test_a_refusal_of_another_ready_does_not_hide_this_one(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    build = _failed_build(queue, refused="ready-10")
    snapshot = _ready("ready-1")

    _settle(dispatcher, snapshot)

    assert _state(queue, build.id) == ("done", "ready-1")
    assert handled_outcome(queue, "ready-1") == "queued-review"


def test_with_pre_ready_set_a_ready_never_checked_does_not_settle(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    build = _failed_build(queue, refused=None)
    snapshot = _with_pre_ready(_ready("ready-1"))

    _settle(dispatcher, snapshot)

    assert _state(queue, build.id)[1] is None
    assert _reviews(queue) == 0


def test_with_pre_ready_set_a_ready_that_passed_settles(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    build = _failed_build(queue, refused=None, passed="ready-1")
    snapshot = _with_pre_ready(_ready("ready-1"))

    _settle(dispatcher, snapshot)

    assert _state(queue, build.id) == ("done", "ready-1")
    assert handled_outcome(queue, "ready-1") == "queued-review"
    assert _reviews(queue) == 1


def test_with_pre_ready_set_a_pass_for_another_ready_does_not_settle_this_one(
    tmp_path: Path,
) -> None:
    dispatcher, queue = setup(tmp_path)
    build = _failed_build(queue, refused=None, passed="ready-10")
    snapshot = _with_pre_ready(_ready("ready-1"))

    _settle(dispatcher, snapshot)

    assert _state(queue, build.id)[1] is None
    assert _reviews(queue) == 0


def failed_pre_ready(tmp_path: Path, ci: str = "success") -> tuple[RerunBoard, PR, str]:
    board = RerunBoard(tmp_path, hold=HoldConfig(approver=APPROVER, paths=("src/**/*.tsx",)))
    board.factory = replace(
        board.factory,
        pre_ready=CheckCommand("make check", 60),
        qa=qa_config(gate="report"),
    )
    pr = board.open("42", sha(1))
    pr.changed_files = ("src/App.tsx",)
    board.go(pr, "go")
    board.poll()
    build = board.claim("claude")
    pr.push(sha(2), ci=ci)
    ready_id = board.ready(pr, sha(2), body=scenarios("qa-1"))
    board.queue.record_invalid_handoff(
        build.id,
        owner="claude",
        comment_id=ready_id,
        detail="pre_ready failed: exit 1",
        event=PRE_READY_FAILED,
    )
    board.queue.finish(build.id, owner="claude", handoff_comment_id=None)
    return board, pr, ready_id


def _rebuild_dispatcher(board: RerunBoard, db_path: Path) -> None:
    board.dispatcher = Dispatcher(
        db_path,
        board.queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=board.actions,
        grok_delivery=board.grok,
        update_classifier=board.dispatcher.update_classifier,
        log=board.log.append,
    )
    board.dispatcher.ci_rerun = board.rerun


@pytest.mark.parametrize("ci_at_failure", ["success", "pending"])
def test_a_refused_ready_on_a_green_head_queues_one_retry_and_no_review(
    tmp_path: Path, ci_at_failure: str
) -> None:
    board, pr, ready_id = failed_pre_ready(tmp_path, ci=ci_at_failure)
    db_path = tmp_path / "d.db"

    board.poll()

    assert board.outcome(ready_id) == "rejected-unregistered-ready"
    assert board.jobs("review") == []
    assert [(job["attempt"], job["state"]) for job in board.jobs("build")] == [
        (1, "failed"),
        (2, "queued"),
    ]

    for _ in range(3):
        board.poll()
    _rebuild_dispatcher(board, db_path)
    board.poll()

    assert board.jobs("review") == []
    assert [(job["attempt"], job["state"]) for job in board.jobs("build")] == [
        (1, "failed"),
        (2, "queued"),
    ]

    retry = board.claim("claude")
    assert retry.request.attempt == 2
    if ci_at_failure == "pending":
        pr.ci[sha(2)] = "success"
    board.queue.finish(retry.id, owner="claude", handoff_comment_id=None)
    board.poll()

    assert board.jobs("review") == []
    assert [(job["attempt"], job["state"]) for job in board.jobs("build")] == [
        (1, "failed"),
        (2, "failed"),
    ]
    row = board.state("42")
    assert (row["stuck"], row["stuck_reason"]) == (1, "job-failed-2")
    assert row["workflow_state"] != "review"
    assert len(board.wakes("stuck")) == 1

    for _ in range(3):
        stopped_poll(board)
    _rebuild_dispatcher(board, db_path)
    stopped_poll(board)

    assert board.jobs("review") == []
    assert len(board.jobs("build")) == 2
    assert len(board.wakes("stuck")) == 1

    approve_id = board.approve(pr)
    stopped_poll(board)

    assert board.outcome(approve_id) == "ticket-stuck"
    assert board.jobs("review") == []
    assert board.state("42")["workflow_state"] not in (
        "review",
        "merge-queue",
        "awaiting-ok",
        "handed-off",
        "merged",
    )
    assert board.actions.merges == []

    board.post(pr, "retry-1", RETRY.format(reason="Try again."), "grok-login")
    stopped_poll(board)

    assert board.state("42")["stuck"] == 0
    assert board.jobs("review") == []
    assert [job["state"] for job in board.jobs("build")] == ["failed", "failed", "queued"]


def test_a_retry_that_passes_its_check_gets_one_review_and_holds_apply(tmp_path: Path) -> None:
    board, pr, ready_1 = failed_pre_ready(tmp_path, ci="success")
    board.poll()
    assert board.outcome(ready_1) == "rejected-unregistered-ready"
    assert board.jobs("review") == []

    retry = board.claim("claude")
    assert retry.request.attempt == 2
    pr.push(sha(3))
    ready_2 = board.ready(pr, sha(3), body=scenarios("qa-1"))
    board.queue.record_head_check(retry.id, event=PRE_READY_PASSED, comment_id=ready_2, head=sha(3))
    board.queue.finish(retry.id, owner="claude", handoff_comment_id=ready_2)

    board.poll()
    for _ in range(3):
        board.poll()

    assert board.outcome(ready_2) == "queued-review"
    assert [job["head"] for job in board.jobs("review")] == [sha(3)]

    review = board.claim("codex")
    assert review.request.head == sha(3)

    stale = "approve-stale"
    board.post(pr, stale, APPROVE.format(round="1/3", head=sha(2)), "codex-login")
    board.poll()

    assert board.state("42")["workflow_state"] == "review"
    assert board.actions.merges == []
    assert board.jobs("qa") == []

    approve = board.approve(pr, "1/3")
    board.queue.finish(review.id, owner="codex", handoff_comment_id=approve)
    board.poll()

    assert board.state("42")["workflow_state"] == "awaiting-ok"
    assert board.actions.merges == []
    assert [job["head"] for job in board.jobs("review")] == [sha(3)]
    assert [job["head"] for job in board.jobs("qa")] == [sha(3)]
