import hashlib
import json
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from datetime import datetime
from itertools import permutations

import pytest

from lib.eval_fix_outcomes import (
    HandoffRecord,
    VerifierInput,
    classify_fix_evidence,
    evaluate_fix_outcomes,
    link_review_returns,
    run_synthetic_example,
)
from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt
from lib.handoff import format_header
from lib.handoff_check import FixDelta, HandoffDelta, ReusedReceiptRef, delta_to_record, format_handoff_delta
from lib.intent_snapshot import freeze

A, B, C = (letter * 40 for letter in "abc")


def ready(at, head=B):
    header = format_header({"kind": "ready", "from": "build-bot", "role": "builder", "head": head})
    return HandoffRecord("Org/Repo", 1, str(at), at, header)


def review(at, verdict="APPROVE", head=B, round="2/3", **fields):
    header = {"kind": "verdict", "from": "review-bot", "role": "reviewer", "verdict": verdict, **fields}
    if head:
        header["head"] = head
    if round:
        header["round"] = round
    return HandoffRecord("org/repo", 1, str(at), at, format_header(header, visible=True))


REVISE = review(1, "REVISE", A, "1/3")


def test_join_matrix_next_matching_review_can_start_another_return():
    second = review(4, "REVISE", B[:8], repeat="f-1")
    records = [REVISE, ready(2), review(3, head=C), second, ready(5, C[:9]), review(6, head=C, round="3")]
    result = link_review_returns(records, cutoff=7)
    assert result.total_returns == result.eligible_returns == 2
    first, last = result.linked
    assert (first.revise, first.ready, first.review, first.reviewed_head) == (REVISE, ready(2), second, B)
    assert (last.revise, last.ready, last.review, last.reviewed_head) == (second, records[4], records[5], C)
    assert result.unmatched == result.superseded == result.ambiguous == result.right_censored == 0


@pytest.mark.parametrize(("records", "status"), [
    ([review(1, "REVISE", None), ready(2), review(3, round="3")], "unmatched"),
    ([REVISE, review(2), ready(3), review(4)], "unmatched"),
    ([REVISE, ready(2), review(3, head=C)], "unmatched"),
    ([REVISE, ready(2), review(3, "BLOCKED", None)], "unmatched"),
    ([review(1, "REVISE", A, "3"), ready(2), review(3)], "unmatched"),
    ([REVISE, review(2, head=A, round="1"), ready(3)], "superseded"),
    ([REVISE, ready(2), review(3, round="1")], "superseded"),
    ([REVISE, ready(2), ready(3, C), review(4, head=C)], "superseded"),
    ([REVISE, ready(2), review(3), review(4, "BLOCKED", round="2")], "ambiguous"),
    ([REVISE, replace(ready(2), created_at=1), review(3)], "ambiguous"),
    ([replace(REVISE, comment_id="later"), replace(ready(2), created_at=1)], "ambiguous"),
    ([REVISE, ready(2), replace(review(3), created_at=2)], "ambiguous"),
    ([REVISE, ready(2), review(3), replace(ready(4), created_at=3)], "ambiguous"),
    ([REVISE, ready(2, B[:7]), review(3), ready(4, B[:7] + "f" * 33)], "ambiguous"),
    ([REVISE], "right_censored"),
    ([REVISE, ready(2)], "right_censored"),
])
def test_join_matrix_exclusions(records, status):
    result = link_review_returns(records, cutoff=10)
    assert result.total_returns == 1
    assert result.linked == ()
    assert getattr(result, status) == 1
    assert result == link_review_returns(reversed(records * 2), cutoff=10)


def test_join_matrix_only_eligible_headers_on_the_same_project_and_pr():
    records = [
        REVISE, replace(ready(2), eligible=False), replace(ready(3), pr=2),
        replace(ready(4), project="org/other"), review(5, "REVISE", check="qa-evidence"),
        replace(ready(6), body="Quoted example\n" + ready(6).body),
        replace(ready(7), body=ready(7).body.replace("role=builder", "role=reviewer")),
        replace(ready(8), project=" ORG/REPO "), review(9, check="qa-evidence"),
        replace(review(10, "REVISE"), eligible=False), review(11, "REVISE", role="builder"),
        review(12, "BLOCKED", round=None),
    ]
    result = link_review_returns(records, cutoff=13)
    assert result.total_returns == result.eligible_returns == 1
    assert result.linked[0].ready.comment_id == "8"
    assert result.linked[0].ready.project == "org/repo"
    assert result.linked[0].review == records[-1]


