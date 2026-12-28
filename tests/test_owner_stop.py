"""The owner's stop on a queued PR holds its merge until the owner lifts it."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from lib.dispatch.merge_queue import _is_stop
from lib.dispatch.types import DraftEvent, PullReview, RetryableShipError
from lib.dispatcher import ReviewShipper, TicketRef
from lib.factory_md import HoldConfig
from lib.github_actions import GhResult, GitHubAdapterError
from lib.hold import MergeStep, MergeUpdate
from lib.hook_t8 import T8Hook
from lib.orch_yml import Approvals
from lib.poll_source import LivePollSource
from lib.secret_scan import ScanResult
from lib.update_check import MovedHead
from tests.merge_queue_support import APPROVE, PR, Board, sha
from tests.qa_support import evidence_verdict, qa_config, qa_report, scenarios
from tests.test_live_poll import FACTORY, FakeGh, config

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")
OWNER = "grok-login"
WORKER = "codex-login"


@dataclass
class ReviewedPR:
    reviews: list[PullReview] = field(default_factory=list)
    drafts: list[DraftEvent] = field(default_factory=list)


class StopBoard(Board):
    def __init__(self, tmp_path: Path, *, hold: HoldConfig | None = HoldConfig(approver=OWNER)) -> None:
        super().__init__(tmp_path, hold=hold)
        self.github = ReviewedPR()
        self.after_fresh_read: Callable[[], None] | None = None

    def snapshot(self, pr: PR, *, fresh: bool = False):
        ticket = super().snapshot(pr, fresh=fresh)
        if not fresh:
            return ticket
        return replace(ticket, reviews=tuple(self.github.reviews), draft_events=tuple(self.github.drafts))

    def fresh_ticket(self, ref: TicketRef):
        ticket = super().fresh_ticket(ref)
        if self.after_fresh_read is not None:
            self.after_fresh_read()
        return ticket

    def reread_stops(self, ticket):
        return replace(
            ticket,
            comments=tuple(self.pr(ticket.ticket_id).comments),
            reviews=tuple(self.github.reviews),
            draft_events=tuple(self.github.drafts),
        )

    def hold_reasons(self) -> str:
        with self.queue.connect() as connection:
            (row,) = connection.execute("SELECT reasons FROM ship_holds").fetchall()
        return str(row["reasons"])

    def queued(self) -> PR:
        """An approved PR in the queue that GitHub has not found mergeable yet."""
        pr = self.open("42", sha(1))
        pr.changed_files = ("README.md",)
        self.build_and_approve(pr, mergeable=None)
        assert self.state("42")["workflow_state"] == "merge-queue"
        return pr

    def mergeable(self, pr: PR) -> None:
        pr.mergeable, pr.mergeable_state = True, "clean"
        self.poll()
        self.poll()

    def stop(self, pr: PR, how: str, who: str = OWNER) -> None:
        self.now[0] += 10
        if how == "comment":
            self.post(pr, "stop-1", "Stop. The copy is wrong.", who)
        elif how == "review":
            self.github.reviews.append(PullReview("70", who, "CHANGES_REQUESTED", self.now[0]))
        else:
            self.github.drafts.append(DraftEvent("80", who, True, self.now[0]))


@pytest.mark.parametrize("how", ["comment", "review", "draft"])
def test_the_owners_stop_holds_a_queued_merge_and_asks_once(tmp_path: Path, how: str) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, how)
    board.mergeable(pr)

    assert (pr.merged, board.actions.merges) == (False, [])
    (wake,) = board.wakes("awaiting-ok")
    assert (wake["reasons"], wake["head"]) == (["owner-stop"], pr.head)

    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    board.poll()
    assert pr.merged


@pytest.mark.parametrize("how", ["comment", "review", "draft"])
def test_undoing_the_stop_on_github_resumes_the_merge(tmp_path: Path, how: str) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, how)
    board.mergeable(pr)
    assert not pr.merged

    if how == "comment":
        pr.comments = [item for item in pr.comments if item.id != "stop-1"]
    elif how == "review":
        board.github.reviews[0] = replace(board.github.reviews[0], state="DISMISSED")
    else:
        board.github.drafts.append(DraftEvent("81", OWNER, False, board.now[0]))
    board.poll()
    assert pr.merged


@pytest.mark.parametrize("how", ["comment", "review", "draft"])
def test_another_logins_stop_does_not_hold(tmp_path: Path, how: str) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, how, WORKER)
    board.mergeable(pr)
    assert pr.merged


def test_only_the_owner_lifts_the_stop(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, "draft")
    board.github.drafts.append(DraftEvent("81", WORKER, False, board.now[0] + 1))
    board.github.reviews.append(PullReview("71", WORKER, "APPROVED", board.now[0] + 1))
    board.post(pr, "ok-1", f"/ok {pr.head}", WORKER)
    board.post(pr, "ok-2", f"/ok {sha(9)}", OWNER)
    board.mergeable(pr)
    assert not pr.merged


@pytest.mark.parametrize("who", [OWNER, WORKER])
def test_an_approve_verdict_does_not_lift_the_stop(tmp_path: Path, who: str) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, "comment")
    board.post(pr, "approve-again", APPROVE.format(round="2/3", head=pr.head), who)
    board.mergeable(pr)
    assert not pr.merged


def test_an_ok_older_than_the_stop_clears_the_held_path_but_not_the_stop(tmp_path: Path) -> None:
    board = StopBoard(tmp_path, hold=HoldConfig(approver=OWNER, paths=("deploy/**",)))
    pr = board.open("42", sha(1))
    pr.changed_files = ("deploy/unit.service",)
    board.build_and_approve(pr)
    assert board.state("42")["workflow_state"] == "awaiting-ok"
    pr.mergeable, pr.mergeable_state = None, None
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    board.stop(pr, "comment")
    board.mergeable(pr)

    assert not pr.merged
    assert board.wakes("awaiting-ok")[-1]["reasons"] == ["owner-stop"]
    board.post(pr, "ok-2", f"/ok {pr.head}", OWNER)
    board.poll()
    assert pr.merged


def held_and_stopped(tmp_path: Path) -> tuple[StopBoard, PR]:
    """A queued PR that grew into a held path, then the owner's stop."""
    board = StopBoard(tmp_path, hold=HoldConfig(approver=OWNER, paths=("deploy/**",)))
    pr = board.queued()
    pr.changed_files = ("deploy/unit.service",)
    board.stop(pr, "comment")
    board.mergeable(pr)
    return board, pr


