import copy
import socket
import subprocess
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import get_args

import pytest

from lib.correction_gate import (
    CORRECTION_GATE_REASONS, CorrectionDecision, CorrectionDiff, CorrectionPairing, CorrectionRefused,
    PreparedCorrection, SelectedCorrection, check_relationships, correction_blocker_waits, correction_pins,
    gate_verified_results,
)
from lib.contract_packet import (
    PacketRefused, bind_private_record, check_binding, export_packet, generate_synthetic_example,
)
from lib.correction_input import AllowedFile, BaseTree, SourceManifest, plan_correction_files
from lib.dispatch.holds import claim_checked
from lib.dispatcher import Dispatcher
from lib.feeder.runner import VerifiedPins
from lib.feeder_gates import GateLines, Progress, Ref, RefStatus, blocker_waits
from lib.queue import SQLiteJobQueue, VerifiedPin, refresh_pin, stamp_pin
from lib.release_coordination import (
    PREVIEW_REASON_CODES, IntakeAction, ReleasePair, SideCorrection, intake_side, preview_release, reconcile_side,
    render_preview, side_consumer_id, submit_side,
)
from lib.verified_dependency import CheckSnapshot, ReadEnvelope, VerifiedDependencyResult, evaluate_blocker_waits
from tests import test_release_coordination as coordination, test_verified_dependency_lifecycle as lifecycle
from tests.test_correction_input import _bind_for, _entry, _sha256
from tests.test_verified_dependency import CONTENT as ORIGINAL, GOOD, NOW, POLICY, PR

CONTENT = {"src/one.py": b"ONE = 1\n", "docs/two.md": b"# Two\n"}
FIXED = {**CONTENT, "src/one.py": b"ONE = 2\n"}


def _prepare() -> PreparedCorrection:
    allowed = tuple(AllowedFile(path, _sha256(data)) for path, data in CONTENT.items())
    binding = _bind_for(PR.base_sha, PR.head_sha, allowed)
    entries = tuple(_entry(path, data) for path, data in CONTENT.items())
    plan = plan_correction_files(
        binding, SourceManifest(PR.head_sha, PR.base_sha, entries, True), BaseTree(PR.base_sha, {}, True), enabled=True,
    )
    return PreparedCorrection(
        binding.source, binding.correction, binding.correction_branch, binding.source_head_sha, binding.base_sha,
        binding.source_artifact_digest, tuple((item.path, item.blob_digest) for item in binding.files),
        plan.branch, plan.source_sha, plan.base_sha, tuple((item.path, item.digest) for item in plan.files),
    )


def gh(number: int) -> Ref:
    return Ref("github", "org/repo", str(number))


PREPARED = _prepare()
A, B = PREPARED.source, PREPARED.correction
C, C2, D, E, F = gh(20), gh(21), gh(22), gh(23), gh(24)
CORRECTED = b"contract v2\n"
HEAD, DIGEST, MOVED, OTHER_DIGEST = "d" * 40, _sha256(CORRECTED), "e" * 40, "sha256:" + "e" * 64
FIXED_FILES = tuple(sorted((path, _sha256(data)) for path, data in FIXED.items()))
PAIR = CorrectionPairing(
    C, PREPARED, 77, HEAD, DIGEST, "secret-operator", private=True, authorized=True, correction_files=FIXED_FILES,
)
DIFF = CorrectionDiff(HEAD, PREPARED.base_sha, FIXED_FILES, complete=True)
DIFFS = {B: DIFF}
POLICY_B = replace(POLICY, dependency=B, expected_pr_number=77, expected_source_sha=HEAD)
ORDINARY = {D: GateLines(frozenset({A})), E: GateLines(frozenset({F})), F: GateLines()}
GATED = {C: GateLines(frozenset({A, B})), **ORDINARY}
BOTH = {**GATED, C2: GATED[C]}


def pair(consumer=C, *, prepared=None, **changes):
    known = {"source", "correction", "branch"}
    inner = {key: changes.pop(key) for key in known & changes.keys()}
    if "correction" in inner:
        inner.setdefault("branch", f"factory/issue-{inner['correction'].key}")
        inner["plan_branch"] = inner["branch"]
    return replace(PAIR, consumer=consumer, prepared=replace(prepared or PREPARED, **inner), **changes)


SECOND = pair(C2, source=D, correction=E, correction_pr=78)
NO_PLAN = {"plan_branch": None, "plan_source_sha": None, "plan_base_sha": None, "plan_files": None}


def prepared(**changes):
    return replace(PAIR, prepared=replace(PREPARED, **changes))


def verified(blocker, **changes):
    source = blocker == A
    result = VerifiedDependencyResult(
        True, "verified-review-head", source_sha=PREPARED.source_head_sha if source else HEAD,
        base_sha=PREPARED.base_sha, artifact_digest=PREPARED.source_artifact_digest if source else DIGEST,
        pr_number=42 if source else 77, verified_policy=POLICY if source else POLICY_B,
    )
    return {(C, blocker): replace(result, **changes)}


def rejected(blocker, code):
    return {(C, blocker): VerifiedDependencyResult(False, "verified-review-head", code)}


def blocked(consumer, *blockers):
    return {consumer: GateLines(frozenset(blockers))}


def failed(reason, pairings, gated=GATED, consumers=(C,), **kwargs):
    return reason, pairings, gated, consumers, kwargs


MISSING = [
    failed("correction-unpaired", [], known_corrections=[B]),
    failed("correction-unpaired", [PAIR], BOTH, (C2,)),
    failed("correction-unpaired", [PAIR], blocked(C, A, B, D), known_corrections=[D]),
    failed("correction-unpaired", [PAIR, SECOND], blocked(C, A, B, E) | blocked(C2, D, E)),
    failed("correction-unpaired", [], blocked(C, gh(0)), known_corrections=[gh(0)]),
    failed("correction-unpaired", [PAIR, pair(C2, correction=gh(0))], GATED | blocked(D, gh(0)), (D,)),
    failed("correction-blocker-missing", [PAIR], ORDINARY),
    failed("correction-blocker-missing", [PAIR], GATED | blocked(C, A)),
    failed("correction-blocker-missing", [PAIR], GATED | blocked(C, B)),
    failed("correction-unpaired", [replace(PAIR, prepared=None)]),
    failed("correction-inherited-approval", [replace(PAIR, correction_head_sha=PR.head_sha)]),
    *(failed("correction-unpaired", [prepared(**change)]) for change in (
        {"source": None}, {"correction": gh(0)}, {"source": replace(A, key="7")},
        {"source": replace(A, repo="org/other")}, {"correction": replace(B, repo="not a repo")},
        {"branch": "factory/issue-8"}, {"branch": None}, {"files": ()}, {"files": None},
        {"files": list(PREPARED.files)}, {"files": PREPARED.files[:1] * 2}, {"files": (("a.py", "nope"),)},
        {"files": (("", DIGEST),)}, {"files": ("ab",)},
    )),
    *(failed("correction-unpaired", [replace(PAIR, correction_pr=value)]) for value in (0, True, "77", None)),
    *(failed("correction-unauthorized", [replace(PAIR, **change)]) for change in (
        {"private": False}, {"private": 1}, {"authorized": False}, {"authorized": 1}, {"operator": " "}, {"operator": None},
    )),
]
CIRCULAR = [
    failed("correction-cycle", [pair(A)], GATED | blocked(A, A, B), (A,)),
    failed("correction-cycle", [pair(A)], GATED, (A,)),
    failed("correction-cycle", [pair(B)], GATED | blocked(B, A, B), (B,)),
    failed("correction-cycle", [pair(source=B)], GATED | blocked(C, B)),
    failed(
        "correction-cycle", [pair(source=D, correction=B), pair(C2, source=B, correction=D)],
        blocked(C, B, D) | blocked(C2, B, D), (C, C2),
    ),
    failed(
        "correction-cycle",
        [pair(source=D, correction=E), pair(C2, source=E, correction=F), pair(gh(30), source=F, correction=D)],
        blocked(C, D, E) | blocked(C2, E, F) | blocked(gh(30), F, D), (C, C2, gh(30)),
    ),
    failed(
        "correction-cycle", [PAIR, pair(C2, source=B, correction=D)], GATED | blocked(C2, B, D), (C, C2),
    ),
    failed("correction-cycle", [PAIR], GATED | blocked(A, C)),
    failed("correction-cycle", [PAIR], GATED | blocked(B, E) | blocked(E, B)),
    failed("correction-cycle", [PAIR], GATED | blocked(A, B)),
    failed("correction-cycle", [PAIR], GATED | blocked(C, A, B, E) | blocked(E, C)),
]
STALE = [
    *(failed("correction-stale", [prepared(**change)]) for change in (
        {"plan_branch": "factory/other/issue-9"}, {"plan_source_sha": MOVED}, {"plan_base_sha": MOVED},
        {"plan_files": PREPARED.files[:1]}, {"plan_files": ((PREPARED.files[0][0], OTHER_DIGEST), PREPARED.files[1])},
        {"plan_files": ()}, {"source_head_sha": "a" * 7, "plan_source_sha": None},
        {"base_sha": "B" * 40, "plan_base_sha": None}, {"source_artifact_digest": "d" * 64},
    )),
    failed("correction-stale", [replace(PAIR, correction_head_sha=None)]),
    failed("correction-stale", [replace(PAIR, correction_artifact_digest=HEAD)]),
    *(failed("correction-stale", [PAIR], results=verified(blocker, **change)) for blocker in (A, B) for change in (
        {"source_sha": MOVED}, {"base_sha": MOVED}, {"artifact_digest": OTHER_DIGEST}, {"artifact_digest": None},
    )),
    *(failed("correction-stale", [PAIR], results=rejected(blocker, code)) for blocker in (A, B) for code in (
        "moved-head", "moved-base", "stale-read", "stale-evidence", "contract-digest-mismatch",
    )),
    failed("correction-stale", [PAIR], results={(C, A): object()}),
]
TWIN = Ref("github", "Org/Repo", C.key)
SAME_BRANCH = Ref("linear", "org/repo", f"ISSUE-{B.key}")
CONFLICTING = [
    failed("correction-conflict", [PAIR, pair(C2, correction=D)], BOTH | blocked(C2, A, D), (C, C2)),
    failed("correction-conflict", [PAIR, pair(C2, source=D)], BOTH | blocked(C2, D, B), (C, C2)),
    failed("correction-conflict", [PAIR, replace(PAIR, operator="someone-else")]),
    failed("correction-conflict", [PAIR, replace(PAIR, prepared=None)]),
    *(failed("correction-conflict", [PAIR, pair(C2, **change)], BOTH, (C, C2)) for change in (
        {"correction_pr": 78}, {"correction_head_sha": MOVED}, {"correction_artifact_digest": OTHER_DIGEST},
        {"correction_files": FIXED_FILES[:1]},
        {"prepared": replace(PREPARED, base_sha=MOVED, plan_base_sha=MOVED)},
    )),
    *(failed("correction-conflict", [PAIR, replace(SECOND, **change)], GATED | blocked(C2, D, E), (C, C2)) for change in (
        {"correction_pr": 77}, {"correction_pr": 77, "correction_head_sha": MOVED},
    )),
    failed(
        "correction-conflict", [PAIR, pair(C2, source=D, correction=SAME_BRANCH, branch=PREPARED.branch, correction_pr=78)],
        GATED | blocked(C2, D, SAME_BRANCH), (C, C2),
    ),
    failed("correction-conflict", [PAIR, pair(C2, prepared=replace(PREPARED, plan_base_sha=MOVED))], BOTH, (C, C2)),
    failed("correction-conflict", [PAIR], GATED | {TWIN: GATED[C]}, (C, TWIN)),
    failed("correction-conflict", [PAIR], results=verified(A) | {(TWIN, A): verified(A)[C, A]}),
]


@pytest.mark.parametrize("reason,pairings,gated,consumers,kwargs", MISSING + CIRCULAR + STALE + CONFLICTING)
def test_ac1_relationships_fail_closed(reason, pairings, gated, consumers, kwargs):
    report = check_relationships(pairings, gated, enabled=True, **kwargs)
    for consumer in consumers:
        assert reason in report.decisions[consumer].reasons
        assert set(report.decisions[consumer].reasons) <= CORRECTION_GATE_REASONS
        assert report.decisions[consumer].selected is None
        assert consumer not in report.resolved and consumer not in report.untouched


@pytest.mark.parametrize("pairings", [
    None, 7, {PAIR}, [None], [PAIR, object()], [replace(PAIR, consumer=None)], [replace(PAIR, consumer=gh(0))],
])
def test_ac1_relationships_refuse_a_pairing_without_a_consumer(pairings):
    with pytest.raises(CorrectionRefused) as refused:
        check_relationships(pairings, GATED, enabled=True)
    assert refused.value.reason == "correction-unpaired"


OTHER_REPO = pair(
    C2, source=replace(A, repo="org/other"), correction=replace(B, repo="org/other"), correction_head_sha=MOVED,
)


