from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lib.qa_runners import Lane, registered
from lib.qa_runners.grok_cli import (
    FIRST_MISSING_PROOF_ORDER,
    READINESS_REFUSAL_CODES,
    BillingProof,
    OneSendRecoveryProof,
    PrivateCollectionProof,
    ProductionOptIn,
    ProductionProofBundle,
    ProofScope,
    ReadinessDecision,
    ServedProfileProof,
    UnattendedCancellationProof,
    evaluate_versioned_contract,
    resolve_pin,
)
from lib.qa_runners.grok_cli_accounts import EXCLUSION_CODES, REASONS, Candidate
from lib.qa_runners.grok_cli_contract import (
    PINNED_CLI_VERSION,
    SAFE_REPLY_METHODS,
    CapabilityEvidence,
    CapabilityMatrix,
    CommandRequest,
    ContractDecision,
    HelpFixtures,
    ListingObservation,
    SafeReplyEvidence,
    WorkerConsumerDecision,
    capability_matrix,
    evaluate_contract,
    grok_cli_2_0_25_help,
    synthetic_compatible_contract_inputs,
)
from lib.qa_runners.grok_cli_help import capability_matrix_from_help
from lib.qa_runners.grok_cli_plan import CheckoutSpec, ChildProfile, LaunchPlan, PinRequest, Refusal
from lib.qa_trial_profiles import ExecutionReceipt
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS
from tests.test_qa_grok_cli_help import CLAP_CLOUD_HELP, CLAP_GET_HELP, CLAP_LIST_HELP, CLAP_SEND_HELP

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "lib/qa_runners/grok_cli.py"
APPROVED = frozenset({"grok-4.7", "grok-auto", "grok-default", "grok-latest", "grok-unknown", "auto", "gpt-5"})
OPERATOR_PIN = PinRequest("grok-4.7", effort="high")


def _lane(model: object = "grok-4.7", model_params: object = ()) -> Lane:
    return Lane(
        lane_id="lane-1",
        brief="secret brief",
        repo="acme/app",
        base_ref="main",
        environment_name="qa",
        model=model,  # type: ignore[arg-type]
        model_params=model_params,  # type: ignore[arg-type]
    )


def _clap_help(version: str = PINNED_CLI_VERSION) -> HelpFixtures:
    return HelpFixtures(
        cli_version=version, cloud=CLAP_CLOUD_HELP, send=CLAP_SEND_HELP, get=CLAP_GET_HELP, list_help=CLAP_LIST_HELP
    )


def _request(pin: PinRequest = PinRequest("grok-4.7"), **flags: frozenset[str]) -> CommandRequest:
    return CommandRequest(pin=pin, approved_models=frozenset({"grok-4.7"}), **flags)


def _safe_reply() -> CapabilityEvidence:
    return CapabilityEvidence(
        cli_version=PINNED_CLI_VERSION,
        safe_reply_interpretation=SafeReplyEvidence(PINNED_CLI_VERSION, True, next(iter(SAFE_REPLY_METHODS))),
    )


