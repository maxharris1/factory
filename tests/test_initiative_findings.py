import random
from dataclasses import replace

import pytest

from lib.evidence.receipt import EvidenceReceipt, Verification
from lib.initiative_acceptance import intent_revision
from lib.initiative_findings import Assessment, DeferredFinding, Exposure, FindingSource, Observation, Recheck, assess
from lib.initiative_requirements import Initiative, Outcome, ProofMethod, Slice

RENDER = ProofMethod("deadline-render", "Render format_deadline(None) and check it shows no due date.")
SORT = ProofMethod("deadline-sort", "Sort tasks without deadlines last.")
HEAD_B = "b" * 40
HEAD_C = "c" * 40
PROJECT = "tasks-app"
COUNTEREXAMPLE = "`format_deadline(None)` renders `Due today`"


@pytest.fixture
def initiative():
    return Initiative(
        id="deadlines",
        version=1,
        slices=(Slice("formatter", "issue-101"), Slice("list", "issue-202")),
        outcomes=(
            Outcome(
                "deadline", "A task without a deadline shows no due date.", "ac", "formatter", ("deadline-render",)
            ),
            Outcome("ordering", "Tasks without deadlines sort last.", "ac", "list", ("deadline-sort",)),
        ),
        proof_methods=(RENDER, SORT),
    )


SOURCE = FindingSource("acme/tasks", 101, "900", "f-1")


def finding(initiative, **changes):
    base = DeferredFinding(
        source=SOURCE,
        project_id=PROJECT,
        initiative_id=initiative.id,
        intent_revision=intent_revision(initiative),
        outcome_id="deadline",
        owner_id="formatter",
        proof_id="deadline-render",
        counterexample=COUNTEREXAMPLE,
    )
    return replace(base, **changes)


def exposure(initiative, event_id, change, head, *, source=SOURCE):
    return Exposure(event_id, PROJECT, initiative.id, intent_revision(initiative), source, change, head)


@pytest.fixture
def linked(initiative):
    return exposure(initiative, "event-1", "issue-303", HEAD_B)


@pytest.fixture
def recheck(linked):
    return passing_recheck(linked)


def passing_recheck(linked):
    receipt = EvidenceReceipt(
        issue_key="deadlines@acceptance",
        intent_revision=linked.intent_revision,
        requirement_id="req-" + "0" * 12,
        tested_head=linked.head,
        claim="Render an empty deadline.",
        observation="No due date shown.",
        environment="local",
        kind="test-result",
        object_key="evidence/render.txt",
        sha256="0" * 64,
        expires_at=None,
    )
    return Recheck(**vars(linked), verification=Verification("verified", receipt=receipt), passed=True)


def test_unused_helper_finding_binds_source_project_intent_owner_counterexample_and_outcome(initiative):
    (result,) = assess(initiative, PROJECT, [finding(initiative)], [])

    assert result.status == "deferred"
    assert result.recheck_heads == ()
    assert result.to_record() == {
        "counted": [],
        "counterexample": COUNTEREXAMPLE,
        "evidence": [],
        "exposures": [],
        "initiative_id": "deadlines",
        "intent_revision": intent_revision(initiative),
        "kind": "material",
        "missing": [],
        "observations": [],
        "outcome": {"id": "deadline", "text": "A task without a deadline shows no due date."},
        "owner_id": "formatter",
        "project_id": PROJECT,
        "proof": {"id": "deadline-render", "method": RENDER.method},
        "recheck_heads": [],
        "source": {
            "finding_id": "f-1",
            "marker": "<!-- orch-followup verdict=900 -->",
            "pr": 101,
            "repo": "acme/tasks",
            "verdict_comment_id": "900",
        },
        "status": "deferred",
    }