@pytest.mark.parametrize("pairings,gated,kwargs", [
    ([PAIR], GATED, {}),
    ([PAIR, copy.deepcopy(PAIR)], GATED, {}),
    ([PAIR, pair(C2)], BOTH, {}),
    ([PAIR], GATED | blocked(B, A), {}),
    ([PAIR], GATED | blocked(E, F) | blocked(F, E), {}),
    ([PAIR], GATED, {"results": verified(A) | verified(B)}),
    ([prepared(**NO_PLAN)], GATED, {}),
    ([PAIR, pair(C2, prepared=replace(PREPARED, **NO_PLAN))], BOTH, {}),
    ([pair(C2, prepared=replace(PREPARED, **NO_PLAN)), PAIR], BOTH, {}),
    ([PAIR, prepared(**NO_PLAN)], GATED, {}),
    ([PAIR], blocked(C, A, B, F), {"known_corrections": [B, D]}),
    ([PAIR, SECOND], GATED | blocked(C2, D, E), {}),
    ([PAIR, OTHER_REPO], GATED | blocked(C2, OTHER_REPO.prepared.source, OTHER_REPO.prepared.correction), {}),
    ([prepared(source=Ref("linear", "Org/Repo", A.key.lower()))], GATED, {}),
])
def test_ac1_relationships_resolve_one_valid_pairing(pairings, gated, kwargs):
    report = check_relationships(pairings, gated, enabled=True, **kwargs)
    paired = {item.consumer for item in pairings}
    assert dict(report.decisions) == {consumer: CorrectionDecision(consumer, ()) for consumer in paired}
    assert report.resolved.keys() == paired
    assert report.resolved[C].prepared.source == A and report.resolved[C].prepared.correction == B
    assert report.untouched == gated.keys() - paired


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("pairings", [[PAIR], [replace(PAIR, authorized=False)], []])
def test_ac1_scope_leaves_ordinary_consumers(monkeypatch, enabled, pairings):
    def forbidden(*args, **kwargs):
        pytest.fail("the gate must stay offline")

    for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket")):
        monkeypatch.setattr(owner, name, forbidden)
    inputs = pairings, dict(GATED), verified(A)
    before = copy.deepcopy(inputs)
    report = check_relationships(*inputs[:2], results=inputs[2], known_corrections=[B], enabled=enabled)
    assert report.untouched == ORDINARY.keys()
    assert report.decisions.keys() == {C}
    assert not report.resolved.keys() & ORDINARY.keys()
    assert inputs == before
    with pytest.raises(TypeError):
        report.decisions[D] = report.decisions[C]
    with pytest.raises(TypeError):
        report.resolved[D] = PAIR


def test_ac1_default_off_and_closed_reasons():
    for kwargs in ({}, {"enabled": 1}):
        report = check_relationships([PAIR], GATED, **kwargs)
        assert report.decisions[C].reasons == ("correction-disabled",) and not report.resolved
    assert CORRECTION_GATE_REASONS == {
        "correction-disabled", "correction-unpaired", "correction-unauthorized", "correction-blocker-missing",
        "correction-cycle", "correction-conflict", "correction-stale", "correction-unverified",
        "correction-inherited-approval",
    }
    refused = CorrectionRefused("correction-stale")
    assert (str(refused), refused.reason, refused.__suppress_context__) == ("correction-stale", "correction-stale", True)
    with pytest.raises(ValueError) as unknown:
        CorrectionRefused(HEAD)
    assert not isinstance(unknown.value, CorrectionRefused) and HEAD not in str(unknown.value)

    selected = SelectedCorrection(B, "org/repo", HEAD, PREPARED.base_sha, DIGEST, PREPARED.files)
    assert selected.human_reconciliation is True
    report = check_relationships([PAIR], GATED, enabled=True)
    for value in (PAIR, selected, report):
        shown = repr(value)
        assert not any(
            secret in shown
            for secret in (HEAD, DIGEST, PR.head_sha, PR.base_sha, PREPARED.source_artifact_digest, "src/one.py", "secret-operator")
        )
    for value, name in ((PREPARED, "branch"), (PAIR, "operator"), (selected, "repo"), (report, "untouched")):
        with pytest.raises(FrozenInstanceError):
            setattr(value, name, None)


GOOD_B = replace(
    GOOD,
    pull_request=replace(GOOD.pull_request, number=77, head_sha=HEAD),
    reviews=replace(GOOD.reviews, reviews=tuple(replace(item, head_sha=HEAD) for item in GOOD.reviews.reviews)),
    checks=replace(GOOD.checks, checks=tuple(replace(item, head_sha=HEAD) for item in GOOD.checks.checks)),
    contract_artifact=replace(GOOD.contract_artifact, head_sha=HEAD, content=CORRECTED, approved_digest=DIGEST),
)
POLICIES = {(C, A): POLICY, (C, B): POLICY_B, (D, A): POLICY}
EVIDENCE = {(C, A): GOOD, (C, B): GOOD_B, (D, A): GOOD}
ONLY_A = {pair: GOOD for pair in ((C, A), (D, A))}
OPEN = {ref: RefStatus(Progress.OPEN) for ref in (A, B, C, D, E, F)}
A_DONE = OPEN | {A: RefStatus(Progress.DONE)}


def gate(*, gated=GATED, statuses=OPEN, policies=POLICIES, evidence=EVIDENCE, pairings=(PAIR,), **kwargs):
    kwargs = {"enabled": True, "correction_diffs": DIFFS, **kwargs}
    return correction_blocker_waits(gated, statuses, policies, evidence, pairings, now=NOW, **kwargs)


def gate_results(results, *, gated=GATED, evidence=EVIDENCE, pairings=(PAIR,), **kwargs):
    kwargs = {"enabled": True, "correction_diffs": DIFFS, "now": NOW, **kwargs}
    return gate_verified_results(gated, results, pairings, evidence=evidence, **kwargs)


def test_ac1_prepares_b_from_a_while_c_stays_blocked():
    assert (PREPARED.source_head_sha, PREPARED.plan_source_sha) == (PR.head_sha, PR.head_sha)
    assert evaluate_blocker_waits(GATED, OPEN, POLICIES, ONLY_A, now=NOW)[1][C, A].satisfied
    waits, results, decisions = gate(evidence=ONLY_A)
    assert set(waits[C].open_blockers) == {A, B}
    assert decisions[C] == CorrectionDecision(C, ("correction-unverified",))
    assert results.keys() == {(D, A)}


FROM_A = replace(POLICY_B, expected_pr_number=42, expected_source_sha=PR.head_sha)


@pytest.mark.parametrize("reason,change", [
    ("correction-unverified", {"policies": {(C, A): POLICY}}),
    ("correction-unverified", {"evidence": EVIDENCE | {(C, B): replace(GOOD_B, checks=None)}}),
    ("correction-inherited-approval", {"policies": POLICIES | {(C, B): POLICY}}),
    ("correction-stale correction-inherited-approval", {
        "policies": POLICIES | {(C, B): FROM_A}, "evidence": EVIDENCE | {(C, B): GOOD},
    }),
    ("correction-stale", {"evidence": EVIDENCE | {(C, B): replace(
        GOOD_B, contract_artifact=replace(GOOD.contract_artifact, head_sha=HEAD),
    )}}),
    ("correction-inherited-approval", {
        "policies": POLICIES | {(C, B): replace(POLICY_B, expected_pr_number=42)},
        "evidence": EVIDENCE | {(C, B): replace(GOOD_B, pull_request=replace(GOOD_B.pull_request, number=42))},
    }),
    ("correction-blocker-missing", {"gated": GATED | blocked(C, A)}),
    ("correction-unauthorized", {"pairings": [replace(PAIR, authorized=False)]}),
    ("correction-disabled", {"enabled": False}),
])
def test_ac1_original_alone_never_releases(reason, change):
    waits, results, decisions = gate(**change)
    assert A in waits[C].open_blockers
    assert decisions[C].reasons == tuple(reason.split())
    assert not any(consumer == C for consumer, _ in results)


@pytest.mark.parametrize("reason,change", [
    ("correction-blocker-missing", {"gated": GATED | blocked(C, A)}),
    ("correction-blocker-missing", {"gated": ORDINARY}),
    ("correction-unpaired", {"gated": GATED | blocked(C, A), "pairings": [replace(PAIR, prepared=None)]}),
    ("correction-unverified", {}),
])
def test_ac1_original_completing_natively_never_releases(reason, change):
    waits, _, decisions = gate(statuses=A_DONE, evidence=ONLY_A, **change)
    assert C in waits and D not in waits
    assert decisions[C].reasons == (reason,)


def _all_done(gated):
    refs = gated.keys() | {ref for lines in gated.values() for ref in lines.blocked_by}
    return {ref: RefStatus(Progress.DONE) for ref in refs}


@pytest.mark.parametrize(
    "reason,pairings,gated,consumers,kwargs",
    [case for case in MISSING + CIRCULAR + STALE + CONFLICTING if "results" not in case[-1]],
)
def test_ac1_invalid_relationships_hold_past_native_completion(reason, pairings, gated, consumers, kwargs):
    statuses = _all_done(gated)
    assert not blocker_waits(gated, statuses)
    waits, _, decisions = gate(gated=gated, statuses=statuses, evidence={}, pairings=pairings, **kwargs)
    assert all(reason in decisions[consumer].reasons for consumer in consumers)
    assert set(consumers) <= waits.keys() <= decisions.keys()


@pytest.mark.parametrize("reason,statuses,change", [
    ("correction-conflict", A_DONE, {"gated": blocked(C, A) | blocked(TWIN, B), "evidence": ONLY_A}),
    ("correction-cycle", A_DONE, {
        "gated": blocked(C, A), "evidence": {}, "pairings": [pair(correction=A, branch="factory/team-7-fix")],
    }),
    ("correction-stale", _all_done(GATED), {"policies": POLICIES | {(C, A): replace(POLICY, expected_source_sha=MOVED)}}),
    ("correction-stale", _all_done(GATED), {"policies": POLICIES | {(C, B): replace(POLICY_B, expected_base_sha=MOVED)}}),
])
def test_ac1_invalid_relationship_holds_a_natively_clear_consumer(reason, statuses, change):
    waits, results, decisions = gate(statuses=statuses, **change)
    assert decisions[C].reasons == (reason,)
    assert C in waits and not any(consumer == C for consumer, _ in results)


def test_ac1_native_completion_of_both_still_releases():
    done = A_DONE | {B: RefStatus(Progress.DONE)}
    assert C not in gate(statuses=done, evidence={})[0]
    assert C not in gate(statuses=done, evidence={}, enabled=False)[0]


@pytest.mark.parametrize("blocker,change", [
    (A, {"pr_number": None}), (B, {"pr_number": None}),
    *((blocker, change) for blocker in (A, B) for change in (
        {"satisfied": False}, {"mode": "merged"}, {"verified_policy": None},
        {"verified_policy": replace(POLICY, dependency=replace(blocker, key="TEAM-8" if blocker == A else "8"))},
        {"verified_policy": replace(POLICY, dependency=blocker, expected_pr_repo="org/other")},
    )),
])
def test_ac1_requires_an_exact_result_for_each_edge(blocker, change):
    results = verified(A) | verified(B) | verified(blocker, **change)
    kept, decisions = gate_results(results)
    assert not kept and decisions[C].reasons == ("correction-unverified",)


SELECTED = SelectedCorrection(B, "org/repo", HEAD, PREPARED.base_sha, DIGEST, FIXED_FILES)


def test_ac1_releases_only_on_both_exact_results():
    waits, results, decisions = gate()
    assert C not in waits and results.keys() == POLICIES.keys()
    assert decisions == {C: CorrectionDecision(C, (), SELECTED)}
    exact = verified(A) | verified(B)
    kept, decisions = gate_results(exact)
    assert decisions == {C: CorrectionDecision(C, (), SELECTED)}
    assert kept.keys() == exact.keys() and all(kept[pair] is exact[pair] for pair in exact)


@pytest.mark.parametrize("reason,pairings,gated,consumers,kwargs", MISSING + CIRCULAR + STALE + CONFLICTING)
def test_ac1_gated_relationships_fail_closed(reason, pairings, gated, consumers, kwargs):
    green = verified(A) | verified(B)
    exact = {(consumer, blocker): green[C, blocker] for consumer in consumers for blocker in (A, B)}
    kwargs = {**kwargs, "results": exact | kwargs.get("results", {})}
    diffs = {
        item.prepared.correction: replace(
            DIFF, head_sha=item.correction_head_sha, base_sha=item.prepared.base_sha, files=item.correction_files,
        )
        for item in pairings if item.prepared is not None
    }
    evidence = {(consumer, blocker): EVIDENCE[C, blocker] for consumer, blocker in exact}
    kept, decisions = gate_results(gated=gated, evidence=evidence, pairings=pairings, correction_diffs=diffs, **kwargs)
    assert all(reason in decisions[consumer].reasons for consumer in consumers)
    assert not {consumer for consumer, _ in kept} & set(consumers)
    statuses = {ref: RefStatus(Progress.OPEN) for lines in gated.values() for ref in lines.blocked_by}
    assert set(consumers) & gated.keys() <= blocker_waits(gated, statuses, verified_review_heads=kept).keys()


