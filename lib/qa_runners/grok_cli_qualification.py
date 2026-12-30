"""Offline verification that an authorized control run on revision A still meets every production proof.

A verified control never credits another revision with its QA result, evidence or charges: it only says the
control itself was authorized, unrevoked, fresh and passed ``verify_proof_bundle`` against its own launch plan.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, fields, replace
from math import isfinite
from typing import Protocol, TypeGuard

from lib.qa_runners import Lane
from lib.qa_runners.grok_cli import (
    FIRST_MISSING_PROOF_ORDER, LaunchPreparation, ProductionOptIn, ProductionProofBundle, ProofBundleVerdict,
    ReadinessDecision, TransportRefused,
    evaluate_production_readiness, plan_production_launch, monitor_evidence_issue, verify_proof_bundle,
)
from lib.qa_runners.grok_cli_accounts import SelectedScope
from lib.qa_runners.grok_cli_contract import (
    AbsenceDecision, ContractDecision, HelpFixtures, WorkerRuntimeProofs, consume_contract_decision,
)
from lib.qa_runners.grok_cli_plan import SUPPORTED_CLI_PARAMS, LaunchPlan
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS

__all__ = [
    "CONTROL_REFUSAL_CODES",
    "ControlAuthorization",
    "ControlRecord",
    "ControlVerification",
    "QualificationAuthority",
    "QualifiedRevision",
    "RevisionControl",
    "check_control_record",
    "control_fixture_digest",
    "evaluate_revision",
    "help_digest",
    "qualify_preparation",
    "revision_submission_gate",
    "verify_control",
]

CONTROL_REFUSAL_CODES: frozenset[str] = frozenset({
    "invalid-clock", "invalid-control", "contract-unverified", "contract-incompatible",
    "qualification-unauthorized", "qualification-revoked", "qualification-expired",
    "control-proof-refused", "qualification-scope-mismatch",
})

# The control stands in for the lane's proof bundle, so a refused control lacks the bundle's first proof.
_PROTECTION, _BILLING = "included-only-protection", "settled-zero-paid-billing"
_BUNDLE_STEPS = FIRST_MISSING_PROOF_ORDER[FIRST_MISSING_PROOF_ORDER.index(_BILLING):]
_EARLIER_STEPS = {
    "invalid-clock": "trusted-opt-in", "contract-unverified": "cli-contract", "contract-incompatible": "cli-contract",
}
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_COMMIT_RE = re.compile(r"\A[0-9a-f]{40}\Z")
_DIGEST_FIELDS = ("control_fixture_digest", "login_digest", "subscription_scope_digest", "help_digest")
_COMMIT_FIELDS = ("control_head", "control_trusted_base")


@dataclass(frozen=True, repr=False)
class ControlAuthorization:
    qualification_id: str
    approver: str
    approval_policy_id: str
    control_fixture_digest: str
    control_head: str
    control_trusted_base: str
    control_attempt_id: str
    repo: str
    account: str
    login_digest: str
    subscription_scope_digest: str
    environment_fingerprint: str
    cli_version: str
    help_digest: str
    model: str
    model_params: tuple[tuple[str, str], ...]
    issued_at: int
    expires_at: int


class QualificationAuthority(Protocol):
    def authorization_for(self, qualification_id: str) -> ControlAuthorization | None: ...

    def is_revoked(self, qualification_id: str) -> bool: ...


@dataclass(frozen=True, repr=False)
class ControlRecord:
    """Untrusted: whatever the caller claims the control ran. Every field is re-verified."""

    qualification_id: str
    launch_plan: LaunchPlan
    bundle: ProductionProofBundle


@dataclass(frozen=True, repr=False)
class RevisionControl:
    """An untrusted record with the operator's trusted authority. Never build it from lane, PR or opt-in data."""

    record: ControlRecord
    authority: QualificationAuthority
    approval_policy_id: str