def test_a_stop_on_a_held_path_records_and_asks_about_both(tmp_path: Path) -> None:
    board, pr = held_and_stopped(tmp_path)

    (wake,) = board.wakes("awaiting-ok")
    assert (wake["reasons"], wake["held_paths"], wake["stop"]) == (
        ["paths", "owner-stop"], ["deploy/unit.service"], "stop-1",
    )
    assert board.hold_reasons() == "paths,owner-stop"

    pr.comments = [item for item in pr.comments if item.id != "stop-1"]
    board.poll()
    assert not pr.merged, "undoing the stop leaves the held path"
    assert board.hold_reasons() == "paths"
    assert len(board.wakes("awaiting-ok")) == 1, "its wake already named the path"
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    board.poll()
    assert pr.merged


def test_a_stop_a_late_verdict_and_a_held_path_make_one_hold(tmp_path: Path) -> None:
    board = StopBoard(tmp_path, hold=HoldConfig(approver=OWNER, paths=("deploy/**",)))
    pr = board.queued()
    pr.changed_files = ("deploy/unit.service",)
    board.stop(pr, "draft")
    board.revise(pr, "1/3")
    board.mergeable(pr)

    assert not pr.merged
    (wake,) = board.wakes("awaiting-ok")
    assert wake["reasons"] == ["paths", "owner-stop", "late-verdict"]
    assert (wake["verdict"], wake["held_paths"]) == ("revise-42-1/3", ["deploy/unit.service"])


