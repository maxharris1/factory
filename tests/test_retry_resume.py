from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.device_monitor import DeviceMonitor
from lib.device_pool import DevicePool
from lib.dispatch.constants import (
    BASE_UPDATE_GRACE_SECONDS,
    RETRY_REJECTION_NOTES,
    STOPPED_POLL_SECONDS,
)
from lib.dispatch.types import Comment
from lib.handoff_check import body_problems, expected_for
from lib.hook_t7 import T7Hook
from lib.orch_yml import Approvals
from lib.poll_source import _linear_comment
from lib.queue import PRE_READY_FAILED, STOPPED_BY_APPROVER, Job, JobRequest
from tests.handoff_store import fitting_verdict
from tests.merge_queue_support import APPROVE, PR, REPO, Board, sha
from tests.test_approver_credential import MAX, AppFlow
from tests.test_dispatcher import GO, PLAN, RETRY, TRUSTED_LOGINS, VERDICT, handled_outcome, job_count
from tests.test_rebase_kind import REBASE
from tests.test_remote_start import FakeTransport, config_of, machines_file

REASON = RETRY.format(reason="Max: retry.")
STUCK_FIXTURE = Path(__file__).parent / "fixtures" / "comments" / "stuck.txt"


def _stuck_fix_with_unsettled_failure(b: Board, p: PR) -> None:
    b.go(p, "go")
    b.poll()
    b.finish("claude")
    b.ready(p, p.head)
    b.poll()
    b.finish("codex")
    b.revise(p, "1/3")
    b.poll()
    b.fail("claude")
    b.poll()
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()
    b.fail("claude")
    settle = b.queue.mark_failure_handled

    def crash(job_id: str) -> None:
        raise SystemExit("crash after the stuck commit")

    b.queue.mark_failure_handled = crash
    with pytest.raises(SystemExit):
        b.poll()
    b.queue.mark_failure_handled = settle
    assert b.state("42")["stuck_reason"] == "job-failed-2"


