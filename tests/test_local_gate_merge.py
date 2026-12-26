"""A PR whose ci.local_gate has no pass at the exact head never merges, and is never stranded:
a waiter is asked to run the gate there, and only a failure becomes a fix job."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lib import merge_queue_status
from lib.dispatcher import CIResult, ReviewShipper, ShipError
from lib.factory_md import CheckCommand, HoldConfig
from lib.hook_t8 import T8Hook
from lib.queue import LOCAL_GATE_FAILED, LOCAL_GATE_PASSED, LOCAL_GATE_UNAVAILABLE
from tests.merge_queue_support import PR, Board, sha
from tests.test_local_gate import FEATURE, _factory_text, _serve_factory_md, origin  # noqa: F401
from tests.test_merge_queue_gate import post_ok

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")
NOT_RUN = CIResult("not-run", reported=False)
NO_RESULT = "no gate result at this head"
EXIT_1 = "local_gate failed: exit 1"
FAILED_AT_2 = f"ci.local_gate failed at {sha(2)[:12]}: {EXIT_1}"


def after_board(tmp_path: Path, **options) -> GateBoard:
    """ship: after:tracy-site, with the approver's ok shipping through ReviewShipper."""
    board = GateBoard(tmp_path, ship="after:tracy-site", **options)
    board.dispatcher.trusted_logins["github"]["tracy-login"] = {"tracy-site"}
    hook = T8Hook(ReviewShipper(board.dispatcher, board))
    hook.initialize(board.dispatcher)
    board.dispatcher.hooks = (hook,)
    shipped = board.actions.fast_forwards
    board.actions.branch_tip = lambda ticket, branch: shipped[-1][1] if shipped else sha(0)
    return board


class GateBoard(Board):
    base = FEATURE
    ready_starts_review = False

    def __init__(self, tmp_path: Path, **options) -> None:
        super().__init__(tmp_path, **options)
        self.factory = replace(
            self.factory, base_branch=self.base, ci_branches=("main",),
            ci_local_gate=CheckCommand("make gate", 60),
        )

    def snapshot(self, pr: PR, *, fresh: bool = False):
        return replace(
            super().snapshot(pr, fresh=fresh), pr_base=self.factory.base_branch,
            ready_starts_review=self.ready_starts_review,
        )

    def built(self, gate_head: str | None, head: str = sha(1)) -> tuple[PR, str]:
        """A PR whose build posted a ready, its gate recorded at gate_head."""
        pr = self.open("42", head)
        pr.ci = dict.fromkeys((head, sha(2), sha(3)), NOT_RUN)
        self.go(pr, "go")
        self.poll()
        job = self.claim("claude")
        if gate_head is not None:
            self.gate(job.id, "r1", gate_head)
        self.queue.finish(job.id, owner="claude", handoff_comment_id="r1")
        self.ready(pr, pr.head, "r1")
        self.poll()
        return pr, job.id

    def gate(self, job_id: str, comment: str, head: str, event: str = LOCAL_GATE_PASSED, **reason) -> None:
        self.queue.record_head_check(job_id, event=event, comment_id=comment, head=head, **reason)

    def reviewed(self, pr: PR, comment: str = "a1") -> None:
        self.finish("codex")
        self.approve(pr, comment_id=comment)
        self.poll()
        self.poll()

    def moved(self, head: str = sha(2)) -> PR:
        """An approved PR in the queue whose head moved on GitHub with the same patch, no ready."""
        pr, _job = self.built(sha(1))
        pr.mergeable = pr.mergeable_state = None
        self.reviewed(pr)
        assert self.state("42")["workflow_state"] == "merge-queue"
        pr.head, pr.mergeable, pr.mergeable_state = head, True, "clean"
        self.actions.patch_ids.update({sha(1): "a" * 40, head: "a" * 40})
        return pr

    def gate_events(self) -> list[tuple[str, str, str]]:
        with self.queue.connect() as connection:
            return [
                tuple(row)
                for row in connection.execute(
                    "SELECT job_id, event, detail FROM job_events WHERE event LIKE 'local-gate%' ORDER BY id"
                )
            ]

    def asked(self) -> list[str]:
        return [detail for _job, event, detail in self.gate_events() if event == LOCAL_GATE_UNAVAILABLE]

    def waits(self) -> list[tuple[str, str, str]]:
        with self.queue.connect() as connection:
            return [tuple(row) for row in connection.execute("SELECT comment_id, head, reason FROM ci_waits")]

    def flags(self) -> list[str]:
        with self.queue.connect() as connection:
            rows = connection.execute("SELECT detail FROM needs_attention WHERE reason = 'ci-stale'")
            return [row[0] for row in rows]

    def fail_gate(self, comment: str, head: str) -> None:
        self.gate(self.gate_events()[-1][0], comment, head, LOCAL_GATE_FAILED, reason=EXIT_1)

    def forget_passes(self) -> None:
        with self.queue.connect() as connection:
            connection.execute("DELETE FROM job_events WHERE event = ?", (LOCAL_GATE_PASSED,))

    def queue_reason(self) -> str:
        with self.queue.connect() as connection:
            return connection.execute("SELECT reason FROM merge_queue_observations").fetchone()[0]


