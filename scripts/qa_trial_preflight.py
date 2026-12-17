from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Literal, get_origin, get_type_hints

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from lib import qa_trial_readiness as readiness
from lib.qa_trial_limits import (
    TRIAL_PROVIDERS,
    BudgetApproval,
    MeterObservation,
    OperatorOptIn,
    PreflightAuthorization,
    StopCapability,
    TrialTarget,
    validate_preflight,
)
from lib.redact import redact

_MANIFEST = ROOT / "tests/fixtures/qa_provider_trial/manifest.sha256"
_AUTH_FIELDS = tuple(f.name for f in fields(PreflightAuthorization))
INPUT_UNKNOWNS = (
    "evidence",
    *(f"receipt:{provider}" for provider in TRIAL_PROVIDERS),
    *(name.replace("_", "-") for name in _AUTH_FIELDS),
)
RESIDUAL_UNKNOWNS = (
    "measured-spend", "hosted-stop-confirmation", "hosted-capability", "meter-reading-live", "case-bundle-provenance",
)


@dataclass(frozen=True)
class CanaryAssessment:
    decision: Literal["go", "no-go"]
    reasons: tuple[str, ...]
    input_unknowns: tuple[str, ...]
    preflight_reasons: tuple[str, ...]
    readiness: dict[str, object]
    residual_unknowns: tuple[str, ...] = field(default=RESIDUAL_UNKNOWNS, init=False)
    launch_authority: Literal["none"] = field(default="none", init=False)


def _record_fields(cls: type, raw: object) -> dict:
    if not isinstance(raw, Mapping) or set(raw) != {f.name for f in fields(cls)}:
        raise ValueError("invalid record")
    values = dict(raw)
    for key, annotation in get_type_hints(cls).items():
        value = values[key]
        if is_dataclass(annotation):
            values[key] = annotation(**_record_fields(annotation, value))
        elif get_origin(annotation) is tuple and isinstance(value, list):
            values[key] = tuple(value)
        elif get_origin(annotation) is frozenset:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError("invalid provider list")
            values[key] = frozenset(value)
        elif annotation is str and not isinstance(value, str):
            raise ValueError("invalid string")
    return values


def _load_evidence(
    evidence: Mapping[str, object] | None,
) -> tuple[dict[str, readiness.ArmReadinessReceipt], PreflightAuthorization, set[str], tuple[str, ...]]:
    errors = set()
    if not isinstance(evidence, Mapping):
        if evidence is not None:
            errors.add("evidence-invalid:evidence")
        evidence = {}
    if set(evidence) - {"receipts", *_AUTH_FIELDS}:
        errors.add("evidence-invalid:evidence")

    raw = evidence.get("receipts", {})
    if not isinstance(raw, Mapping):
        errors.add("evidence-invalid:receipts")
        raw = {}
    elif set(raw) - set(TRIAL_PROVIDERS):
        errors.add("evidence-invalid:receipts")

    def load(source: Mapping[str, object], name: str, cls: type):
        if name not in source:
            return None
        try:
            return cls(**_record_fields(cls, source[name]))
        except ValueError:
            errors.add(f"evidence-invalid:{name}")
            return None

    receipts = {}
    for provider in TRIAL_PROVIDERS:
        arm = load(raw, provider, readiness.ArmReadinessReceipt)
        if arm is not None:
            receipts[provider] = arm
    auth = PreflightAuthorization(
        target=load(evidence, "target", TrialTarget),
        opt_in=load(evidence, "opt_in", OperatorOptIn),
        approval=load(evidence, "approval", BudgetApproval),
        meter=load(evidence, "meter", MeterObservation),
        stop_capability=load(evidence, "stop_capability", StopCapability),
    )
    missing = set() if evidence else {"evidence"}
    missing.update(f"receipt:{p}" for p in TRIAL_PROVIDERS if p not in receipts)
    missing.update(name.replace("_", "-") for name in _AUTH_FIELDS if getattr(auth, name) is None)
    return receipts, auth, errors, tuple(name for name in INPUT_UNKNOWNS if name in missing)


def _frozen_digest_matches(digest: str) -> bool:
    try:
        frozen = _MANIFEST.read_text(encoding="ascii").strip().replace(":", "")
    except (OSError, UnicodeError):
        return False
    return re.fullmatch("[0-9a-f]{64}", frozen) is not None and digest.replace(":", "") == frozen


def assess(evidence: Mapping[str, object] | None, *, now: float, env: Mapping[str, str]) -> CanaryAssessment:
    receipts, auth, reasons, unknowns = _load_evidence(evidence)
    if env is None:
        reasons.add("evidence-invalid:env")
        env = {}
    report = readiness.check_pair_readiness(receipts, now=now, target="live", env=env)
    rendered = json.loads(readiness.render_readiness(report))
    if not (rendered["capable"] and rendered["live_qualified"]):
        reasons.add("readiness-not-qualified")
    preflight = validate_preflight(auth)
    reasons.update(preflight.reasons)
    if auth.target is not None:
        if not _frozen_digest_matches(auth.target.manifest_digest):
            reasons.add("manifest-digest-not-frozen")
        if any(arm.revision != auth.target.revision for arm in receipts.values()):
            reasons.add("receipt-revision-mismatch")
    if any(arm.control.control_id != "clean-dashboard" for arm in receipts.values()):
        reasons.add("control-not-frozen-clean")
    return CanaryAssessment(
        decision="go" if preflight.allowed and not reasons and not unknowns else "no-go",
        reasons=tuple(sorted(reasons)),
        input_unknowns=unknowns,
        preflight_reasons=preflight.reasons,
        readiness=rendered,
    )


def render_assessment(assessment: CanaryAssessment) -> str:
    payload = asdict(assessment)
    payload["launch_permission"] = payload.pop("launch_authority")
    out = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if redact(out) != out or readiness._PRIVATE_PATH.search(out) or readiness._UNGROUPED_HEX.search(out):
        raise ValueError("unsafe canary assessment")
    return out


def _reject_constant(name: str):
    raise ValueError("nonstandard JSON constant")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        self.exit(2, "usage: qa_trial_preflight.py [--evidence FILE]\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description="Assess a proposed hosted QA canary offline. Grants no launch authority.")
    parser.add_argument("--evidence", metavar="FILE", help="JSON file of receipts and operator decisions")
    args = parser.parse_args(argv)
    evidence = None
    if args.evidence is not None:
        try:
            evidence = json.loads(Path(args.evidence).read_bytes(), parse_constant=_reject_constant)
        except (OSError, ValueError, RecursionError):
            evidence = False
        if evidence is None:
            evidence = False
    result = assess(evidence, now=time.time(), env=os.environ)
    try:
        print(render_assessment(result))
    except ValueError:
        print("unsafe canary assessment", file=sys.stderr)
        return 2
    return 0 if result.decision == "go" else 1


if __name__ == "__main__":
    sys.exit(main())