def test_explicitly_linked_consuming_change_requires_recheck_on_assembled_head(initiative):
    found = finding(initiative)
    first = exposure(initiative, "e-1", "issue-202", HEAD_B)

    (result,) = assess(initiative, PROJECT, [found], [first])
    assert result.status == "recheck-required"
    assert result.recheck_heads == (HEAD_B,)
    assert result.to_record()["exposures"] == [
        {"change": "issue-202", "event_id": "e-1", "head": HEAD_B},
    ]

    second = exposure(initiative, "e-2", "issue-303", HEAD_C)
    (result,) = assess(initiative, PROJECT, [found], [second, first, first])
    assert result.status == "recheck-required"
    assert result.recheck_heads == (HEAD_B, HEAD_C)


def test_counterexample_passing_on_consuming_head_with_independent_proof_is_already_satisfied(initiative, linked):
    found = finding(initiative)
    (first,) = assess(initiative, PROJECT, [found], [linked])
    second = exposure(initiative, "event-2", "issue-404", HEAD_C)
    (result,) = assess(initiative, PROJECT, [found], [second], [passing_recheck(second)])

    assert first.status == "recheck-required"
    assert result.status == "already-satisfied"
    record = result.to_record()
    assert record["counterexample"] == first.to_record()["counterexample"]
    assert record["source"] == first.to_record()["source"]
    assert record["evidence"] == [
        {
            "event_id": "event-2",
            "head": HEAD_C,
            "issue_key": "deadlines@acceptance",
            "object_key": "evidence/render.txt",
            "sha256": "0" * 64,
        }
    ]


def test_satisfied_requires_a_pass_on_every_exposed_head(initiative, linked, recheck):
    second = exposure(initiative, "event-2", "issue-404", HEAD_C)
    found = finding(initiative)
    (partial,) = assess(initiative, PROJECT, [found], [linked, second], [recheck])
    assert partial.status == "recheck-required"
    assert [item["head"] for item in partial.to_record()["evidence"]] == [HEAD_B]

    checks = [passing_recheck(second), recheck]
    (complete,) = assess(initiative, PROJECT, [found], [linked, second], checks)
    assert complete.status == "already-satisfied"
    assert [item["head"] for item in complete.to_record()["evidence"]] == [HEAD_B, HEAD_C]


def test_link_matches_repository_spelling_case_insensitively(initiative):
    issue_spelling = FindingSource("Acme/Tasks", 101, "900", "f-1")
    found = finding(initiative, source=issue_spelling)
    linked = exposure(initiative, "e-1", "issue-202", HEAD_B)

    (result,) = assess(initiative, PROJECT, [found], [linked])

    assert result.status == "recheck-required"
    assert result.recheck_heads == (HEAD_B,)
    assert result.to_record()["source"]["repo"] == "Acme/Tasks"
    with pytest.raises(ValueError, match="duplicate"):
        assess(initiative, PROJECT, [found, finding(initiative)], [])


@pytest.mark.parametrize(
    "source",
    [
        FindingSource("acme/tasks", 101, "900", "f-2"),
        FindingSource("acme/tasks", 101, "901", "f-1"),
        FindingSource("acme/tasks", 102, "900", "f-1"),
        FindingSource("acme/other", 101, "900", "f-1"),
    ],
)
def test_exposure_must_name_the_finding_exactly(initiative, source):
    (result,) = assess(
        initiative, PROJECT, [finding(initiative)], [exposure(initiative, "e-1", "issue-202", HEAD_B, source=source)]
    )

    assert result.status == "deferred"
    assert result.exposures == ()


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"initiative_id": "other"}, "initiative_id"),
        ({"project_id": "other-app"}, "project_id"),
    ],
)
def test_unbindable_finding_is_rejected(initiative, changes, field):
    with pytest.raises(ValueError, match=field):
        assess(initiative, PROJECT, [finding(initiative, **changes)], [])


