from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import stat
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from lib.qa_hosted_pair import Collector, HostedPairArms, LiveMeter, MeterReader, PairArm, PairRecord
from lib.qa_runners.claude_cloud import ClaudeCloudRunner
from lib.qa_runners.cursor_cloud import CursorCloudRunner
from lib.qa_trial_limits import LEDGER_FILE, TRIAL_PROVIDERS, TrialLedger
from lib.qa_trial_profiles import (
    ProfileRequest, bind_profile, claude_capabilities, cursor_capabilities, environment_fingerprint,
)
from lib.qa_trial_readiness import check_pair_readiness
from scripts.qa_trial_preflight import (
    _canonical, _isolated_ledger, _load_evidence, _reject_constant, assess, launch_pair, prepare, render_assessment,
)

_ARM_UNKNOWNS = (
    *(f"arm:{provider}" for provider in TRIAL_PROVIDERS),
    *(f"capabilities:{provider}" for provider in TRIAL_PROVIDERS),
)
HOSTED_UNKNOWNS = ("pair", *_ARM_UNKNOWNS, "ledger-dir")
_CAPABILITIES = {"claude-cloud": claude_capabilities, "cursor-cloud": cursor_capabilities}
_ARM_KEYS = {"model", "effort", "environment", "work_root", "lane_id"}
_USAGE = "usage: qa_hosted_pair.py [--evidence FILE] [--pair FILE] [--ledger-dir DIR] [--launch]\n"


@dataclass(frozen=True)
class Transports:
    runners: Mapping[str, ClaudeCloudRunner | CursorCloudRunner]
    collectors: Mapping[str, Collector]
    meter_readers: Mapping[str, MeterReader]


def production_transports(pair: Mapping[str, object], env: Mapping[str, str]) -> Transports:
    raise LookupError("transports-unavailable")


class _Refusal(Exception):
    pass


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
    parser.add_argument("--launch", action="store_true", help="request the launch; refused until every live check passes")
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


def _load_pair(path: str | None) -> tuple[object, set[str], set[str]]:
    pair = _read_json(path)
    if pair is None:
        return pair, {"pair", *_ARM_UNKNOWNS}, set()
    if not isinstance(pair, Mapping) or set(pair) != {"repo", "arms"}:
        return pair, set(_ARM_UNKNOWNS), {"pair-invalid:pair"}
    unknowns, reasons = set(), set()
    if not _text(pair["repo"]):
        reasons.add("pair-invalid:repo")
    arms = pair["arms"]
    if not isinstance(arms, Mapping) or set(arms) - set(TRIAL_PROVIDERS):
        return pair, set(_ARM_UNKNOWNS), reasons | {"pair-invalid:arms"}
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
    return pair, unknowns, reasons


def _ledger_reasons(path: Path, evidence: object, env: Mapping[str, str]) -> set[str]:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        mode = None
    except OSError:
        return {"ledger-invalid"}
    if mode is not None and not stat.S_ISDIR(mode):
        return {"ledger-invalid"}
    receipts, _, _, _ = _load_evidence(evidence if isinstance(evidence, Mapping) else None)
    if not _isolated_ledger(path, receipts, env):
        return {"ledger-not-isolated"}
    return set() if mode is not None or path.parent.is_dir() else {"ledger-invalid"}


def _ledger_used(ledger_dir: Path) -> bool:
    try:
        return os.lstat(ledger_dir / LEDGER_FILE).st_size > 0
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _fresh_work_root(root: Path, runner: object, ledger_dir: Path, receipts: Mapping, env: Mapping[str, str]) -> bool:
    try:
        if root != runner.config.work_root or root.is_symlink():
            return False
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            return False
        ledger = Path(os.path.abspath(ledger_dir))
        for left, right in ((root, ledger), (root.resolve(), ledger.resolve())):
            if left.is_relative_to(right) or right.is_relative_to(left):
                return False
    except (OSError, RuntimeError):
        return False
    return _isolated_ledger(root, receipts, env) and _isolated_ledger(root.resolve(), receipts, env)


