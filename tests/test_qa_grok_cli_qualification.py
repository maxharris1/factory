from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lib.qa_runners import Lane, cursor_cloud, grok_cli_lifecycle, grok_cli_send, registered
from lib.qa_runners.grok_cli import (
    LaunchPreparation,
    ProductionOptIn,
    ProductionProofBundle,
    ProofBundleVerdict,
    ReadinessDecision,
    evaluate_production_readiness,
    evaluate_versioned_contract,
    plan_production_launch,
)
from lib.qa_runners.grok_cli_contract import CommandRequest, grok_cli_2_0_25_help
from lib.qa_runners.grok_cli_plan import CheckoutSpec, PinRequest
from lib.qa_runners.grok_cli_qualification import (
    CONTROL_REFUSAL_CODES,
    ControlAuthorization,
    ControlRecord,
    ControlVerification,
    control_fixture_digest,
    verify_control,
)
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS
from tests.test_qa_grok_cli_plan import NOW, _git
from tests.test_qa_grok_cli_plan import git_calls as git_calls
from tests.test_qa_grok_cli_plan import git_fixture as git_fixture
from tests.test_qa_grok_cli_worker import _BOUND_MAX_AGE, _READY_BRIEF, _clap_help, _replace_slot, _safe_reply
from tests.test_qa_grok_cli_worker import ready as ready

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "lib/qa_runners/grok_cli_qualification.py"
QID = "qual-7465"
POLICY = "policy-owner-review"


@pytest.fixture(autouse=True)
def no_send_or_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("control verification must not send, stop or fall back")

    for owner, name in (
        (grok_cli_send, "build_send"), (grok_cli_send, "probe_send_capabilities"),
        (grok_cli_send.GrokCliSender, "send"), (grok_cli_send.GrokCliSender, "reconcile"),
        (grok_cli_lifecycle.GrokCliLifecycle, "observe_run"), (grok_cli_lifecycle.GrokCliLifecycle, "stop_run"),
        (grok_cli_lifecycle.GrokCliLifecycle, "stop"), (cursor_cloud.CursorCloudRunner, "launch"),
    ):
        monkeypatch.setattr(owner, name, boom)


class Authority:
    def __init__(self, auth: object, revoked: object = False) -> None:
        self.auth, self.revoked = auth, revoked

    def authorization_for(self, qualification_id: str) -> object:
        if isinstance(self.auth, Exception):
            raise self.auth
        return self.auth

    def is_revoked(self, qualification_id: str) -> object:
        if isinstance(self.revoked, Exception):
            raise self.revoked
        return self.revoked


def _authorize(prepared: LaunchPreparation, **changes: Any) -> ControlAuthorization:
    plan = prepared.launch_plan
    auth = ControlAuthorization(
        qualification_id=QID, approver="owner", approval_policy_id=POLICY,
        control_fixture_digest=control_fixture_digest(plan.lane), control_head=plan.head,
        control_trusted_base=plan.trusted_base, control_attempt_id="attempt-1", repo=plan.lane.repo,
        account=plan.account, login_digest="1" * 64, subscription_scope_digest="2" * 64,
        environment_fingerprint=plan.environment_fingerprint, cli_version="0.0.0-synthetic", help_digest="3" * 64,
        model=plan.lane.model or "", model_params=tuple(sorted(plan.lane.model_params)),
        issued_at=NOW - 10, expires_at=NOW + 10,
    )
    return replace(auth, **changes)


@pytest.fixture
def control(ready: Any) -> tuple[Lane, ProductionOptIn, LaunchPreparation, ControlRecord]:
    lane, opt_in = ready()
    prepared = plan_production_launch(lane, opt_in, now=NOW)
    assert isinstance(prepared, LaunchPreparation)
    return lane, opt_in, prepared, ControlRecord(QID, prepared.launch_plan, opt_in.proof_bundle)


def _verify(record: object, prepared: LaunchPreparation, authority: object = None, **kwargs: Any) -> ControlVerification:
    if authority is None:
        authority = Authority(_authorize(prepared))
    kwargs = {"approval_policy_id": POLICY, "now": NOW, "max_age_seconds": _BOUND_MAX_AGE, **kwargs}
    contract = kwargs.pop("contract", prepared.contract_decision)
    return verify_control(record, authority, contract, **kwargs)