def test_join_matrix_cutoff_hides_future_events_and_prefix_collisions():
    records = [REVISE, ready(2, B[:7]), review("1970-01-01T00:00:03Z"),
               ready(4, B[:7] + "a" * 33), review(5, "REVISE")]
    assert link_review_returns(records, cutoff=1).total_returns == 0
    assert link_review_returns(records, cutoff=2).right_censored == 1
    assert link_review_returns(records, cutoff="1970-01-01T00:00:03+00:00").right_censored == 1
    result = link_review_returns(records, cutoff=4)
    assert result.total_returns == result.eligible_returns == 1
    assert result.linked[0].reviewed_head == B


@pytest.mark.parametrize("invalid", [True, float("nan"), float("inf"), datetime(2026, 1, 1), "2026-01-01T00:00:00",
                                     "2026-01-01T00:00:00+02:00", "10", "bad"])
def test_join_matrix_rejects_invalid_utc_times(invalid):
    with pytest.raises(ValueError):
        link_review_returns([], cutoff=invalid)
    with pytest.raises(ValueError):
        link_review_returns([replace(REVISE, created_at=invalid)], cutoff=10)


def test_join_matrix_frozen_records_and_canonical_identity():
    with pytest.raises(FrozenInstanceError):
        REVISE.pr = 2
    records = [REVISE, ready(2), review(3)]
    other = [replace(record, project="other/repo") for record in records]
    result = link_review_returns(records + other, cutoff=4)
    assert [link.revise.project for link in result.linked] == ["org/repo", "other/repo"]
    for order in permutations(records):
        assert link_review_returns([*other, *order, *records], cutoff=4) == result
    for conflict in (ready(2, C), replace(ready(2), eligible=False), replace(ready(2), created_at=3)):
        with pytest.raises(ValueError, match="conflicting"):
            link_review_returns([*records, conflict], cutoff=4)


def test_join_matrix_counts_each_return_once_across_prs():
    histories = [
        [REVISE, ready(2), review(3)],
        [REVISE, ready(2), review(3, head=C)],
        [REVISE, ready(2), ready(3)],
        [REVISE, ready(2), review(3), review(4)],
        [REVISE, ready(2)],
        [REVISE],
    ]
    records = [replace(item, pr=pr) for pr, history in enumerate(histories, 1) for item in history]
    result = link_review_returns(reversed(records * 2), cutoff=5)
    assert result.total_returns == 6
    assert result.eligible_returns == result.unmatched == result.superseded == result.ambiguous == 1
    assert result.right_censored == 2


INTENT = freeze(CriteriaEvidence("12", None, "issue", None, "", (Criterion("ac-1", "Retry once"),), None))
ARTIFACT = b"test_retry passed"
RECEIPT = EvidenceReceipt(
    issue_key=INTENT.issue_key, intent_revision=INTENT.revision, requirement_id=INTENT.requirements[0].id,
    tested_head=B, claim="Retry once", observation="Passed", environment="local", kind="test-result",
    object_key="results/retry", sha256=hashlib.sha256(ARTIFACT).hexdigest(), expires_at=20,
)
PASS = FixDelta("f-1", "Limit retries", "pass", B, (RECEIPT.object_key,))
INLINE = HandoffDelta(fixes=(PASS,), receipts=(RECEIPT,))
REF = ReusedReceiptRef(RECEIPT.object_key, RECEIPT.sha256, RECEIPT.requirement_id)
REUSED = HandoffDelta(fixes=(PASS,), reused_receipts=(REF,))
VERIFIER = VerifierInput(snapshot=INTENT, fetch={RECEIPT.object_key: ARTIFACT}.get, now=10)
CODE = "- [blocking] f-1: Retry loop"
BRIEF = "- [blocking] f-2: Owner: brief. Clarify retry limit"


def proof_link(delta, blockers=CODE, **fields):
    revise = review(1, "REVISE", A, "1/3", **fields)
    build = ready(2, B[:8])
    section = delta if isinstance(delta, str) else format_handoff_delta(delta)
    records = [
        replace(revise, body=revise.body + "\n" + blockers),
        replace(build, body=build.body + "\n" + section),
        review(3),
    ]
    return link_review_returns(records, cutoff=4).linked[0]


def classify(delta, verifier=VERIFIER, blockers=CODE, **fields):
    link = proof_link(delta, blockers, **fields)
    return classify_fix_evidence(link, verifier_inputs={("org/repo", 1, "2"): verifier})