@pytest.mark.parametrize("enabled", [False, True])
def test_ac1_ordinary_consumers_and_native_relations_unchanged(monkeypatch, enabled):
    def forbidden(*args, **kwargs):
        pytest.fail("the gate must stay offline")

    for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket")):
        monkeypatch.setattr(owner, name, forbidden)
    inputs = dict(GATED), dict(OPEN), dict(POLICIES), dict(EVIDENCE), [PAIR]
    before = copy.deepcopy(inputs)
    native, _ = evaluate_blocker_waits(*inputs[:4], now=NOW)
    waits, _, _ = correction_blocker_waits(*inputs, now=NOW, correction_diffs=DIFFS, enabled=enabled)
    assert inputs == before
    assert {ref: waits.get(ref) for ref in ORDINARY} == {ref: native.get(ref) for ref in ORDINARY}
    assert D not in waits and waits[E].open_blockers == (F,)

    results = {(D, A): verified(A)[C, A], (E, F): rejected(F, "missing-approval")[C, F]} | verified(A)
    before = copy.deepcopy(results)
    kept, _ = gate_results(results, enabled=enabled)
    assert results == before
    assert kept.keys() == {(D, A), (E, F)} and all(kept[pair] is results[pair] for pair in kept)
    with pytest.raises(TypeError):
        kept[C, A] = results[C, A]


@pytest.mark.parametrize("off", [{}, {"enabled": 1}])
def test_ac1_gate_default_off(off):
    waits, results, decisions = correction_blocker_waits(
        GATED, OPEN, POLICIES, EVIDENCE, [PAIR], now=NOW, correction_diffs=DIFFS, **off,
    )
    assert decisions == {C: CorrectionDecision(C, ("correction-disabled",))}
    assert set(waits[C].open_blockers) == {A, B} and D not in waits
    assert results.keys() == {(D, A)}


def refuses(outcome, *reasons):
    waits, results, decisions = outcome
    assert decisions[C] == CorrectionDecision(C, reasons)
    assert C in waits and not any(consumer == C for consumer, _ in results)


@pytest.mark.parametrize("reason,change", [
    ("correction-unpaired", {"pairings": [], "known_corrections": [B]}),
    ("correction-disabled", {"enabled": False}),
    *(("correction-unauthorized", {"pairings": [replace(PAIR, **change)]}) for change in (
        {"private": False}, {"authorized": False}, {"operator": " "},
    )),
    *(("correction-unpaired", {"pairings": [replace(PAIR, correction_files=files)]}) for files in (
        (), None, list(FIXED_FILES), (("src/one.py", "nope"),), FIXED_FILES[:1] * 2, PREPARED.files,
        *(tuple(item for item in files if item[0] == path) for files in (PREPARED.files, FIXED_FILES) for path in FIXED),
    )),
])
def test_ac2_requires_explicit_private_pairing(reason, change):
    refuses(gate(**change), reason)


def amended(part, **changes):
    return lambda proof: replace(proof, **{part: replace(getattr(proof, part), **changes)})


def amended_first(part, **changes):
    def change(proof):
        first, *rest = getattr(getattr(proof, part), part)
        return amended(part, **{part: (replace(first, **changes), *rest)})(proof)
    return change


OLD = ReadEnvelope(read_at=NOW - 301)


@pytest.mark.parametrize("blocker", [A, B])
@pytest.mark.parametrize("reason,change", [
    *(("correction-stale", amended(part, read=OLD)) for part in (
        "tracker", "pull_request", "reviews", "checks", "contract_artifact",
    )),
    *(("correction-unverified", amended_first("reviews", **change)) for change in (
        {"reviewer": "author"}, {"reviewer_family": "build-family"}, {"trusted": False}, {"state": "CHANGES_REQUESTED"},
    )),
    ("correction-stale", amended_first("reviews", head_sha=MOVED)),
    ("correction-unverified", amended("checks", checks=())),
    *(("correction-unverified", amended_first("checks", **change)) for change in (
        {"status": "in_progress", "conclusion": None}, {"conclusion": "skipped"}, {"conclusion": "failure"},
    )),
    ("correction-stale", amended("pull_request", head_sha=MOVED)),
    ("correction-stale", amended("pull_request", base_sha=MOVED)),
    ("correction-unverified", amended("pull_request", base_ref="release")),
    ("correction-unverified", amended("contract_artifact", approved=False)),
    ("correction-unverified", amended("contract_artifact", artifact_id="contract-2")),
    ("correction-stale", amended("contract_artifact", content=b"unapproved\n")),
])
def test_ac2_requires_fresh_independent_full_exact_proof_for_both(blocker, reason, change):
    refuses(gate(evidence=EVIDENCE | {(C, blocker): change(EVIDENCE[C, blocker])}), reason)


@pytest.mark.parametrize("policy,proof", [
    (replace(POLICY_B, required_checks=("ci",)), GOOD_B),
    (replace(POLICY_B, expected_base_ref="release"), amended("pull_request", base_ref="release")(GOOD_B)),
])
def test_ac2_correction_is_held_to_the_originals_checks_and_base(policy, proof):
    policies, evidence = POLICIES | {(C, B): policy}, EVIDENCE | {(C, B): proof}
    assert evaluate_blocker_waits(GATED, OPEN, policies, evidence, now=NOW)[1][C, B].satisfied
    refuses(gate(policies=policies, evidence=evidence), "correction-unverified")


@pytest.mark.parametrize("blocker", [A, B])
@pytest.mark.parametrize("policy_change", [
    {"mode": "merged"}, {"authorized": False}, {"state_mapping": None},
    {"state_mapping": replace(POLICY.state_mapping, trusted=False)}, {"expected_pr_number": 43},
    {"expected_source_sha": None}, {"expected_base_sha": None}, {"expected_base_ref": " "},
    {"required_checks": ()}, {"required_checks": ("ci", "lint", " ")}, {"expected_artifact_id": None}, None,
])
def test_ac2_requires_an_exact_policy_behind_each_result(blocker, policy_change):
    policy = POLICY if blocker == A else POLICY_B
    change = {"reason_code": "missing-approval"} if policy_change is None else {
        "verified_policy": replace(policy, **policy_change),
    }
    kept, decisions = gate_results(verified(A) | verified(B) | verified(blocker, **change))
    assert not kept and decisions[C] == CorrectionDecision(C, ("correction-unverified",))


INHERITED = "correction-inherited-approval"


@pytest.mark.parametrize("statuses", [OPEN, _all_done(GATED)])
@pytest.mark.parametrize("reasons,change", [
    ((INHERITED,), {"policies": POLICIES | {(C, B): POLICY}}),
    ((INHERITED,), {"policies": POLICIES | {(C, B): replace(POLICY_B, expected_pr_number=42)}}),
    ((INHERITED,), {"policies": POLICIES | {(C, A): POLICY_B}}),
    ((INHERITED,), {"policies": POLICIES | {(C, A): replace(POLICY, expected_pr_number=77)}}),
    (("correction-stale", INHERITED), {"evidence": EVIDENCE | {(C, B): replace(GOOD_B, reviews=GOOD.reviews)}}),
    (("correction-stale", INHERITED), {"policies": POLICIES | {(C, B): replace(POLICY_B, expected_source_sha=PR.head_sha)}}),
    (("correction-stale", INHERITED), {"policies": {(C, B): replace(POLICY_B, expected_source_sha=PR.head_sha)}}),
    (("correction-stale", INHERITED), {"policies": POLICIES | {(C, A): replace(POLICY, expected_source_sha=HEAD)}}),
    (("correction-stale", INHERITED), {"pairings": [replace(PAIR, correction_head_sha=PR.head_sha)]}),
])
def test_ac2_a_approval_never_counts_for_b(reasons, change, statuses):
    refuses(gate(statuses=statuses, **change), *reasons)


@pytest.mark.parametrize("results", [
    verified(B, pr_number=42), verified(B, verified_policy=POLICY), verified(A, pr_number=77),
    verified(A, verified_policy=POLICY_B), {(C, B): verified(A)[C, A]}, {(C, A): verified(B)[C, B]},
])
def test_ac2_a_result_never_counts_for_b(results):
    kept, decisions = gate_results(verified(A) | verified(B) | results)
    assert not kept and INHERITED in decisions[C].reasons and decisions[C].selected is None


def test_ac2_an_old_approval_beside_a_fresh_one_does_not_block():
    old = replace(GOOD.reviews.reviews[0], reviewer="earlier")
    both = replace(GOOD_B, reviews=replace(GOOD_B.reviews, reviews=(old, *GOOD_B.reviews.reviews)))
    assert gate(evidence=EVIDENCE | {(C, B): both})[2][C].selected == SELECTED


ON_A = GOOD.reviews.reviews[0]
ON_B = GOOD_B.reviews.reviews[0]
EARLIER = replace(ON_A, reviewer="earlier", head_sha=HEAD, submitted_at=ON_A.submitted_at - 1)


def gate_raw(read, **kwargs):
    """Gate results that were evaluated without knowing about the pairing."""
    _, raw = evaluate_blocker_waits(GATED, OPEN, POLICIES, read, now=NOW)
    kept, decisions = gate_results(raw, **{"evidence": read, **kwargs})
    return blocker_waits(GATED, OPEN, verified_review_heads=kept), kept, decisions


def reviewed(on_a, on_b):
    return EVIDENCE | {
        (C, A): replace(GOOD, reviews=replace(GOOD.reviews, reviews=on_a)),
        (C, B): replace(GOOD_B, reviews=replace(GOOD_B.reviews, reviews=on_b)),
    }


@pytest.mark.parametrize("statuses", [OPEN, _all_done(GATED)])
@pytest.mark.parametrize("on_a,on_b", [
    ((EARLIER, ON_A), (EARLIER, ON_A)),
    ((EARLIER, ON_A), (EARLIER,)),
    ((replace(EARLIER, base_sha=None), ON_A), (replace(EARLIER, reviewer=" Earlier"),)),
    ((replace(EARLIER, state="DISMISSED"), ON_A), (EARLIER,)),
    ((EARLIER, ON_A), (replace(EARLIER, state="CHANGES_REQUESTED", submitted_at=EARLIER.submitted_at - 1), EARLIER, ON_B)),
])
def test_ac2_an_approval_given_on_a_for_bs_head_never_counts_for_b(on_a, on_b, statuses):
    evidence = reviewed(on_a, on_b)
    assert evaluate_blocker_waits(GATED, OPEN, POLICIES, evidence, now=NOW)[1][C, B].satisfied
    stale = ("correction-stale",) if ON_A in on_b else ()
    refuses(gate(evidence=evidence, statuses=statuses), *stale, INHERITED)
    refuses(gate_raw(evidence), INHERITED)


def test_ac2_a_change_request_seen_on_both_still_blocks_b():
    objection = replace(EARLIER, state="CHANGES_REQUESTED")
    evidence = reviewed((objection, replace(ON_A, reviewer="earlier")), (objection, ON_B))
    refuses(gate(evidence=evidence), "correction-unverified")


def test_ac2_replayed_approval_is_found_on_another_consumers_read_of_a():
    evidence = reviewed((ON_A,), (EARLIER,))
    evidence[D, A] = replace(GOOD, reviews=replace(GOOD.reviews, reviews=(EARLIER, ON_A)))
    refuses(gate(evidence=evidence), INHERITED)
    refuses(gate_raw(evidence), INHERITED)


def without(edge, evidence=EVIDENCE):
    return {key: proof for key, proof in evidence.items() if key != edge}


REPLAYED = reviewed((EARLIER, ON_A), (EARLIER, ON_A))
OTHER_ARTIFACT = replace(GOOD_B, contract_artifact=replace(GOOD.contract_artifact, head_sha=HEAD))


@pytest.mark.parametrize("on", [EVIDENCE, REPLAYED])
@pytest.mark.parametrize("given", [
    {"evidence": {}}, {"evidence": without((C, B))},
    {"evidence": EVIDENCE | {(C, B): replace(GOOD_B, reviews=replace(GOOD_B.reviews, reviews=()))}},
    {"evidence": EVIDENCE | {(C, B): OTHER_ARTIFACT}},
])
def test_ac2_results_without_the_corrections_own_proof_are_refused(on, given):
    refuses(gate_raw(on, **given), "correction-unverified")


@pytest.mark.parametrize("now", [None, NOW + 10_000])
def test_ac2_results_without_a_current_clock_are_refused(now):
    refuses(gate_raw(EVIDENCE, now=now), "correction-unverified")
    refuses(gate_raw(REPLAYED, now=now), INHERITED)


@pytest.mark.parametrize("lost", [
    None, replace(GOOD, reviews=None), replace(GOOD, reviews=replace(GOOD.reviews, reviews=())),
    replace(GOOD, reviews=replace(GOOD.reviews, read=replace(GOOD.reviews.read, complete=False))),
])
def test_ac2_results_without_the_sources_review_history_are_refused(lost):
    evidence = without((C, A), without((D, A), REPLAYED)) | ({} if lost is None else {(C, A): lost})
    refuses(gate_raw(REPLAYED, evidence=evidence), "correction-unverified")