@pytest.mark.parametrize(
    ("lane", "operator_pin", "expected"),
    [
        pytest.param(_lane(), None, PinRequest("grok-4.7"), id="project"),
        pytest.param(
            _lane(model_params=(("speed", "fast"), ("effort", "high"))),
            None,
            PinRequest("grok-4.7", effort="high", speed="fast"),
            id="project-params",
        ),
        pytest.param(_lane(), PinRequest("grok-unapproved"), PinRequest("grok-4.7"), id="project-wins"),
        pytest.param(_lane(model=None), OPERATOR_PIN, OPERATOR_PIN, id="operator-fallback"),
    ],
)
def test_resolves_explicit_pin(lane: Lane, operator_pin: object, expected: PinRequest) -> None:
    resolved = resolve_pin(lane, approved_models=APPROVED, operator_pin=operator_pin)
    assert resolved == expected
    assert resolved is not operator_pin


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (None, Refusal("missing-pin", "model")),
        ("", Refusal("missing-pin", "model")),
        ("   ", Refusal("missing-pin", "model")),
        ("auto", Refusal("auto", "model")),
        ("Auto", Refusal("auto", "model")),
        ("default", Refusal("auto", "model")),
        ("latest", Refusal("auto", "model")),
        ("unknown", Refusal("unknown", "model")),
        ("grok-auto", Refusal("auto", "model")),
        ("grok-default", Refusal("auto", "model")),
        ("grok-latest", Refusal("auto", "model")),
        ("grok-unknown", Refusal("unknown", "model")),
        ("gpt-5", Refusal("non-grok", "model")),
        ("claude-opus-5-5", Refusal("non-grok", "model")),
        ("Grok-4.7", Refusal("non-grok", "model")),
        ("grok-4..7", Refusal("unknown", "model")),
        ("grok-4.7 ", Refusal("unknown", "model")),
        ("grok-5", Refusal("unknown", "model")),
        (47, Refusal("missing-pin", "model")),
    ],
)
def test_refuses_model(model: object, expected: Refusal) -> None:
    operator = PinRequest(model)  # type: ignore[arg-type]
    if model is not None:
        assert resolve_pin(_lane(model=model), approved_models=APPROVED, operator_pin=OPERATOR_PIN) == expected
    assert resolve_pin(_lane(model=None), approved_models=APPROVED, operator_pin=operator) == expected


@pytest.mark.parametrize(
    ("model_params", "expected"),
    [
        ([("effort", "high")], Refusal("unrepresentable", "model_params")),
        ((("effort",),), Refusal("unrepresentable", "model_params")),
        ((["effort", "high"],), Refusal("unrepresentable", "model_params")),
        ((("temperature", "1"),), Refusal("unrepresentable", "model_params")),
        (((1, "high"),), Refusal("unrepresentable", "model_params")),
        ((("effort", "high"), ("effort", "low")), Refusal("unrepresentable", "effort")),
        ((("effort", "-high"),), Refusal("unrepresentable", "effort")),
        ((("speed", None),), Refusal("unrepresentable", "speed")),
        ((("speed", "a" * 65),), Refusal("unrepresentable", "speed")),
    ],
)
def test_refuses_project_params(model_params: object, expected: Refusal) -> None:
    lane = _lane(model_params=model_params)
    assert resolve_pin(lane, approved_models=APPROVED, operator_pin=OPERATOR_PIN) == expected


@pytest.mark.parametrize(
    ("lane", "approved", "operator_pin", "expected"),
    [
        pytest.param(object(), APPROVED, OPERATOR_PIN, Refusal("invalid-target", "lane"), id="non-lane"),
        pytest.param(_lane(), "grok-4.7", None, Refusal("invalid-target", "approved_models"), id="str-allowlist"),
        pytest.param(_lane(), {"grok-4.7"}, None, Refusal("invalid-target", "approved_models"), id="set-allowlist"),
        pytest.param(_lane(), frozenset({1}), None, Refusal("invalid-target", "approved_models"), id="non-str-item"),
        pytest.param(_lane(model=None), APPROVED, None, Refusal("missing-pin", "model"), id="no-operator-pin"),
        pytest.param(
            _lane(model=None), APPROVED, "grok-4.7", Refusal("missing-pin", "model"), id="operator-pin-not-pinrequest"
        ),
        pytest.param(
            _lane(model=None, model_params=(("effort", "high"),)),
            APPROVED,
            OPERATOR_PIN,
            Refusal("missing-pin", "model"),
            id="params-without-model-no-fallback",
        ),
        pytest.param(
            _lane(model=None, model_params=[]),
            APPROVED,
            OPERATOR_PIN,
            Refusal("unrepresentable", "model_params"),
            id="malformed-params-without-model-no-fallback",
        ),
        pytest.param(
            _lane(model="auto"), APPROVED, OPERATOR_PIN, Refusal("auto", "model"), id="invalid-project-no-fallback"
        ),
        pytest.param(
            _lane(model=None),
            APPROVED,
            PinRequest("grok-4.7", effort="-x"),
            Refusal("unrepresentable", "effort"),
            id="operator-bad-effort",
        ),
        pytest.param(
            _lane(model=None),
            APPROVED,
            PinRequest("grok-4.7", speed=1),  # type: ignore[arg-type]
            Refusal("unrepresentable", "speed"),
            id="operator-bad-speed",
        ),
    ],
)
def test_refuses_target(lane: object, approved: object, operator_pin: object, expected: Refusal) -> None:
    assert resolve_pin(lane, approved_models=approved, operator_pin=operator_pin) == expected