def _launch(
    pair: Mapping, evidence: Mapping, ledger_dir: Path, *, transports: Callable[..., Transports],
    env: Mapping[str, str], clock: Callable[[], float], sleep: Callable[[float], None],
) -> int:
    if _ledger_used(ledger_dir):
        raise _Refusal("ledger-used")
    try:
        built = transports(pair, env)
    except Exception:
        raise _Refusal("transports-unavailable") from None
    receipts, auth, _, _ = _load_evidence(evidence)
    report = check_pair_readiness(receipts, now=clock(), target="live", env=env)
    arms, refusals = {}, set()
    for provider in TRIAL_PROVIDERS:
        arm = pair["arms"][provider]
        runner = built.runners[provider]
        caps = _CAPABILITIES[provider](arm["capabilities"])
        fingerprint = environment_fingerprint(provider, arm["environment"])
        request = ProfileRequest(provider, arm["model"], arm["effort"], fingerprint)
        bound = bind_profile(request, caps, report).profile
        if bound is None:
            refusals.add(f"profile-unbound:{provider}")
        root = Path(arm["work_root"])
        if not _fresh_work_root(root, runner, ledger_dir, receipts, env):
            refusals.add(f"work-root-not-fresh:{provider}")
        collector = built.collectors[provider]
        arms[provider] = PairArm(runner, request, caps, bound, arm["environment"], root, arm["lane_id"], collector)
    if refusals:
        raise _Refusal(*refusals)
    try:
        pair_arms = HostedPairArms(arms, target=auth.target, readiness=report, repo=pair["repo"])
    except ValueError:
        raise _Refusal("pair-invalid:arms") from None
    meter = LiveMeter(built.meter_readers, clock=clock)
    if not meter.observe().available:
        raise _Refusal("meter-not-live")
    for provider in TRIAL_PROVIDERS:
        try:
            built.runners[provider].ping()
        except Exception:
            refusals.add(f"stop-capability-unreachable:{provider}")
    if refusals:
        raise _Refusal(*refusals)

    arm_values = [pair["arms"][p][key] for p in TRIAL_PROVIDERS for key in ("model", "environment", "lane_id")]
    forbidden = [value for value in arm_values if value is not None]
    try:
        prepared = prepare(evidence, now=clock(), env=env, ledger_dir=ledger_dir, forbidden_values=forbidden)
    except ValueError as exc:
        raise _Refusal(*str(exc).split(",")) from None
    stop = threading.Event()
    previous = {sig: signal.signal(sig, lambda *_: stop.set()) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        launch = launch_pair(
            prepared, evidence, now=clock(), env=env, launcher=pair_arms,
            operator=SimpleNamespace(stop_requested=stop.is_set), ledger_dir=ledger_dir,
            forbidden_values=forbidden, meter_probe=meter, sleep=sleep,
        )
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if launch.refused:
        raise _Refusal(*launch.refused)
    digest = hashlib.sha256(_canonical(prepared.payload).encode()).hexdigest()
    record = PairRecord.of(launch, pair_arms, payload_digest=digest, terminal=pair_arms.confirm_terminal())
    try:
        record.write(TrialLedger(ledger_dir))
    except (OSError, ValueError):
        print("unsafe hosted pair record", file=sys.stderr)
        return 2
    print(record.render())
    returned = all(arm.outcome == "returned" for arm in launch.dispositions.values())
    return 0 if returned and not record.shutdown["escalation_required"] else 1


def main(
    argv: list[str] | None = None,
    *,
    transports: Callable[[Mapping[str, object], Mapping[str, str]], Transports] = production_transports,
    env: Mapping[str, str] = os.environ,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    args = _parser().parse_args(argv)
    evidence = _read_json(args.evidence)
    assessment = assess(evidence, now=clock(), env=env)
    pair, unknowns, reasons = _load_pair(args.pair)
    ledger_dir = None if args.ledger_dir is None else Path(os.path.abspath(args.ledger_dir))
    if ledger_dir is None:
        unknowns.add("ledger-dir")
    else:
        reasons |= _ledger_reasons(ledger_dir, evidence, env)
    ready = assessment.decision == "go" and not unknowns and not reasons
    if not args.launch:
        reasons.add("launch-not-requested")
    elif ready:
        try:
            return _launch(
                pair, evidence, ledger_dir, transports=transports, env=env, clock=clock, sleep=sleep,
            )
        except _Refusal as refusal:
            reasons.update(refusal.args)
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
