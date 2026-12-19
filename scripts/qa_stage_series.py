#!/usr/bin/env python3
"""Freeze, export and seal a QA stage-series study from explicit flags only.

Every subcommand takes the same study settings; `open_study` refuses any that
differ from the manifest frozen at `init`:

    python3 scripts/qa_stage_series.py init --study study/ \\
        --project maxharris1/factory --policy stage-budgets.json \\
        --resolution-seconds 30 --window-start 2026-12-01T00:00:00Z \\
        --window-stop 2026-12-15T00:00:00Z --cadence-seconds 300 --stale-after-seconds 60

    python3 scripts/qa_stage_series.py export <settings> --enable \\
        --at 2026-12-01T00:05:00Z --progress progress/ (--observations lanes.jsonl | --db orch.db)

    python3 scripts/qa_stage_series.py seal <settings> --out sealed/

`export` writes one tick and does nothing without `--enable`. Nothing is read
from the environment and there is no implicit time: `--at` is the only clock.
A path flag may not be empty and no flag but `--project` may repeat.

A refusal prints `qa_stage_series: <token>` to stderr and exits 2 without
writing. A write that fails part way prints `qa_stage_series: unwritable` and
exits 1; an export can then leave the slot's held file without its tick, and a
rerun of the same tick commits both. A conflicting tick, a failed seal or an
internal error also exits 1.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import NoReturn

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.eval_lane_health import EvalLaneHealthError  # noqa: E402
from lib.qa_lane_diagnosis import parse_utc  # noqa: E402
from lib.qa_stage_budget import BudgetPolicy, PolicyError, parse_policy  # noqa: E402
from lib.qa_stage_series import StudyError, StudySettings, export_tick, init_study, seal_study  # noqa: E402


class _Refused(Exception):
    pass


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not self.default:
            parser.error("repeated")
        setattr(namespace, self.dest, values)


def _path(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("empty")
    return Path(value)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _Refused("usage")


def _parser() -> _Parser:
    parser = _Parser(prog="qa_stage_series", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", allow_abbrev=False)
    export = commands.add_parser("export", allow_abbrev=False)
    seal = commands.add_parser("seal", allow_abbrev=False)
    for command in (init, export, seal):
        command.add_argument("--study", type=_path, required=True, action=_Once)
        command.add_argument("--project", action="append", required=True)
        command.add_argument("--policy", type=_path, required=True, action=_Once)
        command.add_argument("--resolution-seconds", type=int, required=True, action=_Once)
        command.add_argument("--window-start", required=True, action=_Once)
        command.add_argument("--window-stop", required=True, action=_Once)
        command.add_argument("--cadence-seconds", type=float, required=True, action=_Once)
        command.add_argument("--stale-after-seconds", type=float, required=True, action=_Once)
        command.add_argument("--fixed-seconds", type=float, default=420.0, action=_Once)
    export.add_argument("--enable", action="store_true")
    export.add_argument("--at", required=True, action=_Once)
    export.add_argument("--progress", type=_path, required=True, action=_Once)
    export.add_argument("--observations", type=_path, action=_Once)
    export.add_argument("--db", type=_path, action=_Once)
    seal.add_argument("--out", type=_path, required=True, action=_Once)
    return parser


def _timestamp(value: str) -> float:
    try:
        return parse_utc(value).timestamp()
    except EvalLaneHealthError:
        raise _Refused("time") from None


def _policy(path: Path) -> BudgetPolicy:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise _Refused("policy-unreadable") from None
    try:
        return parse_policy(raw)
    except (PolicyError, TypeError, AttributeError):
        raise _Refused("policy") from None


def _settings(args: argparse.Namespace) -> StudySettings:
    return StudySettings(
        projects=tuple(args.project),
        policy=_policy(args.policy),
        resolution_seconds=args.resolution_seconds,
        window_start=_timestamp(args.window_start),
        window_stop=_timestamp(args.window_stop),
        cadence_seconds=args.cadence_seconds,
        stale_after=args.stale_after_seconds,
        fixed_seconds=args.fixed_seconds,
    )


def _run(args: argparse.Namespace) -> tuple[dict[str, object], int]:
    if args.command == "export":
        if not args.enable:
            raise _Refused("disabled")
        if (args.observations is None) == (args.db is None):
            raise _Refused("source")
        at = _timestamp(args.at)
        tick = export_tick(
            args.study, _settings(args), at=at, progress=args.progress, observations=args.observations, db=args.db,
        )
        return asdict(tick), int(tick.outcome == "conflict")
    settings = _settings(args)
    if args.command == "init":
        study = init_study(args.study, settings)
        return {"settings": study.settings, "spec": settings.spec.digest}, 0
    seal = seal_study(args.study, settings, args.out)
    return asdict(seal), int(seal.status == "failed")


def main(argv: list[str] | None = None) -> int:
    try:
        body, code = _run(_parser().parse_args(argv))
    except (_Refused, StudyError) as refused:
        sys.stderr.write(f"qa_stage_series: {refused}\n")
        return 1 if str(refused) == "unwritable" else 2
    except Exception:
        sys.stderr.write("qa_stage_series: internal\n")
        return 1
    sys.stdout.write(json.dumps(body, sort_keys=True) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