def test_an_unread_hold_beside_a_stop_is_not_recorded_as_the_stop_alone(tmp_path: Path) -> None:
    board = StopBoard(tmp_path, hold=HoldConfig(approver=OWNER, paths=("deploy/**",)))
    pr = board.queued()
    pr.changed_files = None  # type: ignore[assignment]
    board.stop(pr, "comment")
    board.mergeable(pr)
    assert (pr.merged, board.wakes("awaiting-ok")) == (False, [])

    pr.changed_files = ("deploy/unit.service",)
    board.poll()
    (wake,) = board.wakes("awaiting-ok")
    assert wake["reasons"] == ["paths", "owner-stop"]


def test_a_cached_read_does_not_clear_a_recorded_draft_stop(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, "draft")
    board.mergeable(pr)
    row = board.state("42")
    assert row["queue_hold_head"] == pr.head

    board.dispatcher._sync_queue_hold(board.snapshot(pr), row, pr.head, None)
    assert board.state("42")["queue_hold_head"] == pr.head


@pytest.mark.parametrize("how", ["comment", "review", "draft"])
def test_a_stop_after_the_fresh_read_is_seen_before_the_merge(tmp_path: Path, how: str) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()

    def stop_once() -> None:
        board.after_fresh_read = None
        board.stop(pr, how)

    pr.mergeable, pr.mergeable_state = True, "clean"
    board.after_fresh_read = stop_once
    board.poll()
    assert not pr.merged
    assert board.state("42")["queue_hold_head"] == pr.head


def test_a_go_in_the_queue_asks_for_a_new_build_and_approve(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, "comment")
    board.mergeable(pr)
    board.go(pr, "go-again", author=OWNER)
    board.poll()
    assert (pr.merged, board.state("42")["workflow_state"]) == (False, "building")

    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, pr.head)
    board.poll()
    board.finish("codex")
    board.approve(pr)
    board.poll()
    board.poll()
    assert pr.merged


def test_a_go_that_starts_nothing_does_not_lift_the_stop(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, "comment")
    board.post(pr, "go-bare", "<!-- orch:v1 kind=go from=grok-bot role=orchestrator -->\n", OWNER)
    board.mergeable(pr)
    assert not pr.merged


@pytest.mark.parametrize("drafted_by", [OWNER, WORKER, None])
def test_the_handoff_leaves_the_owners_draft_alone(tmp_path: Path, drafted_by: str | None) -> None:
    board = StopBoard(tmp_path)
    if drafted_by is not None:
        board.github.drafts.append(DraftEvent("80", drafted_by, True, 1.0))
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    board.poll()

    owners = drafted_by == OWNER
    assert board.actions.handoffs == ([] if owners else [sha(1)])