CLAP_MISSING_REASONS = (
    "incomplete-proof",
    "missing-unattended-stop",
    "unproved-private-input",
    "unproved-safe-reply-interpretation",
    "unsupported-paging",
)


def test_clap_2_0_25_yields_missing_capability_reasons() -> None:
    clap = _clap_help()
    assert evaluate_contract(clap, _request()).reasons == ("ambiguous-help",)

    without_evidence = evaluate_versioned_contract(clap, _request())
    assert without_evidence.status == "unverified"
    assert without_evidence.reasons == CLAP_MISSING_REASONS
    assert without_evidence.matrix == capability_matrix_from_help(clap) == capability_matrix(grok_cli_2_0_25_help())

    decision = evaluate_versioned_contract(clap, _request(), _safe_reply(), expected_cli_version=PINNED_CLI_VERSION)
    assert decision.status == "incompatible"
    assert decision.reasons == ("missing-unattended-stop", "unproved-private-input", "unsupported-paging")
    assert decision.rejected_flags == decision.unsupported_params == ()
    assert decision.launch_authorized is False
    assert decision == evaluate_contract(
        grok_cli_2_0_25_help(), _request(), _safe_reply(), expected_cli_version=PINNED_CLI_VERSION
    )


def test_clap_2_0_25_rejects_requested_effort_speed_and_cursor() -> None:
    request = _request(
        PinRequest("grok-4.7", effort="high", speed="fast"), requested_list_flags=frozenset({"--cursor"})
    )
    decision = evaluate_versioned_contract(_clap_help(), request, _safe_reply())
    assert decision.status == "incompatible"
    assert decision.rejected_flags == ("--cursor", "--effort", "--speed")
    assert decision.unsupported_params == ("effort", "speed")
    assert decision.reasons == (
        "incompatible-requested-flags",
        "missing-unattended-stop",
        "unproved-private-input",
        "unsupported-paging",
        "unsupported-pin-or-param",
    )


def test_legacy_2_0_25_matches_evaluate_contract() -> None:
    legacy = grok_cli_2_0_25_help()
    for evidence in (None, _safe_reply()):
        assert evaluate_versioned_contract(legacy, _request(), evidence) == evaluate_contract(
            legacy, _request(), evidence
        )


@pytest.mark.parametrize(
    "matrix",
    [
        CapabilityMatrix(*(frozenset(),) * 7),
        CapabilityMatrix(
            subcommands=frozenset({"send", "stop"}),
            send_flags=frozenset({"--stdin", "--model", "--effort"}),
            get_flags=frozenset({"--format"}),
            list_flags=frozenset({"--cursor", "--limit"}),
            send_value_flags=frozenset({"--model"}),
            get_value_flags=frozenset(),
            list_value_flags=frozenset({"--limit"}),
        ),
    ],
    ids=["empty-sections", "switch-vs-value"],
)
def test_matrix_round_trips_through_legacy_layout(monkeypatch: pytest.MonkeyPatch, matrix: CapabilityMatrix) -> None:
    from lib.qa_runners import grok_cli

    monkeypatch.setattr(grok_cli, "capability_matrix_from_help", lambda _help: matrix)
    assert evaluate_versioned_contract(_clap_help(), _request()).matrix == matrix