def test_verify_control_passes_and_redacts(control: Any) -> None:
    lane, opt_in, prepared, record = control
    result = _verify(record, prepared)
    assert result.verified is True and result.refusal_code is None
    assert result.absence is not None and result.absence.proves_absence is True
    assert result.authorization == _authorize(prepared)
    assert result.bundle_verdict == ProofBundleVerdict(None, None, result.absence)
    assert evaluate_production_readiness(lane, opt_in, now=NOW).launch_plan == prepared.launch_plan
    rendered = repr(result) + repr(record) + repr(result.authorization) + repr(prepared)
    for marker in (_READY_BRIEF, "attempt-1", record.launch_plan.head, "1" * 64, str(record.launch_plan.cwd)):
        assert marker not in rendered
    assert "grok-cli" not in registered()


def test_control_verification_invariants(control: Any) -> None:
    _, _, prepared, record = control
    passed = _verify(record, prepared)
    refused = ProofBundleVerdict("settled-zero-paid-billing", "missing-proof", None)
    marker = "LEAK_MARKER_7465"
    for kwargs in (
        {"verified": 1},
        {"verified": True, "bundle_verdict": refused, "absence": passed.absence, "authorization": passed.authorization},
        {"verified": True, "bundle_verdict": passed.bundle_verdict, "absence": passed.absence},
        {"verified": True, "bundle_verdict": passed.bundle_verdict, "authorization": passed.authorization},
        {"verified": False, "refusal_code": marker},
        {"verified": False, "refusal_code": "control-proof-refused", "authorization": passed.authorization},
        {"verified": False, "refusal_code": "control-proof-refused", "absence": passed.absence},
    ):
        with pytest.raises(ValueError) as exc_info:
            ControlVerification(**kwargs)
        assert marker not in str(exc_info.value)
    for code in CONTROL_REFUSAL_CODES:
        assert ControlVerification(False, refusal_code=code).verified is False


def _bad(code: str, **changes: Any) -> Any:
    return lambda prepared: (Authority(_authorize(prepared, **changes)), {}, code)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(lambda p: (Authority(None), {}, "qualification-unauthorized"), id="unknown-qualification"),
        pytest.param(lambda p: (object(), {}, "qualification-unauthorized"), id="no-authority"),
        pytest.param(lambda p: (Authority(RuntimeError("x")), {}, "qualification-unauthorized"), id="raising-lookup"),
        pytest.param(_bad("qualification-unauthorized", qualification_id="other"), id="other-qualification"),
        pytest.param(_bad("qualification-unauthorized", login_digest="x"), id="malformed-digest"),
        pytest.param(_bad("qualification-unauthorized", control_head="B"), id="malformed-head"),
        pytest.param(_bad("qualification-unauthorized", expires_at=NOW - 10), id="inverted-window"),
        pytest.param(_bad("qualification-unauthorized", model_params=(("speed", "fast"), ("effort", "high"))), id="unsorted-params"),
        pytest.param(lambda p: (Authority(_authorize(p), revoked=True), {}, "qualification-revoked"), id="revoked"),
        pytest.param(lambda p: (Authority(_authorize(p), revoked=0), {}, "qualification-revoked"), id="falsy-not-false"),
        pytest.param(lambda p: (Authority(_authorize(p), revoked=RuntimeError()), {}, "qualification-revoked"), id="raising-revocation"),
        pytest.param(_bad("qualification-expired", expires_at=NOW), id="expired"),
        pytest.param(_bad("qualification-expired", issued_at=NOW + 1, expires_at=NOW + 5), id="pre-issue"),
        pytest.param(lambda p: (None, {"max_age_seconds": DEFAULT_MAX_AGE_SECONDS + 1}, "invalid-clock"), id="raised-freshness"),
        pytest.param(lambda p: (None, {"now": float("nan")}, "invalid-clock"), id="nan-clock"),
        pytest.param(lambda p: (None, {"approval_policy_id": "other"}, "qualification-scope-mismatch"), id="other-policy"),
        pytest.param(lambda p: (None, {"approval_policy_id": " "}, "invalid-control"), id="blank-policy"),
        pytest.param(_bad("qualification-scope-mismatch", control_head="c" * 40), id="other-head"),
        pytest.param(_bad("qualification-scope-mismatch", control_trusted_base="c" * 40), id="other-base"),
        pytest.param(_bad("qualification-scope-mismatch", control_fixture_digest="c" * 64), id="other-fixture"),
        pytest.param(_bad("qualification-scope-mismatch", control_attempt_id="attempt-2"), id="other-attempt"),
        pytest.param(_bad("qualification-scope-mismatch", account="other"), id="other-account"),
        pytest.param(_bad("qualification-scope-mismatch", model_params=(("effort", "high"),)), id="other-params"),
    ],
)
def test_verify_control_refuses_authority_and_scope(control: Any, case: Any) -> None:
    _, _, prepared, record = control
    authority, kwargs, code = case(prepared)
    result = _verify(record, prepared, authority, **kwargs)
    assert (result.verified, result.refusal_code, result.absence, result.authorization) == (False, code, None, None)


