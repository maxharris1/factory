"""#1522: an approved stacked child whose own change survived the retarget rebase
re-hands-off with no review."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.types import CIResult
from lib.orch_yml import Approvals
from lib.queue import JobRequest
from lib.update_check import RebaseScope, RetargetDelta
from tests.merge_queue_support import sha
from tests.qa_support import evidence_verdict, qa_config, qa_report, scenarios
from tests.test_dispatch_answers_handoff import HANDOFF
from tests.test_qa_heads import ISSUE, QA_BRIEF
from tests.test_dispatcher import READY, VERDICT, comment
from tests.test_lifecycle import outcome
from tests.test_retarget_review import FROM_HEAD, NEW_BASE, NEW_HEAD, Delta, reviews
from tests.test_stack_retarget_transition import land, ready_on, rebases, wired
from tests.test_ticket_base_branch import STACK_REPO, polled_child

UNCHANGED = RetargetDelta("same", "same", frozenset({"lib/a.py"}), frozenset({"lib/b.py"}))
EDITED = RetargetDelta("before", "after", frozenset({"lib/a.py"}), frozenset({"lib/b.py"}))
OVERLAP = RetargetDelta("same", "same", frozenset({"lib/a.py"}), frozenset({"lib/a.py"}))
APPROVAL = {"approved_head": FROM_HEAD, "approved_at": 5.0, "approve_comment_id": "approve-1"}
APPROVE = comment(
    "approve-1",
    VERDICT.format(round="2/3", head=FROM_HEAD, verdict="APPROVE", risk="low"),
    author="maxharris1",
    created_at=10**11,
)
GREEN = CIResult("success")


class Carry:
    def __init__(self, tmp_path: Path, state: str, delta: RetargetDelta | Exception) -> None:
        self.tmp_path = tmp_path
        self.held = state == "review"
        self.queue, self.github, self.dispatcher = wired(tmp_path, state=state)
        with self.queue.connect() as connection:
            if state != "review":
                connection.execute(
                    "UPDATE ticket_state SET approved_head = ?, approved_at = ?, "
                    "approve_comment_id = ?",
                    tuple(APPROVAL.values()),
                )
            connection.commit()
        self.queue.enqueue(
            JobRequest(
                repo=STACK_REPO, ticket_id="501", action="review", recipient="codex",
                source_comment_id="ready-1", timeout_seconds=600, head=FROM_HEAD,
                detail=json.dumps({"action": "review", "round": "2/3"}),
            ),
            dedupe_key="review-r2",
        )
        review = self.queue.claim("codex")
        self.queue.finish(review.id, owner="codex", handoff_comment_id="approve-1")
        self.dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
            last, sha(5), NEW_BASE
        )
        self.dispatcher.retarget_delta = Delta(delta)
        land(self.github)
        self.dispatcher.process(self._shipped(polled_child(tmp_path, self.github)))
        (rebase,) = rebases(self.queue)
        assert rebase["rebase"]["from_state"] == state
        fix = self.queue.claim("claude")
        self.queue.finish(fix.id, owner="claude", handoff_comment_id="ready-9")

    def _shipped(self, ticket):
        comments = (APPROVE, *ticket.comments) if self.held else ticket.comments
        return replace(
            ticket,
            comments=comments,
            factory=replace(ticket.factory, ship="handoff"),
        )

    def ready(self, ci: CIResult = GREEN) -> None:
        ticket = self._shipped(ready_on(self.tmp_path, self.github, NEW_HEAD))
        self.dispatcher.process(replace(ticket, ci={NEW_HEAD: ci}))

    def state(self) -> sqlite3.Row:
        with self.queue.connect() as connection:
            return connection.execute("SELECT * FROM ticket_state").fetchone()

    def carries(self) -> list[tuple[str, str]]:
        with self.queue.connect() as connection:
            return [
                tuple(row)
                for row in connection.execute("SELECT from_head, to_head FROM approval_carries")
            ]

    def source(self) -> str:
        with self.queue.connect() as connection:
            return connection.execute(
                "SELECT source FROM ticket_transitions ORDER BY rowid DESC LIMIT 1"
            ).fetchone()["source"]

    def ticket(self):
        return replace(ready_on(self.tmp_path, self.github, NEW_HEAD), ci={NEW_HEAD: GREEN})


@pytest.mark.parametrize("state", ["merge-queue", "handed-off"])
def test_an_unchanged_child_goes_back_to_its_approved_state_with_no_review(
    tmp_path: Path, state: str
) -> None:
    carry = Carry(tmp_path, state, UNCHANGED)

    carry.ready()
    carry.ready()

    assert outcome(carry.queue, "ready-9") == "retarget-carry"
    assert reviews(carry.queue) == []
    row = carry.state()
    assert row["workflow_state"] == state
    assert {column: row[column] for column in APPROVAL} == APPROVAL
    assert carry.carries() == [(FROM_HEAD, NEW_HEAD)]
    assert carry.source() == "retarget-carry"
    assert carry.dispatcher.review_actions.states[-1] == state
    assert carry.dispatcher._approval_carries(carry.ticket(), FROM_HEAD, NEW_HEAD)
    assert not carry.dispatcher._approval_covers(carry.ticket(), FROM_HEAD, NEW_HEAD)


def test_a_held_approve_hands_off_the_rebased_head_with_no_review(tmp_path: Path) -> None:
    carry = Carry(tmp_path, "review", UNCHANGED)
    assert outcome(carry.queue, "approve-1") is None, "the APPROVE waits for the carry"

    carry.ready()
    carry.ready()

    assert outcome(carry.queue, "ready-9") == "retarget-carry"
    assert outcome(carry.queue, "approve-1") == "handed-off"
    assert carry.dispatcher.review_actions.handoffs == [NEW_HEAD]
    assert reviews(carry.queue) == []
    assert carry.carries() == [(FROM_HEAD, NEW_HEAD)]


@pytest.mark.parametrize(
    "delta", [EDITED, OVERLAP, ValueError("gone")], ids=["edited", "overlap", "unreadable"]
)
def test_a_refused_carry_queues_one_scoped_review_and_settles_the_held_approve(
    tmp_path: Path, delta
) -> None:
    carry = Carry(tmp_path, "review", delta)

    carry.ready()
    carry.ready()

    assert outcome(carry.queue, "ready-9") == "queued-review"
    assert outcome(carry.queue, "approve-1") == "stale-approve"
    (review,) = reviews(carry.queue)
    assert json.loads(review.request.detail)["source"] == "rebase"
    assert carry.carries() == []
    assert carry.dispatcher.review_actions.handoffs == []
    assert len(carry.dispatcher.retarget_delta.calls) == 1


def test_pending_ci_on_a_carry_candidate_waits_with_no_review(tmp_path: Path) -> None:
    carry = Carry(tmp_path, "merge-queue", UNCHANGED)

    carry.ready(CIResult("pending"))
    carry.ready(CIResult("pending"))

    assert outcome(carry.queue, "ready-9") is None
    assert reviews(carry.queue) == []
    assert carry.state()["workflow_state"] == "fixing"
    assert carry.carries() == []

    carry.ready()

    assert outcome(carry.queue, "ready-9") == "retarget-carry"
    assert carry.state()["workflow_state"] == "merge-queue"
    assert reviews(carry.queue) == []


def test_red_ci_on_a_carry_candidate_takes_the_ci_fix_path(tmp_path: Path) -> None:
    carry = Carry(tmp_path, "merge-queue", UNCHANGED)

    carry.ready(CIResult("failure", log="pytest failed"))
    carry.ready(CIResult("failure", log="pytest failed"))

    assert outcome(carry.queue, "ready-9") == "queued-ci-fix"
    assert reviews(carry.queue) == []
    assert carry.carries() == []
    assert carry.state()["workflow_state"] == "fixing"
    assert carry.state()["approved_head"] is None


@pytest.mark.parametrize("state", ["merge-queue", "handed-off"])
def test_retarget_carry_enqueues_report_mode_qa_for_approved_states(
    tmp_path: Path, state: str
) -> None:
    if state == "merge-queue":
        carry = Carry(tmp_path, state, UNCHANGED)
        queue, github, dispatcher = carry.queue, carry.github, carry.dispatcher
        ticket = carry._shipped(ready_on(tmp_path, github, NEW_HEAD))
    else:
        queue, github, dispatcher = wired(tmp_path, state="review")
        dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
            last, sha(5), NEW_BASE
        )
        dispatcher.retarget_delta = Delta(UNCHANGED)
        queue.enqueue(
            JobRequest(
                repo=STACK_REPO,
                ticket_id="501",
                action="review",
                recipient="codex",
                source_comment_id="ready-1",
                timeout_seconds=600,
                head=FROM_HEAD,
                detail=json.dumps({"action": "review", "round": "2/3"}),
            ),
            dedupe_key="review-r2",
        )
        review = queue.claim("codex")
        queue.finish(review.id, owner="codex", handoff_comment_id="approve-1")
        initial = polled_child(tmp_path, github)
        dispatcher.process(
            replace(
                initial,
                stack=None,
                comments=(*initial.comments, APPROVE),
                factory=replace(initial.factory, ship="handoff", finish_line=None),
                ci={FROM_HEAD: GREEN},
            )
        )
        assert outcome(queue, "approve-1") == "handed-off"
        land(github)
        retarget_poll = polled_child(tmp_path, github)
        dispatcher.process(
            replace(
                retarget_poll,
                factory=replace(retarget_poll.factory, ship="handoff", finish_line=None),
                ci={FROM_HEAD: GREEN},
            )
        )
        (rebase,) = rebases(queue)
        assert rebase["rebase"]["from_state"] == "handed-off"
        fix = queue.claim("claude")
        queue.finish(fix.id, owner="claude", handoff_comment_id="ready-9")
        ticket = ready_on(tmp_path, github, NEW_HEAD)

    ready_comment = replace(ticket.comments[-1], body=ticket.comments[-1].body + "\n" + scenarios("qa-1"))
    ticket = replace(
        ticket,
        comments=(*ticket.comments[:-1], ready_comment),
        factory=replace(ticket.factory, ship="handoff", finish_line=None, qa=qa_config(gate="report")),
        ci={NEW_HEAD: GREEN},
        brief_comment=QA_BRIEF,
        issue_body=ISSUE,
    )

    dispatcher.process(ticket)

    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        qa_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM qa_runs WHERE head = ?", (NEW_HEAD,)
            )
        ]
        qa_jobs = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM jobs WHERE action = 'qa' AND head = ?", (NEW_HEAD,)
            )
        ]
        handoff_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT comment_id, approved_head, review_round FROM handoff_approvals"
            )
        ]
    assert qa_rows == [(NEW_HEAD, "queued")]
    assert qa_jobs == [(NEW_HEAD, "queued")]
    if state == "handed-off":
        assert handoff_rows == [("approve-1", NEW_HEAD, 2)]


def _manual_handoff_retarget_carry(
    tmp_path: Path, *, prior_ship_head: str | None = None
) -> tuple:
    queue, github, dispatcher = wired(tmp_path, state="review")
    approvals = Approvals(logins=frozenset({"maxharris1"}))
    dispatcher.approvals = approvals
    dispatcher.holds.approvals = approvals
    dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
        last, sha(5), NEW_BASE
    )
    dispatcher.retarget_delta = Delta(UNCHANGED)
    if prior_ship_head is not None:
        with queue.connect() as connection:
            connection.execute(
                "INSERT INTO ship_intents (repo, ticket_id, comment_id, head, policy, status) "
                "VALUES (?, '501', 'approve-old', ?, 'handoff', 'completed')",
                (STACK_REPO.lower(), prior_ship_head),
            )
            connection.commit()
    queue.enqueue(
        JobRequest(
            repo=STACK_REPO,
            ticket_id="501",
            action="review",
            recipient="codex",
            source_comment_id="ready-1",
            timeout_seconds=600,
            head=FROM_HEAD,
            detail=json.dumps({"action": "review", "round": "2/3"}),
        ),
        dedupe_key="review-r2",
    )
    review = queue.claim("codex")
    queue.finish(review.id, owner="codex", handoff_comment_id="blocked-1")
    blocked = comment(
        "blocked-1",
        VERDICT.format(round="2/3", head=FROM_HEAD, verdict="BLOCKED", risk="low"),
        author="maxharris1",
        created_at=10**11,
    )
    handoff = comment(
        "handoff-1",
        HANDOFF,
        author="maxharris1",
        created_at=10**11 + 10,
    )

    def snapshot(base_ticket, *extra_comments, ci_head: str = FROM_HEAD):
        return replace(
            base_ticket,
            comments=(*base_ticket.comments, *extra_comments),
            factory=replace(base_ticket.factory, ship="handoff", qa=qa_config(gate="report")),
            ci={ci_head: GREEN},
            brief_comment=QA_BRIEF,
            issue_body=ISSUE,
        )

    dispatcher.process(snapshot(polled_child(tmp_path, github), blocked))
    dispatcher.process(snapshot(polled_child(tmp_path, github), blocked, handoff))
    land(github)
    dispatcher.process(snapshot(polled_child(tmp_path, github), blocked, handoff))
    (rebase,) = rebases(queue)
    assert rebase["rebase"]["from_state"] == "handed-off"
    fix = queue.claim("claude")
    queue.finish(fix.id, owner="claude", handoff_comment_id="ready-9")

    ready_ticket = ready_on(tmp_path, github, NEW_HEAD)
    ready_comment = replace(
        ready_ticket.comments[-1],
        body=ready_ticket.comments[-1].body + "\n" + scenarios("qa-1"),
    )
    dispatcher.process(
        replace(
            ready_ticket,
            comments=(*ready_ticket.comments[:-1], blocked, handoff, ready_comment),
            factory=replace(ready_ticket.factory, ship="handoff", qa=qa_config(gate="report")),
            ci={NEW_HEAD: GREEN},
            brief_comment=QA_BRIEF,
            issue_body=ISSUE,
        )
    )
    return queue, dispatcher


def test_manual_handoff_retarget_carry_does_not_queue_report_qa(tmp_path: Path) -> None:
    queue, _ = _manual_handoff_retarget_carry(tmp_path)

    assert outcome(queue, "blocked-1") == "blocked-review"
    assert outcome(queue, "handoff-1") == "handed-off"
    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        state = connection.execute("SELECT workflow_state FROM ticket_state").fetchone()[0]
        qa_runs = connection.execute("SELECT COUNT(*) FROM qa_runs").fetchone()[0]
        qa_jobs = connection.execute("SELECT COUNT(*) FROM jobs WHERE action = 'qa'").fetchone()[0]
    assert state == "handed-off"
    assert qa_runs == 0
    assert qa_jobs == 0


def test_prior_non_covering_approve_before_blocked_manual_handoff_does_not_queue_report_qa(
    tmp_path: Path,
) -> None:
    queue, _ = _manual_handoff_retarget_carry(tmp_path, prior_ship_head=sha(1))

    assert outcome(queue, "blocked-1") == "blocked-review"
    assert outcome(queue, "handoff-1") == "handed-off"
    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        state = connection.execute("SELECT workflow_state FROM ticket_state").fetchone()[0]
        qa_runs = connection.execute("SELECT COUNT(*) FROM qa_runs").fetchone()[0]
        qa_jobs = connection.execute("SELECT COUNT(*) FROM jobs WHERE action = 'qa'").fetchone()[0]
    assert state == "handed-off"
    assert qa_runs == 0
    assert qa_jobs == 0


def test_retarget_carry_from_review_waits_for_t4_acceptance_before_queuing_qa(
    tmp_path: Path,
) -> None:
    carry = Carry(tmp_path, "review", UNCHANGED)
    ticket = ready_on(tmp_path, carry.github, NEW_HEAD)
    ready_comment = replace(ticket.comments[-1], body=ticket.comments[-1].body + "\n" + scenarios("qa-1"))
    ticket = replace(
        carry._shipped(ticket),
        comments=(APPROVE, *ticket.comments[:-1], ready_comment),
        factory=replace(ticket.factory, ship="handoff", qa=qa_config(gate="report")),
        ci={NEW_HEAD: GREEN},
        brief_comment=QA_BRIEF,
        issue_body=ISSUE,
    )

    carry.dispatcher.process(ticket)

    assert outcome(carry.queue, "ready-9") == "retarget-carry"
    assert outcome(carry.queue, "approve-1") is None
    with carry.queue.connect() as connection:
        assert connection.execute("SELECT head, state FROM qa_runs").fetchall() == []

    carry.dispatcher.process(ticket)

    assert outcome(carry.queue, "approve-1") == "handed-off"
    with carry.queue.connect() as connection:
        qa_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM qa_runs WHERE head = ?", (NEW_HEAD,)
            )
        ]
    assert qa_rows == [(NEW_HEAD, "queued")]


def test_noncovering_reconciled_handoff_with_missing_comment_queues_no_report_qa(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path, state="review")
    dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
        last, sha(5), NEW_BASE
    )
    dispatcher.retarget_delta = Delta(UNCHANGED)
    queue.enqueue(
        JobRequest(
            repo=STACK_REPO,
            ticket_id="501",
            action="review",
            recipient="codex",
            source_comment_id="ready-0",
            timeout_seconds=600,
            head=sha(1),
            detail=json.dumps({"action": "review", "round": "1/3"}),
        ),
        dedupe_key="review-r1",
    )
    first_review = queue.claim("codex")
    queue.finish(first_review.id, owner="codex", handoff_comment_id="approve-1")
    second_review = queue.enqueue(
        JobRequest(
            repo=STACK_REPO,
            ticket_id="501",
            action="review",
            recipient="codex",
            source_comment_id="ready-1",
            timeout_seconds=600,
            head=FROM_HEAD,
            detail=json.dumps({"action": "review", "round": "2/3"}),
        ),
        dedupe_key="review-r2",
    )
    queue.cancel(second_review.id, "drifted")
    with queue.connect() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO handled_comments (repo, ticket_id, comment_id, outcome) "
            "VALUES (?, '501', 'ready-1', 'queued-review')",
            (STACK_REPO.lower(),),
        )
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'building' "
            "WHERE repo = ? AND ticket_id = '501'",
            (STACK_REPO.lower(),),
        )
        connection.commit()

    old_approve = comment(
        "approve-1",
        VERDICT.format(round="1/3", head=sha(1), verdict="APPROVE", risk="low"),
        author="maxharris1",
        created_at=10**11,
    )
    reconcile_ticket = replace(
        polled_child(tmp_path, github),
        comments=(*polled_child(tmp_path, github).comments, old_approve),
        factory=replace(
            polled_child(tmp_path, github).factory,
            ship="handoff",
            finish_line=None,
            qa=qa_config(gate="report"),
        ),
        draft=False,
        ci={FROM_HEAD: GREEN},
        brief_comment=QA_BRIEF,
        issue_body=ISSUE,
    )
    dispatcher.process(reconcile_ticket)

    assert outcome(queue, "approve-1") == "handed-off-reconciled"
    with queue.connect() as connection:
        assert [
            tuple(row) for row in connection.execute("SELECT head, status FROM ship_intents")
        ] == [(FROM_HEAD, "completed")]
        assert connection.execute("SELECT head, state FROM qa_runs").fetchall() == []

    land(github)
    retarget_poll = replace(
        polled_child(tmp_path, github),
        factory=replace(
            polled_child(tmp_path, github).factory,
            ship="handoff",
            finish_line=None,
            qa=qa_config(gate="report"),
        ),
        draft=False,
        ci={FROM_HEAD: GREEN},
        brief_comment=QA_BRIEF,
        issue_body=ISSUE,
    )
    dispatcher.process(retarget_poll)
    (rebase,) = rebases(queue)
    assert rebase["rebase"]["from_state"] == "handed-off"
    fix = queue.claim("claude")
    queue.finish(fix.id, owner="claude", handoff_comment_id="ready-9")

    ready_ticket = ready_on(tmp_path, github, NEW_HEAD)
    ready_comment = replace(
        ready_ticket.comments[-1],
        body=ready_ticket.comments[-1].body + "\n" + scenarios("qa-1"),
    )
    dispatcher.process(
        replace(
            ready_ticket,
            comments=(*ready_ticket.comments[:-1], ready_comment),
            factory=replace(
                ready_ticket.factory,
                ship="handoff",
                finish_line=None,
                qa=qa_config(gate="report"),
            ),
            draft=False,
            ci={NEW_HEAD: GREEN},
            brief_comment=QA_BRIEF,
            issue_body=ISSUE,
        )
    )

    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        assert connection.execute("SELECT workflow_state FROM ticket_state").fetchone()[0] == "handed-off"
        assert connection.execute("SELECT head, state FROM qa_runs").fetchall() == []
        assert connection.execute("SELECT head, state FROM jobs WHERE action = 'qa'").fetchall() == []


def test_prior_approve_then_blocked_manual_handoff_with_missing_verdict_queues_no_report_qa(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path, state="review")
    approvals = Approvals(logins=frozenset({"maxharris1"}))
    dispatcher.approvals = approvals
    dispatcher.holds.approvals = approvals
    dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
        last, sha(5), NEW_BASE
    )
    dispatcher.retarget_delta = Delta(UNCHANGED)
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO ship_intents (repo, ticket_id, comment_id, head, policy, status) "
            "VALUES (?, '501', 'approve-old', ?, 'handoff', 'completed')",
            (STACK_REPO.lower(), FROM_HEAD),
        )
        connection.commit()
    queue.enqueue(
        JobRequest(
            repo=STACK_REPO,
            ticket_id="501",
            action="review",
            recipient="codex",
            source_comment_id="ready-1",
            timeout_seconds=600,
            head=FROM_HEAD,
            detail=json.dumps({"action": "review", "round": "2/3"}),
        ),
        dedupe_key="review-r2",
    )
    review = queue.claim("codex")
    queue.finish(review.id, owner="codex", handoff_comment_id="blocked-1")
    blocked = comment(
        "blocked-1",
        VERDICT.format(round="2/3", head=FROM_HEAD, verdict="BLOCKED", risk="low"),
        author="maxharris1",
        created_at=10**11,
    )
    handoff = comment(
        "handoff-1",
        HANDOFF,
        author="maxharris1",
        created_at=10**11 + 10,
    )

    def snapshot(base_ticket, *extra_comments, ci_head: str = FROM_HEAD):
        return replace(
            base_ticket,
            comments=(*base_ticket.comments, *extra_comments),
            factory=replace(
                base_ticket.factory,
                ship="handoff",
                finish_line=None,
                qa=qa_config(gate="report"),
            ),
            ci={ci_head: GREEN},
            brief_comment=QA_BRIEF,
            issue_body=ISSUE,
        )

    dispatcher.process(snapshot(polled_child(tmp_path, github), blocked))
    dispatcher.process(snapshot(polled_child(tmp_path, github), blocked, handoff))
    land(github)
    dispatcher.process(snapshot(polled_child(tmp_path, github), handoff))
    fix = queue.claim("claude")
    queue.finish(fix.id, owner="claude", handoff_comment_id="ready-9")

    ready_ticket = ready_on(tmp_path, github, NEW_HEAD)
    ready_comment = replace(
        ready_ticket.comments[-1],
        body=ready_ticket.comments[-1].body + "\n" + scenarios("qa-1"),
    )
    dispatcher.process(
        replace(
            ready_ticket,
            comments=(*ready_ticket.comments[:-1], handoff, ready_comment),
            factory=replace(
                ready_ticket.factory,
                ship="handoff",
                finish_line=None,
                qa=qa_config(gate="report"),
            ),
            ci={NEW_HEAD: GREEN},
            brief_comment=QA_BRIEF,
            issue_body=ISSUE,
        )
    )

    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        assert connection.execute("SELECT head, state FROM qa_runs").fetchall() == []
        assert connection.execute("SELECT head, state FROM jobs WHERE action = 'qa'").fetchall() == []


REBASE = "<!-- orch:v1 kind=rebase from=grok-bot role=orchestrator -->\nRebase onto the base.\n"


def _handed_off_approved(tmp_path: Path):
    queue, github, dispatcher = wired(tmp_path, state="review")
    dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
        last, sha(5), NEW_BASE
    )
    dispatcher.retarget_delta = Delta(UNCHANGED)
    queue.enqueue(
        JobRequest(
            repo=STACK_REPO,
            ticket_id="501",
            action="review",
            recipient="codex",
            source_comment_id="ready-1",
            timeout_seconds=600,
            head=FROM_HEAD,
            detail=json.dumps({"action": "review", "round": "2/3"}),
        ),
        dedupe_key="review-r2",
    )
    review = queue.claim("codex")
    queue.finish(review.id, owner="codex", handoff_comment_id="approve-1")
    initial = polled_child(tmp_path, github)
    dispatcher.process(
        replace(
            initial,
            stack=None,
            comments=(*initial.comments, APPROVE),
            factory=replace(initial.factory, ship="handoff", finish_line=None),
            ci={FROM_HEAD: GREEN},
        )
    )
    assert outcome(queue, "approve-1") == "handed-off"
    return queue, github, dispatcher


def _retarget_and_ready_with_report_qa(
    tmp_path: Path,
    queue,
    github,
    dispatcher,
    *,
    extra_comments: tuple = (),
    draft: bool | None = None,
    retarget_already_queued: bool = False,
) -> None:
    if not retarget_already_queued:
        land(github)
        retarget_poll = polled_child(tmp_path, github)
        dispatcher.process(
            replace(
                retarget_poll,
                comments=(*retarget_poll.comments, *extra_comments),
                factory=replace(
                    retarget_poll.factory,
                    ship="handoff",
                    finish_line=None,
                    qa=qa_config(gate="report"),
                ),
                draft=draft,
                ci={FROM_HEAD: GREEN},
                brief_comment=QA_BRIEF,
                issue_body=ISSUE,
            )
        )
    fix = queue.claim("claude")
    assert fix is not None
    queue.finish(fix.id, owner="claude", handoff_comment_id="ready-9")
    ready_ticket = ready_on(tmp_path, github, NEW_HEAD)
    ready_comment = replace(
        ready_ticket.comments[-1],
        body=ready_ticket.comments[-1].body + "\n" + scenarios("qa-1"),
    )
    dispatcher.process(
        replace(
            ready_ticket,
            comments=(*ready_ticket.comments[:-1], *extra_comments, ready_comment),
            factory=replace(
                ready_ticket.factory,
                ship="handoff",
                finish_line=None,
                qa=qa_config(gate="report"),
            ),
            draft=draft,
            ci={NEW_HEAD: GREEN},
            brief_comment=QA_BRIEF,
            issue_body=ISSUE,
        )
    )


def test_legacy_schema_upgrade_recovers_handed_off_ship_state_for_retarget_carry(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = _handed_off_approved(tmp_path)
    with queue.connect() as connection:
        connection.execute("DROP TABLE handoff_approvals")
        connection.commit()

    dispatcher.schema.initialize()
    _retarget_and_ready_with_report_qa(tmp_path, queue, github, dispatcher)

    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        qa_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM qa_runs WHERE head = ?", (NEW_HEAD,)
            )
        ]
        qa_jobs = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM jobs WHERE action = 'qa' AND head = ?", (NEW_HEAD,)
            )
        ]
        handoff_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT comment_id, approved_head, review_round FROM handoff_approvals"
            )
        ]
    assert qa_rows == [(NEW_HEAD, "queued")]
    assert qa_jobs == [(NEW_HEAD, "queued")]
    assert handoff_rows == [("approve-1", NEW_HEAD, 2)]


def test_legacy_schema_upgrade_recovers_inflight_retarget_rebase_from_handed_off(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = _handed_off_approved(tmp_path)
    land(github)
    retarget_poll = polled_child(tmp_path, github)
    dispatcher.process(
        replace(
            retarget_poll,
            factory=replace(retarget_poll.factory, ship="handoff", finish_line=None),
            ci={FROM_HEAD: GREEN},
        )
    )
    with queue.connect() as connection:
        connection.execute("DROP TABLE handoff_approvals")
        row = connection.execute(
            "SELECT id, detail FROM jobs WHERE action = 'fix' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        detail = json.loads(str(row["detail"]))
        for key in ("handoff_approved_head", "handoff_approve_comment_id", "handoff_review_round"):
            detail["rebase"].pop(key, None)
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps(detail, separators=(",", ":"), sort_keys=True), str(row["id"])),
        )
        connection.commit()

    dispatcher.schema.initialize()
    _retarget_and_ready_with_report_qa(
        tmp_path, queue, github, dispatcher, retarget_already_queued=True
    )

    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        qa_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM qa_runs WHERE head = ?", (NEW_HEAD,)
            )
        ]
        qa_jobs = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM jobs WHERE action = 'qa' AND head = ?", (NEW_HEAD,)
            )
        ]
        handoff_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT comment_id, approved_head, review_round FROM handoff_approvals"
            )
        ]
    assert qa_rows == [(NEW_HEAD, "queued")]
    assert qa_jobs == [(NEW_HEAD, "queued")]
    assert handoff_rows == [("approve-1", NEW_HEAD, 2)]


def test_legacy_schema_upgrade_recovers_covering_handoff_reconcile_for_retarget_carry(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path, state="review")
    dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
        last, sha(5), NEW_BASE
    )
    dispatcher.retarget_delta = Delta(UNCHANGED)
    queue.enqueue(
        JobRequest(
            repo=STACK_REPO,
            ticket_id="501",
            action="review",
            recipient="codex",
            source_comment_id="ready-1",
            timeout_seconds=600,
            head=FROM_HEAD,
            detail=json.dumps({"action": "review", "round": "2/3"}),
        ),
        dedupe_key="review-r2",
    )
    review = queue.claim("codex")
    queue.finish(review.id, owner="codex", handoff_comment_id="approve-1")
    with queue.connect() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO handled_comments (repo, ticket_id, comment_id, outcome) "
            "VALUES (?, '501', 'ready-1', 'queued-review')",
            (STACK_REPO.lower(),),
        )
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'building' "
            "WHERE repo = ? AND ticket_id = '501'",
            (STACK_REPO.lower(),),
        )
        connection.commit()
    reconcile_poll = polled_child(tmp_path, github)
    dispatcher.process(
        replace(
            reconcile_poll,
            comments=(*reconcile_poll.comments, APPROVE),
            factory=replace(reconcile_poll.factory, ship="handoff", finish_line=None),
            draft=False,
            ci={FROM_HEAD: GREEN},
        )
    )
    assert outcome(queue, "approve-1") == "handed-off-reconciled"
    with queue.connect() as connection:
        connection.execute("DROP TABLE handoff_approvals")
        connection.commit()

    dispatcher.schema.initialize()
    _retarget_and_ready_with_report_qa(tmp_path, queue, github, dispatcher, draft=False)

    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        qa_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM qa_runs WHERE head = ?", (NEW_HEAD,)
            )
        ]
        qa_jobs = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM jobs WHERE action = 'qa' AND head = ?", (NEW_HEAD,)
            )
        ]
        handoff_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT comment_id, approved_head, review_round FROM handoff_approvals"
            )
        ]
    assert qa_rows == [(NEW_HEAD, "queued")]
    assert qa_jobs == [(NEW_HEAD, "queued")]
    assert handoff_rows == [("approve-1", NEW_HEAD, 2)]


def test_legacy_schema_upgrade_rejects_noncovering_reconcile_and_manual_handoff(
    tmp_path: Path,
) -> None:
    noncovering_dir = tmp_path / "noncovering"
    queue, github, dispatcher = wired(noncovering_dir, state="review")
    dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
        last, sha(5), NEW_BASE
    )
    dispatcher.retarget_delta = Delta(UNCHANGED)
    queue.enqueue(
        JobRequest(
            repo=STACK_REPO,
            ticket_id="501",
            action="review",
            recipient="codex",
            source_comment_id="ready-0",
            timeout_seconds=600,
            head=sha(1),
            detail=json.dumps({"action": "review", "round": "1/3"}),
        ),
        dedupe_key="review-r1",
    )
    first_review = queue.claim("codex")
    queue.finish(first_review.id, owner="codex", handoff_comment_id="approve-1")
    second_review = queue.enqueue(
        JobRequest(
            repo=STACK_REPO,
            ticket_id="501",
            action="review",
            recipient="codex",
            source_comment_id="ready-1",
            timeout_seconds=600,
            head=FROM_HEAD,
            detail=json.dumps({"action": "review", "round": "2/3"}),
        ),
        dedupe_key="review-r2",
    )
    queue.cancel(second_review.id, "drifted")
    with queue.connect() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO handled_comments (repo, ticket_id, comment_id, outcome) "
            "VALUES (?, '501', 'ready-1', 'queued-review')",
            (STACK_REPO.lower(),),
        )
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'building' "
            "WHERE repo = ? AND ticket_id = '501'",
            (STACK_REPO.lower(),),
        )
        connection.commit()
    old_approve = comment(
        "approve-1",
        VERDICT.format(round="1/3", head=sha(1), verdict="APPROVE", risk="low"),
        author="maxharris1",
        created_at=10**11,
    )
    reconcile_poll = polled_child(noncovering_dir, github)
    dispatcher.process(
        replace(
            reconcile_poll,
            comments=(*reconcile_poll.comments, old_approve),
            factory=replace(reconcile_poll.factory, ship="handoff", finish_line=None),
            draft=False,
            ci={FROM_HEAD: GREEN},
        )
    )
    assert outcome(queue, "approve-1") == "handed-off-reconciled"
    with queue.connect() as connection:
        connection.execute("DROP TABLE handoff_approvals")
        connection.commit()

    dispatcher.schema.initialize()
    _retarget_and_ready_with_report_qa(noncovering_dir, queue, github, dispatcher, draft=False)

    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        assert connection.execute("SELECT * FROM handoff_approvals").fetchall() == []
        assert connection.execute("SELECT head, state FROM qa_runs").fetchall() == []
        assert connection.execute("SELECT head, state FROM jobs WHERE action = 'qa'").fetchall() == []

    manual_dir = tmp_path / "manual"
    m_queue, m_github, m_dispatcher = wired(manual_dir, state="review")
    approvals = Approvals(logins=frozenset({"maxharris1"}))
    m_dispatcher.approvals = approvals
    m_dispatcher.holds.approvals = approvals
    m_dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
        last, sha(5), NEW_BASE
    )
    m_dispatcher.retarget_delta = Delta(UNCHANGED)
    with m_queue.connect() as connection:
        connection.execute(
            "INSERT INTO ship_intents (repo, ticket_id, comment_id, head, policy, status) "
            "VALUES (?, '501', 'approve-old', ?, 'handoff', 'completed')",
            (STACK_REPO.lower(), FROM_HEAD),
        )
        connection.commit()
    m_queue.enqueue(
        JobRequest(
            repo=STACK_REPO,
            ticket_id="501",
            action="review",
            recipient="codex",
            source_comment_id="ready-1",
            timeout_seconds=600,
            head=FROM_HEAD,
            detail=json.dumps({"action": "review", "round": "2/3"}),
        ),
        dedupe_key="review-r2",
    )
    m_review = m_queue.claim("codex")
    m_queue.finish(m_review.id, owner="codex", handoff_comment_id="blocked-1")
    blocked = comment(
        "blocked-1",
        VERDICT.format(round="2/3", head=FROM_HEAD, verdict="BLOCKED", risk="low"),
        author="maxharris1",
        created_at=10**11,
    )
    handoff = comment(
        "handoff-1",
        HANDOFF,
        author="maxharris1",
        created_at=10**11 + 10,
    )
    m_poll = polled_child(manual_dir, m_github)
    m_dispatcher.process(
        replace(
            m_poll,
            comments=(*m_poll.comments, blocked),
            factory=replace(m_poll.factory, ship="handoff", finish_line=None),
            ci={FROM_HEAD: GREEN},
        )
    )
    m_dispatcher.process(
        replace(
            m_poll,
            comments=(*m_poll.comments, blocked, handoff),
            factory=replace(m_poll.factory, ship="handoff", finish_line=None),
            ci={FROM_HEAD: GREEN},
        )
    )
    assert outcome(m_queue, "handoff-1") == "handed-off"
    with m_queue.connect() as connection:
        connection.execute("DROP TABLE handoff_approvals")
        connection.commit()

    m_dispatcher.schema.initialize()
    _retarget_and_ready_with_report_qa(
        manual_dir, m_queue, m_github, m_dispatcher, extra_comments=(handoff,)
    )

    assert outcome(m_queue, "ready-9") == "retarget-carry"
    with m_queue.connect() as connection:
        assert connection.execute("SELECT * FROM handoff_approvals").fetchall() == []
        assert connection.execute("SELECT head, state FROM qa_runs").fetchall() == []
        assert connection.execute("SELECT head, state FROM jobs WHERE action = 'qa'").fetchall() == []


def test_manual_rebase_noop_from_handed_off_preserves_handoff_approval(tmp_path: Path) -> None:
    queue, github, dispatcher = _handed_off_approved(tmp_path)
    rebase_cmd = comment("rebase-1", REBASE, author="maxharris1", created_at=10**11 + 10)
    base_poll = polled_child(tmp_path, github)
    dispatcher.process(
        replace(
            base_poll,
            stack=None,
            comments=(*base_poll.comments, APPROVE, rebase_cmd),
            factory=replace(base_poll.factory, ship="handoff", finish_line=None),
            ci={FROM_HEAD: GREEN},
        )
    )
    assert outcome(queue, "rebase-1") == "queued-rebase"
    manual_fix = queue.claim("claude")
    assert manual_fix is not None
    queue.finish(manual_fix.id, owner="claude", handoff_comment_id="ready-noop")
    ready_noop = comment(
        "ready-noop",
        READY.format(head=FROM_HEAD),
        author="maxharris1",
        created_at=10**11 + 20,
    )
    dispatcher.process(
        replace(
            base_poll,
            stack=None,
            comments=(*base_poll.comments, APPROVE, rebase_cmd, ready_noop),
            factory=replace(base_poll.factory, ship="handoff", finish_line=None),
            ci={FROM_HEAD: GREEN},
        )
    )
    assert outcome(queue, "ready-noop") == "rebase-noop"
    with queue.connect() as connection:
        assert [
            tuple(row)
            for row in connection.execute(
                "SELECT comment_id, approved_head, review_round FROM handoff_approvals"
            )
        ] == [("approve-1", FROM_HEAD, 2)]

    _retarget_and_ready_with_report_qa(
        tmp_path, queue, github, dispatcher, extra_comments=(APPROVE, rebase_cmd, ready_noop)
    )

    assert outcome(queue, "ready-9") == "retarget-carry"
    with queue.connect() as connection:
        qa_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM qa_runs WHERE head = ?", (NEW_HEAD,)
            )
        ]
        qa_jobs = [
            tuple(row)
            for row in connection.execute(
                "SELECT head, state FROM jobs WHERE action = 'qa' AND head = ?", (NEW_HEAD,)
            )
        ]
        handoff_rows = [
            tuple(row)
            for row in connection.execute(
                "SELECT comment_id, approved_head, review_round FROM handoff_approvals"
            )
        ]
    assert qa_rows == [(NEW_HEAD, "queued")]
    assert qa_jobs == [(NEW_HEAD, "queued")]
    assert handoff_rows == [("approve-1", NEW_HEAD, 2)]


def test_an_evidence_check_at_the_carried_head_releases_the_held_approve(tmp_path: Path) -> None:
    carry = Carry(tmp_path, "review", UNCHANGED)
    ticket = ready_on(tmp_path, carry.github, NEW_HEAD)
    ready_comment = replace(ticket.comments[-1], body=ticket.comments[-1].body + "\n" + scenarios("qa-1"))
    base = replace(
        carry._shipped(ticket),
        comments=(APPROVE, *ticket.comments[:-1], ready_comment),
        factory=replace(ticket.factory, ship="handoff", qa=qa_config(gate="block")),
        ci={NEW_HEAD: GREEN},
        brief_comment=QA_BRIEF,
        issue_body=ISSUE,
    )
    for _ in range(3):
        carry.dispatcher.process(base)
    (qa_job,) = [job for job in carry.queue.outstanding() if job.request.action == "qa"]
    claimed = carry.queue.claim(qa_job.request.recipient)
    pass_report = comment("qa-pass", qa_report(NEW_HEAD, "PASS"), author="maxharris1", created_at=10**11 + 1)
    carry.queue.finish(claimed.id, owner=claimed.request.recipient, handoff_comment_id="qa-pass")
    base = replace(base, comments=(*base.comments, pass_report))
    for _ in range(2):
        carry.dispatcher.process(base)
    check = carry.queue.claim("codex")
    assert json.loads(check.request.detail)["source"] == "qa-evidence"
    assert check.request.head == NEW_HEAD
    evidence = comment("e1", evidence_verdict(NEW_HEAD, "2/3"), author="maxharris1", created_at=10**11 + 2)
    carry.queue.finish(check.id, owner="codex", handoff_comment_id="e1")
    base = replace(base, comments=(*base.comments, evidence))
    for _ in range(3):
        carry.dispatcher.process(base)

    assert outcome(carry.queue, "e1") == "evidence-check-approved"
    assert outcome(carry.queue, "approve-1") == "handed-off"
    assert carry.dispatcher.review_actions.handoffs == [NEW_HEAD]
