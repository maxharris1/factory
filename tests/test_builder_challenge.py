from dataclasses import FrozenInstanceError, asdict, replace

import pytest

from lib.eval_builder_challenge import DatedArtifact, FrozenRules, HoldoutCandidate, pin_holdout
from lib.experiment_replay import WorkItem, _sha256
from lib.experiment_spec import AssignmentSubject

RULES = FrozenRules("reproduces the defect", "misses the defect or raises a false alarm", "declines on correct work")
BEFORE = "2026-12-12T00:29:59Z"
AFTER = "2026-12-15T00:30:01Z"


def candidate(ticket, *, at=AFTER, parent=None, initiative=None, **options):
    subject = AssignmentSubject("maxharris1/factory", str(ticket), initiative_id=initiative, parent_id=parent)
    work = WorkItem(f"maxharris1/factory#{ticket}", at, "Export one row per ticket", ("ac-1",))
    return HoldoutCandidate(subject, work, f"{ticket:040x}", at, **options)


APPROVED = candidate(1, at=BEFORE, parent="100")
REVISED = candidate(2, initiative="export")
HISTORY = {
    (APPROVED.work.id, APPROVED.first_revision): "approved",
    (REVISED.work.id, REVISED.first_revision): "revised",
}


def pin(*others, rules=RULES):
    return pin_holdout([*others, REVISED, APPROVED], rules, reveal_history=lambda _: HISTORY)


def test_holdout_pins_first_sibling_and_reserves_calibration_initiatives_before_selection():
    rows = [
        candidate(3, parent="100"),
        candidate(4, initiative="export"),
        candidate(5, initiative="training", at=BEFORE),
        candidate(6, initiative="training", calibration=True),
        candidate(7, initiative="training", calibration=True),
    ]
    pinned = pin(*rows)
    assert pinned == pin(*reversed(rows))
    assert [c.initiative for c in pinned.evaluation] == ["parent:maxharris1/factory:100", "initiative:export"]
    assert [c.work_id for c in pinned.calibration] == [rows[3].work.id]
    assert {e.work_id: e.reason for e in pinned.excluded} == {
        rows[0].work.id: "repeated-sibling", rows[1].work.id: "repeated-sibling",
        rows[2].work.id: "calibration-overlap", rows[4].work.id: "repeated-sibling",
    }


def test_holdout_excludes_discovery_and_inclusive_masked_window_even_across_timezones():
    discovery = [candidate(n) for n in (5550, 5549, 5554, 5555, 5552, 5553)]
    masked = [
        candidate(10, at="2026-12-11T19:30:00-05:00"),
        candidate(11, at="2026-12-13T12:00:00Z"),
        candidate(12, at="2026-12-15T00:30:00Z"),
    ]
    pinned = pin(*discovery, *masked)
    assert {e.work_id: e.reason for e in pinned.excluded} == {
        **{c.work.id: "discovery" for c in discovery},
        **{c.work.id: "masked-window" for c in masked},
    }


def test_holdout_excludes_siblings_of_exposed_initiatives_even_outside_study_dates():
    pinned = pin(
        candidate(3, at=BEFORE, parent="5550"),
        candidate(4, initiative="masked"),
        candidate(5550),
        candidate(5, at="2026-12-13T12:00:00Z", initiative="masked"),
    )
    assert [e.reason for e in pinned.excluded].count("exposed-initiative") == 2
    assert pinned.evaluation == pin().evaluation


def test_holdout_excludes_followups_retries_later_rounds_and_late_requirements():
    row = candidate(3)
    excluded = [
        (replace(row, follow_up=True), "follow-up"),
        (replace(row, subject=replace(row.subject, attempt=2)), "non-first-revision"),
        (replace(row, subject=replace(row.subject, round_number=2)), "non-first-revision"),
        (replace(row, first_revision="main"), "invalid-revision"),
        (replace(row, recorded_at=BEFORE), "input-after-as-of"),
    ]
    for case, reason in excluded:
        assert [e.reason for e in pin(case).excluded] == [reason]


