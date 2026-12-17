from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal, Protocol, get_args, get_origin, get_type_hints

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from lib import qa_trial_readiness as readiness
from lib.qa_env_manifest import overlaps_production_state, production_state_dirs
from lib.qa_trial_limits import (
    MAX_ARM_TIMEOUT_SECONDS,
    TRIAL_PROVIDERS,
    ArmObservationError,
    BudgetApproval,
    LaunchBudgetDecision,
    MeterObservation,
    MeterProbe,
    OperatorOptIn,
    PreflightAuthorization,
    StopCapability,
    StopReason,
    TrialLedger,
    TrialTarget,
    check_launch_budget,
    safe_summary,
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
    if preflight.budget is not None:
        first, second = TRIAL_PROVIDERS
        caps = preflight.budget.provider_caps
        second_reservation = check_launch_budget(
            preflight, provider=second, worst_case_cost=caps[second], total_reserved=caps[first],
        )
        reasons.update(second_reservation.reasons)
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


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


POLL_SECONDS = 30
ARM_STATES = frozenset({"running", "returned", "refused", "bad_evidence"})
ArmFault = Literal["failed_start", "refused", "bad_evidence", "timeout", "collection_fault", "missing_data"]
ArmOutcome = Literal[ArmFault, "returned", "stopped", "not_launched"]
ArmTiming = dict[str, float | Literal["unknown"]]


@dataclass(frozen=True)
class ArmObservation:
    state: str
    result_bytes: object = None
    bundle_bytes: object = None


class HostedArms(Protocol):
    def launch(self, provider: str, worst_case_cost: Decimal, payload: dict[str, object]) -> str: ...

    def observe(self, provider: str, arm_id: str) -> ArmObservation: ...

    def request_stop(self, reservation_id: str, provider: str, arm_id: str | None, reason: StopReason) -> None: ...

    def confirm_stopped(self, reservation_id: str, provider: str, arm_id: str | None) -> bool: ...


class OperatorControl(Protocol):
    def stop_requested(self) -> bool: ...


@dataclass(frozen=True)
class ArmDisposition:
    outcome: ArmOutcome
    reasons: tuple[str, ...] = ()
    stop_confirmed: bool | None = None


@dataclass
class _BoundLauncher:
    launcher: HostedArms
    payload_json: str
    attempted: bool = False

    def launch(self, provider: str, worst_case_cost: Decimal) -> str:
        self.attempted = True
        return self.launcher.launch(provider, worst_case_cost, json.loads(self.payload_json))


@dataclass(frozen=True)
class PreparedCanary:
    payload: dict[str, object]
    binding: str


def _unknown_timing() -> ArmTiming:
    return dict.fromkeys(TRIAL_PROVIDERS, "unknown")


@dataclass(frozen=True)
class PairLaunch:
    attempted: tuple[str, ...] = ()
    dispositions: dict[str, ArmDisposition] = field(default_factory=dict)
    refused: tuple[str, ...] = ()
    ledger: dict | None = None
    timing: ArmTiming = field(default_factory=_unknown_timing)
    faults: dict[str, int] = field(default_factory=lambda: dict.fromkeys(get_args(ArmFault), 0), init=False)
    launch_authority: Literal["none"] = field(default="none", init=False)

    def __post_init__(self) -> None:
        for arm in self.dispositions.values():
            if arm.outcome in self.faults:
                self.faults[arm.outcome] += 1


def _refused_pair(reasons: tuple[str, ...]) -> PairLaunch:
    dispositions = {provider: ArmDisposition("not_launched", reasons) for provider in TRIAL_PROVIDERS}
    return PairLaunch(dispositions=dispositions, refused=reasons)


def _binding(
    evidence: Mapping[str, object], forbidden_values: Sequence[str], payload: dict[str, object], ledger_dir: Path,
) -> str:
    path = os.path.abspath(ledger_dir)
    bound = _canonical((evidence, forbidden_values, payload, path, os.path.realpath(path)))
    return hashlib.sha256(bound.encode()).hexdigest()


def prepare(
    evidence: Mapping[str, object], *, now: float, env: Mapping[str, str], ledger_dir: Path,
    forbidden_values: Sequence[str] = (),
) -> PreparedCanary:
    try:
        snapshot, forbidden_values = json.loads(_canonical((evidence, forbidden_values)))
    except (TypeError, ValueError, RecursionError):
        raise ValueError("evidence-invalid:evidence") from None
    assessment = assess(snapshot, now=now, env=env)
    if assessment.decision != "go":
        raise ValueError(",".join(assessment.reasons))
    receipts, _, _, _ = _load_evidence(snapshot)
    left, right = (
        readiness.blinded_arm_payload(receipts[p], forbidden_values=forbidden_values) for p in TRIAL_PROVIDERS
    )
    if _canonical(left) != _canonical(right):
        raise ValueError("payload-mismatch")
    return PreparedCanary(left, _binding(snapshot, forbidden_values, left, ledger_dir))


def _isolated_ledger(
    ledger_dir: Path, receipts: Mapping[str, readiness.ArmReadinessReceipt], env: Mapping[str, str],
) -> bool:
    try:
        excluded = production_state_dirs(env, None)
        for receipt in receipts.values():
            paths = receipt.paths
            for root in (paths.workspace_root, paths.datastore_root, paths.evidence_root):
                excluded.update((Path(root), Path(root).resolve()))
        return not overlaps_production_state(Path(os.path.abspath(ledger_dir)), excluded)
    except (OSError, RuntimeError, ValueError):
        return False


def _stop_reasons(ledger: TrialLedger, reservation_id: str) -> tuple[str, ...]:
    snap = ledger.snapshot()
    stops = snap.stop_requests
    own = [stop.reason for stop in stops if stop.trigger_reservation_id == reservation_id] or [s.reason for s in stops]
    return tuple(dict.fromkeys(reason.value for reason in (*own, *snap.failed_stop_reasons)))


def _stop_requested(operator: OperatorControl) -> bool:
    try:
        return operator.stop_requested() is not False
    except Exception:
        return True


def _watch(
    ledger: TrialLedger,
    arms: HostedArms,
    operator: OperatorControl,
    provider: str,
    decision: LaunchBudgetDecision,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    timing: ArmTiming,
) -> tuple[ArmOutcome, tuple[str, ...]]:
    rid, arm_id = decision.reservation_id, decision.arm_id
    started = clock()

    def cancel(outcome: ArmOutcome, reasons: tuple[str, ...] = ()) -> tuple[ArmOutcome, tuple[str, ...]]:
        reason = StopReason.TIMEOUT_EXCEEDED if outcome == "timeout" else StopReason.OPERATOR_CANCELLED
        ledger.request_stop(reason, stopper=arms, trigger_reservation_id=rid)
        return outcome, reasons or (reason.value,)

    while True:
        if _stop_requested(operator):
            return cancel("stopped")
        try:
            seen = arms.observe(provider, arm_id)
            state, result_bytes, bundle_bytes = seen.state, seen.result_bytes, seen.bundle_bytes
        except Exception:
            return cancel("collection_fault", ("observation-failed",))
        elapsed = clock() - started
        timing[provider] = elapsed
        if not isinstance(state, str) or state not in ARM_STATES:
            return cancel("collection_fault", ("observation-failed",))
        sizes = (("result_bytes", result_bytes), ("bundle_bytes", bundle_bytes))
        missing = tuple(f"observation-missing:{name}" for name, value in sizes if value is None)
        if missing:
            if elapsed > MAX_ARM_TIMEOUT_SECONDS:
                return cancel("timeout")
            if state in ("refused", "bad_evidence"):
                return cancel(state)
            return cancel("missing_data", missing)
        try:
            dispatch = ledger.observe_arm_limits(
                reservation_id=rid, elapsed_seconds=elapsed,
                result_bytes=result_bytes, bundle_bytes=bundle_bytes, stopper=arms,
            )
        except ArmObservationError as exc:
            reasons = tuple(f"observation-invalid:{name}" for name in exc.fields)
            if exc.dispatch is None:
                return cancel("collection_fault", reasons)
            return "collection_fault", reasons
        if dispatch.stopped:
            reasons = _stop_reasons(ledger, rid)
            return ("timeout" if StopReason.TIMEOUT_EXCEEDED.value in reasons else "stopped"), reasons
        if state == "returned":
            return cancel("stopped") if _stop_requested(operator) else ("returned", ())
        if state != "running":
            return cancel(state)
        sleep(POLL_SECONDS)


def launch_pair(
    prepared: PreparedCanary,
    evidence: Mapping[str, object],
    *,
    now: float,
    env: Mapping[str, str],
    launcher: HostedArms,
    operator: OperatorControl,
    ledger_dir: Path,
    forbidden_values: Sequence[str] = (),
    meter_probe: MeterProbe | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> PairLaunch:
    try:
        snapshot, payload = json.loads(_canonical((evidence, prepared.payload)))
        binding = _binding(snapshot, forbidden_values, payload, ledger_dir)
    except (TypeError, ValueError, RecursionError):
        return _refused_pair(("binding-replaced",))
    if binding != prepared.binding:
        return _refused_pair(("binding-replaced",))
    assessment = assess(snapshot, now=now, env=env)
    if assessment.decision != "go":
        return _refused_pair(assessment.reasons)

    receipts, auth, _, _ = _load_evidence(snapshot)
    if not _isolated_ledger(ledger_dir, receipts, env):
        return _refused_pair(("ledger-not-isolated",))
    budget = validate_preflight(auth).budget
    assert budget is not None
    ledger = TrialLedger(ledger_dir)
    payload_json = _canonical(payload)
    attempted: list[str] = []
    started: dict[str, str] = {}
    timing = _unknown_timing()
    outcomes: dict[str, tuple[ArmOutcome, tuple[str, ...]]] = dict.fromkeys(
        TRIAL_PROVIDERS, ("not_launched", ("pair-stopped",)),
    )
    for provider in TRIAL_PROVIDERS:
        if attempted and _stop_requested(operator):
            outcomes[provider] = ("not_launched", (StopReason.OPERATOR_CANCELLED.value,))
            break
        bound = _BoundLauncher(launcher, payload_json)
        decision = ledger.launch(
            auth, bound, provider=provider, worst_case_cost=budget.provider_caps[provider],
            meter_probe=meter_probe, stopper=launcher,
        )
        if bound.attempted:
            attempted.append(provider)
        if decision.arm_id is not None:
            started[provider] = decision.reservation_id
        if decision.allowed:
            outcomes[provider] = _watch(ledger, launcher, operator, provider, decision, clock, sleep, timing)
        else:
            outcome = "stopped" if decision.arm_id is not None else "failed_start" if bound.attempted else "not_launched"
            outcomes[provider] = (outcome, decision.reasons)
        if outcomes[provider][0] != "returned":
            break

    confirmation = None
    if any(outcome != "returned" for outcome, _ in outcomes.values()):
        if not ledger.snapshot().stopped:
            ledger.request_stop(StopReason.OPERATOR_CANCELLED, stopper=launcher)
        confirmation = ledger.confirm_stop(launcher)
    final = ledger.snapshot()
    summary = safe_summary(final)
    confirmed = set(confirmation.confirmed if confirmation else ()) - final.stale_confirmations
    dispositions = {
        provider: ArmDisposition(
            outcome, reasons,
            None if provider not in started or not final.stopped else started[provider] in confirmed,
        )
        for provider, (outcome, reasons) in outcomes.items()
    }
    unresolved = sum(d.stop_confirmed is False for d in dispositions.values())
    summary["stop_confirmation_reasons"] = list(confirmation.reasons) if confirmation else []
    summary["unconfirmed_stop_count"] = max(summary["unconfirmed_stop_count"], unresolved)
    if unresolved or summary["stop_confirmation_reasons"]:
        summary["escalation_required"] = True
    return PairLaunch(tuple(attempted), dispositions, ledger=summary, timing=timing)


def render_assessment(assessment: CanaryAssessment) -> str:
    payload = asdict(assessment)
    payload["launch_permission"] = payload.pop("launch_authority")
    out = _canonical(payload)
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