@pytest.mark.parametrize(("delta", "category", "posted", "referenced", "verified"), [
    ("", "absent", False, False, False),
    ("> ## Handoff delta\n> example", "absent", False, False, False),
    (f"````\n{format_handoff_delta(INLINE)}````", "absent", False, False, False),
    ("## Handoff delta\n```json\n{\n```", "unusable", False, False, False),
    (format_handoff_delta(INLINE) * 2, "unusable", False, False, False),
    (replace(INLINE, fixes=()), "unusable", False, False, False),
    (replace(INLINE, fixes=(replace(PASS, result="bogus"),)), "unusable", False, False, False),
    (replace(INLINE, fixes=(replace(PASS, result="fail"),)), "present_without_verified_pass", False, True, False),
    (replace(INLINE, fixes=(replace(PASS, receipts=()),)), "present_without_verified_pass", True, False, False),
    (replace(INLINE, receipts=()), "present_without_verified_pass", True, False, False),
    (INLINE, "verified_current_revision", True, True, True),
])
def test_proof_matrix_observations(delta, category, posted, referenced, verified):
    result = classify(delta)
    assert result.category == category
    assert (result.posted_pass, result.has_receipt_ref, result.verified_result) == (posted, referenced, verified)


def test_proof_matrix_null_references_leave_a_pass_unsupported():
    payload = delta_to_record(INLINE)
    payload["fixes"][0]["receipts"] = None
    result = classify(f"## Handoff delta\n```json\n{json.dumps(payload)}\n```")
    assert result.category == "present_without_verified_pass"
    assert result.posted_pass and not result.has_receipt_ref and not result.verified_result


def test_proof_matrix_one_verified_receipt_cannot_cover_another():
    second = replace(RECEIPT, object_key="results/backoff")
    fix = replace(PASS, receipts=(RECEIPT.object_key, second.object_key))
    result = classify(HandoffDelta(fixes=(fix,), receipts=(RECEIPT, second)))
    assert result.category == "present_without_verified_pass"
    assert result.has_receipt_ref and not result.verified_result


@pytest.mark.parametrize(("delta", "verifier"), [
    (INLINE, replace(VERIFIER, snapshot=None)),
    (INLINE, replace(VERIFIER, fetch=None)),
    (INLINE, replace(VERIFIER, now=None)),
    (REUSED, VERIFIER),
])
def test_proof_matrix_missing_inputs(delta, verifier):
    link = proof_link(delta)
    for inputs in (None, {("org/repo", 1, "3"): VERIFIER}, {("org/repo", 1, "2"): verifier}):
        result = classify_fix_evidence(link, verifier_inputs=inputs)
        assert result.category == "unknown"
        assert result.posted_pass and result.has_receipt_ref and not result.verified_result


def test_proof_matrix_reuse_requires_a_matching_lookup():
    assert classify(REUSED, replace(VERIFIER, known_receipts=(RECEIPT,))).category == "verified_current_revision"
    for lookup in ({}, (replace(RECEIPT, sha256="0" * 64),)):
        result = classify(REUSED, replace(VERIFIER, known_receipts=lookup))
        assert result.category == "present_without_verified_pass"
        assert result.has_receipt_ref and not result.verified_result


@pytest.mark.parametrize(("delta", "verifier"), [
    (INLINE, replace(VERIFIER, fetch={}.get)),
    (INLINE, replace(VERIFIER, fetch=lambda _: b"changed")),
    (INLINE, replace(VERIFIER, now=20)),
    (replace(INLINE, receipts=(replace(RECEIPT, intent_revision="e" * 16),)), VERIFIER),
    (replace(INLINE, receipts=(replace(RECEIPT, intent_revision="e" * 16),)), replace(VERIFIER, now=None)),
    (replace(REUSED, reused_receipts=(replace(REF, intent_revision="e" * 16),)), VERIFIER),
    (replace(INLINE, receipts=(replace(RECEIPT, requirement_id="req-" + "0" * 12),)), VERIFIER),
    (replace(INLINE, receipts=(replace(RECEIPT, tested_head=A),)), VerifierInput()),
    (replace(INLINE, fixes=(replace(PASS, evidence_revision=A),)), VERIFIER),
    (replace(REUSED, reused_receipts=(replace(REF, tested_head=A),)), VerifierInput()),
    (replace(INLINE, fixes=(replace(PASS, evidence_revision=B[:8] + "a" * 32),),
             receipts=(replace(RECEIPT, tested_head=B[:8] + "a" * 32),)), VERIFIER),
])
def test_proof_matrix_rejects_invalid_or_stale_proof(delta, verifier):
    result = classify(delta, verifier)
    assert result.category == "present_without_verified_pass"
    assert result.posted_pass and result.has_receipt_ref and not result.verified_result


