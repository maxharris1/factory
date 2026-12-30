from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from math import isfinite
from pathlib import Path
from time import time
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeGuard

from lib.qa_runners import (
    AgentInfo,
    AgentStatus,
    Lane,
    Launched,
    LaunchError,
    LaunchFailed,
    RunnerOutage,
    keeping_uncertain,
    uncertain_submission,
)
from lib.qa_runners.grok_cli_accounts import (
    EXCLUSION_CODES,
    REASONS,
    Candidate,
    NoSelection,
    ProfileKey,
    SelectedScope,
    TrustedEvidence,
    eligible_pins,
    measure_profile,
    select,
    trusted_identity,
    whoami_gate,
    worker_states,
)
from lib.qa_runners.grok_cli_contract import (
    PINNED_CLI_VERSION,
    SYNTHETIC_COMPATIBLE_CLI_VERSION,
    AbsenceDecision,
    CapabilityEvidence,
    CapabilityMatrix,
    CommandRequest,
    ContractDecision,
    HelpFixtures,
    ListingObservation,
    WorkerConsumerDecision,
    WorkerRuntimeProofs,
    capability_matrix,
    consume_contract_decision,
    contract_plan_gate,
    evaluate_contract,
    listing_proves_absence,
)
from lib.qa_runners.grok_cli_help import capability_matrix_from_help
from lib.qa_runners.grok_cli_lifecycle import (
    AttendedStopReceipt,
    BoundRun,
    GrokCliLifecycle,
    RequestedProfile,
    assess_capability,
)
from lib.qa_runners.grok_cli_plan import (
    PROVIDER,
    SUPPORTED_CLI_PARAMS,
    CheckoutSpec,
    ChildProfile,
    Gate,
    LaunchPlan,
    LaunchTarget,
    PinRequest,
    Refusal,
    checkout_spec_issue,
    child_env_issue,
    inspect_checkout,
)
from lib.qa_runners.grok_cli_observer import observe_bound_attempt
from lib.qa_runners.grok_cli_records import (
    AttemptBinding,
    RecordObservation,
    SyntheticRunBinding,
    TrustedProfile,
    observe_versioned_records,
    valid_attempt_binding,
)
from lib.qa_runners.grok_cli_send import GrokCliSender, SavedRun, SendOwner, SentRun
from lib.qa_runners.pool import AccountStateReader
from lib.qa_trial_profiles import OMITTED, PIN, BoundProfile, ExecutionReceipt, environment_fingerprint, qualify_attempt
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS
from lib.redact import redact

if TYPE_CHECKING:
    from lib.qa_runners.grok_monitor import MonitorPolicy
    from lib.qa_runners.grok_cli_qualification import ControlVerification, RevisionControl

