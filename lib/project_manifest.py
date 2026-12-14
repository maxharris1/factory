"""A versioned project manifest checked against trusted orch.yml settings."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from lib.factory_md import QA_PROFILES
from lib.journeys import ID as JOURNEY_ID
from lib.orch_yml import DEFAULT_INTAKE_LABEL, OrchConfig
from lib.orch_yml import Project as OrchProject
from lib.project_identity import (
    InvalidProjectIdError,
    InvalidRepoError,
    ProjectId,
    ProjectIdentityRegistry,
    UnknownRepoError,
    default_project_id,
    normalize_repo,
    project_id,
)
from lib.qa_capabilities import APP_SERVICES, ARTIFACTS, BROWSER, DATASTORE, FIXTURES
from lib.remote import RemoteError, plain_branch
from lib.secret_scan import PATTERNS as SECRET_PATTERNS

MANIFEST_VERSION = 1
CAPABILITIES = (APP_SERVICES, FIXTURES, DATASTORE, BROWSER, ARTIFACTS)
_PRODUCT_SOURCE_KINDS = ("github", "linear", "doc")
_TRACKER_KINDS = ("github", "linear")

_TOP_KEYS = (
    "version", "project", "trusted_ref", "repos", "product_source", "tracker",
    "intake", "review", "verification", "capabilities",
)
_REQUIRED_TOP = ("project", "trusted_ref", "repos", "product_source", "tracker", "review", "verification")
_SECRET_KEY = re.compile(r"secret|token|passw|api[_-]?key|private[_-]?key|credential", re.IGNORECASE)
_LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}(?:\[bot\])?$")
_TEXT = re.compile(r"^[^\x00-\x1f\x7f-\x9f]{1,255}$")
_OPAQUE_ID = re.compile(r"^[^\s\x00-\x1f\x7f-\x9f]{1,128}$")


@dataclass(frozen=True)
class ManifestFinding:
    field: str
    code: str
    message: str


@dataclass(frozen=True)
class ManifestRepo:
    repo: str
    base: str
    repo_id: str | None = None


@dataclass(frozen=True)
class ProductSource:
    kind: str
    location: str


@dataclass(frozen=True)
class Tracker:
    kind: str
    linear_project_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ManifestIntake:
    label: str | None = None
    linear_state: str | None = None


@dataclass(frozen=True)
class Verification:
    profile: str
    verify: str | None = None
    journeys: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProjectManifest:
    version: int
    project_id: ProjectId
    name: str | None
    trusted_ref: str
    repos: tuple[ManifestRepo, ...]
    product_source: ProductSource
    tracker: Tracker
    intake: ManifestIntake | None
    review_owners: tuple[str, ...]
    verification: Verification
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class ManifestResult:
    manifest: ProjectManifest | None
    findings: tuple[ManifestFinding, ...]


@dataclass(frozen=True)
class TrustedSettings:
    """What the factory already trusts: orch.yml registrations, approvers, feature-map journeys."""

    registrations: tuple[OrchProject, ...] = ()
    reviewers: frozenset[str] = frozenset()
    journeys: frozenset[str] = frozenset()
    registry: ProjectIdentityRegistry = field(default_factory=ProjectIdentityRegistry.empty)

    @classmethod
    def from_orch_config(
        cls,
        config: OrchConfig,
        *,
        journeys: Iterable[str] = (),
        registry: ProjectIdentityRegistry | None = None,
    ) -> TrustedSettings:
        return cls(
            registrations=config.projects,
            reviewers=frozenset(_reviewers(config)),
            journeys=frozenset(journeys),
            registry=registry if registry is not None else ProjectIdentityRegistry.empty(),
        )

    def registration(self, repo: str) -> OrchProject | None:
        norm = normalize_repo(repo)
        return next((p for p in self.registrations if normalize_repo(p.repo) == norm), None)


def _reviewers(config: OrchConfig) -> Iterable[str]:
    if config.approver_logins is not None:
        return config.approver_logins
    return config.trusted_logins.keys()


def import_registration(config: OrchConfig, repo: str) -> dict[str, Any]:
    """Read one orch.yml registration into manifest data without changing it."""
    trusted = TrustedSettings.from_orch_config(config)
    project = trusted.registration(repo)
    if project is None:
        raise UnknownRepoError(f"unregistered repository {repo!r}")
    linear_ids = sorted(project.linear_project_ids)
    data: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "project": {"id": default_project_id(project.repo)},
        "repos": [{"repo": project.repo}],
        "product_source": (
            {"kind": "linear", "location": linear_ids[0]}
            if linear_ids
            else {"kind": "github", "location": project.repo}
        ),
        "tracker": {"kind": "linear", "linear_project_ids": linear_ids} if linear_ids else {"kind": "github"},
        "review": {"owners": sorted(trusted.reviewers)},
        "verification": {"profile": "none"},
    }
    if project.factory_ref is not None:
        data["trusted_ref"] = project.factory_ref
    base = project.base_for(linear_ids[0] if linear_ids else None)
    if base is not None:
        data["repos"][0]["base"] = base
    if project.intake is not None:
        data["intake"] = (
            {"linear_state": project.intake.linear_state}
            if linear_ids
            else {"label": project.intake.label or DEFAULT_INTAKE_LABEL}
        )
    return data


def validate_manifest(data: object, trusted: TrustedSettings) -> ManifestResult:
    """Parse manifest data and check it against trusted settings; any finding withholds the manifest."""
    return _Validator(trusted).run(data)


def recheck_manifest(manifest: ProjectManifest, trusted: TrustedSettings) -> tuple[ManifestFinding, ...]:
    """Repeat every check of a parsed manifest that depends on trusted settings."""
    validator = _Validator(trusted)
    validator.check_owners([(f"review.owners[{i}]", login) for i, login in enumerate(manifest.review_owners)])
    validator.check_journeys(
        [(f"verification.journeys[{i}]", j) for i, j in enumerate(manifest.verification.journeys)]
    )
    validator.check_trusted(manifest)
    return tuple(validator.findings)


class _Validator:
    def __init__(self, trusted: TrustedSettings) -> None:
        self.trusted = trusted
        self.findings: list[ManifestFinding] = []
        self.secret_fields: set[str] = set()

    def add(self, where: str, code: str, message: str) -> None:
        self.findings.append(ManifestFinding(where, code, message))

    def run(self, data: object) -> ManifestResult:
        if not isinstance(data, Mapping):
            self.add("", "type", "the manifest must be a mapping")
            return ManifestResult(None, tuple(self.findings))
        self.scan_secrets(data, "")
        manifest = self.parse(data)
        if manifest is not None and not self.findings:
            self.check_trusted(manifest)
        if self.findings:
            return ManifestResult(None, tuple(self.findings))
        return ManifestResult(manifest, ())

    def scan_secrets(self, value: object, where: str) -> None:
        if isinstance(value, Mapping):
            for key, item in value.items():
                path = f"{where}.{key}" if where else str(key)
                if _SECRET_KEY.search(str(key)):
                    self.secret_fields.add(path)
                    self.add(path, "host-secret", f"{path} names a host-only secret; keep it on the host")
                else:
                    self.scan_secrets(item, path)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                self.scan_secrets(item, f"{where}[{index}]")
        elif isinstance(value, str):
            encoded = value.encode()
            for name, pattern in SECRET_PATTERNS:
                if pattern.search(encoded):
                    self.secret_fields.add(where)
                    self.add(where, "host-secret", f"{where} holds a {name} value; keep it on the host")
                    return

    def section(self, data: object, where: str, keys: tuple[str, ...]) -> Mapping | None:
        if not isinstance(data, Mapping):
            self.add(where, "type", f"{where} must be a mapping")
            return None
        for key in data:
            path = f"{where}.{key}" if where else str(key)
            if key not in keys and path not in self.secret_fields:
                self.add(path, "unknown-field", f"unknown field {path}")
        return data

    def text(self, value: object, where: str, *, required: bool = True) -> str | None:
        if value is None:
            if required:
                self.add(where, "required", f"{where} is required")
            return None
        if not isinstance(value, str) or _TEXT.fullmatch(value) is None or value != value.strip():
            self.add(where, "invalid", f"{where} must be a single-line string")
            return None
        return value if where not in self.secret_fields else None

    def strings(self, value: object, where: str, *, required: bool) -> list[tuple[str, str]] | None:
        if value is None or value == []:
            if required:
                self.add(where, "required", f"{where} needs at least one entry")
                return None
            return []
        if not isinstance(value, list):
            self.add(where, "type", f"{where} must be a list")
            return None
        items: list[tuple[str, str]] = []
        for index, item in enumerate(value):
            path = f"{where}[{index}]"
            text = self.text(item, path)
            if text is not None:
                items.append((path, text))
        return items

    def branch(self, value: object, where: str) -> str | None:
        text = self.text(value, where)
        if text is None:
            return None
        try:
            return plain_branch(text, where)
        except RemoteError:
            self.add(where, "invalid", f"{where} {text!r} is not a plain branch name")
            return None

    def parse(self, data: Mapping) -> ProjectManifest | None:
        version = data.get("version")
        if not isinstance(version, int) or isinstance(version, bool) or version != MANIFEST_VERSION:
            self.add("version", "unsupported-version", f"version must be {MANIFEST_VERSION}")
        self.section(data, "", _TOP_KEYS)
        for key in _REQUIRED_TOP:
            if data.get(key) is None:
                self.add(key, "required", f"{key} is required")
        if any(data.get(key) is None for key in _REQUIRED_TOP):
            return None

        pid, name = self.parse_project(data["project"])
        trusted_ref = self.branch(data["trusted_ref"], "trusted_ref")
        repos = self.parse_repos(data["repos"], trusted_ref)
        source = self.parse_product_source(data["product_source"])
        tracker = self.parse_tracker(data["tracker"])
        intake = self.parse_intake(data.get("intake"), tracker)
        owners = self.parse_review(data["review"])
        verification = self.parse_verification(data["verification"])
        capabilities = self.parse_capabilities(data.get("capabilities"))
        if self.findings:
            return None
        assert pid is not None and trusted_ref is not None and repos is not None
        assert source is not None and tracker is not None and owners is not None
        assert verification is not None and capabilities is not None
        return ProjectManifest(
            version=MANIFEST_VERSION,
            project_id=pid,
            name=name,
            trusted_ref=trusted_ref,
            repos=repos,
            product_source=source,
            tracker=tracker,
            intake=intake,
            review_owners=owners,
            verification=verification,
            capabilities=capabilities,
        )

    def parse_project(self, value: object) -> tuple[ProjectId | None, str | None]:
        section = self.section(value, "project", ("id", "name"))
        if section is None:
            return None, None
        raw_id = self.text(section.get("id"), "project.id")
        name = self.text(section.get("name"), "project.name", required=False)
        if raw_id is None:
            return None, name
        try:
            return project_id(raw_id), name
        except InvalidProjectIdError:
            self.add("project.id", "invalid", f"project.id {raw_id!r} is not a lowercase project id")
            return None, name

    def parse_repos(self, value: object, trusted_ref: str | None) -> tuple[ManifestRepo, ...] | None:
        if not isinstance(value, list):
            self.add("repos", "type", "repos must be a list")
            return None
        if not value:
            self.add("repos", "required", "repos needs at least one repository")
            return None
        repos: list[ManifestRepo] = []
        seen: set[str] = set()
        seen_ids: set[str] = set()
        for index, item in enumerate(value):
            where = f"repos[{index}]"
            section = self.section(item, where, ("repo", "base", "repo_id"))
            if section is None:
                continue
            repo = self.text(section.get("repo"), f"{where}.repo")
            base = (
                self.branch(section["base"], f"{where}.base")
                if section.get("base") is not None
                else trusted_ref
            )
            repo_id = self.repo_id(section.get("repo_id"), f"{where}.repo_id")
            if repo_id is not None:
                if repo_id in seen_ids:
                    self.add(f"{where}.repo_id", "duplicate-repo", f"repo_id {repo_id} is listed more than once")
                seen_ids.add(repo_id)
            if repo is None:
                continue
            try:
                norm = normalize_repo(repo)
            except InvalidRepoError:
                self.add(f"{where}.repo", "invalid", f"{where}.repo {repo!r} must be owner/name")
                continue
            if norm in seen:
                self.add(f"{where}.repo", "duplicate-repo", f"{repo} is listed more than once")
                continue
            seen.add(norm)
            if base is not None:
                repos.append(ManifestRepo(repo=repo, base=base, repo_id=repo_id))
        return tuple(repos)

    def repo_id(self, value: object, where: str) -> str | None:
        text = self.text(value, where, required=False)
        if text is not None and _OPAQUE_ID.fullmatch(text) is None:
            self.add(where, "invalid", f"{where} {text!r} must be one token without whitespace")
            return None
        return text

    def parse_product_source(self, value: object) -> ProductSource | None:
        section = self.section(value, "product_source", ("kind", "location"))
        if section is None:
            return None
        kind = self.choice(section.get("kind"), "product_source.kind", _PRODUCT_SOURCE_KINDS)
        location = self.text(section.get("location"), "product_source.location")
        if kind is None or location is None:
            return None
        if kind == "github":
            try:
                normalize_repo(location)
            except InvalidRepoError:
                self.add("product_source.location", "invalid", "a github product source names owner/name")
                return None
        return ProductSource(kind=kind, location=location)

    def parse_tracker(self, value: object) -> Tracker | None:
        section = self.section(value, "tracker", ("kind", "linear_project_ids"))
        if section is None:
            return None
        kind = self.choice(section.get("kind"), "tracker.kind", _TRACKER_KINDS)
        ids = self.strings(section.get("linear_project_ids"), "tracker.linear_project_ids", required=kind == "linear")
        if kind is None or ids is None:
            return None
        if kind == "github" and ids:
            self.add(
                "tracker.linear_project_ids",
                "incompatible-intake",
                "a github tracker takes no linear_project_ids",
            )
            return None
        return Tracker(kind=kind, linear_project_ids=tuple(text for _, text in ids))

    def parse_intake(self, value: object, tracker: Tracker | None) -> ManifestIntake | None:
        if value is None:
            return None
        section = self.section(value, "intake", ("label", "linear_state"))
        if section is None:
            return None
        label = self.text(section.get("label"), "intake.label", required=False)
        state = self.text(section.get("linear_state"), "intake.linear_state", required=False)
        if tracker is not None and tracker.kind == "github" and state is not None:
            self.add("intake.linear_state", "incompatible-intake", "a github tracker takes tickets by label")
            return None
        if tracker is not None and tracker.kind == "linear":
            if label is not None:
                self.add("intake.label", "incompatible-intake", "a linear tracker takes tickets by linear_state")
                return None
            if state is None:
                self.add("intake.linear_state", "required", "a linear tracker names its intake linear_state")
                return None
            return ManifestIntake(linear_state=state)
        return ManifestIntake(label=label or DEFAULT_INTAKE_LABEL)

    def parse_review(self, value: object) -> tuple[str, ...] | None:
        section = self.section(value, "review", ("owners",))
        if section is None:
            return None
        owners = self.strings(section.get("owners"), "review.owners", required=True)
        if not owners:
            return None
        for where, login in owners:
            if _LOGIN.fullmatch(login) is None:
                self.add(where, "invalid", f"{where} {login!r} is not a login")
        self.check_owners([(where, login) for where, login in owners if _LOGIN.fullmatch(login) is not None])
        return tuple(login for _, login in owners)

    def check_owners(self, owners: list[tuple[str, str]]) -> None:
        reviewers = {login.casefold() for login in self.trusted.reviewers}
        for where, login in owners:
            if login.casefold() not in reviewers:
                self.add(where, "untrusted-owner", f"{login} is not a trusted approver in orch.yml")

    def parse_verification(self, value: object) -> Verification | None:
        section = self.section(value, "verification", ("profile", "verify", "journeys"))
        if section is None:
            return None
        profile = self.choice(section.get("profile"), "verification.profile", QA_PROFILES)
        verify = self.text(section.get("verify"), "verification.verify", required=False)
        journeys = self.strings(section.get("journeys"), "verification.journeys", required=False)
        if journeys is None:
            return None
        for where, journey in journeys:
            if JOURNEY_ID.fullmatch(journey) is None:
                self.add(where, "invalid", f"{where} {journey!r} is not a journey id")
        self.check_journeys([(where, j) for where, j in journeys if JOURNEY_ID.fullmatch(j) is not None])
        if profile is None:
            return None
        return Verification(profile=profile, verify=verify, journeys=tuple(j for _, j in journeys))

    def check_journeys(self, journeys: list[tuple[str, str]]) -> None:
        for where, journey in journeys:
            if journey not in self.trusted.journeys:
                self.add(where, "absent-journey", f"journey {journey} is not in the feature map")

    def parse_capabilities(self, value: object) -> tuple[str, ...] | None:
        items = self.strings(value, "capabilities", required=False)
        if items is None:
            return None
        seen: set[str] = set()
        for where, name in items:
            if name not in CAPABILITIES:
                self.add(where, "invalid", f"{where} {name!r} is not one of: {', '.join(CAPABILITIES)}")
            elif name in seen:
                self.add(where, "duplicate", f"{name} is listed more than once")
            seen.add(name)
        return tuple(name for _, name in items)

    def choice(self, value: object, where: str, allowed: tuple[str, ...]) -> str | None:
        text = self.text(value, where)
        if text is not None and text not in allowed:
            self.add(where, "invalid", f"{where} {text!r} is not one of: {', '.join(allowed)}")
            return None
        return text

    def check_trusted(self, manifest: ProjectManifest) -> None:
        self.check_identities(manifest.repos)
        for index, entry in enumerate(manifest.repos):
            self.check_owner(manifest.project_id, entry, f"repos[{index}].repo")
            self.check_repo_id(manifest.project_id, entry, f"repos[{index}].repo_id")
            project = self.trusted.registration(entry.repo)
            if project is None:
                continue
            self.check_refs(manifest, entry, project, f"repos[{index}].base")
            self.check_intake(manifest, project)

    def check_identities(self, repos: tuple[ManifestRepo, ...]) -> None:
        """Two entries that resolve to one repo_id, stated or bound in the registry, name one repository."""
        seen: dict[str, int] = {}
        for index, entry in enumerate(repos):
            repo_id = entry.repo_id
            if repo_id is None:
                try:
                    repo_id = self.trusted.registry.resolve_binding(entry.repo).repo_id
                except UnknownRepoError:
                    pass
            if repo_id is None:
                continue
            if repo_id in seen:
                field_name = "repo_id" if entry.repo_id is not None else "repo"
                self.add(
                    f"repos[{index}].{field_name}",
                    "duplicate-repo",
                    f"{entry.repo} and repos[{seen[repo_id]}] both resolve to repo_id {repo_id}",
                )
            else:
                seen[repo_id] = index

    def check_owner(self, pid: ProjectId, entry: ManifestRepo, where: str) -> None:
        try:
            binding = self.trusted.registry.resolve_binding(entry.repo)
        except UnknownRepoError:
            return
        if binding.binding_source == "explicit" and binding.project_id != pid:
            self.add(where, "duplicate-repo", f"{entry.repo} already belongs to project {binding.project_id}")

    def check_repo_id(self, pid: ProjectId, entry: ManifestRepo, where: str) -> None:
        if entry.repo_id is None:
            return
        try:
            bound = self.trusted.registry.resolve_binding(entry.repo)
        except UnknownRepoError:
            pass
        else:
            if bound.repo_id is not None and bound.repo_id != entry.repo_id:
                self.add(where, "duplicate-repo", f"{entry.repo} is already identified by repo_id {bound.repo_id}")
                return
        try:
            binding = self.trusted.registry.resolve_binding_by_id(entry.repo_id)
        except UnknownRepoError:
            return
        if binding.project_id != pid and binding.normalized_repo != normalize_repo(entry.repo):
            self.add(
                where,
                "duplicate-repo",
                f"repo_id {entry.repo_id} already identifies {binding.repo} in project {binding.project_id}",
            )

    def check_refs(self, manifest: ProjectManifest, entry: ManifestRepo, project: OrchProject, where: str) -> None:
        if project.factory_ref is not None and manifest.trusted_ref != project.factory_ref:
            self.add(
                "trusted_ref",
                "trusted-ref-mismatch",
                f"orch.yml trusts {project.factory_ref} for {project.repo}, not {manifest.trusted_ref}",
            )
        selected = manifest.tracker.linear_project_ids if manifest.tracker.kind == "linear" else (None,)
        allowed = {base for base in (project.base_for(lid) for lid in selected) if base is not None}
        if allowed and entry.base not in allowed:
            self.add(
                where,
                "base-mismatch",
                f"orch.yml bases {project.repo} on {', '.join(sorted(allowed))}, not {entry.base}",
            )

    def check_intake(self, manifest: ProjectManifest, project: OrchProject) -> None:
        registered_linear = bool(project.linear_project_ids)
        if registered_linear != (manifest.tracker.kind == "linear"):
            expected = "linear" if registered_linear else "github"
            self.add("tracker.kind", "incompatible-intake", f"orch.yml tracks {project.repo} in {expected}")
            return
        for index, lid in enumerate(manifest.tracker.linear_project_ids):
            if lid not in project.linear_project_ids:
                self.add(
                    f"tracker.linear_project_ids[{index}]",
                    "incompatible-intake",
                    f"orch.yml does not tie {lid} to {project.repo}",
                )
        if manifest.intake is None:
            return
        if project.intake is None:
            self.add("intake", "incompatible-intake", f"orch.yml takes no intake for {project.repo}")
        elif registered_linear:
            if (manifest.intake.linear_state or "").casefold() != (project.intake.linear_state or "").casefold():
                self.add(
                    "intake.linear_state",
                    "incompatible-intake",
                    f"orch.yml takes {project.repo} tickets in state {project.intake.linear_state}",
                )
        else:
            registered = project.intake.label or DEFAULT_INTAKE_LABEL
            if (manifest.intake.label or "").casefold() != registered.casefold():
                self.add(
                    "intake.label",
                    "incompatible-intake",
                    f"orch.yml takes {project.repo} tickets labelled {registered}",
                )