@pytest.mark.parametrize("on_b", [(EARLIER, ON_A, ON_B), (ON_B,), (replace(EARLIER, submitted_at=ON_A.submitted_at),)])
def test_ac2_bs_own_approval_counts_beside_as_history(on_b):
    _, results, decisions = gate(evidence=reviewed((EARLIER, ON_A), on_b))
    assert decisions[C] == CorrectionDecision(C, (), SELECTED) and results.keys() == POLICIES.keys()
    waits, results, decisions = gate_raw(reviewed((EARLIER, ON_A), on_b))
    assert decisions[C] == CorrectionDecision(C, (), SELECTED) and results.keys() == POLICIES.keys() and C not in waits


def respelled(edge):
    consumer, blocker = edge
    return [(TWIN, blocker), (consumer, replace(blocker, repo="Org/Repo"))]


def both_orders(items):
    return [items, dict(reversed(items.items()))]


OBJECTION = replace(ON_B, state="CHANGES_REQUESTED", submitted_at=NOW - 1)


@pytest.mark.parametrize("edge,change", [
    *(((C, blocker), {"reviews": replace(good.reviews, read=ReadEnvelope(read_at=NOW), reviews=(on, objection))})
      for blocker, good, on, objection in (
          (A, GOOD, ON_A, replace(OBJECTION, head_sha=PR.head_sha)), (B, GOOD_B, ON_B, OBJECTION),
      )),
    *(((C, blocker), {part: None}) for blocker in (A, B) for part in ("pull_request", "reviews", "checks")),
])
def test_ac2_conflicting_reads_of_a_paired_edge_hold_in_either_order(edge, change):
    _, raw = evaluate_blocker_waits(GATED, OPEN, POLICIES, EVIDENCE, now=NOW)
    good = EVIDENCE[edge]
    current = replace(good, **change)
    for twin in respelled(edge):
        for named, other in ((current, good), (good, current)):
            for evidence in both_orders(EVIDENCE | {edge: named, twin: other}):
                kept, decisions = gate_results(raw, evidence=evidence)
                refuses(
                    (blocker_waits(GATED, OPEN, verified_review_heads=kept), kept, decisions), "correction-unverified",
                )
                refuses(gate(evidence=evidence), "correction-unverified")


@pytest.mark.parametrize("edge", [(C, A), (C, B)])
def test_ac2_agreeing_reads_of_a_paired_edge_still_release(edge):
    good = EVIDENCE[edge]
    later = replace(good, reviews=replace(good.reviews, read=ReadEnvelope(read_at=NOW)))
    for twin in respelled(edge):
        for evidence in both_orders(EVIDENCE | {twin: later}):
            for waits, _, decisions in (gate(evidence=evidence), gate_raw(evidence)):
                assert decisions[C] == CorrectionDecision(C, (), SELECTED) and C not in waits


def test_ac2_a_second_spelling_never_hides_an_inherited_approval():
    done = _all_done(GATED)
    for twin in respelled((C, B)):
        for policies in both_orders(POLICIES | {(C, B): POLICY, twin: POLICY_B}):
            refuses(gate(policies=policies, statuses=done), INHERITED)
        for evidence in both_orders(reviewed((EARLIER, ON_A), (EARLIER,)) | {twin: replace(GOOD_B, reviews=None)}):
            refuses(gate(evidence=evidence, statuses=done), INHERITED)


def test_ac2_selects_only_corrected_bytes():
    selected = gate()[2][C].selected
    assert selected == SELECTED and selected.human_reconciliation is True
    assert dict(selected.files) == {path: _sha256(data) for path, data in FIXED.items()} != dict(PREPARED.files)
    shown = repr(selected)
    assert not any(secret in shown for secret in (HEAD, PR.base_sha, DIGEST, "src/one.py"))

    packet = export_packet(generate_synthetic_example("issue-state"), contract="issue-state")
    record = bind_private_record(
        packet, CORRECTED, source_repo=selected.repo, source_revision=selected.head_sha, consumer=C.key,
    )
    assert record.evidence_sha256 == selected.artifact_digest
    check_binding(record, packet, CORRECTED, source_revision=selected.head_sha, consumer=C.key)
    for revision, content in ((PR.head_sha, CORRECTED), (selected.head_sha, ORIGINAL)):
        with pytest.raises(PacketRefused):
            check_binding(record, packet, content, source_revision=revision, consumer=C.key)


OLD_FILES = dict(PREPARED.files)


@pytest.mark.parametrize("files", [
    {**OLD_FILES, "docs/two.md": OTHER_DIGEST}, {**OLD_FILES, "src/new.py": OTHER_DIGEST},
    {**dict(FIXED_FILES), "src/new.py": OTHER_DIGEST},
])
def test_ac2_declared_files_must_be_the_corrections_own(files):
    files = tuple(sorted(files.items()))
    declared = {"pairings": [replace(PAIR, correction_files=files)]}
    refuses(gate(**declared), "correction-stale")
    refuses(gate(**declared, statuses=_all_done(GATED)), "correction-stale")
    kept, decisions = gate_results(verified(A) | verified(B), **declared)
    assert not kept and decisions[C] == CorrectionDecision(C, ("correction-stale",))


@pytest.mark.parametrize("reason,diffs", [
    ("correction-unverified", {}), ("correction-unverified", {A: DIFF}), ("correction-unverified", {B: None}),
    ("correction-unverified", {B: replace(DIFF, complete=False)}), ("correction-unverified", {B: replace(DIFF, complete=1)}),
    ("correction-stale", {B: replace(DIFF, head_sha=PR.head_sha)}), ("correction-stale", {B: replace(DIFF, base_sha=MOVED)}),
    ("correction-stale", {B: replace(DIFF, files=PREPARED.files)}), ("correction-stale", {B: replace(DIFF, files=None)}),
    ("correction-stale", {B: DIFF, replace(B, repo="Org/Repo"): replace(DIFF, files=PREPARED.files)}),
])
def test_ac2_selection_needs_a_complete_diff_at_the_corrections_revision(reason, diffs):
    refuses(gate(correction_diffs=diffs), reason)


def test_ac2_a_correction_may_add_a_file_and_list_files_in_any_order():
    files = (("src/new.py", OTHER_DIGEST), *reversed(FIXED_FILES))
    _, _, decisions = gate(
        pairings=[replace(PAIR, correction_files=files)],
        correction_diffs={replace(B, repo="Org/Repo"): replace(DIFF, files=files[::-1])},
    )
    assert decisions[C] == CorrectionDecision(C, (), replace(SELECTED, files=tuple(sorted(files))))
    assert not any(secret in repr(DIFF) for secret in (HEAD, PR.base_sha, "src/one.py"))


LINEAR_B = Ref("linear", "org/repo", "TEAM-9")
FORWARD = PAIR, POLICY, POLICY_B
REVERSE = (
    pair(source=B, correction=LINEAR_B, branch="factory/team-9-fix"),
    replace(POLICY, dependency=B), replace(POLICY_B, dependency=LINEAR_B),
)


@pytest.mark.parametrize("pairing,policy_a,policy_b", [FORWARD, REVERSE])
def test_ac2_no_inherited_approval_across_trackers(pairing, policy_a, policy_b):
    source, correction = pairing.prepared.source, pairing.prepared.correction
    edges = (C, source), (C, correction)
    policies = dict(zip(edges, (policy_a, policy_b)))
    inputs = {
        "gated": blocked(C, source, correction), "pairings": [pairing], "policies": policies,
        "evidence": dict(zip(edges, (GOOD, GOOD_B))), "statuses": _all_done(blocked(C, source, correction)),
        "correction_diffs": {correction: DIFF},
    }
    _, results, decisions = gate(**inputs)
    assert decisions[C] == CorrectionDecision(C, (), replace(SELECTED, correction=correction))

    def twin(ref):
        return replace(ref, tracker="github" if ref.tracker == "linear" else "linear", repo="Org/Repo", key=ref.key.lower())

    for edge in edges:
        elsewhere = replace(policies[edge], dependency=twin(edge[1]))
        refuses(gate(**inputs | {"policies": policies | {edge: elsewhere}}), INHERITED)
        for other in ((C, twin(edge[1])), (twin(C), edge[1])):
            for given in (results | {other: results[edge]}, {**results, other: results[edge], edge: None}):
                given = {key: value for key, value in given.items() if value is not None}
                kept, refused = gate_results(
                    given, gated=inputs["gated"], evidence=inputs["evidence"], pairings=[pairing],
                    correction_diffs={correction: DIFF},
                )
                assert refused[C] == CorrectionDecision(C, (INHERITED,))
                assert not any(consumer == C for consumer, _ in kept)


@pytest.mark.parametrize("change", [
    {}, {"evidence": ONLY_A}, {"policies": POLICIES | {(C, B): POLICY}}, {"enabled": False},
])
def test_ac2_separate_unblocked_example_keeps_semantics(change):
    free, done = gh(30), gh(31)
    gated = GATED | blocked(free) | blocked(done, gh(32))
    inputs = {"gated": gated, "statuses": OPEN | {gh(32): RefStatus(Progress.DONE)}, **change}
    waits, results, decisions = gate(**inputs)
    native, verified_edges = evaluate_blocker_waits(
        gated, inputs["statuses"], change.get("policies", POLICIES), change.get("evidence", EVIDENCE), now=NOW,
    )
    assert decisions.keys() == {C}
    assert {ref: wait for ref, wait in waits.items() if ref != C} == {ref: wait for ref, wait in native.items() if ref != C}
    assert not {free, done, D} & waits.keys()
    assert results[D, A] == verified_edges[D, A] and results[D, A].satisfied


TEN, ELEVEN, TWELVE, ORDINARY_TEN = (Ref("linear", "org/repo", f"TEAM-{number}") for number in (10, 11, 12, 13))
PIN_B = replace(lifecycle.POLICY, dependency=LINEAR_B, expected_pr_number=77, expected_source_sha=HEAD)
PIN_POLICIES = {(TEN, A): lifecycle.POLICY, (TEN, LINEAR_B): PIN_B}
PIN_PAIR = pair(
    TEN, prepared=replace(PREPARED, source_artifact_digest=lifecycle.DIGEST),
    correction=LINEAR_B, branch="factory/team-9-fix",
)
STALE_READ, PARTNER = "provider-unavailable", "paired-pin-stale"
SECRETS = (
    PR.head_sha, PR.base_sha, HEAD, MOVED, lifecycle.OTHER, DIGEST, lifecycle.DIGEST, "src/one.py", "secret-operator",
)


def at_correction(proof):
    proof = lifecycle.approved_at(HEAD)(proof)
    artifact = replace(proof.contract_artifact, content=CORRECTED, approved_digest=DIGEST)
    return replace(proof, pull_request=replace(proof.pull_request, number=77), contract_artifact=artifact)


class PairedIntake(lifecycle.Intake):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.changes, self.reads_before_changes, self.diff = {}, 0, DIFF

    def read(self, edge, policy):
        proof = super().read(edge, policy)
        proof = at_correction(proof) if edge[1] == LINEAR_B else proof
        if edge[1] in self.changes and len(self.reads) > self.reads_before_changes:
            return self.changes[edge[1]](proof)
        return proof

    def native(self):
        return {
            Ref("linear", "org/repo", made.key): GateLines(frozenset(
                Ref("linear", "org/repo", key) for key, _ in made.blocked_by
            )) for made in self.linear.issues
        }

    def gated_pins(self, policies=PIN_POLICIES, pairings=(PIN_PAIR,), **kwargs):
        kwargs = {"enabled": True, **kwargs}
        return correction_pins(
            VerifiedPins(policies, self.read), pairings, native=self.native, clock=lambda: self.now[0],
            correction_diffs=lambda ref: self.diff, **kwargs,
        )

    def history(self, key="TEAM-10"):
        pins, events = self.pins()
        return {
            pin["blocker"]: (pin["state"], [
                tuple(event[5:]) for event in events if event[2:4] == (key, pin["blocker"])
            ]) for pin in pins if pin["ticket_id"] == key
        }


class PairedConsumer(lifecycle.PinnedConsumer):
    def __init__(self, tmp_path, *others, reviewed=False, fed=("TEAM-10",), **pins):
        self.intake = intake = PairedIntake(tmp_path, lifecycle.consumer("TEAM-10", "TEAM-7", "TEAM-9"), *others)
        self.feeder = intake.feeder(intake.gated_pins(**pins))
        assert [ref.ticket_id for ref in self.feeder.feed_once().fed] == list(fed)
        self.actions = lifecycle.FakeReviewActions()
        self.dispatcher = Dispatcher(
            intake.db, intake.queue, log=intake.logs.append,
            trusted_logins={**lifecycle.TRUSTED_LOGINS, "linear": {"linear:max-linear-id": {"grok-bot"}}},
            review_actions=self.actions, grok_delivery=lifecycle.FakeGrokDelivery(), feeder=self.feeder,
        )
        self.factory = replace(lifecycle.factory_config(ship="handoff"), hold=None, base_branch="dev")
        self.approve = lifecycle.comment(
            "approve-1", lifecycle.VERDICT.format(round=1, head=lifecycle.CONSUMER_HEAD, verdict="APPROVE", risk="high"),
            author="codex-login", created_at=NOW + 20,
        )
        for key in fed:
            self.dispatcher.process(self.ticket_of(key, *(
                replace(post, author=f"linear:{post.author}") for post in intake.linear.posted[f"uuid-{key}"]
            )))
        self.upstream = self.upstream_writes()
        if reviewed:
            self.build_and_review()

    def ticket_of(self, key, *comments):
        branch = lifecycle.consumer(key).branch
        number = next(number for (_, number), pull in self.intake.github.pulls.items() if pull["head"] == branch)
        return replace(self.ticket(*comments), ticket_id=key, pr_number=str(number), git_branch_name=branch)

    def gate_of(self, key):
        return self.dispatcher.holds.gate(self.ticket_of(key, self.approve), self.approve, lifecycle.CONSUMER_HEAD)

    def claim(self, recipient="claude"):
        return claim_checked(self.intake.queue, self.feeder.verified_pins, recipient, log=self.intake.logs.append)

    def claimed(self):
        job = self.claim()
        return job and job.request.ticket_id

    def finish(self, recipient, handoff):
        self.intake.queue.finish(self.claim(recipient).id, owner=recipient, handoff_comment_id=handoff)

    def restart(self):
        self.intake.queue = SQLiteJobQueue(self.intake.db, clock=lambda: self.intake.now[0])


