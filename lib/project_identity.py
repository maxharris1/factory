"""Stable project identity separated from mutable repository names."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NewType
from urllib.parse import quote

if TYPE_CHECKING:
    from lib.orch_yml import OrchConfig
    from lib.orch_yml import Project as OrchProject

ProjectId = NewType("ProjectId", str)
RepoKey = NewType("RepoKey", str)
BindingSource = Literal["single_repo", "explicit"]
KnowledgeScope = Literal["product", "engineering"]

_PROJECT_ID = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,199}$")
_REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_OPAQUE_ID = re.compile(r"^[^\s\x00-\x1f\x7f-\x9f]{1,128}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_VALID_BINDING_SOURCES = frozenset({"single_repo", "explicit"})
_VALID_SCOPES = frozenset({"product", "engineering"})


class ProjectIdentityError(ValueError):
    """Base error for fail-closed project identity and ownership violations."""


class InvalidProjectIdError(ProjectIdentityError):
    """Raised when a project ID is not a valid canonical identifier."""


class InvalidRepoError(ProjectIdentityError):
    """Raised when a repository name is not a valid owner/name slug."""


class UnknownProjectError(ProjectIdentityError):
    """Raised when a requested project ID is not registered."""


class UnknownRepoError(ProjectIdentityError):
    """Raised when a requested repository has no active binding."""


class DuplicateProjectError(ProjectIdentityError):
    """Raised when a project ID is registered more than once."""


class DuplicateBindingError(ProjectIdentityError):
    """Raised when a repository binding is duplicated within one project."""


class AmbiguousOwnershipError(ProjectIdentityError):
    """Raised when a repository, repo ID, or tracker ID maps to multiple owners."""


def project_id(value: str) -> ProjectId:
    """Validate a canonical lowercase project ID."""
    if not isinstance(value, str) or _PROJECT_ID.fullmatch(value) is None:
        raise InvalidProjectIdError(f"invalid project id {value!r}")
    return ProjectId(value)


def split_repo(value: str) -> tuple[str, str]:
    """Validate an owner/name repository slug and return lowercased (owner, name)."""
    if not isinstance(value, str) or _REPO_SLUG.fullmatch(value) is None:
        raise InvalidRepoError(f"invalid repository {value!r}; expected owner/name")
    owner, name = value.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise InvalidRepoError(f"invalid repository {value!r}; expected owner/name")
    return owner.lower(), name.lower()


def normalize_repo(value: str) -> str:
    """Validate an owner/name repository slug and return lowercased owner/name."""
    owner, name = split_repo(value)
    return f"{owner}/{name}"


def default_project_id(repo: str) -> ProjectId:
    """Derive a deterministic project ID for a single-repo registration."""
    owner, name = split_repo(repo)
    return project_id(f"repo:{owner}:{name}")


def default_repo_key(repo: str, *, repo_id: str | None = None) -> RepoKey:
    """Derive a stable repo-local engineering identity key."""
    if repo_id is not None:
        return RepoKey(f"id:{_validate_opaque_id(repo_id, 'repo_id')}")
    owner, name = split_repo(repo)
    return RepoKey(f"repo:{owner}:{name}")


def _validate_opaque_id(value: object, field_name: str) -> str:
    if not isinstance(value, str) or _OPAQUE_ID.fullmatch(value) is None:
        raise ProjectIdentityError(f"invalid {field_name} {value!r}")
    return value


def _validate_repo_key(value: object) -> RepoKey:
    if not isinstance(value, str) or not value:
        raise ProjectIdentityError(f"invalid repo_key {value!r}")
    if value.startswith("repo:"):
        owner, sep, name = value[5:].partition(":")
        if not sep or ":" in name:
            raise ProjectIdentityError(f"invalid repo_key {value!r}")
        try:
            parsed_owner, parsed_name = split_repo(f"{owner}/{name}")
        except InvalidRepoError as exc:
            raise ProjectIdentityError(f"invalid repo_key {value!r}") from exc
        if (parsed_owner, parsed_name) != (owner, name):
            raise ProjectIdentityError(f"invalid repo_key {value!r}")
        return RepoKey(value)
    if value.startswith("id:"):
        _validate_opaque_id(value[3:], "repo_key")
        return RepoKey(value)
    _validate_opaque_id(value, "repo_key")
    return RepoKey(value)


def _validate_trusted_ref(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 255
        or _CONTROL.search(value) is not None
    ):
        raise ProjectIdentityError(f"invalid trusted_ref {value!r}")
    return value


def _validate_linear_ids(values: Iterable[str]) -> frozenset[str]:
    if isinstance(values, (str, bytes)):
        raise ProjectIdentityError("linear_project_ids must be an iterable of IDs, not a string")
    result: set[str] = set()
    for value in values:
        if (
            not isinstance(value, str)
            or not value
            or value != value.strip()
            or len(value) > 200
            or _CONTROL.search(value) is not None
        ):
            raise ProjectIdentityError(f"invalid linear_project_id {value!r}")
        result.add(value)
    return frozenset(result)


@dataclass(frozen=True)
class RepoBinding:
    """An authorized repository bound to one stable project identity."""

    project_id: ProjectId
    repo: str
    trusted_ref: str | None = None
    repo_id: str | None = None
    repo_key: RepoKey = RepoKey("")
    previous_repos: frozenset[str] = frozenset()
    binding_source: BindingSource = "explicit"
    linear_project_ids: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        project_id(self.project_id)
        normalized = normalize_repo(self.repo)
        _validate_trusted_ref(self.trusted_ref)
        if self.repo_id is not None:
            _validate_opaque_id(self.repo_id, "repo_id")
        if self.binding_source not in _VALID_BINDING_SOURCES:
            raise ProjectIdentityError(f"invalid binding_source {self.binding_source!r}")
        if self.repo_key == "":
            generated = default_repo_key(self.repo, repo_id=self.repo_id)
            object.__setattr__(self, "repo_key", _validate_repo_key(generated))
        else:
            _validate_repo_key(self.repo_key)
        if isinstance(self.previous_repos, (str, bytes)):
            raise InvalidRepoError("previous_repos must be an iterable of owner/name slugs, not a string")
        normalized_prev = frozenset(normalize_repo(item) for item in self.previous_repos)
        if normalized in normalized_prev:
            raise DuplicateBindingError(f"repo {self.repo!r} cannot also appear in previous_repos")
        object.__setattr__(self, "previous_repos", normalized_prev)
        object.__setattr__(self, "linear_project_ids", _validate_linear_ids(self.linear_project_ids))

    @property
    def normalized_repo(self) -> str:
        return normalize_repo(self.repo)

    @property
    def owner(self) -> str:
        return split_repo(self.repo)[0]

    @property
    def name(self) -> str:
        return split_repo(self.repo)[1]


@dataclass(frozen=True)
class ProjectRecord:
    """One stable project and its explicitly authorized repository bindings."""

    project_id: ProjectId
    repos: tuple[RepoBinding, ...] = ()

    def __post_init__(self) -> None:
        project_id(self.project_id)
        bindings = tuple(self.repos)
        object.__setattr__(self, "repos", bindings)
        by_repo: dict[str, RepoBinding] = {}
        by_previous: dict[str, list[RepoBinding]] = {}
        seen_repo_ids: set[str] = set()
        seen_repo_keys: set[RepoKey] = set()
        single_repo_count = 0
        for binding in bindings:
            if not isinstance(binding, RepoBinding):
                raise ProjectIdentityError(f"expected RepoBinding, got {type(binding).__name__}")
            if binding.project_id != self.project_id:
                raise AmbiguousOwnershipError(
                    f"binding {binding.repo!r} claims project {binding.project_id!r}, "
                    f"not {self.project_id!r}"
                )
            norm = binding.normalized_repo
            if norm in by_repo:
                raise DuplicateBindingError(f"duplicate binding for repo {binding.repo!r} in {self.project_id!r}")
            by_repo[norm] = binding
            for prev_repo in binding.previous_repos:
                by_previous.setdefault(prev_repo, []).append(binding)
            if binding.repo_id is not None:
                if binding.repo_id in seen_repo_ids:
                    raise DuplicateBindingError(
                        f"duplicate binding for repo_id {binding.repo_id!r} in {self.project_id!r}"
                    )
                seen_repo_ids.add(binding.repo_id)
            if binding.repo_key in seen_repo_keys:
                raise DuplicateBindingError(
                    f"duplicate binding for repo_key {binding.repo_key!r} in {self.project_id!r}"
                )
            seen_repo_keys.add(binding.repo_key)
            if binding.binding_source == "single_repo":
                single_repo_count += 1
                if single_repo_count > 1:
                    raise DuplicateBindingError(
                        f"project {self.project_id!r} has multiple single_repo bindings; "
                        "additional repos require an explicit binding"
                    )
        for prev_repo, prior_bindings in by_previous.items():
            active = by_repo.get(prev_repo)
            if active is not None and active.repo_id is None:
                raise DuplicateBindingError(
                    f"former repo {active.repo!r} cannot be reused in {self.project_id!r} without a distinct repo_id"
                )
            unidentified = [item for item in prior_bindings if item.repo_id is None]
            if len(unidentified) > 1:
                raise DuplicateBindingError(
                    f"former repo {prev_repo!r} is claimed by multiple bindings without distinct repo_ids "
                    f"in {self.project_id!r}"
                )


@dataclass(frozen=True)
class KnowledgeBoundary:
    """Product-shared and repo-local engineering scope keys for an authorized repo."""

    project_id: ProjectId
    repo: str
    repo_key: RepoKey
    product_scope: str
    engineering_scope: str


@dataclass(frozen=True)
class AccessDecision:
    """Fail-closed authorization verdict for project or repo-local knowledge access."""

    allowed: bool
    scope: str
    reason: str
    project_id: ProjectId | None = None
    requester_repo: str | None = None
    target_repo: str | None = None


class ProjectIdentityRegistry:
    """Immutable, fail-closed registry mapping stable project IDs to authorized repos."""

    def __init__(
        self,
        *,
        projects: Mapping[ProjectId, ProjectRecord],
        by_repo: Mapping[str, RepoBinding],
        by_repo_id: Mapping[str, RepoBinding],
        by_linear_id: Mapping[str, tuple[ProjectId, ...]],
    ) -> None:
        self._projects = MappingProxyType(dict(projects))
        self._by_repo = MappingProxyType(dict(by_repo))
        self._by_repo_id = MappingProxyType(dict(by_repo_id))
        self._by_linear_id = MappingProxyType(dict(by_linear_id))

    @classmethod
    def empty(cls) -> ProjectIdentityRegistry:
        return cls(projects={}, by_repo={}, by_repo_id={}, by_linear_id={})

    @classmethod
    def from_records(cls, records: Iterable[ProjectRecord]) -> ProjectIdentityRegistry:
        projects: dict[ProjectId, ProjectRecord] = {}
        by_repo: dict[str, RepoBinding] = {}
        by_repo_id: dict[str, RepoBinding] = {}
        by_previous_repo: dict[str, list[RepoBinding]] = {}
        all_bindings: list[RepoBinding] = []
        linear_owners: dict[str, list[ProjectId]] = {}

        for record in records:
            if not isinstance(record, ProjectRecord):
                raise ProjectIdentityError(f"expected ProjectRecord, got {type(record).__name__}")
            if record.project_id in projects:
                raise DuplicateProjectError(f"duplicate project id {record.project_id!r}")
            projects[record.project_id] = record
            project_linear_ids: set[str] = set()
            for binding in record.repos:
                norm = binding.normalized_repo
                if norm in by_repo:
                    owner = by_repo[norm].project_id
                    raise AmbiguousOwnershipError(
                        f"repo {binding.repo!r} is owned by both {owner!r} and {record.project_id!r}"
                    )
                by_repo[norm] = binding
                for prev_repo in binding.previous_repos:
                    by_previous_repo.setdefault(prev_repo, []).append(binding)
                if binding.repo_id is not None:
                    if binding.repo_id in by_repo_id:
                        owner = by_repo_id[binding.repo_id].project_id
                        raise AmbiguousOwnershipError(
                            f"repo_id {binding.repo_id!r} is owned by both {owner!r} and {record.project_id!r}"
                        )
                    by_repo_id[binding.repo_id] = binding
                all_bindings.append(binding)
                project_linear_ids.update(binding.linear_project_ids)
            for lin_id in sorted(project_linear_ids):
                linear_owners.setdefault(lin_id, []).append(record.project_id)

        for prev_repo, prior_bindings in by_previous_repo.items():
            active = by_repo.get(prev_repo)
            if active is not None and active.repo_id is None:
                owners = sorted({item.project_id for item in prior_bindings if item.project_id != active.project_id})
                if owners:
                    raise AmbiguousOwnershipError(
                        f"former repo {active.repo!r} from {', '.join(repr(owner) for owner in owners)} "
                        f"cannot be reused by {active.project_id!r} without a distinct repo_id"
                    )
            unidentified = [item for item in prior_bindings if item.repo_id is None]
            if len(unidentified) > 1:
                owners = sorted({item.project_id for item in unidentified})
                raise AmbiguousOwnershipError(
                    f"former repo {prev_repo!r} is claimed by multiple bindings without distinct repo_ids: "
                    f"{', '.join(repr(owner) for owner in owners)}"
                )

        seen_repo_keys: dict[RepoKey, RepoBinding] = {}
        for binding in all_bindings:
            if binding.repo_key in seen_repo_keys:
                owner = seen_repo_keys[binding.repo_key].project_id
                raise AmbiguousOwnershipError(
                    f"repo_key {binding.repo_key!r} is owned by both {owner!r} and {binding.project_id!r}"
                )
            seen_repo_keys[binding.repo_key] = binding

        return cls(
            projects=projects,
            by_repo=by_repo,
            by_repo_id=by_repo_id,
            by_linear_id={lin_id: tuple(owners) for lin_id, owners in linear_owners.items()},
        )

    @classmethod
    def from_bindings(cls, bindings: Iterable[RepoBinding]) -> ProjectIdentityRegistry:
        grouped: dict[ProjectId, list[RepoBinding]] = {}
        for binding in bindings:
            if not isinstance(binding, RepoBinding):
                raise ProjectIdentityError(f"expected RepoBinding, got {type(binding).__name__}")
            grouped.setdefault(binding.project_id, []).append(binding)
        return cls.from_records(
            ProjectRecord(project_id=pid, repos=tuple(items))
            for pid, items in grouped.items()
        )

    @classmethod
    def from_orch_projects(cls, projects: Iterable[OrchProject]) -> ProjectIdentityRegistry:
        """Build compatible single-repo registrations from orch_yml.Project entries."""
        bindings: list[RepoBinding] = []
        for entry in projects:
            pid = default_project_id(entry.repo)
            bindings.append(
                RepoBinding(
                    project_id=pid,
                    repo=entry.repo,
                    trusted_ref=entry.factory_ref,
                    binding_source="single_repo",
                    linear_project_ids=entry.linear_project_ids,
                )
            )
        return cls.from_bindings(bindings)

    @classmethod
    def from_orch_config(cls, config: OrchConfig) -> ProjectIdentityRegistry:
        """Build compatible single-repo registrations from a loaded OrchConfig."""
        return cls.from_orch_projects(config.projects)

    @property
    def projects(self) -> tuple[ProjectRecord, ...]:
        return tuple(self._projects.values())

    def get_project(self, pid: str) -> ProjectRecord | None:
        try:
            validated = project_id(pid)
        except InvalidProjectIdError:
            return None
        return self._projects.get(validated)

    def require_project(self, pid: str) -> ProjectRecord:
        validated = project_id(pid)
        record = self._projects.get(validated)
        if record is None:
            raise UnknownProjectError(f"unknown project id {validated!r}")
        return record

    def resolve_binding(self, repo: str) -> RepoBinding:
        norm = normalize_repo(repo)
        binding = self._by_repo.get(norm)
        if binding is None:
            raise UnknownRepoError(f"unregistered repository {repo!r}")
        return binding

    def resolve_binding_by_id(self, repo_id: str) -> RepoBinding:
        validated = _validate_opaque_id(repo_id, "repo_id")
        binding = self._by_repo_id.get(validated)
        if binding is None:
            raise UnknownRepoError(f"unregistered repo_id {validated!r}")
        return binding

    def resolve_project_id(self, repo: str) -> ProjectId:
        return self.resolve_binding(repo).project_id

    def resolve_by_linear_project_id(self, linear_project_id: str) -> ProjectRecord:
        """Resolve a Linear project ID to its sole owning project, or fail closed."""
        if not isinstance(linear_project_id, str) or not linear_project_id.strip():
            raise UnknownProjectError(f"unknown linear_project_id {linear_project_id!r}")
        owners = self._by_linear_id.get(linear_project_id)
        if not owners:
            raise UnknownProjectError(f"unknown linear_project_id {linear_project_id!r}")
        if len(owners) > 1:
            raise AmbiguousOwnershipError(
                f"linear_project_id {linear_project_id!r} maps to multiple projects: {', '.join(owners)}"
            )
        return self._projects[owners[0]]

    def knowledge_boundary(self, repo: str) -> KnowledgeBoundary:
        binding = self.resolve_binding(repo)
        encoded_project = quote(binding.project_id, safe=".-_")
        encoded_repo_key = quote(binding.repo_key, safe=".-_")
        return KnowledgeBoundary(
            project_id=binding.project_id,
            repo=binding.normalized_repo,
            repo_key=binding.repo_key,
            product_scope=f"product:{binding.project_id}",
            engineering_scope=f"engineering:{encoded_project}:{encoded_repo_key}",
        )

    def register_project(
        self,
        pid: str,
        *,
        repos: Sequence[RepoBinding] = (),
    ) -> ProjectIdentityRegistry:
        validated = project_id(pid)
        if validated in self._projects:
            raise DuplicateProjectError(f"duplicate project id {validated!r}")
        record = ProjectRecord(project_id=validated, repos=tuple(repos))
        return ProjectIdentityRegistry.from_records((*self._projects.values(), record))

    def bind_repo(
        self,
        pid: str,
        repo: str,
        *,
        trusted_ref: str | None = None,
        repo_id: str | None = None,
        linear_project_ids: Iterable[str] = (),
    ) -> ProjectIdentityRegistry:
        record = self.require_project(pid)
        binding = RepoBinding(
            project_id=record.project_id,
            repo=repo,
            trusted_ref=trusted_ref,
            repo_id=repo_id,
            binding_source="explicit",
            linear_project_ids=_validate_linear_ids(linear_project_ids),
        )
        updated = ProjectRecord(project_id=record.project_id, repos=(*record.repos, binding))
        records = [updated if item.project_id == record.project_id else item for item in self._projects.values()]
        return ProjectIdentityRegistry.from_records(records)

    def rename_repo(
        self,
        old_repo: str,
        new_repo: str,
        *,
        repo_id: str | None = None,
    ) -> ProjectIdentityRegistry:
        existing = self.resolve_binding(old_repo)
        new_norm = normalize_repo(new_repo)
        if new_norm == existing.normalized_repo:
            raise DuplicateBindingError(f"repository {new_repo!r} is already bound as {existing.repo!r}")
        resolved_repo_id = existing.repo_id
        if repo_id is not None:
            validated_id = _validate_opaque_id(repo_id, "repo_id")
            if existing.repo_id is not None and existing.repo_id != validated_id:
                raise AmbiguousOwnershipError(
                    f"repo {existing.repo!r} has repo_id {existing.repo_id!r}, not {validated_id!r}"
                )
            resolved_repo_id = validated_id
        renamed = replace(
            existing,
            repo=new_repo,
            repo_id=resolved_repo_id,
            previous_repos=(existing.previous_repos - {new_norm}) | {existing.normalized_repo},
        )
        record = self._projects[existing.project_id]
        updated = ProjectRecord(
            project_id=record.project_id,
            repos=tuple(renamed if item == existing else item for item in record.repos),
        )
        records = [updated if item.project_id == record.project_id else item for item in self._projects.values()]
        return ProjectIdentityRegistry.from_records(records)

    def rename_repo_by_id(self, repo_id: str, new_repo: str) -> ProjectIdentityRegistry:
        existing = self.resolve_binding_by_id(repo_id)
        return self.rename_repo(existing.repo, new_repo, repo_id=repo_id)

    def authorize_access(
        self,
        requester_repo: str,
        target_project_id: str,
        *,
        scope: KnowledgeScope,
        target_repo: str | None = None,
    ) -> AccessDecision:
        """Authorize a repo to access product or repo-local engineering knowledge."""
        if scope not in _VALID_SCOPES:
            return AccessDecision(allowed=False, scope=str(scope), reason="unknown-scope")
        try:
            req_norm = normalize_repo(requester_repo)
        except InvalidRepoError:
            return AccessDecision(allowed=False, scope=scope, reason="invalid-repo")
        try:
            pid = project_id(target_project_id)
        except InvalidProjectIdError:
            return AccessDecision(
                allowed=False, scope=scope, reason="invalid-project-id", requester_repo=req_norm
            )
        if pid not in self._projects:
            return AccessDecision(
                allowed=False,
                scope=scope,
                reason="unknown-project",
                project_id=pid,
                requester_repo=req_norm,
            )
        req_binding = self._by_repo.get(req_norm)
        if req_binding is None:
            return AccessDecision(
                allowed=False,
                scope=scope,
                reason="unknown-repo",
                project_id=pid,
                requester_repo=req_norm,
            )
        if req_binding.project_id != pid:
            return AccessDecision(
                allowed=False,
                scope=scope,
                reason="project-mismatch",
                project_id=pid,
                requester_repo=req_norm,
            )
        if target_repo is not None:
            try:
                target_norm = normalize_repo(target_repo)
            except InvalidRepoError:
                return AccessDecision(
                    allowed=False,
                    scope=scope,
                    reason="invalid-target-repo",
                    project_id=pid,
                    requester_repo=req_norm,
                )
            target_binding = self._by_repo.get(target_norm)
            if target_binding is None:
                return AccessDecision(
                    allowed=False,
                    scope=scope,
                    reason="unknown-target-repo",
                    project_id=pid,
                    requester_repo=req_norm,
                    target_repo=target_norm,
                )
            if target_binding.project_id != pid:
                return AccessDecision(
                    allowed=False,
                    scope=scope,
                    reason="project-mismatch",
                    project_id=pid,
                    requester_repo=req_norm,
                    target_repo=target_norm,
                )
            if scope == "engineering":
                if req_binding.repo_key != target_binding.repo_key:
                    return AccessDecision(
                        allowed=False,
                        scope=scope,
                        reason="repo-local-engineering-isolated",
                        project_id=pid,
                        requester_repo=req_norm,
                        target_repo=target_norm,
                    )
                return AccessDecision(
                    allowed=True,
                    scope=scope,
                    reason="authorized-repo-engineering",
                    project_id=pid,
                    requester_repo=req_norm,
                    target_repo=target_norm,
                )
            return AccessDecision(
                allowed=True,
                scope=scope,
                reason="authorized-product",
                project_id=pid,
                requester_repo=req_norm,
                target_repo=target_norm,
            )
        if scope == "engineering":
            return AccessDecision(
                allowed=False,
                scope=scope,
                reason="missing-target-repo",
                project_id=pid,
                requester_repo=req_norm,
            )
        return AccessDecision(
            allowed=True,
            scope=scope,
            reason="authorized-product",
            project_id=pid,
            requester_repo=req_norm,
        )

    def authorize_repo_sharing(
        self,
        source_repo: str,
        target_repo: str,
        *,
        scope: KnowledgeScope,
    ) -> AccessDecision:
        """Check whether two repositories may share knowledge at the given scope."""
        if scope not in _VALID_SCOPES:
            return AccessDecision(allowed=False, scope=str(scope), reason="unknown-scope")
        try:
            source_norm = normalize_repo(source_repo)
        except InvalidRepoError:
            return AccessDecision(allowed=False, scope=scope, reason="invalid-repo")
        try:
            target_norm = normalize_repo(target_repo)
        except InvalidRepoError:
            return AccessDecision(
                allowed=False, scope=scope, reason="invalid-target-repo", requester_repo=source_norm
            )
        source_binding = self._by_repo.get(source_norm)
        if source_binding is None:
            return AccessDecision(
                allowed=False,
                scope=scope,
                reason="unknown-repo",
                requester_repo=source_norm,
                target_repo=target_norm,
            )
        target_binding = self._by_repo.get(target_norm)
        if target_binding is None:
            return AccessDecision(
                allowed=False,
                scope=scope,
                reason="unknown-target-repo",
                project_id=source_binding.project_id,
                requester_repo=source_norm,
                target_repo=target_norm,
            )
        return self.authorize_access(
            source_repo,
            target_binding.project_id,
            scope=scope,
            target_repo=target_repo,
        )