@dataclass(frozen=True)
class ControlVerification:
    verified: bool
    refusal_code: str | None = None
    bundle_verdict: ProofBundleVerdict | None = None
    absence: AbsenceDecision | None = None
    authorization: ControlAuthorization | None = field(default=None, repr=False)
    first_missing_proof: str | None = None

    def __post_init__(self) -> None:
        verdict = self.bundle_verdict
        if type(self.verified) is not bool or type(verdict) not in (ProofBundleVerdict, type(None)):
            raise ValueError("a control verification holds a field outside its closed types")
        if self.verified:
            if (
                self.refusal_code is not None or self.first_missing_proof is not None
                or verdict is None or verdict.first_missing_proof is not None
                or type(self.absence) is not AbsenceDecision or self.absence.proves_absence is not True
                or type(self.authorization) is not ControlAuthorization
            ):
                raise ValueError("a verified control requires a passed bundle, proven absence and an authorization")
            return
        if type(self.refusal_code) is not str or self.refusal_code not in CONTROL_REFUSAL_CODES:
            raise ValueError("a refused control requires a refusal code from the closed vocabulary")
        if self.first_missing_proof not in (None, *FIRST_MISSING_PROOF_ORDER):
            raise ValueError("a refused control names a first missing proof outside the closed order")
        if self.absence is not None or self.authorization is not None:
            raise ValueError("a refused control cannot carry an absence decision or an authorization")


