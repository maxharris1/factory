import pytest

from lib import eval_ready_registration
from lib.eval_ready_registration import EvalReadyRegistrationError, Ready, Review

APP = "acme/app"
OTHER = "acme/other"
A = "a" * 40
B = "b" * 40
C = "c" * 40
INPUTS = {"base": "base-1", "proof": "proof-1", "scope": "scope-1", "obligation": "cross-family"}


def _event(id: str, kind: str, at: int, repo: str = APP, ticket: str = "12", head: str = A, **fields) -> dict:
    return {"id": id, "kind": kind, "repo": repo, "ticket": ticket, "head": head, "at": at, **fields}


def _review(job: str, queued: int | None, started: int | None, verdict_at: int | None, verdict: str = "APPROVE",
            inputs: dict | None = None, **where) -> list[dict]:
    events = []
    if queued is not None:
        events.append(_event(f"{job}-q", "review", queued, job=job, phase="queued", **where))
    if started is not None:
        events.append(_event(f"{job}-s", "review", started, job=job, phase="started", **where))
    if verdict_at is not None:
        events.append(_event(f"{job}-v", "review", verdict_at, job=job, phase="verdict", verdict=verdict,
                             inputs=INPUTS if inputs is None else inputs, **where))
    return events


# Rejected ready, late registration, approval, recovery build, then a second
# approval of the identical head hours later. acme/other reuses ticket 12 and
# job j1 for unrelated work.
PATTERN = [
    _event("r1", "ready", 0),
    _event("d1", "dispatch", 60, ready="r1", outcome="rejected-unregistered-ready"),
    _event("g1", "registration", 3600, ready="r1"),
    *_review("j1", 3700, 3800, 4400),
    _event("r2", "ready", 5000),
    _event("g2", "registration", 5060, ready="r2"),
    _event("d2", "dispatch", 5070, ready="r2", outcome="queued-review"),
    *_review("j2", 5100, 40000, 40600),
    _event("o1", "ready", 100, repo=OTHER, head=B),
    _event("o2", "dispatch", 160, repo=OTHER, head=B, ready="o1", outcome="ready-awaiting-registration"),
    *_review("j1", None, None, 900, repo=OTHER, head=B),
]


def test_timeline_groups_by_project_ticket_and_head_with_unknown_spans():
    assert eval_ready_registration.render(eval_ready_registration.build(PATTERN)) == (
        f"acme/app#12 {A}\n"
        "  ready r1: late-registration, wait to registration 60m\n"
        "  ready r2: registered, wait to registration 1m\n"
        "  review j1 APPROVE: queue 1.66667m, active 10m, first\n"
        "  review j2 APPROVE: queue 581.667m, active 10m, candidate-duplicate\n"
        f"acme/other#12 {B}\n"
        "  ready o1: pending, wait to registration unknown\n"
        "  review j1 APPROVE: queue unknown, active unknown, first\n"
        "projects 2 | tickets 2 | revisions 2 | readies 3 | reviews 3 | approvals 3\n"
        "candidate duplicates 1, candidate repeated minutes 591.667\n"
        "missing telemetry: review queue 1, active review 1\n"
    )


def test_pending_rejected_and_late_registration_are_different_outcomes():
    events = [
        _event("p", "ready", 0),
        _event("p-d", "dispatch", 10, ready="p", outcome="ready-awaiting-registration"),
        _event("x", "ready", 20),
        _event("x-d", "dispatch", 30, ready="x", outcome="rejected-unregistered-ready"),
        _event("l", "ready", 40),
        _event("l-d", "dispatch", 50, ready="l", outcome="rejected-unregistered-ready"),
        _event("l-g", "registration", 170, ready="l"),
        _event("ok", "ready", 200),
        _event("ok-g", "registration", 230, ready="ok"),
    ]

    [revision] = eval_ready_registration.build(events)

    assert revision.readies == (
        Ready("p", "pending", None),
        Ready("x", "rejected", None),
        Ready("l", "late-registration", 130),
        Ready("ok", "registered", 30),
    )


@pytest.mark.parametrize("name", ["base", "proof", "scope", "obligation"])
def test_a_changed_input_makes_the_second_approval_mandatory(name):
    events = [*_review("j1", 0, 10, 20), *_review("j2", 30, 40, 50, inputs={**INPUTS, name: "new"})]

    [revision] = eval_ready_registration.build(events)

    assert revision.reviews[1] == Review("j2", "APPROVE", 10, 10, "mandatory", (name,))
    assert eval_ready_registration.summary([revision])["candidate_duplicates"] == 0


def test_a_new_head_is_never_a_duplicate_and_a_missing_input_is_unclassified():
    events = [
        *_review("j1", 0, 10, 20),
        *_review("j2", 30, 40, 50, head=C),
        *_review("j3", 60, 70, 80, inputs={**INPUTS, "proof": None}),
        *_review("j4", 90, 100, 110, verdict="REVISE"),
    ]

    revisions = eval_ready_registration.build(events)

    assert [(r.head, [(v.job, v.classification) for v in r.reviews]) for r in revisions] == [
        (A, [("j1", "first"), ("j3", "unclassified"), ("j4", None)]),
        (C, [("j2", "first")]),
    ]
    assert eval_ready_registration.summary(revisions)["missing_telemetry"] == {"approval inputs": 1}


def test_only_the_previous_approval_counts_so_a_reverted_input_stays_mandatory():
    events = [
        *_review("j1", 0, 10, 20),
        *_review("j2", 30, 40, 50, inputs={**INPUTS, "base": "base-2"}),
        *_review("j3", 60, 70, 80),
    ]

    [revision] = eval_ready_registration.build(events)

    assert [(v.classification, v.changed) for v in revision.reviews] == [
        ("first", ()), ("mandatory", ("base",)), ("mandatory", ("base",)),
    ]


def test_replayed_events_and_shared_ticket_numbers_do_not_inflate_counts():
    once = eval_ready_registration.build(PATTERN)

    assert eval_ready_registration.build(PATTERN + PATTERN[::-1]) == once
    assert eval_ready_registration.summary(once)["denominators"] == {
        "projects": 2, "tickets": 2, "revisions": 2, "readies": 3, "reviews": 3, "approvals": 3,
    }


def test_calendar_gap_between_approvals_is_not_counted_as_savings():
    events = [*_review("j1", 0, 10, 20), *_review("j2", None, 86_400, 86_460)]

    totals = eval_ready_registration.summary(eval_ready_registration.build(events))

    assert totals["candidate_duplicates"] == 1
    assert totals["candidate_repeated_minutes"] == 0
    assert totals["missing_telemetry"] == {"review queue": 1, "candidate minutes": 1}


def test_conflicting_replay_and_abbreviated_head_are_rejected():
    with pytest.raises(EvalReadyRegistrationError, match="r1"):
        eval_ready_registration.build([PATTERN[0], {**PATTERN[0], "at": 5}])
    with pytest.raises(EvalReadyRegistrationError, match="full head"):
        eval_ready_registration.build([_event("r9", "ready", 0, head="abc1234")])
