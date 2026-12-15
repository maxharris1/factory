from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from datetime import date
from hashlib import sha256
from pathlib import Path

import yaml

from lib.commands import common
from lib.journeys import map_ids, skill_dir
from lib.load import load_yaml
from lib.markdown_fences import non_fenced_lines
from lib.orch_yml import OrchConfig
from lib.project_adoption import AdoptionReport, discover_project
from lib.project_identity import InvalidRepoError, ProjectIdentityRegistry, UnknownRepoError
from lib.project_manifest import TrustedSettings, import_registration, validate_manifest
from lib.project_profiles import PROFILES
from lib.project_provision_plan import ADOPT, CREATE, VISIBILITIES, ProvisionRequest, preview, render
from lib.remote import RemoteError, plain_branch
from lib.self_deploy import own_repo
from lib.ticket_check_git import GitCheckoutError, git_tree_blobs, resolve_checkout_root, resolve_trusted_revision

SECTIONS = ("Vision", "Users", "Exclusions", "Proof journeys", "Open decisions")
_NAMES = {name.casefold(): name for name in SECTIONS}
_STALE_PLAN_KEYS = ("approval", "apply", "activation")
_DISCOVERY_MODES = {"init": CREATE, "adopt": ADOPT}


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
    text = json.dumps(progress, indent=2, sort_keys=True) + "\n"
    _write_atomic(path, text)
    if args.json:
        print(text, end="")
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
    _write_atomic(path, json.dumps(progress, indent=2, sort_keys=True) + "\n")
    if args.json:
        print(json.dumps({"progress": progress, "report": asdict(report)}, indent=2, sort_keys=True))
    else:
        print(_format_adoption(report, path), end="")
    return 0


def _plan(args: argparse.Namespace) -> int:
    progress_path = args.state / "progress.json"
    raw_progress = progress_path.read_text(encoding="utf-8")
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
    updated = dict(progress)
    for key in _STALE_PLAN_KEYS:
        updated.pop(key, None)
    updated["plan"] = plan_record
    _write_atomic(path, json.dumps(updated, indent=2, sort_keys=True) + "\n")
    if args.json:
        print(json.dumps(plan_record, indent=2, sort_keys=True))
    else:
        print(dry_run, end="")
    return 0


def project_command(argv: list[str]) -> int:
    parser = common._Parser(prog="orch project")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    init = subparsers.add_parser("init", allow_abbrev=False)
    init.add_argument("--record", type=Path, required=True)
    init.add_argument("--manifest", type=Path, required=True)
    init.add_argument("--state", type=Path, required=True)
    init.add_argument("--orch", type=Path, default=common.ROOT / "orch.yml")
    init.add_argument("--features-dir", type=Path)
    init.add_argument("--json", action="store_true")
    init.set_defaults(handler=_init)

    adopt = subparsers.add_parser("adopt", allow_abbrev=False)
    adopt.add_argument("--checkout", type=Path, required=True)
    adopt.add_argument("--state", type=Path, required=True)
    adopt.add_argument("--manifest", type=Path)
    adopt.add_argument("--record", type=Path)
    adopt.add_argument("--as-of")
    adopt.add_argument("--orch", type=Path, default=common.ROOT / "orch.yml")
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
    plan.add_argument("--orch", type=Path, default=common.ROOT / "orch.yml")
    plan.add_argument("--features-dir", type=Path)
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(handler=_plan)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (OSError, ValueError, GitCheckoutError) as exc:
        print(f"orch project {args.subcommand}: {exc}", file=sys.stderr)
        return 2
