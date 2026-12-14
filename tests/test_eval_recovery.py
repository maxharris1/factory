import pytest

from lib import eval_recovery
from lib.eval_recovery import Tally

REPO = "acme/app"
A = "a" * 40
B = "b" * 40


def _attempt(id: str, ticket: str, job: str, head: str, status: str, cause: str, at: int) -> dict:
    return {"id": id, "kind": "attempt", "repo": REPO, "ticket": ticket, "job": job, "head": head,
            "status": status, "cause": cause, "at": at}


def _event(id: str, kind: str, ticket: str, cause: str, at: int, subject: str = "scope") -> dict:
    return {"id": id, "kind": kind, "repo": REPO, "ticket": ticket, "cause": cause, "subject": subject, "at": at}


SEQUENCE = [
    _attempt("e1", "1", "j1", A, "failed", "flaky-ci", 0),
    _attempt("e2", "1", "j2", A, "failed", "flaky-ci", 60),
    _attempt("e3", "1", "j3", A, "passed", "flaky-ci", 300),
    _attempt("e4", "2", "j4", A, "active", "assertion-failed", 0),
    _attempt("e5", "2", "j4", A, "failed", "assertion-failed", 100),
    _event("e6", "question", "2", "assertion-failed", 110),
    _event("e7", "bot-reply", "2", "assertion-failed", 120),
    _event("e8", "question", "2", "assertion-failed", 130),
    _event("e9", "human-decision", "2", "assertion-failed", 200),
    _attempt("e10", "2", "j5", B, "passed", "assertion-failed", 1000),
    _attempt("e11", "3", "j6", A, "failed", "missing-proof", 0),
    _event("e12", "sign-off", "3", "missing-proof", 50),
    _attempt("e13", "3", "j7", B, "cancelled", "missing-proof", 60),
    _attempt("e14", "3", "j8", B, "active", "missing-proof", 70),
]


def test_seeded_sequence_reports_recovery_work_by_cause():
    assert eval_recovery.build(SEQUENCE).causes == {
        "flaky-ci": Tally(unchanged_attempts=2, recovered=1, recovery_seconds=300),
        "assertion-failed": Tally(recovered=1, recovery_seconds=900, repeated_questions=1, bot_replies=1,
                                  human_decisions=1),
        "missing-proof": Tally(unrecovered=1, cancelled=1, active=1, sign_offs=1),
    }


def test_replayed_events_do_not_inflate_counts():
    once = eval_recovery.build(SEQUENCE)

    assert eval_recovery.build(SEQUENCE + SEQUENCE[::-1]) == once
    assert eval_recovery.build(list(reversed(SEQUENCE))) == once


def test_conflicting_replay_is_rejected():
    changed = {**SEQUENCE[0], "status": "passed"}

    with pytest.raises(eval_recovery.EvalRecoveryError, match="e1"):
        eval_recovery.build([SEQUENCE[0], changed])


def test_latest_state_of_a_job_decides_whether_it_is_active_cancelled_or_finished():
    events = [
        _attempt("x1", "9", "j1", A, "active", "runner-lost", 0),
        _attempt("x2", "9", "j1", A, "cancelled", "runner-lost", 10),
        _attempt("x3", "9", "j2", A, "active", "runner-lost", 20),
    ]

    assert eval_recovery.build(events).causes == {"runner-lost": Tally(cancelled=1, active=1)}


def test_bot_reply_and_protected_sign_off_are_not_human_decisions():
    events = [
        _event("r1", "bot-reply", "4", "scope", 0),
        _event("r2", "sign-off", "4", "scope", 1),
        _event("r3", "human-decision", "4", "scope", 2),
    ]

    assert eval_recovery.build(events).causes == {
        "scope": Tally(bot_replies=1, sign_offs=1, human_decisions=1)
    }


def test_unknown_kind_or_status_is_rejected():
    with pytest.raises(eval_recovery.EvalRecoveryError, match="kind"):
        eval_recovery.build([_event("u1", "nudge", "1", "c", 0)])
    with pytest.raises(eval_recovery.EvalRecoveryError, match="status"):
        eval_recovery.build([_attempt("u2", "1", "j", A, "lost", "c", 0)])


def test_render_lists_each_cause_and_the_total():
    text = eval_recovery.render(eval_recovery.build(SEQUENCE))

    assert text.splitlines() == [
        "cause | unchanged | recovered | unrecovered | recovery | cancelled | active | repeated questions"
        " | bot replies | human decisions | sign-offs",
        "assertion-failed | 0 | 1 | 0 | 900s | 0 | 0 | 1 | 1 | 1 | 0",
        "flaky-ci | 2 | 1 | 0 | 300s | 0 | 0 | 0 | 0 | 0 | 0",
        "missing-proof | 0 | 0 | 1 | 0s | 1 | 1 | 0 | 0 | 0 | 1",
        "total | 2 | 2 | 1 | 1200s | 1 | 1 | 1 | 1 | 1 | 1",
    ]


def test_independent_failures_on_one_ticket_each_recover_under_their_own_cause():
    events = [
        _attempt("f1", "5", "j1", A, "failed", "assertion-failed", 0),
        _attempt("f2", "5", "j2", A, "failed", "runner-lost", 10),
        _attempt("f3", "5", "j3", A, "passed", "runner-lost", 30),
        _attempt("f4", "5", "j4", A, "passed", "assertion-failed", 90),
    ]

    causes = eval_recovery.build(events).causes

    assert causes["assertion-failed"].recovered == 1
    assert causes["assertion-failed"].recovery_seconds == 90
    assert causes["runner-lost"].recovered == 1
    assert causes["runner-lost"].recovery_seconds == 20


@pytest.mark.parametrize("ids", [(9, 10), ("9", "10"), ("e9", "e10")])
def test_same_second_events_keep_their_numeric_id_order(ids):
    active, cancelled = ids
    events = [
        _attempt(active, "6", "j", A, "active", "runner-lost", 5),
        _attempt(cancelled, "6", "j", A, "cancelled", "runner-lost", 5),
    ]
    expected = {"runner-lost": Tally(cancelled=1)}

    assert eval_recovery.build(events).causes == expected
    assert eval_recovery.build(events[::-1] + events).causes == expected