def stamp(intake, blocker, number, head, digest):
    at = intake.now[0]
    with intake.queue.connect() as db:
        stamp_pin(db, VerifiedPin(
            "org/repo", "TEAM-10", blocker, "TEAM-10", "org/repo", number, head, PR.base_sha, digest,
            at, at, at + lifecycle.POLICY.max_read_age_seconds,
        ), at=at)


def both(state, *events):
    return {blocker: (state, list(events)) for blocker in ("TEAM-7", "TEAM-9")}


def objected(proof):
    (review,) = proof.reviews.reviews
    objection = replace(review, reviewer="human", state="CHANGES_REQUESTED")
    return replace(proof, reviews=replace(proof.reviews, reviews=(review, objection)))


def inherited(proof):
    (review,) = proof.reviews.reviews
    return replace(proof, reviews=replace(proof.reviews, reviews=(replace(review, head_sha=PR.head_sha),)))


FED, REFRESHED = ("intake", "fresh", None), ("recheck", "refreshed", None)
PIN_CHANGES = [
    *(pytest.param({"changes": {side: change}}, id=f"{name}-{label}") for name, side in (("a", A), ("b", LINEAR_B))
      for label, change in (
          ("head", lifecycle.moved(head_sha=lifecycle.OTHER)), ("base-sha", lifecycle.moved(base_sha=lifecycle.OTHER)),
          ("base-ref", lifecycle.moved(base_ref="release")), ("approval", lifecycle.without_approval),
          ("objection", objected), ("check", lifecycle.failed_ci), ("artifact", lifecycle.reapproved_artifact),
          ("unreadable", lifecycle.unreadable),
      )),
    pytest.param({"changes": {LINEAR_B: inherited}}, id="b-inherits-a"),
    pytest.param({"diff": replace(DIFF, files=PREPARED.files)}, id="b-diff"),
    pytest.param({"diff": None}, id="b-diff-unread"),
]


@pytest.mark.parametrize("change", PIN_CHANGES)
def test_ac3_pin_stages_fail_closed_on_either_side_change(tmp_path, change):
    def apply(intake):
        for name, value in change.items():
            setattr(intake, name, value)

    intake = PairedIntake(tmp_path / "intake", lifecycle.consumer("TEAM-10", "TEAM-7", "TEAM-9"))
    apply(intake)
    assert intake.poll(intake.gated_pins()) == []
    assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-7, TEAM-9")
    assert intake.pins() == ([], []) and intake.linear.posted == {}

    stale = "stale", STALE_READ
    queued = PairedConsumer(tmp_path / "queued")
    assert queued.intake.history() == both("fresh", FED)
    apply(queued.intake)
    queued.poll()
    assert queued.claimed() is None
    assert queued.intake.history() == both("stale", FED, ("recheck", *stale))

    rechecked = PairedConsumer(tmp_path / "rechecked")
    rechecked.poll()
    apply(rechecked.intake)
    rechecked.restart()
    assert rechecked.claimed() is rechecked.claimed() is None
    assert rechecked.intake.history() == both("stale", FED, REFRESHED, ("claim", *stale))

    running = PairedConsumer(tmp_path / "running")
    running.poll()
    assert running.claimed() == "TEAM-10"
    apply(running.intake)
    running.poll()
    assert running.gate() == running.gate() == lifecycle.REFUSED
    assert running.intake.history() == both("stale", FED, REFRESHED, ("recheck", *stale), ("handoff", *stale))

    reviewed = PairedConsumer(tmp_path / "reviewed", reviewed=True)
    apply(reviewed.intake)
    reviewed.assert_refused()
    assert reviewed.intake.history() == both("stale", FED, ("handoff", *stale))

    for seen in (intake, queued.intake, rechecked.intake, running.intake, reviewed.intake):
        text = "\n".join([*seen.logs, seen.published()])
        assert "CorrectionRefused: correction-" in text
        assert not any(secret in text for secret in (*SECRETS, "provider down"))


def test_ac3_unchanged_pair_stays_fresh_through_every_stage(tmp_path):
    run = PairedConsumer(tmp_path, reviewed=True)
    run.poll()
    run.process(run.approve)
    assert (run.handled(), run.actions.handoffs) == ("handed-off", [lifecycle.CONSUMER_HEAD])
    assert run.intake.history() == both("fresh", FED, REFRESHED)


def test_ac3_change_between_the_two_rechecks_refuses_the_claim(tmp_path):
    run = PairedConsumer(tmp_path)
    run.intake.changes = {A: lifecycle.failed_ci}
    run.intake.reads_before_changes = len(run.intake.reads) + 2
    run.poll()
    assert sorted(events[-1] for state, events in run.intake.history().values() if state == "stale") == [
        ("recheck", "stale", PARTNER), ("recheck", "stale", STALE_READ),
    ]
    assert run.claimed() is None


@pytest.mark.parametrize("restarted", [False, True])
def test_ac3_a_paired_claim_needs_its_own_check_of_the_proof(tmp_path, restarted):
    run = PairedConsumer(tmp_path)
    run.poll()
    if restarted:
        run.restart()
    assert run.intake.queue.claim("claude") is None
    assert run.intake.history() == both("fresh", FED, REFRESHED)
    assert run.claimed() == "TEAM-10"
    assert run.intake.history() == both("fresh", FED, REFRESHED)


def test_ac3_a_pin_stamped_while_the_claim_reads_waits_for_the_next_claim(tmp_path):
    run = PairedConsumer(tmp_path)
    reads = len(run.intake.reads)

    def stamping(proof):
        if len(run.intake.reads) == reads + 1:
            stamp(run.intake, "TEAM-7", 42, PR.head_sha, lifecycle.DIGEST)
        return proof

    run.intake.changes = {A: stamping}
    assert run.claimed() is None
    assert {state for state, _ in run.intake.history().values()} == {"fresh"}
    assert run.claimed() == "TEAM-10"


REPLACED = {
    "policies": PIN_POLICIES | {(TEN, LINEAR_B): replace(PIN_B, expected_source_sha=MOVED)},
    "pairings": [replace(PIN_PAIR, correction_head_sha=MOVED)],
}


def replace_correction(run):
    run.intake.changes, run.intake.diff = {LINEAR_B: lifecycle.approved_at(MOVED)}, replace(DIFF, head_sha=MOVED)
    run.feeder.verified_pins = run.intake.gated_pins(**REPLACED)


@pytest.mark.parametrize("stage,check", [
    ("recheck", PairedConsumer.poll), ("claim", PairedConsumer.claimed), ("handoff", PairedConsumer.gate),
])
def test_ac3_a_replaced_correction_invalidates_both_recorded_pins(tmp_path, stage, check):
    run = PairedConsumer(tmp_path)
    replace_correction(run)
    check(run), check(run)
    assert run.intake.history() == {
        "TEAM-7": ("stale", [FED, (stage, "stale", PARTNER)]), "TEAM-9": ("stale", [FED, (stage, "stale", "moved-head")]),
    }
    stamp(run.intake, "TEAM-9", 77, MOVED, DIGEST)
    run.poll()
    assert run.claimed() is None
    stamp(run.intake, "TEAM-7", 42, PR.head_sha, lifecycle.DIGEST)
    assert run.claimed() == "TEAM-10"


@pytest.mark.parametrize("check", [PairedConsumer.poll, PairedConsumer.claimed, PairedConsumer.gate])
def test_ac3_pins_recorded_before_the_pairing_go_stale_together(tmp_path, monkeypatch, check):
    monkeypatch.setattr(PairedIntake, "gated_pins", lambda self: VerifiedPins(PIN_POLICIES, self.read))
    run = PairedConsumer(tmp_path)
    monkeypatch.undo()
    replace_correction(run)
    check(run)
    assert {state for state, _ in run.intake.history().values()} == {"stale"}


def test_ac3_a_pin_that_expires_takes_its_partner_with_it(tmp_path):
    run = PairedConsumer(tmp_path, reviewed=True)
    with run.intake.queue.connect() as db:
        db.execute("UPDATE verified_pins SET fresh_until = ? WHERE blocker = 'TEAM-7'", (run.intake.now[0],))
    assert run.gate() == run.gate() == lifecycle.REFUSED
    assert run.intake.history() == {
        "TEAM-7": ("stale", [FED, ("handoff", "stale", "stale-read")]),
        "TEAM-9": ("stale", [FED, ("handoff", "stale", PARTNER)]),
    }


def rebuilt_unpaired(run):
    run.intake.diff = None
    run.feeder.verified_pins = run.intake.gated_pins(pairings=[])


@pytest.mark.parametrize("stage,check", [
    ("recheck", PairedConsumer.poll), ("claim", PairedConsumer.claimed), ("handoff", PairedConsumer.gate),
])
def test_ac3_a_recorded_pair_needs_a_reader_that_still_pairs_it(tmp_path, stage, check):
    run = PairedConsumer(tmp_path)
    run.poll()
    run.restart()
    rebuilt_unpaired(run)
    check(run), check(run)
    assert run.intake.history() == both("stale", FED, REFRESHED, (stage, "stale", "unauthorized-mode"))
    assert run.claimed() is None


@pytest.mark.parametrize("elapsed,claimed", [(-20, "TEAM-10"), (1, None)])
def test_ac3_a_claim_records_that_a_pair_expired(tmp_path, elapsed, claimed):
    run = PairedConsumer(tmp_path)
    run.poll()
    run.intake.now[0] += lifecycle.POLICY.max_read_age_seconds + elapsed
    run.restart()
    if claimed:
        assert run.claimed() == claimed
        return
    run.intake.changes = {LINEAR_B: lifecycle.without_approval}
    assert run.claimed() is run.claimed() is None
    expired = both("stale", FED, REFRESHED, ("claim", "stale", "stale-read"))
    assert run.intake.history() == expired
    run.intake.changes = {}
    run.poll()
    assert run.claimed() is None and run.intake.history() == expired


def test_ac3_a_poll_never_extends_a_pair_that_expired(tmp_path):
    run = PairedConsumer(tmp_path)
    run.intake.now[0] += lifecycle.POLICY.max_read_age_seconds + 1
    assert run.intake.queue.claim("claude") is None
    run.poll()
    assert run.intake.history() == both("stale", FED, ("recheck", "stale", "stale-read"))


@pytest.mark.parametrize("polled", [False, True])
def test_ac3_a_new_decision_on_a_replaced_correction_ends_the_old_partner(tmp_path, polled):
    run = PairedConsumer(tmp_path)
    run.poll()
    run.intake.now[0] += 10
    replace_correction(run)
    stamp(run.intake, "TEAM-9", 77, MOVED, DIGEST)
    run.restart()
    if polled:
        run.poll()
    assert run.claimed() is None
    assert run.intake.history()["TEAM-7"] == ("stale", [FED, REFRESHED, ("intake", "stale", PARTNER)])
    stamp(run.intake, "TEAM-7", 42, PR.head_sha, lifecycle.DIGEST)
    assert run.claimed() == "TEAM-10"


@pytest.mark.parametrize("check", [PairedConsumer.poll, PairedConsumer.claimed, PairedConsumer.gate])
@pytest.mark.parametrize("open_blocker", ["TEAM-7", "TEAM-9"])
def test_ac3_a_pair_with_one_completed_side_still_records_both_decisions(tmp_path, monkeypatch, open_blocker, check):
    relations = tuple((key, "started" if key == open_blocker else "completed") for key in ("TEAM-7", "TEAM-9"))
    made = lifecycle.consumer
    monkeypatch.setattr(lifecycle, "consumer", lambda key, *blockers: replace(made(key, *blockers), blocked_by=relations))
    run = PairedConsumer(tmp_path / "replaced")
    assert run.intake.history() == both("fresh", FED)
    replace_correction(run)
    check(run)
    assert {state for state, _ in run.intake.history().values()} == {"stale"}
    assert run.claimed() is None
    assert PairedConsumer(tmp_path / "unchanged").claimed() == "TEAM-10"


