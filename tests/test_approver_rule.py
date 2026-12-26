"""Who may approve: approver_logins when it is set, else a trusted_logins key,
whatever the App switch says. approver_linear_users is the same list for
Linear authors. Every login here is fake."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from lib import cli
from lib.dispatcher import Dispatcher
from lib.factory_md import HoldConfig
from lib.hold import LabelEvent
from lib.orch_yml import Approvals
from tests.merge_queue_support import Board, sha
from tests.qa_support import HEAD_A
from tests.test_approver_credential import held_factory_md
from tests.test_dispatcher import (
    READY,
    TRUSTED_LOGINS,
    VERDICT,
    FakeGrokDelivery,
    FakeReviewActions,
    comment,
    fail_twice_through_t6,
    handled_outcome,
    seed_builder_job,
    seed_state,
    ticket,
    workflow_state,
)
from tests.test_hold_merge_queue import OK
from tests.test_qa_waive import _harness, _park_qa
from tests.test_rounds_and_caps import HEADS, Flow
from tests.test_ship_hold import HEAD, approve, hold_factory, snapshot
from tests.test_ship_hold import ready as seed_ready

APPROVER = "maxharris1"
WORKER = "worker-login"
MAPPED = "mapped-login"
LINEAR_APPROVER = "linear:approver-id"
LINEAR_OTHER = "linear:other-id"
TRUSTED: Mapping[str, Mapping[str, set[str]]] = {
    "github": {
        **TRUSTED_LOGINS["github"],
        APPROVER: {"grok-bot"},
        WORKER: {"claude-bot", "codex-bot"},
        MAPPED: {"grok-bot", "claude-bot", "codex-bot"},
    },
    "linear": {LINEAR_APPROVER: {"grok-bot"}, LINEAR_OTHER: {"grok-bot"}},
}
LISTED = Approvals(logins=frozenset({APPROVER}), linear_users=frozenset({LINEAR_APPROVER}))
UNLISTED = Approvals()
BOTS = [WORKER, MAPPED]
OTHERS = [*BOTS, LINEAR_OTHER]
IDENTITIES = ["from=grok-bot role=orchestrator", "from=approver role=approver"]
GO_AS = "<!-- orch:v1 kind=go {identity} state=building -->\nAnother round.\n"
RETRY_AS = "<!-- orch:v1 kind=retry {identity} -->\nThe device is back.\n"
HAND_OFF_AS = "<!-- orch:v1 kind=answers {identity} state=handed-off -->\nI take it from here.\n"


def dispatcher_for(flow_queue, approvals: Approvals) -> Dispatcher:
    return Dispatcher(
        flow_queue.path,
        flow_queue,
        trusted_logins=TRUSTED,
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
        approvals=approvals,
    )


class RuleFlow(Flow):
    def __init__(self, tmp_path: Path, approvals: Approvals):
        super().__init__(tmp_path)
        self.dispatcher = dispatcher_for(self.queue, approvals)


# --- a review cap ---------------------------------------------------------------


@pytest.mark.parametrize("identity", IDENTITIES)
@pytest.mark.parametrize("author", OTHERS)
def test_a_capped_go_from_a_login_outside_the_list_keeps_the_cap(
    tmp_path: Path, author: str, identity: str
) -> None:
    flow = RuleFlow(tmp_path, LISTED)
    flow.to_cap()

    assert flow.post("go-2", GO_AS.format(identity=identity), author) in (
        "go-not-from-approver", "rejected-go-author")
    assert (flow.state()["workflow_state"], flow.state()["cap_extra"]) == ("capped", 0)


@pytest.mark.parametrize("identity", IDENTITIES)
def test_a_capped_go_from_the_listed_approver_lifts_the_cap(tmp_path: Path, identity: str) -> None:
    flow = RuleFlow(tmp_path, LISTED)
    flow.to_cap()

    assert flow.post("go-2", GO_AS.format(identity=identity), APPROVER) == "queued-fix"
    assert (flow.state()["workflow_state"], flow.state()["cap_extra"]) == ("fixing", 1)


@pytest.mark.parametrize(
    ("author", "outcome"),
    [(WORKER, "go-not-from-approver"), (MAPPED, "go-not-from-approver"),
     (LINEAR_APPROVER, "go-not-from-approver"), (APPROVER, "queued-fix")],
)
def test_a_slash_go_on_a_capped_ticket_needs_the_listed_approver(
    tmp_path: Path, author: str, outcome: str
) -> None:
    flow = RuleFlow(tmp_path, LISTED)
    flow.to_cap()
    assert flow.post("go-2", "/go\none more round", author) == outcome


@pytest.mark.parametrize("identity", IDENTITIES)
def test_with_no_list_a_mapped_login_still_lifts_the_cap(tmp_path: Path, identity: str) -> None:
    flow = RuleFlow(tmp_path, UNLISTED)
    flow.to_cap()
    assert flow.post("go-2", GO_AS.format(identity=identity), MAPPED) == "queued-fix"


# --- a hold ---------------------------------------------------------------------


@pytest.mark.parametrize("body", [OK.format(head=HEAD), f"/ok {HEAD}\n"], ids=["kind-ok", "slash-ok"])
@pytest.mark.parametrize("held", [{"labels": ("factory:hold",)}, {"files": ("src/view/Board.tsx",)}],
                         ids=["label", "path"])
@pytest.mark.parametrize("author", [*BOTS, APPROVER])
def test_only_a_listed_login_clears_a_hold_that_names_it(
    tmp_path: Path, author: str, held: dict, body: str
) -> None:
    flow = RuleFlow(tmp_path, LISTED)
    seed_ready(flow.dispatcher, flow.queue)
    factory = hold_factory(approver=author)

    flow.dispatcher.process(snapshot(approve(), factory=factory, **held))
    flow.dispatcher.process(
        snapshot(approve(), comment("ok-1", body, author=author, created_at=20), factory=factory, **held)
    )

    assert workflow_state(flow.queue) == ("merged" if author == APPROVER else "awaiting-ok")
    if author != APPROVER and "kind=ok" in body:
        assert handled_outcome(flow.queue, "ok-1") == "rejected-hold-ok-author"


@pytest.mark.parametrize("author", [*BOTS, APPROVER])
def test_only_a_listed_login_clears_a_hold_by_removing_its_label(tmp_path: Path, author: str) -> None:
    flow = RuleFlow(tmp_path, LISTED)
    seed_ready(flow.dispatcher, flow.queue)
    factory = hold_factory(approver=author)
    removed = (LabelEvent("1", "unlabeled", "factory:hold", author, 15.0),)

    flow.dispatcher.process(snapshot(approve(), factory=factory, labels=("factory:hold",)))
    flow.dispatcher.process(snapshot(approve(), factory=factory, events=removed))

    assert workflow_state(flow.queue) == ("merged" if author == APPROVER else "awaiting-ok")


def test_with_no_list_a_trusted_hold_approver_still_clears_it(tmp_path: Path) -> None:
    flow = RuleFlow(tmp_path, UNLISTED)
    seed_ready(flow.dispatcher, flow.queue)
    flow.dispatcher.process(
        snapshot(approve(), comment("ok-1", OK.format(head=HEAD), author=WORKER, created_at=20),
                 factory=hold_factory(approver=WORKER), labels=("factory:hold",))
    )
    assert workflow_state(flow.queue) == "merged"


@pytest.mark.parametrize("author", [*BOTS, APPROVER])
def test_only_a_listed_login_clears_a_hold_in_the_merge_queue(tmp_path: Path, author: str) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig(approver=author),
                  trusted_logins=TRUSTED, approvals=LISTED)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    assert board.state("42")["workflow_state"] == "merge-queue"
    pr.labels = ("factory:hold",)
    pr.label_events = (LabelEvent("1", "labeled", "factory:hold", APPROVER, board.now[0]),)
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()

    board.post(pr, "ok-1", OK.format(head=pr.head), author)
    board.poll()

    assert board.actions.merges == ([(True, sha(1))] if author == APPROVER else [])


@pytest.mark.parametrize("enabled", [False, True])
def test_a_listed_hold_approver_needs_no_trusted_login(tmp_path: Path, enabled: bool) -> None:
    flow = RuleFlow(tmp_path, replace(LISTED, app_trust=enabled, logins=frozenset({"listed-only"})))
    seed_ready(flow.dispatcher, flow.queue)
    flow.dispatcher.process(
        snapshot(approve(), comment("ok-1", OK.format(head=HEAD), author="listed-only", created_at=20),
                 factory=hold_factory(approver="listed-only"), labels=("factory:hold",))
    )
    assert workflow_state(flow.queue) == "merged"


def held(tmp_path: Path, approvals: Approvals) -> RuleFlow:
    flow = RuleFlow(tmp_path, approvals)
    seed_ready(flow.dispatcher, flow.queue)
    flow.dispatcher.process(snapshot(approve(), factory=hold_factory(approver=APPROVER), labels=("factory:hold",)))
    assert workflow_state(flow.queue) == "awaiting-ok"
    return flow


def send_back(flow: RuleFlow, author: str, identity: str) -> str:
    go = comment("go-9", GO_AS.format(identity=identity), author=author, created_at=20)
    flow.dispatcher.process(
        snapshot(approve(), go, factory=hold_factory(approver=APPROVER), labels=("factory:hold",))
    )
    return handled_outcome(flow.queue, "go-9")


@pytest.mark.parametrize("identity", IDENTITIES)
@pytest.mark.parametrize("author", OTHERS)
def test_a_go_from_a_login_outside_the_list_leaves_a_held_pr_waiting(
    tmp_path: Path, author: str, identity: str
) -> None:
    flow = held(tmp_path, LISTED)

    outcome = send_back(flow, author, identity)

    assert (outcome in ("go-not-from-approver", "rejected-go-author"), workflow_state(flow.queue)) == (
        True, "awaiting-ok"), outcome


@pytest.mark.parametrize(
    ("approvals", "outcome", "state"),
    [(LISTED, "go-not-from-approver", "awaiting-ok"), (replace(LISTED, app_trust=True), "go-not-from-approver", "awaiting-ok"),
     (UNLISTED, "queued-plan", "planning")],
)
def test_a_planning_go_on_a_held_pr_follows_the_same_list(
    tmp_path: Path, approvals: Approvals, outcome: str, state: str
) -> None:
    flow = held(tmp_path, approvals)
    go = comment("go-9", GO_AS.format(identity=IDENTITIES[0]).replace("building", "planning"),
                 author=MAPPED, created_at=20)
    flow.dispatcher.process(
        snapshot(approve(), go, factory=hold_factory(approver=APPROVER), labels=("factory:hold",))
    )
    assert (handled_outcome(flow.queue, "go-9"), workflow_state(flow.queue)) == (outcome, state)


@pytest.mark.parametrize(
    ("approvals", "author"),
    [(LISTED, APPROVER), (LISTED, LINEAR_APPROVER), (UNLISTED, MAPPED), (UNLISTED, LINEAR_OTHER)],
)
def test_an_approver_go_sends_a_held_pr_back(tmp_path: Path, approvals: Approvals, author: str) -> None:
    flow = held(tmp_path, approvals)
    assert send_back(flow, author, IDENTITIES[0]) == "queued-hold-changes"
    assert workflow_state(flow.queue) == "building"


# --- retry ----------------------------------------------------------------------


def retry(tmp_path: Path, approvals: Approvals, author: str, identity: str) -> str:
    flow = RuleFlow(tmp_path, approvals)
    seed_state(flow.queue, state="fixing")
    fail_twice_through_t6(flow.dispatcher, flow.queue, action="fix", head=HEAD)
    flow.dispatcher.process(
        ticket(comment("retry-1", RETRY_AS.format(identity=identity), author=author, created_at=900), head=HEAD)
    )
    return handled_outcome(flow.queue, "retry-1")


@pytest.mark.parametrize("identity", IDENTITIES)
@pytest.mark.parametrize("author", OTHERS)
def test_a_retry_from_a_login_outside_the_list_is_refused(tmp_path: Path, author: str, identity: str) -> None:
    assert retry(tmp_path, LISTED, author, identity) == "rejected-retry-author"


@pytest.mark.parametrize(
    ("approvals", "author"),
    [(LISTED, APPROVER), (LISTED, LINEAR_APPROVER), (UNLISTED, MAPPED), (UNLISTED, LINEAR_OTHER)],
)
def test_an_approver_retry_queues_the_step_again(tmp_path: Path, approvals: Approvals, author: str) -> None:
    assert retry(tmp_path, approvals, author, IDENTITIES[0]) == "queued-retry-fix"


# --- handed-off answers and /qa waive -------------------------------------------


@pytest.mark.parametrize("identity", IDENTITIES)
@pytest.mark.parametrize(
    ("author", "state"),
    [(WORKER, "capped"), (MAPPED, "capped"), (LINEAR_OTHER, "capped"), (APPROVER, "handed-off")],
)
def test_only_the_listed_approver_hands_a_ticket_off(
    tmp_path: Path, author: str, state: str, identity: str
) -> None:
    flow = RuleFlow(tmp_path, LISTED)
    seed_builder_job(flow.queue)
    seed_state(flow.queue, state="capped")
    flow.dispatcher.process(
        ticket(comment("answers-1", HAND_OFF_AS.format(identity=identity), author=author, created_at=9))
    )
    assert workflow_state(flow.queue) == state


@pytest.mark.parametrize("author", [*OTHERS, LINEAR_APPROVER, APPROVER])
def test_only_the_listed_approver_waives_qa(tmp_path: Path, author: str) -> None:
    run = _park_qa(_harness(tmp_path))
    run.dispatcher = run.thread.dispatcher = dispatcher_for(run.queue, LISTED)
    run.post("w-1", f"/qa waive {HEAD_A}\nchecked by hand", author=author)
    run.poll()

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'w-1'") == [
        ("qa-waived" if author == APPROVER else "rejected-qa-waive-author",)
    ]


# --- ordinary work ---------------------------------------------------------------


@pytest.mark.parametrize("author", [MAPPED, LINEAR_OTHER])
def test_an_ordinary_go_needs_no_approver(tmp_path: Path, author: str) -> None:
    flow = RuleFlow(tmp_path, LISTED)
    assert flow.go("go-1", author=author) == "queued-build"


@pytest.mark.parametrize("author", BOTS)
def test_worker_handoffs_need_no_approver(tmp_path: Path, author: str) -> None:
    flow = RuleFlow(tmp_path, LISTED)
    assert flow.go("go-1") == "queued-build"
    flow.finish("claude")
    flow.head = HEADS[1]
    assert flow.post("ready-1", READY.format(head=HEADS[1]), author) == "queued-review"
    flow.finish("codex")
    verdict = VERDICT.format(round=1, head=HEADS[1], verdict="REVISE", risk="high")
    assert flow.post("revise-1", verdict, author) == "queued-review-fix"


# --- the two identity spaces ------------------------------------------------------


def test_a_linear_author_has_no_approver_handoff_whatever_the_lists_say(tmp_path: Path) -> None:
    for index, approvals in enumerate((LISTED, UNLISTED)):
        folder = tmp_path / str(index)
        folder.mkdir()
        flow = RuleFlow(folder, approvals)
        outcome = flow.post("go-1", GO_AS.format(identity=IDENTITIES[1]), LINEAR_APPROVER)
        assert outcome == "rejected-go-author"


def test_a_linear_author_and_a_github_login_never_match() -> None:
    policy = Approvals(logins=frozenset({"linear:x", "x"}), linear_users=frozenset({"linear:x", "y"}))
    assert policy.may_approve("x") and policy.may_approve_linear("linear:x")
    assert not policy.may_approve("linear:x")
    assert not policy.may_approve_linear("x")
    assert not policy.may_approve_linear("y")


def test_check_config_takes_a_listed_hold_approver_that_is_no_trusted_login(tmp_path: Path) -> None:
    orch = tmp_path / "orch.yml"
    text = (
        "poll_seconds: 30\nprojects:\n  - repo: owner/repo\n"
        "trusted_logins:\n  factory-login: [grok-bot]\n"
    )
    args = ["--orch", str(orch), "--factory", str(held_factory_md(tmp_path, APPROVER))]
    orch.write_text(text, encoding="utf-8")
    assert cli._check_config(args) == 1
    orch.write_text(text + f"approver_logins: [{APPROVER}]\n", encoding="utf-8")
    assert cli._check_config(args) == 0