@pytest.mark.parametrize("status", ["unmet", "unverified", "unsatisfiable"])
def test_proof_matrix_criteria_do_not_require_fix_entries(status):
    blockers = f"- ac-1: {status}. Owner: review. Retry still loops.\n{CODE}"
    assert classify(INLINE, blockers=blockers).category == "verified_current_revision"
    assert classify(INLINE, VerifierInput(), blockers).category == "unknown"
    partial = blockers + "\n- [blocking] f-2: Backoff"
    assert classify(INLINE, blockers=partial).category == "present_without_verified_pass"


def test_proof_matrix_criterion_alone_cannot_earn_fix_credit():
    delta = replace(INLINE, fixes=(replace(PASS, finding="ac-1"),))
    assert classify(delta, blockers="- ac-1: unmet").category == "present_without_verified_pass"


def test_proof_matrix_covers_all_code_findings():
    blockers = CODE + "\n- [blocking] f-2: Backoff"
    assert classify(INLINE, VerifierInput(), blockers).category == "present_without_verified_pass"
    partial = classify(INLINE, blockers=blockers)
    assert partial.verified_result and partial.category == "present_without_verified_pass"
    second = replace(PASS, finding="f-2")
    for result in ("fail", "blocked", "unverified"):
        delta = replace(INLINE, fixes=(PASS, replace(second, result=result)))
        assert classify(delta, blockers=blockers).category == "present_without_verified_pass"
    assert classify(replace(INLINE, fixes=(PASS, second)), blockers=blockers).category == "verified_current_revision"
    assert classify(INLINE, blockers="").category == "present_without_verified_pass"


def test_proof_matrix_separates_brief_only_and_mixed_reviews():
    brief_fix = replace(PASS, finding="f-2")
    brief_delta = replace(INLINE, fixes=(brief_fix,))
    brief = classify(brief_delta, blockers=BRIEF)
    assert brief.work_kind == "brief_only" and brief.category == "present_without_verified_pass"
    assert classify("", blockers="- ac-1: unsatisfiable", unsat="ac-1").work_kind == "brief_only"
    assert classify("", blockers=BRIEF + "\n- ac-1: unmet").work_kind == "code_fix"
    mixed = CODE + "\n" + BRIEF
    assert classify(brief_delta, blockers=mixed).category == "present_without_verified_pass"
    delta = replace(INLINE, fixes=(PASS, replace(brief_fix, result="blocked", receipts=())))
    result = classify(delta, blockers=mixed)
    assert result.work_kind == "code_fix" and result.category == "verified_current_revision"


def outcome_history(pr, delta, next_review, blockers=CODE):
    revise = replace(review(1, "REVISE", A, "1/3"), body=review(1, "REVISE", A, "1/3").body + "\n" + blockers)
    build = ready(2)
    section = delta if isinstance(delta, str) else format_handoff_delta(delta)
    records = [revise, replace(build, body=build.body + "\n" + section), next_review]
    return [replace(record, pr=pr) for record in records]


def bucket(counts, rounds, prs, approval=0, repeat=0, other=0, reused=0):
    assert (counts.rounds, counts.prs) == (rounds, prs)
    assert (counts.next_approval, counts.explicit_repeat, counts.other_return) == (approval, repeat, other)
    assert counts.reused_id == reused


def test_repeated_number_denominators_by_evidence_category():
    reused = review(3, "REVISE", round="2/3")
    records = [
        *outcome_history(1, INLINE, review(3)),
        *outcome_history(2, INLINE, replace(reused, body=reused.body + "\n" + CODE)),
        *outcome_history(3, "", review(3, "REVISE", repeat="f-1")),
        *outcome_history(4, "", review(3, "BLOCKED")),
        *outcome_history(5, replace(INLINE, receipts=()), review(3)),
    ]
    report = evaluate_fix_outcomes(reversed(records), cutoff=4, verifier_inputs={
        (project, pr, "2"): VERIFIER for project, pr in (("org/repo", 1), ("org/repo", 2))
    })
    assert report.links.eligible_returns == 5
    verified = report.code_fix["verified_current_revision"]
    bucket(verified, 2, 2, approval=1, other=1, reused=1)
    assert verified.as_dict()["next_approval"] == {"count": 1, "denominator": 2}
    assert verified.as_dict()["reused_id"] == {"count": 1, "denominator": 2}
    bucket(report.code_fix["absent"], 2, 2, repeat=1, other=1)
    bucket(report.code_fix["present_without_verified_pass"], 1, 1, approval=1)
    for category in ("unusable", "unknown"):
        bucket(report.code_fix[category], 0, 0)
        assert report.code_fix[category].as_dict()["other_return"] == {"count": 0, "denominator": 0}
    bucket(report.brief_only, 0, 0)


