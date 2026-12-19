import random
from dataclasses import replace

import pytest

from lib.initiative_acceptance import intent_revision
from lib.initiative_findings import Assessment, DeferredFinding, Exposure, FindingSource, assess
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


def test_unused_helper_finding_binds_source_project_intent_owner_counterexample_and_outcome(initiative):
    (result,) = assess(initiative, PROJECT, [finding(initiative)], [])

    assert result.status == "deferred"
    assert result.recheck_heads == ()
    assert result.to_record() == {
        "counterexample": COUNTEREXAMPLE,
        "exposures": [],
        "initiative_id": "deadlines",
        "intent_revision": intent_revision(initiative),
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
        ({"outcome_id": "missing"}, "outcome_id"),
        ({"proof_id": "deadline-sort"}, "proof_id"),
        ({"owner_id": "list"}, "owner_id"),
        ({"initiative_id": "other"}, "initiative_id"),
        ({"project_id": "other-app"}, "project_id"),
        ({"intent_revision": "0" * 16}, "intent_revision"),
    ],
)
def test_unbindable_finding_is_rejected(initiative, changes, field):
    with pytest.raises(ValueError, match=field):
        assess(initiative, PROJECT, [finding(initiative, **changes)], [])


def test_same_finding_bound_twice_is_rejected(initiative):
    with pytest.raises(ValueError, match="duplicate"):
        assess(initiative, PROJECT, [finding(initiative), finding(initiative, counterexample="other")], [])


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
    snapshot = (list(findings), list(exposures))

    expected = [a.to_record() for a in assess(initiative, PROJECT, findings, exposures)]
    for seed in range(5):
        shuffled_f, shuffled_e = list(findings), list(exposures)
        random.Random(seed).shuffle(shuffled_f)
        random.Random(seed).shuffle(shuffled_e)
        results = assess(initiative, PROJECT, shuffled_f, shuffled_e)
        assert all(isinstance(a, Assessment) for a in results)
        assert [a.to_record() for a in results] == expected

    assert len(expected) == len(findings)
    assert (findings, exposures) == snapshot
