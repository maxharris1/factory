"""orch check-config, check-ticket, install-skills and doctor handlers."""

from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from lib import doctor_live, skill_probe
from lib.factory_md import EXAMPLE_PATHS, FactoryConfig, load_factory_md, parse_factory_md
from lib.harnesses import all_drivers
from lib.journeys import FeatureMap, read_feature_map
from lib.load import Finding
from lib.machines_yml import load_machines_yml
from lib.orch_yml import (
    Project,
    bot_approver_findings,
    hold_approver_findings,
    linear_approver_findings,
    load_orch_yml,
    project_device_findings,
    qa_storage_findings,
    refused_harness_findings,
)
from lib.pstack_models import rules_text
from lib.pstack_pin import Mode, doctor, install_skills, remove_claude_extras, unstable_checkout
from lib.role_router import load_routing_yml
from lib.self_deploy import own_repo
from lib.ticket_check import TicketPreview, preview_ticket
from lib.commands.common import ROOT, _Parser, _machines_config


def _check_config(argv: list[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    orch_path = args.orch if args.orch is not None else ROOT / "orch.yml"
    if args.factory:
        factory_paths = args.factory
    else:
        factory_paths = [(None, ROOT / relative) for relative in EXAMPLE_PATHS]

    orch_config, orch_findings = load_orch_yml(
        orch_path,
        allow_placeholders=args.allow_placeholders,
    )
    if orch_config is not None:
        orch_findings = (
            orch_findings
            + linear_approver_findings(orch_config)
            + bot_approver_findings(orch_config)
        )
    failed = _report(orch_path, orch_findings)
    machines_path = args.machines
    if machines_path is None and args.orch is None:
        machines_path = ROOT / "machines.yml"
    machines_config = None
    if machines_path is not None:
        machines_config, machines_findings = load_machines_yml(machines_path)
        failed = _report(machines_path, machines_findings) or failed
    if orch_config is not None and machines_config is not None:
        failed = _report(orch_path, project_device_findings(orch_config, machines_config)) or failed
    routing_path = args.routing
    if routing_path is None and (ROOT / "config" / "routing.yml").is_file():
        routing_path = ROOT / "config" / "routing.yml"
    if routing_path is not None:
        _routing_cfg, routing_findings = load_routing_yml(routing_path)
        failed = _report(routing_path, routing_findings) or failed
    for repo, path in factory_paths:
        factory, findings = load_factory_md(path)
        if orch_config is not None and factory is not None:
            findings = (
                findings
                + hold_approver_findings(orch_config, factory.hold)
                + qa_storage_findings(
                    orch_config, repo, factory.qa, allow_placeholders=args.allow_placeholders
                )
                + refused_harness_findings(orch_config, factory)
            )
        failed = _report(path, findings) or failed
    from lib.config_overlay import describe, digest, uncommitted_edits

    for path in (orch_path, machines_path):
        if path is None:
            continue
        warning = uncommitted_edits(path)
        if warning is not None:
            _report(path, [warning])
        line = describe(path)
        if line is not None:
            print(line)
        effective = digest(path) if args.digest else None
        if effective is not None:
            print(f"effective {path.name} sha256={effective}")
    if failed:
        return 1
    print("ok")
    return 0


def _report(path: Path, findings: list[Finding]) -> bool:
    failed = False
    for finding in findings:
        print(finding.format(str(path)), file=sys.stderr)
        if finding.severity == "error":
            failed = True
    return failed


def _parser() -> _Parser:
    parser = _Parser(prog="orch check-config", add_help=True)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--factory", type=_factory_arg, action="append")
    parser.add_argument("--routing", type=Path)
    parser.add_argument("--allow-placeholders", action="store_true")
    parser.add_argument("--digest", action="store_true")
    return parser


_FACTORY_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_TICKET_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+$")
_GIT_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")
_HEX_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
_GIT_TIMEOUT_SECONDS = 15


class _TicketCheckError(Exception):
    pass


def _check_ticket(argv: list[str]) -> int:
    parser = _ticket_check_parser()
    try:
        args = parser.parse_args(argv)
    except ValueError:
        return 2

    repo = args.repo.strip()
    if not _valid_ticket_repo(repo):
        return _ticket_check_error(f"repo {args.repo!r} must be owner/name")
    draft_arg = args.draft.strip()
    if not draft_arg:
        return _ticket_check_error("--draft must not be empty")
    if args.factory is not None and args.checkout is not None:
        return _ticket_check_error("--factory cannot be combined with --checkout")

    try:
        body = _read_draft_body(draft_arg)
        canonical_repo, factory, feature_map, missing_verify_reason = _load_ticket_project_settings(
            repo=repo,
            orch_arg=args.orch,
            factory_arg=args.factory,
            checkout_arg=args.checkout,
            features_dir_arg=args.features_dir,
        )
    except _TicketCheckError as exc:
        return _ticket_check_error(str(exc))

    preview = preview_ticket(
        body,
        repo=canonical_repo,
        title=args.title,
        labels=args.labels,
        factory=factory,
        feature_map=feature_map,
    )
    if (
        preview.journeys
        and feature_map is None
        and factory is not None
        and factory.qa is not None
        and factory.qa.verify is not None
    ):
        reason = missing_verify_reason or (
            f"Features requires a feature map for qa.verify '{factory.qa.verify}'; "
            "pass --features-dir or --checkout"
        )
        return _ticket_check_error(reason)

    if args.as_json:
        print(json.dumps(preview.to_dict(), indent=2, sort_keys=True))
    else:
        print(_format_ticket_preview(preview))
    return 0 if preview.ok else 1


def _ticket_check_parser() -> _Parser:
    parser = _Parser(prog="orch check-ticket", add_help=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--draft", required=True)
    parser.add_argument("--title", default=None)
    parser.add_argument("--label", action="append", default=[], dest="labels")
    parser.add_argument("--orch", type=Path, default=None)
    parser.add_argument("--factory", type=Path, default=None)
    parser.add_argument("--checkout", type=Path, default=None)
    parser.add_argument("--features-dir", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def _ticket_check_error(message: str) -> int:
    detail = " ".join(message.split()) or "unknown error"
    print(f"orch check-ticket: {detail}", file=sys.stderr)
    return 2


def _valid_ticket_repo(repo: str) -> bool:
    if not _TICKET_REPO.fullmatch(repo):
        return False
    owner, _, name = repo.partition("/")
    return owner not in (".", "..") and name not in (".", "..")


def _valid_git_ref(ref: str) -> bool:
    return (
        bool(_GIT_REF.fullmatch(ref))
        and ".." not in ref
        and "@{" not in ref
        and "//" not in ref
        and not ref.endswith("/")
    )


def _read_draft_body(draft_arg: str) -> str:
    try:
        if draft_arg != "-":
            path = Path(draft_arg)
            if not path.is_file():
                raise _TicketCheckError(f"draft file not found: {path}")
            return path.read_bytes().decode("utf-8")
        stream = sys.stdin
        if stream is None:
            raise _TicketCheckError("stdin is not available")
        raw_buffer = getattr(stream, "buffer", None)
        if raw_buffer is not None:
            return raw_buffer.read().decode("utf-8")
        body = stream.read()
        if isinstance(body, (bytes, bytearray)):
            return body.decode("utf-8")
        body.encode("utf-8")
        return body
    except _TicketCheckError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise _TicketCheckError(f"cannot read draft: {exc or type(exc).__name__}") from exc


def _load_ticket_project_settings(
    *,
    repo: str,
    orch_arg: Path | None,
    factory_arg: Path | None,
    checkout_arg: Path | None,
    features_dir_arg: Path | None,
) -> tuple[str, FactoryConfig, FeatureMap | None, str | None]:
    orch_path = orch_arg if orch_arg is not None else ROOT / "orch.yml"
    project: Project | None = None
    if orch_arg is not None or factory_arg is None:
        project = _find_orch_project(orch_path, repo, required=True)
    elif orch_path.is_file():
        project = _find_orch_project(orch_path, repo, required=False)

    canonical_repo = project.repo if project is not None else repo

    if factory_arg is not None:
        factory = _load_factory_file(factory_arg)
        if project is not None and project.factory_ref is not None and factory.base_branch != project.factory_ref:
            raise _TicketCheckError(
                f"{canonical_repo} factory.md base_branch is {factory.base_branch}, "
                f"not configured factory_ref {project.factory_ref}"
            )
        verify = factory.qa.verify if factory.qa is not None and factory.qa.verify is not None else ""
        feature_map = (
            _load_features_dir(features_dir_arg, verify) if features_dir_arg is not None else None
        )
        return canonical_repo, factory, feature_map, None

    if project is None:
        raise _TicketCheckError(f"{canonical_repo} is not in {orch_path}")
    if project.factory_ref is None:
        raise _TicketCheckError(f"{canonical_repo} has no projects[].factory_ref in {orch_path}")
    if not _valid_git_ref(project.factory_ref):
        raise _TicketCheckError(f"{canonical_repo} has invalid factory_ref {project.factory_ref!r}")

    checkout = _resolve_local_checkout(canonical_repo, checkout_arg)
    revision = _resolve_trusted_revision(checkout, project.factory_ref)
    blobs = _git_tree_blobs(checkout, revision)
    factory_blob = blobs.get("factory.md")
    if factory_blob is None:
        raise _TicketCheckError(
            f"{canonical_repo} has no factory.md at trusted ref {project.factory_ref} ({revision[:12]})"
        )
    factory_text = _git_read_blob(checkout, factory_blob, label="factory.md")
    factory = _parse_factory_text(factory_text, source=f"{canonical_repo}@{project.factory_ref}:factory.md")
    if factory.base_branch != project.factory_ref:
        raise _TicketCheckError(
            f"{canonical_repo} factory.md base_branch is {factory.base_branch}, "
            f"not configured factory_ref {project.factory_ref}"
        )

    if features_dir_arg is not None:
        verify = factory.qa.verify if factory.qa is not None and factory.qa.verify is not None else ""
        return canonical_repo, factory, _load_features_dir(features_dir_arg, verify), None

    if factory.qa is None or factory.qa.verify is None:
        return canonical_repo, factory, None, None

    verify = factory.qa.verify
    feature_map = _load_git_feature_map(checkout, blobs, verify)
    if feature_map is None:
        return (
            canonical_repo,
            factory,
            None,
            f"verify skill {verify} not found at {project.factory_ref} ({revision[:12]})",
        )
    return canonical_repo, factory, feature_map, None


def _find_orch_project(orch_path: Path, repo: str, *, required: bool) -> Project | None:
    config, findings = load_orch_yml(orch_path, allow_placeholders=True)
    errors = [item.message for item in findings if item.severity == "error"]
    if config is None or errors:
        if not required:
            return None
        raise _TicketCheckError(f"{orch_path}: {errors[0] if errors else 'invalid orch.yml'}")
    project = next((item for item in config.projects if item.repo.lower() == repo.lower()), None)
    if project is None and required:
        raise _TicketCheckError(f"{repo} is not in {orch_path}")
    return project


def _load_factory_file(path: Path) -> FactoryConfig:
    if not path.is_file():
        raise _TicketCheckError(f"factory.md not found: {path}")
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise _TicketCheckError(f"cannot read {path}: {exc or type(exc).__name__}") from exc
    return _parse_factory_text(text, source=str(path))


def _parse_factory_text(text: str, *, source: str) -> FactoryConfig:
    config, findings = parse_factory_md(text, strict=False)
    errors = [item.message for item in findings if item.severity == "error"]
    if config is None or errors:
        raise _TicketCheckError(f"{source}: {errors[0] if errors else 'invalid factory.md'}")
    return config


def _resolve_local_checkout(repo: str, checkout_arg: Path | None) -> Path:
    if checkout_arg is not None:
        if not checkout_arg.is_dir():
            raise _TicketCheckError(f"checkout directory not found: {checkout_arg}")
        return checkout_arg
    wanted = repo.lower()
    for candidate in (Path.cwd(), ROOT):
        if own_repo(candidate) == wanted:
            return candidate
    raise _TicketCheckError(
        f"cannot locate a local checkout for {repo}; pass --checkout or --factory"
    )


def _git_run(checkout: Path, *args: str) -> bytes:
    try:
        done = subprocess.run(
            ["git", "-C", str(checkout), "-c", "protocol.allow=never", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _TicketCheckError(f"git failed in {checkout}: {type(exc).__name__}") from exc
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", errors="replace").strip()
        raise _TicketCheckError(detail or f"git {args[0]} failed in {checkout}")
    return done.stdout


def _resolve_trusted_revision(checkout: Path, factory_ref: str) -> str:
    candidates = [
        f"refs/remotes/origin/{factory_ref}^{{commit}}",
        f"refs/heads/{factory_ref}^{{commit}}",
        f"refs/tags/{factory_ref}^{{commit}}",
    ]
    if _HEX_SHA.fullmatch(factory_ref):
        candidates.append(f"{factory_ref}^{{commit}}")
    for ref in candidates:
        try:
            done = subprocess.run(
                ["git", "-C", str(checkout), "-c", "protocol.allow=never", "rev-parse", "--verify", "--quiet", ref],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_GIT_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise _TicketCheckError(f"git failed in {checkout}: {type(exc).__name__}") from exc
        if done.returncode == 0:
            sha = done.stdout.decode("ascii", errors="replace").strip()
            if _HEX_SHA.fullmatch(sha):
                return sha
    raise _TicketCheckError(
        f"trusted factory_ref {factory_ref!r} not found in local checkout {checkout}"
    )


def _git_tree_blobs(checkout: Path, revision: str) -> dict[str, str]:
    raw = _git_run(checkout, "ls-tree", "-r", "-z", revision)
    blobs: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        meta_bytes, sep, path_bytes = entry.partition(b"\t")
        if not sep:
            continue
        parts = meta_bytes.decode("ascii", errors="replace").split(" ")
        if len(parts) != 3:
            continue
        mode, obj_type, sha = parts
        if obj_type != "blob" or mode not in ("100644", "100755"):
            continue
        blobs[path_bytes.decode("utf-8", errors="surrogateescape")] = sha
    return blobs


def _git_read_blob(checkout: Path, sha: str, *, label: str) -> str:
    raw = _git_run(checkout, "cat-file", "blob", sha)
    try:
        return raw.decode("utf-8")
    except UnicodeError as exc:
        raise _TicketCheckError(f"{label} is not valid UTF-8") from exc


def _load_git_feature_map(checkout: Path, blobs: dict[str, str], verify: str) -> FeatureMap | None:
    tail = f"/{verify}/SKILL.md"
    best = min((path for path in blobs if ("/" + path).endswith(tail)), default=None)
    if best is None:
        return None
    skill_dir = best.removesuffix("/SKILL.md")
    prefix = f"{skill_dir}/features/" if skill_dir else "features/"
    dir_names = [
        path[len(prefix):]
        for path in blobs
        if path.startswith(prefix) and "/" not in path[len(prefix):]
    ]
    return read_feature_map(
        verify,
        skill_dir,
        dir_names,
        lambda path: _git_read_blob(checkout, blobs[path], label=path),
    )


def _load_features_dir(features_dir: Path, verify: str) -> FeatureMap:
    if not features_dir.is_dir():
        raise _TicketCheckError(f"features directory not found: {features_dir}")
    files: dict[str, Path] = {}
    try:
        for entry in sorted(features_dir.iterdir(), key=lambda item: item.name):
            if entry.is_file():
                files[f"features/{entry.name}"] = entry
    except OSError as exc:
        raise _TicketCheckError(f"cannot read features directory {features_dir}: {exc}") from exc

    def _read(path: str) -> str:
        target = files[path]
        try:
            return target.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise _TicketCheckError(f"cannot read feature file {target}: {exc}") from exc

    return read_feature_map(verify, "", [entry.name for entry in files.values()], _read)


def _format_ticket_preview(preview: TicketPreview) -> str:
    def _yes_no(value: bool) -> str:
        return "yes" if value else "no"

    def _join(items: Sequence[str]) -> str:
        return ", ".join(items) if items else "none"

    risk_text = (
        "none"
        if preview.risk is None
        else (f"{preview.risk} (source: {preview.risk_source})" if preview.risk_source else preview.risk)
    )
    plan_first_text = "none" if preview.plan_first is None else _yes_no(preview.plan_first)
    title_length_text = (
        f"none/{preview.title_limit}"
        if preview.title_length is None
        else f"{preview.title_length}/{preview.title_limit}"
    )
    journeys_text = _join([f"new:{item.id}" if item.new else item.id for item in preview.journeys])

    lines = [
        f"status: {'ok' if preview.ok else 'failed'}",
        f"intake_accepted: {_yes_no(preview.intake_accepted)}",
        f"repo: {preview.repo}",
        f"title: {preview.title if preview.title is not None else 'none'}",
        f"risk: {risk_text}",
        f"plan_first: {plan_first_text}",
        f"plan_mode: {preview.plan_mode}",
        f"start_state: {preview.start_state}",
        f"ticket_type: {preview.ticket_type or 'none'}",
        f"effective_type: {preview.effective_type}",
        f"main_fix: {_yes_no(preview.main_fix)}",
        f"target_branch: {preview.target_branch or 'none'}",
        f"depends_on: {preview.depends_on or 'none'}",
        f"paths: {_join(preview.paths)}",
        f"dependencies: {_join([ref.label(preview.repo) for ref in preview.dependencies])}",
        f"conflicts: {_join([ref.label(preview.repo) for ref in preview.conflicts])}",
        f"journeys: {journeys_text}",
        f"design_refs: {_join(preview.design_refs)}",
        f"body_length: {preview.body_length}/{preview.body_limit}",
        f"title_length: {title_length_text}",
        f"clipped: {_yes_no(preview.clipped)}",
    ]

    if preview.criteria:
        lines.append(f"criteria ({len(preview.criteria)}):")
        for criterion in preview.criteria:
            if criterion.owner == "qa":
                owner = f"qa: {', '.join(criterion.journeys)}" if criterion.journeys else "qa"
            else:
                owner = criterion.owner
            prefix = f"{criterion.id} [{owner}]" if criterion.id else f"[{owner}]"
            lines.append(f"  - {prefix}: {criterion.text}")
    else:
        lines.append("criteria (0): none")

    for heading, items in (
        ("assumed_environment", preview.assumed_environment),
        ("out_of_scope", preview.out_of_scope),
    ):
        if items:
            lines.append(f"{heading} ({len(items)}):")
            for item in items:
                lines.append(f"  - {item}")
        else:
            lines.append(f"{heading} (0): none")

    for heading, findings in (("warnings", preview.warnings), ("defects", preview.defects)):
        if findings:
            lines.append(f"{heading} ({len(findings)}):")
            for finding in findings:
                lines.append(f"  - [{finding.code}] ({finding.field}) {finding.message}")
        else:
            lines.append(f"{heading} (0): none")

    return "\n".join(lines)


def _factory_arg(value: str) -> tuple[str | None, Path]:
    repo, sep, rest = value.partition("=")
    if sep and _FACTORY_REPO.fullmatch(repo):
        return repo, Path(rest)
    return None, Path(value)


def _install_skills(argv: list[str]) -> int:
    parser = _Parser(prog="orch install-skills", add_help=True)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--cloud", action="store_true")
    parser.add_argument("--allow-unstable-checkout", action="store_true")
    parser.add_argument("--remove-claude-extras", action="store_true")
    args = parser.parse_args(argv)
    try:
        anchor, mode = _anchor("install-skills", args.home, args.project, args.cloud)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.remove_claude_extras:
        if mode != "local":
            print("orch install-skills: --remove-claude-extras is for a local install", file=sys.stderr)
            return 2
        errors = remove_claude_extras(anchor, rules_text(ROOT))
    else:
        unstable = unstable_checkout(ROOT) if mode == "local" and not args.allow_unstable_checkout else None
        if unstable:
            print(f"orch install-skills: {unstable}", file=sys.stderr)
            return 1
        errors = install_skills(ROOT, anchor, mode, rules=rules_text(ROOT) if mode == "local" else None)
    if errors:
        for message in errors:
            print(message, file=sys.stderr)
        return 1
    print("ok")
    return 0


def _doctor(argv: list[str]) -> int:
    parser = _Parser(prog="orch doctor", add_help=True)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--cloud", action="store_true")
    parser.add_argument("--responses", type=Path)
    parser.add_argument("--print-canary", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--harness", action="append", choices=[d.name for d in all_drivers()])
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--work", type=Path)
    args = parser.parse_args(argv)
    if args.print_canary and args.responses is not None:
        print("orch doctor: --print-canary does not take --responses", file=sys.stderr)
        return 2
    live_only = [flag for flag in ("machines", "orch", "harness", "timeout", "work")
                 if getattr(args, flag) is not None]
    if args.live and (args.print_canary or args.responses is not None or args.cloud):
        print("orch doctor: --live does not take --responses, --print-canary or --cloud",
              file=sys.stderr)
        return 2
    if live_only and not args.live:
        print(f"orch doctor: --{live_only[0]} needs --live", file=sys.stderr)
        return 2
    try:
        anchor, mode = _anchor("doctor", args.home, args.project, args.cloud)
        live = _live_canary(args) if args.live else None
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    code, prompt, errors = doctor(
        ROOT,
        anchor,
        mode,
        args.responses,
        print_canary=args.print_canary,
        live=live,
    )
    if prompt and not args.live:
        print(prompt, end="")
    for message in errors:
        print(message, file=sys.stderr)
    if code == 0 and not args.print_canary:
        print("ok")
    return code


def _live_canary(args: argparse.Namespace) -> Callable[[str], list[str]]:
    machines = _machines_config(args.machines, required=True)
    orch_path = args.orch if args.orch is not None else ROOT / "orch.yml"
    config, findings = load_orch_yml(orch_path, allow_placeholders=True)
    errors = [item.message for item in findings if item.severity == "error"]
    if config is None or errors:
        raise ValueError(f"{orch_path}: {errors[0] if errors else 'not loaded'}")
    run_id = f"doctor-{secrets.token_hex(4)}"
    work = args.work if args.work is not None else Path(tempfile.gettempdir()) / "orch-doctor"
    return lambda token: doctor_live.live_canary(
        machines, config.refused_harnesses, token, harnesses=args.harness,
        timeout=args.timeout if args.timeout is not None else skill_probe.DEFAULT_TIMEOUT,
        work=work, run_id=run_id,
    )


def _anchor(
    command: str,
    home: Path | None,
    project: Path | None,
    cloud: bool,
) -> tuple[Path, Mode]:
    if cloud and home is not None:
        raise ValueError(f"orch {command}: --home is the local install; use --project with --cloud")
    if not cloud and project is not None:
        raise ValueError(f"orch {command}: --project is the cloud install; pass --cloud")
    if cloud:
        anchor = project if project is not None else Path.cwd()
        mode: Mode = "cloud"
        return anchor, mode
    anchor = home if home is not None else Path.home()
    mode = "local"
    return anchor, mode
