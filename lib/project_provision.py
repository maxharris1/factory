from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Protocol

from lib.project_identity import ProjectId, ProjectIdentityError, UnknownRepoError, normalize_repo
from lib.project_manifest import ProjectManifest, TrustedSettings
from lib.project_profiles import render_profile
from lib.project_provision_plan import (
    CREATE,
    VISIBILITIES,
    FileAction,
    ProvisionPlan,
    ProvisionRequest,
    RegistrationChange,
    preview,
)
from lib.project_scaffold import _entry


@dataclass(frozen=True)
class ProvisionApproval:
    approver: str
    digest: str


@dataclass(frozen=True)
class ProvisionMarker:
    project_id: ProjectId
    plan_digest: str


@dataclass(frozen=True)
class RemoteRepo:
    repo: str
    repo_id: str
    visibility: str
    marker: ProvisionMarker | None = None


@dataclass(frozen=True)
class RemoteFile:
    content: bytes
    executable: bool


@dataclass(frozen=True)
class StagedRegistration:
    repo: str
    project_id: ProjectId
    plan_digest: str
    changes: tuple[RegistrationChange, ...]


@dataclass(frozen=True)
class ProvisionResult:
    repo_id: str
    branch: str
    seeded: tuple[str, ...]
    labels: tuple[str, ...]
    registration: StagedRegistration


class ProvisionHaltError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ProvisionTracker(Protocol):
    """`create_repo` records `marker` on the remote within the same call, and `get_repo` returns it.

    After a lost create response, the marker is the only proof the repo is ours.
    `assigned_repo_id` names the ID `create_repo` will assign, or None when only creation reveals it.
    `create_file` writes only when `path` is absent on the branch and returns False, writing nothing, when it exists.
    """

    def get_repo(self, repo: str) -> RemoteRepo | None: ...
    def assigned_repo_id(self, repo: str) -> str | None: ...
    def create_repo(self, repo: str, visibility: str, marker: ProvisionMarker) -> RemoteRepo: ...
    def branch_exists(self, repo: str, branch: str) -> bool: ...
    def create_branch(self, repo: str, branch: str) -> None: ...
    def list_files(self, repo: str, branch: str) -> Mapping[str, RemoteFile]: ...
    def get_file(self, repo: str, branch: str, path: str) -> RemoteFile | None: ...
    def create_file(self, repo: str, branch: str, path: str, content: bytes, executable: bool) -> bool: ...
    def has_label(self, repo: str, label: str) -> bool: ...
    def create_label(self, repo: str, label: str) -> None: ...
    def get_staged_registration(self, repo: str) -> StagedRegistration | None: ...
    def stage_registration(self, registration: StagedRegistration) -> None: ...


def _require_unused_id(repo_id: str, repo: str, manifest: ProjectManifest, trusted: TrustedSettings) -> None:
    if any(other.repo_id == repo_id and normalize_repo(other.repo) != repo for other in manifest.repos):
        raise ProvisionHaltError("identity-mismatch")
    try:
        trusted.registry.resolve_binding_by_id(repo_id)
    except UnknownRepoError:
        return
    except ProjectIdentityError as exc:
        raise ProvisionHaltError("identity-mismatch") from exc
    raise ProvisionHaltError("identity-mismatch")


def _verified_id(
    remote: RemoteRepo | None,
    plan: ProvisionPlan,
    expected_id: str | None,
    manifest: ProjectManifest,
    trusted: TrustedSettings,
) -> str:
    if remote is None:
        raise ProvisionHaltError("repository-missing")
    if remote.marker is None:
        raise ProvisionHaltError("repository-exists")
    if remote.marker.project_id != manifest.project_id:
        raise ProvisionHaltError("project-mismatch")
    if remote.marker.plan_digest != plan.digest:
        raise ProvisionHaltError("plan-mismatch")
    try:
        name = normalize_repo(remote.repo)
    except ProjectIdentityError as exc:
        raise ProvisionHaltError("identity-mismatch") from exc
    if name != plan.repo or (expected_id is not None and remote.repo_id != expected_id):
        raise ProvisionHaltError("identity-mismatch")
    _require_unused_id(remote.repo_id, plan.repo, manifest, trusted)
    if remote.visibility != plan.visibility:
        raise ProvisionHaltError("visibility-mismatch")
    return remote.repo_id