def test_ac3_a_retried_feed_renews_both_decisions_of_a_replaced_correction(tmp_path, monkeypatch):
    intake = PairedIntake(tmp_path, lifecycle.consumer("TEAM-10", "TEAM-7", "TEAM-9"))
    with monkeypatch.context() as patch:
        patch.setattr(intake.linear, "post_linear_comment", raising)
        assert intake.poll(intake.gated_pins()) == []
    assert intake.history() == both("fresh", FED)
    intake.changes, intake.diff = {LINEAR_B: lifecycle.approved_at(MOVED)}, replace(DIFF, head_sha=MOVED)
    assert intake.poll(intake.gated_pins(**REPLACED)) == ["TEAM-10"]
    assert intake.history() == {
        "TEAM-7": ("fresh", [FED, ("intake", "stale", PARTNER), FED]),
        "TEAM-9": ("fresh", [FED, ("intake", "stale", "replaced-decision"), FED]),
    }


def test_ac3_a_pair_with_an_unrecorded_side_is_refused(tmp_path):
    run = PairedConsumer(tmp_path)
    with run.intake.queue.connect() as db:
        db.execute("DELETE FROM verified_pins WHERE blocker = 'TEAM-9'")
    assert run.claimed() is None
    assert run.intake.history() == {"TEAM-7": ("stale", [FED, ("claim", "stale", "unauthorized-mode")])}


def test_ac3_one_new_decision_before_the_pairing_does_not_cover_the_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(PairedIntake, "gated_pins", lambda self: VerifiedPins(PIN_POLICIES, self.read))
    run = PairedConsumer(tmp_path)
    monkeypatch.undo()
    stamp(run.intake, "TEAM-9", 77, MOVED, DIGEST)
    replace_correction(run)
    assert run.claimed() is None
    assert {state for state, _ in run.intake.history().values()} == {"stale"}
    stamp(run.intake, "TEAM-7", 42, PR.head_sha, lifecycle.DIGEST)
    stamp(run.intake, "TEAM-9", 77, MOVED, DIGEST)
    assert run.claimed() == "TEAM-10"


@pytest.mark.parametrize("tick", [0, 1])
@pytest.mark.parametrize("head", [HEAD, MOVED])
@pytest.mark.parametrize("check", [PairedConsumer.poll, PairedConsumer.claimed, PairedConsumer.gate])
def test_ac3_a_check_covers_only_the_decision_it_read(tmp_path, check, head, tick):
    run = PairedConsumer(tmp_path, reviewed=check is PairedConsumer.gate)
    intake, native, stamped = run.intake, run.intake.native, []

    def stamping():
        if not stamped:
            intake.now[0] += tick
            stamp(intake, "TEAM-9", 77, head, DIGEST)
            stamped.append(intake.history()["TEAM-9"])
        return native()

    intake.native = stamping
    run.feeder.verified_pins = intake.gated_pins()
    outcome = check(run)
    assert stamped and intake.history()["TEAM-9"] == stamped[0]
    if check is not PairedConsumer.poll:
        assert outcome == (None if check is PairedConsumer.claimed else lifecycle.REFUSED)


def test_ac3_a_stamp_between_the_check_and_the_claim_refuses_it(tmp_path, monkeypatch):
    run = PairedConsumer(tmp_path)
    claim = SQLiteJobQueue.claim

    def stamped_first(queue, *args, **kwargs):
        monkeypatch.undo()
        stamp(run.intake, "TEAM-9", 77, HEAD, DIGEST)
        return claim(queue, *args, **kwargs)

    monkeypatch.setattr(SQLiteJobQueue, "claim", stamped_first)
    assert run.claimed() is None
    assert run.claimed() == "TEAM-10"


@pytest.mark.parametrize("fed,pins", [
    (["TEAM-10"], {}), (["TEAM-10"], {"pairings": [replace(PIN_PAIR, authorized=False)], "enabled": False}),
    ([], {"pairings": [replace(PIN_PAIR, authorized=False)]}),
    ([], {"pairings": (), "known_corrections": [LINEAR_B]}),
    ([], {"pairings": [PIN_PAIR, replace(PIN_PAIR, operator="someone-else")]}),
])
def test_ac3_intake_holds_an_invalid_pairing_after_native_completion(tmp_path, fed, pins):
    relations = (("TEAM-7", "started"), ("TEAM-9", "started"))
    ordinary = lifecycle.consumer("TEAM-13", "TEAM-7")
    intake = PairedIntake(tmp_path, lifecycle.consumer("TEAM-10", "TEAM-7", "TEAM-9"), ordinary)
    intake.changes = {A: lifecycle.unreadable}
    port = intake.gated_pins(**pins)
    assert intake.poll(port) == []
    done = tuple((key, "completed") for key, _ in relations)
    intake.linear.issues = [replace(intake.linear.issues[0], blocked_by=done), replace(ordinary, blocked_by=done[:1])]
    assert intake.poll(port) == [*fed, "TEAM-13"] and intake.pins() == ([], [])
    if not fed:
        assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on its paired correction")
        assert intake.poll(port) == [] and "uuid-TEAM-10" not in intake.linear.posted


@pytest.mark.parametrize("blocked_by", [(), (("TEAM-7", "completed"),)])
def test_ac3_intake_holds_a_paired_consumer_that_lost_a_blocker_relation(tmp_path, blocked_by):
    intake = PairedIntake(tmp_path, replace(lifecycle.consumer("TEAM-10"), blocked_by=blocked_by))
    assert intake.poll(intake.gated_pins()) == []
    assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on its paired correction")


@pytest.mark.parametrize("completed", [False, True])
def test_ac3_one_consumers_history_exposes_an_inherited_approval_to_another(tmp_path, completed):
    def replayed(proof):
        (on_b,) = proof.reviews.reviews
        return replace(proof, reviews=replace(proof.reviews, reviews=(replace(on_b, reviewer="earlier"),)))

    class SharedHistory(PairedIntake):
        def read(self, edge, policy):
            proof = super().read(edge, policy)
            if edge != (ELEVEN, A):
                return proof
            earlier = replace(proof.reviews.reviews[0], reviewer="earlier", head_sha=HEAD)
            return replace(proof, reviews=replace(proof.reviews, reviews=(earlier, *proof.reviews.reviews)))

    state = "completed" if completed else "started"
    intake = SharedHistory(tmp_path, *(
        replace(lifecycle.consumer(key), blocked_by=(("TEAM-7", state), ("TEAM-9", state))) for key in ("TEAM-10", "TEAM-11")
    ))
    intake.changes = {LINEAR_B: replayed}
    port = intake.gated_pins(
        policies={(ref, blocker): policy for ref in (TEN, ELEVEN) for (_, blocker), policy in PIN_POLICIES.items()},
        pairings=[PIN_PAIR, replace(PIN_PAIR, consumer=ELEVEN)],
    )
    assert intake.poll(port) == [] and intake.pins() == ([], [])
    intake.changes = {}
    assert intake.poll(port) == ["TEAM-10", "TEAM-11"]


def test_ac3_restart_requires_new_decision(tmp_path):
    run = PairedConsumer(tmp_path)
    intake = run.intake
    intake.changes = {LINEAR_B: lifecycle.approved_at(MOVED)}
    intake.now[0] += lifecycle.POLICY.max_read_age_seconds + 1
    run.restart()
    assert run.claimed() is None

    def polled(*args, **kwargs):
        run.feeder = intake.feeder(intake.gated_pins(*args, **kwargs))
        run.poll()

    refused = both("stale", FED, ("claim", "stale", "stale-read"))
    assert intake.history() == refused
    polled()

    def assert_still_refused():
        with intake.queue.connect() as db:
            assert not any(refresh_pin(
                db, "org/repo", "TEAM-10", blocker, checked_at=intake.now[0], fresh_until=intake.now[0] + 300,
            ) for blocker in refused)
        assert intake.history() == refused and run.claimed() is None

    assert_still_refused()
    changed, intake.changes = intake.changes, {}
    polled()
    assert_still_refused()

    intake.changes, intake.diff = changed, replace(DIFF, head_sha=MOVED)
    polled(**REPLACED)
    assert_still_refused()

    stamp(intake, "TEAM-7", 42, PR.head_sha, lifecycle.DIGEST)
    polled(**REPLACED)
    assert intake.history() == {**refused, "TEAM-7": ("fresh", [*refused["TEAM-7"][1], FED, REFRESHED])}
    assert run.claimed() is None

    stamp(intake, "TEAM-9", 77, MOVED, DIGEST)
    polled(**REPLACED)
    assert intake.history() == {
        "TEAM-7": ("fresh", [*refused["TEAM-7"][1], FED, REFRESHED, REFRESHED]),
        "TEAM-9": ("fresh", [*refused["TEAM-9"][1], FED, REFRESHED]),
    }
    assert run.claimed() == "TEAM-10"


def test_ac3_two_consumers_duplicate_signals_unrelated_blocker(tmp_path):
    paired = TEN, ELEVEN, TWELVE
    pins = {
        "policies": {(ref, blocker): policy for ref in paired for (_, blocker), policy in PIN_POLICIES.items()}
        | {(ORDINARY_TEN, A): lifecycle.POLICY},
        "pairings": [PIN_PAIR, PIN_PAIR, *(replace(PIN_PAIR, consumer=ref) for ref in (ELEVEN, TWELVE))],
    }
    others = [
        lifecycle.consumer("TEAM-11", "TEAM-7", "TEAM-9"), lifecycle.consumer("TEAM-12", "TEAM-7", "TEAM-9", "TEAM-8"),
        lifecycle.consumer("TEAM-13", "TEAM-7"),
    ]
    off = PairedConsumer(tmp_path / "off", *others, fed=["TEAM-13"], enabled=False, **pins)
    assert off.intake.reads == [(ORDINARY_TEN, A)]
    assert off.intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-7, TEAM-9")

    run = PairedConsumer(tmp_path / "on", *others, fed=["TEAM-10", "TEAM-11", "TEAM-13"], **pins)
    intake = run.intake
    run.poll()
    run.poll()
    fresh = both("fresh", FED, REFRESHED, REFRESHED)
    assert intake.history("TEAM-10") == intake.history("TEAM-11") == fresh
    assert intake.history("TEAM-12") == {}
    assert intake.state("TEAM-12") == ("waiting-blocked", "waiting on TEAM-8")

    intake.changes = {LINEAR_B: lifecycle.moved(head_sha=lifecycle.OTHER)}
    run.poll()
    run.poll()
    assert [run.claimed(), run.claimed()] == ["TEAM-13", None]
    for key in ("TEAM-10", "TEAM-11"):
        assert [run.gate_of(key), run.gate_of(key)] == [lifecycle.REFUSED] * 2
        assert intake.history(key) == both(
            "stale", FED, REFRESHED, REFRESHED, ("recheck", "stale", STALE_READ), ("handoff", "stale", STALE_READ),
        )
    assert intake.history("TEAM-13") == {"TEAM-7": ("fresh", [FED, *[REFRESHED] * 4])}
    assert intake.history("TEAM-12") == {}

    intake.changes = {}
    intake.linear.issues[2] = replace(others[1], blocked_by=(
        ("TEAM-7", "started"), ("TEAM-9", "started"), ("TEAM-8", "completed"),
    ))
    assert [ref.ticket_id for ref in run.feeder.feed_once().fed] == ["TEAM-12"]
    assert intake.history("TEAM-12") == both("fresh", FED)
    assert intake.history("TEAM-10")["TEAM-9"][0] == "stale"


def reader(*, policies=POLICIES, evidence=EVIDENCE, pairings=(PAIR,), reads=None, **kwargs):
    def read(edge, policy):
        if reads is not None:
            reads.append(edge)
        return evidence[edge]

    kwargs = {"native": GATED, "clock": lambda: NOW, "correction_diffs": DIFFS, "enabled": True, **kwargs}
    return correction_pins(VerifiedPins(policies, read), pairings, **kwargs)


def raising(*args):
    raise RuntimeError("secret-operator")


def test_ac3_reader_returns_each_edges_own_evidence_from_mappings_or_callables():
    policies, native, diffs = dict(POLICIES), dict(GATED), dict(DIFFS)
    for given in ({"native": native, "correction_diffs": diffs}, {"native": lambda: GATED, "correction_diffs": DIFFS.get}):
        pins = reader(policies=policies, **given)
        policies.clear(), native.clear(), diffs.clear()
        assert isinstance(pins, VerifiedPins) and pins.policies == POLICIES
        assert {edge: pins.read_evidence(edge, policy) for edge, policy in POLICIES.items()} == EVIDENCE
        policies.update(POLICIES)


@pytest.mark.parametrize("reason,change", [
    ("correction-disabled", {"enabled": 1}),
    ("correction-unpaired", {"native": raising}), ("correction-unpaired", {"native": lambda: None}),
    ("correction-unpaired", {"pairings": (), "known_corrections": [B]}),
    ("correction-unpaired", {"native": ORDINARY, "pairings": (), "known_corrections": [B]}),
    ("correction-blocker-missing", {"native": ORDINARY}),
    ("correction-unauthorized", {"pairings": [replace(PAIR, authorized=False)]}),
    ("correction-conflict", {"pairings": [PAIR, pair(C2, correction_pr=78)]}),
])
def test_ac3_reader_refuses_a_bad_relationship_before_any_read(reason, change):
    reads = []
    pins = reader(reads=reads, **change)
    for blocker in (A, B):
        with pytest.raises(CorrectionRefused, match=f"^{reason}$"):
            pins.read_evidence((C, blocker), POLICIES[C, blocker])
    assert reads == []


