from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from lib.qa_trial_limits import TRIAL_PROVIDERS
from lib.qa_trial_profiles import claude_capabilities, cursor_capabilities
from scripts.qa_trial_preflight import _isolated_ledger, _load_evidence, _reject_constant, assess, render_assessment

_ARM_UNKNOWNS = (
    *(f"arm:{provider}" for provider in TRIAL_PROVIDERS),
    *(f"capabilities:{provider}" for provider in TRIAL_PROVIDERS),
)
HOSTED_UNKNOWNS = ("pair", *_ARM_UNKNOWNS, "ledger-dir")
_CAPABILITIES = {"claude-cloud": claude_capabilities, "cursor-cloud": cursor_capabilities}
_ARM_KEYS = {"model", "effort", "environment", "work_root", "lane_id"}
_USAGE = "usage: qa_hosted_pair.py [--evidence FILE] [--pair FILE] [--ledger-dir DIR] [--launch]\n"


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        self.exit(2, _USAGE)


def _parser() -> _Parser:
    parser = _Parser(
        description="Assess the hosted Cursor versus Claude pair offline. Grants no launch authority.",
        allow_abbrev=False,
    )
    parser.add_argument("--evidence", metavar="FILE", help="JSON file of receipts and operator decisions")
    parser.add_argument("--pair", metavar="FILE", help="JSON file of both arms and their frozen capabilities")
    parser.add_argument("--ledger-dir", metavar="DIR", help="isolated directory for the durable trial ledger")
    parser.add_argument("--launch", action="store_true", help="request the launch; refused until it is composed")
    return parser


def _read_json(path: str | None) -> object:
    if path is None:
        return None
    try:
        value = json.loads(Path(path).read_bytes(), parse_constant=_reject_constant)
    except (OSError, ValueError, RecursionError):
        return False
    return False if value is None else value


def _text(value: object, *, optional: bool = False) -> bool:
    return (value is None and optional) or (isinstance(value, str) and value != "")


def _load_pair(path: str | None) -> tuple[set[str], set[str]]:
    pair = _read_json(path)
    if pair is None:
        return {"pair", *_ARM_UNKNOWNS}, set()
    if not isinstance(pair, Mapping) or set(pair) != {"repo", "arms"}:
        return set(_ARM_UNKNOWNS), {"pair-invalid:pair"}
    unknowns, reasons = set(), set()
    if not _text(pair["repo"]):
        reasons.add("pair-invalid:repo")
    arms = pair["arms"]
    if not isinstance(arms, Mapping) or set(arms) - set(TRIAL_PROVIDERS):
        return set(_ARM_UNKNOWNS), reasons | {"pair-invalid:arms"}
    for provider in TRIAL_PROVIDERS:
        if provider not in arms:
            unknowns.update((f"arm:{provider}", f"capabilities:{provider}"))
            continue
        arm = arms[provider]
        if not isinstance(arm, Mapping) or set(arm) - {"capabilities"} != _ARM_KEYS or not (
            _text(arm["model"], optional=True) and _text(arm["effort"], optional=True)
            and _text(arm["environment"]) and _text(arm["lane_id"])
            and _text(arm["work_root"]) and os.path.isabs(arm["work_root"])
        ):
            reasons.add(f"pair-invalid:{provider}")
        if not isinstance(arm, Mapping) or "capabilities" not in arm:
            unknowns.add(f"capabilities:{provider}")
        elif _CAPABILITIES[provider](arm["capabilities"]) is None:
            reasons.add(f"capabilities-refused:{provider}")
    return unknowns, reasons


def _ledger_reasons(path: str, evidence: object, env: Mapping[str, str]) -> set[str]:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        mode = None
    except OSError:
        return {"ledger-invalid"}
    if mode is not None and not stat.S_ISDIR(mode):
        return {"ledger-invalid"}
    receipts, _, _, _ = _load_evidence(evidence if isinstance(evidence, Mapping) else None)
    return set() if _isolated_ledger(Path(path), receipts, env) else {"ledger-not-isolated"}


def main(
    argv: list[str] | None = None,
    *,
    transports: Callable[[], object] | None = None,
    env: Mapping[str, str] = os.environ,
    clock: Callable[[], float] = time.time,
) -> int:
    args = _parser().parse_args(argv)
    evidence = _read_json(args.evidence)
    assessment = assess(evidence, now=clock(), env=env)
    unknowns, reasons = _load_pair(args.pair)
    if args.ledger_dir is None:
        unknowns.add("ledger-dir")
    else:
        reasons |= _ledger_reasons(args.ledger_dir, evidence, env)
    ready = assessment.decision == "go" and not unknowns and not reasons
    if not args.launch:
        reasons.add("launch-not-requested")
    elif ready:
        reasons.add("transports-unavailable")
    result = replace(
        assessment,
        decision="no-go",
        reasons=tuple(sorted(reasons.union(assessment.reasons))),
        input_unknowns=assessment.input_unknowns + tuple(name for name in HOSTED_UNKNOWNS if name in unknowns),
    )
    try:
        print(render_assessment(result))
    except ValueError:
        print("unsafe hosted pair assessment", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
