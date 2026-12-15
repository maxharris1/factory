from dataclasses import replace
from pathlib import Path

import pytest

from lib import eval_proof_ownership as po
from lib.evidence.receipt import EvidenceReceipt

INTENT = "0123456789abcdef"
NOW = 1_800_000_000
RULINGS = "https://github.com/maxharris1/factory/pull/{}#issuecomment-{}"


def _receipt(head: str, requirement_id: str) -> EvidenceReceipt:
    return EvidenceReceipt(
        issue_key="maxharris1/factory#5530", intent_revision=INTENT, requirement_id=requirement_id,
        tested_head=head, claim="computed style matches", observation="getComputedStyle read",
        environment="headless chrome", kind="test-result", object_key=f"qa/{head[:12]}/style.json",
        sha256="a" * 64, expires_at=NOW + 3600,
    )


def _dispute(case_id, pr, head, requirement, value, *, found=(), ruling):
    measurement = po.Measurement(
        _receipt(head, requirement.id), requirement.selector, requirement.property, value, requirement.viewport,
    )
    return po.Dispute(case_id, pr, head, INTENT, requirement, NOW, measurement, frozenset(found), ruling)


COLUMN = po.StyleRequirement("req-00000000a003", ".qa-left", "width", "380px", (1440, 900))
HEADING = po.StyleRequirement("req-00000000b003", "h1.rr-now", "font-size", "22px", (1440, 900))
SIGNED_OUT = po.StyleRequirement("req-051a680b444c", ".tb-next", "display", "grid", (1440, 900), multi_step=True)

QA_RUN = _dispute(
    "5392-r1", 5392, "220eec0a35ac5ade473cceebb1e55d2ef32c1222", COLUMN, "380px",
    ruling=po.Ruling(RULINGS.format(5392, 7709520361), requirement_met=True),
)
QA_RUN_REPEAT = replace(QA_RUN, case_id="5392-r1-again")
ENLARGED_LABEL = _dispute(
    "5392-d65d5885", 5392, "d65d5885488aa30af63db59f368f3c9791e52d36", COLUMN, "380px",
    found={"f-4 enlarged label"},
    ruling=po.Ruling(RULINGS.format(5392, 7710545470), requirement_met=True, defects=frozenset({"f-4 enlarged label"})),
)
RUN_HEADING = _dispute(
    "5394-r1", 5394, "ad5d58aab3fb5e8f0c8a330749aba3adf75bc81c", HEADING, "22px",
    ruling=po.Ruling(RULINGS.format(5394, 7709513739), requirement_met=True),
)
BAND = _dispute(
    "5408-r2", 5408, "551b72db554911c406f55d9a8665c72380473d13", SIGNED_OUT, "grid",
    found={"f-2", "f-3", "f-4"},
    ruling=po.Ruling(RULINGS.format(5408, 7712992473), requirement_met=True, defects=frozenset({"f-2", "f-3", "f-4"})),
)
ANCHORS = (QA_RUN, QA_RUN_REPEAT, ENLARGED_LABEL, RUN_HEADING, BAND)


def test_anchored_disputes_score_both_policies_against_independent_rulings():
    report = po.score(ANCHORS)

    assert (report.rounds, report.units, report.unknown) == (5, 4, ())
    current, measured = report.policies["current"], report.policies["measured"]
    assert (str(current.false_blocks), str(current.false_approvals), str(current.abstentions)) == ("2/2", "0/2", "0/4")
    assert (str(measured.false_blocks), str(measured.false_approvals), str(measured.abstentions)) == ("0/2", "0/2", "1/4")
    assert measured.abstained_for == {"multi-step": 1}
    assert report.deltas == {"unchanged-head-resolution": 2, "unchanged": 2}


def test_an_integration_defect_survives_an_accepted_measurement():
    decision = po.measured(ENLARGED_LABEL)

    assert po.rejections(ENLARGED_LABEL) == ()
    assert (decision.verdict, decision.basis) == ("block", ("f-4 enlarged label",))


def test_substitution_that_hides_a_defect_is_a_missed_false_approval():
    unnoticed = replace(ENLARGED_LABEL, found=frozenset())

    report = po.score([unnoticed])

    assert po.measured(unnoticed).verdict == "approve"
    assert str(report.policies["measured"].false_approvals) == "1/1"
    assert str(report.policies["current"].false_approvals) == "0/1"
    assert report.deltas == {"missed-defect": 1}


def test_a_mismatched_measurement_is_a_newly_caught_defect():
    shrunk = replace(
        RUN_HEADING, measurement=replace(RUN_HEADING.measurement, value="21px"),
        ruling=replace(RUN_HEADING.ruling, requirement_met=False),
    )

    report = po.score([shrunk])

    assert po.measured(shrunk).basis == ("measured-mismatch",)
    assert report.deltas == {"newly-caught": 1}
    assert str(report.policies["measured"].false_approvals) == "0/1"


def _receipt_of(dispute, **changes):
    return replace(dispute, measurement=replace(dispute.measurement, receipt=replace(dispute.measurement.receipt, **changes)))


@pytest.mark.parametrize(("dispute", "reason"), [
    (_receipt_of(RUN_HEADING, intent_revision="fedcba9876543210"), "stale-intent"),
    (replace(RUN_HEADING, measurement=replace(RUN_HEADING.measurement, viewport=(390, 844))), "wrong-viewport"),
    (_receipt_of(RUN_HEADING, tested_head="b" * 40), "wrong-head"),
    (_receipt_of(RUN_HEADING, requirement_id="req-00000000b004"), "different-requirement"),
    (replace(RUN_HEADING, measurement=replace(RUN_HEADING.measurement, property="font-weight")), "different-requirement"),
    (_receipt_of(RUN_HEADING, expires_at=NOW), "expired"),
    (replace(RUN_HEADING, measurement=replace(RUN_HEADING.measurement, receipt=None)), "missing-provenance"),
    (replace(RUN_HEADING, measurement=None), "missing-provenance"),
    (BAND, "multi-step"),
])
def test_a_measurement_cannot_substitute_outside_its_binding(dispute, reason):
    decision = po.measured(dispute)

    assert po.rejections(dispute) == (reason,)
    assert (decision.verdict, decision.rejected) == ("block", (reason,))


def test_unadjudicated_disputes_stay_unknown_and_out_of_denominators():
    report = po.score([replace(RUN_HEADING, ruling=None), QA_RUN])

    assert report.unknown == ("5394-r1",)
    assert str(report.policies["current"].false_blocks) == "1/1"
    assert str(report.policies["measured"].abstentions) == "0/2"
    assert report.deltas == {"unknown": 1, "unchanged-head-resolution": 1}


def test_duplicate_rounds_that_disagree_are_refused():
    with pytest.raises(ValueError, match="5392-r1-again"):
        po.score([QA_RUN, replace(QA_RUN_REPEAT, ruling=None)])


def test_the_report_renders_counts_and_denominators():
    text = po.render(po.score(ANCHORS))

    assert "5 rounds, 4 independent disputes, 0 unadjudicated" in text
    assert "current: false blocks 2/2, false approvals 0/2, abstentions 0/4" in text
    assert "measured: false blocks 0/2, false approvals 0/2, abstentions 1/4 (multi-step 1)" in text


def test_no_live_code_reads_the_counterfactual():
    root = Path(__file__).resolve().parents[1]
    live = [p for d in ("lib", "bin") for p in (root / d).rglob("*") if p.is_file() and p.suffix in ("", ".py")]
    readers = [p for p in live if "eval_proof_ownership" in p.read_text(encoding="utf-8", errors="ignore")]

    assert readers == []
