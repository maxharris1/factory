"""Fail-closed launch gates for a manual QA provider trial (docs/architecture/qa-provider-trial.md)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, DecimalException, Inexact, Rounded, localcontext
from types import MappingProxyType
from typing import Protocol

from lib.qa_storage import BUNDLE_CAP, RESULT_CAP

TRIAL_PROVIDERS: tuple[str, str] = ("claude-cloud", "cursor-cloud")
MAX_ATTEMPTS_PER_PROVIDER = 1
MAX_TOTAL_ATTEMPTS = 2
MAX_ARM_TIMEOUT_SECONDS = 1800
MAX_RESULT_BYTES = RESULT_CAP
MAX_BUNDLE_BYTES = BUNDLE_CAP


@dataclass(frozen=True)
class TrialTarget:
    revision: str
    manifest_digest: str


@dataclass(frozen=True)
class OperatorOptIn:
    enabled: bool
    revision: str
    manifest_digest: str


@dataclass(frozen=True)
class BudgetApproval:
    approved: bool
    revision: str
    manifest_digest: str
    provider_caps: Mapping[str, object]
    total_cap: object

    def __post_init__(self) -> None:
        if isinstance(self.provider_caps, Mapping):
            object.__setattr__(self, "provider_caps", MappingProxyType(dict(self.provider_caps)))


@dataclass(frozen=True)
class MeterObservation:
    available: bool
    trustworthy: bool


@dataclass(frozen=True)
class StopCapability:
    confirmed_providers: frozenset[str]

    def __post_init__(self) -> None:
        confirmed = self.confirmed_providers
        if isinstance(confirmed, (set, frozenset, list, tuple)) and all(isinstance(p, str) for p in confirmed):
            object.__setattr__(self, "confirmed_providers", frozenset(confirmed))


@dataclass(frozen=True)
class PreflightAuthorization:
    target: TrialTarget | None
    opt_in: OperatorOptIn | None
    approval: BudgetApproval | None
    meter: MeterObservation | None
    stop_capability: StopCapability | None


@dataclass(frozen=True)
class ValidatedBudget:
    provider_caps: Mapping[str, Decimal]
    total_cap: Decimal


@dataclass(frozen=True)
class PreflightDecision:
    allowed: bool
    reasons: tuple[str, ...]
    budget: ValidatedBudget | None = None


@dataclass(frozen=True)
class LaunchBudgetDecision:
    allowed: bool
    reasons: tuple[str, ...]
    worst_case_cost: Decimal | None = None
    arm_id: str | None = None


class TrialLauncher(Protocol):
    def launch(self, provider: str, worst_case_cost: Decimal) -> str: ...


class MeterProbe(Protocol):
    def observe(self) -> MeterObservation: ...


def _parse_amount(value: object, label: str, *, allow_zero: bool) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{label} must be a number")
    amount = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    if not amount.is_finite():
        raise ValueError(f"{label} must be finite")
    if amount < 0 or (amount == 0 and not allow_zero):
        raise ValueError(f"{label} is out of range")
    return amount


def parse_positive_amount(value: object, *, label: str = "amount") -> Decimal:
    return _parse_amount(value, label, allow_zero=False)


def parse_non_negative_amount(value: object, *, label: str = "amount") -> Decimal:
    return _parse_amount(value, label, allow_zero=True)


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _matches_target(record: OperatorOptIn | BudgetApproval, target: TrialTarget) -> bool:
    return record.revision == target.revision and record.manifest_digest == target.manifest_digest


def _validate_budget(approval: BudgetApproval) -> tuple[ValidatedBudget | None, list[str]]:
    caps = approval.provider_caps
    if not isinstance(caps, Mapping):
        return None, ["provider-caps-invalid"]
    reasons = []
    if set(caps) != set(TRIAL_PROVIDERS):
        reasons.append("provider-caps-mismatch")
    parsed = {}
    for provider in TRIAL_PROVIDERS:
        try:
            parsed[provider] = parse_positive_amount(caps.get(provider), label=f"{provider} cap")
        except ValueError:
            reasons.append(f"provider-cap-invalid:{provider}")
    try:
        total = parse_positive_amount(approval.total_cap, label="total cap")
    except ValueError:
        reasons.append("total-cap-invalid")
    if reasons:
        return None, reasons
    return ValidatedBudget(MappingProxyType(parsed), total), []


def _stop_confirmed(stop: StopCapability) -> bool:
    confirmed = stop.confirmed_providers
    return isinstance(confirmed, frozenset) and all(isinstance(p, str) for p in confirmed) and set(TRIAL_PROVIDERS) <= confirmed


def validate_preflight(auth: PreflightAuthorization | None) -> PreflightDecision:
    if auth is None:
        return PreflightDecision(False, ("authorization-missing",))
    target = auth.target
    if target is None or not (_identifier(target.revision) and _identifier(target.manifest_digest)):
        return PreflightDecision(False, ("target-invalid",))

    reasons: list[str] = []
    opt_in = auth.opt_in
    if opt_in is None:
        reasons.append("opt-in-missing")
    elif opt_in.enabled is not True:
        reasons.append("opt-in-disabled")
    elif not _matches_target(opt_in, target):
        reasons.append("opt-in-target-mismatch")

    budget = None
    approval = auth.approval
    if approval is None:
        reasons.append("approval-missing")
    elif approval.approved is not True:
        reasons.append("approval-not-granted")
    elif not _matches_target(approval, target):
        reasons.append("approval-target-mismatch")
    else:
        budget, budget_reasons = _validate_budget(approval)
        reasons.extend(budget_reasons)

    meter = auth.meter
    if not isinstance(meter, MeterObservation):
        reasons.append("meter-missing")
    elif meter.available is not True:
        reasons.append("meter-unavailable")
    elif meter.trustworthy is not True:
        reasons.append("meter-untrustworthy")

    stop = auth.stop_capability
    if stop is None:
        reasons.append("stop-capability-missing")
    elif not _stop_confirmed(stop):
        reasons.append("stop-capability-unconfirmed")

    if reasons:
        return PreflightDecision(False, tuple(reasons))
    return PreflightDecision(True, (), budget)


def check_launch_budget(
    decision: PreflightDecision,
    *,
    provider: str,
    worst_case_cost: object,
    provider_reserved: object = Decimal(0),
    total_reserved: object = Decimal(0),
) -> LaunchBudgetDecision:
    budget = decision.budget
    if not decision.allowed or budget is None:
        return LaunchBudgetDecision(False, ("preflight-not-allowed",))
    if provider not in TRIAL_PROVIDERS:
        return LaunchBudgetDecision(False, ("provider-unknown",))
    try:
        cost = parse_positive_amount(worst_case_cost, label="worst-case cost")
        provider_spent = parse_non_negative_amount(provider_reserved, label="provider reserved")
        total_spent = parse_non_negative_amount(total_reserved, label="total reserved")
    except ValueError:
        return LaunchBudgetDecision(False, ("amount-invalid",))

    reasons = []
    try:
        with localcontext() as exact:
            exact.prec = 100
            exact.traps[Inexact] = exact.traps[Rounded] = True
            provider_total = provider_spent + cost
            grand_total = total_spent + cost
    except DecimalException:
        return LaunchBudgetDecision(False, ("amount-invalid",))
    if provider_total > budget.provider_caps[provider]:
        reasons.append("provider-cap-exceeded")
    if grand_total > budget.total_cap:
        reasons.append("total-cap-exceeded")
    if reasons:
        return LaunchBudgetDecision(False, tuple(reasons), cost)
    return LaunchBudgetDecision(True, (), cost)


def _probe(meter_probe: MeterProbe) -> MeterObservation | None:
    try:
        observation = meter_probe.observe()
    except Exception:
        return None
    return observation if isinstance(observation, MeterObservation) else None


def guarded_launch(
    auth: PreflightAuthorization | None,
    launcher: TrialLauncher,
    *,
    provider: str,
    worst_case_cost: object,
    provider_reserved: object = Decimal(0),
    total_reserved: object = Decimal(0),
    meter_probe: MeterProbe | None = None,
) -> LaunchBudgetDecision:
    if meter_probe is not None and auth is not None:
        auth = PreflightAuthorization(auth.target, auth.opt_in, auth.approval, _probe(meter_probe), auth.stop_capability)
    decision = check_launch_budget(
        validate_preflight(auth),
        provider=provider,
        worst_case_cost=worst_case_cost,
        provider_reserved=provider_reserved,
        total_reserved=total_reserved,
    )
    if not decision.allowed:
        return decision
    arm_id = launcher.launch(provider, decision.worst_case_cost)
    return LaunchBudgetDecision(True, (), decision.worst_case_cost, arm_id)
