from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from hashlib import sha256
from pathlib import Path

import yaml

from lib.commands import common
from lib.journeys import map_ids
from lib.load import load_yaml
from lib.markdown_fences import non_fenced_lines
from lib.project_identity import InvalidRepoError, ProjectIdentityRegistry, UnknownRepoError
from lib.project_manifest import TrustedSettings, validate_manifest

SECTIONS = ("Vision", "Users", "Exclusions", "Proof journeys", "Open decisions")
_NAMES = {name.casefold(): name for name in SECTIONS}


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


def _trusted(orch: Path, features_dir: Path | None) -> TrustedSettings:
    config = common._runtime_config(orch)
    registry = ProjectIdentityRegistry.from_orch_config(config)
    journeys = map_ids(p.name for p in features_dir.iterdir() if p.is_file()) if features_dir else ()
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


def _init(args: argparse.Namespace) -> int:
    trusted = _trusted(args.orch, args.features_dir)
    record = args.record.read_bytes()
    raw = args.manifest.read_bytes()
    findings = record_findings(record.decode("utf-8"))
    try:
        data = load_yaml(raw.decode("utf-8"))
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
    path = args.state / "progress.json"
    record_path = args.record.resolve()
    if path.resolve() in (record_path, args.manifest.resolve(), args.orch.resolve()):
        raise ValueError(f"{path} would overwrite an input")
    if args.features_dir and args.state.resolve().is_relative_to(args.features_dir.resolve()):
        raise ValueError(f"{path} would write into the feature map")

    progress = {
        "version": 1,
        "manifest": {
            "data": data,
            "sha256": sha256(raw).hexdigest(),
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


def project_command(argv: list[str]) -> int:
    parser = common._Parser(prog="orch project")
    init = parser.add_subparsers(required=True).add_parser("init", allow_abbrev=False)
    init.add_argument("--record", type=Path, required=True)
    init.add_argument("--manifest", type=Path, required=True)
    init.add_argument("--state", type=Path, required=True)
    init.add_argument("--orch", type=Path, default=common.ROOT / "orch.yml")
    init.add_argument("--features-dir", type=Path)
    init.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        return _init(args)
    except (OSError, ValueError) as exc:
        print(f"orch project init: {exc}", file=sys.stderr)
        return 2