@pytest.mark.parametrize(
    "help_fixtures",
    [
        pytest.param(replace(_clap_help(), send=CLAP_SEND_HELP.split("--format")[0] + "--for"), id="truncated"),
        pytest.param(replace(_clap_help(), send=grok_cli_2_0_25_help().send), id="mixed-layout"),
        pytest.param(replace(_clap_help(), get="\x1b[1m" + CLAP_GET_HELP), id="ansi"),
        pytest.param(replace(_clap_help(), list_help=""), id="empty"),
        pytest.param(replace(_clap_help(), cloud=None), id="non-str"),
    ],
)
def test_malformed_2_0_25_help_stays_unverified(help_fixtures: HelpFixtures) -> None:
    decision = evaluate_versioned_contract(help_fixtures, _request(), _safe_reply())
    assert decision.status == "unverified"
    assert decision.reasons == ("ambiguous-help",)
    assert decision.matrix is None

    checked = evaluate_versioned_contract(
        help_fixtures, _request(PinRequest("grok-auto")), _safe_reply(), expected_cli_version="2.0.26"
    )
    assert checked.reasons == ("ambiguous-help", "unsupported-pin-or-param", "unverified-release")


def test_synthetic_compatible_release_passes_through() -> None:
    inputs = synthetic_compatible_contract_inputs()
    decision = evaluate_versioned_contract(
        inputs.help, inputs.request, inputs.evidence, expected_cli_version=inputs.expected_cli_version
    )
    assert decision.status == "compatible"
    assert decision.reasons == ()
    assert decision.launch_authorized is False


@pytest.mark.parametrize(
    "help_fixtures",
    [
        pytest.param(_clap_help("2.0.26"), id="clap-other-release"),
        pytest.param(_clap_help("0.0.0-synthetic"), id="clap-synthetic"),
        pytest.param(object(), id="non-help"),
    ],
)
def test_other_inputs_stay_unverified(help_fixtures: object) -> None:
    decision = evaluate_versioned_contract(help_fixtures, _request())  # type: ignore[arg-type]
    assert decision.status == "unverified"
    assert "ambiguous-help" in decision.reasons
    assert decision.matrix is None