@pytest.mark.parametrize(
    ("changes", "missing"),
    [
        ({"outcome_id": "missing"}, ("outcome_id",)),
        ({"proof_id": "deadline-sort"}, ("proof_id",)),
        ({"owner_id": "list"}, ("owner_id",)),
        ({"intent_revision": ""}, ("intent_revision",)),
        ({"intent_revision": "0" * 16}, ("intent_revision",)),
        ({"proof_id": "", "owner_id": "", "intent_revision": ""}, ("proof_id", "owner_id", "intent_revision")),
    ],
)
def test_missing_mapping_or_revision_is_unresolved(initiative, changes, missing):
    (result,) = assess(initiative, PROJECT, [finding(initiative, **changes)], [])

    assert result.status == "unresolved"
    assert result.missing == missing
    record = result.to_record()
    assert record["missing"] == list(missing)
    assert (record["outcome"] is None) == ("outcome_id" in missing)
    assert (record["proof"] is None) == bool({"outcome_id", "proof_id"}.intersection(missing))


def test_divergent_exposure_replay_never_triggers_a_recheck(initiative):
    first = exposure(initiative, "e-1", "issue-303", HEAD_B)
    second = replace(first, head=HEAD_C)
    (result,) = assess(initiative, PROJECT, [finding(initiative)], [first, second, first])

    assert result.status == "unresolved"
    assert result.missing == ("replay",)
    assert result.exposures == ()
    assert result.to_record()["observations"] == [{"event_id": "e-1", "reason": "divergent-replay", "result": ""}] * 2


@pytest.mark.parametrize(
    ("status", "issuer", "reason"),
    [
        ("absent", None, "unverified"),
        ("verified", None, "unverified"),
        ("expired", "deadlines@acceptance", "unverified"),
        ("verified", "issue-303", "not-independent"),
        ("verified", "issue-101", "not-independent"),
    ],
)
def test_missing_independent_evidence_is_unresolved(initiative, linked, recheck, status, issuer, reason):
    receipt = replace(recheck.verification.receipt, issue_key=issuer) if issuer else None
    check = replace(recheck, verification=Verification(status, receipt=receipt))
    (result,) = assess(initiative, PROJECT, [finding(initiative)], [linked], [check])

    assert result.status == "unresolved"
    assert result.missing == ("independent-evidence",)
    assert result.observations == (Observation(check.event_id, reason, "pass"),)
    assert result.counted == ()
    assert result.evidence == ()


@pytest.mark.parametrize(("change", "shared_head"), [("issue-999", False), ("issue-404", True)])
def test_relabelled_recheck_rejects_consumer_receipt(initiative, linked, recheck, change, shared_head):
    exposures = [linked]
    if shared_head:
        exposures.append(replace(linked, event_id="event-2", change=change))
    receipt = replace(recheck.verification.receipt, issue_key=linked.change)
    check = replace(recheck, event_id="r1", change=change, verification=Verification("verified", receipt=receipt))

    (result,) = assess(initiative, PROJECT, [finding(initiative)], exposures, [check])

    assert result.status == "unresolved"
    assert result.missing == ("independent-evidence",)
    assert result.observations == (Observation("r1", "not-independent", "pass"),)
    assert result.counted == ()


def test_independent_receipt_counts_on_a_shared_head(initiative, linked, recheck):
    second = replace(linked, event_id="event-2", change="issue-404")
    check = replace(recheck, event_id="r1", change=second.change)

    (result,) = assess(initiative, PROJECT, [finding(initiative)], [linked, second], [check])

    assert result.status == "already-satisfied"
    assert result.counted == (check,)
    assert result.observations == ()
    assert result.missing == ()


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"project_id": "other"}, "other-project"),
        ({"initiative_id": "other"}, "other-intent"),
        ({"intent_revision": "0" * 16}, "stale-revision"),
    ],
)
def test_same_number_finding_requires_current_provenance(initiative, linked, recheck, changes, reason):
    found = finding(initiative)
    (result,) = assess(initiative, PROJECT, [found], [replace(linked, **changes)])
    assert result.status == "deferred"
    assert result.exposures == ()
    assert result.observations == (Observation(linked.event_id, reason),)

    (result,) = assess(initiative, PROJECT, [found], [linked], [replace(recheck, **changes)])
    assert result.counted == ()
    assert result.observations == (Observation(recheck.event_id, reason, "pass"),)
    assert result.status == "unresolved"
    assert result.missing == ("independent-evidence",)