def test_a_retried_handoff_leaves_the_owners_draft_alone(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    tried: list[str] = []

    def fail(ticket, head: str) -> None:
        tried.append(head)
        raise RetryableShipError("busy")

    board.actions.handoff = fail  # type: ignore[method-assign]
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    assert tried == [sha(1)]
    board.stop(pr, "draft")
    board.poll()

    assert (tried, pr.merged) == ([sha(1)], False)
    assert board.state("42")["workflow_state"] == "merge-queue"
    assert board.wakes("awaiting-ok")[-1]["reasons"] == ["owner-stop"]


def test_a_stop_the_owner_answered_with_go_before_the_approve_does_not_hold(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    pr = board.open("42", sha(1))
    board.post(pr, "stop-0", "stop", OWNER)
    board.build_and_approve(pr)
    board.poll()
    assert pr.merged


def test_a_repo_with_no_hold_block_heeds_its_trusted_approver(tmp_path: Path) -> None:
    board = StopBoard(tmp_path, hold=None)
    pr = board.queued()
    board.stop(pr, "comment")
    board.mergeable(pr)
    assert not pr.merged
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    board.poll()
    assert pr.merged


@pytest.mark.parametrize(
    ("line", "stops"),
    [
        ("stop", True), ("/stop", True), ("STOP!", True), ("Stop - wrong copy", True),
        ("Do not merge", True), ("please don't merge this yet", True), ("Don’t merge until Monday", True),
        ("Stop the retry loop from spinning", False), ("Do not merge main into this branch", False),
        ("Does this stop the leak?", False), ("> stop", False), ("nonstop", False),
        ("stop this", True), ("stop please", True), ("Stop merging", True), ("please stop this PR", True),
        ("do not merge please", True), ("Stop this loop from spinning", False),
        ("Stop merging main into this branch", False),
        ("**Stop.** Wrong copy", True), ("Please stop.", True), ("Stopped the leak.", False),
    ],
)
def test_which_first_lines_are_a_stop(line: str, stops: bool) -> None:
    assert _is_stop(f"{line}\r\nMore.") is stops


def test_an_ok_in_the_same_second_as_the_stop_does_not_lift_it(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, "comment")
    board.now[0] -= 10
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    assert pr.comments[-1].created_at == pr.comments[-2].created_at
    board.mergeable(pr)
    assert not pr.merged
    board.post(pr, "ok-2", f"/ok {pr.head}", OWNER)
    board.poll()
    assert pr.merged


def test_a_slash_go_in_the_queue_starts_nothing_and_leaves_the_stop(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    board.dispatcher.approvals = Approvals(app_trust=True, logins=frozenset({OWNER}))
    board.dispatcher.holds.approvals = board.dispatcher.approvals
    pr = board.queued()
    board.stop(pr, "comment")
    board.post(pr, "slash-go", "/go", OWNER)
    board.mergeable(pr)
    assert board.outcome("slash-go") == "slash-go-no-target"
    assert (pr.merged, board.state("42")["workflow_state"]) == (False, "merge-queue")


@pytest.mark.parametrize("redrive", [False, True])
def test_a_failed_read_before_the_handoff_is_retried(tmp_path: Path, redrive: bool) -> None:
    board = StopBoard(tmp_path)
    reread, failures = board.reread_stops, [1]

    def flaky(ticket):
        if failures:
            failures.pop()
            raise GitHubAdapterError("GET reviews: HTTP 502")
        return reread(ticket)

    if redrive:
        def busy(ticket, head: str) -> None:
            del board.actions.handoff
            board.reread_stops = flaky  # type: ignore[method-assign]
            error = GitHubAdapterError("busy")
            error.write_confirmed = False
            raise error

        board.actions.handoff = busy  # type: ignore[method-assign]
    else:
        board.reread_stops = flaky  # type: ignore[method-assign]
    pr = board.open("42", sha(1))
    approve = board.build_and_approve(pr)
    if not redrive:
        assert board.outcome(approve) is None
    for _ in range(3):
        board.poll()
    assert failures == []
    assert (pr.merged, board.actions.handoffs) == (True, [sha(1)])


@pytest.mark.parametrize("how", ["comment", "review", "draft"])
def test_with_no_hold_block_only_the_author_lifts_a_stop(tmp_path: Path, how: str) -> None:
    board = StopBoard(tmp_path, hold=None)
    pr = board.queued()
    board.stop(pr, how, WORKER)
    board.github.drafts.append(DraftEvent("81", OWNER, False, board.now[0] + 1))
    board.github.reviews.append(PullReview("71", OWNER, "APPROVED", board.now[0] + 1))
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    board.mergeable(pr)
    assert not pr.merged
    (wake,) = board.wakes("awaiting-ok")
    assert wake["approver"] == WORKER
    assert wake["clears_with"].endswith(f"from {WORKER}")

    board.post(pr, "ok-2", f"/ok {pr.head}", WORKER)
    board.poll()
    assert pr.merged


@pytest.mark.parametrize("hold", [HoldConfig(approver=OWNER, paths=("deploy/**",)), None])
@pytest.mark.parametrize("clean", [True, False])
def test_an_answered_stop_stays_answered_after_a_clean_base_update(
    tmp_path: Path, hold: HoldConfig | None, clean: bool
) -> None:
    board = StopBoard(tmp_path, hold=hold)
    board.actions.patch_ids = {sha(1): "a" * 40, sha(2): "b" * 40}
    own = frozenset({"README.md"})
    board.dispatcher.holds.hold_carry = lambda repo, base, ok, head: MergeUpdate(
        approved_head=ok,
        steps=(MergeStep(head, (ok, sha(9)), other_parents_on_base=clean, hand_merged=frozenset()),),
        approved_own_files=own,
        current_own_files=own,
    )
    pr = board.queued()
    board.stop(pr, "comment")
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    pr.conflict()
    board.poll()
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))
    for _ in range(3):
        board.poll()
    assert pr.merged is clean


@pytest.mark.parametrize("state", ["dirty", "behind"])
def test_a_stopped_pr_is_held_and_gets_no_base_update(tmp_path: Path, state: str) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, "review")
    pr.mergeable, pr.mergeable_state = state != "dirty", state
    for _ in range(3):
        board.poll()
    assert board.jobs("update-from-main") == []
    (wake,) = board.wakes("awaiting-ok")
    assert wake["reasons"] == ["owner-stop"]
    assert board.state("42")["queue_hold_head"] == pr.head

    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    board.poll()
    assert len(board.jobs("update-from-main")) == 1


