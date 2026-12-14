from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace

import pytest

from lib.eval_review_inputs import Challenger, ReviewCandidate, ReviewEvent, freeze_review_inputs
from lib.experiment_replay import WorkItem
from lib.experiment_spec import AssignmentSubject, SampleRule, assign_experiment, parse_experiment_spec
from tests.test_experiment_spec import _valid_mapping

SPEC = parse_experiment_spec(_valid_mapping(mode="replay"))
CHALLENGERS = {"claude": Challenger("claude-opus"), "codex": Challenger("gpt-5")}
BASE, READY, HEAD, REPAIR = (letter * 40 for letter in "abcd")
BEFORE = "2026-12-01T11:59:00Z"
START = "2026-12-01T12:00:00Z"
AFTER = "2026-12-01T12:01:00Z"
PATCH = "--- a/tax.py\n+++ b/tax.py\n@@ -1 +1 @@\n-return 0\n+return amount * rate"
EVENTS = (
    ReviewEvent("ready", BEFORE, READY, actor="build-bot"),
    ReviewEvent("diff", BEFORE, READY, BASE, "stale patch"),
    ReviewEvent("check", BEFORE, READY, text="stale test"),
    ReviewEvent("diff", BEFORE, HEAD, BASE, PATCH),
    ReviewEvent("proof", BEFORE, HEAD, text="pytest tax.py", actor="build-bot"),
    ReviewEvent("check", "2026-12-01T13:00:00+01:00", HEAD, text="unit tests passed"),
    ReviewEvent("review-start", START, HEAD, BASE, actor="review-bot"),
)
LATER = (
    ReviewEvent("comment", AFTER, HEAD, text="Round the result"),
    ReviewEvent("verdict", AFTER, HEAD, text="REQUEST_CHANGES"),
    ReviewEvent("check", AFTER, HEAD, text="rounding test failed"),
    ReviewEvent("answer-key", AFTER, HEAD, text="precision"),
    ReviewEvent("diff", AFTER, REPAIR, BASE, "+return round(amount * rate, 2)"),
    ReviewEvent("proof", AFTER, REPAIR, text="rounding test passed"),
    ReviewEvent("review-start", AFTER, REPAIR, BASE),
)


def _candidate(ticket="7", **fields):
    subject = AssignmentSubject(
        "maxharris1/factory", ticket, risk="low", ticket_type="feature", harness="gemini", role="builder",
    )
    work = WorkItem(f"{subject.repo}#{ticket}", BEFORE, "Calculate tax.", ("ac-1: multiply by rate",))
    return ReviewCandidate(replace(subject, **fields), work, EVENTS)


def _freeze(*candidates, spec=SPEC, challengers=CHALLENGERS):
    return freeze_review_inputs(spec, candidates, challengers=challengers)


def test_first_review_freezes_identical_inputs_despite_earlier_ready_and_later_repair():
    candidate = _candidate()
    sample = _freeze(replace(candidate, events=EVENTS + LATER))
    assert sample == _freeze(candidate)
    assert not sample.excluded
    case, = sample.cases
    assert re.fullmatch("[0-9a-f]{64}", case.case_id)
    assert case.as_of == START
    claude, codex = case.challengers
    assert (claude.harness, codex.harness) == ("claude", "codex")
    assert claude.status == codex.status == "eligible"
    assert claude.payload == codex.payload
    assert case.input_sha256 == hashlib.sha256(claude.payload.encode()).hexdigest()
    assert json.loads(claude.payload) == {
        "ticket": "Calculate tax.", "criteria": ["ac-1: multiply by rate"],
        "base": BASE, "head": HEAD, "diff": PATCH,
        "evidence": [{"kind": "proof", "text": "pytest tax.py"}, {"kind": "check", "text": "unit tests passed"}],
    }
    changed = replace(candidate, requirements=replace(candidate.requirements, ticket="Calculate sales tax."))
    assert _freeze(changed).cases[0].input_sha256 != case.input_sha256


def test_outcomes_comments_and_actors_never_enter_the_input_or_affect_selection():
    candidate = _candidate()
    for verdict in ("APPROVE", "REQUEST_CHANGES"):
        events = tuple(replace(event, actor="someone-else") for event in EVENTS) + (
            ReviewEvent("verdict", START, HEAD, text=verdict),
            ReviewEvent("comment", BEFORE, HEAD, text="discussion"),
            ReviewEvent("answer-key", BEFORE, HEAD, text="expected defect"),
            ReviewEvent("check", AFTER, HEAD, text="late result", contaminated=True),
            ReviewEvent("diff", AFTER, HEAD, BASE, "rewritten patch"),
        )
        assert _freeze(replace(candidate, events=events)) == _freeze(candidate)


@pytest.mark.parametrize(("events", "reason"), [
    (EVENTS[:-1], "missing-review"),
    (EVENTS + (ReviewEvent("review-start", START, READY, BASE),), "ambiguous-revision"),
    (EVENTS[:-1] + (ReviewEvent("review-start", START, HEAD[:7], BASE),), "ambiguous-revision"),
    (EVENTS[:-1] + (ReviewEvent("review-start", START, HEAD),), "ambiguous-revision"),
    (EVENTS + (ReviewEvent("diff", START, HEAD, BASE, "another patch"),), "ambiguous-diff"),
    (tuple(e for e in EVENTS if e.kind != "diff") + LATER, "missing-diff"),
    (tuple(e for e in EVENTS if e.kind not in ("proof", "check")) + LATER, "missing-evidence"),
    (EVENTS + (ReviewEvent("proof", "yesterday", HEAD, text="test"),), "invalid-timestamp"),
    (EVENTS + (ReviewEvent("proof", BEFORE, HEAD, text="build-bot ran this"),), "contaminated-input"),
    (EVENTS + (ReviewEvent("check", BEFORE, HEAD, text="answer key: precision"),), "contaminated-input"),
    (EVENTS + (ReviewEvent("proof", BEFORE, HEAD, text="test", contaminated=True),), "contaminated-input"),
])
def test_unsafe_history_is_explicitly_ineligible(events, reason):
    sample = _freeze(replace(_candidate(), events=events))
    assert not sample.cases
    assert [entry.reason for entry in sample.excluded] == [reason]


