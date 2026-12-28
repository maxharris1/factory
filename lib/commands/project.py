from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
import types
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import MISSING, asdict, dataclass, fields, is_dataclass, replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, NamedTuple, NewType, Union, get_args, get_origin, get_type_hints

import yaml

from lib.commands import common
from lib.factory_md import QaConfig, parse_factory_md
from lib.journeys import map_ids, skill_dir
from lib.load import load_yaml
from lib.markdown_fences import non_fenced_lines
from lib.orch_yml import OrchConfig
from lib import config_home, project_drift
from lib.project_adoption import AdoptionReport, discover_project
from lib.project_identity import (
    InvalidRepoError,
    ProjectId,
    ProjectIdentityRegistry,
    UnknownRepoError,
    normalize_repo,
    split_repo,
)
from lib.project_manifest import ProjectManifest, TrustedSettings, import_registration, validate_manifest
from lib.project_pilot import PilotApproval, PilotReport, PilotRun, assess_pilot
from lib.project_profiles import PROFILES, render_profile
from lib.project_provision import (
    ProvisionApproval,
    ProvisionHaltError,
    ProvisionMarker,
    ProvisionTracker,
    RemoteFile,
    RemoteRepo,
    StagedRegistration,
    apply_plan,
)
from lib.project_readiness import Proof, QaRun, Readiness, assess
from lib.project_provision_plan import (
    ADOPT,
    CREATE,
    VISIBILITIES,
    Blocker,
    FileAction,
    Operation,
    ProvisionPlan,
    ProvisionRequest,
    RegistrationChange,
    preview,
    render,
)
from lib.remote import RemoteError, plain_branch
from lib.self_deploy import own_repo
from lib.ticket_check_git import GitCheckoutError, git_tree_blobs, resolve_checkout_root, resolve_trusted_revision

SECTIONS = ("Vision", "Users", "Exclusions", "Proof journeys", "Open decisions")
_NAMES = {name.casefold(): name for name in SECTIONS}


class _Link(NamedTuple):
    own: tuple[str, ...]
    upstream: tuple[str, ...]


_MANIFEST_SHA = ("manifest", "sha256")
_PLAN_DIGEST = ("plan", "digest")
_Stage = tuple[str, tuple[_Link, ...]]
_STAGES: tuple[_Stage, ...] = (
    ("plan", (_Link(("manifest_sha256",), _MANIFEST_SHA),)),
    ("approval", (_Link(("digest",), _PLAN_DIGEST),)),
    ("apply", (_Link(("digest",), _PLAN_DIGEST),)),
    ("activation", (_Link(("plan_digest",), _PLAN_DIGEST), _Link(("manifest_sha256",), _MANIFEST_SHA))),
)
_REDO = {"plan": "plan", "approval": "apply", "apply": "apply", "activation": "activate"}
_ABSENT = object()
_DISCOVERY_MODES = {"init": CREATE, "adopt": ADOPT}
_PLAN_NESTED_ITEMS: dict[str, type[Any]] = {
    "registration": RegistrationChange,
    "files": FileAction,
    "operations": Operation,
    "blockers": Blocker,
}
_PLAN_STR_TUPLES = frozenset({"labels", "checks", "access", "host_tasks"})
_MISSING_PLAN_ERROR = "missing or invalid recorded plan; run orch project plan first"


@dataclass(frozen=True)
class _PilotInput:
    approval: PilotApproval | None = None
    run: PilotRun | None = None


@dataclass(frozen=True)
class _EvidenceInput:
    proofs: tuple[Proof, ...] = ()
    qa_runs: tuple[QaRun, ...] = ()
    pilot: _PilotInput | None = None
    revision: str | None = None
    recorded: date | None = None


@dataclass(frozen=True)
class _Assessment:
    progress: dict[str, Any]
    raw_progress: str
    trusted: TrustedSettings
    manifest: ProjectManifest
    readiness: Readiness
    report: PilotReport
    pilot_head: str | None
    evidence_sha256: str
    factory_sha256: str | None
    evidence: _EvidenceInput
    drift: list[dict[str, Any]] | None = None