@pytest.mark.parametrize("reason,change", [
    ("correction-stale", {"clock": lambda: float("nan")}), ("correction-stale", {"clock": lambda: True}),
    ("correction-stale", {"correction_diffs": lambda ref: replace(DIFF, head_sha=MOVED)}),
    ("correction-unverified", {"correction_diffs": raising}), ("correction-unverified", {"correction_diffs": {}}),
    ("correction-stale", {"clock": lambda: NOW + 301}),
    ("correction-unverified", {"evidence": without((C, A))}), ("correction-unverified", {"evidence": without((C, B))}),
    ("correction-unverified", {"evidence": EVIDENCE | {(C, A): None}}),
    ("correction-unverified", {"policies": {(C, B): POLICY_B}}),
    ("correction-inherited-approval", {"evidence": REPLAYED | {(C, B): replace(
        GOOD_B, reviews=replace(GOOD_B.reviews, reviews=(EARLIER,)),
    )}}),
])
def test_ac3_reader_refuses_both_edges_without_current_proof_of_each(reason, change):
    pins = reader(**change)
    for blocker in (A, B):
        with pytest.raises(CorrectionRefused, match=f"^{reason}$"):
            pins.read_evidence((C, blocker), POLICIES[C, blocker])
    assert pins.read_evidence((D, A), POLICY) is GOOD


@pytest.mark.parametrize("reason,on_a", [
    (INHERITED, replace(GOOD, reviews=replace(GOOD.reviews, reviews=(EARLIER, ON_A)))),
    ("correction-unverified", replace(GOOD, reviews=None)),
    ("correction-unverified", replace(GOOD, reviews=replace(GOOD.reviews, read=replace(GOOD.reviews.read, complete=False)))),
    ("correction-unverified", None),
])
def test_ac3_reader_needs_every_enrolled_read_of_the_sources_reviews(reason, on_a):
    replayed = reviewed((ON_A,), (EARLIER,))
    evidence = replayed | {(D, A): on_a}
    pins = reader(evidence=evidence)
    for blocker in (A, B):
        with pytest.raises(CorrectionRefused, match=f"^{reason}$"):
            pins.read_evidence((C, blocker), POLICIES[C, blocker])
    assert pins.read_evidence((D, A), POLICY) is on_a


def test_ac3_reader_refuses_a_policy_it_was_not_given():
    with pytest.raises(CorrectionRefused, match="^correction-unverified$"):
        reader().read_evidence((C, A), replace(POLICY, max_read_age_seconds=10**6))


def test_ac3_reader_covers_other_spellings_and_trackers_of_a_paired_consumer():
    respelled_c = replace(C, repo="Org/Repo")
    pins = reader(
        policies={(respelled_c, blocker): POLICIES[C, blocker] for blocker in (A, B)},
        evidence={(respelled_c, blocker): EVIDENCE[C, blocker] for blocker in (A, B)},
        native={respelled_c: GATED[C]},
    )
    assert pins.read_evidence((respelled_c, B), POLICY_B) == GOOD_B
    twin = replace(C, tracker="linear")
    pins = reader(policies=POLICIES | {(twin, A): POLICY}, evidence=EVIDENCE | {(twin, A): GOOD})
    with pytest.raises(CorrectionRefused, match="^correction-unpaired$"):
        pins.read_evidence((twin, A), POLICY)


def test_ac3_reader_holds_the_pair_apart_from_another_enrolled_blocker():
    policies = POLICIES | {(C, F): replace(POLICY, dependency=F)}
    pins = reader(policies=policies, native=GATED | blocked(C, A, B, F))
    assert pins.read_evidence((C, A), POLICY) == GOOD
    with pytest.raises(CorrectionRefused, match="^correction-unverified$"):
        pins.read_evidence((C, F), policies[C, F])


@pytest.mark.parametrize("change", [
    {"native": None}, {"clock": NOW}, {"correction_diffs": None}, {"pairings": None}, {"pairings": [None]},
    {"policies": None},
])
def test_ac3_reader_refuses_an_unusable_input_when_made(change):
    with pytest.raises(CorrectionRefused, match="^correction-unpaired$"):
        reader(**change)


PREVIEW_STATUSES = {A: RefStatus(Progress.OPEN), B: RefStatus(Progress.OPEN)}
PREVIEW_ACTIONS = get_args(IntakeAction)


def _corrected_side(
    base_side, *, pairing=None, b_policy=POLICY_B, b_evidence=GOOD_B, diff=DIFF, record_revision=HEAD, **side_changes,
):
    record = bind_private_record(
        coordination.PACKET, coordination.EVIDENCE,
        source_repo=PR.repo, source_revision=record_revision, consumer=side_consumer_id(base_side.consumer),
    )
    correction = SideCorrection(pairing or pair(base_side.consumer), b_policy, b_evidence, diff)
    return replace(base_side, record=record, correction=correction, **side_changes)


def _corrected_pair(linear=None, github=None, *, blocker=A, authorized=True, corrections_enabled=True):
    return ReleasePair(
        linear or _corrected_side(coordination.LINEAR), github or _corrected_side(coordination.GITHUB),
        blocker, authorized=authorized, corrections_enabled=corrections_enabled,
    )


def _preview(pair_obj=None, *, statuses=PREVIEW_STATUSES):
    return preview_release(pair_obj or _corrected_pair(), statuses=statuses, now=NOW)


def _other_approval(proof):
    first = proof.reviews.reviews[0]
    second = replace(first, reviewer="second-trusted-reviewer", submitted_at=first.submitted_at + 1)
    return replace(proof, reviews=replace(proof.reviews, reviews=(first, second)))


def test_ac3_preview_ready_only_on_both_exact_pins():
    ready = _preview()
    assert (ready.linear.status, ready.linear.reasons) == ("ready", ())
    assert (ready.github.status, ready.github.reasons) == ("ready", ())

    replayed_a = replace(GOOD, reviews=replace(GOOD.reviews, reviews=(EARLIER, ON_A)))
    replayed_b = replace(GOOD_B, reviews=replace(GOOD_B.reviews, reviews=(EARLIER,)))
    for tracker, base_side in (("linear", coordination.LINEAR), ("github", coordination.GITHUB)):
        other = "github" if tracker == "linear" else "linear"
        bound_to_a = _preview(_corrected_pair(**{tracker: _corrected_side(base_side, record_revision=PR.head_sha)}))
        assert getattr(bound_to_a, tracker).reasons == ("binding-refused",)
        assert getattr(bound_to_a, other).status == "ready"

        for expected_code, changed in (
            ("correction-unverified", _corrected_side(base_side, b_evidence=None)),
            ("correction-unverified", _corrected_side(base_side, b_policy=None)),
            ("correction-unverified", _corrected_side(base_side, diff=None)),
            ("correction-inherited-approval", _corrected_side(base_side, b_policy=replace(POLICY_B, expected_pr_number=42))),
            ("correction-inherited-approval", _corrected_side(base_side, b_policy=POLICY)),
            ("correction-inherited-approval", _corrected_side(base_side, dependency_evidence=replayed_a, b_evidence=replayed_b)),
        ):
            waits = _preview(_corrected_pair(**{tracker: changed}))
            side_preview = getattr(waits, tracker)
            assert side_preview.status == "waits" and {expected_code, "pin-missing"} <= set(side_preview.reasons)
            assert getattr(waits, other).status == "ready"

    gh_a = gh(7)
    gh_policy_a, gh_prepared = replace(POLICY, dependency=gh_a), replace(PREPARED, source=gh_a, correction=B)
    gh_sides = {
        name: _corrected_side(base, pairing=replace(PAIR, consumer=base.consumer, prepared=gh_prepared), policy=gh_policy_a)
        for name, base in (("linear", coordination.LINEAR), ("github", coordination.GITHUB))
    }
    cross = preview_release(
        ReleasePair(**gh_sides, blocker=gh_a, authorized=True, corrections_enabled=True),
        statuses={gh_a: RefStatus(Progress.OPEN), B: RefStatus(Progress.OPEN)}, now=NOW,
    )
    assert (cross.linear.status, cross.linear.reasons, cross.github.status, cross.github.reasons) == (
        "ready", (), "ready", (),
    )


def test_ac3_preview_default_off():
    default_pair = ReleasePair(_corrected_side(coordination.LINEAR), _corrected_side(coordination.GITHUB), A, True)
    assert default_pair.corrections_enabled is False
    for flag in (False, 1):
        shown = _preview(_corrected_pair(corrections_enabled=flag))
        for side_preview in (shown.linear, shown.github):
            assert side_preview.status == "waits"
            assert {"correction-disabled", "blocker-open", "pin-missing"} <= set(side_preview.reasons)

    untrusted = _corrected_side(
        coordination.LINEAR, receipt=replace(coordination.LINEAR.receipt, applied_by="intruder-sentinel"),
    )
    shown_native = _preview(_corrected_pair(linear=untrusted, corrections_enabled=False))
    assert {"correction-disabled", "untrusted-actor"} <= set(shown_native.linear.reasons)

    ordinary_default = coordination.preview()
    for flag in (False, True):
        ordinary = preview_release(
            ReleasePair(coordination.LINEAR, coordination.GITHUB, A, authorized=True, corrections_enabled=flag),
            statuses=coordination.STATUSES, now=NOW,
        )
        assert ordinary == ordinary_default and ordinary.fingerprint == ordinary_default.fingerprint


def _edit_github(pair_obj, **changes):
    return replace(pair_obj, github=replace(pair_obj.github, **changes))


def _edit_corr(pair_obj, **changes):
    return _edit_github(pair_obj, correction=replace(pair_obj.github.correction, **changes))


PREVIEW_MUTATIONS = [
    pytest.param(lambda p: _edit_github(p, policy=replace(POLICY, expected_source_sha=MOVED)), "changed-since-preview", False, id="a-pin-moves"),
    pytest.param(lambda p: _edit_github(p, dependency_evidence=_other_approval(GOOD)), "changed-since-preview", True, id="a-approval-changes"),
    pytest.param(lambda p: _edit_corr(p, dependency_evidence=_other_approval(GOOD_B)), "changed-since-preview", True, id="b-approval-changes-still-satisfied"),
    pytest.param(
        lambda p: _edit_corr(p, dependency_evidence=replace(
            GOOD_B, checks=replace(GOOD_B.checks, checks=(
                *GOOD_B.checks.checks, CheckSnapshot("extra-lint", "completed", "success", HEAD, PR.base_sha),
            )),
        )),
        "changed-since-preview", True, id="b-evidence-changes",
    ),
    pytest.param(lambda p: _edit_corr(p, diff=replace(DIFF, head_sha=MOVED)), "changed-since-preview", False, id="b-diff-head-moves"),
    pytest.param(lambda p: _edit_github(p, factory=replace(p.github.factory, base_branch="release")), "changed-since-preview", True, id="base-changes"),
    pytest.param(lambda p: _edit_corr(p, pairing=replace(p.github.correction.pairing, operator="other-operator")), "changed-since-preview", True, id="pairing-changes"),
    pytest.param(lambda p: replace(p, corrections_enabled=False), "preview-mismatch", False, id="flag-toggles"),
]


@pytest.mark.parametrize("mutate,expected,still_ready", PREVIEW_MUTATIONS)
def test_ac3_preview_change_before_intake_refuses(mutate, expected, still_ready):
    initial = _corrected_pair()
    shown = _preview(initial)
    fresh = mutate(initial)
    assert (_preview(fresh).github.status == "ready") is still_ready
    port = coordination.RecordingPort()
    result = intake_side(fresh, "github", "open_draft_pr", preview=shown, statuses=PREVIEW_STATUSES, now=NOW, port=port)
    assert result.status == "refused" and expected in result.reasons and port.requests == []


def test_ac3_preview_restart_needs_operator_and_keeps_ledger():
    initial = _corrected_pair()
    shown = _preview(initial)
    port, ledger, native = coordination.FakePort(), coordination.FakeLedger(), coordination.FakeNative()
    first = submit_side(
        initial, "github", "open_draft_pr", preview=shown, statuses=PREVIEW_STATUSES, now=NOW,
        port=port, ledger=ledger, native=native,
    )
    assert first.decision == "applied" and len(port.requests) == 1
    saved_entries = dict(ledger.entries)

    rebuilt = _corrected_pair(github=_corrected_side(coordination.GITHUB, b_evidence=_other_approval(GOOD_B)))
    rebuilt_preview = _preview(rebuilt)
    assert rebuilt_preview.github.status == "ready" and rebuilt_preview.github.fingerprint != shown.github.fingerprint
    for action in PREVIEW_ACTIONS:
        rec = reconcile_side(rebuilt, "github", action, statuses=PREVIEW_STATUSES, now=NOW, ledger=ledger, native=native)
        sub = submit_side(
            rebuilt, "github", action, preview=rebuilt_preview, statuses=PREVIEW_STATUSES, now=NOW,
            port=port, ledger=ledger, native=native,
        )
        assert rec.decision == sub.decision == "needs_operator" and rec.operator_required and sub.operator_required
    assert ledger.entries == saved_entries and len(port.requests) == 1

    fresh_port, fresh_ledger = coordination.FakePort(), coordination.FakeLedger()
    resubmitted = submit_side(
        rebuilt, "github", "open_draft_pr", preview=rebuilt_preview, statuses=PREVIEW_STATUSES, now=NOW,
        port=fresh_port, ledger=fresh_ledger, native=native,
    )
    assert resubmitted.decision == "applied" and len(fresh_port.requests) == 1


