import hashlib
import hmac
import re
import unicodedata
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
    "invalid-branch", "invalid-allowlist", "invalid-binding", "incomplete-manifest",
    "manifest-mismatch", "unsafe-path", "metadata-path", "path-collision",
    "unsupported-entry", "not-text", "blob-digest-mismatch",
]
CORRECTION_REASON_CODES = frozenset(get_args(CorrectionReasonCode))
_METADATA_NAMES = frozenset({".git", ".gitmodules", ".gitattributes", ".gitignore"})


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


@dataclass(frozen=True)
class SourceEntry:
    path: str
    status: str
    mode: str
    size: int
    content: bytes | None
    complete: bool = False


@dataclass(frozen=True)
class SourceManifest:
    head_sha: str
    base_sha: str
    entries: tuple[SourceEntry, ...]
    complete: bool = False


@dataclass(frozen=True)
class BaseTree:
    sha: str
    entries: Mapping[str, str]
    complete: bool = False


@dataclass(frozen=True)
class PlannedFile:
    path: str
    content: bytes
    digest: str


@dataclass(frozen=True)
class CorrectionFilePlan:
    branch: str
    base_sha: str
    source_sha: str
    files: tuple[PlannedFile, ...]


def _path_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _dir_ancestors(path: str) -> tuple[tuple[str, str], ...]:
    parts = path.split("/")
    return tuple((_path_key(prefix), prefix) for prefix in ("/".join(parts[:idx]) for idx in range(1, len(parts))))


def _path_issue(path: str) -> Literal["unsafe-path", "metadata-path"] | None:
    if not path or path.startswith("/") or "\\" in path or any(unicodedata.category(c) == "Cc" for c in path):
        return "unsafe-path"
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "unsafe-path"
    if any(_path_key(part) in _METADATA_NAMES for part in parts):
        return "metadata-path"
    return None


def _valid_binding(binding: object) -> bool:
    return (
        isinstance(binding, CorrectionBinding)
        and is_full_sha(binding.source_head_sha) and is_full_sha(binding.base_sha)
        and isinstance(binding.correction_branch, str) and bool(binding.correction_branch.strip())
        and type(binding.files) is tuple and bool(binding.files)
        and all(
            isinstance(f, AllowedFile) and isinstance(f.path, str) and is_sha256_digest(f.blob_digest)
            for f in binding.files
        )
        and len(binding.allowlisted_paths) == len(binding.files)
    )


def plan_correction_files(
    binding: CorrectionBinding,
    manifest: SourceManifest,
    base_tree: BaseTree,
    *,
    enabled: bool = False,
) -> CorrectionFilePlan | CorrectionRejection:
    if enabled is not True:
        return _reject("correction-disabled", "Correction preparation is disabled")
    if not _valid_binding(binding):
        return _reject("invalid-binding", "Expected a verified correction binding")
    if (
        not isinstance(manifest, SourceManifest) or manifest.complete is not True or type(manifest.entries) is not tuple
        or not isinstance(base_tree, BaseTree) or base_tree.complete is not True
        or not isinstance(base_tree.entries, Mapping)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in base_tree.entries.items())
    ):
        return _reject("incomplete-manifest", "Source manifest or base tree is incomplete")

    entries: list[tuple[SourceEntry, bytes]] = []
    for entry in manifest.entries:
        if (
            not isinstance(entry, SourceEntry) or entry.complete is not True
            or type(entry.content) is not bytes or type(entry.size) is not int
            or entry.size < 0 or len(entry.content) != entry.size
        ):
            return _reject("incomplete-manifest", "Manifest entry is incomplete or truncated")
        entries.append((entry, entry.content))

    if (
        manifest.head_sha != binding.source_head_sha
        or manifest.base_sha != binding.base_sha
        or base_tree.sha != binding.base_sha
    ):
        return _reject("manifest-mismatch", "Manifest or base tree commit does not match binding")
    if not all(isinstance(entry.path, str) for entry, _ in entries):
        return _reject("manifest-mismatch", "Manifest contains a non-string path")
    manifest_paths = [entry.path for entry, _ in entries]
    if len(set(manifest_paths)) != len(manifest_paths) or set(manifest_paths) != binding.allowlisted_paths:
        return _reject("manifest-mismatch", "Manifest paths do not match the allowlist exactly")

    issues = [(entry.path, _path_issue(entry.path)) for entry, _ in entries]
    for code, msg in (
        ("unsafe-path", "Unsafe path in manifest"),
        ("metadata-path", "Git metadata path is not allowed"),
    ):
        for path, issue in issues:
            if issue == code:
                return _reject(code, f"{msg}: {path}")

    for entry, _ in entries:
        if entry.status != "added" or entry.mode != "100644":
            return _reject("unsupported-entry", f"Only added 100644 files are allowed: {entry.path}")

    for entry, content in entries:
        if b"\x00" in content:
            return _reject("not-text", f"NUL byte found in {entry.path}")
        try:
            content.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return _reject("not-text", f"Non-UTF-8 content in {entry.path}")

    expected_digests = binding.blob_digests
    planned: list[PlannedFile] = []
    for entry, content in entries:
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        if not hmac.compare_digest(digest, expected_digests[entry.path]):
            return _reject("blob-digest-mismatch", f"Blob digest mismatch for {entry.path}")
        planned.append(PlannedFile(entry.path, content, digest))

    base_keys = {_path_key(path) for path in base_tree.entries}
    base_dirs: dict[str, set[str]] = {}
    for path in base_tree.entries:
        for anc_key, anc_raw in _dir_ancestors(path):
            base_dirs.setdefault(anc_key, set()).add(anc_raw)
    seen_keys: set[str] = set()
    seen_dirs: dict[str, str] = {}
    for item in planned:
        key = _path_key(item.path)
        ancs = _dir_ancestors(item.path)
        if (
            key in base_keys or key in base_dirs
            or key in seen_keys or key in seen_dirs
            or any(
                anc_key in base_keys or anc_key in seen_keys
                or (anc_key in base_dirs and base_dirs[anc_key] != {anc_raw})
                or (anc_key in seen_dirs and seen_dirs[anc_key] != anc_raw)
                for anc_key, anc_raw in ancs
            )
        ):
            return _reject("path-collision", f"Planned path collides: {item.path}")
        seen_keys.add(key)
        for anc_key, anc_raw in ancs:
            seen_dirs[anc_key] = anc_raw

    return CorrectionFilePlan(
        binding.correction_branch, binding.base_sha, binding.source_head_sha,
        tuple(sorted(planned, key=lambda item: item.path)),
    )