class LocalTracker:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, *parts: str, under: Path | None = None) -> Path:
        root = self.root.resolve()
        base = root if under is None else under.resolve()
        if not base.is_relative_to(root):
            raise ValueError(f"path escapes rehearsal root: {base}")
        candidate = base
        for part in parts:
            if not part or part.startswith("/") or "\x00" in part or ".." in Path(part).parts:
                raise ValueError(f"invalid path component: {part!r}")
            candidate = candidate / part
        resolved = candidate.resolve()
        if resolved == base or not resolved.is_relative_to(base) or not resolved.is_relative_to(root):
            raise ValueError(f"path escapes rehearsal root: {'/'.join(parts)!r}")
        return resolved

    def _repo_dir(self, repo: str) -> Path:
        owner, name = split_repo(repo)
        return self._path(owner, name)

    def _branch_dir(self, repo: str, branch: str) -> Path:
        branches = self._path("branches", under=self._repo_dir(repo))
        return self._path(branch, under=branches)

    def _file_path(self, repo: str, branch: str, path: str) -> Path:
        return self._path(path, under=self._branch_dir(repo, branch))

    def get_repo(self, repo: str) -> RemoteRepo | None:
        name = normalize_repo(repo)
        repo_dir = self._repo_dir(name)
        if not repo_dir.exists() and not repo_dir.is_symlink():
            return None
        if not repo_dir.is_dir():
            return RemoteRepo(name, "", "", None)
        path = self._path("repo.json", under=repo_dir)
        if not path.is_file():
            return RemoteRepo(name, "", "", None)
        data = json.loads(path.read_text(encoding="utf-8"))
        raw_marker = data.get("marker")
        marker = (
            None
            if raw_marker is None
            else ProvisionMarker(ProjectId(raw_marker["project_id"]), raw_marker["plan_digest"])
        )
        return RemoteRepo(data["repo"], data["repo_id"], data["visibility"], marker)

    def assigned_repo_id(self, repo: str) -> str:
        return f"local-{sha256(normalize_repo(repo).encode('utf-8')).hexdigest()[:16]}"

    def create_repo(self, repo: str, visibility: str, marker: ProvisionMarker) -> RemoteRepo:
        name = normalize_repo(repo)
        repo_dir = self._repo_dir(name)
        if repo_dir.exists() or repo_dir.is_symlink():
            raise ProvisionHaltError("repository-exists")
        path = self._path("repo.json", under=repo_dir)
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            repo_dir.mkdir(exist_ok=False)
        except FileExistsError as exc:
            raise ProvisionHaltError("repository-exists") from exc
        remote = RemoteRepo(name, self.assigned_repo_id(name), visibility, marker)
        try:
            with path.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps(asdict(remote), indent=2, sort_keys=True) + "\n")
        except BaseException:
            path.unlink(missing_ok=True)
            repo_dir.rmdir()
            raise
        return remote

    def branch_exists(self, repo: str, branch: str) -> bool:
        return self._branch_dir(repo, branch).is_dir()

    def create_branch(self, repo: str, branch: str) -> None:
        self._branch_dir(repo, branch).mkdir(parents=True, exist_ok=True)

    def list_files(self, repo: str, branch: str) -> Mapping[str, RemoteFile]:
        branch_dir = self._branch_dir(repo, branch)
        if not branch_dir.is_dir():
            return {}
        files: dict[str, RemoteFile] = {}
        for entry in sorted(branch_dir.rglob("*")):
            if entry.is_symlink() and not entry.resolve().is_relative_to(branch_dir):
                raise ValueError(f"path escapes rehearsal root: {entry}")
            if entry.is_file():
                rel = entry.relative_to(branch_dir).as_posix()
                files[rel] = RemoteFile(entry.read_bytes(), bool(entry.stat().st_mode & 0o100))
        return files

    def get_file(self, repo: str, branch: str, path: str) -> RemoteFile | None:
        target = self._file_path(repo, branch, path)
        if not target.is_file():
            return None
        return RemoteFile(target.read_bytes(), bool(target.stat().st_mode & 0o100))

    def create_file(self, repo: str, branch: str, path: str, content: bytes, executable: bool) -> bool:
        target = self._file_path(repo, branch, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open("xb") as handle:
                handle.write(content)
        except FileExistsError:
            return False
        target.chmod(0o755 if executable else 0o644)
        return True

    def _labels(self, repo: str) -> list[str]:
        path = self._path("labels.json", under=self._repo_dir(repo))
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
            raise ValueError(f"{path}: expected a JSON list of labels")
        return data

    def has_label(self, repo: str, label: str) -> bool:
        return label in self._labels(repo)

    def create_label(self, repo: str, label: str) -> None:
        current = self._labels(repo)
        if label in current:
            return
        path = self._path("labels.json", under=self._repo_dir(repo))
        _write_atomic(path, json.dumps(sorted({*current, label}), indent=2) + "\n")

    def get_staged_registration(self, repo: str) -> StagedRegistration | None:
        path = self._path("registration.json", under=self._repo_dir(repo))
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        changes = tuple(RegistrationChange(**item) for item in data["changes"])
        return StagedRegistration(
            repo=data["repo"],
            project_id=ProjectId(data["project_id"]),
            plan_digest=data["plan_digest"],
            changes=changes,
        )

    def stage_registration(self, registration: StagedRegistration) -> None:
        path = self._path("registration.json", under=self._repo_dir(registration.repo))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(asdict(registration), indent=2, sort_keys=True) + "\n")


def record_findings(text: str) -> list[str]:
    content: dict[str, bool] = {}
    current = None
    for line in non_fenced_lines(text):
        heading = re.fullmatch(r"#{1,6}\s+(.+?)(?:\s+#+)?", line.strip())
        label, colon, inline = (heading[1] if heading else line).partition(":")
        section = _NAMES.get(label.strip().casefold())
        if section and (heading or colon):
            current = section
            content.setdefault(current, False)
            line = inline
        if current and line.strip():
            content[current] = True

    findings = []
    for section in SECTIONS:
        if section not in content:
            findings.append(f"missing section: {section}")
        elif not content[section]:
            findings.append(f"empty section: {section}")
    return findings


def _checkout_journeys(checkout: Path, data: object) -> frozenset[str]:
    if not isinstance(data, Mapping):
        return frozenset()
    trusted_ref = data.get("trusted_ref")
    verification = data.get("verification")
    verify = verification.get("verify") if isinstance(verification, Mapping) else None
    if not isinstance(trusted_ref, str) or not isinstance(verify, str) or not verify:
        return frozenset()
    try:
        plain_branch(trusted_ref, "trusted_ref")
    except RemoteError:
        return frozenset()
    revision = resolve_trusted_revision(checkout, trusted_ref)
    blobs = git_tree_blobs(checkout, revision)
    directory = skill_dir(blobs, verify)
    if directory is None:
        return frozenset()
    prefix = f"{directory}/features/"
    return map_ids(
        path[len(prefix):]
        for path in blobs
        if path.startswith(prefix) and "/" not in path[len(prefix):]
    )


def _trusted(
    config: OrchConfig,
    features_dir: Path | None,
    *,
    checkout: Path | None = None,
    data: object = None,
) -> TrustedSettings:
    registry = ProjectIdentityRegistry.from_orch_config(config)
    if features_dir is not None:
        journeys: Iterable[str] = map_ids(p.name for p in features_dir.iterdir() if p.is_file())
    elif checkout is not None:
        journeys = _checkout_journeys(checkout, data)
    else:
        journeys = ()
    return TrustedSettings.from_orch_config(config, journeys=journeys, registry=registry)


def _registered(data: object, trusted: TrustedSettings) -> list[str]:
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, list):
        return []
    findings = []
    for entry in repos:
        repo = entry.get("repo") if isinstance(entry, dict) else None
        if not isinstance(repo, str):
            continue
        try:
            if trusted.registration(repo) is None:
                trusted.registry.resolve_binding(repo)
        except (InvalidRepoError, UnknownRepoError):
            continue
        findings.append(f"{repo} is already registered in orch.yml; adopt it instead")
    return findings


def _guard_state(
    state: Path,
    *,
    inputs: Iterable[Path | None] = (),
    directories: Iterable[tuple[Path | None, str]] = (),
) -> Path:
    path = state / "progress.json"
    resolved_path = path.resolve()
    resolved_state = state.resolve()
    for item in inputs:
        if item is not None and resolved_path == item.resolve():
            raise ValueError(f"{path} would overwrite an input")
    for directory, label in directories:
        if directory is not None:
            resolved_dir = directory.resolve()
            if resolved_state.is_relative_to(resolved_dir) or resolved_path.is_relative_to(resolved_dir):
                raise ValueError(f"{path} would write into {label}")
    return path


def _load_manifest_data(path: Path) -> tuple[object, str]:
    raw = path.read_bytes()
    return load_yaml(raw.decode("utf-8")), sha256(raw).hexdigest()