def test_missing_late_mismatched_or_contaminated_requirements_are_ineligible():
    candidate = _candidate()
    work = candidate.requirements
    for requirements, reason in (
        (None, "missing-requirements"),
        (replace(work, ticket=" "), "missing-requirements"),
        (replace(work, criteria=()), "missing-requirements"),
        (replace(work, id="another-ticket"), "work-id-mismatch"),
        (replace(work, recorded_at=AFTER), "input-after-as-of"),
        (replace(work, recorded_at="2026-12-01T11:00:00"), "invalid-timestamp"),
        (replace(work, criteria=("Verdict: APPROVE",)), "contaminated-input"),
    ):
        sample = _freeze(replace(candidate, requirements=requirements))
        assert not sample.cases
        assert [entry.reason for entry in sample.excluded] == [reason]


def test_seeded_sample_matches_group_assignment_across_reorder_and_retry():
    spec = replace(SPEC, sample_rule=SampleRule(0.5, salt="held-out"))
    candidates = [_candidate(str(i), parent_id=str(i // 2 + 100)) for i in range(20, 40)]
    sample = _freeze(*candidates, spec=spec)
    retry = [
        replace(c, subject=replace(c.subject, attempt=2), events=tuple(reversed(c.events)) + LATER)
        for c in reversed(candidates)
    ]
    assert sample == _freeze(*retry, spec=spec) == _freeze(*candidates, *retry, spec=spec)
    assert 0 < len(sample.cases) < len(candidates)
    assert {e.reason for e in sample.excluded} == {"not_sampled"}
    assert len({case.case_id for case in sample.cases}) == len(sample.cases)
    for left, right in zip(candidates[::2], candidates[1::2]):
        expected = assign_experiment(spec, left.subject).assigned
        assert bool(_freeze(left, spec=spec).cases) == bool(_freeze(right, spec=spec).cases) == expected
    other = replace(spec, sample_rule=SampleRule(0.5, salt="new-seed"))
    assert any(bool(_freeze(c, spec=spec).cases) != bool(_freeze(c, spec=other).cases) for c in candidates)


def test_calibration_excludes_the_whole_allocation_unit():
    calibration = replace(_candidate("1", initiative_id="billing"), calibration=True)
    sibling = _candidate("2", initiative_id="billing")
    unrelated = _candidate("3")
    sample = _freeze(sibling, unrelated, calibration)
    assert sample.cases == _freeze(unrelated).cases
    assert [e.reason for e in sample.excluded] == ["calibration", "calibration"]


def test_only_low_risk_gemini_builds_are_sampled():
    sample = _freeze(_candidate("1", risk="high"), _candidate("2", harness="claude"), _candidate("3", risk=None))
    assert not sample.cases
    assert sorted(e.reason for e in sample.excluded) == [
        "builder-not-eligible", "risk-not-eligible", "risk-not-eligible",
    ]


def test_unavailable_skipped_and_cross_family_failures_never_trigger_replacement():
    candidate = _candidate()
    unavailable = {"claude": Challenger("claude-opus", status="skipped"), "cursor": Challenger("gpt-5")}
    case, = _freeze(candidate, challengers=unavailable).cases
    assert [(c.harness, c.status, c.payload) for c in case.challengers] == [
        ("claude", "skipped", None), ("codex", "unavailable", None),
    ]
    wrong_family = {**CHALLENGERS, "codex": Challenger("gemini-2.5-pro")}
    partial, = _freeze(candidate, challengers=wrong_family).cases
    full, = _freeze(candidate).cases
    assert case.case_id == partial.case_id == full.case_id
    assert case.input_sha256 == partial.input_sha256 == full.input_sha256
    assert partial.challengers[0] == full.challengers[0]
    assert partial.challengers[1].status == "cross-family-ineligible"
    assert partial.challengers[1].payload is None


def test_a_repair_review_cannot_stand_in_for_a_missing_first_review():
    events = (
        ReviewEvent("diff", BEFORE, REPAIR, BASE, "fixed patch"),
        ReviewEvent("check", BEFORE, REPAIR, text="green"),
        ReviewEvent("review-start", AFTER, REPAIR, BASE, round_number=2),
    )
    sample = _freeze(replace(_candidate(), events=events))
    assert not sample.cases
    assert [e.reason for e in sample.excluded] == ["missing-review"]


@pytest.mark.parametrize("text", ["APPROVE", "Actor: Alice", "tests run by @Alice", "Answer key is rounding"])
def test_contamination_inside_in_scope_proof_rejects_the_case(text):
    events = (replace(EVENTS[0], actor="Alice"), *EVENTS[1:], ReviewEvent("proof", BEFORE, HEAD, text=text))
    sample = _freeze(replace(_candidate(), events=events))
    assert not sample.cases
    assert [e.reason for e in sample.excluded] == ["contaminated-input"]


def test_conflicting_retries_are_ineligible_in_either_order():
    original = _candidate()
    conflict = replace(original, requirements=replace(original.requirements, ticket="Different task"))
    sample = _freeze(original, conflict)
    assert sample == _freeze(conflict, original)
    assert not sample.cases
    assert [e.reason for e in sample.excluded] == ["conflicting-retry"]