def test_holdout_rejects_conflicting_pins_for_the_same_work_before_reveal():
    for conflict in (
        replace(APPROVED, first_revision="f" * 40),
        replace(APPROVED, subject=replace(APPROVED.subject, parent_id="other"), calibration=True),
    ):
        with pytest.raises(ValueError, match="conflicting"):
            pin_holdout([APPROVED, REVISED, conflict], RULES, reveal_history=lambda _: pytest.fail("revealed"))


def test_holdout_rejects_mismatched_work_and_undated_artifacts():
    with pytest.raises(ValueError, match="work id mismatch"):
        pin(replace(APPROVED, work=REVISED.work))
    undated = DatedArtifact("2026-12-11T08:00:00", APPROVED.first_revision, "diff", "unknown availability")
    with pytest.raises(ValueError, match="timezone"):
        pin(replace(APPROVED, artifacts=(undated,)))


def test_holdout_visible_inputs_only_include_first_revision_artifacts_available_at_handoff():
    diff = DatedArtifact(BEFORE, APPROVED.first_revision, "diff", "initial change")
    hidden = (
        replace(diff, recorded_at=AFTER, text="later fix"),
        replace(diff, revision="f" * 40, text="other revision"),
        replace(diff, kind="review", text="historical verdict"),
        replace(diff, kind="fix", text="repair"),
    )
    initial = replace(APPROVED, artifacts=(diff,))
    pinned = pin_holdout([replace(initial, artifacts=(diff, *hidden)), REVISED], RULES, reveal_history=lambda _: HISTORY)
    first = pinned.evaluation[0]
    assert first.inputs.ticket == APPROVED.work.ticket
    assert first.inputs.criteria == ("ac-1",)
    assert first.artifacts == (diff,)
    assert pinned == pin_holdout([initial, REVISED], RULES, reveal_history=lambda _: HISTORY)
    assert pinned.holdout_sha256 != pin().holdout_sha256


@pytest.mark.parametrize("field", ["pass_rule", "fail_rule", "abstention_rule"])
def test_holdout_seals_every_rule_before_revealing_history(field):
    seen = []

    def reveal(pinned):
        assert pinned.rules_sha256 == _sha256(asdict(RULES))
        assert len(pinned.holdout_sha256) == 64
        with pytest.raises(FrozenInstanceError):
            setattr(pinned.rules, field, "revised after reveal")
        seen.append(pinned)
        return HISTORY

    pinned = pin_holdout([APPROVED, REVISED], RULES, reveal_history=reveal)
    assert seen == [pinned]
    changed = pin(rules=replace(RULES, **{field: "different decision"}))
    assert changed.rules_sha256 != pinned.rules_sha256
    assert changed.holdout_sha256 != pinned.holdout_sha256
    with pytest.raises(ValueError, match="rule"):
        pin(rules=replace(RULES, **{field: " "}))


@pytest.mark.parametrize("outcome", ["approved", "revised"])
def test_holdout_requires_both_outcomes_on_evaluation_first_revisions_alone(outcome):
    calibration = candidate(3, calibration=True)
    history = dict.fromkeys(HISTORY, outcome)
    history[calibration.work.id, calibration.first_revision] = "approved" if outcome == "revised" else "revised"
    with pytest.raises(ValueError, match="approved and revised"):
        pin_holdout([APPROVED, REVISED, calibration], RULES, reveal_history=lambda _: history)


def test_holdout_history_must_cover_exact_revisions_and_cannot_change_the_pin():
    swapped = dict(zip(HISTORY, ("revised", "approved")))
    assert pin_holdout([APPROVED, REVISED], RULES, reveal_history=lambda _: swapped) == pin()
    changed = replace(REVISED, first_revision="e" * 40)
    with pytest.raises(ValueError, match="approved and revised"):
        pin_holdout([APPROVED, changed], RULES, reveal_history=lambda _: HISTORY)
    swapped[changed.work.id, changed.first_revision] = "approved"
    new_pin = pin_holdout([APPROVED, changed], RULES, reveal_history=lambda _: swapped)
    assert new_pin.holdout_sha256 != pin().holdout_sha256
