import copy
import socket
import subprocess
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.correction_input import (
    CORRECTION_REASON_CODES, AllowedFile, CorrectionAuthorization, CorrectionBinding,
    CorrectionRejection, bind_correction,
)
from lib.feeder_gates import Ref
from lib.verified_dependency import evaluate_verified_dependency, verify_review_target
from tests.test_verified_dependency import DIGEST, GOOD, NOW, POLICY, PR, TRACKER

FIRST = AllowedFile("src/one.py", "sha256:" + "1" * 64)
SECOND = AllowedFile("docs/two.md", "sha256:" + "2" * 64)
CORRECTION = Ref("github", "org/repo", "9")
REQUEST = CorrectionAuthorization(
    CORRECTION, "factory/issue-9", POLICY.dependency, "Org/Repo", PR.head_sha,
    PR.base_sha, DIGEST, (FIRST, SECOND), operator="operator",
)
AUTH = replace(REQUEST, private=True, authorized=True)
VERIFIED = evaluate_verified_dependency(POLICY, GOOD, now=NOW)


@pytest.mark.parametrize("correction,branch", [
    (CORRECTION, "factory/issue-9"),
    (Ref("linear", "Org/Repo", "TEAM-9"), "user/team-9-fix"),
])
def test_ac1_binds_authorized_correction_to_verified_source(correction, branch):
    auth = replace(AUTH, correction=correction, correction_branch=branch)
    binding = bind_correction(auth, POLICY, VERIFIED, enabled=True)
    assert isinstance(binding, CorrectionBinding)
    assert binding.correction == correction and binding.correction_branch == branch
    assert binding.source == POLICY.dependency and binding.repo == "org/repo"
    assert binding.source_head_sha == PR.head_sha and binding.base_sha == PR.base_sha
    assert binding.source_artifact_digest == DIGEST
    assert binding.allowlisted_paths == frozenset({FIRST.path, SECOND.path})
    assert binding.blob_digests == {FIRST.path: FIRST.blob_digest, SECOND.path: SECOND.blob_digest}
    assert not any(hasattr(binding, name) for name in ("satisfied", "eligible", "review_credit", "approved", "merge"))
    with pytest.raises(FrozenInstanceError):
        binding.base_sha = "c" * 40
    with pytest.raises(TypeError):
        binding.blob_digests[FIRST.path] = SECOND.blob_digest


def test_ac1_default_off():
    assert bind_correction(AUTH, POLICY, VERIFIED).reason_code == "correction-disabled"
    assert bind_correction(AUTH, POLICY, VERIFIED, enabled=1).reason_code == "correction-disabled"
    assert bind_correction(REQUEST, POLICY, VERIFIED, enabled=True).reason_code == "unauthorized-correction"


def case(reason, *, policy=POLICY, decision=VERIFIED, **changes):
    return reason, replace(AUTH, **changes), policy, decision