def test_repeated_number_reused_id_is_not_an_explicit_repeat():
    later = review(3, "REVISE", round="2/3")
    reused = outcome_history(1, "", replace(later, body=later.body + "\n" + CODE))
    first_line = outcome_history(2, "", replace(later, body=later.body + "\nrepeat=f-1\n" + CODE))
    header = outcome_history(3, "", review(3, "REVISE", round="2/3", repeat="f-1"))
    fresh = outcome_history(4, "", replace(later, body=later.body + "\n- [blocking] f-7: New defect"))
    report = evaluate_fix_outcomes([*reused, *first_line, *header, *fresh], cutoff=4)
    bucket(report.code_fix["absent"], 4, 4, repeat=2, other=2, reused=1)


def test_repeated_number_breaks_out_brief_only_work():
    records = [
        *outcome_history(1, "", review(3), blockers=BRIEF),
        *outcome_history(2, "", review(3, "REVISE", repeat="f-2"), blockers=BRIEF),
        *outcome_history(3, "", review(3), blockers=CODE + "\n" + BRIEF),
    ]
    report = evaluate_fix_outcomes(records, cutoff=4)
    bucket(report.brief_only, 2, 2, approval=1, repeat=1)
    bucket(report.code_fix["absent"], 1, 1, approval=1)


def test_repeated_number_counts_rounds_apart_from_prs():
    second = review(4, "REVISE", B, "2/3")
    history = [*outcome_history(1, "", second), ready(5, C), review(6, head=C, round="3/3")]
    report = evaluate_fix_outcomes(history, cutoff=7)
    bucket(report.code_fix["absent"], 2, 1, approval=1, other=1)
    unlinked = evaluate_fix_outcomes([*history, replace(REVISE, pr=2)], cutoff=7)
    assert unlinked.links.right_censored == 1
    assert unlinked.code_fix == report.code_fix


def test_frozen_example_reconciles_rounds_and_prs():
    report = run_synthetic_example()
    assert report["synthetic"] is True
    assert report["cutoff_utc"] == "1970-01-01T00:00:10Z"
    totals = report["reconciliation"]
    assert totals["reconciled"] is True
    assert totals["total_returns"] == 11
    assert totals["total_prs"] == 9
    assert totals["eligible_returns"] == 7
    assert totals["eligible_prs"] == 5
    assert totals["exclusions"] == {"unmatched": 1, "superseded": 1, "ambiguous": 1, "right_censored": 1}
    assert totals["excluded_returns"] == sum(totals["exclusions"].values()) == 4
    code = report["code_fix"]
    assert code["absent"]["rounds"] == 2
    assert code["absent"]["prs"] == 1
    assert code["absent"]["explicit_repeat"] == {"count": 1, "denominator": 2}
    assert code["verified_current_revision"]["reused_id"] == {"count": 1, "denominator": 1}
    assert report["brief_only"]["rounds"] == 1
    buckets = [*code.values(), report["brief_only"]]
    assert sum(row["rounds"] for row in buckets) == totals["eligible_returns"]
    for row in buckets:
        assert row["rounds"] > 0
        assert sum(row[key]["count"] for key in ("next_approval", "explicit_repeat", "other_return")) == row["rounds"]
    limits = " ".join(report["selection_limits"]).lower()
    assert "cutoff" in limits and "causal" in limits


def test_frozen_example_cli_emits_only_the_reproducible_report():
    run = subprocess.run([sys.executable, "-m", "lib.eval_fix_outcomes"], capture_output=True, text=True, check=True)
    assert run.stderr == ""
    assert json.loads(run.stdout) == run_synthetic_example()


def test_frozen_example_serialization_omits_handoff_and_receipt_details():
    project, pr = "sentinel/repo", 987654321
    history = outcome_history(pr, INLINE, review(3), blockers=CODE + " https://sentinel.invalid")
    records = [replace(event, project=project, comment_id=f"sentinel-{event.comment_id}") for event in history]
    report = evaluate_fix_outcomes(records, cutoff=4, verifier_inputs={(project, pr, "sentinel-2"): VERIFIER})
    data = report.as_dict()
    assert data["code_fix"]["verified_current_revision"]["rounds"] == 1
    encoded = json.dumps(data)
    for private in (
        "sentinel", str(pr), A, B, "build-bot", "review-bot", "Retry loop", PASS.change,
        RECEIPT.object_key, RECEIPT.sha256, RECEIPT.requirement_id, INTENT.revision, ARTIFACT.decode(),
    ):
        assert private not in encoded