def test_a_stopped_pr_behind_a_held_one_gets_no_base_update(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    first = board.queued()
    second = board.open("43", sha(3))
    board.build_and_approve(second, mergeable=None)
    for pr in (first, second):
        board.post(pr, f"stop-{pr.number}", "stop", OWNER)
        pr.conflict()
    for _ in range(3):
        board.poll()
    assert board.jobs("update-from-main") == []
    assert [wake["pr_number"] for wake in board.wakes("awaiting-ok")] == ["42", "43"]
    assert board.state("43")["queue_hold_head"] == second.head

    second.comments = [item for item in second.comments if item.id != "stop-43"]
    board.poll()
    assert [job["ticket_id"] for job in board.jobs("update-from-main")] == ["43"]


def test_a_stopped_pr_that_waits_on_qa_is_held_until_the_stop_is_lifted(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    board.factory = replace(board.factory, qa=qa_config(gate="block"))
    board.actions.patch_ids = {sha(1): "a" * 40, sha(2): "b" * 40}
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.poll()
    board.finish("codex")
    board.post(pr, "qa-1", qa_report(sha(1), "PASS"), "grok-login")
    board.finish("qa")
    pr.conflict()
    board.approve(pr)
    board.poll()
    check = board.claim("codex")
    board.post(pr, "evidence-1", evidence_verdict(sha(1)), "codex-login")
    board.queue.finish(check.id, owner="codex", handoff_comment_id="evidence-1")
    board.poll()
    board.poll()
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.stop(pr, "comment")
    for _ in range(3):
        board.poll()
    assert (pr.merged, board.state("42")["workflow_state"]) == (False, "merge-queue")
    assert board.state("42")["queue_hold_head"] == sha(2)
    assert [wake["reasons"] for wake in board.wakes("awaiting-ok")] == [["owner-stop"]]

    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    board.poll()
    board.poll()
    assert not pr.merged, "the ok lifts the stop, not the QA gate"
    assert [job["head"] for job in board.jobs("qa") if job["state"] == "queued"] == [sha(2)]


TRACY = "tracy-login"


def after_board(tmp_path: Path, finish_line: str) -> StopBoard:
    board = StopBoard(tmp_path, hold=None)
    board.factory = replace(board.factory, ship="after:tracy-site", finish_line=finish_line)
    board.dispatcher.trusted_logins["github"][TRACY] = frozenset({"tracy-site"})
    hook = T8Hook(ReviewShipper(board.dispatcher, board))
    hook.initialize(board.dispatcher)
    board.dispatcher.hooks = (hook,)
    board.actions.branch_tip = lambda ticket, branch: (  # type: ignore[method-assign]
        board.actions.fast_forwards[-1][1] if board.actions.fast_forwards else sha(0)
    )
    return board


def after_ok(board: StopBoard, pr: PR, comment_id: str) -> None:
    body = f"<!-- orch:v1 kind=ok from=tracy-site role=approver head={pr.head} -->"
    board.post(pr, comment_id, body, TRACY)


@pytest.mark.parametrize("finish_line", ["merge", "ready-for-review"])
@pytest.mark.parametrize("how", ["comment", "review", "draft"])
def test_an_approvers_stop_after_the_ok_holds_an_external_ship(
    tmp_path: Path, finish_line: str, how: str
) -> None:
    board = after_board(tmp_path, finish_line)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    after_ok(board, pr, "ok-1")
    board.stop(pr, how, TRACY)
    for _ in range(3):
        board.poll()
    assert (board.outcome("ok-1"), board.actions.fast_forwards) == (None, [])
    (wake,) = board.wakes("awaiting-ok")
    assert (wake["reasons"], wake["stopped_by"]) == (["owner-stop"], TRACY)
    assert board.wakes("ship-failed") == []

    after_ok(board, pr, "ok-2")
    board.poll()
    assert [head for _branch, head in board.actions.fast_forwards] == [sha(1)]
    assert board.state("42")["workflow_state"] == "merged"


def test_the_external_approvers_stop_counts_when_approver_logins_omits_them(tmp_path: Path) -> None:
    board = after_board(tmp_path, "ready-for-review")
    board.dispatcher.approvals = Approvals(app_trust=True, logins=frozenset({OWNER}))
    board.dispatcher.holds.approvals = board.dispatcher.approvals
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    after_ok(board, pr, "ok-1")
    board.stop(pr, "comment", TRACY)
    board.poll()
    assert board.actions.fast_forwards == []


def test_a_stop_the_fresh_read_missed_holds_an_external_ship_and_a_failed_read_retries(tmp_path: Path) -> None:
    board = after_board(tmp_path, "ready-for-review")
    reread, failures = board.reread_stops, [1]

    def flaky(ticket):
        if failures:
            failures.pop()
            raise GitHubAdapterError("GET reviews: HTTP 502")
        return reread(ticket)

    board.reread_stops = flaky  # type: ignore[method-assign]
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    after_ok(board, pr, "ok-1")
    board.poll()
    assert (failures, board.actions.fast_forwards, board.wakes("ship-failed")) == ([], [], [])

    def stop_once() -> None:
        board.after_fresh_read = None
        board.stop(pr, "comment", TRACY)

    board.after_fresh_read = stop_once
    board.poll()
    assert (board.after_fresh_read, board.actions.fast_forwards) == (None, [])
    pr.comments = [item for item in pr.comments if item.id != "stop-1"]
    board.poll()
    assert board.outcome("ok-1") == "shipped"


@pytest.mark.parametrize("answered", [True, False])
def test_a_late_objection_holds_an_external_ship_until_a_newer_ok(tmp_path: Path, answered: bool) -> None:
    board = after_board(tmp_path, "ready-for-review")
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    objection = APPROVE.format(round="1/3", head=pr.head).replace("APPROVE", "REVISE")
    if not answered:
        after_ok(board, pr, "ok-1")
    board.post(pr, "late", objection, OWNER)
    if answered:
        after_ok(board, pr, "ok-1")
    board.poll()
    assert bool(board.actions.fast_forwards) is answered
    assert [wake["reasons"] for wake in board.wakes("awaiting-ok")] == ([] if answered else [["late-verdict"]])


def test_a_review_by_a_deleted_account_is_skipped() -> None:
    class DeletedGh(EventsGh):
        def __call__(self, argv, timeout):
            result = super().__call__(argv, timeout)
            if any("/reviews?per_page=100" in part for part in argv):
                ghost = {"id": 6, "user": None, "state": "COMMENTED", "submitted_at": "2026-11-12T20:00:00Z"}
                return GhResult(0, json.dumps([ghost, *json.loads(result.stdout)]), "")
            return result

    source = LivePollSource(config(), gh_runner=DeletedGh(FACTORY.format(tickets="github", ship="merge")))
    source.begin_cycle()
    fresh = source.fresh_ticket(TicketRef("acme/widgets", "12", "github"))
    assert fresh is not None
    assert [item.id for item in fresh.reviews] == ["5"]


class EventsGh(FakeGh):
    def __call__(self, argv, timeout):
        endpoint = next((part for part in argv if part.startswith("repos/")), "")
        if endpoint.endswith("/reviews?per_page=100"):
            review = {"id": 5, "user": {"login": OWNER}, "state": "CHANGES_REQUESTED",
                      "submitted_at": "2026-11-12T20:00:00Z", "html_url": "https://github.test/r/5"}
            return GhResult(0, json.dumps([review]), "")
        return super().__call__(argv, timeout)


def test_a_fresh_read_of_a_merging_pr_carries_reviews_and_draft_events() -> None:
    text = FACTORY.format(tickets="github", ship="merge")
    gh = EventsGh(text)
    actor = {"actor": {"login": OWNER}, "created_at": "2026-11-12T20:00:00Z"}
    gh.label_events = [
        {"id": 7, "event": "convert_to_draft", **actor},
        {"id": 8, "event": "renamed", **actor},
        {"id": 9, "event": "ready_for_review", **actor},
    ]
    source = LivePollSource(config(), gh_runner=gh)
    source.begin_cycle()
    fresh = source.fresh_ticket(TicketRef("acme/widgets", "12", "github"))
    assert fresh is not None
    assert [item.state for item in fresh.reviews] == ["CHANGES_REQUESTED"]
    assert [(item.id, item.actor, item.drafted) for item in fresh.draft_events] == [
        ("7", OWNER, True), ("9", OWNER, False),
    ]

    gh.label_events.append({"id": 10, "event": "convert_to_draft", **actor})
    gh.label_events.append({"id": 11, "event": "convert_to_draft", "actor": None, "created_at": actor["created_at"]})
    again = source.reread_stops(fresh)
    assert again.draft_events is not None
    assert [item.id for item in again.draft_events] == ["7", "9", "10"]
    assert again.comments == fresh.comments


def test_an_answered_stop_asks_for_no_new_ok_while_its_ok_waits_for_ci(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    board.factory = replace(board.factory, rule_engine="on")
    board.actions.patch_ids = {sha(1): "a" * 40, sha(2): "a" * 40}
    board.dispatcher.holds.moved_head = lambda repo, base, ok, head: MovedHead(
        (ok, sha(9)), True, True, frozenset({"README.md"}), ScanResult("clean", ())
    )
    pr = board.queued()
    board.stop(pr, "comment")
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    pr.push(sha(2), ci="pending")
    board.mergeable(pr)
    board.poll()
    assert (board.actions.merges, board.wakes("awaiting-ok")) == ([], [])
    pr.ci[sha(2)] = "success"
    board.poll()
    assert board.actions.merges == [(True, sha(2))]
    assert board.wakes("awaiting-ok") == []


def test_an_ok_that_cannot_be_read_leaves_the_stop_and_blocks_no_other_pr(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)

    def carry(*_args: object) -> None:
        raise RuntimeError("not our ref")

    board.dispatcher.holds.hold_carry = carry
    pr = board.queued()
    board.stop(pr, "comment")
    board.post(pr, "ok-1", f"/ok {'e' * 40}", OWNER)
    other = board.open("43", sha(3))
    other.changed_files = ("docs/x.md",)
    board.build_and_approve(other)
    board.mergeable(pr)
    board.poll()
    assert board.actions.merges == [(True, sha(3))]
    assert len(board.wakes("awaiting-ok")) == 1