def apply_plan(
    plan: ProvisionPlan,
    manifest: ProjectManifest,
    trusted: TrustedSettings,
    request: ProvisionRequest,
    approval: ProvisionApproval | None,
    tracker: ProvisionTracker,
) -> ProvisionResult:
    if (
        approval is None
        or approval.digest != plan.digest
        or not isinstance(approval.approver, str)
        or approval.approver.casefold() not in {login.casefold() for login in trusted.reviewers}
    ):
        raise ProvisionHaltError("unapproved")
    if not plan.ready:
        raise ProvisionHaltError("blocked")
    if plan.mode != CREATE:
        raise ProvisionHaltError("unsupported-mode")
    if plan.visibility is None or plan.visibility not in VISIBILITIES:
        raise ProvisionHaltError("invalid-visibility")

    try:
        current = preview(manifest, trusted, request, repo=plan.repo)
    except ValueError as exc:
        raise ProvisionHaltError("stale-plan") from exc
    if current.digest != plan.digest:
        raise ProvisionHaltError("stale-plan")
    if current != plan:
        raise ProvisionHaltError("plan-mismatch")
    files = render_profile(manifest, request.profile, plan.repo)
    if tuple(FileAction(item.path, "add") for item in files) != plan.files:
        raise ProvisionHaltError("plan-mismatch")

    expected_id = _entry(manifest, plan.repo).repo_id
    if expected_id is not None:
        _require_unused_id(expected_id, plan.repo, manifest, trusted)
    remote = tracker.get_repo(plan.repo)
    if remote is None:
        assigned_id = tracker.assigned_repo_id(plan.repo)
        if assigned_id is not None:
            if expected_id is not None and assigned_id != expected_id:
                raise ProvisionHaltError("identity-mismatch")
            _require_unused_id(assigned_id, plan.repo, manifest, trusted)
        remote = tracker.create_repo(plan.repo, plan.visibility, ProvisionMarker(manifest.project_id, plan.digest))
    pinned_id = _verified_id(remote, plan, expected_id, manifest, trusted)

    def verify() -> None:
        _verified_id(tracker.get_repo(plan.repo), plan, pinned_id, manifest, trusted)

    branch_exists = tracker.branch_exists(plan.repo, plan.branch)
    verify()
    if not branch_exists:
        tracker.create_branch(plan.repo, plan.branch)
    wanted = {item.path: RemoteFile(item.text.encode(), item.executable) for item in files}
    existing = tracker.list_files(plan.repo, plan.branch)
    verify()
    if any(wanted.get(path) != remote_file for path, remote_file in existing.items()):
        raise ProvisionHaltError("unowned-file")
    for path, remote_file in wanted.items():
        if path in existing:
            continue
        verify()
        if not tracker.create_file(plan.repo, plan.branch, path, remote_file.content, remote_file.executable):
            if tracker.get_file(plan.repo, plan.branch, path) != remote_file:
                raise ProvisionHaltError("unowned-file")
    for label in plan.labels:
        has_label = tracker.has_label(plan.repo, label)
        verify()
        if not has_label:
            tracker.create_label(plan.repo, label)
    registration = StagedRegistration(plan.repo, manifest.project_id, plan.digest, plan.registration)
    staged = tracker.get_staged_registration(plan.repo)
    verify()
    if staged is None:
        tracker.stage_registration(registration)
    elif staged != registration:
        raise ProvisionHaltError("registration-mismatch")
    return ProvisionResult(pinned_id, plan.branch, tuple(wanted), plan.labels, registration)
