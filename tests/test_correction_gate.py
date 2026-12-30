import copy
import socket
import subprocess
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from lib.correction_gate import (
    CORRECTION_GATE_REASONS, CorrectionDecision, CorrectionPairing, CorrectionRefused,
    PreparedCorrection, SelectedCorrection, check_relationships,
)
from lib.correction_input import AllowedFile, BaseTree, SourceManifest, plan_correction_files
from lib.feeder_gates import GateLines, Ref
from lib.verified_dependency import VerifiedDependencyResult
from tests.test_correction_input import _bind_for, _entry, _sha256
from tests.test_verified_dependency import POLICY, PR

CONTENT = {"src/one.py": b"ONE = 1\n", "docs/two.md": b"# Two\n"}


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
HEAD, DIGEST, MOVED, OTHER_DIGEST = "d" * 40, "sha256:" + "d" * 64, "e" * 40, "sha256:" + "e" * 64
PAIR = CorrectionPairing(C, PREPARED, 77, HEAD, DIGEST, "secret-operator", private=True, authorized=True)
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
        verified_policy=POLICY,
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


def test_correction_gate_not_wired_live():
    root = Path(__file__).resolve().parents[1]
    files = [*(root / "lib").rglob("*.py"), *(path for path in (root / "bin").rglob("*") if path.is_file())]
    mentions = {
        path.relative_to(root).as_posix() for path in files
        if any(name in path.read_text(errors="ignore") for name in ("correction_gate", "check_relationships"))
    }
    assert mentions == {"lib/correction_gate.py"}