@pytest.mark.parametrize(
    ("head", "receipt_changes", "reason"),
    [
        (HEAD_B, {"intent_revision": "0" * 16}, "stale-revision"),
        (HEAD_B, {"tested_head": HEAD_C}, "wrong-head"),
        (HEAD_C, {"tested_head": HEAD_C}, "wrong-head"),
    ],
)
def test_receipt_must_match_revision_and_exposed_head(initiative, linked, recheck, head, receipt_changes, reason):
    receipt = replace(recheck.verification.receipt, **receipt_changes)
    check = replace(recheck, head=head, verification=Verification("verified", receipt=receipt))
    (result,) = assess(initiative, PROJECT, [finding(initiative)], [linked], [check])
    assert result.counted == ()
    assert result.observations == (Observation(check.event_id, reason, "pass"),)
    assert result.status == "unresolved"
    assert result.missing == ("independent-evidence",)


def test_replayed_events_count_once(initiative, linked, recheck):
    (result,) = assess(initiative, PROJECT, [finding(initiative)], [linked] * 3, [recheck] * 3)

    assert result.status == "already-satisfied"
    assert result.exposures == (linked,)
    assert result.recheck_heads == (HEAD_B,)
    assert result.counted == (recheck,)
    assert result.to_record()["counted"] == [{"event_id": recheck.event_id, "head": HEAD_B, "passed": True}]
    assert len(result.evidence) == 1
    assert result.observations == ()


def test_divergent_replay_is_unresolved_and_visible(initiative, linked, recheck):
    checks = [recheck, replace(recheck, passed=False), recheck]
    (result,) = assess(initiative, PROJECT, [finding(initiative)], [linked], checks)

    assert result.status == "unresolved"
    assert result.missing == ("replay",)
    assert result.counted == ()
    assert result.observations == (
        Observation(recheck.event_id, "divergent-replay", "fail"),
        Observation(recheck.event_id, "divergent-replay", "pass"),
    )


def test_mixed_rechecks_are_scoped_and_order_independent(initiative, linked, recheck):
    checks = [
        replace(recheck, event_id="z", passed=False),
        replace(recheck, event_id="b", project_id="other"),
        replace(recheck, event_id="a", initiative_id="other"),
        replace(recheck, event_id="unrelated", source=replace(SOURCE, finding_id="f-2")),
        recheck,
    ]
    found = finding(initiative)
    (result,) = assess(initiative, PROJECT, [found], [linked], checks)
    (reverse,) = assess(initiative, PROJECT, [found], [linked], reversed(checks))

    assert result == reverse
    assert result.status == "conflict"
    assert result.missing == ()
    assert result.to_record()["counted"] == [
        {"event_id": "event-1", "head": HEAD_B, "passed": True},
        {"event_id": "z", "head": HEAD_B, "passed": False},
    ]
    assert [item["event_id"] for item in result.to_record()["evidence"]] == ["event-1"]
    assert result.to_record()["observations"] == [
        {"event_id": "a", "reason": "other-intent", "result": "pass"},
        {"event_id": "b", "reason": "other-project", "result": "pass"},
    ]


def test_only_counted_failures_reproduce_the_counterexample(initiative, linked, recheck):
    failed = replace(recheck, passed=False)
    weak = replace(recheck, event_id="weak", verification=Verification("absent"))
    (result,) = assess(initiative, PROJECT, [finding(initiative)], [linked], [failed, weak])

    assert result.status == "reproduced"
    assert result.counted == (failed,)
    assert result.evidence == ()
    assert result.observations == (Observation("weak", "unverified", "pass"),)


