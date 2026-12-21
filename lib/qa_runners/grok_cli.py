from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from lib.qa_runners import Lane
from lib.qa_runners.grok_cli_accounts import EXCLUSION_CODES, REASONS, Candidate, TrustedEvidence
from lib.qa_runners.grok_cli_contract import (
    PINNED_CLI_VERSION,
    CapabilityEvidence,
    CapabilityMatrix,
    CommandRequest,
    ContractDecision,
    HelpFixtures,
    ListingObservation,
    WorkerConsumerDecision,
    capability_matrix,
    evaluate_contract,
)
from lib.qa_runners.grok_cli_help import capability_matrix_from_help
from lib.qa_runners.grok_cli_plan import SUPPORTED_CLI_PARAMS, CheckoutSpec, LaunchPlan, PinRequest, Refusal
from lib.qa_runners.grok_cli_observer import observe_bound_attempt
from lib.qa_runners.grok_cli_records import observe_versioned_records
from lib.qa_runners.pool import AccountStateReader
from lib.qa_trial_profiles import ExecutionReceipt
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS

__all__ = [
    "BillingProof",
    "FIRST_MISSING_PROOF_ORDER",
    "OneSendRecoveryProof",
    "PrivateCollectionProof",
    "ProductionOptIn",
    "ProductionProofBundle",
    "ProofScope",
    "READINESS_REFUSAL_CODES",
    "ReadinessDecision",
    "ServedProfileProof",
    "UnattendedCancellationProof",
    "evaluate_versioned_contract",
    "observe_bound_attempt",
    "observe_versioned_records",
    "resolve_pin",
]

FIRST_MISSING_PROOF_ORDER: tuple[str, ...] = (
    "trusted-opt-in", "explicit-grok-pin", "cli-contract", "revision-and-environment",
    "included-only-protection", "settled-zero-paid-billing", "served-grok-profile",
    "private-collection", "one-send-recovery", "unattended-cancellation",
)
READINESS_REFUSAL_CODES: frozenset[str] = EXCLUSION_CODES | REASONS | frozenset({
    "opt-in-disabled", "pilot-pass-only", "invalid-opt-in", "invalid-clock",
    "contract-unverified", "contract-incompatible", "lane-commits-mismatch", "plan-drift",
    "missing-proof", "scope-mismatch", "stale-proof", "billing-not-settled-zero",
    "profile-not-qualified", "collection-unverified", "recovery-unverified",
    "absence-unproved", "cancellation-unverified", "consumer-gate-refused",
})

# Copies of the grok_cli_plan pin rules: lib/ may not add private cross-module imports.
_AUTO_SEGMENTS = frozenset({"auto", "default", "latest"})
_GROK_PIN_RE = re.compile(r"\Agrok-[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_PARAM_VALUE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")


def _validate_model(model: object, approved_models: frozenset[str]) -> Refusal | None:
    if type(model) is not str or not model.strip():
        return Refusal("missing-pin", "model")
    segments = set(re.split(r"[^a-z0-9]+", model.lower()))
    if segments & _AUTO_SEGMENTS:
        return Refusal("auto", "model")
    if "unknown" in segments:
        return Refusal("unknown", "model")
    if not model.startswith("grok-"):
        return Refusal("non-grok", "model")
    if _GROK_PIN_RE.fullmatch(model) is None or model not in approved_models:
        return Refusal("unknown", "model")
    return None


def _valid_param_value(value: object) -> bool:
    return type(value) is str and _PARAM_VALUE_RE.fullmatch(value) is not None


def _lane_params(model_params: object) -> dict[str, str] | Refusal:
    if type(model_params) is not tuple:
        return Refusal("unrepresentable", "model_params")
    params: dict[str, str] = {}
    for entry in model_params:
        if type(entry) is not tuple or len(entry) != 2:
            return Refusal("unrepresentable", "model_params")
        key, value = entry
        if type(key) is not str or key not in SUPPORTED_CLI_PARAMS:
            return Refusal("unrepresentable", "model_params")
        if key in params or not _valid_param_value(value):
            return Refusal("unrepresentable", key)
        params[key] = value
    return params