def _swap_attempt(bundle: ProductionProofBundle) -> ProductionProofBundle:
    served = bundle.served_profile
    assert served is not None
    receipt = replace(served.receipts[0], attempt_id="attempt-2")
    return replace(bundle, served_profile=replace(served, attempt_id="attempt-2", receipts=(receipt,)))


@pytest.mark.parametrize(
    ("mutate", "proof", "code"),
    [
        pytest.param(lambda b: _replace_slot(b, "billing", attempt_id="attempt-2"), "settled-zero-paid-billing", "scope-mismatch", id="swapped-bill"),
        pytest.param(lambda b: _replace_slot(b, "private_collection", attempt_id="attempt-2"), "private-collection", "scope-mismatch", id="swapped-collection"),
        pytest.param(_swap_attempt, "settled-zero-paid-billing", "scope-mismatch", id="swapped-served"),
        pytest.param(lambda b: _replace_slot(b, "billing", recorded_at=NOW - 11), "settled-zero-paid-billing", "scope-mismatch", id="pre-launch-bill"),
        pytest.param(lambda b: _replace_slot(b, "private_collection", recorded_at=NOW - 11), "private-collection", "scope-mismatch", id="pre-launch-collection"),
        pytest.param(lambda b: _replace_slot(b, "billing", paid_credit_debit=1), "settled-zero-paid-billing", "billing-not-settled-zero", id="paid-debit"),
        pytest.param(lambda b: _replace_slot(b, "billing", new_charges=1), "settled-zero-paid-billing", "billing-not-settled-zero", id="additional-charges"),
        pytest.param(lambda b: _replace_slot(b, "billing", final=False), "settled-zero-paid-billing", "billing-not-settled-zero", id="unsettled"),
        pytest.param(lambda b: _replace_slot(b, "billing", category="paid"), "settled-zero-paid-billing", "billing-not-settled-zero", id="paid-category"),
        pytest.param(lambda b: _replace_slot(b, "billing", head="c" * 40), "settled-zero-paid-billing", "scope-mismatch", id="relabelled-bill"),
        pytest.param(lambda b: replace(b, private_collection=None), "private-collection", "missing-proof", id="missing-collection"),
        pytest.param(lambda b: _replace_slot(b, "private_collection", archive_sha256="b" * 64), "private-collection", "collection-unverified", id="bad-archive"),
        pytest.param(lambda b: replace(b, one_send_recovery=None), "one-send-recovery", "missing-proof", id="missing-recovery"),
        pytest.param(lambda b: _replace_slot(b, "one_send_recovery", duplicate_send=True), "one-send-recovery", "recovery-unverified", id="duplicate-send"),
        pytest.param(lambda b: _replace_slot(b, "one_send_recovery", reconcile_verified=False), "one-send-recovery", "recovery-unverified", id="unreconciled"),
        pytest.param(lambda b: _replace_slot(b, "one_send_recovery", listing=replace(b.one_send_recovery.listing, truncated=True)), "one-send-recovery", "absence-unproved", id="truncated-listing"),
        pytest.param(lambda b: replace(b, unattended_cancellation=None), "unattended-cancellation", "missing-proof", id="missing-shutdown"),
        pytest.param(lambda b: _replace_slot(b, "unattended_cancellation", unattended_stop_verified=False), "unattended-cancellation", "cancellation-unverified", id="unverified-shutdown"),
        pytest.param(lambda b: _replace_slot(b, "unattended_cancellation", attended_only=True), "unattended-cancellation", "cancellation-unverified", id="attended-only"),
        pytest.param(lambda b: ProductionProofBundle(pilot_report={"pilot": "verified"}), "settled-zero-paid-billing", "pilot-pass-only", id="pilot-report-only"),
        pytest.param(lambda b: {"pilot": "verified"}, "settled-zero-paid-billing", "pilot-pass-only", id="pilot-mapping"),
    ],
)
def test_control_negative_controls_refused(control: Any, mutate: Any, proof: str, code: str) -> None:
    _, _, prepared, record = control
    result = _verify(replace(record, bundle=mutate(record.bundle)), prepared)
    assert (result.verified, result.refusal_code, result.absence, result.authorization) == (
        False, "control-proof-refused", None, None
    )
    assert result.bundle_verdict == ProofBundleVerdict(proof, code, None)


def test_stale_control_refused(control: Any) -> None:
    _, _, prepared, record = control
    authority = Authority(_authorize(prepared, expires_at=NOW + 10 * _BOUND_MAX_AGE))
    result = _verify(record, prepared, authority, now=NOW + _BOUND_MAX_AGE + 1)
    assert result.refusal_code == "control-proof-refused"
    assert result.bundle_verdict == ProofBundleVerdict("settled-zero-paid-billing", "stale-proof", None)