def test_retry_retires_the_failure_t6_left_unsettled(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    _stuck_fix_with_unsettled_failure(b, p)

    b.post(p, "retry-fix", REASON, "grok-login")
    b.now[0] += 600
    b.poll()

    assert b.outcome("retry-fix") == "queued-retry-fix"
    assert b.state("42")["stuck"] == 0
    job = b.claim("claude")
    p.push(sha(2))
    b.ready(p, p.head, "fixed-ready")
    b.queue.finish(job.id, owner="claude", handoff_comment_id="fixed-ready")
    b.now[0] += 600
    for _ in range(5):
        b.poll()
    assert b.outcome("fixed-ready") == "queued-review"
    assert b.queue.claim("codex") is not None


def test_retry_after_update_failed_2_queues_another_update(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.build_and_approve(p, mergeable=False)
    for n in (1, 2):
        job = b.claim("claude")
        ready = f"bad-ready-{n}"
        b.queue.finish(job.id, owner="claude", handoff_comment_id=ready)
        b.ready(p, p.head, comment_id=ready)
        b.poll()
        if n == 1:
            b.poll()
    assert b.state("42")["stuck_reason"] == "update-failed-2"

    b.post(p, "retry-update", REASON, "grok-login")
    b.now[0] += 600
    for _ in range(10):
        b.poll()

    assert b.outcome("retry-update") == "queued-retry-update-from-main"
    assert [r["state"] for r in b.jobs("update-from-main")] == ["done", "done", "queued"]
    row = b.state("42")
    assert (row["workflow_state"], row["stuck"], row["update_failures"]) == ("updating", 0, 1)
    job = b.claim("claude")
    assert job.request.action == "update-from-main"
    b.queue.finish(job.id, owner="claude", handoff_comment_id="bad-ready-3")
    b.ready(p, p.head, comment_id="bad-ready-3")
    b.poll()
    b.poll()
    assert b.state("42")["stuck_reason"] == "update-failed-2"


def test_retry_of_a_failed_plan_accepts_the_replacement_plan(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go", state="planning")
    b.poll()
    original = b.claim("claude")
    b.queue.finish(original.id, owner="claude", handoff_comment_id=None)
    b.poll()
    b.fail("claude")
    b.poll()
    assert b.state("42")["stuck_reason"] == "job-failed-2"
    b.actions.state_failures.add(("owner/repo", "plan-check"))
    b.post(p, "plan-1", PLAN.format(round=1, ac="met"), "claude-login")
    b.poll()
    b.actions.state_failures.clear()

    b.post(p, "retry-plan", REASON, "grok-login")
    b.now[0] += 600
    for _ in range(10):
        b.poll()
    assert b.outcome("retry-plan") == "queued-retry-plan"
    resumed = b.claim("claude")
    b.post(p, "plan-2", PLAN.format(round=1, ac="met"), "claude-login")
    b.queue.finish(resumed.id, owner="claude", handoff_comment_id="plan-2")
    b.poll()

    assert b.outcome("plan-2") == "queued-plan-build"
    assert b.state("42")["workflow_state"] == "building"
    assert b.claim("claude").request.action == "build"


def _stuck_update(
    b: Board, p: PR, *, pushed: str | None = None, late_from: int | None = None
) -> Comment | None:
    b.build_and_approve(p, mergeable=False)
    delayed = None
    for attempt in (1, 2):
        job = b.claim("claude")
        if attempt == 2 and pushed is not None:
            p.push(pushed)
        if attempt == late_from:
            b.ready(p, p.head, "delayed-ready")
            delayed = p.comments.pop()
        b.queue.finish(job.id, owner="claude", handoff_comment_id=None)
        for _ in range(10):
            b.poll()
    assert b.state("42")["stuck_reason"] == "update-failed-2"
    return delayed


def test_retry_of_an_update_that_pushed_a_clean_head_resumes_the_update(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    _stuck_update(b, p, pushed=sha(2))

    b.post(p, "retry-update", REASON, "grok-login")
    b.now[0] += 600
    for _ in range(10):
        b.poll()
    assert b.outcome("retry-update") == "queued-retry-update-from-main"
    job = b.claim("claude")
    assert (job.request.action, job.request.head) == ("update-from-main", sha(2))

    b.ready(p, p.head, "updated-ready")
    b.queue.finish(job.id, owner="claude", handoff_comment_id="updated-ready")
    for _ in range(5):
        b.poll()
    assert b.outcome("updated-ready") == f"approval-carried:{sha(1)[:12]}->{sha(2)[:12]}"
    assert p.merged


@pytest.mark.parametrize("late_from", [1, 2])
def test_a_late_ready_from_a_counted_update_leaves_the_retry_queued(
    tmp_path: Path, late_from: int
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    delayed = _stuck_update(b, p, late_from=late_from)

    b.post(p, "retry-update", REASON, "grok-login")
    b.now[0] += 600
    for _ in range(10):
        b.poll()
    assert delayed is not None
    p.comments.append(delayed)
    for _ in range(10):
        b.poll()

    assert b.outcome("delayed-ready") == "update-failure-counted"
    assert (b.state("42")["stuck"], b.state("42")["update_failures"]) == (0, 1)
    assert [r["state"] for r in b.jobs("update-from-main")] == ["failed", "failed", "queued"]


def _retried_review(b: Board, p: PR, *, revises: int) -> None:
    b.go(p, "go")
    b.poll()
    b.finish("claude")
    for n in range(1, revises + 1):
        b.ready(p, p.head)
        b.poll()
        b.finish("codex")
        b.revise(p, f"{n}/3")
        b.poll()
        b.finish("claude")
        p.push(sha(n + 1))
    b.actions.state_failures.add((REPO, "review"))
    ready = b.ready(p, p.head)
    b.poll()
    b.actions.state_failures.clear()
    p.comments[-1] = replace(p.comments[-1], edited_at=b.now[0])
    b.poll()
    assert b.outcome(ready) == "rejected-edited"
    assert b.state("42")["workflow_state"] == ("fixing" if revises else "building")
    b.fail("codex")
    b.poll()
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()
    b.fail("codex")
    b.poll()
    assert b.state("42")["stuck_reason"] == "job-failed-2"

    b.post(p, "retry-review", REASON, "grok-login")
    b.now[0] += 600
    b.poll()
    assert b.outcome("retry-review") == "queued-retry-review"
    b.finish("codex")


def _queued_fix_heads(b: Board) -> list[str]:
    return [row["head"] for row in b.jobs("fix") if row["state"] == "queued"]


@pytest.mark.parametrize("revises", [0, 1], ids=["building", "fixing"])
def test_a_retried_review_s_revise_queues_the_fix(tmp_path: Path, revises: int) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    _retried_review(b, p, revises=revises)
    assert b.state("42")["workflow_state"] == "review"

    b.revise(p, f"{revises + 1}/3")
    b.poll()

    assert b.outcome(f"revise-42-{revises + 1}/3") == "queued-review-fix"
    assert b.state("42")["workflow_state"] == "fixing"
    assert _queued_fix_heads(b) == [p.head]
    assert b.claim("claude").request.action == "fix"


def test_a_retried_review_s_revise_at_the_cap_caps(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    _retried_review(b, p, revises=2)

    b.revise(p, "3/3")
    b.poll()

    assert b.outcome("revise-42-3/3") == "capped-review"
    assert b.state("42")["workflow_state"] == "capped"
    assert _queued_fix_heads(b) == []


def test_a_retried_review_s_approve_ships(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    _retried_review(b, p, revises=1)

    approve = b.approve(p, "2/3")
    b.poll()

    assert b.outcome(approve) == "merge-queue"
    assert p.merged


def test_a_stale_verdict_after_a_retried_review_is_still_refused(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    _retried_review(b, p, revises=1)

    for comment_id, round_text, head in (
        ("old-head", "2/3", sha(1)),
        ("wrong-round", "1/3", p.head),
    ):
        body = VERDICT.format(round=round_text, head=head, verdict="REVISE", risk="high")
        b.post(p, comment_id, body, "codex-login")
        b.poll()
        assert b.outcome(comment_id) == "stale-revise"
    assert b.state("42")["workflow_state"] == "review"
    assert _queued_fix_heads(b) == []


def _fix_running_on_pc(tmp_path: Path, *, answers: bool) -> tuple[Board, PR, DevicePool, Job]:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    b.finish("claude")
    b.ready(p, p.head)
    b.poll()
    b.finish("codex")
    b.revise(p, "1/3")
    b.poll()
    pool = DevicePool(b.queue, config_of(machines_file(tmp_path, box_enabled=False)))
    claimed = pool.claim("claude")
    assert claimed is not None
    job = claimed[0]
    pool.attach_runner(job.id, owner="claude", pid=11, start="r", alive=lambda *_: False)
    pool.attach_worker(job.id, owner="claude", remote=True, tag="e" * 32)
    (tmp_path / "now").mkdir()
    now_config = config_of(machines_file(tmp_path / "now", box_enabled=False))
    b.dispatcher.devices = b.dispatcher.retry.devices = DeviceMonitor(
        pool, now_config, FakeTransport(check=1 if answers else 255), alive=lambda *_: True
    )
    b.poll()
    assert (job.request.action, b.jobs("fix")[0]["state"]) == ("fix", "running")
    return b, p, pool, job


def _disable_pc_since_last_poll(b: Board, tmp_path: Path) -> None:
    # The poll itself loses a disabled device's jobs (issue #679), so the
    # retry meets a disable made after the last poll.
    (tmp_path / "off").mkdir()
    b.dispatcher.devices.config = config_of(
        machines_file(tmp_path / "off", box_enabled=False, pc=False)
    )


def _events(b: Board, job_id: str) -> list[str]:
    with b.queue.connect() as connection:
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT event FROM job_events WHERE job_id = ? ORDER BY id", (job_id,)
            )
        ]


def _orphans(b: Board) -> list[tuple[str, str]]:
    with b.queue.connect() as connection:
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'device_orphans'"
        ).fetchone() is None:
            return []
        return [
            (str(row[0]), str(row[1]))
            for row in connection.execute("SELECT job_id, device FROM device_orphans")
        ]


@pytest.mark.parametrize(
    ("answers", "pc_enabled"), [(False, True), (True, False)], ids=["unreachable", "disabled"]
)
def test_retry_requeues_a_job_stranded_on_its_device(
    tmp_path: Path, answers: bool, pc_enabled: bool
) -> None:
    b, p, pool, job = _fix_running_on_pc(tmp_path, answers=answers)
    if not pc_enabled:
        _disable_pc_since_last_poll(b, tmp_path)

    b.post(p, "retry-1", REASON, "grok-login")
    b.poll()

    assert b.outcome("retry-1") == "queued-retry-stranded"
    [row] = b.jobs("fix")
    assert (row["id"], row["state"], row["attempt"], row["generation"]) == (
        job.id, "queued", job.request.attempt, job.request.generation,
    )
    assert _orphans(b) == [(job.id, "pc")]
    assert _events(b, job.id)[-2:] == ["device-lost", "requeued-link-drop"]
    assert pool.claim("claude") is None
    state = b.state("42")
    assert (state["workflow_state"], state["stuck"]) == ("fixing", 0)

    with b.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = 'retry-1'")
    b.poll()

    assert b.outcome("retry-1") == "queued-retry-stranded"
    assert [r["state"] for r in b.jobs("fix")] == ["queued"]
    assert _events(b, job.id).count("requeued-link-drop") == 1


def test_retry_still_refuses_a_job_on_a_reachable_enabled_device(tmp_path: Path) -> None:
    b, p, pool, job = _fix_running_on_pc(tmp_path, answers=True)

    b.post(p, "retry-1", REASON, "grok-login")
    b.poll()

    assert b.outcome("retry-1") == "rejected-retry-not-stuck"
    assert [r["state"] for r in b.jobs("fix")] == ["running"]
    placement = pool.placement(job.id)
    assert placement is not None and placement.device == "pc"


@pytest.mark.parametrize(
    ("answers", "pc_enabled"), [(False, True), (True, False)], ids=["unreachable", "disabled"]
)
def test_retry_of_a_stranded_job_on_a_stuck_ticket_lets_the_replacement_resume_it(
    tmp_path: Path, answers: bool, pc_enabled: bool
) -> None:
    b, p, pool, job = _fix_running_on_pc(tmp_path, answers=answers)
    b.dispatcher.hooks = (T7Hook(),)
    b.post(p, "stuck-report", STUCK_FIXTURE.read_text(), "grok-login")
    b.poll()
    assert b.state("42")["stuck"] == 1
    if not pc_enabled:
        _disable_pc_since_last_poll(b, tmp_path)

    b.post(p, "retry-1", REASON, "grok-login")
    b.now[0] += 600
    b.poll()

    assert b.outcome("retry-1") == "queued-retry-stranded"
    state = b.state("42")
    assert (state["workflow_state"], state["stuck"], state["stuck_reason"]) == (
        "fixing", 0, None,
    )
    [row] = b.jobs("fix")
    assert (row["state"], row["attempt"], row["generation"]) == (
        "queued", job.request.attempt, job.request.generation,
    )
    box = DevicePool(b.queue, config_of(machines_file(tmp_path / "now", box_enabled=True)))
    claimed = box.claim("claude")
    assert claimed is not None
    replacement, placed = claimed
    assert (replacement.id, placed.device) == (job.id, "box")
    p.push(sha(2))
    b.ready(p, p.head, "replacement-ready")
    b.queue.finish(replacement.id, owner="claude", handoff_comment_id="replacement-ready")
    b.now[0] += 600
    b.poll()

    assert b.outcome("replacement-ready") == "queued-review"
    assert b.state("42")["stuck"] == 0


@pytest.mark.job_bound
def test_retry_of_a_stranded_job_that_posted_its_ready_settles_it_instead_of_rerunning(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    config = config_of(machines_file(tmp_path))
    pool = DevicePool(b.queue, config)
    b.dispatcher.devices = b.dispatcher.retry.devices = DeviceMonitor(
        pool, config, FakeTransport(check=255), alive=lambda *_: True
    )
    claimed = pool.claim("claude")
    assert claimed is not None
    job, placed = claimed
    assert placed.device == "pc"
    pool.attach_runner(job.id, owner="claude", pid=11, start="r", alive=lambda *_: False)
    pool.attach_worker(job.id, owner="claude", remote=True, tag="e" * 32)
    b.poll()
    b.ready(p, p.head)
    b.post(p, "retry-1", REASON, "grok-login")
    b.poll()

    assert b.outcome("retry-1") == "retried-stranded-posted"
    assert pool.claim("claude") is None
    b.poll()

    [build] = b.jobs("build")
    assert build["state"] == "done"
    assert [r["state"] for r in b.jobs("review")] == ["queued"]
    assert pool.claim("claude") is None


LEFTOVER_TAG = "e" * 32


def _running_with_leftovers(
    b: Board, tmp_path: Path, recipient: str
) -> tuple[DevicePool, FakeTransport, Job]:
    config = config_of(machines_file(tmp_path))
    pool = DevicePool(b.queue, config)
    transport = FakeTransport(check=1)
    b.dispatcher.devices = b.dispatcher.retry.devices = DeviceMonitor(pool, config, transport, alive=lambda *_: False)
    claimed = pool.claim(recipient)
    assert claimed is not None
    job, placed = claimed
    assert placed.device == "pc"
    pool.attach_runner(job.id, owner=recipient, pid=11, start="r", alive=lambda *_: False)
    pool.attach_worker(job.id, owner=recipient, remote=True, tag=LEFTOVER_TAG)
    b.poll()
    assert _job_state(b, job.id) == "running"
    return pool, transport, job


def _answer(b: Board, recipient: str, comment_id: str) -> None:
    job = b.claim(recipient)
    b.queue.finish(job.id, owner=recipient, handoff_comment_id=comment_id)


def _job_state(b: Board, job_id: str) -> str:
    [row] = [row for row in b.jobs() if row["id"] == job_id]
    return str(row["state"])


def _handoff(b: Board, job_id: str) -> str | None:
    [row] = [row for row in b.jobs() if row["id"] == job_id]
    return row["handoff_comment_id"]


def _stops(transport: FakeTransport) -> int:
    return sum(1 for kind, _user, _alias in transport.calls if kind == "stop")


@pytest.mark.job_bound
def test_4f441ac6_a_dead_runner_with_tagged_leftovers_settles_from_its_posted_ready(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    pool, transport, build = _running_with_leftovers(b, tmp_path, "claude")
    p.push(sha(2))
    ready = b.ready(p, p.head)
    b.poll()

    assert _job_state(b, build.id) == "done"
    assert _handoff(b, build.id) == ready
    events = _events(b, build.id)
    assert events.index("dead") < events.index("done-from-ready")
    assert pool.placement(build.id) is None
    assert _orphans(b) == [(build.id, "pc")]

    b.poll()

    assert _stops(transport) >= 1
    assert b.outcome(ready) == "queued-review"
    assert [r["state"] for r in b.jobs("review")] == ["queued"]
    assert b.jobs("review")[0]["head"] == sha(2)


@pytest.mark.job_bound
def test_settling_from_a_posted_ready_is_idempotent_across_polls(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    _pool, _transport, build = _running_with_leftovers(b, tmp_path, "claude")
    p.push(sha(2))
    ready = b.ready(p, p.head)
    for _ in range(4):
        b.poll()

    assert b.outcome(ready) == "queued-review"
    assert [r["state"] for r in b.jobs("review")] == ["queued"]
    events = _events(b, build.id)
    assert (events.count("dead"), events.count("done-from-ready")) == (1, 1)
    assert _job_state(b, build.id) == "done"


def _review_running_with_leftovers(
    b: Board, tmp_path: Path
) -> tuple[PR, DevicePool, FakeTransport, Job]:
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    _answer(b, "claude", b.ready(p, p.head))
    b.poll()
    pool, transport, review = _running_with_leftovers(b, tmp_path, "codex")
    assert review.request.action == "review"
    return p, pool, transport, review


@pytest.mark.job_bound
def test_a_dead_reviewer_with_tagged_leftovers_settles_from_its_posted_verdict(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p, pool, transport, review = _review_running_with_leftovers(b, tmp_path)
    verdict = b.revise(p, "1/3")
    b.poll()

    assert _job_state(b, review.id) == "done"
    assert _handoff(b, review.id) == verdict
    assert "done-from-verdict" in _events(b, review.id)
    assert pool.placement(review.id) is None
    assert _orphans(b) == [(review.id, "pc")]

    b.poll()

    assert b.outcome(verdict) == "queued-review-fix"
    assert b.state("42")["workflow_state"] == "fixing"
    assert _queued_fix_heads(b) == [p.head]
    assert _stops(transport) >= 1
    review_round = b.state("42")["review_round"]

    b.poll()
    b.poll()

    assert _queued_fix_heads(b) == [p.head]
    assert len(b.jobs("fix")) == 1
    assert b.state("42")["review_round"] == review_round
    assert _events(b, review.id).count("done-from-verdict") == 1


@pytest.mark.job_bound
@pytest.mark.parametrize("refused", [False, True], ids=["unfinished", "refused"])
def test_a_dead_reviewer_with_tagged_leftovers_frees_its_slot_after_an_approve(
    tmp_path: Path, refused: bool
) -> None:
    b = Board(tmp_path)
    p, pool, transport, review = _review_running_with_leftovers(b, tmp_path)
    approve = b.approve(p)
    if refused:
        b.queue.record_invalid_handoff(
            review.id, owner="codex", comment_id=approve, detail="wrong round"
        )
    b.poll()

    assert _job_state(b, review.id) == "failed"
    assert pool.placement(review.id) is None
    assert _orphans(b) == [(review.id, "pc")]

    b.poll()

    assert [row["state"] for row in b.jobs("review")] == ["failed", "queued"]
    assert _stops(transport) >= 1
    assert b.actions.merges == []


@pytest.mark.job_bound
def test_a_dead_runner_with_tagged_leftovers_and_no_handoff_stays_running(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    pool, _transport, build = _running_with_leftovers(b, tmp_path, "claude")
    for _ in range(3):
        b.now[0] += 600
        b.poll()

    assert _job_state(b, build.id) == "running"
    assert not {"dead", "done-from-ready"} & set(_events(b, build.id))
    assert pool.placement(build.id) is not None
    assert _orphans(b) == []


@pytest.mark.job_bound
def test_a_handoff_for_another_job_does_not_settle_a_dead_runner_with_leftovers(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p, pool, _transport, review = _review_running_with_leftovers(b, tmp_path)
    for comment_id, round_text, head in (
        ("old-head", "1/3", sha(9)),
        ("other-round", "2/3", p.head),
    ):
        body = VERDICT.format(round=round_text, head=head, verdict="REVISE", risk="high")
        b.post(p, comment_id, body, "codex-login")
    b.ready(p, p.head, "builder-ready-again")
    b.poll()
    b.poll()

    assert _job_state(b, review.id) == "running"
    assert not {"dead", "done-from-verdict"} & set(_events(b, review.id))
    assert pool.placement(review.id) is not None
    assert _orphans(b) == []


@pytest.mark.job_bound
def test_a_ready_from_an_earlier_generation_does_not_settle_a_dead_runner_with_leftovers(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    _answer(b, "claude", b.ready(p, p.head))
    b.poll()
    _answer(b, "codex", b.revise(p, "1/3"))
    b.poll()
    pool, _transport, fix = _running_with_leftovers(b, tmp_path, "claude")
    assert fix.request.action == "fix"
    b.poll()
    b.poll()

    assert _job_state(b, fix.id) == "running"
    assert not {"dead", "done-from-ready"} & set(_events(b, fix.id))
    assert pool.placement(fix.id) is not None
    assert _orphans(b) == []


@pytest.mark.job_bound
def test_a_ready_at_a_superseded_head_does_not_hide_the_current_ready_from_a_dead_runner(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    pool, _transport, build = _running_with_leftovers(b, tmp_path, "claude")
    p.push(sha(2))
    superseded = b.ready(p, p.head)
    p.push(sha(3))
    ready = b.ready(p, p.head)
    for _ in range(4):
        b.poll()

    assert _job_state(b, build.id) == "done"
    assert _handoff(b, build.id) == ready
    assert pool.placement(build.id) is None
    assert b.outcome(superseded) == "stale-ready-head"
    assert b.outcome(ready) == "queued-review"
    assert [(r["state"], r["head"]) for r in b.jobs("review")] == [("queued", sha(3))]
    assert _events(b, build.id).count("dead") == 1


@pytest.mark.job_bound
def test_a_ready_its_pre_ready_check_refused_does_not_settle_a_dead_runner_with_leftovers(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    pool, _transport, build = _running_with_leftovers(b, tmp_path, "claude")
    p.push(sha(2))
    ready = b.ready(p, p.head)
    b.queue.record_invalid_handoff(
        build.id,
        owner="claude",
        comment_id=ready,
        detail="pre_ready failed: exit 1",
        event=PRE_READY_FAILED,
    )
    b.poll()
    b.poll()

    assert _job_state(b, build.id) == "running"
    assert not {"dead", "done-from-ready"} & set(_events(b, build.id))
    assert pool.placement(build.id) is not None
    assert b.jobs("review") == []


HANDOFF_ANSWERS = (
    "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator state=handed-off -->\n"
    "Taking over.\n"
)


def _start_stopped_case(b: Board, p: PR, case: str) -> Job:
    if case == "plan":
        b.go(p, "go", state="planning")
        b.poll()
        return b.claim("claude")
    if case == "build":
        b.go(p, "go")
        b.poll()
        return b.claim("claude")
    if case == "review":
        b.go(p, "go")
        b.poll()
        b.finish("claude")
        b.ready(p, p.head)
        b.poll()
        return b.claim("codex")
    if case == "fix":
        b.go(p, "go")
        b.poll()
        b.finish("claude")
        b.ready(p, p.head)
        b.poll()
        b.finish("codex")
        b.revise(p, "1/3")
        b.poll()
        return b.claim("claude")
    if case == "ci-fix-in-building":
        b.go(p, "go")
        b.poll()
        b.finish("claude")
        p.push(sha(2), ci="failure")
        b.ready(p, p.head)
        b.poll()
        return b.claim("claude")
    if case == "update-from-main":
        b.build_and_approve(p, mergeable=False)
        return b.claim("claude")
    raise AssertionError(f"unknown case {case}")


@pytest.mark.parametrize(
    ("case", "expected_action", "expected_recipient", "expected_state"),
    [
        ("plan", "plan", "claude", "planning"),
        ("build", "build", "claude", "building"),
        ("review", "review", "codex", "review"),
        ("fix", "fix", "claude", "fixing"),
        ("ci-fix-in-building", "fix", "claude", "building"),
        ("update-from-main", "update-from-main", "claude", "updating"),
    ],
)
def test_retry_replays_stopped_job_across_harness_actions(
    tmp_path: Path,
    case: str,
    expected_action: str,
    expected_recipient: str,
    expected_state: str,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    stopped = _start_stopped_case(b, p, case)
    assert stopped.request.action == expected_action
    assert b.state("42")["workflow_state"] == expected_state

    assert b.queue.stop(stopped.id, actor="max").outcome == "stopped"
    assert b.state("42")["stuck_reason"] == STOPPED_BY_APPROVER

    b.post(p, "retry-stopped", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-stopped") == f"queued-retry-{expected_action}"
    row = b.state("42")
    assert (row["workflow_state"], row["stuck"], row["stuck_reason"], row["stuck_since"]) == (
        expected_state, 0, None, None,
    )
    replayed = b.claim(expected_recipient)
    assert replayed.request.action == expected_action
    if case == "ci-fix-in-building":
        assert [r["state"] for r in b.jobs("build")] == ["done"]
    if case == "update-from-main":
        assert row["update_failures"] == 0


def test_retry_of_stopped_attempt_1_preserves_attempt_and_keeps_t6_retry(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    job = b.claim("claude")
    assert job.request.attempt == 1
    assert b.queue.stop(job.id, actor="max").outcome == "stopped"

    b.post(p, "retry-a1", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-a1") == "queued-retry-build"
    replayed = b.claim("claude")
    assert replayed.request.attempt == 1
    b.queue.finish(replayed.id, owner="claude", handoff_comment_id=None)
    b.poll()

    assert b.state("42")["stuck"] == 0
    auto_retry = b.claim("claude")
    assert (auto_retry.request.action, auto_retry.request.attempt) == ("build", 2)


def test_retry_of_stopped_attempt_2_preserves_attempt_and_parks_on_failure(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    b.fail("claude")
    b.poll()
    job = b.claim("claude")
    assert job.request.attempt == 2
    assert b.queue.stop(job.id, actor="max").outcome == "stopped"

    b.post(p, "retry-a2", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-a2") == "queued-retry-build"
    replayed = b.claim("claude")
    assert replayed.request.attempt == 2
    b.queue.finish(replayed.id, owner="claude", handoff_comment_id=None)
    b.poll()

    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"]) == (1, "job-failed-2")
    assert b.queue.claim("claude") is None


def test_retry_rejects_predating_stop_and_accepts_same_whole_second(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.now[0] = 50.0
    b.go(p, "go")
    b.poll()
    job = b.claim("claude")

    b.now[0] = 100.7
    assert b.queue.stop(job.id, actor="max").outcome == "stopped"
    assert b.state("42")["stuck_since"] == pytest.approx(100.7)

    p.comments.append(Comment(id="retry-99", author="grok-login", body=REASON, created_at=99))
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-99") == "rejected-retry-stopped"
    assert b.state("42")["stuck"] == 1
    assert b.queue.claim("claude") is None

    p.comments.append(Comment(id="retry-100", author="grok-login", body=REASON, created_at=100))
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-100") == "queued-retry-build"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"], row["stuck_since"]) == (0, None, None)
    assert b.claim("claude").request.action == "build"


def test_retry_blocks_while_cancelled_job_holds_slot_then_replays_after_release(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    pool = DevicePool(b.queue, config_of(machines_file(tmp_path)))
    claimed = pool.claim("claude")
    assert claimed is not None
    job, _placed = claimed
    assert b.queue.stop(job.id, actor="max").outcome == "stopped"

    b.post(p, "retry-held", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-held") == "rejected-retry-job-active"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"]) == (1, STOPPED_BY_APPROVER)
    assert [r["state"] for r in b.jobs("build")] == ["cancelled"]

    assert pool.release(job.id, owner="claude") is True
    b.post(p, "retry-free", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-free") == "queued-retry-build"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"], row["stuck_since"]) == (0, None, None)
    assert b.claim("claude").request.action == "build"


def test_handoff_blocks_while_cancelled_job_holds_slot_then_succeeds_after_release(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path, approvals=Approvals(logins=frozenset({"grok-login"})))
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    pool = DevicePool(b.queue, config_of(machines_file(tmp_path)))
    claimed = pool.claim("claude")
    assert claimed is not None
    job, _placed = claimed
    assert b.queue.stop(job.id, actor="max").outcome == "stopped"

    b.post(p, "handoff-held", HANDOFF_ANSWERS, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("handoff-held") == "rejected-handoff-state"
    assert b.state("42")["workflow_state"] == "building"

    assert pool.release(job.id, owner="claude") is True
    b.post(p, "handoff-free", HANDOFF_ANSWERS, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("handoff-free") == "handed-off"
    assert b.state("42")["workflow_state"] == "handed-off"


def test_leftover_slot_on_failed_job_does_not_block_retry(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    pool = DevicePool(b.queue, config_of(machines_file(tmp_path)))
    claimed = pool.claim("claude")
    assert claimed is not None
    first, _placed = claimed
    b.queue.finish(first.id, owner="claude", handoff_comment_id=None)
    assert pool.placement(first.id) is not None
    b.poll()
    b.fail("claude")
    b.poll()
    assert b.state("42")["stuck_reason"] == "job-failed-2"

    b.post(p, "retry-after-fail", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-after-fail") == "queued-retry-build"
    assert b.claim("claude").request.action == "build"


def test_retry_replays_stopped_older_review_instead_of_newer_completed_fix(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    b.factory = replace(b.factory, start_before_ci=True)
    base_snapshot = b.snapshot
    b.snapshot = lambda pr, *, fresh=False: replace(
        base_snapshot(pr, fresh=fresh), ready_starts_review=True
    )
    p = b.open("42", sha(1))
    p.ci[sha(1)] = "pending"

    b.ready(p, p.head, "ready-1")
    b.poll()
    review = b.claim("codex")
    assert review.request.action == "review"

    p.conflict()
    p.ci.clear()
    b.ready(p, p.head, "ready-2")
    b.now[0] += BASE_UPDATE_GRACE_SECONDS
    b.queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id="42",
            action="fix",
            recipient="claude",
            source_comment_id="ready-2",
            timeout_seconds=600,
            generation=review.request.generation,
            head=p.head,
            detail=json.dumps({"kind": "merge-only", "round": "1/3", "workflow_state": "fixing"}),
        ),
        dedupe_key=f"base-update:{REPO.lower()}\x1f42:{p.head}",
    )
    fix = b.claim("claude")
    assert fix.request.action == "fix"

    p.push(sha(2))
    fix_ready = b.ready(p, p.head, "ready-fix")
    b.queue.finish(fix.id, owner="claude", handoff_comment_id=fix_ready)

    assert b.queue.stop(review.id, actor="max").outcome == "stopped"

    b.post(p, "retry-stopped-review", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-stopped-review") == "queued-retry-review"
    row = b.state("42")
    assert (row["workflow_state"], row["stuck"], row["stuck_reason"], row["stuck_since"]) == (
        "review", 0, None, None,
    )
    replayed = b.claim("codex")
    assert (replayed.request.action, replayed.request.attempt, replayed.request.head) == (
        "review",
        review.request.attempt,
        sha(2),
    )
    assert json.loads(replayed.request.detail or "{}")["retry_of"] == review.id
    assert [r["state"] for r in b.jobs("fix")] == ["done"]
    expected = expected_for(replayed, "codex-bot")
    assert (expected.head, expected.round) == (sha(2), "1/3")
    verdict_body = fitting_verdict(VERDICT.format(
        round=expected.round, head=expected.head, verdict="REVISE", risk="high"
    ))
    assert body_problems(expected, verdict_body) == []
    b.post(p, "revise-replayed-older", verdict_body, "codex-login")
    b.queue.finish(replayed.id, owner="codex", handoff_comment_id="revise-replayed-older")
    b.poll()
    assert b.outcome("revise-replayed-older") == "queued-review-fix"
    assert b.state("42")["workflow_state"] == "fixing"
    assert b.claim("claude").request.action == "fix"


def test_retry_replays_stopped_older_plan_instead_of_newer_completed_build(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    assert plan.request.action == "plan"

    b.go(p, "go-build", state="building")
    b.poll()
    build = b.claim("claude")
    assert build.request.action == "build"
    b.queue.finish(build.id, owner="claude", handoff_comment_id="build-ready")

    assert b.queue.stop(plan.id, actor="max").outcome == "stopped"

    b.post(p, "retry-stopped-plan", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-stopped-plan") == "queued-retry-plan"
    row = b.state("42")
    assert (row["workflow_state"], row["stuck"], row["stuck_reason"], row["stuck_since"]) == (
        "planning", 0, None, None,
    )
    replayed = b.claim("claude")
    assert (replayed.request.action, replayed.request.attempt) == ("plan", plan.request.attempt)
    assert json.loads(replayed.request.detail or "{}")["retry_of"] == plan.id
    assert [r["state"] for r in b.jobs("build")] == ["done"]


def test_retry_stopped_ticket_never_replays_other_job_when_stop_target_missing(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build", state="building")
    b.poll()
    build = b.claim("claude")
    b.queue.finish(build.id, owner="claude", handoff_comment_id="build-ready")

    with b.queue.connect() as connection:
        connection.execute(
            """
            UPDATE ticket_state
            SET stuck = 1,
                stuck_reason = ?,
                stuck_source_comment_id = 'stop:deadbeef',
                stuck_since = ?
            WHERE repo = ? AND ticket_id = '42'
            """,
            (STOPPED_BY_APPROVER, b.now[0], REPO.lower()),
        )

    b.post(p, "retry-missing-target", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-missing-target") == "retried-no-job"
    assert [r["state"] for r in b.jobs("build")] == ["done"]


def test_retry_blocks_stranded_recovery_while_cancelled_job_holds_slot(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    pool = DevicePool(b.queue, config_of(machines_file(tmp_path, box_enabled=False)))

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan_claimed = pool.claim("claude")
    assert plan_claimed is not None
    plan, _ = plan_claimed

    b.go(p, "go-build", state="building")
    b.poll()
    build_claimed = pool.claim("claude")
    assert build_claimed is not None
    build, _ = build_claimed

    assert b.queue.stop(plan.id, actor="max").outcome == "stopped"
    assert pool.placement(plan.id) is not None

    off = tmp_path / "off"
    off.mkdir()
    monitor = DeviceMonitor(
        pool,
        config_of(machines_file(off, box_enabled=True, pc=False)),
        FakeTransport(check=255),
        alive=lambda *_: True,
    )
    b.dispatcher.devices = b.dispatcher.retry.devices = monitor

    b.post(p, "retry-held-stranded", REASON, "grok-login")
    b.dispatcher.process(b.snapshot(p))

    assert b.outcome("retry-held-stranded") == "rejected-retry-job-active"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"]) == (1, STOPPED_BY_APPROVER)
    assert pool.placement(plan.id) is not None
    assert [r["state"] for r in b.jobs("build")] == ["running"]
    assert [r["state"] for r in b.jobs("plan")] == ["cancelled"]


def test_retry_blocks_non_stuck_stranded_recovery_while_cancelled_job_holds_slot(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    pool = DevicePool(b.queue, config_of(machines_file(tmp_path, box_enabled=False)))

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan_claimed = pool.claim("claude")
    assert plan_claimed is not None
    plan, _ = plan_claimed

    b.go(p, "go-build", state="building")
    b.poll()
    build_claimed = pool.claim("claude")
    assert build_claimed is not None
    _build, _ = build_claimed

    assert b.queue.stop(plan.id, actor="max").outcome == "stopped"
    with b.queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET stuck = 0, stuck_reason = NULL, stuck_since = NULL "
            "WHERE repo = ? AND ticket_id = '42'",
            (REPO.lower(),),
        )

    off = tmp_path / "off"
    off.mkdir()
    monitor = DeviceMonitor(
        pool,
        config_of(machines_file(off, box_enabled=True, pc=False)),
        FakeTransport(check=255),
        alive=lambda *_: True,
    )
    b.dispatcher.devices = b.dispatcher.retry.devices = monitor

    b.post(p, "retry-non-stuck-held", REASON, "grok-login")
    b.dispatcher.process(b.snapshot(p))

    assert b.outcome("retry-non-stuck-held") == "rejected-retry-job-active"
    assert pool.placement(plan.id) is not None
    assert [r["state"] for r in b.jobs("build")] == ["running"]


def test_retry_stopped_ticket_rejects_stranded_other_job_even_after_slot_release(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    pool = DevicePool(b.queue, config_of(machines_file(tmp_path, box_enabled=False)))

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan_claimed = pool.claim("claude")
    assert plan_claimed is not None
    plan, _ = plan_claimed

    b.go(p, "go-build", state="building")
    b.poll()
    build_claimed = pool.claim("claude")
    assert build_claimed is not None
    _build, _ = build_claimed

    assert b.queue.stop(plan.id, actor="max").outcome == "stopped"
    assert pool.release(plan.id, owner="claude") is True

    off = tmp_path / "off"
    off.mkdir()
    monitor = DeviceMonitor(
        pool,
        config_of(machines_file(off, box_enabled=True, pc=False)),
        FakeTransport(check=255),
        alive=lambda *_: True,
    )
    b.dispatcher.devices = b.dispatcher.retry.devices = monitor

    b.post(p, "retry-other-stranded", REASON, "grok-login")
    b.dispatcher.process(b.snapshot(p))

    assert b.outcome("retry-other-stranded") == "rejected-retry-job-active"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"]) == (1, STOPPED_BY_APPROVER)
    assert [r["state"] for r in b.jobs("build")] == ["running"]


def test_retry_rejects_linear_subsecond_retry_predating_stop_and_accepts_later(
    tmp_path: Path,
) -> None:
    trusted = {
        **TRUSTED_LOGINS,
        "linear": {"linear:max": frozenset({"grok-bot"})},
    }
    b = Board(tmp_path, trusted_logins=trusted)
    p = b.open("42", sha(1))
    b.now[0] = 50.0
    b.go(p, "go")
    b.poll()
    job = b.claim("claude")

    early_ms = _linear_comment(
        {
            "id": "linear-retry-123",
            "body": REASON,
            "createdAt": "1970-01-01T00:01:40.123Z",
            "user": {"id": "max"},
        }
    )
    early_zero_ms = _linear_comment(
        {
            "id": "linear-retry-000",
            "body": REASON,
            "createdAt": "1970-01-01T00:01:40.000Z",
            "user": {"id": "max"},
        }
    )
    assert early_ms is not None and early_zero_ms is not None
    p.comments.append(early_ms)

    b.now[0] = 100.8
    assert b.queue.stop(job.id, actor="max").outcome == "stopped"

    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("linear-retry-123") == "rejected-retry-stopped"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"]) == (1, STOPPED_BY_APPROVER)
    assert b.queue.claim("claude") is None

    p.comments.append(early_zero_ms)
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("linear-retry-000") == "rejected-retry-stopped"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"]) == (1, STOPPED_BY_APPROVER)
    assert b.queue.claim("claude") is None

    later_ms = _linear_comment(
        {
            "id": "linear-retry-900",
            "body": REASON,
            "createdAt": "1970-01-01T00:01:40.900Z",
            "user": {"id": "max"},
        }
    )
    assert later_ms is not None
    p.comments.append(later_ms)
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("linear-retry-900") == "queued-retry-build"
    assert b.state("42")["stuck"] == 0
    assert b.claim("claude").request.action == "build"


def test_retry_rejects_same_second_github_retry_handled_before_stop(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.now[0] = 50.0
    b.go(p, "go")
    b.poll()
    job = b.claim("claude")

    b.now[0] = 100.8
    assert b.queue.stop(job.id, actor="max").outcome == "stopped"

    with b.queue.connect() as connection:
        connection.execute(
            "INSERT INTO handled_times VALUES (?, ?, ?, ?)",
            (REPO.lower(), "42", "retry-seen-early", 100.2),
        )

    p.comments.append(
        Comment(id="retry-seen-early", author="grok-login", body=REASON, created_at=100)
    )
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-seen-early") == "rejected-retry-stopped"
    assert b.state("42")["stuck"] == 1
    assert b.queue.claim("claude") is None


def test_dispatcher_predates_preserves_subsecond_linear_ordering(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    ticket = b.snapshot(p)

    early_ms = _linear_comment(
        {
            "id": "lin-123",
            "body": REASON,
            "createdAt": "1970-01-01T00:01:40.123Z",
            "user": {"id": "max"},
        }
    )
    early_zero = _linear_comment(
        {
            "id": "lin-000",
            "body": REASON,
            "createdAt": "1970-01-01T00:01:40.000Z",
            "user": {"id": "max"},
        }
    )
    later_ms = _linear_comment(
        {
            "id": "lin-900",
            "body": REASON,
            "createdAt": "1970-01-01T00:01:40.900Z",
            "user": {"id": "max"},
        }
    )
    gh_same_sec = Comment(id="gh-100", author="grok-login", body=REASON, created_at=100)
    assert early_ms is not None and early_zero is not None and later_ms is not None

    assert b.dispatcher._predates(ticket, early_ms, 100.8) is True
    assert b.dispatcher._predates(ticket, early_zero, 100.8) is True
    assert b.dispatcher._predates(ticket, later_ms, 100.8) is False
    assert b.dispatcher._predates(ticket, gh_same_sec, 100.8) is False


def test_retry_stopped_fix_after_later_planning_restores_fixing_and_advances_ready(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review = b.claim("codex")
    b.revise(p, "1/3")
    b.queue.finish(review.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    fix = b.claim("claude")
    assert fix.request.action == "fix"
    assert b.state("42")["workflow_state"] == "fixing"

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    assert plan.request.action == "plan"
    assert b.state("42")["workflow_state"] == "planning"

    assert b.queue.stop(plan.id, actor="max").outcome == "stopped"
    b.now[0] += 1
    assert b.queue.stop(fix.id, actor="max").outcome == "stopped"

    b.post(p, "retry-stopped-fix", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-stopped-fix") == "queued-retry-fix"
    assert b.state("42")["workflow_state"] == "fixing"
    replayed = b.claim("claude")
    assert replayed.request.action == "fix"
    assert json.loads(replayed.request.detail or "{}")["retry_of"] == fix.id

    p.push(sha(2))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(replayed.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()

    assert b.outcome(ready_2) == "queued-review"
    assert b.state("42")["workflow_state"] == "review"
    assert b.claim("codex").request.action == "review"


def test_retry_stopped_ci_fix_in_building_after_later_planning_restores_building_and_advances(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build = b.claim("claude")
    p.push(sha(2), ci="failure")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    ci_fix = b.claim("claude")
    assert ci_fix.request.action == "fix"
    assert b.state("42")["workflow_state"] == "building"

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    assert b.state("42")["workflow_state"] == "planning"

    assert b.queue.stop(plan.id, actor="max").outcome == "stopped"
    b.now[0] += 1
    assert b.queue.stop(ci_fix.id, actor="max").outcome == "stopped"

    b.post(p, "retry-ci-fix", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-ci-fix") == "queued-retry-fix"
    assert b.state("42")["workflow_state"] == "building"
    replayed = b.claim("claude")
    assert json.loads(replayed.request.detail or "{}")["retry_of"] == ci_fix.id

    p.push(sha(3))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(replayed.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()

    assert b.outcome(ready_2) == "queued-review"
    assert b.state("42")["workflow_state"] == "review"
    assert b.claim("codex").request.action == "review"


def test_retry_stopped_fix_after_waiting_max_restores_fixing_and_clears_pause(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review = b.claim("codex")
    b.revise(p, "1/3")
    b.queue.finish(review.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    fix = b.claim("claude")

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    q_body = (
        "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n"
        "Clarify scope?\n"
    )
    b.post(p, "plan-q", q_body, "claude-login")
    b.queue.finish(plan.id, owner="claude", handoff_comment_id="plan-q")
    b.poll()
    assert b.state("42")["workflow_state"] == "waiting-max"
    assert b.state("42")["paused_action"] == "plan"

    assert b.queue.stop(fix.id, actor="max").outcome == "stopped"
    b.post(p, "retry-after-wait", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-after-wait") == "queued-retry-fix"
    row = b.state("42")
    assert (row["workflow_state"], row["paused_action"], row["paused_question_id"]) == (
        "fixing",
        None,
        None,
    )
    replayed = b.claim("claude")
    p.push(sha(2))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(replayed.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()

    assert b.outcome(ready_2) == "queued-review"
    assert b.state("42")["workflow_state"] == "review"
    assert b.claim("codex").request.action == "review"


def test_retry_stopped_older_review_after_round_advances_aligns_round_and_advances(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build_1 = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build_1.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review_1 = b.claim("codex")
    assert json.loads(review_1.request.detail or "{}")["round"] == "1/3"

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    b.post(p, "plan-1", PLAN.format(round=1, ac="met"), "claude-login")
    b.queue.finish(plan.id, owner="claude", handoff_comment_id="plan-1")
    b.poll()
    build_2 = b.claim("claude")
    p.push(sha(2))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(build_2.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()
    review_2 = b.claim("codex")
    b.revise(p, "1/3")
    b.queue.finish(review_2.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    fix = b.claim("claude")
    assert b.state("42")["review_round"] == 1
    assert b.state("42")["workflow_state"] == "fixing"

    assert b.queue.stop(fix.id, actor="max").outcome == "stopped"
    b.now[0] += 1
    assert b.queue.stop(review_1.id, actor="max").outcome == "stopped"

    b.post(p, "retry-old-review", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-old-review") == "queued-retry-review"
    assert b.state("42")["workflow_state"] == "review"
    replayed = b.claim("codex")
    expected = expected_for(replayed, "codex-bot")
    assert replayed.request.head == sha(2)
    assert (expected.head, expected.round) == (sha(2), "2/3")
    assert json.loads(replayed.request.detail or "{}")["retry_of"] == review_1.id
    assert json.loads(replayed.request.detail or "{}")["round"] == "2/3"

    verdict_body = fitting_verdict(VERDICT.format(
        round=expected.round, head=expected.head, verdict="REVISE", risk="high"
    ))
    assert body_problems(expected, verdict_body) == []
    b.post(p, "revise-replayed-2", verdict_body, "codex-login")
    b.queue.finish(replayed.id, owner="codex", handoff_comment_id="revise-replayed-2")
    b.poll()

    assert b.outcome("revise-replayed-2") == "queued-review-fix"
    assert b.state("42")["workflow_state"] == "fixing"
    assert b.claim("claude").request.action == "fix"


def test_retry_legacy_stopped_fix_without_recorded_state_still_distinguishes_context(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review = b.claim("codex")
    b.revise(p, "1/3")
    b.queue.finish(review.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    fix = b.claim("claude")

    detail = json.loads(fix.request.detail or "{}")
    detail.pop("workflow_state", None)
    with b.queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps(detail, separators=(",", ":"), sort_keys=True), fix.id),
        )

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    assert b.queue.stop(plan.id, actor="max").outcome == "stopped"
    b.now[0] += 1
    assert b.queue.stop(fix.id, actor="max").outcome == "stopped"

    b.post(p, "retry-legacy-fix", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-legacy-fix") == "queued-retry-fix"
    assert b.state("42")["workflow_state"] == "fixing"
    replayed = b.claim("claude")
    p.push(sha(2))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(replayed.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()

    assert b.outcome(ready_2) == "queued-review"
    assert b.state("42")["workflow_state"] == "review"


def test_retry_stopped_revise_fix_after_later_building_restores_fixing_and_advances(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review = b.claim("codex")
    b.revise(p, "1/3")
    b.queue.finish(review.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    fix = b.claim("claude")
    assert b.state("42")["workflow_state"] == "fixing"

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    b.post(p, "plan-1", PLAN.format(round=1, ac="met"), "claude-login")
    b.queue.finish(plan.id, owner="claude", handoff_comment_id="plan-1")
    b.poll()
    later_build = b.claim("claude")
    assert later_build.request.action == "build"
    assert b.state("42")["workflow_state"] == "building"

    assert b.queue.stop(later_build.id, actor="max").outcome == "stopped"
    b.now[0] += 1
    assert b.queue.stop(fix.id, actor="max").outcome == "stopped"

    b.post(p, "retry-revise-fix", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-revise-fix") == "queued-retry-fix"
    assert b.state("42")["workflow_state"] == "fixing"
    replayed = b.claim("claude")
    assert json.loads(replayed.request.detail or "{}")["workflow_state"] == "fixing"

    p.push(sha(2))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(replayed.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()

    assert b.outcome(ready_2) == "queued-review"
    assert b.state("42")["workflow_state"] == "review"
    assert b.claim("codex").request.action == "review"


def test_retry_legacy_stopped_ci_fix_in_building_keeps_building_and_advances(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build = b.claim("claude")
    p.push(sha(2), ci="failure")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    ci_fix = b.claim("claude")
    assert b.state("42")["workflow_state"] == "building"

    detail = json.loads(ci_fix.request.detail or "{}")
    detail.pop("workflow_state", None)
    with b.queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps(detail, separators=(",", ":"), sort_keys=True), ci_fix.id),
        )

    assert b.queue.stop(ci_fix.id, actor="max").outcome == "stopped"

    b.post(p, "retry-legacy-ci-fix", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-legacy-ci-fix") == "queued-retry-fix"
    assert b.state("42")["workflow_state"] == "building"
    replayed = b.claim("claude")
    assert json.loads(replayed.request.detail or "{}")["workflow_state"] == "building"

    p.push(sha(3))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(replayed.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()

    assert b.outcome(ready_2) == "queued-review"
    assert b.state("42")["workflow_state"] == "review"
    assert b.claim("codex").request.action == "review"


def _rejected_wake(b: Board, comment_id: str) -> dict:
    with b.queue.connect() as connection:
        assert not connection.execute(
            "SELECT 1 FROM skipped_wakes WHERE once_key = ?", (comment_id,)
        ).fetchone()
        [row] = connection.execute(
            "SELECT detail FROM jobs WHERE recipient = 'grok' AND action = 'rejected'"
            " AND source_comment_id = ?",
            (comment_id,),
        ).fetchall()
    return json.loads(row["detail"])


def test_retry_replayed_review_on_moved_head_strips_stale_context_and_advances(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review_1 = b.claim("codex")

    stale_detail = {
        **json.loads(review_1.request.detail or "{}"),
        "kind": "update",
        "update_merge": sha(9),
        "update_commits": [sha(9)],
        "last_reviewed_head": sha(8),
        "rebase": {
            "last_reviewed_head": sha(8),
            "reviewed_base": sha(7),
            "base": sha(6),
        },
        "source": "rebase",
        "instruction": "stale instruction for sha1",
        "size_flag": {"estimate": 10, "actual": 400},
    }
    with b.queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps(stale_detail, separators=(",", ":"), sort_keys=True), review_1.id),
        )

    p.push(sha(2))
    assert b.queue.stop(review_1.id, actor="max").outcome == "stopped"

    b.post(p, "retry-moved-review", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-moved-review") == "queued-retry-review"
    replayed = b.claim("codex")
    detail = json.loads(replayed.request.detail or "{}")
    assert replayed.request.head == sha(2)
    assert detail["head"] == sha(2)
    assert detail["round"] == "1/3"
    assert detail["retry_of"] == review_1.id
    assert detail["resume"] is True
    for stale_key in (
        "kind",
        "update_merge",
        "update_commits",
        "last_reviewed_head",
        "rebase",
        "source",
        "instruction",
        "size_flag",
    ):
        assert stale_key not in detail

    expected = expected_for(replayed, "codex-bot")
    assert (expected.head, expected.round) == (sha(2), "1/3")
    approve_body = fitting_verdict(APPROVE.format(round=expected.round, head=expected.head))
    assert body_problems(expected, approve_body) == []
    b.post(p, "approve-moved", approve_body, "codex-login")
    b.queue.finish(replayed.id, owner="codex", handoff_comment_id="approve-moved")
    b.poll()

    assert b.outcome("approve-moved") == "merge-queue"
    assert b.state("42")["workflow_state"] == "merged"
    assert p.merged


def test_retry_replayed_review_on_same_head_aligns_round_and_advances(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build_1 = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build_1.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review_1 = b.claim("codex")
    with b.queue.connect() as connection:
        same_head_detail = {
            **json.loads(review_1.request.detail or "{}"),
            "instruction": "keep same-head note",
        }
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps(same_head_detail, separators=(",", ":"), sort_keys=True), review_1.id),
        )

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    b.post(p, "plan-1", PLAN.format(round=1, ac="met"), "claude-login")
    b.queue.finish(plan.id, owner="claude", handoff_comment_id="plan-1")
    b.poll()
    build_2 = b.claim("claude")
    p.push(sha(2))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(build_2.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()
    review_2 = b.claim("codex")
    b.revise(p, "1/3")
    b.queue.finish(review_2.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    fix = b.claim("claude")
    assert b.state("42")["review_round"] == 1

    p.push(sha(1))
    assert b.queue.stop(fix.id, actor="max").outcome == "stopped"
    b.now[0] += 1
    assert b.queue.stop(review_1.id, actor="max").outcome == "stopped"

    b.post(p, "retry-same-head-review", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-same-head-review") == "queued-retry-review"
    replayed = b.claim("codex")
    detail = json.loads(replayed.request.detail or "{}")
    assert replayed.request.head == sha(1)
    assert detail["head"] == sha(1)
    assert detail["round"] == "2/3"
    assert detail["instruction"] == "keep same-head note"

    expected = expected_for(replayed, "codex-bot")
    assert (expected.head, expected.round) == (sha(1), "2/3")
    verdict_body = fitting_verdict(VERDICT.format(
        round=expected.round, head=expected.head, verdict="REVISE", risk="high"
    ))
    assert body_problems(expected, verdict_body) == []
    b.post(p, "revise-same-head", verdict_body, "codex-login")
    b.queue.finish(replayed.id, owner="codex", handoff_comment_id="revise-same-head")
    b.poll()

    assert b.outcome("revise-same-head") == "queued-review-fix"
    assert b.state("42")["workflow_state"] == "fixing"
    assert b.claim("claude").request.action == "fix"


@pytest.mark.parametrize(
    ("move_head", "mark_rebase"),
    [(False, False), (True, False), (True, True)],
    ids=["same-head", "moved-head", "moved-head-old-rebase"],
)
def test_retry_stopped_review_at_cap_refuses_without_clearing_stuck(
    tmp_path: Path, move_head: bool, mark_rebase: bool
) -> None:
    b = Board(tmp_path)
    b.factory = replace(b.factory, rounds_high=1)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build_1 = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build_1.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review_1 = b.claim("codex")
    if mark_rebase:
        with b.queue.connect() as connection:
            rebase_detail = {
                **json.loads(review_1.request.detail or "{}"),
                "source": "rebase",
            }
            connection.execute(
                "UPDATE jobs SET detail = ? WHERE id = ?",
                (json.dumps(rebase_detail, separators=(",", ":"), sort_keys=True), review_1.id),
            )

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    b.post(p, "plan-1", PLAN.format(round=1, ac="met"), "claude-login")
    b.queue.finish(plan.id, owner="claude", handoff_comment_id="plan-1")
    b.poll()
    build_2 = b.claim("claude")
    p.push(sha(2))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(build_2.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()
    review_2 = b.claim("codex")
    b.revise(p, "1/1")
    b.queue.finish(review_2.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    assert b.state("42")["workflow_state"] == "capped"
    assert b.state("42")["review_round"] == 1
    if not move_head:
        p.push(sha(1))

    assert b.queue.stop(review_1.id, actor="max").outcome == "stopped"

    b.post(p, "retry-capped-review", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-capped-review") == "rejected-retry-over-cap"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"], row["workflow_state"]) == (
        1,
        STOPPED_BY_APPROVER,
        "capped",
    )
    assert [r for r in b.jobs("review") if r["state"] == "queued"] == []
    wake = _rejected_wake(b, "retry-capped-review")
    assert wake["note"] == RETRY_REJECTION_NOTES["rejected-retry-over-cap"]


def test_retry_stopped_rebase_review_same_head_past_cap_replays_and_advances(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    b.factory = replace(b.factory, rounds_high=1)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build_1 = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build_1.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review_1 = b.claim("codex")
    b.revise(p, "1/1")
    b.queue.finish(review_1.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    assert b.state("42")["workflow_state"] == "capped"

    b.post(p, "rebase-1", REBASE, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()
    rebase_fix = b.claim("claude")
    p.push(sha(2))
    ready_rebase = b.ready(p, p.head, "ready-rebase")
    b.queue.finish(rebase_fix.id, owner="claude", handoff_comment_id=ready_rebase)
    b.poll()
    rebase_review = b.claim("codex")
    assert json.loads(rebase_review.request.detail or "{}")["source"] == "rebase"

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    b.post(p, "plan-1", PLAN.format(round=1, ac="met"), "claude-login")
    b.queue.finish(plan.id, owner="claude", handoff_comment_id="plan-1")
    b.poll()
    build_2 = b.claim("claude")
    p.push(sha(3))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(build_2.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()
    review_2 = b.claim("codex")
    b.post(
        p,
        "revise-42-1/1-after-rebase",
        VERDICT.format(round="1/1", head=p.head, verdict="REVISE", risk="high"),
        "codex-login",
    )
    b.queue.finish(review_2.id, owner="codex", handoff_comment_id="revise-42-1/1-after-rebase")
    b.poll()
    assert (b.state("42")["workflow_state"], b.state("42")["review_round"]) == ("capped", 1)

    p.push(sha(2))
    assert b.queue.stop(rebase_review.id, actor="max").outcome == "stopped"

    b.post(p, "retry-rebase-review", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-rebase-review") == "queued-retry-review"
    replayed = b.claim("codex")
    detail = json.loads(replayed.request.detail or "{}")
    assert replayed.request.head == sha(2)
    assert detail["source"] == "rebase"
    assert detail["round"] == "2/1"

    expected = expected_for(replayed, "codex-bot")
    assert (expected.head, expected.round) == (sha(2), "2/1")
    approve_body = fitting_verdict(APPROVE.format(round=expected.round, head=expected.head))
    assert body_problems(expected, approve_body) == []
    b.post(p, "approve-rebase-review", approve_body, "codex-login")
    b.queue.finish(replayed.id, owner="codex", handoff_comment_id="approve-rebase-review")
    b.poll()

    assert b.outcome("approve-rebase-review") == "merge-queue"
    assert b.state("42")["workflow_state"] == "merged"
    assert p.merged


def test_retry_stopped_build_at_cap_refuses_without_clearing_stuck(tmp_path: Path) -> None:
    b = Board(tmp_path)
    b.factory = replace(b.factory, rounds_high=1)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build_1 = b.claim("claude")

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    b.post(p, "plan-1", PLAN.format(round=1, ac="met"), "claude-login")
    b.queue.finish(plan.id, owner="claude", handoff_comment_id="plan-1")
    b.poll()
    build_2 = b.claim("claude")
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(build_2.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()
    review = b.claim("codex")
    b.revise(p, "1/1")
    b.queue.finish(review.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    assert (b.state("42")["workflow_state"], b.state("42")["review_round"]) == ("capped", 1)

    assert b.queue.stop(build_1.id, actor="max").outcome == "stopped"

    b.post(p, "retry-capped-build", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-capped-build") == "rejected-retry-over-cap"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"], row["workflow_state"]) == (
        1,
        STOPPED_BY_APPROVER,
        "capped",
    )
    assert [r for r in b.jobs("build") if r["state"] == "queued"] == []


def test_retry_stopped_non_rebase_fix_at_cap_refuses_without_clearing_stuck(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    b.factory = replace(b.factory, rounds_high=2)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build_1 = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build_1.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review_1 = b.claim("codex")
    b.revise(p, "1/2")
    b.queue.finish(review_1.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    fix_1 = b.claim("claude")

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    b.post(p, "plan-1", PLAN.format(round=1, ac="met"), "claude-login")
    b.queue.finish(plan.id, owner="claude", handoff_comment_id="plan-1")
    b.poll()
    build_2 = b.claim("claude")
    p.push(sha(2))
    ready_2 = b.ready(p, p.head, "ready-2")
    b.queue.finish(build_2.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()
    review_2 = b.claim("codex")
    b.revise(p, "2/2")
    b.queue.finish(review_2.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    assert (b.state("42")["workflow_state"], b.state("42")["review_round"]) == ("capped", 2)

    assert b.queue.stop(fix_1.id, actor="max").outcome == "stopped"

    b.post(p, "retry-capped-fix", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-capped-fix") == "rejected-retry-over-cap"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"], row["workflow_state"]) == (
        1,
        STOPPED_BY_APPROVER,
        "capped",
    )
    assert [r for r in b.jobs("fix") if r["state"] == "queued"] == []


def test_retry_stopped_rebase_fix_at_cap_replays_and_advances(tmp_path: Path) -> None:
    b = Board(tmp_path)
    b.factory = replace(b.factory, rounds_high=1)
    p = b.open("42", sha(1))
    b.go(p, "go-build")
    b.poll()
    build = b.claim("claude")
    ready_1 = b.ready(p, p.head, "ready-1")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_1)
    b.poll()
    review = b.claim("codex")
    b.revise(p, "1/1")
    b.queue.finish(review.id, owner="codex", handoff_comment_id=p.comments[-1].id)
    b.poll()
    assert (b.state("42")["workflow_state"], b.state("42")["review_round"]) == ("capped", 1)

    b.post(p, "rebase-at-cap", REBASE, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()
    rebase_fix = b.claim("claude")
    assert json.loads(rebase_fix.request.detail or "{}")["kind"] == "rebase"

    assert b.queue.stop(rebase_fix.id, actor="max").outcome == "stopped"

    b.post(p, "retry-rebase-fix", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-rebase-fix") == "queued-retry-fix"
    replayed = b.claim("claude")
    assert json.loads(replayed.request.detail or "{}")["kind"] == "rebase"

    p.push(sha(2))
    ready_2 = b.ready(p, p.head, "ready-after-replayed-rebase")
    b.queue.finish(replayed.id, owner="claude", handoff_comment_id=ready_2)
    b.poll()

    assert b.outcome(ready_2) == "queued-review"
    assert b.state("42")["workflow_state"] == "review"
    assert b.claim("codex").request.action == "review"


def test_retry_stopped_update_from_main_without_approval_refuses_without_clearing_stuck(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.build_and_approve(p, mergeable=False)
    update = b.claim("claude")
    assert update.request.action == "update-from-main"

    assert b.queue.stop(update.id, actor="max").outcome == "stopped"
    with b.queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET approved_head = NULL, approved_at = NULL, "
            "approve_comment_id = NULL WHERE repo = ? AND ticket_id = ?",
            (REPO.lower(), "42"),
        )

    b.post(p, "retry-unapproved-update", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-unapproved-update") == "rejected-retry-not-approved"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"], row["workflow_state"]) == (
        1,
        STOPPED_BY_APPROVER,
        "updating",
    )
    assert [r for r in b.jobs("update-from-main") if r["state"] == "queued"] == []
    wake = _rejected_wake(b, "retry-unapproved-update")
    assert wake["note"] == RETRY_REJECTION_NOTES["rejected-retry-not-approved"]


@pytest.mark.parametrize("action", ["review", "update-from-main"])
def test_retry_stopped_job_without_pr_head_refuses_without_clearing_stuck(
    tmp_path: Path, action: str
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    if action == "review":
        b.go(p, "go-build")
        b.poll()
        build = b.claim("claude")
        ready_1 = b.ready(p, p.head, "ready-1")
        b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_1)
        b.poll()
        target = b.claim("codex")
        expected_state = "review"
    else:
        b.build_and_approve(p, mergeable=False)
        target = b.claim("claude")
        expected_state = "updating"

    assert b.queue.stop(target.id, actor="max").outcome == "stopped"
    base_snapshot = b.snapshot
    b.snapshot = lambda pr, *, fresh=False: replace(
        base_snapshot(pr, fresh=fresh), current_head=None
    )

    b.post(p, "retry-no-head", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-no-head") == "rejected-retry-no-head"
    row = b.state("42")
    assert (row["stuck"], row["stuck_reason"], row["workflow_state"]) == (
        1,
        STOPPED_BY_APPROVER,
        expected_state,
    )
    assert [r for r in b.jobs(action) if r["state"] == "queued"] == []
    wake = _rejected_wake(b, "retry-no-head")
    assert wake["note"] == RETRY_REJECTION_NOTES["rejected-retry-no-head"]


def test_retry_stopped_update_from_main_aligns_moved_head(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.build_and_approve(p, mergeable=False)
    update = b.claim("claude")
    assert update.request.head == sha(1)

    p.push(sha(2))
    p.conflict()
    assert b.queue.stop(update.id, actor="max").outcome == "stopped"

    b.post(p, "retry-moved-update", REASON, "grok-login")
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()

    assert b.outcome("retry-moved-update") == "queued-retry-update-from-main"
    replayed = b.claim("claude")
    assert replayed.request.head == sha(2)
    assert json.loads(replayed.request.detail or "{}")["head"] == sha(2)


def _stuck_by_grok(b: Board, p: PR, comment_id: str = "stuck-report") -> None:
    b.dispatcher.hooks = (T7Hook(),)
    b.post(p, comment_id, STUCK_FIXTURE.read_text(), "grok-login")
    b.poll()
    assert b.state("42")["stuck"] == 1


def _stopped_poll(b: Board) -> None:
    b.now[0] += STOPPED_POLL_SECONDS
    b.poll()


def _retry_outcome(b: Board, comment_id: str) -> str:
    with b.queue.connect() as connection:
        return str(
            connection.execute(
                "SELECT outcome FROM ticket_retries WHERE comment_id = ?", (comment_id,)
            ).fetchone()["outcome"]
        )


def _retry_clears(b: Board, p: PR, outcome: str) -> None:
    b.post(p, "retry-1", REASON, "grok-login")
    _stopped_poll(b)
    assert b.outcome("retry-1") == outcome
    assert b.state("42")["stuck"] == 0


def test_a_ready_consumed_while_stuck_queues_its_review_after_the_retry(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    build = b.claim("claude")
    _stuck_by_grok(b, p)
    ready = b.ready(p, p.head)
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready)
    _stopped_poll(b)
    assert b.outcome(ready) == "ticket-stuck"
    assert b.jobs("review") == []

    _retry_clears(b, p, "retried-held-handoff")
    assert b.outcome(ready) is None
    b.poll()

    assert b.outcome(ready) == "queued-review"
    assert [job["source_comment_id"] for job in b.jobs("review")] == [ready]
    b.claim("codex")
    assert b.queue.claim("claude") is None


def test_a_held_ready_for_an_old_head_does_not_cost_the_retry_its_build(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    build = b.claim("claude")
    _stuck_by_grok(b, p)
    ready = b.ready(p, p.head)
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready)
    _stopped_poll(b)
    assert b.outcome(ready) == "ticket-stuck"
    p.push(sha(2), ci="failure")

    _retry_clears(b, p, "queued-retry-build")
    for _ in range(3):
        b.poll()

    assert b.outcome(ready) == "stale-ready-head"
    assert b.claim("claude").request.action == "build"


def test_a_held_approve_for_an_old_head_does_not_cost_the_retry_its_job(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    b.finish("claude")
    b.ready(p, p.head)
    b.poll()
    review = b.claim("codex")
    _stuck_by_grok(b, p)
    approve = b.approve(p)
    b.queue.finish(review.id, owner="codex", handoff_comment_id=approve)
    _stopped_poll(b)
    assert b.outcome(approve) == "ticket-stuck"
    p.push(sha(2), ci="failure")

    b.post(p, "retry-1", REASON, "grok-login")
    _stopped_poll(b)
    for _ in range(3):
        b.poll()

    assert b.outcome("retry-1").startswith("queued-retry-")
    assert b.outcome(approve) == "stale-approve"
    assert b.queue.claim("codex") is not None


def test_an_approve_consumed_while_stuck_ships_after_the_retry(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    b.finish("claude")
    b.ready(p, p.head)
    b.poll()
    review = b.claim("codex")
    _stuck_by_grok(b, p)
    approve = b.approve(p)
    b.queue.finish(review.id, owner="codex", handoff_comment_id=approve)
    _stopped_poll(b)
    assert b.outcome(approve) == "ticket-stuck"

    _retry_clears(b, p, "retried-held-handoff")
    assert b.outcome(approve) is None
    b.poll()

    assert b.outcome(approve) == "merge-queue"
    assert b.state("42")["workflow_state"] == "merged"
    assert b.queue.claim("codex") is None


def test_a_go_consumed_while_stuck_does_not_queue_a_second_build(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    b.finish("claude")
    _stuck_by_grok(b, p)
    b.go(p, "go-again")
    _stopped_poll(b)
    assert b.outcome("go-again") == "ticket-stuck"

    _retry_clears(b, p, "queued-retry-build")
    b.poll()

    assert b.outcome("go-again") == "deduped-build"
    assert [job["source_comment_id"] for job in b.jobs("build") if job["state"] == "queued"] == [
        "retry-1"
    ]


def test_ticket_stuck_rows_the_retry_does_not_release(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    b.finish("claude")
    _stuck_by_grok(b, p)
    b.go(p, "go-earlier")
    b.post(p, "stuck-again", STUCK_FIXTURE.read_text(), "grok-login")
    _stopped_poll(b)
    assert (b.outcome("go-earlier"), b.outcome("stuck-again")) == ("ticket-stuck", "ticket-stuck")
    with b.queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET stuck_since = ?", (b.now[0] + 1,))
    b.now[0] += 1

    _retry_clears(b, p, "queued-retry-build")
    b.poll()

    assert (b.outcome("go-earlier"), b.outcome("stuck-again")) == ("ticket-stuck", "ticket-stuck")


def test_a_refused_retry_releases_nothing(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    _stuck_by_grok(b, p)
    b.go(p, "go-again")
    _stopped_poll(b)
    assert b.outcome("go-again") == "ticket-stuck"

    b.post(p, "retry-1", REASON, "grok-login")
    _stopped_poll(b)
    _stopped_poll(b)

    assert b.outcome("retry-1") == "rejected-retry-job-active"
    assert b.outcome("go-again") == "ticket-stuck"


@pytest.mark.parametrize("body", ["/go", GO.format(state="building")])
def test_an_approvers_go_consumed_while_stuck_raises_the_cap_after_the_retry(
    tmp_path: Path, body: str
) -> None:
    flow = AppFlow(tmp_path, enabled=None)
    flow.to_cap()
    flow.dispatcher.hooks = (T7Hook(),)
    flow.post("stuck-report", STUCK_FIXTURE.read_text(), "grok-login")
    assert flow.state()["stuck"] == 1
    fixes = job_count(flow.queue, "fix")
    assert flow.post("go-max", body, MAX) == "ticket-stuck"

    assert flow.post("retry-1", REASON, "grok-login") == "retried-no-job"
    assert flow.dispatcher._handled_outcome(flow.snapshot(), "go-max") is None
    flow.dispatcher.process(flow.snapshot())

    assert handled_outcome(flow.queue, "go-max") == "queued-fix"
    assert (flow.state()["workflow_state"], flow.state()["cap_extra"]) == ("fixing", 1)
    assert job_count(flow.queue, "fix") == fixes + 1


def test_a_go_held_across_two_stuck_episodes_runs_after_the_second_retry(tmp_path: Path) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    _stuck_by_grok(b, p)
    b.go(p, "9988776655")
    _stopped_poll(b)
    b.post(p, "r1", REASON, "grok-login")
    b.post(p, "stuck-again", STUCK_FIXTURE.read_text(), "grok-login")
    _stopped_poll(b)
    _stopped_poll(b)
    assert b.outcome("9988776655") == "ticket-stuck"
    assert b.state("42")["stuck"] == 1

    b.post(p, "r2", REASON, "grok-login")
    _stopped_poll(b)
    for _ in range(3):
        b.poll()

    assert b.state("42")["stuck"] == 0
    assert b.outcome("9988776655") == "queued-build"
    assert b.claim("claude").request.action == "build"


@pytest.mark.parametrize("polls_before_r2", [0, 3])
def test_a_held_ready_the_head_outruns_after_the_retry_still_gets_its_build(
    tmp_path: Path, polls_before_r2: int
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    build = b.claim("claude")
    _stuck_by_grok(b, p)
    ready = b.ready(p, p.head)
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready)
    _stopped_poll(b)
    b.post(p, "r1", REASON, "grok-login")
    _stopped_poll(b)
    assert b.outcome("r1") == "retried-held-handoff"
    p.push(sha(2), ci="failure")
    for _ in range(polls_before_r2):
        b.poll()
    b.post(p, "r2", REASON, "grok-login")
    for _ in range(polls_before_r2, 3):
        b.poll()
    for _ in range(4):
        _stopped_poll(b)

    assert b.outcome(ready) == "stale-ready-head"
    assert b.outcome("r2") == "rejected-retry-not-stuck"
    assert _retry_outcome(b, "r1") == "queued-retry-build"
    resumed = b.claim("claude")
    assert (resumed.request.action, resumed.request.source_comment_id) == ("build", "r1")
    assert b.queue.claim("claude") is None


def test_a_held_approve_the_head_outruns_after_the_retry_still_gets_its_job(
    tmp_path: Path,
) -> None:
    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    b.finish("claude")
    b.ready(p, p.head)
    b.poll()
    review = b.claim("codex")
    _stuck_by_grok(b, p)
    approve = b.approve(p)
    b.queue.finish(review.id, owner="codex", handoff_comment_id=approve)
    _stopped_poll(b)
    b.post(p, "r1", REASON, "grok-login")
    _stopped_poll(b)
    assert b.outcome("r1") == "retried-held-handoff"
    p.push(sha(2), ci="failure")
    for _ in range(3):
        b.poll()

    assert b.outcome(approve) == "approve-ci-red"
    assert _retry_outcome(b, "r1") == "queued-retry-review"
    assert b.queue.claim("codex") is not None


def _retry_ctx(job: Job) -> dict[str, object]:
    detail = json.loads(job.request.detail or "{}")
    assert isinstance(detail.get("retry_context"), dict)
    return detail["retry_context"]


def test_retry_context_carries_valid_attempts_conditions_and_one_next_check(
    tmp_path: Path,
) -> None:
    from lib.dispatch.retry import RetryAttempt, read_retry_context
    from lib.handoff import parse_comment
    from lib.job_state import record_job_event
    from lib.queue import JobRequest

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    cancelled = b.queue.enqueue(
        JobRequest(REPO, "42", "fix", "claude", "cancel-src", 60, head=sha(1)),
        dedupe_key="test:cancelled-fix",
    )
    b.queue.cancel(cancelled.id, "superseded")
    _stuck_fix_with_unsettled_failure(b, p)

    fixes = [row for row in b.jobs("fix") if row["state"] != "cancelled"]
    assert len(fixes) == 2
    first_fix_id = fixes[0]["id"]
    with b.queue.connect() as connection:
        record_job_event(connection, first_fix_id, "dead", "worker exited", b.now[0])
        connection.commit()

    b.post(p, "retry-ctx", REASON, "grok-login")
    comment = p.comments[-1]
    supplied = [
        RetryAttempt("ext-valid", "fix", sha(1), 1, 1, "failed", "runner-lost", recipient="claude"),
        RetryAttempt(first_fix_id, "fix", sha(1), 1, 1, "failed", "supplied-should-lose"),
        RetryAttempt("ext-bad-head", "fix", "not-a-sha", 1, 1, "failed", "dead"),
        RetryAttempt("ext-bad-attempt", "fix", sha(1), 0, 1, "failed", "dead"),
        RetryAttempt("ext-cancelled", "fix", sha(1), 1, 1, "cancelled", "cancelled"),
    ]
    handled, outcome = b.dispatcher.retry.record(
        b.snapshot(p), comment, parse_comment(comment.body).as_dict(), prior_attempts=supplied
    )

    assert (handled, outcome) == (True, "queued-retry-fix")
    ctx = read_retry_context(_retry_ctx(b.claim("claude")))
    assert ctx is not None and ctx.version == 1 and ctx.head == sha(1)
    by_id = {attempt.job_id: attempt for attempt in ctx.previous_attempts}
    assert "ext-valid" in by_id and by_id[first_fix_id].cause == "dead"
    assert cancelled.id not in by_id
    assert not {"ext-bad-head", "ext-bad-attempt", "ext-cancelled"} & set(by_id)
    assert "stuck-reason:job-failed-2" in ctx.changed_conditions
    assert ctx.next_check.strip()


def test_retry_context_next_check_differs_from_the_previous_retry(tmp_path: Path) -> None:
    import re
    from lib.dispatch.retry import read_retry_context

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    _stuck_fix_with_unsettled_failure(b, p)

    checks: list[str] = []
    for index in (1, 2, 3, 4, 5):
        b.post(p, f"retry-{index}", REASON, "grok-login")
        _stopped_poll(b)
        assert b.outcome(f"retry-{index}") == "queued-retry-fix"
        job = b.claim("claude")
        ctx = read_retry_context(_retry_ctx(job))
        assert ctx is not None and ctx.next_check.strip()
        checks.append(ctx.next_check)
        b.queue.finish(job.id, owner="claude", handoff_comment_id=None)
        b.poll()
        assert b.state("42")["stuck"] == 1

    assert len(set(checks)) == 5
    stripped = [re.sub(r"\s*\(check \d+\)$", "", check) for check in checks]
    assert len(set(stripped)) == 5


def test_moved_head_invalidates_earlier_success(tmp_path: Path) -> None:
    from lib.dispatch.retry import read_retry_context

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    build = b.claim("claude")
    _stuck_by_grok(b, p)
    ready = b.ready(p, sha(1))
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready)
    _stopped_poll(b)

    p.push(sha(2))
    b.post(p, "retry-moved", REASON, "grok-login")
    _stopped_poll(b)

    assert b.outcome("retry-moved") == "queued-retry-build"
    ctx = read_retry_context(_retry_ctx(b.claim("claude")))
    assert ctx is not None and ctx.head == sha(2)
    assert build.id in ctx.invalidated_successes
    assert [a.state for a in ctx.previous_attempts if a.job_id == build.id] == ["invalidated"]
    assert any(c == f"head-moved:{sha(1)}→{sha(2)}" for c in ctx.changed_conditions)
    assert ctx.next_check.strip()


def test_cancelled_work_does_not_resume_implicitly(tmp_path: Path) -> None:
    from lib.handoff import parse_comment

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    b.finish("claude")
    b.ready(p, p.head)
    b.poll()
    b.finish("codex")
    b.revise(p, "1/3")
    b.poll()
    b.queue.cancel(b.jobs("fix")[-1]["id"], "superseded")
    _stuck_by_grok(b, p)

    b.post(p, "retry-cancelled", REASON, "grok-login")
    _stopped_poll(b)
    assert b.outcome("retry-cancelled") == "retried-no-job"
    assert b.queue.claim("claude") is None and len(b.jobs("fix")) == 1

    b_merged = Board(tmp_path / "merged")
    p_merged = b_merged.open("43", sha(1))
    b_merged.build_and_approve(p_merged)
    assert p_merged.merged
    with b_merged.queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET stuck = 1, stuck_reason = 't7-stuck' "
            "WHERE repo = ? AND ticket_id = '43'",
            (REPO.lower(),),
        )
        connection.commit()
    b_merged.post(p_merged, "retry-merged", REASON, "grok-login")
    comment = p_merged.comments[-1]
    assert b_merged.dispatcher.retry.record(
        b_merged.snapshot(p_merged), comment, parse_comment(comment.body).as_dict()
    ) == (True, "rejected-retry-not-stuck")
    assert b_merged.queue.claim("claude") is None and b_merged.queue.claim("codex") is None


def test_retry_context_detects_harness_changed_and_unlanded_replan(tmp_path: Path) -> None:
    from lib.dispatch.retry import RetryAttempt, changed_conditions, read_retry_context

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.factory = replace(b.factory, reviewer_harness="gemini")
    conditions = changed_conditions(
        (RetryAttempt("rev-1", "review", sha(1), 1, 1, "failed", "dead", recipient="codex"),),
        b.snapshot(p),
        "job-failed-2",
    )
    assert ("harness-changed:codex→gemini", "stuck-reason:job-failed-2") == conditions

    b.go(p, "go-plan", state="planning")
    b.poll()
    plan = b.claim("claude")
    b.queue.finish(plan.id, owner="claude", handoff_comment_id="missing-plan-comment")
    b.post(p, "retry-unlanded", REASON, "grok-login")
    b.poll()
    assert b.outcome("retry-unlanded") == "queued-retry-plan"
    ctx = read_retry_context(_retry_ctx(b.claim("claude")))
    assert ctx is not None and [a.job_id for a in ctx.previous_attempts] == [plan.id]
    assert ctx.next_check.strip()


def test_read_retry_context_round_trip_and_strict_validation() -> None:
    from lib.dispatch.retry import (
        RetryAttempt,
        RetryContext,
        read_retry_context,
        retry_context_record,
    )

    ctx = RetryContext(
        head=sha(2),
        previous_attempts=(
            RetryAttempt("j1", "build", sha(1), 1, 1, "invalidated", "done", recipient="claude"),
            RetryAttempt("j2", "fix", sha(2), 2, 2, "failed", "dead"),
        ),
        invalidated_successes=("j1",),
        changed_conditions=(f"head-moved:{sha(1)}→{sha(2)}", "stuck-reason:job-failed-2"),
        next_check="Re-run fix proof on " + sha(2),
    )
    raw = retry_context_record(ctx)
    assert read_retry_context(raw) == ctx
    for bad in (
        "not-a-dict",
        {**raw, "version": 2},
        {**raw, "version": True},
        {**raw, "head": "bad-head"},
        {**raw, "next_check": "   "},
        {**raw, "previous_attempts": [{**raw["previous_attempts"][0], "head": "not-hex"}]},
        {**raw, "previous_attempts": [{**raw["previous_attempts"][0], "state": "cancelled"}]},
    ):
        assert read_retry_context(bad) is None


@pytest.mark.parametrize("move_back", [False, True], ids=["at-result-head", "moved-back-to-start"])
def test_completed_fix_uses_verified_result_head_for_invalidation(
    tmp_path: Path, move_back: bool
) -> None:
    from lib.dispatch.retry import read_retry_context

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    build = b.claim("claude")
    ready_a = b.ready(p, sha(1), "ready-a")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_a)
    b.poll()
    review_a = b.claim("codex")
    revise_a = b.revise(p, "1/3")
    b.queue.finish(review_a.id, owner="codex", handoff_comment_id=revise_a)
    b.poll()
    fix = b.claim("claude")
    assert (fix.request.action, fix.request.head) == ("fix", sha(1))
    p.push(sha(2))
    ready_b = b.ready(p, sha(2), "ready-b")
    b.queue.finish(fix.id, owner="claude", handoff_comment_id=ready_b)
    b.poll()
    for _ in (1, 2):
        b.fail("codex")
        b.poll()
        _stopped_poll(b)
    assert b.state("42")["stuck_reason"] == "job-failed-2"

    if move_back:
        p.push(sha(1))
    b.post(p, "retry-rev", REASON, "grok-login")
    _stopped_poll(b)

    assert b.outcome("retry-rev") == "queued-retry-review"
    ctx = read_retry_context(_retry_ctx(b.claim("codex")))
    assert ctx is not None
    by_id = {attempt.job_id: attempt for attempt in ctx.previous_attempts}
    assert by_id[fix.id].head == sha(2)
    if move_back:
        assert by_id[fix.id].state == "invalidated"
        assert fix.id in ctx.invalidated_successes
    else:
        assert by_id[fix.id].state == "done"
        assert fix.id not in ctx.invalidated_successes
        assert build.id in ctx.invalidated_successes
        assert review_a.id in ctx.invalidated_successes


@pytest.mark.parametrize("move_back", [False, True], ids=["at-result-head", "moved-back-to-start"])
def test_completed_update_uses_verified_result_head_for_invalidation(
    tmp_path: Path, move_back: bool
) -> None:
    from lib.dispatch.retry import read_retry_context
    from lib.update_check import UpdateClass

    b = Board(tmp_path)
    b.verdict = UpdateClass(False, "behavior changed")
    p = b.open("42", sha(1))
    b.build_and_approve(p, mergeable=False)
    update = b.claim("claude")
    assert (update.request.action, update.request.head) == ("update-from-main", sha(1))
    p.push(sha(2))
    ready_b = b.ready(p, sha(2), "ready-upd")
    b.queue.finish(update.id, owner="claude", handoff_comment_id=ready_b)
    b.poll()
    for _ in (1, 2):
        b.fail("codex")
        b.poll()
        _stopped_poll(b)
    assert b.state("42")["stuck_reason"] == "job-failed-2"

    if move_back:
        p.push(sha(1))
    b.post(p, "retry-upd-rev", REASON, "grok-login")
    _stopped_poll(b)

    assert b.outcome("retry-upd-rev") == "queued-retry-review"
    ctx = read_retry_context(_retry_ctx(b.claim("codex")))
    assert ctx is not None
    by_id = {attempt.job_id: attempt for attempt in ctx.previous_attempts}
    assert by_id[update.id].head == sha(2)
    if move_back:
        assert by_id[update.id].state == "invalidated"
        assert update.id in ctx.invalidated_successes
    else:
        assert by_id[update.id].state == "done"
        assert update.id not in ctx.invalidated_successes


def test_changed_conditions_compares_against_actual_replay_recipient(tmp_path: Path) -> None:
    from lib.dispatch.retry import read_retry_context

    # Failed fix replay stays on claude even when live builder_harness switches to gemini.
    b = Board(tmp_path / "fix-replay")
    p = b.open("42", sha(1))
    _stuck_fix_with_unsettled_failure(b, p)
    b.factory = replace(b.factory, builder_harness="gemini")
    b.post(p, "retry-fix", REASON, "grok-login")
    _stopped_poll(b)
    assert b.outcome("retry-fix") == "queued-retry-fix"
    replayed_fix = b.claim("claude")
    ctx_fix = read_retry_context(_retry_ctx(replayed_fix))
    assert ctx_fix is not None
    assert not any(c.startswith("harness-changed:") for c in ctx_fix.changed_conditions)

    # Failed review replay switches to the live reviewer_harness, so harness-changed is reported.
    b2 = Board(tmp_path / "review-replay")
    p2 = b2.open("43", sha(1))
    b2.go(p2, "go")
    b2.poll()
    b2.finish("claude")
    b2.ready(p2, p2.head)
    b2.poll()
    for _ in (1, 2):
        b2.fail("codex")
        b2.poll()
        _stopped_poll(b2)
    b2.factory = replace(b2.factory, reviewer_harness="gemini")
    b2.post(p2, "retry-rev", REASON, "grok-login")
    _stopped_poll(b2)
    assert b2.outcome("retry-rev") == "queued-retry-review"
    replayed_rev = b2.claim("gemini")
    ctx_rev = read_retry_context(_retry_ctx(replayed_rev))
    assert ctx_rev is not None
    assert "harness-changed:codex→gemini" in ctx_rev.changed_conditions


def test_deferred_held_handoff_retry_preserves_supplied_prior_attempts(tmp_path: Path) -> None:
    from lib.dispatch.retry import RetryAttempt, read_retry_context
    from lib.handoff import parse_comment

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    build = b.claim("claude")
    _stuck_by_grok(b, p)
    ready = b.ready(p, p.head)
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready)
    _stopped_poll(b)

    b.post(p, "r1", REASON, "grok-login")
    comment = p.comments[-1]
    supplied = [
        RetryAttempt("historical-fix", "fix", sha(1), 1, 1, "failed", "runner-lost"),
        RetryAttempt("historical-done", "fix", sha(1), 1, 1, "done", "done"),
        RetryAttempt("historical-cancelled", "fix", sha(1), 1, 1, "cancelled", "cancelled"),
    ]
    handled, outcome = b.dispatcher.retry.record(
        b.snapshot(p), comment, parse_comment(comment.body).as_dict(), prior_attempts=supplied
    )
    assert (handled, outcome) == (True, "retried-held-handoff")

    p.push(sha(2), ci="failure")
    for _ in range(4):
        _stopped_poll(b)

    assert _retry_outcome(b, "r1") == "queued-retry-build"
    resumed = b.claim("claude")
    ctx = read_retry_context(_retry_ctx(resumed))
    assert ctx is not None and ctx.head == sha(2)
    by_id = {attempt.job_id: attempt for attempt in ctx.previous_attempts}
    assert "historical-fix" in by_id and by_id["historical-fix"].cause == "runner-lost"
    assert "historical-done" in by_id and by_id["historical-done"].state == "invalidated"
    assert "historical-done" in ctx.invalidated_successes
    assert "historical-cancelled" not in by_id
    assert build.id in by_id and build.id in ctx.invalidated_successes


def test_unverified_ready_handoff_does_not_override_fix_head(tmp_path: Path) -> None:
    from lib.dispatch.retry import build_retry_context
    from tests.test_dispatcher import READY

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    build = b.claim("claude")
    ready_a = b.ready(p, sha(1), "ready-a")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_a)
    b.poll()
    rev = b.claim("codex")
    revise_a = b.revise(p, "1/3")
    b.queue.finish(rev.id, owner="codex", handoff_comment_id=revise_a)
    b.poll()
    fix = b.claim("claude")
    b.post(p, "forged-ready-b", READY.format(head=sha(2)), "untrusted-login")
    b.queue.finish(fix.id, owner="claude", handoff_comment_id="forged-ready-b")
    b.poll()

    p.push(sha(2))
    with b.queue.connect() as connection:
        ctx = build_retry_context(
            connection,
            b.snapshot(p),
            "job-failed-2",
            trusted=b.dispatcher._trusted,
        )
    by_id = {attempt.job_id: attempt for attempt in ctx.previous_attempts}
    assert by_id[fix.id].head == sha(1)
    assert fix.id in ctx.invalidated_successes


@pytest.mark.parametrize("kind", ["fix", "update"])
@pytest.mark.parametrize("move_back", [False, True], ids=["at-result-head", "moved-back-to-start"])
def test_deleted_verified_result_comment_recovers_head_for_fix_and_update(
    tmp_path: Path, kind: str, move_back: bool
) -> None:
    from lib.dispatch.retry import read_retry_context
    from lib.update_check import UpdateClass

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    build = review_a = None
    ready_a = revise_a = None
    if kind == "fix":
        b.go(p, "go")
        b.poll()
        build = b.claim("claude")
        ready_a = b.ready(p, sha(1), "ready-a")
        b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_a)
        b.poll()
        review_a = b.claim("codex")
        revise_a = b.revise(p, "1/3")
        b.queue.finish(review_a.id, owner="codex", handoff_comment_id=revise_a)
        b.poll()
        subject = b.claim("claude")
        assert (subject.request.action, subject.request.head) == ("fix", sha(1))
        ready_b = "ready-b"
    else:
        b.verdict = UpdateClass(False, "behavior changed")
        b.build_and_approve(p, mergeable=False)
        subject = b.claim("claude")
        assert (subject.request.action, subject.request.head) == ("update-from-main", sha(1))
        ready_b = "ready-upd"

    p.push(sha(2))
    b.ready(p, sha(2), ready_b)
    b.queue.finish(subject.id, owner="claude", handoff_comment_id=ready_b)
    b.poll()
    for _ in (1, 2):
        b.fail("codex")
        b.poll()
        _stopped_poll(b)
    assert b.state("42")["stuck_reason"] == "job-failed-2"

    removed = {cid for cid in (ready_a, revise_a, ready_b) if cid is not None}
    p.comments[:] = [c for c in p.comments if c.id not in removed]
    if move_back:
        p.push(sha(1))
    b.post(p, "retry-rev", REASON, "grok-login")
    _stopped_poll(b)

    assert b.outcome("retry-rev") == "queued-retry-review"
    ctx = read_retry_context(_retry_ctx(b.claim("codex")))
    assert ctx is not None
    by_id = {attempt.job_id: attempt for attempt in ctx.previous_attempts}
    assert by_id[subject.id].head == sha(2)
    if move_back:
        assert by_id[subject.id].state == "invalidated"
        assert subject.id in ctx.invalidated_successes
    else:
        assert by_id[subject.id].state == "done"
        assert subject.id not in ctx.invalidated_successes
        if build is not None and review_a is not None:
            assert by_id[build.id].head == sha(1)
            assert by_id[review_a.id].head == sha(1)
            assert build.id in ctx.invalidated_successes
            assert review_a.id in ctx.invalidated_successes


def test_unestablished_done_result_invalidates_success_even_at_start_head(
    tmp_path: Path,
) -> None:
    from lib.dispatch.retry import RetryAttempt, build_retry_context
    from tests.test_dispatcher import READY

    # 1. Missing ready comment with no durable result SHA: must not retain done at start head A.
    b = Board(tmp_path / "no-durable")
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    build = b.claim("claude")
    ready_a = b.ready(p, sha(1), "ready-a")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_a)
    b.poll()
    rev = b.claim("codex")
    revise_a = b.revise(p, "1/3")
    b.queue.finish(rev.id, owner="codex", handoff_comment_id=revise_a)
    b.poll()
    fix = b.claim("claude")
    _stuck_by_grok(b, p)
    p.push(sha(2))
    ready_b = b.ready(p, sha(2), "ready-b")
    b.queue.finish(fix.id, owner="claude", handoff_comment_id=ready_b)
    _stopped_poll(b)
    with b.queue.connect() as connection:
        connection.execute(
            "UPDATE job_events SET detail = ? WHERE job_id = ? AND event = 'handoff-verified'",
            (f"comment {ready_b} checked", fix.id),
        )
        connection.commit()
    p.comments[:] = [c for c in p.comments if c.id != ready_b]
    for head in (sha(1), sha(2)):
        p.push(head)
        with b.queue.connect() as connection:
            ctx = build_retry_context(
                connection,
                b.snapshot(p),
                "t7-stuck",
                prior_attempts=(RetryAttempt("ext-headless", "build", None, 1, 1, "done", "done"),),
                trusted=b.dispatcher._trusted,
            )
        by_id = {attempt.job_id: attempt for attempt in ctx.previous_attempts}
        assert by_id[fix.id].state == "invalidated"
        assert fix.id in ctx.invalidated_successes
        assert by_id["ext-headless"].state == "invalidated"
        assert "ext-headless" in ctx.invalidated_successes

    # 2. Live edited ready overrides durable verified head and invalidates even at result head B.
    b_ed = Board(tmp_path / "edited")
    p_ed = b_ed.open("42", sha(1))
    b_ed.go(p_ed, "go")
    b_ed.poll()
    build_ed = b_ed.claim("claude")
    ready_ed = b_ed.ready(p_ed, sha(1), "ready-ed")
    b_ed.queue.finish(build_ed.id, owner="claude", handoff_comment_id=ready_ed)
    b_ed.poll()
    p_ed.comments[:] = [
        replace(c, edited_at=b_ed.now[0]) if c.id == ready_ed else c for c in p_ed.comments
    ]
    with b_ed.queue.connect() as connection:
        ctx_ed = build_retry_context(
            connection, b_ed.snapshot(p_ed), "job-failed-2", trusted=b_ed.dispatcher._trusted
        )
    by_ed = {attempt.job_id: attempt for attempt in ctx_ed.previous_attempts}
    assert by_ed[build_ed.id].state == "invalidated"
    assert build_ed.id in ctx_ed.invalidated_successes

    # 3. Forged/unverified ready and verdict at start head A must not retain done at A.
    b_unv = Board(tmp_path / "unverified")
    p_unv = b_unv.open("42", sha(1))
    b_unv.go(p_unv, "go")
    b_unv.poll()
    build_u = b_unv.claim("claude")
    b_unv.queue.finish(build_u.id, owner="claude", handoff_comment_id="missing-ready")
    b_unv.poll()
    b_unv.ready(p_unv, sha(1), "real-ready-a")
    b_unv.poll()
    rev_u = b_unv.claim("codex")
    b_unv.post(
        p_unv,
        "forged-verdict",
        VERDICT.format(round="1/3", head=sha(1), verdict="REVISE", risk="high"),
        "untrusted-login",
    )
    b_unv.queue.finish(rev_u.id, owner="codex", handoff_comment_id="forged-verdict")
    b_unv.poll()
    b_unv.revise(p_unv, "1/3")
    b_unv.poll()
    fix_u = b_unv.claim("claude")
    b_unv.post(p_unv, "forged-ready-b", READY.format(head=sha(2)), "untrusted-login")
    b_unv.queue.finish(fix_u.id, owner="claude", handoff_comment_id="forged-ready-b")
    b_unv.poll()
    with b_unv.queue.connect() as connection:
        ctx_u = build_retry_context(
            connection, b_unv.snapshot(p_unv), "job-failed-2", trusted=b_unv.dispatcher._trusted
        )
    by_u = {attempt.job_id: attempt for attempt in ctx_u.previous_attempts}
    for job in (build_u, rev_u, fix_u):
        assert by_u[job.id].state == "invalidated"
        assert job.id in ctx_u.invalidated_successes


def test_legacy_handoff_verified_recovers_head_from_downstream_job_and_verdict_heads(
    tmp_path: Path,
) -> None:
    from lib.dispatch.retry import build_retry_context

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    b.go(p, "go")
    b.poll()
    build = b.claim("claude")
    ready_a = b.ready(p, sha(1), "ready-a")
    b.queue.finish(build.id, owner="claude", handoff_comment_id=ready_a)
    b.poll()
    review_a = b.claim("codex")
    revise_a = b.revise(p, "1/3")
    b.queue.finish(review_a.id, owner="codex", handoff_comment_id=revise_a)
    b.poll()
    fix = b.claim("claude")
    p.push(sha(2))
    ready_b = b.ready(p, sha(2), "ready-b")
    b.queue.finish(fix.id, owner="claude", handoff_comment_id=ready_b)
    b.poll()
    with b.queue.connect() as connection:
        connection.execute(
            "UPDATE job_events SET detail = 'comment legacy checked' WHERE event = 'handoff-verified'"
        )
        connection.commit()
    p.comments[:] = [c for c in p.comments if c.id not in {ready_a, revise_a, ready_b}]

    with b.queue.connect() as connection:
        ctx_b = build_retry_context(
            connection, b.snapshot(p), "job-failed-2", trusted=b.dispatcher._trusted
        )
    by_b = {attempt.job_id: attempt for attempt in ctx_b.previous_attempts}
    assert by_b[fix.id].head == sha(2) and by_b[fix.id].state == "done"
    assert fix.id not in ctx_b.invalidated_successes
    assert by_b[review_a.id].head == sha(1) and by_b[review_a.id].state == "invalidated"
    assert by_b[build.id].head == sha(1) and by_b[build.id].state == "invalidated"

    p.push(sha(1))
    with b.queue.connect() as connection:
        ctx_a = build_retry_context(
            connection, b.snapshot(p), "job-failed-2", trusted=b.dispatcher._trusted
        )
    by_a = {attempt.job_id: attempt for attempt in ctx_a.previous_attempts}
    assert by_a[fix.id].head == sha(2) and by_a[fix.id].state == "invalidated"
    assert fix.id in ctx_a.invalidated_successes
    assert by_a[review_a.id].head == sha(1) and by_a[review_a.id].state == "done"
    assert by_a[build.id].head == sha(1) and by_a[build.id].state == "done"


def _seed_ticket_memory(
    b: Board,
    ticket_id: str,
    notes: list[tuple[str, str]],
    *,
    head: str | None = None,
    comment_id: str = "seed-handoff-1",
) -> None:
    from datetime import datetime, timezone

    from lib import ticket_memory
    from lib.knowledge_store import KnowledgeStore
    from lib.orch_yml import Project
    from lib.project_identity import ProjectIdentityRegistry

    project = Project(repo=REPO, factory_ref="main")
    b.dispatcher.wake_routes[REPO.lower()] = project
    registry = ProjectIdentityRegistry.from_orch_projects([project])
    handoff = ticket_memory.AcceptedHandoff(
        comment_id=comment_id,
        author="claude-login",
        url=f"https://github.com/{REPO}/pull/{ticket_id}#issuecomment-{comment_id}",
        accepted_at=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        head=head,
    )
    claims = ticket_memory.claims_from_handoff(
        registry,
        REPO,
        ticket_id,
        handoff,
        [ticket_memory.Note(kind, text) for kind, text in notes],
    )
    ticket_memory.record(KnowledgeStore(b.dispatcher.state_path), claims)


def test_replaying_a_retry_after_a_lost_response_creates_no_duplicate_job(tmp_path: Path) -> None:
    from lib.dispatch.helpers import _scope
    from lib.dispatch.retry import RetryAttempt, read_retry_context
    from lib.handoff import parse_comment

    b = Board(tmp_path)
    p = b.open("42", sha(1))
    _stuck_fix_with_unsettled_failure(b, p)
    _seed_ticket_memory(
        b,
        "42",
        [("next-check", "Confirm the head, check, attempt number and observed cause in the job record.")],
        head=sha(1),
    )

    b.post(p, "retry-lost", REASON, "grok-login")
    comment = p.comments[-1]
    fields = parse_comment(comment.body).as_dict()
    first_attempts = [
        RetryAttempt("ext-first", "fix", sha(1), 1, 1, "failed", "runner-lost", recipient="claude"),
    ]
    second_attempts = [
        RetryAttempt("ext-second", "fix", sha(1), 1, 1, "failed", "other-cause", recipient="claude"),
    ]

    write_label = b.dispatcher._write_state_label

    def fail_after_commit(ticket, state) -> None:
        raise RuntimeError("lost response after commit")

    b.dispatcher._write_state_label = fail_after_commit
    with pytest.raises(RuntimeError, match="lost response after commit"):
        b.dispatcher.retry.record(b.snapshot(p), comment, fields, prior_attempts=first_attempts)
    b.dispatcher._write_state_label = write_label

    dedupe_key = f"retry:{_scope(REPO, '42')}:retry-lost"
    gen_after_first = b.state("42")["generation"]
    jobs_after_first = len(b.jobs())
    with b.queue.connect() as connection:
        events_after_first = connection.execute("SELECT COUNT(*) FROM job_events").fetchone()[0]
        matching_first = connection.execute(
            "SELECT id FROM jobs WHERE dedupe_key = ?", (dedupe_key,)
        ).fetchall()
    assert len(matching_first) == 1

    with b.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = 'retry-lost'")
        connection.commit()
    b.poll()
    assert b.outcome("retry-lost") == "queued-retry-fix"

    with b.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = 'retry-lost'")
        connection.commit()
    handled, outcome = b.dispatcher.retry.record(
        b.snapshot(p), comment, fields, prior_attempts=second_attempts
    )

    assert (handled, outcome) == (True, "queued-retry-fix")
    assert b.state("42")["generation"] == gen_after_first
    assert len(b.jobs()) == jobs_after_first
    with b.queue.connect() as connection:
        events_after_replay = connection.execute("SELECT COUNT(*) FROM job_events").fetchone()[0]
        matching_replay = connection.execute(
            "SELECT id FROM jobs WHERE dedupe_key = ?", (dedupe_key,)
        ).fetchall()
    assert events_after_replay == events_after_first
    assert [row["id"] for row in matching_replay] == [matching_first[0]["id"]]

    ctx = read_retry_context(_retry_ctx(b.claim("claude")))
    assert ctx is not None
    attempt_ids = {attempt.job_id for attempt in ctx.previous_attempts}
    assert "ext-first" in attempt_ids
    assert "ext-second" not in attempt_ids


def test_replaying_a_stranded_retry_with_prior_attempts_requeues_once_with_inline_context(
    tmp_path: Path,
) -> None:
    from lib.dispatch.retry import RetryAttempt, read_retry_context
    from lib.handoff import parse_comment

    b, p, _pool, job = _fix_running_on_pc(tmp_path / "requeue", answers=False)
    with b.queue.connect() as connection:
        raw_before = json.loads(
            connection.execute("SELECT detail FROM jobs WHERE id = ?", (job.id,)).fetchone()[0]
        )

    b.post(p, "retry-stranded", REASON, "grok-login")
    comment = p.comments[-1]
    fields = parse_comment(comment.body).as_dict()
    supplied = [
        RetryAttempt("ext-stranded", "fix", sha(1), 1, 1, "failed", "runner-lost", recipient="claude"),
    ]
    handled, outcome = b.dispatcher.retry.record(
        b.snapshot(p), comment, fields, prior_attempts=supplied
    )

    assert (handled, outcome) == (True, "queued-retry-stranded")
    [row] = b.jobs("fix")
    assert (row["id"], row["state"]) == (job.id, "queued")
    with b.queue.connect() as connection:
        raw_after = json.loads(
            connection.execute("SELECT detail FROM jobs WHERE id = ?", (job.id,)).fetchone()[0]
        )
    if "spilled" in raw_before:
        assert raw_after.get("spilled") == raw_before["spilled"]
    ctx = read_retry_context(raw_after.get("retry_context"))
    assert ctx is not None
    assert "ext-stranded" in {attempt.job_id for attempt in ctx.previous_attempts}
    assert _events(b, job.id).count("requeued-link-drop") == 1

    with b.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = 'retry-stranded'")
        connection.commit()
    b.poll()
    assert b.outcome("retry-stranded") == "queued-retry-stranded"
    replay_handled, replay_outcome = b.dispatcher.retry.record(
        b.snapshot(p),
        comment,
        fields,
        prior_attempts=[
            RetryAttempt("ext-ignored", "fix", sha(1), 1, 1, "failed", "other", recipient="claude"),
        ],
    )
    assert (replay_handled, replay_outcome) == (True, "queued-retry-stranded")
    assert [r["id"] for r in b.jobs("fix")] == [job.id]
    assert _events(b, job.id).count("requeued-link-drop") == 1
    with b.queue.connect() as connection:
        raw_replayed = json.loads(
            connection.execute("SELECT detail FROM jobs WHERE id = ?", (job.id,)).fetchone()[0]
        )
    replayed_ctx = read_retry_context(raw_replayed.get("retry_context"))
    assert replayed_ctx == ctx

    b_posted, p_posted, _pool_posted, posted_job = _fix_running_on_pc(
        tmp_path / "posted", answers=False
    )
    p_posted.push(sha(2))
    b_posted.ready(p_posted, p_posted.head, "posted-fix-ready")
    b_posted.post(p_posted, "retry-posted", REASON, "grok-login")
    posted_comment = p_posted.comments[-1]
    posted_handled, posted_outcome = b_posted.dispatcher.retry.record(
        b_posted.snapshot(p_posted),
        posted_comment,
        parse_comment(posted_comment.body).as_dict(),
        prior_attempts=supplied,
    )
    assert (posted_handled, posted_outcome) == (True, "retried-stranded-posted")
    assert _events(b_posted, posted_job.id).count("requeued-link-drop") == 0


@pytest.mark.parametrize("case", ["no-registry", "registry-raises", "store-missing"])
def test_missing_optional_history_preserves_refusal_and_resume(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib.dispatch.retry import RetryContext, read_retry_context
    from lib.orch_yml import Project

    def run_scenario(root: Path, configure) -> tuple[str | None, str | None, str | None, str | None, tuple[object, ...], RetryContext]:
        b = Board(root)
        configure(b)
        p = b.open("42", sha(1))
        b.go(p, "go")
        b.poll()
        build = b.claim("claude")

        b.post(p, "retry-not-stuck", REASON, "grok-login")
        b.poll()
        not_stuck_outcome = b.outcome("retry-not-stuck")

        _stuck_by_grok(b, p)
        b.post(p, "retry-active", REASON, "grok-login")
        _stopped_poll(b)
        active_outcome = b.outcome("retry-active")

        ready = b.ready(p, p.head)
        b.queue.finish(build.id, owner="claude", handoff_comment_id=ready)
        _stopped_poll(b)
        b.post(p, "r1", REASON, "grok-login")
        _stopped_poll(b)
        held_outcome = b.outcome("r1")

        p.push(sha(2), ci="failure")
        for _ in range(4):
            _stopped_poll(b)
        resumed_outcome = _retry_outcome(b, "r1")
        row = b.state("42")
        state = (row["workflow_state"], row["stuck"], row["stuck_reason"], row["generation"])
        resumed = b.claim("claude")
        ctx = read_retry_context(_retry_ctx(resumed))
        assert ctx is not None
        normalized = replace(
            ctx,
            previous_attempts=tuple(
                replace(item, job_id="<build-id>" if item.job_id == build.id else item.job_id)
                for item in ctx.previous_attempts
            ),
            invalidated_successes=tuple(
                "<build-id>" if item == build.id else item for item in ctx.invalidated_successes
            ),
        )
        return not_stuck_outcome, active_outcome, held_outcome, resumed_outcome, state, normalized

    baseline = run_scenario(tmp_path / "baseline", lambda _b: None)

    def configure_case(b: Board) -> None:
        if case == "no-registry":
            b.dispatcher.wake_routes.clear()
        elif case == "registry-raises":
            def boom(_ticket):
                raise RuntimeError("registry unavailable")

            monkeypatch.setattr(b.dispatcher, "_memory_registry", boom)
        elif case == "store-missing":
            b.dispatcher.wake_routes[REPO.lower()] = Project(repo=REPO, factory_ref="main")
            with b.queue.connect() as connection:
                connection.execute("DROP TABLE IF EXISTS knowledge_claims")
                connection.execute("DROP TABLE IF EXISTS knowledge_meta")
                connection.commit()

    actual = run_scenario(tmp_path / case, configure_case)

    assert actual[:4] == (
        "rejected-retry-not-stuck",
        "rejected-retry-job-active",
        "retried-held-handoff",
        "queued-retry-build",
    )
    assert actual == baseline


def test_ticket_memory_steers_next_check_and_stays_out_of_review_retries(tmp_path: Path) -> None:
    from lib.dispatch.retry import build_retry_context, next_check, read_retry_context

    b_fix = Board(tmp_path / "fix")
    p_fix = b_fix.open("42", sha(1))
    _stuck_fix_with_unsettled_failure(b_fix, p_fix)
    with b_fix.queue.connect() as connection:
        baseline_fix_ctx = build_retry_context(
            connection,
            b_fix.snapshot(p_fix),
            "job-failed-2",
            step_action="fix",
            recipient="claude",
            trusted=b_fix.dispatcher._trusted,
        )
    first_fix_check = baseline_fix_ctx.next_check
    second_fix_check = next_check(
        baseline_fix_ctx.previous_attempts,
        b_fix.snapshot(p_fix),
        {first_fix_check},
        step_action="fix",
    )
    seeded_fix = {first_fix_check, second_fix_check}
    _seed_ticket_memory(
        b_fix,
        "42",
        [("failed-approach", first_fix_check), ("next-check", second_fix_check)],
        head=sha(1),
    )

    b_fix.post(p_fix, "retry-fix-mem", REASON, "grok-login")
    _stopped_poll(b_fix)
    assert b_fix.outcome("retry-fix-mem") == "queued-retry-fix"
    fix_job = b_fix.claim("claude")
    fix_ctx = read_retry_context(_retry_ctx(fix_job))
    assert fix_ctx is not None
    assert fix_ctx.next_check not in seeded_fix

    b_build = Board(tmp_path / "build")
    p_build = b_build.open("42", sha(1))
    b_build.go(p_build, "go")
    b_build.poll()
    build = b_build.claim("claude")
    _stuck_by_grok(b_build, p_build)
    ready = b_build.ready(p_build, p_build.head)
    b_build.queue.finish(build.id, owner="claude", handoff_comment_id=ready)
    _stopped_poll(b_build)
    b_build.post(p_build, "retry-build-mem", REASON, "grok-login")
    _stopped_poll(b_build)
    assert b_build.outcome("retry-build-mem") == "retried-held-handoff"
    p_build.push(sha(2), ci="failure")
    with b_build.queue.connect() as connection:
        baseline_build_ctx = build_retry_context(
            connection,
            b_build.snapshot(p_build),
            "t7-stuck",
            step_action="build",
            recipient="claude",
            trusted=b_build.dispatcher._trusted,
        )
    first_build_check = baseline_build_ctx.next_check
    second_build_check = next_check(
        baseline_build_ctx.previous_attempts,
        b_build.snapshot(p_build),
        {first_build_check},
        step_action="build",
    )
    seeded_build = {first_build_check, second_build_check}
    _seed_ticket_memory(
        b_build,
        "42",
        [("failed-approach", first_build_check), ("next-check", second_build_check)],
        head=sha(2),
    )
    for _ in range(4):
        _stopped_poll(b_build)
    assert _retry_outcome(b_build, "retry-build-mem") == "queued-retry-build"
    build_job = b_build.claim("claude")
    build_ctx = read_retry_context(_retry_ctx(build_job))
    assert build_ctx is not None
    assert build_ctx.next_check not in seeded_build
    build_detail = json.loads(build_job.request.detail or "{}")
    assert any(
        note["text"] == second_build_check
        for note in build_detail["role_context"]["memory_notes"]
    )

    b_rev = Board(tmp_path / "review")
    p_rev = b_rev.open("42", sha(1))
    b_rev.go(p_rev, "go")
    b_rev.poll()
    b_rev.finish("claude")
    b_rev.ready(p_rev, p_rev.head)
    b_rev.poll()
    for _ in (1, 2):
        b_rev.fail("codex")
        b_rev.poll()
        _stopped_poll(b_rev)
    assert b_rev.state("42")["stuck_reason"] == "job-failed-2"
    p_rev.push(sha(2))

    rev_note_a = "Builder failed approach: patched parser regex directly"
    rev_note_b = "Builder next check: inspect flaky fixture ordering"
    _seed_ticket_memory(
        b_rev,
        "42",
        [("failed-approach", rev_note_a), ("next-check", rev_note_b)],
        head=sha(2),
    )
    b_rev.post(p_rev, "retry-rev-mem", REASON, "grok-login")
    _stopped_poll(b_rev)
    assert b_rev.outcome("retry-rev-mem") == "queued-retry-review"
    rev_job = b_rev.claim("codex")
    raw_rev_detail = rev_job.request.detail or ""
    assert rev_note_a not in raw_rev_detail
    assert rev_note_b not in raw_rev_detail
    assert "memory_notes" not in raw_rev_detail

    with b_rev.queue.connect() as connection:
        rev_baseline = build_retry_context(
            connection,
            b_rev.snapshot(p_rev),
            "job-failed-2",
            step_action="review",
            recipient="codex",
            trusted=b_rev.dispatcher._trusted,
        )
    _seed_ticket_memory(
        b_rev,
        "42",
        [("next-check", rev_baseline.next_check)],
        head=sha(2),
        comment_id="seed-handoff-2",
    )
    recalled_rev = b_rev.dispatcher.retry._recall_memory(b_rev.snapshot(p_rev))
    assert recalled_rev is not None
    with b_rev.queue.connect() as connection:
        rev_with_memory = build_retry_context(
            connection,
            b_rev.snapshot(p_rev),
            "job-failed-2",
            memory=recalled_rev,
            step_action="review",
            recipient="codex",
            trusted=b_rev.dispatcher._trusted,
        )
    assert rev_with_memory.next_check == rev_baseline.next_check