@pytest.mark.parametrize("gate_head", [None, sha(7)], ids=["never-ran", "ran-at-another-head"])
def test_a_ready_with_no_pass_at_its_head_waits_for_a_waiter_to_run_the_gate(
    tmp_path: Path, gate_head: str | None
) -> None:
    board = GateBoard(tmp_path)
    pr, job_id = board.built(gate_head)
    board.poll()

    assert board.jobs("review") == []
    assert board.asked() == [f"handoff r1: at {sha(1)}: {NO_RESULT}"]
    assert board.waits() == [("r1", sha(1), "local-gate-waiting")]

    board.gate(job_id, "r1", sha(1))
    board.poll()
    board.reviewed(pr)
    assert pr.merged


def test_a_queued_head_that_moved_without_a_ready_waits_for_the_gate_then_merges(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    pr = board.moved()
    for _ in range(3):
        board.poll()

    assert not pr.merged
    assert board.queue_reason() == "local-gate"
    assert merge_queue_status.WAITS["local-gate"] == "Local gate not passed"
    assert board.asked() == [f"handoff a1: at {sha(2)}: {NO_RESULT}"]
    assert board.waits() == [("a1", sha(2), "local-gate-waiting")]
    assert board.jobs("fix") == []

    board.gate(board.gate_events()[-1][0], "a1", sha(2))
    board.poll()
    assert pr.merged
    assert board.waits() == []


def test_each_new_head_is_asked_for_once(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    pr = board.moved()
    board.poll()
    pr.head = sha(3)
    board.actions.patch_ids[sha(3)] = "a" * 40
    for _ in range(3):
        board.poll()

    assert not pr.merged
    assert board.asked() == [f"handoff a1: at {head}: {NO_RESULT}" for head in (sha(2), sha(3))]


def test_a_gate_that_fails_on_a_queued_head_gets_one_fix_job_whose_ready_merges(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    pr = board.moved()
    board.poll()
    job_id = board.gate_events()[-1][0]
    board.gate(job_id, "a1", sha(2), LOCAL_GATE_FAILED, reason="local_gate failed: exit 1")
    for _ in range(3):
        board.poll()

    assert not pr.merged
    (fix,) = board.jobs("fix")
    assert fix["head"] == sha(2)
    assert f"ci.local_gate failed at {sha(2)}: local_gate failed: exit 1" in fix["detail"]
    assert board.state("42")["workflow_state"] == "fixing"

    job = board.claim("claude")
    pr.head = sha(3)
    board.actions.patch_ids[sha(3)] = "b" * 40
    board.gate(job.id, "r2", sha(3))
    board.queue.finish(job.id, owner="claude", handoff_comment_id="r2")
    board.ready(pr, sha(3), "r2")
    board.poll()
    board.reviewed(pr, "a2")
    assert pr.merged


def test_a_ready_no_job_posted_is_reviewed_and_the_queue_asks_for_the_gate(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    board.ready_starts_review = True
    pr = board.open("42", sha(1))
    pr.ci = {sha(1): NOT_RUN}
    board.ready(pr, sha(1), "r1")
    board.poll()
    (review,) = board.jobs("review")
    assert board.asked() == []

    board.reviewed(pr)
    assert not pr.merged
    assert board.queue_reason() == "local-gate"
    assert board.gate_events() == [
        (review["id"], LOCAL_GATE_UNAVAILABLE, f"handoff a1: at {sha(1)}: {NO_RESULT}")
    ]

    board.gate(review["id"], "a1", sha(1))
    board.poll()
    assert pr.merged


def test_a_waiter_runs_the_gate_the_queue_asked_for(tmp_path: Path, origin: str) -> None:  # noqa: F811
    from tests.handoff_store import env_store
    from tests.test_local_gate import remote_waiter

    (tmp_path / "waiter").mkdir()
    (tmp_path / "board").mkdir()
    marker = tmp_path / "gated"
    text = _factory_text(f'test "$(git rev-parse HEAD)" = {origin} && touch {marker}')
    waiter, *_ = remote_waiter(tmp_path / "waiter", origin, _factory_text("true"), FEATURE)
    board = GateBoard(tmp_path / "board")
    pr = board.moved(origin)
    pr.ci[origin] = NOT_RUN
    board.poll()
    assert not pr.merged

    _serve_factory_md(env_store(), text)
    waiter.queue = board.queue
    with board.queue.connect() as connection:
        recipient = connection.execute(
            "SELECT recipient FROM jobs WHERE id = ?", (board.gate_events()[-1][0],)
        ).fetchone()[0]
    waiter.recipient = recipient
    board.now[0] += 601
    waiter._retry_waiting_gates()

    assert marker.exists()
    board.poll()
    assert pr.merged


def test_an_approvers_ok_waits_for_the_gate(tmp_path: Path) -> None:
    board = after_board(tmp_path, finish_line=None)
    shipped = board.actions.fast_forwards
    pr, _job = board.built(sha(1))
    board.reviewed(pr)
    board.forget_passes()
    post_ok(board, pr)
    board.poll()
    assert shipped == []
    assert board.asked() == [f"handoff a1: at {sha(1)}: {NO_RESULT}"]
    assert board.waits() == [("a1", sha(1), "local-gate-waiting")]

    board.gate(board.gate_events()[-1][0], "a1", sha(1))
    board.poll()
    assert shipped == [(FEATURE, sha(1))]


def test_a_gate_wait_with_no_progress_needs_attention(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    board.moved()
    board.poll()
    board.poll()
    board.now[0] += 7300
    board.poll()
    assert board.flags() == [f"CI local-gate-waiting on {sha(2)[:12]} for 2.0 hours with no progress"]


def test_a_gate_wait_keeps_its_clock_while_another_wait_comes_and_goes(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    pr = board.moved()
    board.poll()
    for _ in range(9):
        board.now[0] += 1000
        pr.mergeable = None
        board.poll()
        pr.mergeable = True
        board.poll()
    (flag,) = board.flags()
    assert flag.startswith(f"CI local-gate-waiting on {sha(2)[:12]} for 2.")

    pr.mergeable, pr.head = None, sha(3)
    board.actions.patch_ids[sha(3)] = "a" * 40
    board.poll()
    board.poll()
    assert (board.waits(), board.flags()) == ([], [])


def test_a_ready_and_the_queue_failing_at_one_head_get_one_fix_job(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    pr = board.moved()
    board.poll()
    board.ready(pr, sha(2), "r2")
    board.poll()
    board.poll()
    assert board.asked() == [f"handoff {comment}: at {sha(2)}: {NO_RESULT}" for comment in ("a1", "r2")]
    for comment in ("a1", "r2"):
        board.fail_gate(comment, sha(2))
        board.poll()
        board.poll()
        assert len(board.jobs("fix")) == 1


def test_a_gate_unavailable_at_another_head_does_not_strand_the_ready(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    pr = board.open("42", sha(1))
    pr.ci = {sha(1): NOT_RUN}
    board.go(pr, "go")
    board.poll()
    job = board.claim("claude")
    board.gate(job.id, "r1", sha(7), LOCAL_GATE_UNAVAILABLE, reason="no docker")
    board.queue.finish(job.id, owner="claude", handoff_comment_id="r1")
    board.ready(pr, sha(1), "r1")
    board.poll()
    board.poll()
    assert board.asked()[1:] == [f"handoff r1: at {sha(1)}: {NO_RESULT}"]

    board.gate(job.id, "r1", sha(1))
    board.poll()
    board.reviewed(pr)
    assert pr.merged


def handoff_without_a_gate(tmp_path: Path, case: str, **options) -> tuple[GateBoard, PR, str]:
    board = GateBoard(tmp_path, finish_line="ready-for-review", **options)
    if case == "ready-without-a-job":
        board.ready_starts_review = True
        pr = board.open("42", sha(2))
        pr.ci = {sha(2): NOT_RUN}
        board.ready(pr, sha(2), "r1")
        board.poll()
        board.reviewed(pr)
    else:
        pr, _job = board.built(sha(1))
        board.finish("codex")
        board.approve(pr, comment_id="a1")
        pr.head = sha(2)
        board.actions.patch_ids.update({sha(1): "a" * 40, sha(2): "a" * 40})
        board.poll()
        board.poll()
    return board, pr, board.gate_events()[-1][0]


HANDOFF_CASES = pytest.mark.parametrize("case", ["ready-without-a-job", "moved-before-the-approve-was-read"])


@HANDOFF_CASES
def test_a_handoff_waits_for_the_gate_at_its_head(tmp_path: Path, case: str) -> None:
    board, _pr, job_id = handoff_without_a_gate(tmp_path, case)
    assert board.actions.handoffs == []
    assert board.asked() == [f"handoff a1: at {sha(2)}: {NO_RESULT}"]
    assert board.waits() == [("a1", sha(2), "local-gate-waiting")]

    board.gate(job_id, "a1", sha(2))
    board.poll()
    assert board.actions.handoffs == [sha(2)]
    assert board.waits() == []


@HANDOFF_CASES
def test_a_gate_that_fails_before_a_handoff_gets_one_fix_whose_ready_is_handed_off(tmp_path: Path, case: str) -> None:
    board, pr, _job_id = handoff_without_a_gate(tmp_path, case)
    board.fail_gate("a1", sha(2))
    for _ in range(3):
        board.poll()
    assert board.actions.handoffs == []
    (fix,) = board.jobs("fix")
    assert f"ci.local_gate failed at {sha(2)}: {EXIT_1}" in fix["detail"]
    assert (board.state("42")["workflow_state"], board.waits(), board.flags()) == ("fixing", [], [])

    job = board.claim("claude")
    pr.push(sha(3))
    pr.ci[sha(3)] = NOT_RUN
    board.actions.patch_ids[sha(3)] = "b" * 40
    board.gate(job.id, "r3", sha(3))
    board.queue.finish(job.id, owner="claude", handoff_comment_id="r3")
    board.ready(pr, sha(3), "r3")
    board.poll()
    board.reviewed(pr, "a3")
    assert board.actions.handoffs == [sha(3)]


def test_a_handoff_with_a_pass_at_its_head_does_not_wait(tmp_path: Path) -> None:
    board = GateBoard(tmp_path, finish_line="ready-for-review")
    pr, _job = board.built(sha(1))
    board.reviewed(pr)
    assert board.actions.handoffs == [sha(1)]
    assert (board.asked(), board.waits()) == ([], [])


def test_a_failed_handoff_is_retried_only_with_a_gate_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board = GateBoard(tmp_path, finish_line="ready-for-review")
    pr, job_id = board.built(sha(1))

    def fail(ticket: object, head: str) -> None:
        error = ShipError("not ready")
        error.write_confirmed = False
        raise error

    with monkeypatch.context() as patched:
        patched.setattr(board.actions, "handoff", fail)
        board.finish("codex")
        board.approve(pr, comment_id="a1")
        board.poll()
    board.forget_passes()
    board.poll()
    board.poll()
    assert board.actions.handoffs == []
    assert board.asked() == [f"handoff a1: at {sha(1)}: {NO_RESULT}"]
    assert board.waits() == [("a1", sha(1), "local-gate-waiting")]

    board.gate(job_id, "a1", sha(1))
    board.poll()
    assert board.actions.handoffs == [sha(1)]
    assert board.waits() == []


HOLD = HoldConfig(label="hold", approver="tracy-login", paths=())


def test_a_gate_failure_on_a_held_pr_is_shown_and_never_fixed(tmp_path: Path) -> None:
    board = GateBoard(tmp_path, hold=HOLD)
    board.dispatcher.trusted_logins["github"]["tracy-login"] = {"tracy-site"}
    pr, _job = board.built(sha(1))
    pr.labels = ("hold",)
    pr.mergeable = pr.mergeable_state = None
    board.reviewed(pr)
    post_ok(board, pr)
    board.poll()
    pr.head, pr.mergeable, pr.mergeable_state = sha(2), True, "clean"
    board.actions.patch_ids.update({sha(1): "a" * 40, sha(2): "a" * 40})
    board.poll()
    assert board.queue_reason() == "local-gate"

    board.fail_gate("a1", sha(2))
    for _ in range(4):
        board.poll()
    assert board.flags() == [FAILED_AT_2]
    assert board.queue_reason() == "local-gate-failed"
    assert board.waits() == [("a1", sha(2), "local-gate-failed")]
    assert len(board.jobs("ci-stale")) == 1
    assert board.jobs("fix") == []
    assert not pr.merged

    pr.head = sha(3)
    board.actions.patch_ids[sha(3)] = "a" * 40
    board.poll()
    board.poll()
    assert board.flags() == []
    assert board.waits() == [("a1", sha(3), "local-gate-waiting")]


def test_a_gate_failure_on_a_held_handoff_is_shown_and_never_fixed(tmp_path: Path) -> None:
    board = GateBoard(tmp_path, finish_line="ready-for-review", hold=HOLD)
    pr, _job = board.built(sha(1))
    pr.labels = ("hold",)
    board.finish("codex")
    board.approve(pr, comment_id="a1")
    pr.head = sha(2)
    board.actions.patch_ids.update({sha(1): "a" * 40, sha(2): "a" * 40})
    board.poll()
    board.fail_gate("a1", sha(2))
    for _ in range(3):
        board.poll()
    assert board.flags() == [FAILED_AT_2]
    assert (board.jobs("fix"), board.actions.handoffs) == ([], [])


def test_a_gate_failure_before_an_approvers_ok_is_shown(tmp_path: Path) -> None:
    board = after_board(tmp_path, finish_line="merge")
    pr, _job = board.built(sha(1))
    pr.mergeable = pr.mergeable_state = None
    board.reviewed(pr)
    pr.head, pr.mergeable, pr.mergeable_state = sha(2), True, "clean"
    board.actions.patch_ids.update({sha(1): "a" * 40, sha(2): "a" * 40})
    board.poll()
    board.fail_gate("a1", sha(2))
    for _ in range(3):
        board.poll()
    assert board.flags() == [FAILED_AT_2]
    assert board.queue_reason() == "local-gate-failed"
    assert board.jobs("fix") == []


def test_an_ok_refused_by_a_failed_gate_leaves_no_wait(tmp_path: Path) -> None:
    board = after_board(tmp_path, finish_line=None)
    pr, _job = board.built(sha(1))
    board.reviewed(pr)
    board.forget_passes()
    post_ok(board, pr)
    board.poll()
    board.fail_gate("a1", sha(1))
    board.poll()
    assert board.waits() == []
    board.now[0] += 7300
    board.poll()
    board.poll()
    assert (board.flags(), board.actions.fast_forwards) == ([], [])


def test_a_gate_pass_at_the_head_merges(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    pr, _job = board.built(sha(1))
    board.reviewed(pr)
    assert pr.merged
    assert board.asked() == []


def test_a_pr_into_a_ci_branch_needs_no_gate(tmp_path: Path) -> None:
    board = GateBoard(tmp_path)
    board.factory = replace(board.factory, base_branch="main")
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    board.poll()
    assert pr.merged
    assert board.asked() == []