OTHER = replace(POLICY, dependency=replace(POLICY.dependency, key="TEAM-8"))
FOREIGN = replace(POLICY, dependency=replace(AUTH.source, repo="org/other"), expected_pr_repo="org/other")
FOREIGN_EVIDENCE = replace(GOOD, pull_request=replace(GOOD.pull_request, repo="org/other"))
CASES = [
    ("unauthorized-correction", None, POLICY, VERIFIED),
    *(case("unauthorized-correction", **change) for change in (
        {"private": False}, {"authorized": False}, {"private": 1}, {"authorized": 1},
        {"operator": " "}, {"operator": None},
    )),
    case("unverified-source", policy=None),
    case("unverified-source", policy=replace(POLICY, authorized=1)),
    case("unverified-source", policy=replace(POLICY, mode="merged")),
    case("unverified-source", decision=None),
    case("unverified-source", decision=SimpleNamespace(**vars(VERIFIED))),
    case("unverified-source", decision=replace(VERIFIED, satisfied=1)),
    case("unverified-source", decision=replace(VERIFIED, mode="merged")),
    case("unverified-source", policy=replace(POLICY, required_checks=("extra",))),
    case("unverified-source", decision=replace(VERIFIED, verified_policy=None)),
    case("unverified-source", decision=replace(VERIFIED, reason_code="missing-approval")),
    case("unverified-source", decision=replace(VERIFIED, pr_number=43)),
    case("source-mismatch", source=None),
    case("source-mismatch", source=OTHER.dependency),
    case("source-mismatch", correction=replace(AUTH.source, key="team-7")),
    case("source-mismatch", correction=Ref("linear", AUTH.repo, "9")),
    case("source-mismatch", correction=Ref("github", AUTH.repo, "09")),
    case("source-mismatch", policy=replace(POLICY, dependency=None)),
    case("repo-mismatch", repo=None),
    case("repo-mismatch", repo="org/other"),
    case("repo-mismatch", correction=replace(CORRECTION, repo="org/other")),
    case("repo-mismatch", source=replace(AUTH.source, repo="org/other")),
    case("repo-mismatch", policy=replace(POLICY, expected_pr_repo=None)),
    case("repo-mismatch", policy=replace(POLICY, dependency=replace(AUTH.source, repo="org/other"))),
    case("invalid-sha", base_sha=None),
    case("invalid-sha", source_head_sha="a" * 7),
    case("invalid-sha", policy=replace(POLICY, expected_base_sha="B" * 40)),
    case("invalid-sha", decision=replace(VERIFIED, source_sha=1)),
    case("head-mismatch", source_head_sha="c" * 40),
    case("head-mismatch", policy=replace(POLICY, expected_source_sha="c" * 40)),
    case("head-mismatch", decision=replace(VERIFIED, source_sha="c" * 40)),
    case("base-mismatch", base_sha="c" * 40),
    case("base-mismatch", policy=replace(POLICY, expected_base_sha="c" * 40)),
    case("base-mismatch", decision=replace(VERIFIED, base_sha="c" * 40)),
    case("artifact-digest-mismatch", decision=verify_review_target(POLICY, TRACKER, PR, now=NOW)),
    case("artifact-digest-mismatch", source_artifact_digest=FIRST.blob_digest),
    case("artifact-digest-mismatch", source_artifact_digest=None),
    case("artifact-digest-mismatch", decision=replace(VERIFIED, artifact_digest=DIGEST.upper())),
    case("invalid-branch", correction=replace(CORRECTION, key="8")),
    case("invalid-branch", correction=Ref("linear", AUTH.repo, "TEAM-9"), correction_branch="user/team-8-team-9"),
    *(case("invalid-branch", correction_branch=value) for value in (None, "", "factory/issue-8", "refs/issue-9")),
    *(case("invalid-allowlist", files=value) for value in (
        None, (), [FIRST], (None,), (FIRST, replace(SECOND, path=FIRST.path)),
        (replace(FIRST, path=""),), (replace(FIRST, path="  "),),
    )),
    *(case("invalid-allowlist", files=(replace(FIRST, blob_digest=value),)) for value in (
        None, "", "a" * 64, "sha256:" + "A" * 64, DIGEST[:-1], "sha256:" + "g" * 64,
    )),
]


@pytest.mark.parametrize("reason,auth,policy,decision", CASES)
def test_ac1_rejects_missing_changed_or_mismatched_inputs(reason, auth, policy, decision):
    result = bind_correction(auth, policy, decision, enabled=True)
    assert isinstance(result, CorrectionRejection) and result.reason_code == reason


@pytest.mark.parametrize("policy,evidence", [(OTHER, GOOD), (FOREIGN, FOREIGN_EVIDENCE)])
def test_ac1_rejects_verified_decision_for_another_source(policy, evidence):
    decision = evaluate_verified_dependency(policy, evidence, now=NOW)
    assert decision.satisfied
    assert bind_correction(AUTH, POLICY, decision, enabled=True).reason_code == "unverified-source"


def test_ac1_closed_reasons():
    assert CORRECTION_REASON_CODES == {"correction-disabled", *(row[0] for row in CASES)}


def test_ac1_private_reason_redacted():
    detail = "ghp_" + "x" * 36 + " https://example.org/path operator@example.org"
    result = bind_correction(replace(AUTH, correction_branch=detail), POLICY, VERIFIED, enabled=True)
    assert result.private_reason and all(part not in result.private_reason for part in detail.split())


def test_ac1_offline_and_no_side_effects(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("binding must stay offline")

    for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket")):
        monkeypatch.setattr(owner, name, forbidden)
    inputs = AUTH, POLICY, VERIFIED
    before = copy.deepcopy(inputs)
    assert isinstance(bind_correction(*inputs, enabled=True), CorrectionBinding)
    assert inputs == before


def test_ac1_not_wired_live():
    root = Path(__file__).resolve().parents[1]
    files = [*(root / "lib").rglob("*.py"), *(path for path in (root / "bin").rglob("*") if path.is_file())]
    mentions = {
        path.relative_to(root).as_posix() for path in files
        if any(name in path.read_text(errors="ignore") for name in ("correction_input", "bind_correction"))
    }
    assert mentions == {"lib/correction_input.py"}