def test_ac3_preview_duplicate_signals_and_unrelated_blocker():
    pair_obj = _corrected_pair()
    shown = _preview(pair_obj)
    port, ledger, native = coordination.FakePort(), coordination.FakeLedger(), coordination.FakeNative()
    for tracker in ("linear", "github"):
        decisions = [
            submit_side(
                pair_obj, tracker, "open_draft_pr", preview=shown, statuses=PREVIEW_STATUSES, now=NOW,
                port=port, ledger=ledger, native=native,
            ).decision for _ in range(2)
        ]
        assert decisions == ["applied", "suppress_duplicate"]
    assert len(port.requests) == 2

    unrelated = Ref("github", "private-sentinel/upstream", "1")
    blocked_github = _corrected_side(
        coordination.GITHUB, receipt=replace(coordination.GITHUB.receipt, body="Blocked by private-sentinel/upstream#1"),
    )
    blocked_linear = _corrected_side(
        coordination.LINEAR, receipt=replace(coordination.LINEAR.receipt, blocked_by=((A.key, "started"),)),
    )
    shown_blocked = _preview(
        _corrected_pair(linear=blocked_linear, github=blocked_github),
        statuses={**PREVIEW_STATUSES, unrelated: RefStatus(Progress.OPEN)},
    )
    assert (shown_blocked.linear.status, shown_blocked.linear.reasons) == ("ready", ())
    assert (shown_blocked.github.status, shown_blocked.github.reasons) == ("waits", ("blocker-open",))


def _reread_evidence(proof, *, read_at, updated_at=None):
    read = ReadEnvelope(read_at=read_at)
    pr_updates = {"read": read} if updated_at is None else {"read": read, "updated_at": updated_at}
    return replace(
        proof,
        tracker=replace(proof.tracker, read=read),
        pull_request=replace(proof.pull_request, **pr_updates),
        reviews=replace(proof.reviews, read=read),
        checks=replace(proof.checks, read=read),
        contract_artifact=replace(proof.contract_artifact, read=read),
    )


def _reread_pair(pair_obj, *, read_at, updated_at=None):
    def reread_side(side):
        return replace(
            side,
            dependency_evidence=_reread_evidence(side.dependency_evidence, read_at=read_at, updated_at=updated_at),
            correction=replace(
                side.correction,
                dependency_evidence=_reread_evidence(
                    side.correction.dependency_evidence, read_at=read_at, updated_at=updated_at,
                ),
            ),
        )

    return replace(pair_obj, linear=reread_side(pair_obj.linear), github=reread_side(pair_obj.github))


def test_ac3_preview_reread_unchanged_evidence_suppresses_duplicates_and_continues():
    initial = _corrected_pair()
    shown = _preview(initial)
    later = NOW + 400
    reread = _reread_pair(initial, read_at=later, updated_at=later - 10)
    reread_preview = preview_release(reread, statuses=PREVIEW_STATUSES, now=later + 1)
    assert reread_preview == shown

    for tracker in ("linear", "github"):
        intake_port = coordination.RecordingPort()
        applied = intake_side(
            reread, tracker, "open_branch", preview=shown, statuses=PREVIEW_STATUSES, now=later + 1, port=intake_port,
        )
        assert applied.status == "applied" and applied.reasons == () and len(intake_port.requests) == 1

        port, ledger, native = coordination.FakePort(), coordination.FakeLedger(), coordination.FakeNative()
        decisions = [
            submit_side(
                initial, tracker, "open_branch", preview=shown, statuses=PREVIEW_STATUSES, now=NOW,
                port=port, ledger=ledger, native=native,
            ).decision,
            submit_side(
                reread, tracker, "open_branch", preview=shown, statuses=PREVIEW_STATUSES, now=later + 1,
                port=port, ledger=ledger, native=native,
            ).decision,
            submit_side(
                reread, tracker, "open_draft_pr", preview=reread_preview, statuses=PREVIEW_STATUSES, now=later + 1,
                port=port, ledger=ledger, native=native,
            ).decision,
        ]
        assert decisions == ["applied", "suppress_duplicate", "applied"]
        assert [req.action for req in port.requests] == ["open_branch", "open_draft_pr"]

        stale_intake = intake_side(
            initial, tracker, "post_brief", preview=shown, statuses=PREVIEW_STATUSES, now=later + 1,
            port=coordination.RecordingPort(),
        )
        assert stale_intake.status == "refused"
        assert {"changed-since-preview", "correction-stale"} <= set(stale_intake.reasons)
        stale_submit = submit_side(
            initial, tracker, "post_brief", preview=shown, statuses=PREVIEW_STATUSES, now=later + 1,
            port=port, ledger=ledger, native=native,
        )
        assert stale_submit.decision == "needs_operator"

    unparsed_update = _reread_pair(initial, read_at=later, updated_at=later + 5)
    stale_update = preview_release(unparsed_update, statuses=PREVIEW_STATUSES, now=later + 1)
    assert "correction-stale" in stale_update.github.reasons and stale_update.github.status == "waits"


def _alt_corrected_side(base_side, *, correction_ref, pr_number, head_sha, artifact_bytes=b"contract v3\n"):
    digest = _sha256(artifact_bytes)
    alt_policy = replace(
        POLICY_B, dependency=correction_ref, expected_pr_number=pr_number, expected_source_sha=head_sha,
    )
    alt_evidence = replace(
        GOOD_B,
        pull_request=replace(GOOD_B.pull_request, number=pr_number, head_sha=head_sha),
        reviews=replace(GOOD_B.reviews, reviews=tuple(replace(r, head_sha=head_sha) for r in GOOD_B.reviews.reviews)),
        checks=replace(GOOD_B.checks, checks=tuple(replace(c, head_sha=head_sha) for c in GOOD_B.checks.checks)),
        contract_artifact=replace(
            GOOD_B.contract_artifact, head_sha=head_sha, content=artifact_bytes, approved_digest=digest,
        ),
    )
    alt_pairing = pair(
        base_side.consumer, correction=correction_ref, correction_pr=pr_number,
        correction_head_sha=head_sha, correction_artifact_digest=digest,
    )
    alt_diff = replace(DIFF, head_sha=head_sha)
    return _corrected_side(
        base_side, pairing=alt_pairing, b_policy=alt_policy, b_evidence=alt_evidence, diff=alt_diff,
        record_revision=head_sha,
    )


def test_ac3_preview_conflicting_corrections_fail_closed_across_sides():
    statuses = {**PREVIEW_STATUSES, D: RefStatus(Progress.OPEN)}
    same = _corrected_pair()
    same_preview = preview_release(same, statuses=statuses, now=NOW)
    assert (same_preview.linear.status, same_preview.github.status) == ("ready", "ready")
    for tracker in ("linear", "github"):
        port = coordination.RecordingPort()
        res = intake_side(same, tracker, "post_go", preview=same_preview, statuses=statuses, now=NOW, port=port)
        assert res.status == "applied" and len(port.requests) == 1

    conflicts = (
        ("two-corrections-of-a", _alt_corrected_side(coordination.GITHUB, correction_ref=D, pr_number=78, head_sha=MOVED)),
        ("one-correction-two-heads", _alt_corrected_side(coordination.GITHUB, correction_ref=B, pr_number=77, head_sha=MOVED)),
    )
    for label, alt_github in conflicts:
        conflicting = _corrected_pair(github=alt_github)
        shown = preview_release(conflicting, statuses=statuses, now=NOW)
        for tracker in ("linear", "github"):
            side_preview = getattr(shown, tracker)
            assert side_preview.status == "waits", label
            assert {"correction-conflict", "pin-missing"} <= set(side_preview.reasons), label
            for preview_used, extra_code in ((shown, "preview-waits"), (same_preview, "changed-since-preview")):
                port = coordination.RecordingPort()
                refused = intake_side(
                    conflicting, tracker, "post_go", preview=preview_used, statuses=statuses, now=NOW, port=port,
                )
                assert refused.status == "refused" and port.requests == [], label
                assert {extra_code, "correction-conflict"} <= set(refused.reasons), label

        port, ledger, native = coordination.FakePort(), coordination.FakeLedger(), coordination.FakeNative()
        first = submit_side(
            same, "linear", "open_branch", preview=same_preview, statuses=statuses, now=NOW,
            port=port, ledger=ledger, native=native,
        )
        assert first.decision == "applied"
        saved_entries = dict(ledger.entries)
        rec = reconcile_side(
            conflicting, "linear", "open_draft_pr", statuses=statuses, now=NOW, ledger=ledger, native=native,
        )
        sub = submit_side(
            conflicting, "linear", "open_draft_pr", preview=shown, statuses=statuses, now=NOW,
            port=port, ledger=ledger, native=native,
        )
        assert rec.decision == sub.decision == "needs_operator", label
        assert "correction-conflict" in rec.reasons and "correction-conflict" in sub.reasons, label
        assert ledger.entries == saved_entries and len(port.requests) == 1, label

    for healthy_tracker, broken_tracker, broken_base, healthy_base in (
        ("linear", "github", coordination.GITHUB, coordination.LINEAR),
        ("github", "linear", coordination.LINEAR, coordination.GITHUB),
    ):
        broken_pairing = pair(broken_base.consumer)
        broken_variants = (
            replace(broken_base, correction=None),
            replace(broken_base, correction="not-a-side-correction"),
            replace(broken_base, correction=SideCorrection(None, POLICY_B, GOOD_B, DIFF)),
            _corrected_side(broken_base, pairing=replace(broken_pairing, consumer=None)),
            _corrected_side(broken_base, pairing=replace(broken_pairing, consumer=gh(0))),
            _corrected_side(broken_base, pairing=replace(broken_pairing, consumer=healthy_base.consumer)),
            _corrected_side(broken_base, pairing=replace(broken_pairing, prepared=None)),
            _corrected_side(broken_base, pairing=replace(broken_pairing, correction_pr=0)),
            _corrected_side(broken_base, pairing=replace(broken_pairing, correction_head_sha="not-a-sha")),
            _corrected_side(broken_base, pairing=replace(broken_pairing, correction_files=())),
            _corrected_side(broken_base, pairing=replace(broken_pairing, authorized=False)),
        )
        for variant in broken_variants:
            pair_obj = _corrected_pair(**{broken_tracker: variant})
            shown = preview_release(pair_obj, statuses=statuses, now=NOW)
            healthy_preview = getattr(shown, healthy_tracker)
            assert healthy_preview.status == "ready" and healthy_preview.reasons == ()
            port = coordination.RecordingPort()
            applied = intake_side(
                pair_obj, healthy_tracker, "post_go", preview=shown, statuses=statuses, now=NOW, port=port,
            )
            assert applied.status == "applied" and len(port.requests) == 1
            if variant.correction is not None:
                assert getattr(shown, broken_tracker).status == "waits"


def test_ac3_preview_renders_only_closed_codes():
    assert CORRECTION_GATE_REASONS <= PREVIEW_REASON_CODES
    replayed_a = replace(GOOD, reviews=replace(GOOD.reviews, reviews=(EARLIER, ON_A)))
    replayed_b = replace(GOOD_B, reviews=replace(GOOD_B.reviews, reviews=(EARLIER,)))
    cases = (
        _corrected_pair(corrections_enabled=False),
        _corrected_pair(linear=_corrected_side(coordination.LINEAR, b_evidence=None)),
        _corrected_pair(github=_corrected_side(coordination.GITHUB, diff=replace(DIFF, head_sha=MOVED))),
        _corrected_pair(github=_corrected_side(coordination.GITHUB, dependency_evidence=replayed_a, b_evidence=replayed_b)),
        _corrected_pair(linear=_corrected_side(coordination.LINEAR, record_revision=PR.head_sha)),
    )
    for pair_obj in cases:
        shown = _preview(pair_obj)
        text = render_preview(shown)
        assert set(shown.linear.reasons) <= PREVIEW_REASON_CODES and set(shown.github.reasons) <= PREVIEW_REASON_CODES
        leaks = (
            *SECRETS, PR.repo, coordination.LINEAR_REPO, coordination.GITHUB_REPO,
            shown.fingerprint, shown.linear.fingerprint, shown.github.fingerprint,
        )
        for surface in (
            text, repr(shown), repr(shown.linear), repr(shown.github),
            repr(pair_obj), repr(pair_obj.linear), repr(pair_obj.linear.correction),
        ):
            assert not [secret for secret in leaks if secret.lower() in surface.lower()]


def test_correction_gate_not_wired_live():
    root = Path(__file__).resolve().parents[1]
    files = [*(root / "lib").rglob("*.py"), *(path for path in (root / "bin").rglob("*") if path.is_file())]
    mentions = {
        path.relative_to(root).as_posix() for path in files
        if any(name in path.read_text(errors="ignore") for name in (
            "correction_gate", "check_relationships", "correction_pins",
        ))
    }
    assert mentions == {"lib/correction_gate.py", "lib/release_coordination.py"}
