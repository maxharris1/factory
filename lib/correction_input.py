import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, get_args

from lib.feeder.runner import validate_linear_branch
from lib.feeder_gates import Ref
from lib.project_identity import InvalidRepoError, normalize_repo
from lib.redact import redact
from lib.verified_dependency import VerifiedDependencyPolicy, VerifiedDependencyResult, is_full_sha, is_sha256_digest

CorrectionReasonCode = Literal[
    "correction-disabled", "unauthorized-correction", "unverified-source", "source-mismatch",
    "repo-mismatch", "invalid-sha", "head-mismatch", "base-mismatch", "artifact-digest-mismatch",
    "invalid-branch", "invalid-allowlist",
]
CORRECTION_REASON_CODES = frozenset(get_args(CorrectionReasonCode))


@dataclass(frozen=True)
class AllowedFile:
    path: str
    blob_digest: str


@dataclass(frozen=True)
class CorrectionAuthorization:
    correction: Ref
    correction_branch: str
    source: Ref
    repo: str
    source_head_sha: str
    base_sha: str
    source_artifact_digest: str
    files: tuple[AllowedFile, ...]
    operator: str
    private: bool = False
    authorized: bool = False


@dataclass(frozen=True)
class CorrectionBinding:
    correction: Ref
    correction_branch: str
    source: Ref
    repo: str
    source_head_sha: str
    base_sha: str
    source_artifact_digest: str
    files: tuple[AllowedFile, ...]

    @property
    def allowlisted_paths(self) -> frozenset[str]:
        return frozenset(item.path for item in self.files)

    @property
    def blob_digests(self) -> Mapping[str, str]:
        return MappingProxyType({item.path: item.blob_digest for item in self.files})


@dataclass(frozen=True)
class CorrectionRejection:
    reason_code: CorrectionReasonCode
    private_reason: str


def _reject(code: CorrectionReasonCode, reason: str) -> CorrectionRejection:
    return CorrectionRejection(code, redact(reason))


def _valid_ticket(ref: Ref) -> bool:
    if not isinstance(ref, Ref) or not isinstance(ref.key, str):
        return False
    if ref.tracker == "github":
        return re.fullmatch(r"[1-9][0-9]*", ref.key) is not None
    return ref.tracker == "linear" and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,9}-[1-9][0-9]*", ref.key) is not None


def _valid_files(files: tuple[AllowedFile, ...]) -> bool:
    if type(files) is not tuple or not files:
        return False
    paths = set()
    for item in files:
        if (
            not isinstance(item, AllowedFile) or not isinstance(item.path, str) or not item.path.strip()
            or item.path in paths or not is_sha256_digest(item.blob_digest)
        ):
            return False
        paths.add(item.path)
    return True


def bind_correction(
    authorization: CorrectionAuthorization,
    policy: VerifiedDependencyPolicy,
    decision: VerifiedDependencyResult,
    *,
    enabled: bool = False,
) -> CorrectionBinding | CorrectionRejection:
    if enabled is not True:
        return _reject("correction-disabled", "Correction preparation is disabled")
    auth = authorization
    if (
        not isinstance(auth, CorrectionAuthorization) or auth.authorized is not True or auth.private is not True
        or not isinstance(auth.operator, str) or not auth.operator.strip()
    ):
        return _reject("unauthorized-correction", "Missing private operator authorization")
    if (
        not isinstance(policy, VerifiedDependencyPolicy) or not isinstance(decision, VerifiedDependencyResult)
        or policy.authorized is not True or decision.satisfied is not True
        or policy.mode != "verified-review-head" or decision.mode != policy.mode
        or decision.reason_code is not None
        or type(decision.pr_number) is not int or type(policy.expected_pr_number) is not int
        or decision.pr_number < 1 or decision.pr_number != policy.expected_pr_number
    ):
        return _reject("unverified-source", "Missing verified review decision for the source PR")

    correction, source, dependency = auth.correction, auth.source, policy.dependency
    if (
        not all(map(_valid_ticket, (correction, source, dependency)))
        or source.tracker != dependency.tracker or source.key.lower() != dependency.key.lower()
        or (correction.tracker == source.tracker and correction.key.lower() == source.key.lower())
    ):
        return _reject("source-mismatch", "Expected a distinct correction and the verified source ticket")
    try:
        repo = normalize_repo(auth.repo)
        repos = (correction.repo, source.repo, dependency.repo, policy.expected_pr_repo)
        if any(value is None or normalize_repo(value) != repo for value in repos):
            return _reject("repo-mismatch", "Correction and source repositories differ")
    except InvalidRepoError:
        return _reject("repo-mismatch", "Invalid correction or source repository")

    heads = (auth.source_head_sha, policy.expected_source_sha, decision.source_sha)
    bases = (auth.base_sha, policy.expected_base_sha, decision.base_sha)
    if not all(map(is_full_sha, heads + bases)):
        return _reject("invalid-sha", "Head and base require full lowercase commit IDs")
    if len(set(heads)) != 1:
        return _reject("head-mismatch", "Verified head differs from the authorized head")
    if len(set(bases)) != 1:
        return _reject("base-mismatch", "Verified base differs from the trusted base")
    if (
        not is_sha256_digest(auth.source_artifact_digest) or not is_sha256_digest(decision.artifact_digest)
        or not hmac.compare_digest(auth.source_artifact_digest, decision.artifact_digest)
    ):
        return _reject("artifact-digest-mismatch", "Missing or mismatched source artifact digest")
    if decision.verified_policy != policy:
        return _reject("unverified-source", "Decision does not cover this source policy")
    if validate_linear_branch(auth.correction_branch, issue_key=correction.key) is not None:
        return _reject("invalid-branch", "Expected a native branch for the correction ticket")
    if not _valid_files(auth.files):
        return _reject("invalid-allowlist", "Expected unique file paths with SHA-256 blob digests")
    return CorrectionBinding(
        correction, auth.correction_branch, source, repo, auth.source_head_sha, auth.base_sha,
        auth.source_artifact_digest, auth.files,
    )
