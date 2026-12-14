"""Preview what creating or adopting a project's repository would do, without doing any of it.

A preview reads only the validated manifest, the trusted settings, the owner's
request and, for adoption, a local checkout through read-only git commands. It
never contacts a remote. Every planned operation adds something; nothing is
deleted, overwritten or made more visible, and a step the request does not
authorize becomes a blocker instead of a guess. The digest covers every
approved input, so applying a plan must first show the digest is still current.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass, replace
from pathlib import Path, PurePath
from typing import Any

from lib.orch_yml import DEFAULT_INTAKE_LABEL, Intake
from lib.orch_yml import Project as OrchProject
from lib.project_identity import RepoBinding, UnknownRepoError, normalize_repo, split_repo
from lib.project_manifest import ManifestRepo, ProjectManifest, TrustedSettings, recheck_manifest
from lib.project_profiles import PROFILES, render_profile
from lib.project_scaffold import CHECK, SETUP, SkeletonFile, _entry
from lib.self_deploy import own_repo
from lib.ticket_check_git import GitCheckoutError, git_blob_bytes, git_tree_entries, resolve_branch_revision

CREATE = "create"
ADOPT = "adopt"
VISIBILITIES = ("private", "public")
TREE = "040000"
REGULAR = ("100644", "100755")
REGISTRATION_FIELDS = ("factory_ref", "linear_project_ids", "intake", "base_branches")


class StalePreviewError(ValueError):
    pass


@dataclass(frozen=True)
class ProvisionRequest:
    """What the owner explicitly asks for. Nothing here has a default the preview could infer."""

    mode: str
    profile: str
    visibility: str | None
    create_owners: frozenset[str] = frozenset()


@dataclass(frozen=True)
class FileAction:
    path: str
    action: str


@dataclass(frozen=True)
class RegistrationChange:
    field: str
    before: str | None
    after: str | None


@dataclass(frozen=True)
class Operation:
    kind: str
    target: str
    rollback: str


@dataclass(frozen=True)
class Blocker:
    code: str
    message: str


@dataclass(frozen=True)
class ProvisionPlan:
    mode: str
    repo: str
    owner: str
    visibility: str | None
    branch: str
    revision: str | None
    labels: tuple[str, ...]
    checks: tuple[str, ...]
    access: tuple[str, ...]
    registration: tuple[RegistrationChange, ...]
    files: tuple[FileAction, ...]
    host_tasks: tuple[str, ...]
    operations: tuple[Operation, ...]
    blockers: tuple[Blocker, ...]
    digest: str

    @property
    def ready(self) -> bool:
        return not self.blockers


def preview(
    manifest: ProjectManifest,
    trusted: TrustedSettings,
    request: ProvisionRequest,
    *,
    repo: str | None = None,
    checkout: Path | None = None,
) -> ProvisionPlan:
    if request.mode not in (CREATE, ADOPT):
        raise ValueError(f"mode must be {CREATE} or {ADOPT}, not {request.mode!r}")
    if (checkout is None) != (request.mode == CREATE):
        raise ValueError("adoption reads a local checkout; creation must not name one")
    entry = _entry(manifest, repo)
    name = normalize_repo(entry.repo)
    owner = split_repo(entry.repo)[0]
    rendered = render_profile(manifest, request.profile, entry.repo)
    profile = PROFILES[request.profile]
    registered = trusted.registration(name)
    binding = _binding(trusted, name)
    blockers = [Blocker(f.code, f"{f.field}: {f.message}") for f in recheck_manifest(manifest, trusted)]

    if request.visibility not in VISIBILITIES:
        blockers.append(Blocker("missing-visibility", f"State whether {name} is {' or '.join(VISIBILITIES)}."))

    revision = None
    files: tuple[FileAction, ...] = ()
    if checkout is None:
        files = tuple(FileAction(item.path, "add") for item in rendered)
        if registered is not None or binding is not None:
            blockers.append(Blocker("repository-exists", f"{name} is already registered; adopt it instead."))
        if owner not in request.create_owners:
            blockers.append(Blocker("missing-authority", f"No approval to create repositories under {owner}."))
    else:
        if own_repo(checkout) != name:
            raise ValueError(f"checkout is not a clone of {name}")
        try:
            revision = resolve_branch_revision(checkout, entry.base)
        except GitCheckoutError:
            blockers.append(Blocker("missing-branch", f"The checkout has no {entry.base} branch to adopt."))
        else:
            files = _compare(checkout, revision, rendered)
        occupied = [item.path for item in files if item.action == "conflict"]
        if occupied:
            blockers.append(Blocker(
                "occupied-path",
                f"Existing entries in {entry.base} occupy {', '.join(occupied)}; adding them would replace them.",
            ))

    labels: tuple[str, ...] = ()
    if manifest.intake is not None and manifest.tracker.kind == "github":
        labels = (manifest.intake.label or DEFAULT_INTAKE_LABEL,)
    after = _registered_after(manifest, entry, name, registered)
    registration = _registration_diff(name, registered, after)
    for lid in manifest.tracker.linear_project_ids or (None,):
        if after.base_for(lid) != entry.base:
            where = f" for Linear project {lid}" if lid else ""
            blockers.append(Blocker(
                "base-mismatch",
                f"The registration would base {name}{where} on {after.base_for(lid)}, not {entry.base}.",
            ))
    added = [item.path for item in files if item.action == "add"]
    operations: list[Operation] = []
    if request.mode == CREATE:
        operations.append(Operation(
            "create-repository", f"{name} ({request.visibility or 'visibility not stated'})",
            f"Only {owner}'s owner can delete {name}; the factory never deletes a repository.",
        ))
        operations.append(Operation(
            "push-initial-commit", f"{entry.base} with {len(added)} files",
            "Push nothing else until the owner accepts the first commit; delete the repository to undo.",
        ))
    elif added:
        operations.append(Operation(
            "open-pull-request", f"{len(added)} new files against {entry.base}",
            f"Close the pull request; {entry.base} and every existing file stay untouched.",
        ))
    operations += [
        Operation("ensure-label", f"{label} in {name}", "Delete the label only if this plan created it.")
        for label in labels
    ]
    if registration:
        operations.append(Operation(
            "register-project", f"orch.yml entry for {name}",
            "Restore the previous orch.yml entry and reload the poller; no ticket is dispatched before then.",
        ))

    plan = ProvisionPlan(
        mode=request.mode,
        repo=name,
        owner=owner,
        visibility=request.visibility,
        branch=entry.base,
        revision=revision,
        labels=labels,
        checks=(SETUP, CHECK, *profile.verification, *profile.unresolved),
        access=_access(manifest, name, owner, request.mode),
        registration=registration,
        files=files,
        host_tasks=_host_tasks(name, registration, profile.setup),
        operations=tuple(operations),
        blockers=tuple(blockers),
        digest="",
    )
    authority = {
        "reviewers": trusted.reviewers, "journeys": trusted.journeys, "registration": registered, "binding": binding,
    }
    payload = json.dumps([manifest, request, plan, authority], sort_keys=True, default=_plain)
    return replace(plan, digest=hashlib.sha256(payload.encode()).hexdigest())


def require_current(
    plan: ProvisionPlan,
    manifest: ProjectManifest,
    trusted: TrustedSettings,
    request: ProvisionRequest,
    *,
    repo: str | None = None,
    checkout: Path | None = None,
) -> None:
    """Raise unless re-previewing the same inputs yields the approved plan."""
    if preview(manifest, trusted, request, repo=repo, checkout=checkout).digest != plan.digest:
        raise StalePreviewError("an approved input changed since the preview; preview again")


def render(plan: ProvisionPlan) -> str:
    lines = [
        f"# Dry run: {plan.mode} {plan.repo}",
        "",
        f"- Owner: {plan.owner}",
        f"- Visibility: {plan.visibility or 'not stated'}",
        f"- Branch: {plan.branch}" + (f" at {plan.revision}" if plan.revision else ""),
        f"- Preview digest: {plan.digest}",
    ]
    sections = (
        ("Blockers", [f"{b.code}: {b.message}" for b in plan.blockers]),
        ("Labels", list(plan.labels)),
        ("Checks", list(plan.checks)),
        ("Access prerequisites", list(plan.access)),
        ("Registration diff", [f"{c.field}: {c.before or '(none)'} -> {c.after or '(none)'}" for c in plan.registration]),
        ("Files", [f"{f.action} {f.path}" for f in plan.files]),
        ("Host-only tasks", list(plan.host_tasks)),
        ("Operations", [f"{op.kind}: {op.target}" for op in plan.operations]),
        ("Rollback boundaries", [f"{op.kind}: {op.rollback}" for op in plan.operations]),
    )
    for title, items in sections:
        lines += ["", f"## {title}", *(f"- {item}" for item in items or ["none"])]
    return "\n".join(lines) + "\n"


def _plain(value: Any) -> Any:
    if is_dataclass(value):
        return {item.name: getattr(value, item.name) for item in fields(value)}
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, PurePath):
        return value.as_posix()
    raise TypeError(f"cannot digest {type(value).__name__}")


def _binding(trusted: TrustedSettings, repo: str) -> RepoBinding | None:
    try:
        return trusted.registry.resolve_binding(repo)
    except UnknownRepoError:
        return None


def _compare(checkout: Path, revision: str, rendered: tuple[SkeletonFile, ...]) -> tuple[FileAction, ...]:
    """Add only where nothing exists at the path or any parent; any other existing entry stays as it is."""
    tree = git_tree_entries(checkout, revision)
    actions = []
    for item in rendered:
        parts = item.path.split("/")
        parents = ["/".join(parts[:end]) for end in range(1, len(parts))]
        mode, sha = tree.get(item.path, (None, ""))
        if mode == TREE or any(tree.get(parent, (TREE,))[0] != TREE for parent in parents):
            action = "conflict"
        elif mode is None:
            action = "add"
        elif mode in REGULAR and git_blob_bytes(checkout, sha) == item.text.encode():
            action = "keep"
        else:
            action = "preserve"
        actions.append(FileAction(item.path, action))
    return tuple(actions)


def _registered_after(
    manifest: ProjectManifest, entry: ManifestRepo, repo: str, registered: OrchProject | None,
) -> OrchProject:
    """The orch.yml entry after applying the plan: an existing one keeps every setting the manifest omits."""
    if registered is not None:
        return replace(registered, factory_ref=registered.factory_ref or manifest.trusted_ref)
    ids = manifest.tracker.linear_project_ids
    intake = None
    if manifest.intake is not None:
        intake = Intake(
            label=manifest.intake.label,
            linear_state=manifest.intake.linear_state,
            base_branches={lid: entry.base for lid in ids if entry.base != manifest.trusted_ref},
        )
    return OrchProject(repo=repo, factory_ref=manifest.trusted_ref, linear_project_ids=frozenset(ids), intake=intake)


def _registration_fields(project: OrchProject | None) -> dict[str, str | None]:
    if project is None:
        return dict.fromkeys(REGISTRATION_FIELDS)
    intake = project.intake
    if intake is None:
        shown = None
    elif project.linear_project_ids:
        shown = f"linear_state {intake.linear_state}"
    else:
        shown = f"label {intake.label or DEFAULT_INTAKE_LABEL}"
    branches = {} if intake is None else intake.base_branches
    return {
        "factory_ref": project.factory_ref,
        "linear_project_ids": ", ".join(sorted(project.linear_project_ids)) or None,
        "intake": shown,
        "base_branches": ", ".join(f"{lid} -> {base}" for lid, base in sorted(branches.items())) or None,
    }


def _registration_diff(
    repo: str, registered: OrchProject | None, after: OrchProject,
) -> tuple[RegistrationChange, ...]:
    before, now = _registration_fields(registered), _registration_fields(after)
    changes = [RegistrationChange(key, before[key], now[key]) for key in REGISTRATION_FIELDS if before[key] != now[key]]
    if registered is None:
        changes.insert(0, RegistrationChange("repo", None, repo))
    return tuple(changes)


def _access(manifest: ProjectManifest, repo: str, owner: str, mode: str) -> tuple[str, ...]:
    needs = [f"An admin of {owner} creates {repo}." if mode == CREATE else f"The factory can read {repo}."]
    needs.append(f"The factory's GitHub account can push branches and open pull requests in {repo}.")
    needs += [f"{login} can review and approve pull requests in {repo}." for login in manifest.review_owners]
    needs += [f"The factory can read Linear project {lid}." for lid in manifest.tracker.linear_project_ids]
    return tuple(needs)


def _host_tasks(repo: str, registration: tuple[RegistrationChange, ...], setup: tuple[str, ...]) -> tuple[str, ...]:
    tasks = [f"On each worker host: {item}" for item in setup]
    if registration:
        tasks.insert(0, f"Apply the registration diff for {repo} to orch.yml on the factory host and reload the poller.")
    return tuple(tasks)
