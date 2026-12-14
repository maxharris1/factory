from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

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
class RemoteRepo:
    repo: str
    repo_id: str
    visibility: str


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
    def get_repo(self, repo: str) -> RemoteRepo | None: ...
    def create_repo(self, repo: str, visibility: str) -> RemoteRepo: ...
    def create_branch(self, repo: str, branch: str) -> None: ...
    def put_file(self, repo: str, branch: str, path: str, content: bytes, executable: bool) -> None: ...
    def create_label(self, repo: str, label: str) -> None: ...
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
    approval: ProvisionApproval,
    tracker: ProvisionTracker,
) -> ProvisionResult:
    if (
        approval.digest != plan.digest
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
    if tracker.get_repo(plan.repo) is not None:
        raise ProvisionHaltError("repository-exists")
    created = tracker.create_repo(plan.repo, plan.visibility)
    pinned_id = _verified_id(created, plan, expected_id, manifest, trusted)

    def verify() -> None:
        _verified_id(tracker.get_repo(plan.repo), plan, pinned_id, manifest, trusted)

    verify()
    tracker.create_branch(plan.repo, plan.branch)
    for item in files:
        verify()
        tracker.put_file(plan.repo, plan.branch, item.path, item.text.encode(), item.executable)
    for label in plan.labels:
        verify()
        tracker.create_label(plan.repo, label)
    registration = StagedRegistration(plan.repo, manifest.project_id, plan.digest, plan.registration)
    verify()
    tracker.stage_registration(registration)
    return ProvisionResult(pinned_id, plan.branch, tuple(item.path for item in files), plan.labels, registration)