def test_weak_observations_stay_visible_beside_satisfied(initiative, linked, recheck):
    own = replace(recheck.verification.receipt, issue_key=linked.change)
    checks = [
        replace(recheck, event_id="missing", verification=Verification("absent"), passed=False),
        replace(recheck, event_id="own", verification=Verification("verified", receipt=own), passed=False),
        recheck,
    ]
    (result,) = assess(initiative, PROJECT, [finding(initiative)], [linked], checks)

    assert result.status == "already-satisfied"
    assert result.counted == (recheck,)
    assert result.to_record()["observations"] == [
        {"event_id": "missing", "reason": "unverified", "result": "fail"},
        {"event_id": "own", "reason": "not-independent", "result": "fail"},
    ]


def test_polish_finding_stays_advisory(initiative, linked, recheck):
    polish = finding(initiative, kind="polish")
    failed = replace(recheck, passed=False)
    (exposed,) = assess(initiative, PROJECT, [polish], [linked])
    (checked,) = assess(initiative, PROJECT, [polish], [linked], [failed])
    (incomplete,) = assess(initiative, PROJECT, [replace(polish, outcome_id="unknown")], [linked])

    for result in (exposed, checked, incomplete):
        assert result.status == "advisory"
        assert result.to_record()["kind"] == "polish"
        assert result.recheck_heads == ()
        assert result.exposures == (linked,)
    assert checked.counted == (failed,)
    assert incomplete.missing == ("outcome_id",)


def test_unknown_finding_kind_is_rejected(initiative):
    with pytest.raises(ValueError, match="kind"):
        finding(initiative, kind="unknown")


def test_recheck_rejects_a_truthy_string_as_a_pass(recheck):
    with pytest.raises(ValueError, match="passed"):
        replace(recheck, passed="false")


def test_same_finding_bound_twice_is_rejected(initiative):
    with pytest.raises(ValueError, match="duplicate"):
        assess(initiative, PROJECT, [finding(initiative), finding(initiative, counterexample="other")], [])
    with pytest.raises(ValueError, match="duplicate"):
        assess(initiative, PROJECT, [finding(initiative), finding(initiative, kind="polish")], [])


@pytest.mark.parametrize(
    "args",
    [
        ("", 101, "900", "f-1"),
        ("acme", 101, "900", "f-1"),
        ("acme/tasks", 0, "900", "f-1"),
        ("acme/tasks", 101, " ", "f-1"),
        ("acme/tasks", 101, "900", "f-0"),
        ("acme/tasks", 101, "900", "F-1x"),
    ],
)
def test_malformed_source_is_rejected(args):
    with pytest.raises(ValueError):
        FindingSource(*args)


def test_exposure_head_must_be_a_full_commit(initiative):
    with pytest.raises(ValueError, match="head"):
        exposure(initiative, "e-1", "issue-202", "main")


def test_assessment_is_deterministic(initiative):
    findings = [finding(initiative, source=replace(SOURCE, finding_id=f"f-{n}")) for n in range(1, 6)]
    findings.append(
        finding(
            initiative,
            source=replace(SOURCE, verdict_comment_id="901"),
            outcome_id="ordering",
            owner_id="list",
            proof_id="deadline-sort",
        )
    )
    exposures = [
        exposure(initiative, f"e-{n}", f"issue-{n}", head, source=findings[n % 5].source)
        for n, head in enumerate((HEAD_B, HEAD_C, HEAD_B, HEAD_C))
    ]
    findings[2] = replace(findings[2], kind="polish")
    checks = [passing_recheck(item) for item in exposures[:3]]
    checks.append(replace(checks[1], event_id="failure", passed=False))
    snapshot = (list(findings), list(exposures), list(checks))

    expected = [a.to_record() for a in assess(initiative, PROJECT, findings, exposures, checks)]
    for seed in range(5):
        rng = random.Random(seed)
        results = assess(initiative, PROJECT, *(rng.sample(items, len(items)) for items in snapshot))
        assert all(isinstance(a, Assessment) for a in results)
        assert [a.to_record() for a in results] == expected

    assert len(expected) == len(findings)
    assert (findings, exposures, checks) == snapshot