def _parse_as_of(value: str | None) -> date:
    if value is None:
        return date.today()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"invalid --as-of date {value!r}; expected YYYY-MM-DD")
    return date.fromisoformat(value)


def _resolve_checkout(path: Path) -> Path:
    if not path.is_dir():
        raise GitCheckoutError(f"checkout directory not found: {path}")
    return resolve_checkout_root(path)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(text)
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


@contextmanager
def _locked(directory: Path) -> Iterator[None]:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _save_progress(path: Path, text: str, *, expected: str | None) -> bool:
    """Replace progress.json only while it still holds `expected`, or is still absent when that is None."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path.parent):
        if _read_text(path) != expected:
            return False
        _write_atomic(path, text)
    return True


def _at(value: object, path: tuple[str, ...], missing: object) -> object:
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return missing
        value = value[key]
    return value


def _reconcile(progress: Mapping[str, Any], stages: tuple[_Stage, ...] = _STAGES) -> tuple[dict[str, Any], list[str]]:
    kept = dict(progress)
    dropped = []
    for name, links in stages:
        if name in kept and any(_at(kept[name], link.own, _ABSENT) != _at(kept, link.upstream, None) for link in links):
            del kept[name]
            dropped.append(name)
    return kept, dropped


def _report_stages(reused: list[str], dropped: list[str]) -> None:
    if reused:
        print(f"Reusing recorded {', '.join(reused)}", file=sys.stderr)
    if dropped:
        redo = ", ".join(dict.fromkeys(_REDO[name] for name in dropped))
        print(f"Dropped stale {', '.join(dropped)} (re-run orch project {redo})", file=sys.stderr)


def _planned_checkout(progress: Mapping[str, Any]) -> Path:
    recorded = progress["plan"].get("checkout", _at(progress, ("discovery", "checkout"), None))
    if not isinstance(recorded, str) or not recorded:
        raise ProvisionHaltError("stale-plan")
    return Path(recorded)


def _replans_to(
    progress: Mapping[str, Any],
    manifest: ProjectManifest,
    config: OrchConfig,
    features_dir: Path | None,
) -> bool:
    try:
        plan, request = _recorded_plan(progress)
        checkout = _resolve_checkout(_planned_checkout(progress)) if plan.mode == ADOPT else None
        trusted = _trusted(config, features_dir, checkout=checkout, data=progress["manifest"]["data"])
        return preview(manifest, trusted, request, repo=plan.repo, checkout=checkout).digest == plan.digest
    except (ValueError, GitCheckoutError):
        return False


def _save_carried(
    path: Path,
    progress: dict[str, Any],
    command: str,
    doing: str,
    replans: Callable[[Mapping[str, Any]], bool],
) -> dict[str, Any]:
    raw = _read_text(path)
    try:
        prior = _parse_progress(path, raw) if raw is not None else {}
    except ValueError:
        prior = {}
    candidate = progress | {name: prior[name] for name, _ in _STAGES if name in prior}
    stale = []
    if "plan" in candidate and not replans(candidate):
        del candidate["plan"]
        stale.append("plan")
    kept, dropped = _reconcile(candidate)
    if not _save_progress(path, json.dumps(kept, indent=2, sort_keys=True) + "\n", expected=raw):
        raise ValueError(f"{path} changed while {doing}; run orch project {command} again")
    _report_stages([name for name, _ in _STAGES if name in kept], [*stale, *dropped])
    return kept


def _format_adoption(report: AdoptionReport, path: Path) -> str:
    lines = [
        f"Adopted {report.project_id} ({report.repo} at {report.revision})",
        f"Product facts: {len(report.product_map)}, architecture facts: {len(report.architecture)}, "
        f"verification facts: {len(report.verification)}",
    ]
    if report.questions:
        lines.append("Questions:")
        lines.extend(f"- {q.code}: {q.prompt}" for q in report.questions)
    else:
        lines.append("Questions: none")
    lines.append(f"Saved progress to {path}")
    return "\n".join(lines) + "\n"


def _init(args: argparse.Namespace) -> int:
    config = common._runtime_config(args.orch)
    trusted = _trusted(config, args.features_dir)
    record = args.record.read_bytes()
    findings = record_findings(record.decode("utf-8"))
    try:
        data, manifest_sha = _load_manifest_data(args.manifest)
        result = validate_manifest(data, trusted)
    except (yaml.YAMLError, RecursionError):
        print(*findings, f"{args.manifest}: invalid YAML", sep="\n", file=sys.stderr)
        return 1

    findings.extend(f"{f.field} {f.code}: {f.message}" for f in result.findings)
    findings.extend(_registered(data, trusted))
    if findings:
        print(*findings, sep="\n", file=sys.stderr)
        return 1

    manifest = result.manifest
    assert manifest is not None
    record_path = args.record.resolve()
    path = _guard_state(
        args.state,
        inputs=(record_path, args.manifest, args.orch),
        directories=((args.features_dir, "the feature map"),),
    )

    progress = {
        "version": 1,
        "manifest": {
            "data": data,
            "sha256": manifest_sha,
            "project_id": manifest.project_id,
            "repos": [entry.repo for entry in manifest.repos],
        },
        "discovery": {
            "mode": "init",
            "record_path": str(record_path),
            "record_sha256": sha256(record).hexdigest(),
        },
    }
    progress = _save_carried(
        path, progress, "init", "initializing", lambda saved: _replans_to(saved, manifest, config, args.features_dir),
    )
    if args.json:
        print(json.dumps(progress, indent=2, sort_keys=True))
    else:
        print(f"Validated {manifest.project_id}. Saved progress to {path}")
    return 0


def _adopt(args: argparse.Namespace) -> int:
    as_of = _parse_as_of(args.as_of)
    checkout = _resolve_checkout(args.checkout)
    config = common._runtime_config(args.orch)
    record_bytes = args.record.read_bytes() if args.record is not None else None
    findings = record_findings(record_bytes.decode("utf-8")) if record_bytes is not None else []

    try:
        if args.manifest is not None:
            data, manifest_sha = _load_manifest_data(args.manifest)
        else:
            repo = own_repo(checkout)
            if repo is None:
                raise ValueError("checkout has no recognized repository origin")
            data = import_registration(config, repo)
            manifest_sha = sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()
        trusted = _trusted(config, args.features_dir, checkout=checkout, data=data)
        result = validate_manifest(data, trusted)
    except (yaml.YAMLError, RecursionError):
        print(*findings, f"{args.manifest}: invalid YAML", sep="\n", file=sys.stderr)
        return 1
    findings.extend(f"{f.field} {f.code}: {f.message}" for f in result.findings)
    if findings:
        print(*findings, sep="\n", file=sys.stderr)
        return 1

    manifest = result.manifest
    assert manifest is not None
    path = _guard_state(
        args.state,
        inputs=(args.record, args.manifest, args.orch),
        directories=(
            (args.features_dir, "the feature map"),
            (args.checkout, "the checkout"),
            (checkout, "the checkout"),
        ),
    )
    report = discover_project(checkout, manifest, trusted.registry, as_of=as_of)

    progress = {
        "version": 1,
        "manifest": {
            "data": data,
            "sha256": manifest_sha,
            "project_id": manifest.project_id,
            "repos": [entry.repo for entry in manifest.repos],
        },
        "discovery": {
            "mode": "adopt",
            "record_path": str(args.record.resolve()) if args.record is not None else None,
            "record_sha256": sha256(record_bytes).hexdigest() if record_bytes is not None else None,
            "checkout": str(checkout.resolve()),
            "as_of": as_of.isoformat(),
            "revision": report.revision,
        },
    }
    progress = _save_carried(
        path, progress, "adopt", "adopting", lambda saved: _replans_to(saved, manifest, config, args.features_dir),
    )
    if args.json:
        print(json.dumps({"progress": progress, "report": asdict(report)}, indent=2, sort_keys=True))
    else:
        print(_format_adoption(report, path), end="")
    return 0


def _load_progress(state: Path) -> dict[str, Any]:
    return _read_progress(state)[0]


def _read_progress(state: Path) -> tuple[dict[str, Any], str]:
    progress_path = state / "progress.json"
    raw_progress = progress_path.read_text(encoding="utf-8")
    return _parse_progress(progress_path, raw_progress), raw_progress


def _parse_progress(progress_path: Path, raw_progress: str) -> dict[str, Any]:
    try:
        progress = json.loads(raw_progress)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{progress_path}: invalid JSON: {exc.msg}") from exc
    if not isinstance(progress, dict) or progress.get("version") != 1:
        raise ValueError(f"{progress_path}: expected a version 1 progress object")
    manifest_entry = progress.get("manifest")
    if (
        not isinstance(manifest_entry, dict)
        or "data" not in manifest_entry
        or not isinstance(manifest_entry.get("sha256"), str)
    ):
        raise ValueError(f"{progress_path}: missing manifest record")
    discovery = progress.get("discovery")
    if discovery is not None and not isinstance(discovery, dict):
        raise ValueError(f"{progress_path}: invalid discovery record")
    return progress


def _recorded_plan(progress: Mapping[str, Any]) -> tuple[ProvisionPlan, ProvisionRequest]:
    record = progress.get("plan")
    if not isinstance(record, dict):
        raise ValueError(_MISSING_PLAN_ERROR)
    raw_plan = record.get("plan")
    raw_request = record.get("request")
    if not isinstance(raw_plan, dict) or not isinstance(raw_request, dict):
        raise ValueError(_MISSING_PLAN_ERROR)

    raw_owners = raw_request.get("create_owners")
    if not isinstance(raw_owners, list) or not all(isinstance(owner, str) for owner in raw_owners):
        raise ValueError(_MISSING_PLAN_ERROR)
    try:
        request = ProvisionRequest(**{**raw_request, "create_owners": frozenset(raw_owners)})
    except TypeError as exc:
        raise ValueError(_MISSING_PLAN_ERROR) from exc
    if (
        not isinstance(request.mode, str)
        or not isinstance(request.profile, str)
        or (request.visibility is not None and not isinstance(request.visibility, str))
    ):
        raise ValueError(_MISSING_PLAN_ERROR)

    converted: dict[str, Any] = {}
    for key, value in raw_plan.items():
        if key in _PLAN_NESTED_ITEMS:
            if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
                raise ValueError(_MISSING_PLAN_ERROR)
            item_cls = _PLAN_NESTED_ITEMS[key]
            try:
                converted[key] = tuple(item_cls(**item) for item in value)
            except TypeError as exc:
                raise ValueError(_MISSING_PLAN_ERROR) from exc
        elif key in _PLAN_STR_TUPLES:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(_MISSING_PLAN_ERROR)
            converted[key] = tuple(value)
        else:
            converted[key] = value
    try:
        plan = ProvisionPlan(**converted)
    except TypeError as exc:
        raise ValueError(_MISSING_PLAN_ERROR) from exc
    return plan, request


def _plan(args: argparse.Namespace) -> int:
    progress, raw_progress = _read_progress(args.state)
    manifest_entry = progress["manifest"]
    discovery = progress.get("discovery")

    mode = args.mode
    if mode is None:
        recorded_mode = discovery.get("mode") if isinstance(discovery, dict) else None
        mode = _DISCOVERY_MODES.get(recorded_mode) if isinstance(recorded_mode, str) else None
    if mode is None:
        raise ValueError("pass --mode create or --mode adopt")

    checkout_arg: Path | None = args.checkout
    if checkout_arg is None and mode == ADOPT and isinstance(discovery, dict):
        recorded_checkout = discovery.get("checkout")
        if isinstance(recorded_checkout, str) and recorded_checkout:
            checkout_arg = Path(recorded_checkout)
    checkout: Path | None = None
    if checkout_arg is not None:
        if mode == CREATE:
            raise ValueError("adoption reads a local checkout; creation must not name one")
        checkout = _resolve_checkout(checkout_arg)

    owners: list[str] = []
    for raw_owner in args.create_owner:
        cleaned = raw_owner.strip().lower()
        if not cleaned:
            raise ValueError("--create-owner must not be empty")
        owners.append(cleaned)

    config = common._runtime_config(args.orch)
    data = manifest_entry["data"]
    trusted = _trusted(config, args.features_dir, checkout=checkout, data=data)
    result = validate_manifest(data, trusted)
    if result.findings:
        print(*(f"{f.field} {f.code}: {f.message}" for f in result.findings), sep="\n", file=sys.stderr)
        return 1
    manifest = result.manifest
    assert manifest is not None

    record_path_str = discovery.get("record_path") if isinstance(discovery, dict) else None
    record_path = Path(record_path_str) if isinstance(record_path_str, str) and record_path_str else None
    path = _guard_state(
        args.state,
        inputs=(args.orch, record_path),
        directories=(
            (args.features_dir, "the feature map"),
            (checkout_arg, "the checkout"),
            (checkout, "the checkout"),
        ),
    )

    request = ProvisionRequest(
        mode=mode,
        profile=args.profile,
        visibility=args.visibility,
        create_owners=frozenset(owners),
    )
    provision_plan = preview(manifest, trusted, request, repo=args.repo, checkout=checkout)
    dry_run = render(provision_plan)
    plan_record = {
        "request": {
            "mode": request.mode,
            "profile": request.profile,
            "visibility": request.visibility,
            "create_owners": sorted(request.create_owners),
        },
        "plan": asdict(provision_plan),
        "digest": provision_plan.digest,
        "dry_run": dry_run,
        "manifest_sha256": manifest_entry["sha256"],
    }
    if checkout is not None:
        plan_record["checkout"] = str(checkout.resolve())
    updated, dropped = _reconcile({**progress, "plan": plan_record}, _STAGES[1:])
    if not _save_progress(path, json.dumps(updated, indent=2, sort_keys=True) + "\n", expected=raw_progress):
        raise ValueError(f"{path} changed while planning; run orch project plan again")
    previous = progress.get("plan")
    same = isinstance(previous, dict) and previous.get("digest") == provision_plan.digest
    reused = [f"plan {provision_plan.digest[:12]}"] if same else []
    _report_stages([*reused, *(name for name, _ in _STAGES[1:] if name in updated)], dropped)
    if args.json:
        print(json.dumps(plan_record, indent=2, sort_keys=True))
    else:
        print(dry_run, end="")
    return 0


class _CountingTracker:
    def __init__(self, inner: ProvisionTracker) -> None:
        self._inner = inner
        self.writes = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def create_repo(self, repo: str, visibility: str, marker: ProvisionMarker) -> RemoteRepo:
        self.writes += 1
        return self._inner.create_repo(repo, visibility, marker)

    def create_branch(self, repo: str, branch: str) -> None:
        self.writes += 1
        self._inner.create_branch(repo, branch)

    def create_file(self, repo: str, branch: str, path: str, content: bytes, executable: bool) -> bool:
        self.writes += 1
        return self._inner.create_file(repo, branch, path, content, executable)

    def create_label(self, repo: str, label: str) -> None:
        self.writes += 1
        self._inner.create_label(repo, label)

    def stage_registration(self, registration: StagedRegistration) -> None:
        self.writes += 1
        self._inner.stage_registration(registration)


def _verify_adopt_plan(
    plan: ProvisionPlan,
    manifest: ProjectManifest,
    trusted: TrustedSettings,
    request: ProvisionRequest,
    approval: ProvisionApproval,
    checkout: Path,
) -> None:
    if (
        approval.digest != plan.digest
        or approval.approver.casefold() not in {login.casefold() for login in trusted.reviewers}
    ):
        raise ProvisionHaltError("unapproved")
    if not plan.ready:
        raise ProvisionHaltError("blocked")
    try:
        current = preview(manifest, trusted, request, repo=plan.repo, checkout=checkout)
    except ValueError as exc:
        raise ProvisionHaltError("stale-plan") from exc
    if current.digest != plan.digest:
        raise ProvisionHaltError("stale-plan")
    if current != plan:
        raise ProvisionHaltError("plan-mismatch")


def _remaining(
    plan: ProvisionPlan, tracker: ProvisionTracker | None = None, *, wanted: Mapping[str, RemoteFile] | None = None,
) -> list[str]:
    if plan.mode == ADOPT:
        return [f"{op.kind}: {op.target}" for op in plan.operations]
    assert tracker is not None
    repo, branch = plan.repo, plan.branch
    remote = tracker.get_repo(repo)
    marker = remote.marker if remote else None
    if marker is not None and marker.plan_digest != plan.digest:
        marker = None
    steps = []
    if marker is None:
        steps.append(f"create-repository {repo}")
    has_branch = marker is not None and tracker.branch_exists(repo, branch)
    if not has_branch:
        steps.append(f"create-branch {branch}")
    for item in plan.files:
        if item.action != "add":
            continue
        actual = tracker.get_file(repo, branch, item.path) if has_branch else None
        if actual is None or (wanted is not None and actual != wanted[item.path]):
            steps.append(f"seed-file {item.path}")
    for label in plan.labels:
        if marker is None or not tracker.has_label(repo, label):
            steps.append(f"ensure-label {label}")
    if marker is None or tracker.get_staged_registration(repo) != StagedRegistration(
        repo, marker.project_id, plan.digest, plan.registration,
    ):
        steps.append(f"stage-registration {repo}")
    return steps


def _format_apply(record: Mapping[str, Any], path: Path, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(record, indent=2, sort_keys=True))
        return
    if record["mode"] == ADOPT:
        summary = f"Adopt apply for {record['repo']} ({record['branch']}). No remote or checkout writes"
    elif record["halt"] is None:
        labels = ", ".join(record["labels"]) or "none"
        summary = (
            f"Rehearsed {record['repo']}: {len(record['seeded'])} files on {record['branch']}, "
            f"labels {labels}, in {record['rehearse']}"
        )
    else:
        summary = f"Partial apply of {record['repo']} in {record['rehearse']}"
    print(f"{summary}. Saved progress to {path}")
    for title, entries in (("Host-only tasks", record["host_tasks"]), ("remaining", record["remaining"])):
        print(f"{title}:" if entries else f"{title}: none")
        for entry in entries:
            print(f"- {entry}")


def _apply(args: argparse.Namespace) -> int:
    if args.rehearse is None:
        print("orch project apply: live provisioning is not available; rehearse with --rehearse DIR", file=sys.stderr)
        return 2
    with _locked(args.state):
        return _apply_locked(args)


def _apply_locked(args: argparse.Namespace) -> int:
    progress, raw_progress = _read_progress(args.state)
    plan, request = _recorded_plan(progress)
    manifest_entry = progress["manifest"]
    tracker = None
    halt = None
    try:
        record = progress["plan"]
        if record.get("digest") != plan.digest or record.get("manifest_sha256") != manifest_entry["sha256"]:
            raise ProvisionHaltError("stale-plan")
        if plan.mode not in (CREATE, ADOPT):
            raise ProvisionHaltError("unsupported-mode")
        checkout_path = checkout = None
        if plan.mode == ADOPT:
            if request.mode != ADOPT:
                raise ProvisionHaltError("stale-plan")
            checkout_path = _planned_checkout(progress)
            checkout = _resolve_checkout(checkout_path)
        data = manifest_entry["data"]
        trusted = _trusted(common._runtime_config(args.orch), args.features_dir, checkout=checkout, data=data)
        result = validate_manifest(data, trusted)
        if result.findings:
            print(*(f"{f.field} {f.code}: {f.message}" for f in result.findings), sep="\n", file=sys.stderr)
            return 1
        manifest = result.manifest
        assert manifest is not None
        path = _guard_state(
            args.state,
            inputs=(args.orch,),
            directories=(
                (args.rehearse, "the rehearsal directory"),
                (args.features_dir, "the feature map"),
                (checkout_path, "the checkout"),
                (checkout, "the checkout"),
            ),
        )
        approval = ProvisionApproval(args.approver, args.digest)
        if checkout is not None:
            _verify_adopt_plan(plan, manifest, trusted, request, approval, checkout)
        else:
            tracker = _CountingTracker(LocalTracker(args.rehearse))
            outcome = apply_plan(plan, manifest, trusted, request, approval, tracker)
    except ProvisionHaltError as exc:
        print(f"orch project apply: halted: {exc.code}", file=sys.stderr)
        if tracker is None or not tracker.writes:
            return 1
        halt = exc.code
    except (OSError, ValueError) as exc:
        if tracker is None or not tracker.writes:
            raise
        halt = "tracker-error"
        print(f"orch project apply: halted: {halt}: {exc}", file=sys.stderr)

    apply_record: dict[str, Any] = {
        "mode": plan.mode,
        "rehearse": str(args.rehearse.resolve()),
        "repo": plan.repo,
        "branch": plan.branch,
        "digest": plan.digest,
        "host_tasks": list(plan.host_tasks),
        "halt": halt,
    }
    if plan.mode == ADOPT:
        apply_record.update(revision=plan.revision, remaining=_remaining(plan))
    elif halt is None:
        apply_record.update(
            repo_id=outcome.repo_id,
            seeded=list(outcome.seeded),
            labels=list(outcome.labels),
            registration=asdict(outcome.registration),
            remaining=[],
        )
    else:
        wanted = {
            item.path: RemoteFile(item.text.encode(), item.executable)
            for item in render_profile(manifest, request.profile, plan.repo)
        }
        apply_record["remaining"] = _remaining(plan, tracker, wanted=wanted)
    updated = {**progress, "approval": asdict(approval), "apply": apply_record}
    text = json.dumps(updated, indent=2, sort_keys=True) + "\n"
    if text != raw_progress:
        _write_atomic(path, text)
    _format_apply(apply_record, path, as_json=args.json)
    return 0 if halt is None and not apply_record["remaining"] else 1


def _coerce(hint: Any, raw: object, where: str) -> Any:
    if isinstance(hint, NewType):
        return hint(_coerce(hint.__supertype__, raw, where))
    origin = get_origin(hint)
    if origin is Literal:
        if any(type(raw) is type(choice) and raw == choice for choice in get_args(hint)):
            return raw
        raise ValueError(f"{where}: expected one of {', '.join(map(str, get_args(hint)))}")
    if origin in (Union, types.UnionType):
        if raw is None:
            return None
        (inner,) = (arg for arg in get_args(hint) if arg is not type(None))
        return _coerce(inner, raw, where)
    if origin is tuple:
        if not isinstance(raw, list):
            raise ValueError(f"{where}: expected a list")
        return tuple(_coerce(get_args(hint)[0], item, f"{where}[{i}]") for i, item in enumerate(raw))
    if is_dataclass(hint):
        return _from_mapping(hint, raw, where)
    if isinstance(raw, hint):
        return raw
    raise ValueError(f"{where}: expected {hint.__name__}")


def _from_mapping(cls: type[Any], raw: object, where: str) -> Any:
    label = where or "evidence"
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label}: expected a mapping")
    hints = get_type_hints(cls)
    names = {field.name for field in fields(cls)}
    unknown = sorted(str(key) for key in raw if key not in names)
    if unknown:
        raise ValueError(f"{label}: unknown key {unknown[0]!r}")
    for field in fields(cls):
        if field.name not in raw and field.default is MISSING and field.default_factory is MISSING:
            raise ValueError(f"{label}: missing key {field.name!r}")
    values = {
        name: _coerce(hints[name], value, f"{where}.{name}" if where else name) for name, value in raw.items()
    }
    try:
        return cls(**values)
    except ValueError as exc:
        raise ValueError(f"{label}: {exc}") from exc


def _load_evidence(path: Path) -> tuple[_EvidenceInput, str]:
    raw = path.read_bytes()
    try:
        data = load_yaml(raw.decode("utf-8"))
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from exc
    try:
        return _from_mapping(_EvidenceInput, data, ""), sha256(raw).hexdigest()
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _load_factory_qa(path: Path | None) -> tuple[QaConfig | None, str | None, list[str]]:
    if path is None:
        return None, None, []
    raw = path.read_bytes()
    config, findings = parse_factory_md(raw.decode("utf-8"))
    errors = [f.format(str(path)) for f in findings if f.severity == "error"]
    return (config.qa if config else None), sha256(raw).hexdigest(), errors


def _assessment(args: argparse.Namespace) -> _Assessment | None:
    progress, raw_progress = _read_progress(args.state)
    trusted = _trusted(common._runtime_config(args.orch), args.features_dir)
    result = validate_manifest(progress["manifest"]["data"], trusted)
    if result.findings:
        print(*(f"{f.field} {f.code}: {f.message}" for f in result.findings), sep="\n", file=sys.stderr)
        return None
    manifest = result.manifest
    assert manifest is not None
    evidence, evidence_sha256 = _load_evidence(args.evidence)
    qa, factory_sha256, errors = _load_factory_qa(args.factory)
    if errors:
        print(*errors, sep="\n", file=sys.stderr)
        return None
    pilot = evidence.pilot or _PilotInput()
    run = pilot.run or PilotRun()
    return _Assessment(
        progress=progress,
        raw_progress=raw_progress,
        trusted=trusted,
        manifest=manifest,
        readiness=assess(manifest, evidence.proofs, evidence.qa_runs),
        report=assess_pilot(manifest, trusted, pilot.approval, run, qa=qa),
        pilot_head=run.head,
        evidence_sha256=evidence_sha256,
        factory_sha256=factory_sha256,
        evidence=evidence,
    )


def _drift_target(
    data: object, evidence: _EvidenceInput, checkout: Path, trusted: TrustedSettings
) -> project_drift.Target:
    project, trusted_ref = _at(data, ("project", "id"), None), _at(data, ("trusted_ref",), None)
    verify, journeys = _at(data, ("verification", "verify"), None), _at(data, ("verification", "journeys"), [])
    repos = _at(data, ("repos",), [])
    if not (
        isinstance(project, str) and isinstance(trusted_ref, str) and isinstance(verify, str | None)
        and isinstance(journeys, list) and isinstance(repos, list)
    ):
        raise ValueError("recorded manifest lacks a project id, trusted_ref, repos or verification")
    registered = tuple(
        (repo, registration.factory_ref)
        for entry in repos
        if isinstance(repo := _at(entry, ("repo",), None), str)
        and (registration := trusted.registration(repo)) is not None
    )
    return project_drift.Target(
        project=project,
        checkout=checkout,
        trusted_ref=trusted_ref,
        verify=verify,
        journeys=tuple(str(journey) for journey in journeys),
        registered_refs=registered,
        tested_revision=evidence.revision,
        evidence_recorded=evidence.recorded,
    )


def _load_ledger(path: Path) -> dict[str, Any]:
    text = _read_text(path)
    if text is None:
        return project_drift.empty_ledger()
    try:
        ledger = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc.msg}") from exc
    if not isinstance(ledger, dict) or ledger.get("version") != project_drift.LEDGER_VERSION:
        raise ValueError(f"{path}: expected a version {project_drift.LEDGER_VERSION} drift ledger")
    return ledger


def _scan_drift(observations: list[project_drift.Observation], args: argparse.Namespace) -> list[dict[str, Any]]:
    at = _parse_as_of(args.as_of).isoformat()
    if args.ledger is None:
        ledger = project_drift.record(project_drift.empty_ledger(), observations, at=at)
    else:
        args.ledger.parent.mkdir(parents=True, exist_ok=True)
        with _locked(args.ledger.parent):
            ledger = project_drift.record(_load_ledger(args.ledger), observations, at=at)
            _write_atomic(args.ledger, json.dumps(ledger, indent=2, sort_keys=True) + "\n")
    projects = {observation.project for observation in observations}
    return [item for item in project_drift.current(ledger) if item["project"] in projects]


def _drift_lines(incidents: list[dict[str, Any]]) -> list[str]:
    lines = [f"Drift: {len(incidents)} current finding(s)"]
    lines.extend(
        f"  {item['project']} {item['kind']} {item['subject']}: {item['detail']}"
        f" [{item['id']}, since {item['opened']['at']}]"
        for item in incidents
    )
    return lines


def _load_targets(path: Path) -> list[dict[str, Path]]:
    data = load_yaml(path.read_text(encoding="utf-8"))
    entries = data.get("projects") if isinstance(data, Mapping) else None
    if not isinstance(entries, list):
        raise ValueError(f"{path}: expected a projects list")
    targets = []
    keys = ("state", "evidence", "checkout")
    for i, entry in enumerate(entries):
        if not isinstance(entry, Mapping) or not all(isinstance(entry.get(k), str) for k in keys):
            raise ValueError(f"{path}: projects[{i}] needs state, evidence and checkout paths")
        targets.append({k: path.parent / entry[k] for k in keys})
    return targets


def _observe_entry(entry: Mapping[str, Path], trusted: TrustedSettings, as_of: date) -> project_drift.Observation:
    try:
        progress = _load_progress(entry["state"])
        evidence = _load_evidence(entry["evidence"])[0]
        target = _drift_target(progress["manifest"]["data"], evidence, entry["checkout"], trusted)
    except (OSError, ValueError) as exc:
        return project_drift.unreachable(str(entry["state"]), str(exc))
    return project_drift.observe(target, as_of)


def _drift(args: argparse.Namespace) -> int:
    trusted = _trusted(common._runtime_config(args.orch), None)
    as_of = _parse_as_of(args.as_of)
    observations = [_observe_entry(entry, trusted, as_of) for entry in _load_targets(args.targets)]
    incidents = _scan_drift(observations, args)
    if args.json:
        print(json.dumps({"current": incidents}, indent=2, sort_keys=True))
    else:
        print("\n".join(_drift_lines(incidents)))
    return 1 if incidents else 0


def _line(name: str, status: str, detail: str, links: tuple[str, ...]) -> str:
    return f"  {name}: {status}" + (f" - {detail}" if detail else "") + (f" ({', '.join(links)})" if links else "")


def _format_doctor(found: _Assessment) -> str:
    readiness, report = found.readiness, found.report
    promotion = readiness.promotion
    lines = [f"Readiness for {found.manifest.project_id}: {'ready' if readiness.ready else 'not ready'}"]
    for item in readiness.items:
        lines.append(_line(item.check, item.status, item.detail, item.links))
        if item.remedy:
            lines.append(f"    remedy: {item.remedy}")
    lines.append(
        f"Promotion: real proof {promotion.real_proof or 'none'}, "
        f"clean runs {len(promotion.clean_runs)}/{promotion.needed}, "
        f"bar {'met' if promotion.bar_met else 'not met'}, operator approval required"
    )
    lines.append(f"Pilot: {'delivered' if report.delivered else 'not delivered'}")
    for step in report.steps:
        lines.append(_line(step.name, step.status, step.detail, step.links))
        if step.repair:
            lines.append(f"    repair: {step.repair.action} [{step.repair.key}]")
    lines.append(f"resume from {report.resume_from or 'none'}")
    lines.append(f"recommend activation: {'yes' if report.recommend_activation(readiness) else 'no'}")
    lines.append("operator approval required")
    if found.drift is not None:
        lines.extend(_drift_lines(found.drift))
    return "\n".join(lines) + "\n"


def _doctor_payload(found: _Assessment) -> dict[str, Any]:
    readiness, report = found.readiness, found.report
    readiness_data = asdict(readiness)
    readiness_data["promotion"]["bar_met"] = readiness.promotion.bar_met
    return {
        "project_id": found.manifest.project_id,
        "readiness": readiness_data,
        "pilot": asdict(report),
        "ready": readiness.ready,
        "delivered": report.delivered,
        "remediation": readiness.remediation,
        "repairs": [asdict(repair) for repair in report.repairs],
        "resume_from": report.resume_from,
        "recommend_activation": report.recommend_activation(readiness),
        "operator_approval_required": True,
        "evidence_sha256": found.evidence_sha256,
        "factory_sha256": found.factory_sha256,
        **({"drift": found.drift} if found.drift is not None else {}),
    }


def _print_doctor(found: _Assessment, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(_doctor_payload(found), indent=2, sort_keys=True))
    else:
        print(_format_doctor(found), end="")


def _doctor(args: argparse.Namespace) -> int:
    found = _assessment(args)
    if found is None:
        return 1
    if args.checkout is not None:
        target = _drift_target(found.progress["manifest"]["data"], found.evidence, args.checkout, found.trusted)
        found = replace(found, drift=_scan_drift([project_drift.observe(target, _parse_as_of(args.as_of))], args))
    _print_doctor(found, as_json=args.json)
    return 0 if found.report.recommend_activation(found.readiness) and not found.drift else 1


def _activate(args: argparse.Namespace) -> int:
    if not args.authorize:
        print("activation needs explicit --authorize", file=sys.stderr)
        return 1
    if not args.actor:
        print("activation needs --actor LOGIN", file=sys.stderr)
        return 1
    found = _assessment(args)
    if found is None:
        return 1
    if args.actor.casefold() not in {login.casefold() for login in found.trusted.reviewers}:
        print(f"{args.actor} is not a trusted reviewer in orch.yml", file=sys.stderr)
        return 1
    if not found.report.recommend_activation(found.readiness):
        _print_doctor(found, as_json=args.json)
        print("activation refused: readiness or pilot evidence incomplete", file=sys.stderr)
        return 1

    path = _guard_state(
        args.state,
        inputs=(args.orch, args.evidence, args.factory),
        directories=((args.features_dir, "the feature map"),),
    )
    plan = _recorded_plan(found.progress)[0] if "plan" in found.progress else None
    host_tasks = list(plan.host_tasks) if plan else []
    for entry in found.manifest.repos:
        if found.trusted.registration(entry.repo) is None:
            host_tasks.append(f"Register {entry.repo} in orch.yml on the factory host and reload the poller")
    promotion = found.readiness.promotion
    host_tasks.append(
        "Promote qa.gate only through a reviewed factory.md change once the promotion bar is met "
        f"({len(promotion.clean_runs)}/{promotion.needed} clean dispatched runs)"
    )
    activation = {
        "actor": args.actor,
        "manifest_sha256": found.progress["manifest"]["sha256"],
        "plan_digest": plan.digest if plan else None,
        "evidence_sha256": found.evidence_sha256,
        "factory_sha256": found.factory_sha256,
        "pilot_head": found.pilot_head,
        "host_tasks": host_tasks,
    }
    updated = {**found.progress, "activation": activation}
    if not _save_progress(path, json.dumps(updated, indent=2, sort_keys=True) + "\n", expected=found.raw_progress):
        raise ValueError(f"{path} changed while activating; run orch project activate again")
    if args.json:
        print(json.dumps(activation, indent=2, sort_keys=True))
    else:
        print(f"Activated {found.manifest.project_id} by {args.actor}")
        print("Host-only tasks:")
        for task in host_tasks:
            print(f"- {task}")
        print(f"Saved progress to {path}")
    return 0


def project_command(argv: list[str]) -> int:
    parser = common._Parser(prog="orch project")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    init = subparsers.add_parser("init", allow_abbrev=False)
    init.add_argument("--record", type=Path, required=True)
    init.add_argument("--manifest", type=Path, required=True)
    init.add_argument("--state", type=Path, required=True)
    init.add_argument("--orch", type=Path, default=config_home.orch_yml())
    init.add_argument("--features-dir", type=Path)
    init.add_argument("--json", action="store_true")
    init.set_defaults(handler=_init)

    adopt = subparsers.add_parser("adopt", allow_abbrev=False)
    adopt.add_argument("--checkout", type=Path, required=True)
    adopt.add_argument("--state", type=Path, required=True)
    adopt.add_argument("--manifest", type=Path)
    adopt.add_argument("--record", type=Path)
    adopt.add_argument("--as-of")
    adopt.add_argument("--orch", type=Path, default=config_home.orch_yml())
    adopt.add_argument("--features-dir", type=Path)
    adopt.add_argument("--json", action="store_true")
    adopt.set_defaults(handler=_adopt)

    plan = subparsers.add_parser("plan", allow_abbrev=False)
    plan.add_argument("--state", type=Path, required=True)
    plan.add_argument("--profile", required=True, choices=tuple(PROFILES))
    plan.add_argument("--mode", choices=(CREATE, ADOPT))
    plan.add_argument("--visibility", choices=VISIBILITIES)
    plan.add_argument("--create-owner", action="append", default=[])
    plan.add_argument("--repo")
    plan.add_argument("--checkout", type=Path)
    plan.add_argument("--orch", type=Path, default=config_home.orch_yml())
    plan.add_argument("--features-dir", type=Path)
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(handler=_plan)

    apply = subparsers.add_parser("apply", allow_abbrev=False)
    apply.add_argument("--state", type=Path, required=True)
    apply.add_argument("--approver", required=True)
    apply.add_argument("--digest", required=True)
    apply.add_argument("--rehearse", type=Path)
    apply.add_argument("--orch", type=Path, default=config_home.orch_yml())
    apply.add_argument("--features-dir", type=Path)
    apply.add_argument("--json", action="store_true")
    apply.set_defaults(handler=_apply)

    doctor = subparsers.add_parser("doctor", allow_abbrev=False)
    activate = subparsers.add_parser("activate", allow_abbrev=False)
    for command in (doctor, activate):
        command.add_argument("--state", type=Path, required=True)
        command.add_argument("--evidence", type=Path, required=True)
        command.add_argument("--factory", type=Path)
        command.add_argument("--orch", type=Path, default=config_home.orch_yml())
        command.add_argument("--features-dir", type=Path)
        command.add_argument("--json", action="store_true")
    doctor.add_argument("--checkout", type=Path)
    doctor.add_argument("--ledger", type=Path)
    doctor.add_argument("--as-of")
    doctor.set_defaults(handler=_doctor)

    drift = subparsers.add_parser("drift", allow_abbrev=False)
    drift.add_argument("--targets", type=Path, required=True)
    drift.add_argument("--ledger", type=Path)
    drift.add_argument("--as-of")
    drift.add_argument("--orch", type=Path, default=config_home.orch_yml())
    drift.add_argument("--json", action="store_true")
    drift.set_defaults(handler=_drift)
    activate.add_argument("--authorize", action="store_true")
    activate.add_argument("--actor", metavar="LOGIN")
    activate.set_defaults(handler=_activate)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (OSError, ValueError, GitCheckoutError) as exc:
        print(f"orch project {args.subcommand}: {exc}", file=sys.stderr)
        return 2