def resolve_pin(lane: object, *, approved_models: object, operator_pin: object = None) -> PinRequest | Refusal:
    """Resolve the lane's explicit Grok pin; fall back to ``operator_pin`` only for a lane with no model or params."""
    if type(lane) is not Lane:
        return Refusal("invalid-target", "lane")
    if type(approved_models) is not frozenset or not all(type(item) is str for item in approved_models):
        return Refusal("invalid-target", "approved_models")

    if lane.model is None:
        if type(lane.model_params) is not tuple:
            return Refusal("unrepresentable", "model_params")
        if lane.model_params:
            return Refusal("missing-pin", "model")
        if type(operator_pin) is not PinRequest:
            return Refusal("missing-pin", "model")
        refusal = _validate_model(operator_pin.model, approved_models)
        if refusal is not None:
            return refusal
        for name in sorted(SUPPORTED_CLI_PARAMS):
            value = getattr(operator_pin, name)
            if value is not None and not _valid_param_value(value):
                return Refusal("unrepresentable", name)
        return PinRequest(model=operator_pin.model, effort=operator_pin.effort, speed=operator_pin.speed)

    refusal = _validate_model(lane.model, approved_models)
    if refusal is not None:
        return refusal
    params = _lane_params(lane.model_params)
    if isinstance(params, Refusal):
        return params
    return PinRequest(model=lane.model, effort=params.get("effort"), speed=params.get("speed"))


def _legacy_options(usage: str, flags: frozenset[str], value_flags: frozenset[str]) -> str:
    rows = [f"  {flag} <value>  d" if flag in value_flags else f"  {flag}  d" for flag in sorted(flags)]
    # The non-allowlisted help row keeps the Options: section non-empty when no allowlisted flag survives.
    return "\n".join([usage, "", "Options:", *rows, "  -h, --help  d"]) + "\n"


def _canonical_legacy_help(matrix: CapabilityMatrix) -> HelpFixtures:
    commands = [f"  {cmd}  d" for cmd in sorted(matrix.subcommands)]
    canonical = HelpFixtures(
        cli_version=PINNED_CLI_VERSION,
        cloud="\n".join(["Usage: grok cloud [options] [command]", "", "Commands:", *commands, "  help  d"]) + "\n",
        send=_legacy_options("Usage: grok cloud send [options]", matrix.send_flags, matrix.send_value_flags),
        get=_legacy_options("Usage: grok cloud get [options] <id>", matrix.get_flags, matrix.get_value_flags),
        list_help=_legacy_options("Usage: grok cloud list [options]", matrix.list_flags, matrix.list_value_flags),
    )
    if capability_matrix(canonical) != matrix:
        raise RuntimeError("canonical legacy help does not round-trip the capability matrix")
    return canonical


def evaluate_versioned_contract(
    help_fixtures: HelpFixtures,
    request: CommandRequest,
    evidence: CapabilityEvidence | None = None,
    *,
    expected_cli_version: str | None = None,
) -> ContractDecision:
    """Evaluate 2.0.25 help in either clap or legacy layout; other releases go to evaluate_contract() unchanged."""
    if (
        isinstance(help_fixtures, HelpFixtures)
        and type(help_fixtures.cli_version) is str
        and help_fixtures.cli_version == PINNED_CLI_VERSION
    ):
        matrix = capability_matrix_from_help(help_fixtures)
        if matrix is None:
            help_fixtures = HelpFixtures(cli_version=PINNED_CLI_VERSION, cloud="", send="", get="", list_help="")
        else:
            help_fixtures = _canonical_legacy_help(matrix)
    return evaluate_contract(help_fixtures, request, evidence, expected_cli_version=expected_cli_version)


@dataclass(frozen=True, repr=False)
class ProofScope:
    account: str
    head: str
    environment_fingerprint: str
    recorded_at: int


