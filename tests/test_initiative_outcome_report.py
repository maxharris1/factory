from dataclasses import replace

import pytest

from lib.evidence.receipt import EvidenceReceipt, Verification
from lib.feeder import IssueRecord
from lib.initiative_acceptance import AcceptanceRun, Check, accept, acceptance_key, intent_revision
from lib.initiative_evidence import Proof
from lib.initiative_outcome_report import ChildNode, ParentPromise, report, rows
from lib.initiative_requirements import Initiative, Outcome, ProofMethod, Slice
from lib.verified_delivery import AcceptanceSpec

HEAD = "c" * 40
OLD_HEAD = "d" * 40
NOW = 1_800_000_000
PARENT = 6940
CHILD_A, CHILD_B = 7014, 7015
SCAN = ProofMethod("scan", "Scan a label and read the stored count.")
SYNC = ProofMethod("sync", "Edit offline, reconnect and read the synced count.")
TICKETS = {"scanner": "issue-7014", "syncer": "issue-7015"}


def initiative():
    return Initiative(
        id="stock-count",
        version=1,
        slices=(Slice("scanner", TICKETS["scanner"]), Slice("syncer", TICKETS["syncer"])),
        outcomes=(
            Outcome("scan-count", "Scanning a label stores the count.", "ac", "scanner", ("scan",)),
            Outcome("offline-sync", "An offline edit syncs on reconnect.", "ac", "syncer", ("sync",)),
        ),
        proof_methods=(SCAN, SYNC),
    )


def receipt(issue_key, *, head=HEAD, revision=None, expires_at=None):
    return EvidenceReceipt(
        issue_key=issue_key,
        intent_revision=revision or intent_revision(initiative()),
        requirement_id="req-" + "0" * 12,
        tested_head=head,
        claim="Synthetic acceptance check executed.",
        observation="Observed the expected count.",
        environment="local",
        kind="test-result",
        object_key="evidence/synthetic.json",
        sha256="0" * 64,
        expires_at=expires_at,
    )


def slice_evidence():
    return (
        Proof("scan-count", "scanner", SCAN, (), Verification("verified", receipt=receipt(TICKETS["scanner"])), True),
        Proof("offline-sync", "syncer", SYNC, (), Verification("verified", receipt=receipt(TICKETS["syncer"])), True),
    )


def check(outcome_id, method, *, passed=True, head=HEAD, status="verified", **receipt_fields):
    issue_key = receipt_fields.pop("issue_key", acceptance_key(initiative()))
    verified = receipt(issue_key, head=head, **receipt_fields) if status == "verified" else None
    return Check(outcome_id, method, (), head, Verification(status, receipt=verified), passed)


def passing_checks():
    return (check("scan-count", SCAN), check("offline-sync", SYNC))


def spec(checks=(), *, head=HEAD, merged=("scanner", "syncer"), history=()):
    return AcceptanceSpec(initiative(), head, tuple(merged), slice_evidence(), tuple(checks), tuple(history))


def issue(number, state="closed", reason="completed"):
    return IssueRecord(number, state, reason, f"Split from #{PARENT}")


def promise(
    checks=(), *, children=None, parent_state="closed", merged_issues=(), initiative_id="stock-count", **spec_fields
):
    children = (ChildNode(issue(CHILD_A)), ChildNode(issue(CHILD_B))) if children is None else children
    return ParentPromise(
        IssueRecord(PARENT, parent_state, "completed" if parent_state == "closed" else None, ""),
        initiative_id,
        children,
        spec(checks, **spec_fields),
        frozenset(merged_issues),
    )


def statuses(row):
    return {o.outcome_id: (o.slice_status, o.status) for o in row.obligations}


def test_parent_with_two_nested_children_gets_one_row():
    (row,) = rows([promise(passing_checks())], now=NOW)

    assert row.parent == PARENT
    assert (row.implementation.done, row.implementation.total) == (2, 2)
    assert row.implementation.complete
    assert row.implementation.open == ()
    assert row.implementation.tracker == "closed/completed"
    assert row.verification == "verified"
    assert row.head == HEAD


def test_merged_child_counts_as_done_while_its_issue_is_still_open():
    children = (ChildNode(issue(CHILD_A, "open", None)), ChildNode(issue(CHILD_B)))
    row = report(promise(children=children, merged_issues={CHILD_A}), now=NOW)

    assert row.implementation.complete


@pytest.mark.parametrize(
    ("checks", "spec_fields", "verification", "obligations"),
    [
        (
            (),
            {},
            "missing_proof",
            {"scan-count": ("satisfied", "missing"), "offline-sync": ("satisfied", "missing")},
        ),
        (
            passing_checks(),
            {},
            "verified",
            {"scan-count": ("satisfied", "satisfied"), "offline-sync": ("satisfied", "satisfied")},
        ),
        (
            (check("scan-count", SCAN), check("offline-sync", SYNC, passed=False)),
            {},
            "failed",
            {"scan-count": ("satisfied", "satisfied"), "offline-sync": ("satisfied", "failed")},
        ),
        (passing_checks(), {"merged": ("scanner",)}, "pending", {}),
        (passing_checks(), {"head": None}, "missing_proof", {}),
    ],
    ids=["no-integrated-check", "passing", "one-failing", "unmerged-slice", "no-composed-head"],
)
def test_implementation_complete_is_separate_from_verification_at_composed_head(
    checks, spec_fields, verification, obligations
):
    row = report(promise(checks, **spec_fields), now=NOW)

    assert row.implementation.complete
    assert row.implementation.tracker == "closed/completed"
    assert row.verification == verification
    assert statuses(row) == obligations