def control_fixture_digest(lane: object) -> str:
    if type(lane) is not Lane or not all(
        type(value) is str and value.strip() for value in (lane.lane_id, lane.brief)
    ):
        raise ValueError("a control fixture digest requires a lane with an id and a brief")
    encoded = json.dumps(
        {"brief": lane.brief, "lane_id": lane.lane_id}, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _is_number(value: object) -> TypeGuard[int | float]:
    if type(value) is bool or not isinstance(value, (int, float)):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _non_empty(value: object) -> TypeGuard[str]:
    return type(value) is str and bool(value.strip())


def _valid_params(params: object) -> bool:
    return (
        type(params) is tuple
        and all(type(entry) is tuple and len(entry) == 2 and all(type(item) is str for item in entry) for entry in params)
        and all(key in SUPPORTED_CLI_PARAMS for key, _ in params)
        and tuple(sorted(set(params))) == params
        and len({key for key, _ in params}) == len(params)
    )


def _valid_authorization(auth: object) -> TypeGuard[ControlAuthorization]:
    if type(auth) is not ControlAuthorization:
        return False
    numeric = ("model_params", "issued_at", "expires_at")
    return (
        all(_non_empty(getattr(auth, f.name)) for f in fields(auth) if f.name not in numeric)
        and all(_SHA256_RE.fullmatch(getattr(auth, name)) for name in _DIGEST_FIELDS)
        and all(_COMMIT_RE.fullmatch(getattr(auth, name)) for name in _COMMIT_FIELDS)
        and _valid_params(auth.model_params)
        and type(auth.issued_at) is int and type(auth.expires_at) is int and auth.expires_at > auth.issued_at
    )


def _binds(auth: ControlAuthorization, approval_policy_id: str, plan: LaunchPlan, bundle: ProductionProofBundle) -> bool:
    lane = plan.lane
    try:
        fixture = control_fixture_digest(lane)
    except ValueError:
        return False
    attempts = {getattr(proof, "attempt_id", None) for proof in (bundle.served_profile, bundle.billing, bundle.private_collection)}
    return (
        auth.approval_policy_id == approval_policy_id
        and (auth.control_head, auth.control_trusted_base) == (plan.head, plan.trusted_base)
        and (auth.account, auth.environment_fingerprint) == (plan.account, plan.environment_fingerprint)
        and (auth.repo, auth.model, auth.control_fixture_digest) == (lane.repo, lane.model, fixture)
        and auth.model_params == tuple(sorted(lane.model_params))
        and attempts == {auth.control_attempt_id}
    )


def _refuse(code: str, verdict: ProofBundleVerdict | None = None, step: str | None = None) -> ControlVerification:
    step = step or (verdict and verdict.first_missing_proof) or _EARLIER_STEPS.get(code, _BILLING)
    return ControlVerification(False, refusal_code=code, bundle_verdict=verdict, first_missing_proof=step)


def _record_issue(
    control: object, contract_decision: object, approval_policy_id: object, now: object, max_age_seconds: object
) -> ControlVerification | None:
    if not (_is_number(now) and _is_number(max_age_seconds)) or not (
        now >= 0 and 0 <= max_age_seconds <= DEFAULT_MAX_AGE_SECONDS
    ):
        return _refuse("invalid-clock")
    if (
        type(control) is not ControlRecord or not _non_empty(control.qualification_id)
        or type(control.launch_plan) is not LaunchPlan or not _non_empty(approval_policy_id)
        or type(contract_decision) is not ContractDecision
    ):
        return _refuse("invalid-control")
    if contract_decision.status != "compatible":
        return _refuse(f"contract-{contract_decision.status}")
    return None


def check_control_record(
    control: object, contract_decision: object, *, approval_policy_id: object, now: object, max_age_seconds: object
) -> ControlVerification | None:
    """Return the refusal that the record earns on its own, without asking the authority about it."""
    issue = _record_issue(control, contract_decision, approval_policy_id, now, max_age_seconds)
    if issue is not None:
        return issue
    assert isinstance(control, ControlRecord)
    verdict = verify_proof_bundle(
        control.bundle, control.launch_plan, contract_decision, now=now, max_age_seconds=max_age_seconds
    )
    return None if verdict.first_missing_proof is None else _refuse("control-proof-refused", verdict)


def _authorization(
    control: ControlRecord, authority: object, now: int | float
) -> ControlAuthorization | ControlVerification:
    qualification_id = control.qualification_id
    try:
        auth = getattr(authority, "authorization_for")(qualification_id)
    except Exception:
        auth = None
    if not _valid_authorization(auth) or auth.qualification_id != qualification_id:
        return _refuse("qualification-unauthorized")
    try:
        revoked = getattr(authority, "is_revoked")(qualification_id)
    except Exception:
        revoked = True
    if revoked is not False:
        return _refuse("qualification-revoked")
    if not auth.issued_at <= now < auth.expires_at:
        return _refuse("qualification-expired")

    return auth


def monitor_control_matches(
    revision: RevisionControl, opt: ProductionOptIn, plan: LaunchPlan, scope: SelectedScope, now: float
) -> bool:
    """Only reuse a monitor-specific control with a matching current subscription and environment."""
    control = revision.record
    if type(control) is not ControlRecord or type(control.launch_plan) is not LaunchPlan:
        return False
    auth = _authorization(control, revision.authority, now)
    if not isinstance(auth, ControlAuthorization) or type(control.bundle) is not ProductionProofBundle:
        return False
    if not _binds(auth, revision.approval_policy_id, control.launch_plan, control.bundle):
        return False
    return (
        revision.approval_policy_id == "grok-cloud-composer-v1"
        and plan.lane.lane_id not in (auth.control_attempt_id, control.launch_plan.lane.lane_id)
        and plan.lane.repo == auth.repo and plan.lane.base_ref == control.launch_plan.lane.base_ref
        and plan.environment_fingerprint == auth.environment_fingerprint
        and plan.account == auth.account and scope.login_digest == auth.login_digest
        and scope.subscription_scope_digest == auth.subscription_scope_digest
        and opt.cli_version == auth.cli_version and help_digest(opt.help_fixtures) == auth.help_digest
        and plan.lane.model == auth.model and tuple(sorted(plan.lane.model_params)) == auth.model_params
        and monitor_evidence_issue(control.bundle, control.launch_plan, now, opt.max_age_seconds) is None
    )


def verify_control(
    control: object,
    authority: object,
    contract_decision: object,
    *,
    approval_policy_id: object,
    now: object,
    max_age_seconds: object = DEFAULT_MAX_AGE_SECONDS,
) -> ControlVerification:
    """Verify an authorized control on its own revision. It never sends, launches or registers anything."""
    issue = _record_issue(control, contract_decision, approval_policy_id, now, max_age_seconds)
    if issue is not None:
        return issue
    assert isinstance(control, ControlRecord) and isinstance(now, (float, int))

    auth = _authorization(control, authority, now)
    if isinstance(auth, ControlVerification):
        return auth
    verdict = verify_proof_bundle(
        control.bundle, control.launch_plan, contract_decision, now=now, max_age_seconds=max_age_seconds
    )
    if verdict.first_missing_proof is not None:
        return _refuse("control-proof-refused", verdict)
    assert isinstance(control.bundle, ProductionProofBundle) and isinstance(approval_policy_id, str)
    if not _binds(auth, approval_policy_id, control.launch_plan, control.bundle):
        return _refuse("qualification-scope-mismatch", verdict)
    return ControlVerification(True, bundle_verdict=verdict, absence=verdict.absence, authorization=auth)


def help_digest(help_fixtures: HelpFixtures) -> str:
    """Bind the version and all four captured help screens in declaration order."""
    values = [getattr(help_fixtures, item.name) for item in fields(HelpFixtures)]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class QualifiedRevision:
    """A new plan only. No result, billing receipt or duplicate check transfers from the control."""

    preparation: LaunchPreparation = field(repr=False)


def evaluate_revision(
    lane: object,
    opt_in: object,
    *,
    now: object,
    control: ControlRecord | None = None,
    authority: QualificationAuthority | None = None,
    approval_policy_id: str | None = None,
    saved_account: Callable[[str], str | None] | None = None,
) -> QualifiedRevision | ReadinessDecision | ControlVerification:
    """Repeat live selection on B and verify A using a separately supplied trusted authority.

    The caller must still check B's own launch receipt and revalidate at dispatch.
    Absence of a control preserves the original same-revision decision exactly.
    ``saved_account`` works as in ``plan_production_launch``.
    """
    if control is None:
        return evaluate_production_readiness(lane, opt_in, now=now, saved_account=saved_account)
    candidate = plan_production_launch(lane, opt_in, now=now, saved_account=saved_account)
    if isinstance(candidate, ReadinessDecision):
        return candidate
    return qualify_preparation(
        candidate, opt_in, now=now, control=control, authority=authority, approval_policy_id=approval_policy_id
    )


def qualify_preparation(
    candidate: object,
    opt_in: object,
    *,
    now: object,
    control: object,
    authority: object,
    approval_policy_id: object,
) -> QualifiedRevision | ControlVerification:
    """Verify A and its scope for B's existing plan. ``candidate`` must come from ``plan_production_launch``."""
    result = _verify_for_candidate(
        candidate, opt_in, now=now, control=control, authority=authority, approval_policy_id=approval_policy_id
    )
    if not result.verified:
        return result
    assert isinstance(candidate, LaunchPreparation)
    return QualifiedRevision(candidate)


def _verify_for_candidate(
    candidate: object,
    opt_in: object,
    *,
    now: object,
    control: object,
    authority: object,
    approval_policy_id: object,
) -> ControlVerification:
    if type(candidate) is not LaunchPreparation or type(opt_in) is not ProductionOptIn:
        return _refuse("invalid-control")
    result = verify_control(
        control, authority, candidate.contract_decision, approval_policy_id=approval_policy_id,
        now=now, max_age_seconds=opt_in.max_age_seconds,
    )
    if not result.verified and result.first_missing_proof not in _BUNDLE_STEPS:
        return result
    plan = candidate.launch_plan
    assert isinstance(now, (float, int))
    if not 0 <= now - plan.observed_at <= opt_in.max_age_seconds:
        return _refuse("qualification-expired", step=_PROTECTION)
    if not result.verified:
        return result
    auth = result.authorization
    assert auth is not None and isinstance(control, ControlRecord)
    if (
        plan.head == auth.control_head
        or plan.lane.lane_id in (control.launch_plan.lane.lane_id, auth.control_attempt_id)
        or plan.lane.repo != auth.repo
        or plan.lane.base_ref != control.launch_plan.lane.base_ref
        or plan.environment_fingerprint != auth.environment_fingerprint
        or plan.account != auth.account
        or candidate.scope.login_digest != auth.login_digest
        or candidate.scope.subscription_scope_digest != auth.subscription_scope_digest
        or opt_in.cli_version != auth.cli_version
        or help_digest(opt_in.help_fixtures) != auth.help_digest
        or plan.lane.model != auth.model
        or tuple(sorted(plan.lane.model_params)) != auth.model_params
    ):
        return _refuse("qualification-scope-mismatch")
    return result


def revision_submission_gate(
    control: object,
    lane: object,
    opt_in: object,
    plan: object,
    contract: object,
    expected_pin: object,
    absence: object,
    stop_command: object,
    *,
    clock: Callable[[], int | float],
) -> None:
    """Requalify B just before its send, raising ``TransportRefused`` unless everything still holds.

    ``absence`` is B's own duplicate check and ``stop_command`` is what B's executable offers now; the control's
    never substitute for them. Saved receipts are ignored because B's submitting receipt already exists here and
    would relax the spend cutoff for a new send. ``clock`` is read once more after every slow read, and all dated
    evidence must still hold at that time.
    """
    if type(control) is not RevisionControl:
        raise TransportRefused(_BILLING, "invalid-control")
    current = plan_production_launch(lane, opt_in, now=clock())
    if isinstance(current, ReadinessDecision):
        raise TransportRefused(current.first_missing_proof, current.refusal_code)
    verification = _verify_for_candidate(
        current, opt_in, now=clock(), control=control.record, authority=control.authority,
        approval_policy_id=control.approval_policy_id,
    )
    if not verification.verified:
        raise TransportRefused(verification.first_missing_proof, verification.refusal_code)
    if (
        type(plan) is not LaunchPlan
        or replace(current.launch_plan, observed_at=plan.observed_at) != plan
        or current.contract_decision != contract
        or current.resolved_pin != expected_pin
    ):
        raise TransportRefused(_PROTECTION, "plan-drift")
    # The control proved unattended cancellation with this one command.
    assert isinstance(opt_in, ProductionOptIn) and opt_in.capability_evidence is not None
    proven = opt_in.capability_evidence.remote_terminal_confirmation
    consumer = consume_contract_decision(
        contract,
        plan_result=plan,
        runtime_proofs=WorkerRuntimeProofs(
            no_duplicate=absence, stop_ready=proven is not None and stop_command == ("cloud", proven.stop_subcommand)
        ),
        expected_pin=expected_pin,
    )
    if not consumer.ready_for_launch_gate:
        raise TransportRefused("unattended-cancellation", "consumer-gate-refused")
    expired = _expiry_issue(current, opt_in, control.record, verification.authorization, now=clock())
    if expired is not None:
        raise TransportRefused(*expired)


def _expiry_issue(
    current: LaunchPreparation,
    opt_in: ProductionOptIn,
    record: ControlRecord,
    auth: ControlAuthorization | None,
    *,
    now: int | float,
) -> tuple[str, str] | None:
    """Return the step and code of the first dated proof that expired after qualification, without any external read."""
    max_age = opt_in.max_age_seconds
    if not 0 <= now - current.launch_plan.observed_at <= max_age:
        return _PROTECTION, "qualification-expired"
    if not 0 <= now - current.scope.login_observed_at <= max_age:
        return _PROTECTION, "stale-binding"
    if auth is None or not auth.issued_at <= now < auth.expires_at:
        return _BILLING, "qualification-expired"
    verdict = verify_proof_bundle(
        record.bundle, record.launch_plan, current.contract_decision, now=now, max_age_seconds=max_age
    )
    return None if verdict.first_missing_proof is None else (verdict.first_missing_proof, "control-proof-refused")