@dataclass(frozen=True, repr=False)
class BillingProof(ProofScope):
    final: bool
    category: str
    paid_credit_debit: int
    new_charges: int


@dataclass(frozen=True, repr=False)
class ServedProfileProof(ProofScope):
    attempt_id: str
    started_at: int | float
    receipts: tuple[ExecutionReceipt, ...]


@dataclass(frozen=True, repr=False)
class PrivateCollectionProof(ProofScope):
    archive_sha256: str
    retained_archive_sha256: str
    summary_verified: bool
    private_export_verified: bool


@dataclass(frozen=True, repr=False)
class OneSendRecoveryProof(ProofScope):
    duplicate_send: bool
    auto_retry: bool
    reconcile_verified: bool
    listing: ListingObservation


@dataclass(frozen=True, repr=False)
class UnattendedCancellationProof(ProofScope):
    unattended_stop_verified: bool
    remote_terminal_confirmed: bool
    attended_only: bool


@dataclass(frozen=True, repr=False)
class ProductionProofBundle:
    billing: BillingProof | None = None
    served_profile: ServedProfileProof | None = None
    private_collection: PrivateCollectionProof | None = None
    one_send_recovery: OneSendRecoveryProof | None = None
    unattended_cancellation: UnattendedCancellationProof | None = None
    pilot_report: object = None


@dataclass(frozen=True, repr=False)
class ProductionOptIn:
    enabled: bool
    approved_models: frozenset[str]
    cli_version: str
    help_fixtures: HelpFixtures
    candidates: Sequence[Candidate]
    checkout: CheckoutSpec | None
    environ: Mapping[str, str] | None
    evidence: TrustedEvidence | None
    states: AccountStateReader | None
    operator_pin: PinRequest | None = None
    capability_evidence: CapabilityEvidence | None = None
    proof_bundle: ProductionProofBundle | None = None
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS


def _is_explicit_pin(pin: object) -> bool:
    return (
        type(pin) is PinRequest
        and type(pin.model) is str
        and _validate_model(pin.model, frozenset({pin.model})) is None
        and all(value is None or _valid_param_value(value) for value in (pin.effort, pin.speed))
    )


@dataclass(frozen=True)
class ReadinessDecision:
    """Whether a lane may use the production transport. It never sends or registers anything."""

    allowed: bool
    first_missing_proof: str | None = None
    refusal_code: str | None = None
    resolved_pin: PinRequest | None = None
    contract_decision: ContractDecision | None = None
    consumer_decision: WorkerConsumerDecision | None = None
    launch_plan: LaunchPlan | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        contract, consumer = self.contract_decision, self.consumer_decision
        if (
            type(self.allowed) is not bool
            or (self.resolved_pin is not None and not _is_explicit_pin(self.resolved_pin))
            or type(contract) not in (ContractDecision, type(None))
            or type(consumer) not in (WorkerConsumerDecision, type(None))
        ):
            raise ValueError("a readiness decision holds a field outside its closed types")
        if self.allowed:
            if self.first_missing_proof is not None or self.refusal_code is not None or self.resolved_pin is None:
                raise ValueError("an allowed decision requires a resolved pin and no missing proof or refusal code")
            if contract is None or contract.status != "compatible":
                raise ValueError("an allowed decision requires a compatible contract decision")
            if consumer is None or not consumer.ready_for_launch_gate or type(self.launch_plan) is not LaunchPlan:
                raise ValueError("an allowed decision requires a ready consumer decision and a launch plan")
            return
        if type(self.first_missing_proof) is not str or self.first_missing_proof not in FIRST_MISSING_PROOF_ORDER:
            raise ValueError("a refused decision requires a first missing proof from the closed order")
        if type(self.refusal_code) is not str or self.refusal_code not in READINESS_REFUSAL_CODES:
            raise ValueError("a refused decision requires a refusal code from the closed vocabulary")
        if self.launch_plan is not None:
            raise ValueError("a refused decision cannot carry a launch plan")