def test_obligation_rows_carry_the_checked_head_and_owner():
    row = report(promise(passing_checks()), now=NOW)

    assert {(o.outcome_id, o.proof_id, o.owner_id, o.checked_head) for o in row.obligations} == {
        ("scan-count", "scan", "scanner", HEAD),
        ("offline-sync", "sync", "syncer", HEAD),
    }


def test_open_child_keeps_implementation_incomplete_independent_of_verification():
    children = (ChildNode(issue(CHILD_A)), ChildNode(issue(CHILD_B, "open", None)))
    row = report(promise(passing_checks(), children=children, parent_state="open"), now=NOW)

    assert row.verification == "verified"
    assert not row.implementation.complete
    assert (row.implementation.done, row.implementation.total) == (1, 2)
    assert row.implementation.open == (CHILD_B,)
    assert row.implementation.tracker == "open/None"


def test_closed_not_planned_child_is_not_done():
    children = (ChildNode(issue(CHILD_A)), ChildNode(issue(CHILD_B, "closed", "not_planned")))
    row = report(promise(passing_checks(), children=children), now=NOW)

    assert not row.implementation.complete
    assert row.implementation.open == (CHILD_B,)


def test_deeper_split_counts_leaves_in_one_parent_row():
    grandchildren = (ChildNode(issue(7101)), ChildNode(issue(7102, "open", None)))
    children = (ChildNode(issue(CHILD_A)), ChildNode(issue(CHILD_B), grandchildren))

    (row,) = rows([promise(passing_checks(), children=children)], now=NOW)

    assert (row.implementation.done, row.implementation.total) == (2, 3)
    assert row.implementation.open == (7102,)
    assert not row.implementation.complete


def test_parent_without_children_is_not_complete():
    row = report(promise(passing_checks(), children=()), now=NOW)

    assert (row.implementation.done, row.implementation.total) == (0, 0)
    assert not row.implementation.complete


EXPIRING = check("scan-count", SCAN, expires_at=NOW)


@pytest.mark.parametrize(
    ("checks", "graded", "expected"),
    [
        ((), None, "missing"),
        ((check("scan-count", SCAN, issue_key=TICKETS["scanner"]),), None, "stale"),
        ((check("scan-count", SCAN, head=OLD_HEAD),), None, "stale"),
        ((check("scan-count", SCAN, revision="f" * 16),), None, "stale"),
        ((EXPIRING,), (replace(EXPIRING, verification=Verification("expired")),), "stale"),
        ((check("scan-count", SCAN, status="unverified"),), None, "unverified"),
    ],
    ids=["slice-receipts-only", "slice-ticket-key", "older-head", "wrong-intent", "expired", "unverified"],
)
def test_existing_receipt_checks_still_apply_at_composed_head(checks, graded, expected):
    row = report(promise(checks), now=NOW)
    (run,) = accept(initiative(), slice_evidence(), graded or checks, head=HEAD, merged=("scanner", "syncer"))

    assert row.verification == "missing_proof"
    assert statuses(row) == {"scan-count": ("satisfied", expected), "offline-sync": ("satisfied", "missing")}
    assert {o.outcome_id: o.status for o in row.obligations} == {
        v.obligation.outcome_id: v.status for v in run.verdicts
    }


def test_unexpired_receipt_still_verifies():
    checks = (check("scan-count", SCAN, expires_at=NOW + 1), check("offline-sync", SYNC))

    assert report(promise(checks), now=NOW).verification == "verified"


def test_existing_scope_checks_still_raise():
    foreign = AcceptanceRun("other", 1, "0" * 64, HEAD, frozenset(), ())
    unknown = replace(check("scan-count", SCAN), outcome_id="no-such-outcome")

    with pytest.raises(ValueError, match="40-character"):
        report(promise(passing_checks(), head="abc123"), now=NOW)
    with pytest.raises(ValueError, match="another initiative"):
        report(promise(passing_checks(), history=(foreign,)), now=NOW)
    with pytest.raises(ValueError, match="unknown outcome"):
        report(promise((unknown,)), now=NOW)
    with pytest.raises(ValueError, match=f"#{PARENT}"):
        rows([promise(), promise()], now=NOW)


def test_spec_for_another_initiative_does_not_verify_the_parent():
    foreign = replace(promise(passing_checks()), initiative_id="other-initiative")

    row = report(foreign, now=NOW)

    assert row.parent == PARENT
    assert row.verification == "missing_proof"
    assert row.head is None
    assert row.obligations == ()
    assert row.implementation.complete
    assert report(promise(passing_checks()), now=NOW).verification == "verified"


def test_rows_sort_by_parent_number():
    later = replace(promise(), parent=IssueRecord(PARENT + 1, "open", None, ""))

    assert [row.parent for row in rows([later, promise()], now=NOW)] == [PARENT, PARENT + 1]
