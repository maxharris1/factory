"""orch check-config, install-skills and doctor handlers."""

from __future__ import annotations

import argparse
import importlib
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from lib import doctor_live, skill_probe
from lib.factory_md import EXAMPLE_PATHS, load_factory_md
from lib.harnesses import all_drivers
from lib.load import Finding
from lib.machines_yml import load_machines_yml
from lib.orch_yml import (
    bot_approver_findings,
    hold_approver_findings,
    project_device_findings,
    qa_storage_findings,
    refused_harness_findings,
    linear_approver_findings,
    load_orch_yml,
)
from lib.pstack_models import rules_text
from lib.pstack_pin import Mode, doctor, install_skills, remove_claude_extras, unstable_checkout
from lib.remote import REQUIRED_PYTHON_MODULES
from lib.role_router import load_routing_yml
from lib.commands.common import DB_ENV, ROOT, _Parser, _machines_config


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


def _doctor_runtime(argv: list[str]) -> int:
    parser = _Parser(prog="orch doctor-runtime", add_help=True)
    parser.parse_args(argv)
    errors: list[str] = []
    for module, package in REQUIRED_PYTHON_MODULES.items():
        try:
            importlib.import_module(module)
        except Exception:
            errors.append(f"{package} ({module}) is not importable under {sys.executable}")
    expected_orch = Path.home() / ".local/bin/orch"
    orch = shutil.which("orch")
    if orch is None:
        errors.append("orch is not on PATH")
    elif Path(orch).resolve() != expected_orch.resolve():
        errors.append(f"orch on PATH is not {expected_orch}")
    configured = os.environ.get(DB_ENV)
    if not configured:
        errors.append(f"{DB_ENV} is not set")
    else:
        database = Path(configured)
        if not database.is_file():
            errors.append(f"{DB_ENV} database does not exist")
        else:
            try:
                with sqlite3.connect(database) as connection:
                    connection.execute("SELECT 1").fetchone()
                    tables = {
                        str(row[0])
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    }
                    if not {"jobs", "handled_comments"} <= tables:
                        errors.append(
                            f"{DB_ENV} database is missing runtime tables"
                        )
            except sqlite3.Error:
                errors.append(f"{DB_ENV} database is not valid SQLite")
    for error in errors:
        print(f"orch doctor-runtime: {error}", file=sys.stderr)
    if errors:
        return 1
    print("ok")
    return 0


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