@pytest.mark.parametrize(
    "help_fixtures", [pytest.param(_clap_help(), id="clap"), pytest.param(grok_cli_2_0_25_help(), id="legacy")]
)
def test_real_2_0_25_help_only_refused(control: Any, help_fixtures: Any) -> None:
    lane, opt_in, prepared, record = control
    planned = plan_production_launch(lane, replace(opt_in, help_fixtures=help_fixtures, cli_version="2.0.25"), now=NOW)
    assert isinstance(planned, ReadinessDecision)
    assert (planned.first_missing_proof, planned.refusal_code, planned.launch_plan) == (
        "cli-contract", "contract-unverified", None
    )
    request = CommandRequest(PinRequest("grok-4.7"), frozenset({"grok-4.7"}))
    for evidence, code in ((None, "contract-unverified"), (_safe_reply(), "contract-incompatible")):
        contract = evaluate_versioned_contract(help_fixtures, request, evidence, expected_cli_version="2.0.25")
        result = _verify(record, prepared, contract=contract)
        assert (result.verified, result.refusal_code, result.bundle_verdict) == (False, code, None)


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(lambda r: None, id="none"),
        pytest.param(lambda r: {"qualification_id": QID}, id="mapping"),
        pytest.param(lambda r: replace(r, qualification_id=" "), id="blank-id"),
        pytest.param(lambda r: replace(r, launch_plan=object()), id="not-a-plan"),
    ],
)
def test_malformed_control_refused(control: Any, record: Any) -> None:
    _, _, prepared, valid = control
    assert _verify(record(valid), prepared).refusal_code == "invalid-control"


def test_plan_production_launch_keeps_exact_head_on_published_b(control: Any, git_fixture: CheckoutSpec) -> None:
    lane_a, opt_in_a, prepared_a, record = control
    assert evaluate_production_readiness(lane_a, opt_in_a, now=NOW).allowed is True
    checkout = Path(git_fixture.checkout_dir)
    (checkout / "file").write_text("revision B")
    _git(checkout, "commit", "-am", "revision B")
    _git(checkout, "push")
    head_b = _git(checkout, "rev-parse", "HEAD")
    assert head_b != git_fixture.head

    lane_b = replace(lane_a, commits=(head_b, git_fixture.trusted_base))
    opt_in_b = replace(opt_in_a, checkout=replace(git_fixture, head=head_b))
    prepared_b = plan_production_launch(lane_b, opt_in_b, now=NOW)
    assert isinstance(prepared_b, LaunchPreparation)
    assert (prepared_b.launch_plan.head, prepared_b.launch_plan.trusted_base) == (head_b, git_fixture.trusted_base)

    decision = evaluate_production_readiness(lane_b, opt_in_b, now=NOW)
    assert (decision.allowed, decision.first_missing_proof, decision.refusal_code, decision.launch_plan) == (
        False, "settled-zero-paid-billing", "scope-mismatch", None
    )
    assert _verify(record, prepared_a).verified is True
    result = _verify(replace(record, launch_plan=prepared_b.launch_plan), prepared_a)
    assert result.bundle_verdict == ProofBundleVerdict("settled-zero-paid-billing", "scope-mismatch", None)


def test_launch_preparation_invariants(control: Any) -> None:
    _, _, prepared, _ = control
    incompatible = evaluate_versioned_contract(
        _clap_help(), CommandRequest(PinRequest("grok-4.7"), frozenset({"grok-4.7"})), _safe_reply()
    )
    for kwargs in (
        {"resolved_pin": PinRequest("grok-auto")},
        {"contract_decision": incompatible},
        {"launch_plan": object()},
    ):
        with pytest.raises(ValueError):
            replace(prepared, **kwargs)


def test_qualification_module_is_offline() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    banned_modules = ("subprocess", "socket", "urllib", "http", "requests", "httpx")
    banned_calls = {"open", "exec", "eval", "__import__", "register"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module is not None
            assert not node.module.startswith(banned_modules)
            assert node.module not in {"lib.qa_runners.grok_cli_send", "lib.qa_runners.grok_cli_lifecycle"}
            if node.module.startswith("lib."):
                assert all(not alias.name.startswith("_") for alias in node.names), node.module
        elif isinstance(node, ast.Import):
            assert all(not alias.name.startswith(banned_modules) for alias in node.names)
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            assert name not in banned_calls, name
    assert "grok_cli_qualification" not in (ROOT / "lib/qa_runners/__init__.py").read_text(encoding="utf-8")