def test_worker_module_is_offline_and_unregistered() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    banned_calls = {"open", "exec", "eval", "__import__", "register"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0
            if node.module and node.module.startswith("lib."):
                assert all(not alias.name.startswith("_") for alias in node.names), node.module
        elif isinstance(node, ast.Import):
            assert all(alias.name in {"re"} for alias in node.names)
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            assert name not in banned_calls, name
    assert "grok-cli" not in registered()
    assert "grok_cli" not in (ROOT / "lib/qa_runners/__init__.py").read_text(encoding="utf-8")


def _compatible_contract() -> ContractDecision:
    inputs = synthetic_compatible_contract_inputs()
    return evaluate_versioned_contract(
        inputs.help, inputs.request, inputs.evidence, expected_cli_version=inputs.expected_cli_version
    )


def _launch_plan(brief: str = "secret brief", cwd: str = "/tmp/checkout", env_val: str = "secret-env") -> LaunchPlan:
    return LaunchPlan(
        lane=replace(_lane(), brief=brief), account="acct-1", observed_at=100, environment_fingerprint="env-fp",
        cwd=cwd, branch="main", head="a" * 40, trusted_base="b" * 40, env=(("SECRET_TOKEN", env_val),),
    )


def test_readiness_decision_invariants() -> None:
    expected_order = (
        "trusted-opt-in", "explicit-grok-pin", "cli-contract", "revision-and-environment",
        "included-only-protection", "settled-zero-paid-billing", "served-grok-profile",
        "private-collection", "one-send-recovery", "unattended-cancellation",
    )
    assert FIRST_MISSING_PROOF_ORDER == expected_order
    assert READINESS_REFUSAL_CODES == EXCLUSION_CODES | REASONS | {
        "opt-in-disabled", "pilot-pass-only", "invalid-opt-in", "invalid-clock",
        "contract-unverified", "contract-incompatible", "lane-commits-mismatch", "plan-drift",
        "missing-proof", "scope-mismatch", "stale-proof", "billing-not-settled-zero",
        "profile-not-qualified", "collection-unverified", "recovery-unverified",
        "absence-unproved", "cancellation-unverified", "consumer-gate-refused",
    }

    compatible = _compatible_contract()
    incompatible = evaluate_versioned_contract(
        _clap_help(), _request(), _safe_reply(), expected_cli_version=PINNED_CLI_VERSION
    )
    unverified = evaluate_versioned_contract(_clap_help(), _request())
    ready = WorkerConsumerDecision(True, "compatible", ())
    unready = WorkerConsumerDecision(False, "compatible", ("stop-unproved",))
    launch = _launch_plan()
    pin = PinRequest("grok-4.7", effort="high", speed="fast")

    allowed = ReadinessDecision(
        True, resolved_pin=pin, contract_decision=compatible, consumer_decision=ready, launch_plan=launch
    )
    assert allowed.allowed and allowed.launch_plan is launch
    for proof in FIRST_MISSING_PROOF_ORDER:
        refused = ReadinessDecision(
            False, first_missing_proof=proof, refusal_code="missing-proof", contract_decision=unverified
        )
        assert not refused.allowed and refused.first_missing_proof == proof and refused.launch_plan is None
    for code in READINESS_REFUSAL_CODES:
        refused = ReadinessDecision(
            False, first_missing_proof="trusted-opt-in", refusal_code=code,
            resolved_pin=pin, contract_decision=incompatible, consumer_decision=unready,
        )
        assert not refused.allowed and refused.refusal_code == code

    class _StrSub(str):
        pass

    class _PinSub(PinRequest):
        pass

    class _ContractSub(ContractDecision):
        pass

    class _ConsumerSub(WorkerConsumerDecision):
        pass

    class _PlanSub(LaunchPlan):
        pass

    marker = "LEAK_MARKER_VALUE"
    unhashable: Any = [marker]
    base_allowed: dict[str, Any] = dict(
        allowed=True, resolved_pin=pin, contract_decision=compatible, consumer_decision=ready, launch_plan=launch
    )
    base_refused: dict[str, Any] = dict(
        allowed=False, first_missing_proof="trusted-opt-in", refusal_code="missing-proof"
    )
    bad_cases: list[dict[str, Any]] = [
        {**base_allowed, "allowed": 1},
        {**base_allowed, "allowed": marker},
        {**base_allowed, "first_missing_proof": "trusted-opt-in"},
        {**base_allowed, "refusal_code": "missing-proof"},
        {**base_allowed, "resolved_pin": None},
        {**base_allowed, "resolved_pin": marker},
        {**base_allowed, "resolved_pin": PinRequest(marker)},
        {**base_allowed, "resolved_pin": PinRequest("grok-auto")},
        {**base_allowed, "resolved_pin": PinRequest(_StrSub("grok-4.7"))},
        {**base_allowed, "resolved_pin": PinRequest("grok-4.7", effort=f"/{marker}")},
        {**base_allowed, "resolved_pin": PinRequest("grok-4.7", speed=f"/{marker}")},
        {**base_allowed, "resolved_pin": PinRequest(unhashable)},
        {**base_allowed, "resolved_pin": _PinSub("grok-4.7")},
        {**base_allowed, "contract_decision": None},
        {**base_allowed, "contract_decision": incompatible},
        {**base_allowed, "contract_decision": unverified},
        {**base_allowed, "contract_decision": marker},
        {**base_allowed, "contract_decision": _ContractSub((), (), (), compatible.matrix)},
        {**base_allowed, "consumer_decision": None},
        {**base_allowed, "consumer_decision": unready},
        {**base_allowed, "consumer_decision": marker},
        {**base_allowed, "consumer_decision": _ConsumerSub(True, "compatible", ())},
        {**base_allowed, "launch_plan": None},
        {**base_allowed, "launch_plan": marker},
        {**base_allowed, "launch_plan": _PlanSub(**launch.__dict__)},
        {**base_refused, "first_missing_proof": None},
        {**base_refused, "first_missing_proof": marker},
        {**base_refused, "first_missing_proof": _StrSub("trusted-opt-in")},
        {**base_refused, "first_missing_proof": unhashable},
        {**base_refused, "refusal_code": None},
        {**base_refused, "refusal_code": marker},
        {**base_refused, "refusal_code": _StrSub("missing-proof")},
        {**base_refused, "refusal_code": unhashable},
        {**base_refused, "launch_plan": launch},
        {**base_refused, "launch_plan": marker},
        {**base_refused, "resolved_pin": PinRequest(marker)},
        {**base_refused, "contract_decision": marker},
        {**base_refused, "consumer_decision": marker},
    ]
    for kwargs in bad_cases:
        with pytest.raises(ValueError) as exc_info:
            ReadinessDecision(**kwargs)
        assert marker not in str(exc_info.value)


def test_readiness_decision_is_redacted() -> None:
    markers = (
        "BRIEF_MARKER_99", "/secret/checkout/path_99", "/secret/home/path_99",
        "ENV_SECRET_VAL_99", "HELP_TEXT_MARKER_99", "PILOT_REPORT_MARKER_99", "PROOF_SECRET_MARKER_99",
    )
    launch = _launch_plan(brief=markers[0], cwd=markers[1], env_val=markers[3])
    billing = BillingProof(markers[6], "a" * 40, "env-fp", 100, True, "included", 0, 0)
    served = ServedProfileProof(
        "acct-1", "a" * 40, "env-fp", 100, markers[6], 90,
        (ExecutionReceipt("s", markers[6], "cursor-cloud", "env-fp", "grok-4.7", None, 95.0),),
    )
    collection = PrivateCollectionProof(markers[6], "a" * 40, "env-fp", 100, "0" * 64, "0" * 64, True, True)
    recovery = OneSendRecoveryProof(
        "acct-1", "a" * 40, "env-fp", 100, False, False, True,
        ListingObservation(limit=markers[6], status_filter=None, truncated=False, paged=True, exhausted=True),
    )
    cancellation = UnattendedCancellationProof(markers[6], "a" * 40, "env-fp", 100, True, True, False)
    bundle = ProductionProofBundle(
        billing, served, collection, recovery, cancellation, {"verdict": "PASS", "note": markers[5]}
    )
    opt_in = ProductionOptIn(
        enabled=True, approved_models=frozenset({"grok-4.7"}), cli_version=PINNED_CLI_VERSION,
        help_fixtures=HelpFixtures(PINNED_CLI_VERSION, markers[4], markers[4], markers[4], markers[4]),
        candidates=(Candidate("acct-1", ChildProfile(markers[2], f"{markers[2]}/grok"), {"secret": markers[3]}),),
        checkout=CheckoutSpec(markers[1], "b" * 40, "a" * 40, "qa"),
        environ={"API_TOKEN": markers[3]}, evidence=None, states=None,
        operator_pin=PinRequest("grok-4.7"), proof_bundle=bundle,
    )
    assert opt_in.max_age_seconds == DEFAULT_MAX_AGE_SECONDS and opt_in.capability_evidence is None
    assert ProductionProofBundle() == ProductionProofBundle(None, None, None, None, None, None)
    assert isinstance(billing, ProofScope)

    compatible = _compatible_contract()
    allowed = ReadinessDecision(
        True, resolved_pin=PinRequest("grok-4.7"), contract_decision=compatible,
        consumer_decision=WorkerConsumerDecision(True, "compatible", ()), launch_plan=launch,
    )
    refused = ReadinessDecision(
        False, first_missing_proof="settled-zero-paid-billing", refusal_code="pilot-pass-only",
        resolved_pin=PinRequest("grok-4.7"), contract_decision=compatible,
    )
    for obj in (allowed, refused, opt_in, bundle, billing, served, collection, recovery, cancellation):
        rendered = repr(obj)
        assert all(marker not in rendered for marker in markers)
    assert "allowed=True" in repr(allowed) and "grok-4.7" in repr(allowed)
    assert "pilot-pass-only" in repr(refused) and "settled-zero-paid-billing" in repr(refused)