__all__ = [
    "BillingProof",
    "FIRST_MISSING_PROOF_ORDER",
    "GrokCliTransport",
    "LaunchPreparation",
    "OneSendRecoveryProof",
    "PERSONAL_CLI_ENV",
    "PersonalCliSource",
    "PrivateCollectionProof",
    "ProductionOptIn",
    "ProductionProofBundle",
    "ProofBundleVerdict",
    "ProofScope",
    "READINESS_REFUSAL_CODES",
    "ReadinessDecision",
    "SavedAttempt",
    "ServedProfileProof",
    "SyntheticReads",
    "TRANSPORT_NAMES",
    "TRANSPORT_REFUSAL_CODES",
    "TRANSPORT_STATES",
    "TransportRefused",
    "TransportStatus",
    "UnattendedCancellationProof",
    "evaluate_production_readiness",
    "evaluate_versioned_contract",
    "for_host_factory",
    "load_personal_transport",
    "observe_bound_attempt",
    "observe_versioned_records",
    "plan_production_launch",
    "profile_status_reader",
    "publishable_label",
    "publishable_version",
    "resolve_pin",
    "verify_proof_bundle",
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

# grok_cli_qualification imports this module, so its codes are repeated here.
_CONTROL_ONLY_REFUSAL_CODES = frozenset({
    "invalid-control", "qualification-unauthorized", "qualification-revoked", "qualification-expired",
    "control-proof-refused", "qualification-scope-mismatch",
})
_TRANSPORT_ONLY_REFUSAL_CODES = frozenset({
    "config", "invalid-binding", "invalid-agent-id", "stop-unconfigured", "stale-binding", "swapped-profile", "lane-required",
    "ping-refused",
})
# What GrokCliSender raises, without its prefix, when a lane's receipt, listing or send is in doubt.
_RECOVERY_REFUSAL_CODES = frozenset({
    "agent-already-bound", "cli-failed", "crash", "duplicate-listed", "malformed-reply", "oversize",
    "receipt-binding-mismatch", "receipt-cleanup", "receipt-oversize", "receipt-unreadable", "receipt-write",
    "reconcile-ambiguous", "reconcile-list-cli-failed", "reconcile-list-crash", "reconcile-list-malformed",
    "reconcile-list-oversize", "reconcile-list-spawn", "reconcile-list-stdin-failed", "reconcile-list-timeout",
    "reconcile-list-truncated", "stdin-failed", "submission-unresolved", "timeout",
})
TRANSPORT_NAMES: frozenset[str] = frozenset({"cursor-api-v1", "grok-cli"})
TRANSPORT_STATES: frozenset[str] = frozenset({"metered-disabled", "rolled-back", "refused", "ready"})
TRANSPORT_REFUSAL_CODES: frozenset[str] = (
    READINESS_REFUSAL_CODES | _CONTROL_ONLY_REFUSAL_CODES | _TRANSPORT_ONLY_REFUSAL_CODES | _RECOVERY_REFUSAL_CODES
)

# Copies of the grok_cli_plan pin rules: lib/ may not add private cross-module imports.
_AUTO_SEGMENTS = frozenset({"auto", "default", "latest"})
_GROK_PIN_RE = re.compile(r"\Agrok-[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_PARAM_VALUE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_COMMIT_RE = re.compile(r"\A[0-9a-f]{40}\Z")
_BUNDLE_PROOFS = FIRST_MISSING_PROOF_ORDER[5:]
_BUNDLE_PROOF_SET = frozenset(_BUNDLE_PROOFS)
_FIRST_BUNDLE_PROOF = _BUNDLE_PROOFS[0]
_UNSELECTED_ACCOUNT = "unselected"
PERSONAL_CLI_ENV = "ORCH_QA_GROK_CLI"
_UNKNOWN_LABEL = "unknown"
_VERSION_PREFIX = "grok-cli-"
# A CLI may report any text after a release number, so only these suffixes are published.
_RELEASE_RE = re.compile(r"\A[0-9]{1,4}(?:\.[0-9]{1,4}){2}(?:-(?:alpha|beta|rc)(?:\.?[0-9]{1,3})?|-synthetic)?\Z")
_LABEL_RE = re.compile(r"\A[A-Za-z0-9._+-]{1,64}\Z")
_PRIVATE_LABEL_RE = re.compile(r"key|token|secret|passw|bearer|cred|xai-[a-z0-9_-]{20,}", re.IGNORECASE)


def publishable_label(value: object) -> str:
    """Return a machine label that is safe to publish, or ``unknown``."""
    if type(value) is not str or _LABEL_RE.fullmatch(value) is None or _PRIVATE_LABEL_RE.search(value):
        return _UNKNOWN_LABEL
    return value if redact(value) == value else _UNKNOWN_LABEL


def publishable_version(value: object) -> str:
    """Return a CLI release version that is safe to publish, or ``unknown``."""
    return value if type(value) is str and _RELEASE_RE.fullmatch(value) is not None else _UNKNOWN_LABEL


@dataclass(frozen=True)
class TransportStatus:
    """Which transport a runner uses and the first proof it lacks. Every field comes from a closed vocabulary."""

    transport: str
    version: str
    state: str
    first_missing_proof: str | None = None
    refusal_code: str | None = None

    def __post_init__(self) -> None:
        refusal = (self.first_missing_proof, self.refusal_code)
        if (
            any(type(value) is not str for value in (self.transport, self.version, self.state))
            or any(type(value) not in (str, type(None)) for value in refusal)
            or self.transport not in TRANSPORT_NAMES
            or self.state not in TRANSPORT_STATES
        ):
            raise ValueError("a transport status holds a field outside its closed vocabulary")
        if self.transport == "cursor-api-v1":
            valid = (
                self.version == self.transport and self.state in ("metered-disabled", "ready")
                and refusal == (None, None)
            )
        else:
            label = self.version.removeprefix(_VERSION_PREFIX)
            valid = self.version == f"{_VERSION_PREFIX}{publishable_version(label)}" and {
                "ready": refusal == (None, None),
                "rolled-back": refusal == ("trusted-opt-in", "opt-in-disabled"),
                "refused": (
                    self.first_missing_proof in FIRST_MISSING_PROOF_ORDER
                    and self.refusal_code in TRANSPORT_REFUSAL_CODES - {"opt-in-disabled"}
                ),
            }.get(self.state, False)
        if not valid:
            raise ValueError("a transport status holds a combination outside its closed vocabulary")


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
    attempt_id: str | None = field(default=None, kw_only=True)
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
    attempt_id: str | None = field(default=None, kw_only=True)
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
    """The operator's launch policy.

    A lane may use any bundle in ``proof_bundle`` and ``proof_bundles`` that proves its own plan. ``checkouts`` maps
    each repo to its head checkout, or to a head and base pair. When set, it replaces ``checkout`` and
    ``base_checkout``.
    """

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
    base_checkout: CheckoutSpec | None = None
    proof_bundles: Sequence[ProductionProofBundle] = ()
    checkouts: Mapping[str, CheckoutSpec | tuple[CheckoutSpec, CheckoutSpec | None]] = field(default_factory=dict)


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


@dataclass(frozen=True)
class ProofBundleVerdict:
    first_missing_proof: str | None
    refusal_code: str | None
    absence: AbsenceDecision | None

    def __post_init__(self) -> None:
        if self.first_missing_proof is None and self.refusal_code is None:
            if type(self.absence) is not AbsenceDecision or self.absence.proves_absence is not True:
                raise ValueError("a passed proof bundle verdict requires an absence decision that proves absence")
            return
        if type(self.first_missing_proof) is not str or self.first_missing_proof not in _BUNDLE_PROOF_SET:
            raise ValueError("a refused proof bundle verdict requires a bundle proof from the closed order")
        if type(self.refusal_code) is not str or self.refusal_code not in READINESS_REFUSAL_CODES:
            raise ValueError("a refused proof bundle verdict requires a refusal code from the closed vocabulary")
        if self.absence is not None:
            raise ValueError("a refused proof bundle verdict cannot carry an absence decision")


def _is_finite_number(value: object) -> TypeGuard[int | float]:
    if type(value) not in (int, float):
        return False
    try:
        assert isinstance(value, (int, float))
        return isfinite(value)
    except OverflowError:
        return False


def _matches_scope(proof: ProofScope, launch_plan: LaunchPlan) -> bool:
    for attr in ("account", "head", "environment_fingerprint"):
        proof_val, plan_val = getattr(proof, attr), getattr(launch_plan, attr)
        if type(proof_val) is not str or type(plan_val) is not str or not plan_val.strip() or proof_val != plan_val:
            return False
    return True


def _is_fresh(recorded_at: object, now: int | float, max_age_seconds: int | float) -> bool:
    if type(recorded_at) is not int:
        return False
    try:
        age = now - recorded_at
    except OverflowError:
        return False
    return 0 <= age <= max_age_seconds


def _matches_execution(proof: BillingProof | PrivateCollectionProof, served: ServedProfileProof | None) -> bool:
    """The bill and archive must belong to the same executed control as the model receipt."""
    if type(proof.attempt_id) is not str or not proof.attempt_id.strip():
        return False
    # Report missing or malformed served proof in its own position in the checklist.
    if type(served) is not ServedProfileProof:
        return True
    return (
        type(served.attempt_id) is str and proof.attempt_id == served.attempt_id
        and _is_finite_number(served.started_at) and proof.recorded_at >= served.started_at
    )


def _check_billing(proof: BillingProof, *_: object) -> str | None:
    ok = (
        proof.final is True and type(proof.category) is str and proof.category == "included"
        and type(proof.paid_credit_debit) is int and proof.paid_credit_debit == 0
        and type(proof.new_charges) is int and proof.new_charges == 0
    )
    return None if ok else "billing-not-settled-zero"


def _check_served_profile(
    proof: ServedProfileProof, launch_plan: LaunchPlan, _contract: object, now: int | float, max_age: int | float
) -> str | None:
    lane = launch_plan.lane
    if type(lane) is not Lane or type(lane.model) is not str:
        return "profile-not-qualified"
    if _validate_model(lane.model, frozenset({lane.model})) is not None:
        return "profile-not-qualified"
    params_map = _lane_params(lane.model_params)
    if isinstance(params_map, Refusal):
        return "profile-not-qualified"
    sorted_params = tuple(sorted(params_map.items()))
    effort = ",".join(f"{key}={value}" for key, value in sorted_params) if sorted_params else None
    effort_kind = PIN if sorted_params else OMITTED
    bound = BoundProfile(
        provider="cursor-cloud",
        model=lane.model,
        model_kind=PIN,
        effort=effort,
        effort_kind=effort_kind,
        environment_fingerprint=launch_plan.environment_fingerprint,
        params=sorted_params,
    )
    verdict = qualify_attempt(
        bound, proof.attempt_id, proof.started_at, True, proof.receipts, now=now, max_age_seconds=max_age
    )
    ok = (
        verdict.platform_attributed is True and verdict.model_attributed is True and verdict.refusals == ()
        and (effort_kind != PIN or verdict.profile_attributed is True)
    )
    return None if ok else "profile-not-qualified"


def _check_private_collection(proof: PrivateCollectionProof, *_: object) -> str | None:
    ok = (
        type(proof.archive_sha256) is str and type(proof.retained_archive_sha256) is str
        and _SHA256_RE.fullmatch(proof.archive_sha256) is not None
        and proof.archive_sha256 == proof.retained_archive_sha256
        and proof.summary_verified is True and proof.private_export_verified is True
    )
    return None if ok else "collection-unverified"


def _check_one_send_recovery(
    proof: OneSendRecoveryProof, _plan: LaunchPlan, contract: object, *_: object
) -> str | AbsenceDecision:
    if not (proof.duplicate_send is False and proof.auto_retry is False and proof.reconcile_verified is True):
        return "recovery-unverified"
    absence = listing_proves_absence(contract, proof.listing)
    return absence if absence.proves_absence else "absence-unproved"


def _check_unattended_cancellation(proof: UnattendedCancellationProof, *_: object) -> str | None:
    ok = (
        proof.unattended_stop_verified is True
        and proof.remote_terminal_confirmed is True
        and proof.attended_only is False
    )
    return None if ok else "cancellation-unverified"


_ProofDomainCheck = Callable[..., str | AbsenceDecision | None]
_BUNDLE_PROOF_CHECKS: tuple[tuple[str, str, type[ProofScope], _ProofDomainCheck], ...] = (
    ("settled-zero-paid-billing", "billing", BillingProof, _check_billing),
    ("served-grok-profile", "served_profile", ServedProfileProof, _check_served_profile),
    ("private-collection", "private_collection", PrivateCollectionProof, _check_private_collection),
    ("one-send-recovery", "one_send_recovery", OneSendRecoveryProof, _check_one_send_recovery),
    ("unattended-cancellation", "unattended_cancellation", UnattendedCancellationProof, _check_unattended_cancellation),
)
assert tuple(name for name, _, _, _ in _BUNDLE_PROOF_CHECKS) == _BUNDLE_PROOFS


def _bundle_issue(bundle: object) -> str | None:
    if type(bundle) is not ProductionProofBundle:
        return "pilot-pass-only" if isinstance(bundle, Mapping) and "pilot" in bundle else "missing-proof"
    if all(getattr(bundle, slot) is None for _, slot, _, _ in _BUNDLE_PROOF_CHECKS):
        return "pilot-pass-only" if bundle.pilot_report is not None else "missing-proof"
    return None


def verify_proof_bundle(
    bundle: object,
    launch_plan: object,
    contract_decision: object,
    *,
    now: object,
    max_age_seconds: object,
) -> ProofBundleVerdict:
    """Verify the five bound production proofs against launch_plan in FIRST_MISSING_PROOF_ORDER."""
    result = _verify_proofs(bundle, launch_plan, contract_decision, now, max_age_seconds, _BUNDLE_PROOF_CHECKS)
    assert result is not None
    return result


def monitor_evidence_issue(
    bundle: object, plan: LaunchPlan, now: int | float, max_age: float
) -> ProofBundleVerdict | None:
    """Billing, served profile and private evidence only. Never authorizes a conventional transport."""
    return _verify_proofs(bundle, plan, None, now, max_age, _BUNDLE_PROOF_CHECKS[:3])


def _verify_proofs(
    bundle: object, launch_plan: object, contract_decision: object, now: object, max_age_seconds: object,
    checks: tuple[tuple[str, str, type[ProofScope], _ProofDomainCheck], ...],
) -> ProofBundleVerdict | None:
    if not _is_finite_number(now) or not _is_finite_number(max_age_seconds) or max_age_seconds < 0:
        return ProofBundleVerdict(_FIRST_BUNDLE_PROOF, "invalid-clock", None)
    if type(launch_plan) is not LaunchPlan:
        return ProofBundleVerdict(_FIRST_BUNDLE_PROOF, "scope-mismatch", None)
    code = _bundle_issue(bundle)
    if code is not None:
        return ProofBundleVerdict(_FIRST_BUNDLE_PROOF, code, None)

    assert isinstance(bundle, ProductionProofBundle)
    absence: AbsenceDecision | None = None
    for proof_name, slot, proof_cls, domain_check in checks:
        proof = getattr(bundle, slot)
        if type(proof) is not proof_cls:
            return ProofBundleVerdict(proof_name, "missing-proof", None)
        if not _matches_scope(proof, launch_plan):
            return ProofBundleVerdict(proof_name, "scope-mismatch", None)
        if not _is_fresh(proof.recorded_at, now, max_age_seconds):
            return ProofBundleVerdict(proof_name, "stale-proof", None)
        if isinstance(proof, (BillingProof, PrivateCollectionProof)) and not _matches_execution(
            proof, bundle.served_profile
        ):
            return ProofBundleVerdict(proof_name, "scope-mismatch", None)
        outcome = domain_check(proof, launch_plan, contract_decision, now, max_age_seconds)
        if isinstance(outcome, str):
            return ProofBundleVerdict(proof_name, outcome, None)
        if isinstance(outcome, AbsenceDecision):
            absence = outcome
    if contract_decision is None and checks is not _BUNDLE_PROOF_CHECKS:
        return None
    return ProofBundleVerdict(None, None, absence)


def _opt_in_bundles(opt_in: ProductionOptIn) -> tuple[object, ...]:
    single = () if opt_in.proof_bundle is None else (opt_in.proof_bundle,)
    return (*single, *opt_in.proof_bundles)


def _verdict_rank(verdict: ProofBundleVerdict) -> tuple[int, int]:
    step, code = verdict.first_missing_proof, verdict.refusal_code
    if step is None:
        return len(_BUNDLE_PROOFS), 0
    checks = {"invalid-clock": 0, "pilot-pass-only": 0, "missing-proof": 0, "scope-mismatch": 1, "stale-proof": 2}
    return _BUNDLE_PROOFS.index(step), checks.get(code or "", 3)


def _best_bundle_verdict(
    opt_in: ProductionOptIn, launch_plan: LaunchPlan, contract: ContractDecision, now: object
) -> ProofBundleVerdict:
    """Verify each bundle on its own, never combining them, and return a passing verdict or the latest refusal."""
    return max(
        (
            verify_proof_bundle(bundle, launch_plan, contract, now=now, max_age_seconds=opt_in.max_age_seconds)
            for bundle in _opt_in_bundles(opt_in) or (None,)
        ),
        key=_verdict_rank,
    )


def _refuse(
    step: str, code: str, pin: PinRequest | None = None, contract: ContractDecision | None = None,
    consumer: WorkerConsumerDecision | None = None,
) -> ReadinessDecision:
    return ReadinessDecision(
        False, first_missing_proof=step, refusal_code=code, resolved_pin=pin, contract_decision=contract,
        consumer_decision=consumer,
    )


def _opt_in_issue(opt_in: object, now: object) -> str | None:
    if type(opt_in) is not ProductionOptIn:
        return "pilot-pass-only" if isinstance(opt_in, Mapping) and "pilot" in opt_in else "invalid-opt-in"
    if (
        type(opt_in.candidates) not in (tuple, list)
        or not (opt_in.environ is None or isinstance(opt_in.environ, Mapping))
        or type(opt_in.cli_version) is not str
        or type(opt_in.proof_bundles) not in (tuple, list)
        or not isinstance(opt_in.checkouts, Mapping)
        or not all(type(repo) is str and repo.strip() for repo in opt_in.checkouts)
    ):
        return "invalid-opt-in"
    for value in (now, opt_in.max_age_seconds):
        if not _is_finite_number(value) or value < 0:  # type: ignore[operator]
            return "invalid-clock"
    return None if opt_in.enabled is True else "opt-in-disabled"


@dataclass(frozen=True)
class LaunchPreparation:
    """A planned launch for the measured checkout head; it carries no proof that this head ever ran."""

    resolved_pin: PinRequest
    contract_decision: ContractDecision
    launch_plan: LaunchPlan = field(repr=False)
    scope: SelectedScope = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not _is_explicit_pin(self.resolved_pin)
            or type(self.contract_decision) is not ContractDecision
            or self.contract_decision.status != "compatible"
            or type(self.launch_plan) is not LaunchPlan
        ):
            raise ValueError("a launch preparation requires an explicit pin, a compatible contract and a launch plan")


def _pin_contract(opt_in: ProductionOptIn, pin: PinRequest) -> ContractDecision:
    return evaluate_versioned_contract(
        opt_in.help_fixtures,
        CommandRequest(pin, opt_in.approved_models),
        opt_in.capability_evidence,
        expected_cli_version=opt_in.cli_version,
    )


def _contract_params(contract: ContractDecision) -> frozenset[str]:
    assert contract.matrix is not None
    return frozenset(flag.removeprefix("--") for flag in contract.matrix.send_value_flags) & SUPPORTED_CLI_PARAMS


def _matching_base(checkout: CheckoutSpec, base: CheckoutSpec | None) -> bool:
    return (
        type(base) is CheckoutSpec and base.head == checkout.trusted_base
        and base.trusted_base == checkout.trusted_base and base.environment_name == checkout.environment_name
    )


_CheckoutPair = tuple[CheckoutSpec | None, CheckoutSpec | None]


def _checkout_pair(opt_in: ProductionOptIn, repo: str) -> _CheckoutPair:
    if not opt_in.checkouts:
        return opt_in.checkout, opt_in.base_checkout
    entry = opt_in.checkouts.get(repo)
    if type(entry) is tuple and len(entry) == 2:
        return entry
    return entry, None  # type: ignore[return-value]


def _checkout_pairs(opt_in: ProductionOptIn) -> tuple[_CheckoutPair, ...]:
    if not opt_in.checkouts:
        return ((opt_in.checkout, opt_in.base_checkout),)
    return tuple(_checkout_pair(opt_in, repo) for repo in opt_in.checkouts)


def _static_checkouts(pairs: Sequence[_CheckoutPair]) -> tuple[CheckoutSpec, ...]:
    """All structurally usable lane checkouts. No git reads or launch authorization."""
    choices = []
    for head, base in pairs:
        if not isinstance(head, CheckoutSpec):
            continue
        if checkout_spec_issue(head) is None and (base is None or head.head != head.trusted_base):
            choices.append(head)
        if type(head) is CheckoutSpec and base is not None and _matching_base(head, base) and checkout_spec_issue(base) is None:
            choices.append(base)
    return tuple(choices)


@dataclass(frozen=True)
class _PlannedCandidates:
    preparations: tuple[LaunchPreparation, ...]
    owner: str | None = field(repr=False)
    excluded: tuple[tuple[str, int], ...]


def plan_production_launch(
    lane: object, opt_in: object, *, now: object, saved_account: Callable[[str], str | None] | None = None
) -> LaunchPreparation | ReadinessDecision:
    """Run the readiness steps before the proof bundle for the first ranked account, refusing at the first missing one.

    It never reads a proof bundle; its only side effects are read-only git calls on the lane's checkout.
    ``saved_account`` names the account on the lane's send receipt. While eligible, that account ranks first
    and its plan survives a closed ``spend_start_before``, so use it only with a sender that rechecks the
    cutoff before each new send.
    """
    planned = _plan_candidates(lane, opt_in, now=now, saved_account=saved_account)
    return planned if isinstance(planned, ReadinessDecision) else planned.preparations[0]


def monitor_candidates(
    lane: Lane, opt: ProductionOptIn, now: float, read: Callable[[ProfileKey], tuple[int, bytes]]
) -> tuple[tuple[LaunchPlan, SelectedScope], ...]:
    """Select only included, freshly authenticated profiles on the pinned message-only CLI."""
    if _opt_in_issue(opt, now) or opt.cli_version != "2.0.25" or opt.max_age_seconds > DEFAULT_MAX_AGE_SECONDS:
        raise LaunchFailed("grok-monitor-opt-in")
    pin = resolve_pin(lane, approved_models=opt.approved_models, operator_pin=opt.operator_pin)
    if pin != PinRequest("grok-4.7"):
        raise LaunchFailed("grok-monitor-pin")
    target = LaunchTarget(
        lane_id=lane.lane_id, brief=lane.brief, repo=lane.repo, base_ref=lane.base_ref,
        account=_UNSELECTED_ACCOUNT, environment_name=lane.environment_name,
        approved=opt.approved_models, cli_params=frozenset(),
    )
    checkout, base = _checkout_pair(opt, lane.repo)
    if base is not None and type(checkout) is CheckoutSpec and lane.commits == (checkout.trusted_base,):
        if not _matching_base(checkout, base):
            raise LaunchFailed("grok-monitor-base")
        checkout = base
    selection = select(
        opt.candidates, pin, target, now, checkout, opt.environ,
        evidence=opt.evidence, states=opt.states, max_age_seconds=opt.max_age_seconds,
        post_gates=(whoami_gate(read),),
    )
    if isinstance(selection, NoSelection):
        raise LaunchFailed("grok-monitor-ineligible")
    return tuple(
        (plan, scope) for plan, scope in zip(selection.order, selection.scopes, strict=True)
        if lane.commits == tuple(dict.fromkeys((plan.head, plan.trusted_base)))
    )


def _plan_candidates(
    lane: object, opt_in: object, *, now: object, saved_account: Callable[[str], str | None] | None,
    allow_exhausted_saved: bool = False, extra_gates: Sequence[Gate] = (),
) -> _PlannedCandidates | ReadinessDecision:
    code = _opt_in_issue(opt_in, now)
    if code is not None:
        return _refuse("trusted-opt-in", code)
    assert isinstance(opt_in, ProductionOptIn) and isinstance(now, (int, float))

    pin = resolve_pin(lane, approved_models=opt_in.approved_models, operator_pin=opt_in.operator_pin)
    if isinstance(pin, Refusal):
        return _refuse("explicit-grok-pin", pin.code)
    assert isinstance(lane, Lane)

    contract = _pin_contract(opt_in, pin)
    if contract.status != "compatible" or contract.matrix is None:
        return _refuse("cli-contract", f"contract-{contract.status}", pin, contract)

    if not all(
        type(value) is str and value.strip()
        for value in (lane.lane_id, lane.brief, lane.repo, lane.base_ref, lane.environment_name)
    ):
        return _refuse("revision-and-environment", "invalid-target", pin, contract)
    target = LaunchTarget(
        lane_id=lane.lane_id,
        brief=lane.brief,
        repo=lane.repo,
        base_ref=lane.base_ref,
        account=_UNSELECTED_ACCOUNT,
        environment_name=lane.environment_name,
        approved=opt_in.approved_models,
        cli_params=_contract_params(contract),
        smaller_brief=lane.smaller_brief,
    )
    fingerprint = environment_fingerprint(PROVIDER, lane.environment_name)
    checkout, base = _checkout_pair(opt_in, lane.repo)
    if base is not None and type(checkout) is CheckoutSpec and lane.commits == (checkout.trusted_base,):
        if not _matching_base(checkout, base):
            return _refuse("revision-and-environment", "lane-commits-mismatch", pin, contract)
        checkout = base
    measured = inspect_checkout(checkout, target, fingerprint)
    if isinstance(measured, Refusal):
        return _refuse("revision-and-environment", measured.code, pin, contract)
    if lane.commits != tuple(dict.fromkeys((measured.head, measured.trusted_base))):
        return _refuse("revision-and-environment", "lane-commits-mismatch", pin, contract)

    owner = None if saved_account is None else saved_account(lane.lane_id)
    selection = select(
        opt_in.candidates, pin, target, now, checkout, opt_in.environ,
        evidence=opt_in.evidence,
        states=opt_in.states,
        max_age_seconds=opt_in.max_age_seconds,
        post_gates=(contract_plan_gate(contract, verified_pin=pin), *extra_gates),
        saved_account=owner,
        allow_exhausted_saved=allow_exhausted_saved,
    )
    if isinstance(selection, NoSelection):
        code = selection.excluded[0][0] if len(selection.excluded) == 1 else selection.reason
        return _refuse("included-only-protection", code, pin, contract)
    preparations = (
        LaunchPreparation(pin, contract, selection.plan, selection.scope),
        *(
            LaunchPreparation(pin, contract, launch_plan, scope)
            for launch_plan, scope in zip(selection.order[1:], selection.scopes[1:], strict=True)
        ),
    )
    if any(
        (prepared.launch_plan.head, prepared.launch_plan.trusted_base, prepared.launch_plan.environment_fingerprint)
        != (measured.head, measured.trusted_base, fingerprint)
        for prepared in preparations
    ):
        return _refuse("included-only-protection", "plan-drift", pin, contract)
    return _PlannedCandidates(preparations, owner, selection.excluded)


def _lane_preparations(
    lane: object, opt_in: object, *, now: object, saved_account: Callable[[str], str | None] | None
) -> tuple[LaunchPreparation, ...] | ReadinessDecision:
    """Plan every account that may serve the lane in rank order, or only the one on its send receipt."""
    planned = _plan_candidates(lane, opt_in, now=now, saved_account=saved_account)
    if isinstance(planned, ReadinessDecision):
        return planned
    first = planned.preparations[0]
    if planned.owner is None:
        return planned.preparations
    if first.launch_plan.account == planned.owner:
        return (first,)
    code = planned.excluded[0][0] if len(planned.excluded) == 1 else "no-eligible-candidate"
    return _refuse("included-only-protection", code, first.resolved_pin, first.contract_decision)


def _proof_step(refusal: ReadinessDecision | ControlVerification) -> int:
    assert refusal.first_missing_proof is not None
    return FIRST_MISSING_PROOF_ORDER.index(refusal.first_missing_proof)


def evaluate_production_readiness(
    lane: object, opt_in: object, *, now: object, saved_account: Callable[[str], str | None] | None = None
) -> ReadinessDecision:
    """Decide whether ``lane`` may use the personal Grok CLI transport, refusing at the first missing proof.

    The first ranked account that passes serves the lane. If none does, the refusal names the latest proof that any
    of them reached, from the higher ranked account on a tie.
    It never sends, registers or launches anything; its only side effects are read-only git calls on the checkout.
    ``saved_account`` works as in ``plan_production_launch``, but no other account can replace the one it names.
    """
    preparations = _lane_preparations(lane, opt_in, now=now, saved_account=saved_account)
    if isinstance(preparations, ReadinessDecision):
        return preparations
    assert isinstance(opt_in, ProductionOptIn)
    refusals = []
    for prepared in preparations:
        decision = _evaluate_prepared_readiness(prepared, opt_in, now=now)
        if decision.allowed:
            return decision
        refusals.append(decision)
    return max(refusals, key=_proof_step)


def _evaluate_prepared_readiness(
    prepared: LaunchPreparation, opt_in: ProductionOptIn, *, now: object, stop_ready: bool = True
) -> ReadinessDecision:
    pin, contract, launch_plan = prepared.resolved_pin, prepared.contract_decision, prepared.launch_plan

    verdict = _best_bundle_verdict(opt_in, launch_plan, contract, now)
    if verdict.first_missing_proof is not None and verdict.refusal_code is not None:
        return _refuse(verdict.first_missing_proof, verdict.refusal_code, pin, contract)

    # verify_proof_bundle accepted this plan's UnattendedCancellationProof. Only a caller that also probed the
    # installed CLI can pass stop_ready=False.
    consumer = consume_contract_decision(
        contract,
        plan_result=launch_plan,
        runtime_proofs=WorkerRuntimeProofs(no_duplicate=verdict.absence, stop_ready=stop_ready),
        expected_pin=pin,
    )
    if not consumer.ready_for_launch_gate:
        return _refuse("unattended-cancellation", "consumer-gate-refused", pin, contract, consumer)
    return ReadinessDecision(
        True, resolved_pin=pin, contract_decision=contract, consumer_decision=consumer, launch_plan=launch_plan
    )


@dataclass(frozen=True, repr=False)
class SyntheticReads:
    """Trusted synthetic get/list replies with the contract and listing that authorize decoding them."""

    get_raw: str
    list_pages: str | tuple[tuple[str | None, str], ...]
    contract: ContractDecision
    listing: ListingObservation


@dataclass(frozen=True, repr=False)
class SavedAttempt:
    """What the worker recorded at launch, independently of anything the CLI later reports."""

    binding: AttemptBinding | SyntheticRunBinding
    profile: TrustedProfile
    profile_key: ProfileKey
    plan: LaunchPlan
    cli_version: str = PINNED_CLI_VERSION


def _plan_profile_key(launch_plan: LaunchPlan) -> ProfileKey | None:
    if type(launch_plan.env) is not tuple:
        return None
    env: dict[str, str] = {}
    for entry in launch_plan.env:
        if type(entry) is not tuple or len(entry) != 2 or not all(type(item) is str for item in entry):
            return None
        name, value = entry
        if name in env:
            return None
        env[name] = value
    if "HOME" not in env or "GROK_HOME" not in env:
        return None
    key = measure_profile(ChildProfile(env["HOME"], env["GROK_HOME"]))
    return key if type(key) is ProfileKey else None


def _attempt_issue(saved: object, agent_id: str) -> str | None:
    if type(saved) is not SavedAttempt:
        return "absent-binding"
    try:
        version = saved.cli_version
        if type(version) is not str or version not in (PINNED_CLI_VERSION, SYNTHETIC_COMPATIBLE_CLI_VERSION):
            return "unsupported-cli-version"
        binding, profile, launch_plan = saved.binding, saved.profile, saved.plan
        if not (
            type(profile) is TrustedProfile
            and type(saved.profile_key) is ProfileKey
            and type(launch_plan) is LaunchPlan
            and type(launch_plan.lane) is Lane
        ):
            return "absent-binding"
        lane = launch_plan.lane
        pin = resolve_pin(lane, approved_models=frozenset({lane.model}))
        common = (
            type(pin) is PinRequest
            and TrustedProfile(
                profile.account, profile.environment_name, profile.requested_model, profile.requested_effort
            ) == profile
            and (pin.model, pin.effort) == (profile.requested_model, profile.requested_effort)
            and launch_plan.account == profile.account
            and lane.environment_name == profile.environment_name
            and launch_plan.environment_fingerprint == environment_fingerprint(PROVIDER, profile.environment_name)
            and _plan_profile_key(launch_plan) == saved.profile_key
        )
        if version == PINNED_CLI_VERSION:
            matches = (
                common
                and valid_attempt_binding(binding)
                and type(binding.profile) is TrustedProfile
                and binding.attempt_id == agent_id
                and binding.profile == profile
            )
        else:
            matches = (
                common
                and type(binding) is SyntheticRunBinding
                and SyntheticRunBinding(
                    binding.id, binding.account, binding.lane_id, binding.head, binding.repo, binding.environment
                ) == binding
                and binding.id == agent_id
                and binding.account == launch_plan.account
                and binding.lane_id == lane.lane_id
                and binding.head == launch_plan.head
                and lane.commits == tuple(dict.fromkeys((launch_plan.head, launch_plan.trusted_base)))
                and binding.repo == lane.repo
                and binding.environment == lane.environment_name
            )
    except (AttributeError, TypeError, ValueError):
        return "absent-binding"
    return None if matches else "absent-binding"


def _attempt_matches_run(lifecycle: GrokCliLifecycle, saved: SavedAttempt, agent_id: str) -> bool:
    try:
        return lifecycle.bound_snapshot(_attempt_bound_run(saved, agent_id)) is not None
    except ValueError:
        return False


def _attempt_is_of(saved: SavedAttempt, sent: SentRun, owner: SendOwner) -> bool:
    try:
        return saved.profile_key == owner.profile and _attempt_bound_run(saved, sent.bound.agent_id) == sent.bound
    except ValueError:
        return False


def _attempt_bound_run(saved: SavedAttempt, agent_id: str) -> BoundRun:
    binding, profile = saved.binding, saved.profile
    return BoundRun(
        agent_id, binding.bc_id if isinstance(binding, AttemptBinding) else binding.id, profile.account,
        RequestedProfile(profile.requested_model, profile.requested_effort),
    )


class TransportRefused(LaunchFailed):
    """A refusal that names its step in ``FIRST_MISSING_PROOF_ORDER``."""

    def __init__(self, step: str | None, code: str | None, detail: str = "") -> None:
        assert step is not None and code is not None
        super().__init__(f"grok-transport-{code}{detail}")
        self.step, self.code = step, code


_SEND_REFUSALS: Mapping[str, tuple[str, str]] = {
    "contract-unverified": ("cli-contract", "contract-unverified"),
    "spawn": ("cli-contract", "contract-unverified"),
    "private-delivery-unavailable": ("cli-contract", "contract-incompatible"),
    "send-flags-unavailable": ("cli-contract", "contract-incompatible"),
    "stale": ("included-only-protection", "stale-binding"),
    "spend-unprotected": ("included-only-protection", "spend-unprotected"),
    "absence-unproved": ("one-send-recovery", "absence-unproved"),
    "work-root": ("one-send-recovery", "recovery-unverified"),
    **{code: ("one-send-recovery", code) for code in _RECOVERY_REFUSAL_CODES},
}


def _refusal_of(exc: LaunchFailed | RunnerOutage) -> tuple[str, str]:
    if isinstance(exc, TransportRefused):
        return exc.step, exc.code
    token = str(exc)
    code = token.removeprefix("grok-send-")
    if code.startswith("probe-"):
        return "cli-contract", "contract-unverified"
    if code not in _SEND_REFUSALS and (isinstance(exc, RunnerOutage) or token.startswith("grok-cli state: ")):
        return "one-send-recovery", "recovery-unverified"
    return _SEND_REFUSALS.get(code, ("revision-and-environment", "invalid-target"))


def _cli_version(opt_in: object) -> str:
    label = opt_in.cli_version if type(opt_in) is ProductionOptIn else None
    return f"{_VERSION_PREFIX}{publishable_version(label)}"


def _ping_pin(opt_in: ProductionOptIn) -> PinRequest:
    approved = opt_in.approved_models
    if opt_in.operator_pin is not None:
        pin = resolve_pin(
            Lane(lane_id="ping", brief="", repo="", base_ref="", environment_name="", model=None),
            approved_models=approved, operator_pin=opt_in.operator_pin,
        )
        if isinstance(pin, Refusal):
            raise TransportRefused("explicit-grok-pin", pin.code)
        return pin
    if type(approved) is frozenset and all(type(model) is str for model in approved):
        for model in sorted(approved):
            if _validate_model(model, approved) is None:
                return PinRequest(model)
    raise TransportRefused("explicit-grok-pin", "missing-pin")


def _check_ping_contract(opt_in: ProductionOptIn) -> ContractDecision:
    contract = _pin_contract(opt_in, _ping_pin(opt_in))
    if contract.status != "compatible":
        raise TransportRefused("cli-contract", f"contract-{contract.status}")
    return contract


def _static_pins(opt_in: ProductionOptIn) -> tuple[PinRequest, ...]:
    """Return each approved model on its own and with every setting that a served receipt names."""
    efforts: set[str] = set()
    for bundle in _opt_in_bundles(opt_in):
        served = getattr(bundle, "served_profile", None)
        if type(served) is ServedProfileProof and type(served.receipts) in (tuple, list):
            efforts.update(
                effort for receipt in served.receipts if type(effort := getattr(receipt, "effort", None)) is str
            )
    settings: list[dict[str, str]] = [{}]
    for effort in sorted(efforts):
        params = _lane_params(tuple(tuple(part.split("=", 1)) for part in effort.split(",")))
        if not isinstance(params, Refusal):
            settings.append(params)
    return tuple(
        PinRequest(model, params.get("effort"), params.get("speed"))
        for model in sorted(opt_in.approved_models) if _validate_model(model, opt_in.approved_models) is None
        for params in settings
    )


def _static_candidates(
    opt_in: ProductionOptIn, contract: ContractDecision, now: int | float
) -> list[tuple[Candidate, tuple[PinRequest, ...]]]:
    """Return each usable candidate with the pins its own proof includes, refusing as ``select`` would without one."""
    pins, cli_params = _static_pins(opt_in), _contract_params(contract)
    usable: list[tuple[Candidate, tuple[PinRequest, ...]]] = []
    codes = set()
    for candidate in opt_in.candidates:
        eligible = eligible_pins(candidate, pins, now, cli_params)
        if not isinstance(eligible, Refusal):
            eligible = child_env_issue(candidate.profile, opt_in.environ) or eligible
        if isinstance(eligible, Refusal):
            codes.add(eligible.code)
        else:
            usable.append((candidate, eligible))
    if not usable:
        raise TransportRefused("included-only-protection", codes.pop() if len(codes) == 1 else "no-eligible-candidate")
    return usable


def _static_bundle_verdict(
    opt_in: ProductionOptIn, usable: Sequence[tuple[Candidate, tuple[PinRequest, ...]]], contract: ContractDecision,
    now: int | float,
) -> ProofBundleVerdict:
    """Return the verdict of the lane that gets furthest through the bundle, of all the lanes the opt-in can serve."""
    verdicts = [
        _best_bundle_verdict(
            opt_in,
            LaunchPlan(
                lane=Lane(
                    lane_id="", brief="", repo="", base_ref="", environment_name=checkout.environment_name,
                    model=pin.model,
                    model_params=tuple(
                        (name, value) for name, value in (("effort", pin.effort), ("speed", pin.speed)) if value is not None
                    ),
                ),
                account=candidate.account, observed_at=0,
                environment_fingerprint=environment_fingerprint(PROVIDER, checkout.environment_name),
                cwd="", branch="", head=checkout.head, trusted_base=checkout.trusted_base, env=(),
            ),
            contract, now,
        )
        for checkout in _static_checkouts(_checkout_pairs(opt_in)) for candidate, pins in usable for pin in pins
    ]
    return max(verdicts, key=_verdict_rank)


def _control_covers_a_lane(
    opt_in: ProductionOptIn, candidates: Sequence[Candidate], plan: LaunchPlan, contract: ContractDecision,
    now: int | float,
) -> bool:
    """Report whether a candidate can serve another revision with the control's account, environment and full pin."""
    pin = resolve_pin(plan.lane, approved_models=opt_in.approved_models)
    lane = plan.lane
    return (
        type(pin) is PinRequest
        and all(type(sha) is str and _COMMIT_RE.fullmatch(sha) for sha in (plan.head, plan.trusted_base))
        and all(type(name) is str and name.strip() for name in (lane.lane_id, lane.brief, lane.repo, lane.base_ref))
        and any(
            plan.head != spec.head
            and plan.environment_fingerprint == environment_fingerprint(PROVIDER, spec.environment_name)
            for spec in _static_checkouts((_checkout_pair(opt_in, lane.repo),))
        )
        and any(
            not isinstance(eligible_pins(candidate, (pin,), now, _contract_params(contract)), Refusal)
            and candidate.account == plan.account
            for candidate in candidates
        )
    )


def _check_static_proofs(opt_in: object, now: int | float, control: RevisionControl | None) -> None:
    """Refuse at the first proof that no lane could pass, reading nothing outside the opt-in and the control record."""
    from lib.qa_runners.grok_cli_qualification import check_control_record

    code = _opt_in_issue(opt_in, now)
    if code is not None:
        raise TransportRefused("trusted-opt-in", code)
    assert isinstance(opt_in, ProductionOptIn)
    # A lane that names its own model never uses the operator pin, so a bad one does not stop every lane.
    contract = _check_ping_contract(replace(opt_in, operator_pin=None))
    pairs = _checkout_pairs(opt_in)
    if not _static_checkouts(pairs):
        issue = next((issue for pair in pairs for spec in pair if (issue := checkout_spec_issue(spec))), None)
        raise TransportRefused("revision-and-environment", issue.code if issue else "lane-commits-mismatch")
    bound = all(callable(getattr(opt_in.evidence, name, None)) for name in ("login_for", "bindings_for"))
    for absent, code in (
        (not opt_in.candidates, "no-candidates"), (not bound, "unbound"),
        (not callable(opt_in.states), "missing-state"),
    ):
        if absent:
            raise TransportRefused("included-only-protection", code)
    usable = _static_candidates(opt_in, contract, now)
    if control is None or _opt_in_bundles(opt_in):
        verdict = _static_bundle_verdict(opt_in, usable, contract, now)
        if verdict.first_missing_proof is None:
            return
        if control is None:
            raise TransportRefused(verdict.first_missing_proof, verdict.refusal_code)
    assert control is not None
    # A control also holds the subscription to the opt-in's own age limit, before the control's proofs count.
    fresh = [
        candidate for candidate, _ in usable if _is_fresh(candidate.proof["observed_at"], now, opt_in.max_age_seconds)
    ]
    if not fresh:
        raise TransportRefused("included-only-protection", "qualification-expired")
    refused = check_control_record(
        control.record, contract, approval_policy_id=control.approval_policy_id, now=now,
        max_age_seconds=opt_in.max_age_seconds,
    )
    if refused is not None:
        raise TransportRefused(refused.first_missing_proof, refused.refusal_code)
    if not _control_covers_a_lane(opt_in, fresh, control.record.launch_plan, contract, now):
        raise TransportRefused("settled-zero-paid-billing", "qualification-scope-mismatch")


def _checked_lifecycles(lifecycles: object) -> Mapping[str, GrokCliLifecycle]:
    if not isinstance(lifecycles, Mapping) or not lifecycles:
        raise LaunchFailed("grok-transport-config")
    checked = dict(lifecycles)
    roots: list[Path] = []
    for account, lifecycle in checked.items():
        if type(lifecycle) is not GrokCliLifecycle or lifecycle.work_root is None:
            raise LaunchFailed("grok-transport-config")
        try:
            BoundRun("run", "run", account)
        except ValueError:
            raise LaunchFailed("grok-transport-config") from None
        root = lifecycle.work_root.resolve()
        if account != account.strip() or any(
            root.is_relative_to(other) or other.is_relative_to(root) for other in roots
        ):
            raise LaunchFailed("grok-transport-config")
        roots.append(root)
    return MappingProxyType(checked)


class GrokCliTransport:
    """Launch and reconcile lanes only with a trusted opt-in. Disabling launches still permits stops.

    A configured lifecycle binds launched and adopted runs for ``describe`` and ``stop``. With several
    subscriptions, ``lifecycles`` instead maps each account to its own, each with a separate work root, and a run
    stays with the account that sent it. An account without one gets no new sends. ``ping`` checks
    the contract and live stop support. Only an independent observation can make ``status`` report an end.
    The sender rechecks each new send against the wall clock. Without a passing proof bundle for the
    lane's own revision, ``revision_control`` must qualify at planning and again at submission. Every new send
    also needs the approved stop command in the installed CLI.
    """

    def __init__(
        self,
        opt_in: ProductionOptIn,
        sender: GrokCliSender,
        *,
        lifecycle: GrokCliLifecycle | None = None,
        lifecycles: Mapping[str, GrokCliLifecycle] | None = None,
        attempts: Callable[[str], SavedAttempt | None] | None = None,
        read_status: Callable[[ProfileKey], tuple[int, bytes]] | None = None,
        read_synthetic: Callable[[ProfileKey, SyntheticRunBinding], SyntheticReads] | None = None,
        clock: Callable[[], int | float] = time,
        revision_control: RevisionControl | None = None,
    ) -> None:
        from lib.qa_runners.grok_cli_qualification import RevisionControl

        if (
            type(sender) is not GrokCliSender
            or not callable(clock)
            or type(lifecycle) not in (GrokCliLifecycle, type(None))
            or (lifecycle is not None and lifecycles is not None)
            or type(revision_control) not in (RevisionControl, type(None))
            or not all(reader is None or callable(reader) for reader in (attempts, read_status, read_synthetic))
        ):
            raise LaunchFailed("grok-transport-config")
        self._opt_in = opt_in
        self._sender = sender
        self._lifecycle = lifecycle
        self._lifecycles = None if lifecycles is None else _checked_lifecycles(lifecycles)
        self._attempts = attempts
        self._read_status = read_status
        self._read_synthetic = read_synthetic
        self._clock = clock
        self._revision_control = revision_control
        self._refusals: tuple[tuple[str, str, str], ...] = ()
        self._unrecovered_lane: str | None = None

    def _forget_refusal(self, source: str) -> None:
        self._refusals = tuple(entry for entry in self._refusals if entry[0] != source)

    def _record_refusal(self, source: str, exc: LaunchFailed | RunnerOutage) -> None:
        self._forget_refusal(source)
        self._refusals += ((source, *_refusal_of(exc)),)

    def transport_status(self, lane: Lane | None = None) -> TransportStatus:
        """Report the first missing proof. It never sends or writes, and reads nothing without a ``lane``.

        With a ``lane`` it repeats the launch checks. The lane's saved send receipt relaxes the spend cutoff
        there, so ``ready`` does not promise a new send. Otherwise it reports the last refusal from any lane, or
        the first proof that the opt-in lacks for every lane. Neither looks for an earlier submission of the lane.
        """
        refusal: tuple[str, str] | None = None
        try:
            if lane is not None:
                self._qualify_launch(lane)
            elif self._refusals:
                refusal = self._refusals[-1][1:]
            else:
                _check_static_proofs(self._opt_in, self._clock(), self._revision_control)
        except LaunchFailed as exc:
            refusal = _refusal_of(exc)
        version = _cli_version(self._opt_in)
        if refusal is None:
            return TransportStatus("grok-cli", version, "ready")
        state = "rolled-back" if refusal[1] == "opt-in-disabled" else "refused"
        return TransportStatus("grok-cli", version, state, *refusal)

    @property
    def work_roots(self) -> tuple[Path | None, ...]:
        """The send receipt root and each run state root; None means runs are not saved across a restart."""
        if self._lifecycles is not None:
            runs = tuple(lifecycle.work_root for lifecycle in self._lifecycles.values())
        else:
            runs = (None if self._lifecycle is None else self._lifecycle.work_root,)
        return Path(self._sender.config.work_root), *runs

    @property
    def _has_lifecycle(self) -> bool:
        return self._lifecycle is not None or self._lifecycles is not None

    def _lifecycle_for_account(self, account: str) -> GrokCliLifecycle | None:
        return self._lifecycle if self._lifecycles is None else self._lifecycles.get(account)

    def _lacks_lifecycle(self, account: str) -> bool:
        return self._lifecycles is not None and account not in self._lifecycles

    def _account_holding(self, agent_id: str) -> str | None:
        """Return the account that holds ``agent_id``, or None. Shared or misplaced state raises."""
        assert self._lifecycles is not None
        holders = []
        for account, lifecycle in self._lifecycles.items():
            state = lifecycle.load_state(agent_id)
            if state is None:
                continue
            bound = BoundRun(agent_id, state.bound.run_id, account, state.bound.requested)
            if lifecycle.bound_snapshot(bound) is None:
                raise RunnerOutage("grok-transport-invalid-binding")
            holders.append(account)
        if len(holders) > 1:
            raise RunnerOutage("grok-transport-invalid-binding")
        return holders[0] if holders else None

    def _saved_attempt(self, agent_id: str) -> SavedAttempt | None:
        if self._attempts is None:
            return None
        try:
            return self._attempts(agent_id)
        except Exception:
            return None

    def _holding_lifecycle(self, agent_id: str) -> GrokCliLifecycle | None:
        if self._lifecycles is None:
            return self._lifecycle
        account = self._account_holding(agent_id)
        return None if account is None else self._lifecycles[account]

    def _sent_run(self, agent_id: str) -> SentRun | None:
        try:
            return self._sender.sent_run(agent_id)
        except LaunchFailed:
            raise RunnerOutage("grok-transport-invalid-binding") from None

    def _check_original(self, lifecycle: GrokCliLifecycle, agent_id: str) -> SentRun | None:
        """Return the run's send receipt, or None for an unknown run. Raise unless every record agrees with it.

        The receipt must name the lifecycle's run and profile, and the one login and account that trusted evidence
        names now. Lifecycle state and a launch attempt cannot replace it, because neither records the login.
        """
        sent, saved = self._sent_run(agent_id), self._saved_attempt(agent_id)
        attempted = saved is not None and _attempt_issue(saved, agent_id) is None
        if sent is None and not attempted and not lifecycle.is_bound(agent_id):
            return None
        if (
            sent is None or sent.owner is None or lifecycle.conflicts_with(sent.bound)
            or (saved is not None and not (attempted and _attempt_is_of(saved, sent, sent.owner)))
            or lifecycle.profile_key() != sent.owner.profile or not self._identity_unchanged(sent)
        ):
            raise RunnerOutage("grok-transport-invalid-binding")
        return sent

    def owns(self, agent_id: str) -> bool:
        """Report whether this transport saved ``agent_id``. An unreadable run state file raises."""
        if type(agent_id) is not str or not agent_id.strip():
            return False
        try:
            lifecycle = self._holding_lifecycle(agent_id)
            if (
                lifecycle is not None and self._check_original(lifecycle, agent_id) is not None
                and lifecycle.load_state(agent_id) is not None
            ):
                return True
        except ValueError:
            return False
        saved = self._saved_attempt(agent_id)
        if saved is None or _attempt_issue(saved, agent_id) is not None or self._lacks_lifecycle(saved.profile.account):
            return False
        lifecycle = self._lifecycle_for_account(saved.profile.account)
        if lifecycle is not None:
            self._check_original(lifecycle, agent_id)
        return True

    def may_have_sent(self, lane_id: str) -> bool:
        return self._sender.may_have_sent(lane_id)

    def _requested_profile(self, pin: PinRequest) -> RequestedProfile | None:
        if not self._has_lifecycle:
            return None
        try:
            return RequestedProfile(model=pin.model, effort=pin.effort)
        except ValueError:
            raise TransportRefused("explicit-grok-pin", "invalid-binding") from None

    def _register_bound(self, launched: Launched, account: str, requested: RequestedProfile | None) -> Launched:
        if not self._has_lifecycle or requested is None:
            return launched
        agent_id = launched.agent_id
        with keeping_uncertain(True):
            lifecycle = self._lifecycle_for_account(account)
            if lifecycle is None:
                raise LaunchFailed("grok-transport-stop-unconfigured")
            if self._lifecycles is not None and self._account_holding(agent_id) not in (None, account):
                raise LaunchFailed("grok-transport-invalid-binding")
            bound = BoundRun(agent_id, agent_id, account, requested)
            if lifecycle.load_state(agent_id) is None:
                lifecycle.register_run(bound)
            elif lifecycle.bound_snapshot(bound) is None:
                raise LaunchFailed("grok-transport-invalid-binding")
        return launched

    def _register_saved(self, saved: SavedRun, launched: Launched) -> Launched:
        with keeping_uncertain(True):
            pin = resolve_pin(saved.lane, approved_models=frozenset({saved.lane.model}))
            if isinstance(pin, Refusal):
                raise LaunchFailed("grok-transport-invalid-binding")
            return self._register_bound(launched, saved.account, self._requested_profile(pin))

    def _adopt_or_refuse(self, lane: object, refusal: TransportRefused) -> Launched:
        """Return the lane's completed launch despite a refusal, so rollback or stale proof never loses its run."""
        saved = None
        if type(lane) is Lane:
            try:
                saved = self._sender.saved_run(lane)
            except RunnerOutage:
                pass
        if saved is None:
            raise refusal
        assert isinstance(lane, Lane)
        approved = frozenset({saved.lane.model})
        if lane.model is not None and resolve_pin(lane, approved_models=approved) != resolve_pin(
            saved.lane, approved_models=approved
        ):
            raise refusal
        if saved.launched is None:
            # A rollback can race a lost send reply. Only look up the original
            # submission. An ambiguous or missing match must remain unresolved.
            if refusal.code == "opt-in-disabled" and (recovered := self.recover(lane)) is not None:
                return recovered
            if self._can_reconcile_exhausted(lane, saved.account, refusal):
                raise uncertain_submission(RunnerOutage("grok-send-submission-unresolved"))
            raise refusal
        return self._register_saved(saved, saved.launched)

    def _can_reconcile_exhausted(self, lane: Lane, account: str, refusal: TransportRefused) -> bool:
        if refusal.step != "included-only-protection" or refusal.code not in ("exhausted", "no-eligible-candidate"):
            return False
        if self._lacks_lifecycle(account):
            return False
        planned = self._plan_reconcile(lane, self._opt_in)
        return isinstance(planned, LaunchPreparation) and planned.launch_plan.account == account

    def _live_stop_command(self, plan: LaunchPlan) -> tuple[str, ...] | None:
        """Return the stop command both the launch profile and the lifecycle's CLI offer now, or None."""
        offered = self._sender.probe_stop_command(plan)
        if offered is None or not self._has_lifecycle:
            return offered
        lifecycle = self._lifecycle_for_account(plan.account)
        if lifecycle is None or lifecycle.profile_key() != _plan_profile_key(plan):
            return None
        assessment = assess_capability(lifecycle.probe_capabilities())
        return offered if assessment.unattended_capable and assessment.stop_command == offered else None

    def _recheck_submission(self, lane: Lane, prepared: LaunchPreparation) -> None:
        """Refuse a new send unless the planned account, live policy and dated proofs still hold after the probes."""
        opt_in, plan = self._opt_in, prepared.launch_plan
        assert opt_in.capability_evidence is not None
        proven = opt_in.capability_evidence.remote_terminal_confirmation
        stop_ready = proven is not None and self._live_stop_command(plan) == ("cloud", proven.stop_subcommand)
        # Keep the planned account first if load changed. The sender rechecks the spend cutoff this relaxes.
        current = plan_production_launch(lane, opt_in, now=self._clock(), saved_account=lambda _lane_id: plan.account)
        if isinstance(current, ReadinessDecision):
            raise TransportRefused(current.first_missing_proof, current.refusal_code)
        same = replace(
            current,
            launch_plan=replace(current.launch_plan, observed_at=plan.observed_at),
            scope=replace(current.scope, login_observed_at=prepared.scope.login_observed_at),
        )
        if same != prepared:
            raise TransportRefused("included-only-protection", "plan-drift")
        now = self._clock()
        if not _is_fresh(current.scope.login_observed_at, now, opt_in.max_age_seconds):
            raise TransportRefused("included-only-protection", "stale-binding")
        decision = _evaluate_prepared_readiness(current, opt_in, now=now, stop_ready=stop_ready)
        if not decision.allowed:
            raise TransportRefused(decision.first_missing_proof, decision.refusal_code)

    def _qualify_launch(
        self, lane: Lane
    ) -> tuple[LaunchPreparation, RequestedProfile | None, RevisionControl | None]:
        """Plan the launch and check its proofs without sending. A returned control must qualify again at submission."""
        from lib.qa_runners.grok_cli_qualification import QualifiedRevision, qualify_preparation

        now, control = self._clock(), self._revision_control
        preparations = _lane_preparations(lane, self._opt_in, now=now, saved_account=self._sender.saved_account)
        if isinstance(preparations, ReadinessDecision):
            raise TransportRefused(preparations.first_missing_proof, preparations.refusal_code)
        requested = self._requested_profile(preparations[0].resolved_pin)
        refusals: list[ReadinessDecision | ControlVerification] = []
        for prepared in preparations:
            if self._lacks_lifecycle(prepared.launch_plan.account):
                continue
            if control is None or _opt_in_bundles(self._opt_in):
                decision = _evaluate_prepared_readiness(prepared, self._opt_in, now=now)
                if decision.allowed:
                    return prepared, requested, None
                if control is None:
                    refusals.append(decision)
            if control is not None:
                qualified = qualify_preparation(
                    prepared, self._opt_in, now=now, control=control.record, authority=control.authority,
                    approval_policy_id=control.approval_policy_id,
                )
                if isinstance(qualified, QualifiedRevision):
                    return prepared, requested, control
                refusals.append(qualified)
        if not refusals:
            raise TransportRefused("unattended-cancellation", "stop-unconfigured")
        refused = max(refusals, key=_proof_step)
        raise TransportRefused(refused.first_missing_proof, refused.refusal_code)

    def _only_account(self, account: str) -> ProductionOptIn:
        """Return the opt-in with live state for ``account`` alone, so a higher ranked sibling cannot take its place."""
        states = self._opt_in.states
        if states is None:
            return self._opt_in
        # A reader may return more accounts than it was asked for, or create a state for a missing one when indexed.
        return replace(self._opt_in, states=lambda _names: {
            name: state for name, state in states([account]).items() if name == account
        })

    def launch(self, lane: Lane) -> Launched:
        try:
            launched = self._launch(lane)
        except (LaunchFailed, RunnerOutage) as exc:
            self._record_refusal("launch", exc)
            self._unrecovered_lane = lane.lane_id if self._refusals[-1][1] == "one-send-recovery" else None
            raise
        if not launched.adopted:
            self._refusals = ()
        return self._recovered(lane, launched)

    def _recovered(self, lane: Lane, launched: Launched) -> Launched:
        """Drop the launch refusal that this lane's now identified run resolves."""
        if lane.lane_id == self._unrecovered_lane:
            self._forget_refusal("launch")
            self._unrecovered_lane = None
        return launched

    def _launch(self, lane: Lane) -> Launched:
        from lib.qa_runners.grok_cli_qualification import revision_submission_gate

        try:
            prepared, requested, control = self._qualify_launch(lane)
        except TransportRefused as refusal:
            return self._adopt_or_refuse(lane, refusal)
        pin, contract, plan = prepared.resolved_pin, prepared.contract_decision, prepared.launch_plan
        if control is None:
            launched = self._sender.send(
                plan, contract=contract, login_digest=prepared.scope.login_digest,
                submission_gate=lambda: self._recheck_submission(lane, prepared),
            )
        else:
            launched = self._sender.send(
                plan,
                contract=contract,
                login_digest=prepared.scope.login_digest,
                revision_gate=lambda absence: revision_submission_gate(
                    control, lane, self._only_account(plan.account), plan, contract, pin, absence,
                    self._live_stop_command(plan), clock=self._clock,
                ),
            )
        return self._register_bound(launched, plan.account, requested)

    def recover(self, lane: Lane) -> Launched | None:
        """Find the lane's submitted run so it can be stopped, or return None when nothing was submitted.

        It never sends, and it works while launches are disabled. A completed receipt needs no live policy.
        """
        saved = self._sender.saved_run(lane)
        if saved is None:
            return None
        if saved.launched is not None:
            return self._recovered(lane, self._register_saved(saved, saved.launched))
        opt_in = self._opt_in
        if type(opt_in) is ProductionOptIn:
            opt_in = replace(opt_in, enabled=True)
        with keeping_uncertain(True):
            return self._reconcile(lane, opt_in)

    def reconcile(self, lane: Lane) -> Launched:
        """Adopt an already submitted run. It never sends, so it needs no launch proof bundle."""
        return self._reconcile(lane, self._opt_in)

    def _plan_reconcile(self, lane: Lane, opt_in: ProductionOptIn) -> LaunchPreparation | ReadinessDecision:
        """Plan a lookup that never sends, so the receipt's own account may be exhausted if its login still works."""
        read_status = self._read_status
        planned = _plan_candidates(
            lane, opt_in, now=self._clock(), saved_account=self._sender.saved_account,
            allow_exhausted_saved=read_status is not None,
            extra_gates=() if read_status is None else (whoami_gate(read_status),),
        )
        return planned if isinstance(planned, ReadinessDecision) else planned.preparations[0]

    def _reconcile(self, lane: Lane, opt_in: ProductionOptIn) -> Launched:
        prepared = self._plan_reconcile(lane, opt_in)
        if isinstance(prepared, ReadinessDecision):
            raise LaunchFailed(f"grok-transport-{prepared.refusal_code}")
        requested = self._requested_profile(prepared.resolved_pin)
        plan = prepared.launch_plan
        if self._lacks_lifecycle(plan.account):
            raise LaunchFailed("grok-transport-stop-unconfigured")
        launched = self._sender.reconcile(
            plan, login_digest=prepared.scope.login_digest,
            login_gate=lambda: self._recheck_login(lane, opt_in, prepared),
        )
        return self._recovered(lane, self._register_bound(launched, plan.account, requested))

    def _recheck_login(self, lane: Lane, opt_in: ProductionOptIn, prepared: LaunchPreparation) -> None:
        """Verify the planned account and login again. The evidence is read last, after the CLI's own login check."""
        current = self._plan_reconcile(lane, opt_in)
        if isinstance(current, ReadinessDecision):
            raise LaunchFailed(f"grok-transport-{current.refusal_code}")
        key, digest = _plan_profile_key(prepared.launch_plan), prepared.scope.login_digest
        if (
            key is None
            or (current.launch_plan.account, current.scope.login_digest) != (prepared.launch_plan.account, digest)
            or self._trusted_identity(key) != (digest, prepared.launch_plan.account)
        ):
            raise LaunchFailed("grok-send-receipt-binding-mismatch")

    def _synthetic_receipt_matches(self, saved: SavedAttempt, agent_id: str) -> bool:
        try:
            launched = self._sender.saved_launch(saved.plan)
        except (LaunchFailed, RunnerOutage, ValueError, TypeError):
            return False
        return launched is not None and launched.agent_id == agent_id

    def _observe_synthetic(
        self, lifecycle: GrokCliLifecycle, saved: SavedAttempt, binding: SyntheticRunBinding, agent_id: str
    ) -> RecordObservation:
        version = SYNTHETIC_COMPATIBLE_CLI_VERSION
        absent = RecordObservation(version, "unknown", "absent-binding")
        read_synthetic = self._read_synthetic
        if read_synthetic is None:
            return absent
        try:
            expected_bound = _attempt_bound_run(saved, agent_id)
        except ValueError:
            return absent
        issue = self._control_issue(lifecycle, saved, agent_id)
        if issue is not None:
            return RecordObservation(version, "unknown", issue)
        bound_before = lifecycle.bound_snapshot(expected_bound)
        if bound_before is None or not self._synthetic_receipt_matches(saved, agent_id):
            return absent
        try:
            reads = read_synthetic(saved.profile_key, binding)
        except Exception:
            return RecordObservation(version, "unknown", "cli-failed")
        if type(reads) is not SyntheticReads:
            return absent
        issue = self._control_issue(lifecycle, saved, agent_id)
        if issue is not None:
            return RecordObservation(version, "unknown", issue)
        if (
            lifecycle.bound_snapshot(expected_bound) != bound_before
            or not self._synthetic_receipt_matches(saved, agent_id)
        ):
            return absent
        return observe_versioned_records(
            version,
            binding,
            reads.get_raw,
            reads.list_pages,
            contract=reads.contract,
            listing=reads.listing,
        )

    def observe(self, agent_id: str) -> RecordObservation:
        """Read a saved attempt's remote record, the same way for a poll and after a restart. It never sends."""
        absent = RecordObservation(PINNED_CLI_VERSION, "unknown", "absent-binding")
        if type(agent_id) is not str or not agent_id.strip() or not self._has_lifecycle or self._attempts is None:
            return absent
        try:
            saved = self._attempts(agent_id)
        except Exception:
            return absent
        issue = _attempt_issue(saved, agent_id)
        if issue == "unsupported-cli-version":
            return RecordObservation("unknown", "unknown", issue)
        if issue is not None:
            version = (
                saved.cli_version
                if type(saved) is SavedAttempt
                and saved.cli_version in (PINNED_CLI_VERSION, SYNTHETIC_COMPATIBLE_CLI_VERSION)
                else PINNED_CLI_VERSION
            )
            return RecordObservation(version, "unknown", issue)
        assert isinstance(saved, SavedAttempt)
        try:
            lifecycle = self._holding_lifecycle(agent_id)
        except (LaunchFailed, RunnerOutage, ValueError):
            lifecycle = None
        if lifecycle is None:
            return RecordObservation(saved.cli_version, "unknown", "absent-binding")
        if saved.cli_version == SYNTHETIC_COMPATIBLE_CLI_VERSION:
            assert isinstance(saved.binding, SyntheticRunBinding)
            return self._observe_synthetic(lifecycle, saved, saved.binding, agent_id)
        assert isinstance(saved.binding, AttemptBinding)
        issue = self._control_issue(lifecycle, saved, agent_id)
        if issue is None:
            observed = observe_bound_attempt(
                lifecycle, saved.binding, attempt_id=agent_id, profile=saved.profile, profile_key=saved.profile_key
            )
            issue = self._original_issue(lifecycle, agent_id)
        return observed if issue is None else RecordObservation(PINNED_CLI_VERSION, "unknown", issue)

    def _control_issue(self, lifecycle: GrokCliLifecycle, saved: SavedAttempt, agent_id: str) -> str | None:
        """Return why the saved login or binding cannot be used now. The binding is read after the CLI's login check."""
        return self._login_issue(saved) or self._original_issue(lifecycle, agent_id)

    def _original_issue(self, lifecycle: GrokCliLifecycle, agent_id: str) -> str | None:
        try:
            self._check_original(lifecycle, agent_id)
        except (LaunchError, ValueError):
            return "absent-binding"
        return None

    def _login_issue(self, saved: SavedAttempt) -> str | None:
        read_status = self._read_status
        if read_status is None:
            return "auth-failed"

        def read_saved_profile(key: ProfileKey) -> tuple[int, bytes]:
            if key != saved.profile_key:
                raise LaunchFailed("grok-transport-swapped-profile")
            return read_status(key)

        refusal = whoami_gate(read_saved_profile)(saved.plan)
        if _plan_profile_key(saved.plan) != saved.profile_key:
            return "absent-binding"
        if refusal is None:
            return None
        return "auth-failed" if refusal.code in ("signed-out", "invalid-state") else "absent-binding"

    def status(self, agent_id: str) -> AgentStatus:
        return "ended" if self.observe(agent_id).terminal_observed is True else "running"

    def stop(self, agent_id: str, *, attended_receipt: AttendedStopReceipt | None = None) -> None:
        if type(attended_receipt) not in (AttendedStopReceipt, type(None)):
            raise LaunchFailed("grok-transport-config")
        if type(agent_id) is not str or not agent_id.strip():
            raise LaunchFailed("grok-transport-invalid-agent-id")
        if not self._has_lifecycle:
            raise LaunchFailed("grok-transport-stop-unconfigured")
        try:
            lifecycle = self._holding_lifecycle(agent_id)
            sent = None if lifecycle is None else self._check_original(lifecycle, agent_id)
        except ValueError:
            raise LaunchFailed("grok-transport-invalid-agent-id") from None
        if lifecycle is None or sent is None or sent.owner is None:
            raise RunnerOutage("stop-unconfirmed: unbound-run")
        if self._attempts is not None:
            self._check_attempt(lifecycle, agent_id)
        lifecycle.stop(
            agent_id, attended_receipt=attended_receipt, profile_key=sent.owner.profile, expected=sent.bound,
            login_unchanged=lambda: self._identity_unchanged(sent),
        )

    def _trusted_identity(self, profile: ProfileKey) -> tuple[str, str] | None:
        return trusted_identity(getattr(self._opt_in, "evidence", None), profile)

    def _identity_unchanged(self, sent: SentRun) -> bool:
        owner = sent.owner
        return owner is not None and self._trusted_identity(owner.profile) == (owner.login_digest, sent.bound.account)

    def _check_attempt(self, lifecycle: GrokCliLifecycle, agent_id: str) -> None:
        """Raise if the run's launch record is missing or changed, or its CLI login is lost."""
        saved = self._saved_attempt(agent_id)
        if saved is None or _attempt_issue(saved, agent_id) is not None:
            raise LaunchFailed("grok-transport-invalid-binding")
        synthetic = saved.cli_version == SYNTHETIC_COMPATIBLE_CLI_VERSION
        if not _attempt_matches_run(lifecycle, saved, agent_id) or (
            synthetic and not self._synthetic_receipt_matches(saved, agent_id)
        ):
            raise LaunchFailed("grok-transport-invalid-binding")
        issue = self._control_issue(lifecycle, saved, agent_id)
        if issue == "auth-failed":
            raise RunnerOutage("stop-unconfirmed: auth-failed")
        if issue is not None:
            raise LaunchFailed("grok-transport-invalid-binding")

    def describe(self, agent_id: str) -> AgentInfo:
        if type(agent_id) is str and agent_id.strip():
            try:
                lifecycle = self._holding_lifecycle(agent_id)
                known = lifecycle is not None and self._check_original(lifecycle, agent_id) is not None
                info = lifecycle.describe(agent_id) if lifecycle is not None and known else None
            except (LaunchFailed, RunnerOutage, ValueError):
                info = None
            if info is not None:
                label = publishable_version(info.version.removeprefix(_VERSION_PREFIX))
                return AgentInfo(publishable_label(info.machine), f"{_VERSION_PREFIX}{label}")
        return AgentInfo(_UNKNOWN_LABEL, _cli_version(self._opt_in))

    def ping(self) -> str:
        try:
            self._check_ping()
        except LaunchFailed as exc:
            self._record_refusal("ping", exc)
            raise
        self._forget_refusal("ping")
        return _cli_version(self._opt_in)

    def _check_ping(self) -> None:
        code = _opt_in_issue(self._opt_in, self._clock())
        if code is not None:
            raise TransportRefused("trusted-opt-in", code)
        lifecycles = (self._lifecycle,) if self._lifecycles is None else tuple(self._lifecycles.values())
        if None in lifecycles:
            raise TransportRefused("unattended-cancellation", "stop-unconfigured")
        _check_ping_contract(self._opt_in)
        for lifecycle in lifecycles:
            assert lifecycle is not None
            assessment = assess_capability(lifecycle.probe_capabilities())
            if not assessment.unattended_capable:
                raise TransportRefused(
                    "unattended-cancellation", "ping-refused", f": {', '.join(assessment.refusal_reasons)}"
                )


def profile_status_reader(
    lifecycles: Mapping[str, GrokCliLifecycle],
) -> Callable[[ProfileKey], tuple[int, bytes]]:
    """Bind a trusted worker's read_status callback to the same isolated profiles as get/list."""
    readers: dict[ProfileKey, GrokCliLifecycle] = {}
    directories: set[tuple[int, int]] = set()
    for lifecycle in _checked_lifecycles(lifecycles).values():
        key = lifecycle.profile_key()
        if key is None or key.home in directories or key.grok_home in directories:
            raise LaunchFailed("grok-transport-config")
        directories.update((key.home, key.grok_home))
        readers[key] = lifecycle

    def read(key: ProfileKey) -> tuple[int, bytes]:
        lifecycle = readers.get(key)
        return (1, b"") if lifecycle is None else lifecycle.read_signin(key)

    return read


@dataclass(frozen=True, repr=False)
class PersonalCliSource:
    """The operator's trusted inputs for one QA worker. Lane and project data never supply them."""

    opt_in: object
    sender: GrokCliSender
    read_status: Callable[[ProfileKey], tuple[int, bytes]]
    lifecycle: GrokCliLifecycle | None = None
    attempts: Callable[[str], SavedAttempt | None] | None = None
    clock: Callable[[], int | float] = time
    revision_control: RevisionControl | None = None
    read_synthetic: Callable[[ProfileKey, SyntheticRunBinding], SyntheticReads] | None = field(
        default=None, kw_only=True
    )
    lifecycles: Mapping[str, GrokCliLifecycle] | None = field(default=None, kw_only=True)
    monitor: MonitorPolicy | None = field(default=None, kw_only=True)


def load_personal_transport(
    environ: Mapping[str, str],
    source: PersonalCliSource,
    *,
    bind: Callable[[ProductionOptIn, Callable[[ProfileKey], tuple[int, bytes]]], ProductionOptIn],
) -> GrokCliTransport:
    """Build the worker's transport. Only ``ORCH_QA_GROK_CLI=on`` keeps an enabled opt-in enabled.

    Any other value refuses new launches and still controls runs already sent. ``bind`` replaces the
    opt-in's account states with the worker's live ones.
    """
    if type(source) is not PersonalCliSource or not callable(source.read_status):
        raise LaunchFailed("grok-transport-config")
    opt_in = source.opt_in
    if type(opt_in) is ProductionOptIn:
        opt_in = replace(opt_in, enabled=opt_in.enabled is True and environ.get(PERSONAL_CLI_ENV) == "on")
        if type(opt_in.candidates) in (tuple, list):
            opt_in = bind(opt_in, source.read_status)
    if source.monitor is not None:
        from lib.qa_runners.grok_monitor import MonitorTransport

        if type(opt_in) is not ProductionOptIn or source.lifecycle is not None or source.lifecycles is not None:
            raise LaunchFailed("grok-transport-config")
        return MonitorTransport(opt_in, source.sender, source.read_status, source.clock, source.monitor)
    return GrokCliTransport(
        opt_in,  # type: ignore[arg-type]
        source.sender, lifecycle=source.lifecycle, lifecycles=source.lifecycles, attempts=source.attempts,
        read_status=source.read_status, read_synthetic=source.read_synthetic,
        clock=source.clock, revision_control=source.revision_control,
    )


def for_host_factory(
    opt_in: ProductionOptIn,
    sender: GrokCliSender,
    *,
    lifecycle: GrokCliLifecycle | None = None,
    lifecycles: Mapping[str, GrokCliLifecycle] | None = None,
    attempts: Callable[[str], SavedAttempt | None] | None = None,
    read_status: Callable[[ProfileKey], tuple[int, bytes]] | None = None,
    read_synthetic: Callable[[ProfileKey, SyntheticRunBinding], SyntheticReads] | None = None,
    clock: Callable[[], int | float] = time,
    revision_control: RevisionControl | None = None,
) -> Callable[[object, AccountStateReader | None], GrokCliTransport]:
    def build(inputs: ProductionOptIn) -> GrokCliTransport:
        return GrokCliTransport(
            inputs, sender, lifecycle=lifecycle, lifecycles=lifecycles, attempts=attempts, read_status=read_status,
            read_synthetic=read_synthetic, clock=clock, revision_control=revision_control,
        )

    template = build(opt_in)

    def for_host(_machines: object, account_states: AccountStateReader | None = None) -> GrokCliTransport:
        if account_states is not None and not callable(account_states):
            raise LaunchFailed("grok-transport-config")
        if account_states is None or type(opt_in) is not ProductionOptIn:
            return template
        states = account_states
        if read_status is not None and type(opt_in.candidates) in (tuple, list):
            states = worker_states(tuple(opt_in.candidates), account_states, read_status)
        return build(replace(opt_in, states=states))

    return for_host
