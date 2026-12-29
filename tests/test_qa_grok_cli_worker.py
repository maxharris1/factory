from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lib import cli, lane_limit, qa_runners
from lib.commands import qa as qa_command
from lib.machines_yml import Account, Device, MachinesConfig
from lib.qa_cloud import QaWorker
from lib.qa_runners import AgentInfo, Lane, Launched, LaunchFailed, RunnerOutage, registered, submission_uncertain
from lib.qa_runners.grok_cli import (
    FIRST_MISSING_PROOF_ORDER,
    READINESS_REFUSAL_CODES,
    TRANSPORT_REFUSAL_CODES,
    TRANSPORT_STATES,
    BillingProof,
    GrokCliTransport,
    OneSendRecoveryProof,
    PrivateCollectionProof,
    ProductionOptIn,
    ProductionProofBundle,
    ProofBundleVerdict,
    ProofScope,
    ReadinessDecision,
    SavedAttempt,
    ServedProfileProof,
    TransportStatus,
    UnattendedCancellationProof,
    evaluate_production_readiness,
    evaluate_versioned_contract,
    resolve_pin,
    verify_proof_bundle,
)
from lib.qa_runners import cursor_cloud, grok_cli, grok_cli_observer, grok_cli_send
from lib.qa_runners.cursor_cloud import CursorCloudRunner
from lib.qa_runners.grok_cli_accounts import (
    EXCLUSION_CODES, REASONS, Candidate, LoginBinding, LoginEvidence, ProfileKey, Selection, login_digest,
    measure_profile,
)
from lib.qa_runners.grok_cli_contract import (
    PINNED_CLI_VERSION,
    SAFE_REPLY_METHODS,
    SYNTHETIC_COMPATIBLE_CLI_VERSION,
    AbsenceDecision,
    CapabilityEvidence,
    CapabilityMatrix,
    CommandRequest,
    ContractDecision,
    HelpFixtures,
    ListingObservation,
    PagingEvidence,
    PrivateDeliveryEvidence,
    RemoteTerminalEvidence,
    SafeReplyEvidence,
    WorkerConsumerDecision,
    capability_matrix,
    evaluate_contract,
    grok_cli_2_0_25_help,
    synthetic_compatible_contract_inputs,
)
from lib.qa_runners.grok_cli_help import capability_matrix_from_help
from lib.qa_runners.grok_cli_lifecycle import (
    AttendedStopReceipt, BoundRun, GrokCliLifecycle, PersistedRunState, RequestedProfile,
)
from lib.qa_runners.grok_cli_plan import PROVIDER, CheckoutSpec, ChildProfile, LaunchPlan, PinRequest, Refusal
from lib.qa_runners.grok_cli_qualification import (
    CONTROL_REFUSAL_CODES,
    ControlAuthorization,
    ControlRecord,
    RevisionControl,
    control_fixture_digest,
    help_digest,
)
from lib.qa_runners.grok_cli_records import AttemptBinding, DownstreamClaims, SyntheticRunBinding, TrustedProfile
from lib.qa_runners.grok_cli_send import GrokCliSender
from lib.qa_evidence import MANIFEST_NAME, lane_dir
from lib.qa_lane_progress import Attempt, Milestone
from lib.qa_storage import BUNDLE_NAME, RESULT_NAME, lane_prefix
from lib.qa_trial_profiles import ExecutionReceipt, environment_fingerprint
from lib.qa_runners.pool import AccountState
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS
from lib.queue import JobRequest, SQLiteJobQueue
from tests import test_qa_cloud
from tests.qa_support import REPO, receipts_bundle
from tests.test_qa_cloud import Lab
from tests.test_qa_grok_cli_accounts import Evidence, _candidate, _reader
from tests.test_qa_grok_cli_help import CLAP_CLOUD_HELP, CLAP_GET_HELP, CLAP_LIST_HELP, CLAP_SEND_HELP
from tests.test_qa_grok_cli_lifecycle import (
    CANCEL_HELP, STOP_HELP, _argvs, _item, _j, _make_lifecycle, _page, _raw, _stop_scenario,
)
from tests.test_qa_grok_cli_observer import BOUND as _SEPARATE_BOUND
from tests.test_qa_grok_cli_observer import _reader as _bound_reader
from tests.test_qa_grok_cli_plan import ACCOUNT, NOW, _git, _proof, _row
from tests.test_qa_grok_cli_plan import git_fixture as git_fixture
from tests.test_qa_grok_cli_plan import profile_fixture as profile_fixture
from tests.test_qa_grok_cli_records import BINDING as _SEPARATE_BINDING
from tests.test_qa_grok_cli_records import BC_ID, GET, LIST, PROFILE, SESSION_ID, WORKFLOW_ID
from tests.test_qa_grok_cli_send import _config, _FakeCli, _match_record, _plan
from tests.test_qa_grok_cli_send import fake_cli as fake_cli
from tests.test_qa_grok_cli_send import git_calls as git_calls
from tests.test_qa_grok_cli_send import work_root as work_root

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


MALFORMED_2_0_25_HELP = [
    pytest.param(replace(_clap_help(), send=CLAP_SEND_HELP.split("--format")[0] + "--for"), id="truncated"),
    pytest.param(replace(_clap_help(), send=grok_cli_2_0_25_help().send), id="mixed-layout"),
    pytest.param(replace(_clap_help(), get="\x1b[1m" + CLAP_GET_HELP), id="ansi"),
    pytest.param(replace(_clap_help(), list_help=""), id="empty"),
    pytest.param(replace(_clap_help(), cloud=None), id="non-str"),
]


@pytest.mark.parametrize("help_fixtures", MALFORMED_2_0_25_HELP)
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


_BOUND_NOW = 100
_BOUND_MAX_AGE = 100
_BOUND_FP = environment_fingerprint("grok-cli", "qa")
_BOUND_SLOTS: tuple[tuple[str, str], ...] = (
    ("settled-zero-paid-billing", "billing"),
    ("served-grok-profile", "served_profile"),
    ("private-collection", "private_collection"),
    ("one-send-recovery", "one_send_recovery"),
    ("unattended-cancellation", "unattended_cancellation"),
)


def _bound_plan(model: object = "grok-4.7", model_params: object = ()) -> LaunchPlan:
    return LaunchPlan(
        lane=_lane(model=model, model_params=model_params), account="acct-1", observed_at=_BOUND_NOW,
        environment_fingerprint=_BOUND_FP, cwd="/tmp/checkout", branch="main", head="a" * 40,
        trusted_base="b" * 40, env=(("PATH", "/usr/bin:/bin"),),
    )


def _bound_bundle(
    plan: LaunchPlan | None = None,
    *,
    receipt_source: str = "provider",
    receipt_effort: str | None = None,
    pilot_report: object = None,
    now: int = _BOUND_NOW,
) -> ProductionProofBundle:
    t = plan or _bound_plan()
    fp, digest = t.environment_fingerprint, "a" * 64
    receipt = ExecutionReceipt(receipt_source, "attempt-1", "cursor-cloud", fp, t.lane.model, receipt_effort, now - 5)
    return ProductionProofBundle(
        billing=BillingProof(t.account, t.head, fp, now, True, "included", 0, 0, attempt_id="attempt-1"),
        served_profile=ServedProfileProof(t.account, t.head, fp, now, "attempt-1", now - 10, (receipt,)),
        private_collection=PrivateCollectionProof(
            t.account, t.head, fp, now, digest, digest, True, True, attempt_id="attempt-1",
        ),
        one_send_recovery=OneSendRecoveryProof(
            t.account, t.head, fp, now, False, False, True,
            ListingObservation(limit=None, status_filter=None, truncated=False, paged=True, exhausted=True),
        ),
        unattended_cancellation=UnattendedCancellationProof(t.account, t.head, fp, now, True, True, False),
        pilot_report=pilot_report,
    )


def _replace_slot(bundle: ProductionProofBundle, slot: str, **changes: Any) -> ProductionProofBundle:
    return replace(bundle, **{slot: replace(getattr(bundle, slot), **changes)})


@pytest.mark.parametrize(
    ("model_params", "receipt_source", "receipt_effort"),
    [
        pytest.param((), "provider", None, id="unpinned"),
        pytest.param((("speed", "fast"), ("effort", "high")), "independent", "effort=high,speed=fast", id="pinned"),
    ],
)
def test_proof_bundle_passes_bound_baseline(
    model_params: tuple[tuple[str, str], ...], receipt_source: str, receipt_effort: str | None
) -> None:
    plan = _bound_plan(model_params=model_params)
    bundle = _bound_bundle(plan, receipt_source=receipt_source, receipt_effort=receipt_effort)
    verdict = verify_proof_bundle(bundle, plan, _compatible_contract(), now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE)
    assert verdict == ProofBundleVerdict(None, None, AbsenceDecision(True, ()))
    assert verdict.absence is not None and verdict.absence.proves_absence is True and verdict.absence.launch_authorized is False


@pytest.mark.parametrize(("name", "slot"), [_BOUND_SLOTS[0], _BOUND_SLOTS[2]])
@pytest.mark.parametrize("other", [None, "", " ", 1, "other-control"])
def test_included_bill_and_archive_must_name_executed_control(name, slot, other):
    plan = _bound_plan()
    bundle = _replace_slot(_bound_bundle(plan), slot, attempt_id=other)
    verdict = verify_proof_bundle(bundle, plan, _compatible_contract(), now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE)
    assert verdict == ProofBundleVerdict(name, "scope-mismatch", None)
    assert "other-control" not in repr(verdict) + repr(bundle)


@pytest.mark.parametrize(("name", "slot"), [_BOUND_SLOTS[0], _BOUND_SLOTS[2]])
def test_fresh_proof_before_launch_is_not_evidence_for_this_attempt(name, slot):
    plan = _bound_plan()
    bundle = _replace_slot(_bound_bundle(plan), slot, recorded_at=_BOUND_NOW - 11)
    verdict = verify_proof_bundle(bundle, plan, _compatible_contract(), now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE)
    assert verdict == ProofBundleVerdict(name, "scope-mismatch", None)


def test_same_commit_simultaneous_controls_cannot_share_included_billing():
    plan = _bound_plan()
    bundle = _bound_bundle(plan)
    first = bundle.served_profile
    receipt = replace(first.receipts[0], attempt_id="attempt-2")
    second = replace(first, attempt_id="attempt-2", receipts=(receipt,))
    bundle = replace(bundle, served_profile=second)

    def verify():
        return verify_proof_bundle(bundle, plan, _compatible_contract(), now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE)

    assert verify() == ProofBundleVerdict("settled-zero-paid-billing", "scope-mismatch", None)
    bundle = _replace_slot(bundle, "billing", attempt_id="attempt-2")
    assert verify() == ProofBundleVerdict("private-collection", "scope-mismatch", None)
    bundle = _replace_slot(bundle, "private_collection", attempt_id="attempt-2")
    assert verify().first_missing_proof is None
    bundle = _replace_slot(bundle, "billing", new_charges=1)
    assert verify() == ProofBundleVerdict("settled-zero-paid-billing", "billing-not-settled-zero", None)


def test_proof_bundle_pass_ignores_pilot_report() -> None:
    plan = _bound_plan()
    bundle = _bound_bundle(plan, pilot_report={"pilot": "verified", "note": "PILOT_SECRET_MARKER"})
    verdict = verify_proof_bundle(bundle, plan, _compatible_contract(), now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE)
    assert verdict.first_missing_proof is None and verdict.refusal_code is None
    assert verdict.absence is not None and verdict.absence.proves_absence is True
    assert "PILOT_SECRET_MARKER" not in repr(verdict)


@pytest.mark.parametrize(("proof_name", "slot"), _BOUND_SLOTS)
@pytest.mark.parametrize("field_name", ("account", "head", "environment_fingerprint"))
def test_proof_bundle_scope_mismatch(proof_name: str, slot: str, field_name: str) -> None:
    plan = _bound_plan()
    corrupted = _replace_slot(_bound_bundle(plan), slot, **{field_name: "wrong-" + field_name})
    verdict = verify_proof_bundle(corrupted, plan, _compatible_contract(), now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE)
    assert verdict == ProofBundleVerdict(proof_name, "scope-mismatch", None)


@pytest.mark.parametrize(("proof_name", "slot"), _BOUND_SLOTS)
@pytest.mark.parametrize(
    "recorded_at",
    [
        pytest.param(_BOUND_NOW - _BOUND_MAX_AGE - 1, id="expired"),
        pytest.param(_BOUND_NOW + 1, id="future"),
        pytest.param(float(_BOUND_NOW), id="float"),
        pytest.param(True, id="bool"),
    ],
)
def test_proof_bundle_stale(proof_name: str, slot: str, recorded_at: object) -> None:
    plan = _bound_plan()
    corrupted = _replace_slot(_bound_bundle(plan), slot, recorded_at=recorded_at)
    verdict = verify_proof_bundle(corrupted, plan, _compatible_contract(), now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE)
    assert verdict == ProofBundleVerdict(proof_name, "stale-proof", None)


def _corrupt_receipt(bundle: ProductionProofBundle, **changes: Any) -> ProductionProofBundle:
    assert bundle.served_profile is not None
    return _replace_slot(bundle, "served_profile", receipts=(replace(bundle.served_profile.receipts[0], **changes),))


@pytest.mark.parametrize(
    ("mutator", "expected_proof", "expected_code"),
    [
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "billing", paid_credit_debit=1), c), "settled-zero-paid-billing", "billing-not-settled-zero", id="billing-debit"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "billing", paid_credit_debit=False), c), "settled-zero-paid-billing", "billing-not-settled-zero", id="billing-bool-debit"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "billing", new_charges=1), c), "settled-zero-paid-billing", "billing-not-settled-zero", id="billing-charges"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "billing", final=False), c), "settled-zero-paid-billing", "billing-not-settled-zero", id="billing-not-final"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "billing", category="paid"), c), "settled-zero-paid-billing", "billing-not-settled-zero", id="billing-category"),
        pytest.param(lambda p, b, c: ((np := _bound_plan(model="gpt-5")), _bound_bundle(np), c), "served-grok-profile", "profile-not-qualified", id="served-non-grok-plan"),
        pytest.param(lambda p, b, c: (p, _corrupt_receipt(b, model="grok-4.6"), c), "served-grok-profile", "profile-not-qualified", id="served-wrong-model"),
        pytest.param(lambda p, b, c: (p, _corrupt_receipt(b, environment_fingerprint=environment_fingerprint("cursor-cloud", "qa")), c), "served-grok-profile", "profile-not-qualified", id="served-cursor-fp"),
        pytest.param(lambda p, b, c: ((np := _bound_plan(model_params=(("effort", "high"), ("speed", "fast")))), _bound_bundle(np, receipt_source="provider", receipt_effort="effort=high,speed=fast"), c), "served-grok-profile", "profile-not-qualified", id="served-pinned-provider-only"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "served_profile", receipts=()), c), "served-grok-profile", "profile-not-qualified", id="served-empty-receipts"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "private_collection", retained_archive_sha256="b" * 64), c), "private-collection", "collection-unverified", id="collection-mismatch"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "private_collection", archive_sha256="A" * 64, retained_archive_sha256="A" * 64), c), "private-collection", "collection-unverified", id="collection-uppercase-hex"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "private_collection", summary_verified=False), c), "private-collection", "collection-unverified", id="collection-summary"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "private_collection", private_export_verified=False), c), "private-collection", "collection-unverified", id="collection-private-export"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "one_send_recovery", duplicate_send=True), c), "one-send-recovery", "recovery-unverified", id="recovery-duplicate"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "one_send_recovery", auto_retry=True), c), "one-send-recovery", "recovery-unverified", id="recovery-auto-retry"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "one_send_recovery", reconcile_verified=False), c), "one-send-recovery", "recovery-unverified", id="recovery-reconcile"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "one_send_recovery", listing=replace(b.one_send_recovery.listing, truncated=True)), c), "one-send-recovery", "absence-unproved", id="recovery-truncated"),
        pytest.param(lambda p, b, c: (p, b, evaluate_versioned_contract(_clap_help(), _request(), _safe_reply(), expected_cli_version=PINNED_CLI_VERSION)), "one-send-recovery", "absence-unproved", id="recovery-2-0-25-contract"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "unattended_cancellation", unattended_stop_verified=False), c), "unattended-cancellation", "cancellation-unverified", id="cancel-stop-unverified"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "unattended_cancellation", remote_terminal_confirmed=False), c), "unattended-cancellation", "cancellation-unverified", id="cancel-remote-unconfirmed"),
        pytest.param(lambda p, b, c: (p, _replace_slot(b, "unattended_cancellation", attended_only=True), c), "unattended-cancellation", "cancellation-unverified", id="cancel-attended-only"),
    ],
)
def test_proof_bundle_domain_corruption(mutator: Any, expected_proof: str, expected_code: str) -> None:
    plan = _bound_plan()
    plan, bundle, contract = mutator(plan, _bound_bundle(plan), _compatible_contract())
    verdict = verify_proof_bundle(bundle, plan, contract, now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE)
    assert verdict == ProofBundleVerdict(expected_proof, expected_code, None)


def test_proof_bundle_follows_first_missing_order() -> None:
    plan = _bound_plan()
    full = _bound_bundle(plan)
    contract = _compatible_contract()
    assert tuple(name for name, _ in _BOUND_SLOTS) == FIRST_MISSING_PROOF_ORDER[5:]

    for idx, (proof_name, slot) in enumerate(_BOUND_SLOTS):
        single_missing = replace(full, **{slot: None})
        assert verify_proof_bundle(
            single_missing, plan, contract, now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE
        ) == ProofBundleVerdict(proof_name, "missing-proof", None)

        tail_missing = replace(full, **{later_slot: None for _, later_slot in _BOUND_SLOTS[idx:]})
        assert verify_proof_bundle(
            tail_missing, plan, contract, now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE
        ) == ProofBundleVerdict(proof_name, "missing-proof", None)

    wrong_slot: dict[str, Any] = {"served_profile": full.billing}
    wrong_class = replace(full, **wrong_slot)
    assert verify_proof_bundle(
        wrong_class, plan, contract, now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE
    ) == ProofBundleVerdict("served-grok-profile", "missing-proof", None)


@pytest.mark.parametrize(
    ("bundle", "expected_code"),
    [
        pytest.param(ProductionProofBundle(pilot_report={"pilot": "verified"}), "pilot-pass-only", id="empty-with-pilot"),
        pytest.param(
            {"transport": "direct-cli", "pilot": "verified", "automatic_cutover": "blocked"},
            "pilot-pass-only",
            id="audit-direct-mapping",
        ),
        pytest.param(None, "missing-proof", id="none"),
        pytest.param(ProductionProofBundle(), "missing-proof", id="empty-no-pilot"),
        pytest.param({"transport": "direct-cli"}, "missing-proof", id="mapping-without-pilot"),
    ],
)
def test_proof_bundle_pilot_report_only_refuses(bundle: object, expected_code: str) -> None:
    verdict = verify_proof_bundle(
        bundle, _bound_plan(), _compatible_contract(), now=_BOUND_NOW, max_age_seconds=_BOUND_MAX_AGE
    )
    assert verdict == ProofBundleVerdict("settled-zero-paid-billing", expected_code, None)


@pytest.mark.parametrize(
    ("now", "max_age_seconds", "plan_override", "expected_code"),
    [
        pytest.param(True, _BOUND_MAX_AGE, None, "invalid-clock", id="bool-now"),
        pytest.param(float("nan"), _BOUND_MAX_AGE, None, "invalid-clock", id="nan-now"),
        pytest.param(float("inf"), _BOUND_MAX_AGE, None, "invalid-clock", id="inf-now"),
        pytest.param(_BOUND_NOW, False, None, "invalid-clock", id="bool-max-age"),
        pytest.param(_BOUND_NOW, -1, None, "invalid-clock", id="negative-max-age"),
        pytest.param(_BOUND_NOW, float("nan"), None, "invalid-clock", id="nan-max-age"),
        pytest.param(_BOUND_NOW, _BOUND_MAX_AGE, "not-a-plan", "scope-mismatch", id="non-launch-plan"),
    ],
)
def test_proof_bundle_refuses_invalid_clock_and_plan(
    now: object, max_age_seconds: object, plan_override: object, expected_code: str
) -> None:
    plan = _bound_plan()
    bundle = _bound_bundle(plan)
    target_plan = plan if plan_override is None else plan_override
    verdict = verify_proof_bundle(
        bundle, target_plan, _compatible_contract(), now=now, max_age_seconds=max_age_seconds
    )
    assert verdict == ProofBundleVerdict("settled-zero-paid-billing", expected_code, None)


def test_proof_bundle_verdict_invariants() -> None:
    class _StrSub(str):
        pass

    class _AbsenceSub(AbsenceDecision):
        pass

    passed_absence = AbsenceDecision(True, ())
    failed_absence = AbsenceDecision(False, ("truncated-listing",))
    assert ProofBundleVerdict(None, None, passed_absence).absence is passed_absence
    assert ProofBundleVerdict("settled-zero-paid-billing", "missing-proof", None).absence is None

    marker = "VERDICT_LEAK_MARKER"
    bad_cases: list[tuple[Any, Any, Any]] = [
        (None, None, None),
        (None, None, failed_absence),
        (None, None, _AbsenceSub(True, ())),
        (None, None, marker),
        ("settled-zero-paid-billing", None, None),
        (None, "missing-proof", None),
        ("trusted-opt-in", "missing-proof", None),
        (_StrSub("settled-zero-paid-billing"), "missing-proof", None),
        ("settled-zero-paid-billing", _StrSub("missing-proof"), None),
        ("settled-zero-paid-billing", marker, None),
        ([marker], "missing-proof", None),
        ("settled-zero-paid-billing", "missing-proof", passed_absence),
    ]
    for args in bad_cases:
        with pytest.raises(ValueError) as exc_info:
            ProofBundleVerdict(*args)
        assert marker not in str(exc_info.value)


_READY_FP = environment_fingerprint("grok-cli", "factory-qa")
_READY_BRIEF = "READINESS_BRIEF_MARKER_7439"
_PINNED_PARAMS = (("effort", "high"), ("speed", "fast"))


@pytest.fixture
def ready(tmp_path: Path, git_fixture: CheckoutSpec) -> Any:
    def build(
        model: str | None = "grok-4.7",
        model_params: tuple[tuple[str, str], ...] = (),
        *,
        operator_pin: PinRequest | None = None,
        proof: dict[str, object] | None = None,
    ) -> tuple[Lane, ProductionOptIn]:
        lane = Lane(
            lane_id="lane-7439", brief=_READY_BRIEF, repo="maxharris1/factory", base_ref="main",
            environment_name="factory-qa", model=model,
            commits=(git_fixture.head, git_fixture.trusted_base), model_params=model_params,
        )
        pin = resolve_pin(lane, approved_models=frozenset({"grok-4.7"}), operator_pin=operator_pin)
        assert isinstance(pin, PinRequest)
        inputs = synthetic_compatible_contract_inputs(pin=pin)
        candidate = _candidate(tmp_path / "account", ACCOUNT)
        if proof is not None:
            candidate = replace(candidate, proof=proof)
        evidence = Evidence()
        evidence.enroll(candidate, "login-7439")
        params = tuple(sorted((name, value) for name, value in (("effort", pin.effort), ("speed", pin.speed)) if value))
        scope = replace(
            _bound_plan(model_params=params), account=ACCOUNT, head=git_fixture.head, environment_fingerprint=_READY_FP
        )
        receipt_effort = ",".join(f"{name}={value}" for name, value in params) or None
        bundle = _bound_bundle(
            scope, receipt_source="independent" if params else "provider", receipt_effort=receipt_effort, now=NOW
        )
        opt_in = ProductionOptIn(
            enabled=True, approved_models=frozenset({"grok-4.7"}), cli_version=inputs.expected_cli_version,
            help_fixtures=inputs.help, candidates=(candidate,), checkout=git_fixture, environ={},
            evidence=evidence, states=_reader(**{ACCOUNT: AccountState()}), operator_pin=operator_pin,
            capability_evidence=inputs.evidence, proof_bundle=bundle, max_age_seconds=_BOUND_MAX_AGE,
        )
        return lane, opt_in

    return build


def _account_lifecycle(
    tmp_path: Path, scenario: dict[str, Any], work_root: Path
) -> tuple[GrokCliLifecycle, Path, Path]:
    """Build a lifecycle that runs in the profile of the account that ``ready`` enrolls."""
    home, grok_home = tmp_path / "account/home", tmp_path / "account/grok"
    lifecycle, log, _ = _make_lifecycle(
        tmp_path, scenario, bind=False, work_root=work_root, extra_env={"GROK_HOME": str(grok_home)}
    )
    return GrokCliLifecycle(replace(lifecycle._config, home=home)), log, home


def _refusal(decision: ReadinessDecision) -> tuple[bool, str | None, str | None]:
    assert decision.launch_plan is None
    return decision.allowed, decision.first_missing_proof, decision.refusal_code


@pytest.mark.parametrize(
    ("model", "model_params", "operator_pin", "expected_pin"),
    [
        pytest.param("grok-4.7", _PINNED_PARAMS, None, PinRequest("grok-4.7", "high", "fast"), id="project-pin"),
        pytest.param(
            "grok-4.7", _PINNED_PARAMS[::-1], None, PinRequest("grok-4.7", "high", "fast"), id="project-pin-reversed"
        ),
        pytest.param(None, (), OPERATOR_PIN, OPERATOR_PIN, id="operator-pin-for-null-model"),
        pytest.param("grok-4.7", (), None, PinRequest("grok-4.7"), id="bare-pin"),
    ],
)
def test_readiness_allows_synthetic_baseline(
    ready: Any, git_fixture: CheckoutSpec, model: str | None, model_params: Any, operator_pin: Any, expected_pin: Any
) -> None:
    lane, opt_in = ready(model, model_params, operator_pin=operator_pin)
    decision = evaluate_production_readiness(lane, opt_in, now=NOW)
    assert decision.allowed is True and decision.first_missing_proof is None and decision.refusal_code is None
    assert decision.resolved_pin == expected_pin
    assert decision.launch_plan is not None
    assert decision.launch_plan.account == ACCOUNT
    assert decision.launch_plan.head == git_fixture.head
    assert decision.launch_plan.environment_fingerprint == _READY_FP
    assert decision.launch_plan.lane.model == "grok-4.7"
    assert decision.consumer_decision == WorkerConsumerDecision(True, "compatible", ())
    assert decision.contract_decision is not None and decision.contract_decision.launch_authorized is False
    assert decision.consumer_decision.launch_authorized is False
    assert "grok-cli" not in registered()


@pytest.mark.parametrize(
    ("mutate", "now", "expected_code"),
    [
        pytest.param(lambda o: replace(o, enabled=False), NOW, "opt-in-disabled", id="disabled"),
        pytest.param(lambda o: replace(o, enabled=1), NOW, "opt-in-disabled", id="truthy-not-true"),
        pytest.param(lambda o: object(), NOW, "invalid-opt-in", id="not-an-opt-in"),
        pytest.param(lambda o: {"enabled": True}, NOW, "invalid-opt-in", id="mapping-opt-in"),
        pytest.param(lambda o: replace(o, candidates=iter(o.candidates)), NOW, "invalid-opt-in", id="candidates"),
        pytest.param(lambda o: replace(o, environ="PATH=/bin"), NOW, "invalid-opt-in", id="environ"),
        pytest.param(lambda o: replace(o, cli_version=None), NOW, "invalid-opt-in", id="cli-version"),
        pytest.param(lambda o: o, True, "invalid-clock", id="bool-now"),
        pytest.param(lambda o: o, float("nan"), "invalid-clock", id="nan-now"),
        pytest.param(lambda o: o, -1, "invalid-clock", id="negative-now"),
        pytest.param(lambda o: o, "100", "invalid-clock", id="str-now"),
        pytest.param(lambda o: replace(o, max_age_seconds=float("nan")), NOW, "invalid-clock", id="nan-max-age"),
        pytest.param(lambda o: replace(o, max_age_seconds=float("inf")), NOW, "invalid-clock", id="infinite-max-age"),
        pytest.param(lambda o: replace(o, max_age_seconds=-1), NOW, "invalid-clock", id="negative-max-age"),
    ],
)
def test_readiness_refuses_untrusted_opt_in(ready: Any, mutate: Any, now: object, expected_code: str) -> None:
    lane, opt_in = ready()
    decision = evaluate_production_readiness(lane, mutate(opt_in), now=now)
    assert _refusal(decision) == (False, "trusted-opt-in", expected_code)
    assert decision.resolved_pin is None and decision.contract_decision is None


def _evidence_for(version: str) -> CapabilityEvidence:
    return CapabilityEvidence(
        cli_version=version,
        private_delivery=PrivateDeliveryEvidence(version, True, "stdin-isolation-probe"),
        remote_terminal_confirmation=RemoteTerminalEvidence(version, True, "remote-terminal-state-probe", "stop"),
        safe_reply_interpretation=SafeReplyEvidence(version, True, "structured-format-schema-probe"),
        paging=PagingEvidence(version, True, "cursor-exhaustion-probe"),
    )


def _without_effort_flag(lane: Lane, opt_in: ProductionOptIn) -> tuple[Lane, ProductionOptIn]:
    send = opt_in.help_fixtures.send.replace("  --effort <level>  reasoning effort\n", "")
    assert send != opt_in.help_fixtures.send
    return lane, replace(opt_in, help_fixtures=replace(opt_in.help_fixtures, send=send))


_REAL_SELECT = grok_cli.select


def _drifted_select(**changes: str) -> Any:
    def select(*args: Any, **kwargs: Any) -> Selection:
        result = _REAL_SELECT(*args, **kwargs)
        assert isinstance(result, Selection)
        return replace(result, plan=replace(result.plan, **changes))
    return select


def _with_proof(opt_in: ProductionOptIn, slot: str, **changes: Any) -> ProductionOptIn:
    assert opt_in.proof_bundle is not None
    return replace(opt_in, proof_bundle=_replace_slot(opt_in.proof_bundle, slot, **changes))


@pytest.mark.parametrize(
    ("build", "mutate", "expected"),
    [
        pytest.param(
            {}, lambda lane, o: (replace(lane, model="grok-auto"), o), ("explicit-grok-pin", "auto"), id="auto-pin",
        ),
        pytest.param(
            {}, lambda lane, o: (replace(lane, model="gpt-5"), o), ("explicit-grok-pin", "non-grok"), id="non-grok-pin",
        ),
        pytest.param(
            {}, lambda lane, o: (replace(lane, model="grok-9"), o), ("explicit-grok-pin", "unknown"),
            id="unapproved-pin",
        ),
        pytest.param(
            {}, lambda lane, o: (lane, replace(o, help_fixtures=_clap_help("2.0.26"))),
            ("cli-contract", "contract-unverified"), id="unverified-help",
        ),
        pytest.param(
            {"model_params": _PINNED_PARAMS}, _without_effort_flag,
            ("cli-contract", "contract-incompatible"), id="effort-not-in-help",
        ),
        pytest.param(
            {}, lambda lane, o: (replace(lane, environment_name="other-env"), o),
            ("revision-and-environment", "environment-mismatch"), id="wrong-environment",
        ),
        pytest.param(
            {}, lambda lane, o: (replace(lane, commits=lane.commits[:1]), o),
            ("revision-and-environment", "lane-commits-mismatch"), id="partial-commits",
        ),
        pytest.param(
            {}, lambda lane, o: (replace(lane, commits=()), o),
            ("revision-and-environment", "lane-commits-mismatch"), id="no-commits",
        ),
        pytest.param(
            {}, lambda lane, o: (replace(lane, brief=""), o),
            ("revision-and-environment", "invalid-target"), id="empty-brief",
        ),
        pytest.param(
            {}, lambda lane, o: (lane, replace(o, candidates=())),
            ("included-only-protection", "no-candidates"), id="no-candidates",
        ),
        pytest.param(
            {}, lambda lane, o: (lane, replace(o, states=None)),
            ("included-only-protection", "missing-state"), id="no-account-state",
        ),
    ],
)
def test_readiness_refuses_first_missing_step(
    ready: Any, build: dict[str, Any], mutate: Any, expected: tuple[str, str]
) -> None:
    lane, opt_in = ready(**build)
    if mutate is not None:
        lane, opt_in = mutate(lane, opt_in)
    decision = evaluate_production_readiness(lane, opt_in, now=NOW)
    assert _refusal(decision) == (False, *expected)
    assert decision.consumer_decision is None


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"head": "c" * 40}, id="head"),
        pytest.param({"trusted_base": "c" * 40}, id="trusted-base"),
        pytest.param({"environment_fingerprint": "other-fp"}, id="environment-fingerprint"),
    ],
)
def test_readiness_refuses_plan_drift(ready: Any, monkeypatch: pytest.MonkeyPatch, changes: dict[str, str]) -> None:
    lane, opt_in = ready()
    monkeypatch.setattr(grok_cli, "select", _drifted_select(**changes))
    decision = evaluate_production_readiness(lane, opt_in, now=NOW)
    assert _refusal(decision) == (False, "included-only-protection", "plan-drift")


def test_readiness_consumer_gate_refusal(ready: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    lane, opt_in = ready()
    refused = WorkerConsumerDecision(False, "compatible", ("stop-unproved",))
    monkeypatch.setattr(grok_cli, "consume_contract_decision", lambda *args, **kwargs: refused)
    decision = evaluate_production_readiness(lane, opt_in, now=NOW)
    assert _refusal(decision) == (False, "unattended-cancellation", "consumer-gate-refused")
    assert decision.consumer_decision == refused


def test_readiness_pipeline_is_redacted(ready: Any, git_fixture: CheckoutSpec) -> None:
    lane, opt_in = ready(model_params=_PINNED_PARAMS)
    profile = opt_in.candidates[0].profile
    markers = (
        _READY_BRIEF, str(git_fixture.checkout_dir), str(profile.home), str(profile.grok_home),
        "read message from stdin", "PILOT_MARKER_7439",
    )
    decisions = (
        evaluate_production_readiness(lane, opt_in, now=NOW),
        evaluate_production_readiness(
            lane, replace(opt_in, proof_bundle=ProductionProofBundle(pilot_report=markers[-1])), now=NOW
        ),
        evaluate_production_readiness(replace(lane, commits=()), opt_in, now=NOW),
        evaluate_production_readiness(lane, {"pilot": markers[-1]}, now=NOW),
    )
    assert [d.allowed for d in decisions] == [True, False, False, False]
    assert decisions[0].launch_plan is not None and decisions[0].launch_plan.lane.brief == _READY_BRIEF
    for decision in decisions:
        rendered = repr(decision)
        assert all(marker not in rendered for marker in markers), rendered


_PILOT_MARKER = "PILOT_MARKER_7434"
_PILOT_AUDIT = {"transport": "direct-cli", "pilot": f"verified {_PILOT_MARKER}", "automatic_cutover": "blocked"}


def _assert_refused(
    decision: ReadinessDecision, lane: Lane, opt_in: ProductionOptIn, gate: str, code: str, *markers: str
) -> None:
    assert decision.allowed is False
    assert decision.launch_plan is None
    assert (decision.first_missing_proof, decision.refusal_code) == (gate, code)
    assert opt_in.checkout is not None
    hidden = [lane.brief, str(opt_in.checkout.checkout_dir), _PILOT_MARKER, *markers]
    for candidate in opt_in.candidates:
        hidden += [str(candidate.profile.home), str(candidate.profile.grok_home)]
    rendered = repr(decision)
    assert [marker for marker in hidden if marker in rendered] == [], rendered


def _without_proof(slot: str) -> Any:
    def mutate(lane: Lane, opt_in: ProductionOptIn) -> tuple[Lane, ProductionOptIn]:
        assert opt_in.proof_bundle is not None
        return lane, replace(opt_in, proof_bundle=replace(opt_in.proof_bundle, **{slot: None}))
    return mutate


_REMOVALS: tuple[tuple[str, Any, str], ...] = (
    ("trusted-opt-in", lambda lane, o: (lane, replace(o, enabled=False)), "opt-in-disabled"),
    ("explicit-grok-pin", lambda lane, o: (replace(lane, model=None), o), "missing-pin"),
    ("cli-contract", lambda lane, o: (lane, replace(o, capability_evidence=None)), "contract-unverified"),
    ("revision-and-environment", lambda lane, o: (lane, replace(o, checkout=None)), "missing-checkout"),
    ("included-only-protection", lambda lane, o: (lane, replace(o, evidence=None)), "unbound"),
    *((name, _without_proof(slot), "missing-proof") for name, slot in _BOUND_SLOTS),
)


def test_removal_matrix_covers_every_gate() -> None:
    assert tuple(gate for gate, _, _ in _REMOVALS) == FIRST_MISSING_PROOF_ORDER


@pytest.mark.parametrize(("gate", "remove", "code"), _REMOVALS, ids=[gate for gate, _, _ in _REMOVALS])
def test_readiness_blocks_each_single_removed_proof(ready: Any, gate: str, remove: Any, code: str) -> None:
    lane, opt_in = ready()
    assert evaluate_production_readiness(lane, opt_in, now=NOW).allowed is True
    decision = evaluate_production_readiness(*remove(lane, opt_in), now=NOW)
    _assert_refused(decision, lane, opt_in, gate, code)


@pytest.mark.parametrize(("gate", "slot"), _BOUND_SLOTS, ids=[gate for gate, _ in _BOUND_SLOTS])
@pytest.mark.parametrize(
    ("changes", "code"),
    [
        pytest.param({"recorded_at": NOW - _BOUND_MAX_AGE - 1}, "stale-proof", id="expired"),
        pytest.param({"recorded_at": NOW + 1}, "stale-proof", id="future"),
        pytest.param({"recorded_at": float(NOW)}, "stale-proof", id="float"),
        pytest.param({"recorded_at": True}, "stale-proof", id="bool"),
        pytest.param({"account": "wrong-account"}, "scope-mismatch", id="account"),
        pytest.param({"head": "wrong-head"}, "scope-mismatch", id="head"),
        pytest.param({"environment_fingerprint": "wrong-fingerprint"}, "scope-mismatch", id="fingerprint"),
    ],
)
def test_readiness_binds_proof_freshness_and_scope(
    ready: Any, gate: str, slot: str, changes: dict[str, object], code: str
) -> None:
    lane, opt_in = ready()
    decision = evaluate_production_readiness(lane, _with_proof(opt_in, slot, **changes), now=NOW)
    _assert_refused(decision, lane, opt_in, gate, code, "wrong-")


def _with_receipt(opt_in: ProductionOptIn, *, extra: bool = False, **changes: Any) -> ProductionOptIn:
    assert opt_in.proof_bundle is not None and opt_in.proof_bundle.served_profile is not None
    original = opt_in.proof_bundle.served_profile.receipts[0]
    receipt = replace(original, **changes)
    return _with_proof(opt_in, "served_profile", receipts=(original, receipt) if extra else (receipt,))


def _with_listing(opt_in: ProductionOptIn, **changes: object) -> ProductionOptIn:
    assert opt_in.proof_bundle is not None and opt_in.proof_bundle.one_send_recovery is not None
    listing = replace(opt_in.proof_bundle.one_send_recovery.listing, **changes)
    return _with_proof(opt_in, "one_send_recovery", listing=listing)


def _with_digests(opt_in: ProductionOptIn, archive: str, retained: str | None = None) -> ProductionOptIn:
    retained = archive if retained is None else retained
    return _with_proof(opt_in, "private_collection", archive_sha256=archive, retained_archive_sha256=retained)


def _with_commits(pick: Any) -> Any:
    return lambda lane, o: (replace(lane, commits=pick(o.checkout)), o)


def _with_account_proof(**overrides: Any) -> Any:
    def mutate(lane: Lane, opt_in: ProductionOptIn) -> tuple[Lane, ProductionOptIn]:
        candidate = replace(opt_in.candidates[0], proof=_proof(**overrides))
        opt_in.evidence.enroll(candidate, "login-7439")
        return lane, replace(opt_in, candidates=(candidate,))
    return mutate


def _row_case(build: dict[str, Any], mutate: Any, gate: str, code: str, id: str) -> Any:
    return pytest.param(build, mutate, gate, code, id=id)


_PINNED = {"model_params": _PINNED_PARAMS}
_REVISION, _PROTECTION, _BILLING, _SERVED, _COLLECTION, _RECOVERY, _CANCEL = FIRST_MISSING_PROOF_ORDER[3:]


@pytest.mark.parametrize(
    ("build", "mutate", "gate", "code"),
    [
        _row_case({}, _with_commits(lambda c: (c.trusted_base, c.head)), _REVISION, "lane-commits-mismatch",
                  "commits-reversed"),
        _row_case({}, _with_commits(lambda c: (c.head, "f" * 40)), _REVISION, "lane-commits-mismatch",
                  "commits-foreign-sha"),
        _row_case({}, lambda lane, o: (lane, replace(o, checkout=replace(o.checkout, head=o.checkout.trusted_base))),
                  _REVISION, "checkout-mismatched", "checkout-head-mismatch"),
        _row_case({}, _with_account_proof(paid_credits_blocked=False), _PROTECTION, "spend-unprotected",
                  "spend-unprotected"),
        _row_case({}, _with_account_proof(listing=[_row(included=False)]), _PROTECTION, "not-included",
                  "not-included"),
        *(
            _row_case({}, lambda lane, o, c=changes: (lane, _with_proof(o, "billing", **c)), _BILLING,
                      "billing-not-settled-zero", id)
            for id, changes in (
                ("unsettled", {"final": False}),
                ("paid-category", {"category": "paid"}),
                ("paid-debit", {"paid_credit_debit": 1}),
                ("new-charges", {"new_charges": 1}),
            )
        ),
        _row_case({}, lambda lane, o: (lane, _with_receipt(o, model=None)), _SERVED, "profile-not-qualified",
                  "unattributed-receipt"),
        _row_case({}, lambda lane, o: (lane, _with_receipt(o, extra=True, model="grok-4.6")), _SERVED,
                  "profile-not-qualified", "extra-model-receipt"),
        _row_case(_PINNED, lambda lane, o: (lane, _with_receipt(o, source="provider")), _SERVED,
                  "profile-not-qualified", "pinned-params-provider-only"),
        _row_case(_PINNED, lambda lane, o: (lane, _with_receipt(o, effort="effort=low,speed=fast")), _SERVED,
                  "profile-not-qualified", "pinned-params-mismatched"),
        *(
            _row_case({}, lambda lane, o, a=archive, r=retained: (lane, _with_digests(o, a, r)), _COLLECTION,
                      "collection-unverified", id)
            for id, archive, retained in (
                ("retained-mismatch", "a" * 64, "b" * 64),
                ("short-sha", "a" * 63, None),
                ("non-hex-sha", "z" * 64, None),
                ("upper-case-sha", "A" * 64, None),
            )
        ),
        *(
            _row_case({}, lambda lane, o, c=changes: (lane, _with_proof(o, "private_collection", **c)), _COLLECTION,
                      "collection-unverified", id)
            for id, changes in (
                ("summary-unverified", {"summary_verified": False}),
                ("private-export-unverified", {"private_export_verified": False}),
            )
        ),
        *(
            _row_case({}, lambda lane, o, c=changes: (lane, _with_proof(o, "one_send_recovery", **c)), _RECOVERY,
                      "recovery-unverified", id)
            for id, changes in (
                ("duplicate-send", {"duplicate_send": True}),
                ("auto-retry", {"auto_retry": True}),
                ("unreconciled", {"reconcile_verified": False}),
            )
        ),
        *(
            _row_case({}, lambda lane, o, c=changes: (lane, _with_listing(o, **c)), _RECOVERY, "absence-unproved", id)
            for id, changes in (
                ("limited-listing", {"limit": 50}),
                ("truncated-listing", {"truncated": True}),
                ("unpaged-listing", {"paged": False}),
                ("non-exhausted-listing", {"exhausted": False}),
            )
        ),
        *(
            _row_case({}, lambda lane, o, c=changes: (lane, _with_proof(o, "unattended_cancellation", **c)), _CANCEL,
                      "cancellation-unverified", id)
            for id, changes in (
                ("attended-only", {"attended_only": True}),
                ("remote-terminal-unconfirmed", {"remote_terminal_confirmed": False}),
                ("unattended-stop-unverified", {"unattended_stop_verified": False}),
            )
        ),
    ],
)
def test_readiness_refuses_domain_corruption(
    ready: Any, build: dict[str, Any], mutate: Any, gate: str, code: str
) -> None:
    lane, opt_in = ready(**build)
    assert evaluate_production_readiness(lane, opt_in, now=NOW).allowed is True
    decision = evaluate_production_readiness(*mutate(lane, opt_in), now=NOW)
    _assert_refused(decision, lane, opt_in, gate, code)
    assert decision.consumer_decision is None


def test_readiness_refuses_swapped_profile(ready: Any, tmp_path: Path) -> None:
    lane, opt_in = ready()
    other = _candidate(tmp_path / "other", "personal-other")
    opt_in.evidence.enroll(other, "login-other")
    assert evaluate_production_readiness(lane, opt_in, now=NOW).allowed is True
    swapped = replace(opt_in, candidates=(replace(opt_in.candidates[0], profile=other.profile),))
    decision = evaluate_production_readiness(lane, swapped, now=NOW)
    _assert_refused(decision, lane, swapped, _PROTECTION, "swapped-profile", "login-other")
    assert decision.consumer_decision is None


@pytest.mark.parametrize(
    ("mutate", "gate", "code"),
    [
        pytest.param(lambda o: _PILOT_AUDIT, "trusted-opt-in", "pilot-pass-only", id="audit-as-opt-in"),
        pytest.param(lambda o: replace(o, proof_bundle=_PILOT_AUDIT), _BILLING, "pilot-pass-only",
                     id="audit-as-bundle"),
        pytest.param(lambda o: replace(o, proof_bundle=ProductionProofBundle(pilot_report=_PILOT_AUDIT)), _BILLING,
                     "pilot-pass-only", id="pilot-only-bundle"),
        *(
            pytest.param(
                lambda o, s=slot: replace(
                    o, proof_bundle=replace(o.proof_bundle, pilot_report=_PILOT_AUDIT, **{s: None})
                ),
                name, "missing-proof", id=f"pilot-fills-no-{name}",
            )
            for name, slot in _BOUND_SLOTS
        ),
        pytest.param(
            lambda o: replace(o, enabled=False, proof_bundle=replace(o.proof_bundle, pilot_report=_PILOT_AUDIT)),
            "trusted-opt-in", "opt-in-disabled", id="disabled-with-pilot",
        ),
    ],
)
def test_readiness_refuses_pilot_pass_alone(ready: Any, mutate: Any, gate: str, code: str) -> None:
    lane, opt_in = ready()
    with_pilot = replace(opt_in, proof_bundle=replace(opt_in.proof_bundle, pilot_report=_PILOT_AUDIT))
    assert evaluate_production_readiness(lane, with_pilot, now=NOW).allowed is True
    _assert_refused(evaluate_production_readiness(lane, mutate(opt_in), now=NOW), lane, opt_in, gate, code)


_HELP_ONLY_REASONS = (
    "incomplete-proof",
    "missing-unattended-stop",
    "unproved-private-input",
    "unproved-remote-terminal-confirmation",
    "unsupported-paging",
)


def _with_2_0_25_help(opt_in: ProductionOptIn, help_fixtures: HelpFixtures) -> ProductionOptIn:
    return replace(
        opt_in, help_fixtures=help_fixtures, cli_version=PINNED_CLI_VERSION,
        capability_evidence=_evidence_for(PINNED_CLI_VERSION),
    )


@pytest.mark.parametrize(
    "help_fixtures",
    [pytest.param(_clap_help(), id="clap"), pytest.param(grok_cli_2_0_25_help(), id="legacy")],
)
@pytest.mark.parametrize(
    ("model_params", "reasons", "rejected"),
    [
        pytest.param((), _HELP_ONLY_REASONS, (), id="bare-pin"),
        pytest.param(
            _PINNED_PARAMS,
            tuple(sorted((*_HELP_ONLY_REASONS, "incompatible-requested-flags", "unsupported-pin-or-param"))),
            ("--effort", "--speed"),
            id="pinned-params",
        ),
    ],
)
def test_readiness_refuses_2_0_25_help_only(
    ready: Any, help_fixtures: HelpFixtures, model_params: Any, reasons: tuple[str, ...], rejected: tuple[str, ...]
) -> None:
    assert capability_matrix_from_help(_clap_help()) == capability_matrix(grok_cli_2_0_25_help())
    lane, opt_in = ready(model_params=model_params)
    assert evaluate_production_readiness(lane, opt_in, now=NOW).allowed is True
    decision = evaluate_production_readiness(lane, _with_2_0_25_help(opt_in, help_fixtures), now=NOW)
    _assert_refused(decision, lane, opt_in, "cli-contract", "contract-unverified")
    contract = decision.contract_decision
    assert contract is not None and contract.status == "unverified"
    assert contract.reasons == reasons
    assert contract.rejected_flags == rejected
    assert decision.resolved_pin == resolve_pin(lane, approved_models=opt_in.approved_models)


@pytest.mark.parametrize("help_fixtures", MALFORMED_2_0_25_HELP)
def test_readiness_refuses_malformed_2_0_25_help(ready: Any, help_fixtures: HelpFixtures) -> None:
    assert capability_matrix_from_help(help_fixtures) is None
    lane, opt_in = ready()
    assert evaluate_production_readiness(lane, opt_in, now=NOW).allowed is True
    decision = evaluate_production_readiness(lane, _with_2_0_25_help(opt_in, help_fixtures), now=NOW)
    _assert_refused(decision, lane, opt_in, "cli-contract", "contract-unverified")
    contract = decision.contract_decision
    assert contract is not None and contract.matrix is None
    assert contract.reasons == ("ambiguous-help",)


_SEND_MARKER = "SENDER_CONTRACT_BRIEF_MARKER_7480"
_SEND_PIN = PinRequest("grok-4.7", effort="high", speed="fast")
_SEND_REPLY = {"id": "run-7292", "url": "https://grok.x.ai/runs/run-7292"}
_STDIN_ROW = "      --stdin              Read the message from standard input\n"
_LEGACY_MESSAGE_ROW = "  -m, --message <MESSAGE>  Message text, or '-' to read it from standard input\n"


def _send_help(*rows: str) -> str:
    return (
        "Usage: grok cloud send [OPTIONS] --model <MODEL>\n\nOptions:\n"
        "      --model <MODEL>      Model to run\n"
        "      --effort <EFFORT>    Reasoning effort\n"
        "      --speed <SPEED>      Speed tier\n"
        + "".join(rows)
        + "      --format <FORMAT>    Output format [possible values: text, json]\n"
        "  -h, --help               Print help\n"
    )


def _matrix_contract(*, without: str | None = None, value_flag: str | None = None) -> ContractDecision:
    matrix = _compatible_contract().matrix
    assert matrix is not None
    matrix = replace(
        matrix,
        send_flags=matrix.send_flags - {without},
        send_value_flags=(matrix.send_value_flags - {without}) | ({value_flag} - {None}),
    )
    return ContractDecision(reasons=(), rejected_flags=(), unsupported_params=(), matrix=matrix)


@pytest.fixture
def no_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("sender contract tests must not make network calls")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)


def _contract_send(
    fake_cli: _FakeCli, work_root: Path, spec: CheckoutSpec, profile: ChildProfile, contract: object
) -> Any:
    launch_plan = _plan(spec, profile, _SEND_PIN, brief=_SEND_MARKER)
    sender = GrokCliSender(_config(fake_cli.binary, work_root))
    return lambda: sender.send(launch_plan, contract=contract, now=NOW)


@pytest.mark.parametrize(
    "live_help",
    [
        pytest.param(_send_help(_LEGACY_MESSAGE_ROW, _STDIN_ROW), id="aligned-long-flags"),
        pytest.param(synthetic_compatible_contract_inputs(pin=_SEND_PIN).help.send, id="contract-help"),
        pytest.param(
            _send_help(
                "      --hint <TEXT>\n          Hint text\n\n          --stdin  is described below\n\n",
                "      --stdin\n          Read the message\n          from standard input\n\n",
            ),
            id="multiline-descriptions",
        ),
    ],
)
def test_sender_contract_send_uses_stdin_only(
    live_help: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    no_rest: None,
) -> None:
    fake_cli.configure({"help": live_help, "stdout": json.dumps(_SEND_REPLY)})
    send = _contract_send(fake_cli, work_root, git_fixture, profile_fixture, _compatible_contract())

    assert send() == Launched(agent_id=_SEND_REPLY["id"], url=_SEND_REPLY["url"])

    probes, sends = fake_cli.probes(), fake_cli.invocations()
    assert [tuple(probe["argv"]) for probe in probes] == [(fake_cli.binary, "cloud", "send", "--help")]
    assert len(sends) == 1
    assert tuple(sends[0]["argv"]) == (
        fake_cli.binary, "cloud", "send", "--model", "grok-4.7", "--effort", "high", "--speed", "fast",
        "--stdin", "--format", "json",
    )
    assert _SEND_MARKER in sends[0]["stdin"]
    for record in (*probes, *sends):
        assert not any(_SEND_MARKER in token for token in record["argv"])
        assert not any(_SEND_MARKER in value for value in record["env"].values())
    assert fake_cli.reads() == []
    [receipt] = (work_root / "lanes").glob("*.json")
    assert json.loads(receipt.read_text(encoding="utf-8"))["state"] == "launched"


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param((_LEGACY_MESSAGE_ROW,), id="legacy-message-dash-only"),
        pytest.param(("      --stdin <FILE>       Read the message from standard input\n",), id="stdin-takes-value"),
        pytest.param(("      --stdin              Stream logs to stdout\n",), id="stdin-unrelated-text"),
        pytest.param(
            ("      --stdin              Read the message from standard input [possible values: true, false]\n",),
            id="stdin-possible-values",
        ),
        pytest.param((), id="no-stdin-row"),
        pytest.param(
            (
                "      --hint <TEXT>        Unsupported options:\n",
                " " * 27 + "--stdin  Read the message from standard input\n",
            ),
            id="stdin-in-wrapped-description",
        ),
        pytest.param(
            ("      --hint <TEXT>\n          Unsupported options:\n\n          --stdin  Read the message from stdin\n",),
            id="stdin-in-later-paragraph",
        ),
        pytest.param(
            ("      --hint\tUnsupported options:\n", "\t\t--stdin  Read the message from standard input\n"),
            id="stdin-in-tabbed-description",
        ),
        pytest.param(
            ("  -x <TEXT>  Unsupported options:\n", " " * 13 + "--stdin  Read the message from standard input\n"),
            id="stdin-in-short-only-description",
        ),
        pytest.param(("  Examples:\n", _STDIN_ROW), id="stdin-under-indented-heading"),
        pytest.param(
            (
                "      --stdin\n          Read the message from standard input\n\n"
                "          [possible values: true, false]\n",
            ),
            id="stdin-possible-values-after-blank",
        ),
        pytest.param(
            ("      --stdin\n          Read the message from standard input\n\n          Not supported here.\n",),
            id="stdin-restricted-after-blank",
        ),
    ],
)
def test_sender_contract_send_refuses_without_live_stdin(
    rows: tuple[str, ...],
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    no_rest: None,
) -> None:
    fake_cli.configure({"help": _send_help(*rows)})
    send = _contract_send(fake_cli, work_root, git_fixture, profile_fixture, _compatible_contract())

    with pytest.raises(LaunchFailed, match="^grok-send-private-delivery-unavailable$") as info:
        send()

    assert not submission_uncertain(info.value)
    assert len(fake_cli.probes()) == 1
    assert fake_cli.invocations() == [] and fake_cli.reads() == []
    assert list((work_root / "lanes").glob("*.json")) == []


@pytest.mark.parametrize(
    "live_help",
    [
        pytest.param(
            "  --stdin  Read the message from standard input\n" + _send_help(), id="stdin-before-options-header"
        ),
        pytest.param(
            "Usage: grok cloud send [options]\n\nOptions:\n"
            "  -x <text>  unsupported options:\n"
            "             --stdin  read message from stdin\n"
            "             --model <model>  model to request\n"
            "             --format <format>  output format\n",
            id="flags-in-first-row-description",
        ),
        pytest.param(
            synthetic_compatible_contract_inputs().help.send.replace("  --stdin ", "      --stdin "),
            id="stdin-off-the-row-column",
        ),
    ],
)
def test_sender_contract_send_refuses_undeclared_live_stdin(
    live_help: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    no_rest: None,
) -> None:
    fake_cli.configure({"help": live_help})
    sender = GrokCliSender(_config(fake_cli.binary, work_root))
    launch_plan = _plan(git_fixture, profile_fixture, PinRequest("grok-4.7"), brief=_SEND_MARKER)

    with pytest.raises(LaunchFailed, match="^grok-send-private-delivery-unavailable$"):
        sender.send(launch_plan, contract=_compatible_contract(), now=NOW)

    assert len(fake_cli.probes()) == 1 and fake_cli.invocations() == []
    assert list((work_root / "lanes").glob("*.json")) == []


@pytest.mark.parametrize(
    ("row", "replacement"),
    [
        pytest.param("model to request", "model to request for local runs", id="model-qualified"),
        pytest.param("response speed", "response speed is ignored", id="speed-ignored"),
        pytest.param("response speed", "response speed [possible values: slow, normal]", id="speed-value-unavailable"),
    ],
)
def test_sender_contract_send_refuses_restricted_contract_help(
    row: str,
    replacement: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    no_rest: None,
) -> None:
    contract_help = synthetic_compatible_contract_inputs(pin=_SEND_PIN).help.send
    assert contract_help.count(row) == 1
    fake_cli.configure({"help": contract_help.replace(row, replacement)})
    send = _contract_send(fake_cli, work_root, git_fixture, profile_fixture, _compatible_contract())

    with pytest.raises(LaunchFailed, match="^grok-send-send-flags-unavailable$"):
        send()

    assert len(fake_cli.probes()) == 1 and fake_cli.invocations() == []


@pytest.mark.parametrize(
    "contract",
    [
        pytest.param(lambda: None, id="none"),
        pytest.param(lambda: object(), id="not-a-decision"),
        pytest.param(
            lambda: evaluate_contract(_clap_help(), _request(), _safe_reply(), expected_cli_version=PINNED_CLI_VERSION),
            id="clap-2-0-25",
        ),
        pytest.param(lambda: _matrix_contract(without="--stdin"), id="no-stdin"),
        pytest.param(lambda: _matrix_contract(value_flag="--stdin"), id="stdin-takes-value"),
        pytest.param(lambda: _matrix_contract(without="--speed"), id="missing-pinned-speed"),
    ],
)
def test_sender_contract_send_refuses_unverified_contract(
    contract: Any,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    git_calls: list[list[str]],
    work_root: Path,
    no_rest: None,
) -> None:
    decision = contract()
    if isinstance(decision, ContractDecision) and decision.reasons == ():
        assert decision.status == "compatible"
    send = _contract_send(fake_cli, work_root, git_fixture, profile_fixture, decision)
    git_calls.clear()

    with pytest.raises(LaunchFailed, match="^grok-send-contract-unverified$") as info:
        send()

    assert not submission_uncertain(info.value)
    assert fake_cli.probes() == [] and fake_cli.invocations() == [] and fake_cli.reads() == []
    assert git_calls == []
    assert list(work_root.iterdir()) == []


_LIVE_HELP = _send_help(_LEGACY_MESSAGE_ROW, _STDIN_ROW)
_EMPTY_LISTING = {"": json.dumps({"runs": [], "next_cursor": None})}
_CONTRACT_HELP = synthetic_compatible_contract_inputs(pin=_SEND_PIN).help.send


def _receipt_files(work_root: Path) -> list[Path]:
    return [path for path in (work_root / "lanes").iterdir() if path.suffix in {".json", ".pending"}]


def _cli_calls(fake_cli: _FakeCli) -> tuple[int, int, int]:
    return len(fake_cli.probes()), len(fake_cli.reads()), len(fake_cli.invocations())


def _unreachable_gate(_absence: AbsenceDecision) -> None:
    raise AssertionError("the revision gate must not run")


@pytest.fixture
def gated(
    git_fixture: CheckoutSpec, profile_fixture: ChildProfile, fake_cli: _FakeCli, work_root: Path, no_rest: None
) -> tuple[LaunchPlan, Callable[..., Launched]]:
    launch_plan = _plan(git_fixture, profile_fixture, _SEND_PIN, brief=_SEND_MARKER)

    def send(gate: object, **changes: Any) -> Launched:
        kwargs = {"contract": _compatible_contract(), "now": NOW, "revision_gate": gate, **changes}
        return GrokCliSender(_config(fake_cli.binary, work_root)).send(launch_plan, **kwargs)

    return launch_plan, send


def test_sender_revision_gate_blocks_send(gated: Any, fake_cli: _FakeCli, work_root: Path) -> None:
    launch_plan, send = gated
    fake_cli.configure({"help": _CONTRACT_HELP, "list_pages": _EMPTY_LISTING, "stdout": json.dumps(_SEND_REPLY)})

    with pytest.raises(LaunchFailed, match="^grok-send-contract-unverified$"):
        GrokCliSender(_config(fake_cli.binary, work_root)).send(launch_plan, now=NOW, revision_gate=_unreachable_gate)
    assert _cli_calls(fake_cli) == (0, 0, 0)

    seen: list[AbsenceDecision] = []

    def gate(absence: AbsenceDecision) -> None:
        assert _cli_calls(fake_cli) == (1 + len(seen), 1 + len(seen), 0)
        assert _receipt_state(work_root) == "submitting"
        seen.append(absence)
        if len(seen) == 1:
            raise LaunchFailed("grok-transport-revoked")

    with pytest.raises(LaunchFailed, match="^grok-transport-revoked$") as info:
        send(gate)
    assert not submission_uncertain(info.value)
    assert _cli_calls(fake_cli) == (1, 1, 0)
    assert _receipt_files(work_root) == []

    assert send(gate) == Launched(agent_id=_SEND_REPLY["id"], url=_SEND_REPLY["url"])
    assert seen == [AbsenceDecision(proves_absence=True, reasons=())] * 2
    assert _cli_calls(fake_cli) == (2, 2, 1)
    assert _receipt_state(work_root) == "launched"


def test_sender_without_revision_gate_never_lists(gated: Any, fake_cli: _FakeCli) -> None:
    _launch_plan, send = gated
    fake_cli.configure({"help": _CONTRACT_HELP, "stdout": json.dumps(_SEND_REPLY)})
    assert send(None).agent_id == _SEND_REPLY["id"]
    assert _cli_calls(fake_cli) == (1, 0, 1)


@pytest.mark.parametrize(
    "live_help",
    [
        pytest.param(CLAP_SEND_HELP, id="clap-send-help"),
        pytest.param(grok_cli_2_0_25_help().send, id="contract-2-0-25-help"),
    ],
)
def test_sender_revision_gate_2_0_25_help_never_sends(
    live_help: str, gated: Any, fake_cli: _FakeCli, work_root: Path
) -> None:
    _launch_plan, send = gated
    fake_cli.configure({"help": live_help, "list_pages": _EMPTY_LISTING})
    with pytest.raises(LaunchFailed, match="^grok-send-private-delivery-unavailable$") as info:
        send(_unreachable_gate)
    assert not submission_uncertain(info.value)
    assert _cli_calls(fake_cli) == (1, 0, 0)
    assert _receipt_files(work_root) == []


def test_sender_revision_gate_lists_own_binding(gated: Any, fake_cli: _FakeCli, work_root: Path) -> None:
    launch_plan, send = gated
    own = _match_record(launch_plan)
    others = [
        _match_record(launch_plan, f"run-other-{key}", **{key: value})
        for key, value in (
            ("lane_id", "lane-other"), ("head", "f" * 40), ("account", "acct-other"),
            ("environment", "env-other"), ("repo", "acme/other"),
        )
    ]
    unattributed = {key: value for key, value in own.items() if key != "lane_id"}

    def pages(*last_page: object) -> dict[str, str]:
        return {
            "": json.dumps({"runs": others[:2], "next_cursor": "page-2"}),
            "page-2": json.dumps({"runs": [*others[2:], *last_page], "next_cursor": None}),
        }

    endless = {
        cursor: json.dumps({"runs": [], "next_cursor": f"page-{index + 1}"})
        for index, cursor in enumerate(["", *(f"page-{index}" for index in range(1, 10))])
    }
    matrix = _compatible_contract().matrix
    assert matrix is not None
    unpaged = replace(_compatible_contract(), matrix=replace(matrix, list_value_flags=matrix.list_value_flags - {"--cursor"}))
    for list_pages, changes, error, code in (
        (pages(own), {}, RunnerOutage, "duplicate-listed"),
        (pages(unattributed), {}, RunnerOutage, "duplicate-listed"),
        (endless, {}, RunnerOutage, "reconcile-list-truncated"),
        ({**pages(), "page-2": "{broken"}, {}, RunnerOutage, "reconcile-list-malformed"),
        (pages(), {"contract": unpaged}, LaunchFailed, "absence-unproved"),
    ):
        fake_cli.configure({"help": _CONTRACT_HELP, "list_pages": list_pages, "stdout": json.dumps(_SEND_REPLY)})
        with pytest.raises(error, match=f"^grok-send-{code}$") as info:
            send(_unreachable_gate, **changes)
        assert submission_uncertain(info.value) is (error is RunnerOutage)
        assert fake_cli.invocations() == []
        assert _receipt_files(work_root) == []

    fake_cli.configure({"help": _CONTRACT_HELP, "list_pages": pages(), "stdout": json.dumps(_SEND_REPLY)})
    earlier_reads = len(fake_cli.reads())
    seen: list[AbsenceDecision] = []
    assert send(seen.append).agent_id == _SEND_REPLY["id"]
    assert [read["argv"][1:] for read in fake_cli.reads()[earlier_reads:]] == [
        ["cloud", "list", "--format", "json"],
        ["cloud", "list", "--format", "json", "--cursor", "page-2"],
    ]
    assert seen == [AbsenceDecision(proves_absence=True, reasons=())]
    assert len(fake_cli.invocations()) == 1


@pytest.mark.parametrize(
    ("key", "malformed"),
    [
        ("account", ()), ("lane_id", ()), ("environment", ()),
        ("head", ("abc1234", "F" * 40)), ("repo", ("acme", "https://github.com/acme/app")),
    ],
)
def test_sender_revision_gate_refuses_malformed_binding(
    key: str, malformed: tuple[str, ...], gated: Any, fake_cli: _FakeCli, work_root: Path
) -> None:
    launch_plan, send = gated
    other_key = "account" if key == "lane_id" else "lane_id"
    for value in ("", " ", "a\nb", None, 7, *malformed):
        for differs in ({}, {other_key: "other"}):
            run = _match_record(launch_plan, **{key: value}, **differs)
            fake_cli.configure({
                "help": _CONTRACT_HELP, "stdout": json.dumps(_SEND_REPLY),
                "list_pages": {"": json.dumps({"runs": [run], "next_cursor": None})},
            })
            with pytest.raises(RunnerOutage, match="^grok-send-reconcile-list-malformed$") as info:
                send(_unreachable_gate)
            assert submission_uncertain(info.value)
            assert fake_cli.invocations() == []
            assert _receipt_files(work_root) == []


@pytest.mark.parametrize(
    ("cursors", "reads"),
    [
        pytest.param(("p2", "p2", None), 2, id="same-cursor"),
        pytest.param(("p2", "p3", "p2", None), 3, id="cycle"),
        pytest.param(("p2", "p3", "p4", None), None, id="distinct"),
    ],
)
def test_sender_revision_gate_refuses_repeated_cursor(
    cursors: tuple[str | None, ...], reads: int | None, gated: Any, fake_cli: _FakeCli, work_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _launch_plan, send = gated
    fake_cli.configure({"help": _CONTRACT_HELP, "stdout": json.dumps(_SEND_REPLY)})
    pages = iter([{"runs": [], "next_cursor": cursor} for cursor in cursors])
    listed: list[object] = []

    def next_page(argv: object, *_args: object) -> object:
        listed.append(argv)
        return next(pages)

    monkeypatch.setattr(grok_cli_send, "_run_reconcile_cmd", next_page)
    if reads is None:
        assert send(lambda _absence: None).agent_id == _SEND_REPLY["id"]
        assert len(listed) == len(cursors)
        return
    with pytest.raises(RunnerOutage, match="^grok-send-reconcile-list-malformed$") as info:
        send(_unreachable_gate)
    assert submission_uncertain(info.value)
    assert len(listed) == reads
    assert fake_cli.invocations() == []
    assert _receipt_files(work_root) == []


@pytest.mark.parametrize("exit_code", [0, 1], ids=["launched", "submitting"])
def test_sender_revision_gate_receipt_first(
    exit_code: int, gated: Any, fake_cli: _FakeCli, work_root: Path
) -> None:
    _launch_plan, send = gated
    fake_cli.configure({
        "help": _CONTRACT_HELP, "list_pages": _EMPTY_LISTING,
        "stdout": json.dumps(_SEND_REPLY), "exit_code": exit_code,
    })
    if exit_code:
        with pytest.raises(RunnerOutage):
            send(lambda _absence: None)
        assert _receipt_state(work_root) == "submitting"
        with pytest.raises(RunnerOutage, match="^grok-send-submission-unresolved$") as info:
            send(_unreachable_gate)
        assert submission_uncertain(info.value)
    else:
        first = send(lambda _absence: None)
        assert _receipt_state(work_root) == "launched"
        assert send(_unreachable_gate) == replace(first, adopted=True)
    assert _cli_calls(fake_cli) == (1, 1, 1)


_POPEN_WITHOUT_SENDER_GUARD = subprocess.Popen


def _allow_lifecycle_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the sender's process guard for every command except the lifecycle's own fake CLI."""
    guarded = subprocess.Popen

    def popen(args: Any, **kwargs: Any) -> Any:
        return (_POPEN_WITHOUT_SENDER_GUARD if Path(args[0]).name == "fake-grok" else guarded)(args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)


@pytest.fixture
def transport(
    fake_cli: _FakeCli, work_root: Path, no_rest: None, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., GrokCliTransport]:
    _allow_lifecycle_cli(monkeypatch)
    monkeypatch.setattr(time, "time", lambda: NOW)
    fake_cli.configure({"help": _LIVE_HELP, "stdout": json.dumps(_SEND_REPLY)})

    def build(opt_in: ProductionOptIn, lifecycle: GrokCliLifecycle | None = None) -> GrokCliTransport:
        return GrokCliTransport(
            opt_in, GrokCliSender(_config(fake_cli.binary, work_root)), lifecycle=lifecycle, clock=lambda: NOW
        )

    return build


def _receipts(work_root: Path) -> list[Path]:
    return sorted((work_root / "lanes").glob("*.json"))


def _receipt_state(work_root: Path) -> str:
    [receipt] = _receipts(work_root)
    return json.loads(receipt.read_text(encoding="utf-8"))["state"]


def test_transport_sends_brief_on_stdin_only(
    ready: Any, transport: Any, fake_cli: _FakeCli, work_root: Path
) -> None:
    lane, opt_in = ready(model_params=_PINNED_PARAMS)

    launched = transport(opt_in).launch(lane)

    assert launched == Launched(agent_id=_SEND_REPLY["id"], url=_SEND_REPLY["url"]) and launched.adopted is False
    probes, sends = fake_cli.probes(), fake_cli.invocations()
    assert [probe["argv"][1:] for probe in probes] == [["cloud", "send", "--help"]]
    assert [send["argv"][1:] for send in sends] == [[
        "cloud", "send", "--model", "grok-4.7", "--effort", "high", "--speed", "fast", "--stdin", "--format", "json",
    ]]
    assert _READY_BRIEF in sends[0]["stdin"]
    for record in (*probes, *sends):
        assert not any(_READY_BRIEF in value for value in (*record["argv"], *record["env"].values()))
    assert _receipt_state(work_root) == "launched"

    again = transport(opt_in).launch(lane)
    assert again == launched and again.adopted is True
    assert len(fake_cli.probes()) == len(fake_cli.invocations()) == 1 and fake_cli.reads() == []
    assert "grok-cli" not in registered()


def test_transport_refuses_unproved_private_channel(
    ready: Any, transport: Any, fake_cli: _FakeCli, work_root: Path
) -> None:
    lane, opt_in = ready()
    for refused, code in (
        (_with_2_0_25_help(opt_in, _clap_help()), "contract-unverified"),
        (replace(opt_in, enabled=False), "opt-in-disabled"),
        (_PILOT_AUDIT, "pilot-pass-only"),
        (replace(opt_in, proof_bundle=None), "missing-proof"),
    ):
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$"):
            transport(refused).launch(lane)
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        GrokCliTransport(opt_in, object())  # type: ignore[arg-type]
    assert fake_cli.probes() == [] and list(work_root.iterdir()) == []

    fake_cli.configure({"help": _send_help(_LEGACY_MESSAGE_ROW), "stdout": json.dumps(_SEND_REPLY)})
    with pytest.raises(LaunchFailed, match="^grok-send-private-delivery-unavailable$") as info:
        transport(opt_in).launch(lane)
    assert not submission_uncertain(info.value)
    assert len(fake_cli.probes()) == 1 and fake_cli.invocations() == [] and _receipts(work_root) == []


def test_transport_rejects_mismatched_receipt(
    ready: Any, transport: Any, fake_cli: _FakeCli, work_root: Path
) -> None:
    lane, opt_in = ready()
    transport(opt_in).launch(lane)
    [path] = _receipts(work_root)
    receipt = json.loads(path.read_bytes())
    calls = (fake_cli.probes(), fake_cli.invocations())
    for state in ("launched", "submitting"):
        changed = {"binding": {**receipt["binding"], "head": "0" * 40}, "state": state}
        if state == "launched":
            changed |= {"agent_id": receipt["agent_id"], "url": receipt["url"]}
        raw = json.dumps(changed).encode()
        path.write_bytes(raw)
        for act in (transport(opt_in).launch, transport(opt_in).reconcile):
            with pytest.raises(LaunchFailed, match="^grok-send-receipt-binding-mismatch$"):
                act(lane)
        assert path.read_bytes() == raw
    assert (fake_cli.probes(), fake_cli.invocations()) == calls and fake_cli.reads() == []


@pytest.mark.parametrize("with_lifecycle", [False, True])
def test_transport_preserves_submitting_receipt_and_reconciles_once(
    ready: Any, transport: Any, fake_cli: _FakeCli, work_root: Path, tmp_path: Path, with_lifecycle: bool
) -> None:
    lane, opt_in = ready()
    lifecycle = None
    if with_lifecycle:
        lifecycle, _, _ = _account_lifecycle(tmp_path, {"help": _raw(STOP_HELP)}, work_root)

    def refuse_uncertain(act: Any, code: str) -> None:
        with pytest.raises(RunnerOutage, match=f"^{code}$") as info:
            act(lane)
        assert submission_uncertain(info.value)
        assert _receipt_state(work_root) == "submitting"

    fake_cli.configure({"help": _LIVE_HELP, "exit_code": 1})
    refuse_uncertain(transport(opt_in, lifecycle).launch, "grok-send-cli-failed")
    refuse_uncertain(transport(opt_in, lifecycle).launch, "grok-send-submission-unresolved")
    assert len(fake_cli.probes()) == 1

    run = {
        "id": "run-7481", "account": ACCOUNT, "lane_id": lane.lane_id, "environment": lane.environment_name,
        "head": lane.commits[0], "repo": lane.repo, "url": "https://grok.x.ai/runs/run-7481",
    }

    def listed(*runs: dict[str, str]) -> None:
        fake_cli.configure({
            "help": _LIVE_HELP, "stdout": json.dumps(_SEND_REPLY), "get": json.dumps(run),
            "list_stdout": json.dumps({"runs": runs, "next_cursor": None}),
        })

    unproved = replace(opt_in, proof_bundle=None)
    listed()
    refuse_uncertain(transport(unproved, lifecycle).reconcile, "grok-send-reconcile-not-listed")
    listed(run, {**run, "id": "run-other"})
    refuse_uncertain(transport(unproved, lifecycle).reconcile, "grok-send-reconcile-ambiguous")
    if lifecycle is not None:
        assert lifecycle.load_state(run["id"]) is None
    listed(run)
    reads = len(fake_cli.reads())
    with pytest.raises(LaunchFailed, match="^grok-transport-opt-in-disabled$"):
        transport(replace(opt_in, enabled=False)).reconcile(lane)
    assert _receipt_state(work_root) == "submitting" and len(fake_cli.reads()) == reads

    adopted = transport(unproved, lifecycle).reconcile(lane)
    assert adopted == Launched(agent_id=run["id"], url=run["url"]) and adopted.adopted is True
    if lifecycle is not None:
        bound = BoundRun(run["id"], run["id"], ACCOUNT, RequestedProfile(lane.model))
        assert lifecycle.load_state(run["id"]) == PersistedRunState(bound)
    [path] = _receipts(work_root)
    receipt = json.loads(path.read_bytes())
    assert (receipt["state"], receipt["agent_id"], receipt["reconciled"]) == ("launched", run["id"], True)
    assert transport(opt_in).launch(lane) == adopted
    assert len(fake_cli.invocations()) == len(fake_cli.probes()) == 1


def test_transport_rechecks_spend_cutoff_after_intent(
    ready: Any, transport: Any, fake_cli: _FakeCli, work_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, opt_in = ready(proof=_proof(spend_blocked_until=NOW + 601, max_billable_seconds=600))
    plan = evaluate_production_readiness(lane, opt_in, now=NOW).launch_plan
    assert plan is not None and plan.spend_start_before == NOW + 1
    intents: list[str] = []

    def cutoff_once_intent_is_saved() -> int:
        if not _receipts(work_root):
            return NOW
        intents.append(_receipt_state(work_root))
        return NOW + 1

    monkeypatch.setattr(time, "time", cutoff_once_intent_is_saved)
    with pytest.raises(LaunchFailed, match="^grok-send-spend-unprotected$") as info:
        transport(opt_in).launch(lane)

    assert not submission_uncertain(info.value)
    assert intents and set(intents) == {"submitting"}
    assert len(fake_cli.probes()) == 1 and fake_cli.invocations() == [] and _receipts(work_root) == []


def test_transport_recovers_saved_receipt_after_spend_cutoff(
    ready: Any, transport: Any, fake_cli: _FakeCli, work_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, opt_in = ready(proof=_proof(spend_blocked_until=NOW + 601, max_billable_seconds=600))
    fake_cli.configure({"help": _LIVE_HELP, "exit_code": 1})
    with pytest.raises(RunnerOutage, match="^grok-send-cli-failed$"):
        transport(opt_in).launch(lane)
    monkeypatch.setitem(globals(), "NOW", NOW + 1)

    def listed(*runs: dict[str, str]) -> None:
        fake_cli.configure({
            "help": _LIVE_HELP, "stdout": json.dumps(_SEND_REPLY), "get": json.dumps(run),
            "list_stdout": json.dumps({"runs": runs, "next_cursor": None}),
        })

    run = {
        "id": "run-7481", "account": ACCOUNT, "lane_id": lane.lane_id, "environment": lane.environment_name,
        "head": lane.commits[0], "repo": lane.repo, "url": "https://grok.x.ai/runs/run-7481",
    }
    listed()
    for act, code in (
        (transport(opt_in).launch, "submission-unresolved"),
        (transport(opt_in).reconcile, "reconcile-not-listed"),
    ):
        with pytest.raises(RunnerOutage, match=f"^grok-send-{code}$") as info:
            act(lane)
        assert submission_uncertain(info.value) and _receipt_state(work_root) == "submitting"
    listed(run)
    reads = len(fake_cli.reads())
    with pytest.raises(LaunchFailed, match="^grok-transport-opt-in-disabled$"):
        transport(replace(opt_in, enabled=False)).reconcile(lane)
    assert len(fake_cli.reads()) == reads

    adopted = transport(replace(opt_in, proof_bundle=None)).reconcile(lane)
    assert adopted == Launched(agent_id=run["id"], url=run["url"]) and adopted.adopted is True
    assert transport(opt_in).launch(lane) == adopted
    assert len(fake_cli.probes()) == len(fake_cli.invocations()) == 1


def test_transport_refuses_new_send_after_spend_cutoff(
    ready: Any, transport: Any, fake_cli: _FakeCli, work_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, opt_in = ready(proof=_proof(spend_blocked_until=NOW + 601, max_billable_seconds=600))
    opened = NOW
    monkeypatch.setitem(globals(), "NOW", opened + 1)
    for act in (transport(opt_in).launch, transport(opt_in).reconcile):
        with pytest.raises(LaunchFailed, match="^grok-transport-spend-unprotected$"):
            act(lane)
    assert fake_cli.probes() == [] and list(work_root.iterdir()) == []

    monkeypatch.setitem(globals(), "NOW", opened)
    transport(opt_in).launch(lane)
    monkeypatch.setitem(globals(), "NOW", opened + 1)
    [receipt] = _receipts(work_root)
    saved = receipt.read_bytes()
    assert _diagnosis(transport(opt_in).transport_status(lane)) == _READY_STATUS
    with pytest.raises(LaunchFailed, match="^grok-transport-spend-unprotected$"):
        transport(opt_in).launch(replace(lane, lane_id="lane-other"))
    receipt.write_bytes(saved.replace(lane.commits[0].encode(), b"0" * 40))
    with pytest.raises(LaunchFailed, match="^grok-send-receipt-binding-mismatch$"):
        transport(opt_in).launch(lane)
    receipt.write_bytes(b"{}")
    assert _diagnosis(transport(opt_in).transport_status(lane)) == ("refused", _PROTECTION, "spend-unprotected")
    with pytest.raises(LaunchFailed, match="^grok-transport-spend-unprotected$"):
        transport(opt_in).launch(lane)
    assert len(fake_cli.probes()) == len(fake_cli.invocations()) == 1 and fake_cli.reads() == []


def _with_other_account(opt_in: ProductionOptIn, tmp_path: Path) -> ProductionOptIn:
    other = _candidate(tmp_path / "other", "account-other")
    opt_in.evidence.enroll(other, "login-other")
    return replace(
        opt_in, candidates=(*opt_in.candidates, other),
        states=_reader(**{ACCOUNT: AccountState(), "account-other": AccountState()}),
    )


@pytest.mark.parametrize("closed_account_sent", [True, False])
def test_transport_spend_cutoff_keeps_the_receipt_account(
    closed_account_sent: bool, ready: Any, transport: Any, fake_cli: _FakeCli, work_root: Path, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, opt_in = ready(proof=_proof(spend_blocked_until=NOW + 601, max_billable_seconds=600))
    both = _with_other_account(opt_in, tmp_path)
    sent = opt_in if closed_account_sent else replace(both, candidates=both.candidates[1:])
    prepared = grok_cli.plan_production_launch(lane, sent, now=NOW)
    assert isinstance(prepared, grok_cli.LaunchPreparation)
    launched = GrokCliSender(_config(fake_cli.binary, work_root)).send(
        prepared.launch_plan, contract=prepared.contract_decision
    )
    monkeypatch.setitem(globals(), "NOW", NOW + 1)

    assert transport(both).reconcile(lane) == launched
    assert len(fake_cli.invocations()) == 1 and fake_cli.reads() == []


@pytest.mark.parametrize("at_cutoff", [False, True])
def test_transport_recovers_on_the_receipt_account_after_load_changes(
    at_cutoff: bool, ready: Any, transport: Any, fake_cli: _FakeCli, work_root: Path, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, opt_in = ready(proof=_proof(spend_blocked_until=NOW + 601, max_billable_seconds=600))
    both = _with_other_account(opt_in, tmp_path)
    fake_cli.configure({"help": _LIVE_HELP, "exit_code": 1})
    with pytest.raises(RunnerOutage, match="^grok-send-cli-failed$"):
        transport(both).launch(lane)

    def loaded(state: AccountState) -> ProductionOptIn:
        return replace(both, states=_reader(**{ACCOUNT: state, "account-other": AccountState()}))

    busy = loaded(AccountState(running=1))
    saved_account = GrokCliSender(_config(fake_cli.binary, work_root)).saved_account
    unsent = grok_cli.plan_production_launch(
        replace(lane, lane_id="lane-other"), busy, now=NOW, saved_account=saved_account
    )
    assert isinstance(unsent, grok_cli.LaunchPreparation) and unsent.launch_plan.account == "account-other"

    if at_cutoff:
        monkeypatch.setitem(globals(), "NOW", NOW + 1)
    run = {
        "id": "run-7481", "account": ACCOUNT, "lane_id": lane.lane_id, "environment": lane.environment_name,
        "head": lane.commits[0], "repo": lane.repo, "url": "https://grok.x.ai/runs/run-7481",
    }
    with pytest.raises(RunnerOutage, match="^grok-send-submission-unresolved$"):
        transport(busy).launch(lane)
    fake_cli.configure({
        "help": _LIVE_HELP, "stdout": json.dumps(_SEND_REPLY), "get": json.dumps(run),
        "list_stdout": json.dumps({"runs": [run], "next_cursor": None}),
    })
    with pytest.raises(LaunchFailed, match="^grok-send-receipt-binding-mismatch$"):
        transport(loaded(AccountState(paused=True))).reconcile(lane)
    assert fake_cli.reads() == [] and _receipt_state(work_root) == "submitting"

    adopted = transport(busy).reconcile(lane)
    assert adopted == Launched(agent_id=run["id"], url=run["url"]) and adopted.adopted is True
    assert transport(busy).launch(lane) == adopted
    assert len(fake_cli.reads()) == 2 and len(fake_cli.probes()) == len(fake_cli.invocations()) == 1


_SIGNED_IN = (0, b'{"status": "authenticated", "isAuthenticated": true}')
_SIGNED_OUT = (0, b'{"status": "unauthenticated", "isAuthenticated": false}')


def test_transport_rejects_invalid_binding_before_send(
    ready: Any, transport: Any, tmp_path: Path, work_root: Path, fake_cli: _FakeCli
) -> None:
    lane, opt_in = ready(model_params=(("effort", "extra"),), proof=_proof(listing=[_row(efforts=["extra"])]))
    lifecycle, _, _ = _make_lifecycle(tmp_path, {}, bind=False, work_root=work_root)
    runner = transport(opt_in, lifecycle)
    for act in (runner.launch, runner.reconcile):
        with pytest.raises(LaunchFailed, match="^grok-transport-invalid-binding$"):
            act(lane)
    assert _cli_calls(fake_cli) == (0, 0, 0) and _receipts(work_root) == []


def test_transport_recovers_after_binding_write_failure(
    ready: Any, transport: Any, tmp_path: Path, work_root: Path, fake_cli: _FakeCli
) -> None:
    lane, opt_in = ready()
    lifecycle, _, _ = _account_lifecycle(tmp_path, {"help": _raw(STOP_HELP)}, work_root)
    runner = transport(opt_in, lifecycle)
    blocked = work_root / "runs"
    blocked.touch()
    with pytest.raises(RunnerOutage) as exc:
        runner.launch(lane)
    assert submission_uncertain(exc.value) and _receipt_state(work_root) == "launched"
    assert runner.describe(_SEND_REPLY["id"]) == AgentInfo("unknown", f"grok-cli-{opt_in.cli_version}")
    blocked.unlink()
    adopted = runner.launch(lane)
    assert adopted.adopted is True and lifecycle.load_state(adopted.agent_id) is not None
    assert len(fake_cli.invocations()) == 1


def test_transport_stop_never_reports_unconfirmed_end(
    ready: Any, transport: Any, tmp_path: Path, work_root: Path, fake_cli: _FakeCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, opt_in = ready(model_params=_PINNED_PARAMS)
    agent = _SEND_REPLY["id"]
    lifecycle, log, _ = _account_lifecycle(tmp_path, {"help": _raw(STOP_HELP)}, work_root)
    assert transport(opt_in, lifecycle).launch(lane).agent_id == agent
    log.unlink()
    # The installed CLI loses its stop command after the launch.
    lifecycle, log, _ = _account_lifecycle(tmp_path, {"help": _raw(CLAP_CLOUD_HELP)}, work_root)
    runner = transport(opt_in, lifecycle)
    expected = BoundRun(agent, agent, ACCOUNT, RequestedProfile(lane.model, "high"))
    assert lifecycle.load_state(agent) == PersistedRunState(expected)

    monkeypatch.setattr(subprocess, "Popen", _POPEN_WITHOUT_SENDER_GUARD)
    for receipt in (None, AttendedStopReceipt(agent, ACCOUNT, True)):
        with pytest.raises(LaunchFailed, match="^unattended-stop-refused: "):
            runner.stop(agent, attended_receipt=receipt)
        refused = lifecycle.load_state(agent)
        assert refused and refused.stop and refused.stop.status == "refused"
        assert runner.status(agent) == "running"
    with pytest.raises(LaunchFailed, match="^grok-transport-ping-refused: "):
        runner.ping()
    assert _argvs(log) == [["cloud", "--help"]] * 3

    def observation(status: str) -> dict[str, Any]:
        row = _item(agent, ACCOUNT, status, machine="worker-1", cli_version="1.4.0")
        return {"get": _j(row), "list": _j(_page([row]))}

    active = observation("running")
    scenario = _stop_scenario(
        [active, active, active, observation("stopped")],
        stop=_j({"id": agent, "account": ACCOUNT, "acknowledged": True}),
    )
    lifecycle, _, _ = _account_lifecycle(tmp_path, scenario, work_root)
    runner = transport(opt_in, lifecycle)
    with pytest.raises(RunnerOutage, match="^stop-unconfirmed: unbound-run$"):
        runner.stop("missing")
    with pytest.raises(RunnerOutage, match="^stop-unconfirmed: acknowledged-still-active$"):
        runner.stop(agent)
    saved = lifecycle.load_state(agent)
    assert saved and saved.stop and saved.stop.status == "unconfirmed"
    assert saved.observation and saved.observation.state == "active"
    assert runner.status(agent) == "running"
    for adopt in (runner.launch, runner.reconcile):
        assert adopt(lane).adopted is True
        assert lifecycle.load_state(agent) == saved
    assert len(fake_cli.invocations()) == 1

    disabled = transport(replace(opt_in, enabled=False), lifecycle)
    assert disabled.stop(agent) is None
    confirmed = lifecycle.load_state(agent)
    assert confirmed and confirmed.stop and confirmed.stop.status == "confirmed"
    restarted, _, _ = _account_lifecycle(tmp_path, {}, work_root)
    fresh = transport(opt_in, restarted)
    assert fresh.describe(agent) == AgentInfo("worker-1", "grok-cli-1.4.0")
    assert fresh.status(agent) == "running"


def test_transport_validates_stop_and_ping_before_cli(
    ready: Any, transport: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, opt_in = ready()
    monkeypatch.setattr(subprocess, "Popen", _POPEN_WITHOUT_SENDER_GUARD)
    lifecycle, log, _ = _make_lifecycle(tmp_path, {"help": _raw(STOP_HELP)}, bind=False)
    version = f"grok-cli-{opt_in.cli_version}"
    bare = transport(opt_in)
    assert bare.describe(AGENT_ID) == AgentInfo("unknown", version)
    with pytest.raises(LaunchFailed, match="^grok-transport-stop-unconfigured$"):
        bare.stop(AGENT_ID)
    with pytest.raises(LaunchFailed, match="^grok-transport-stop-unconfigured$"):
        bare.ping()
    assert bare.status(AGENT_ID) == "running"
    runner = transport(opt_in, lifecycle)
    for bad in (" ", None, 7):
        with pytest.raises(LaunchFailed, match="^grok-transport-invalid-agent-id$"):
            runner.stop(bad)
        assert runner.describe(bad) == AgentInfo("unknown", version)
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        runner.stop(AGENT_ID, attended_receipt=True)
    for invalid, code in (
        (None, "invalid-opt-in"),
        (replace(opt_in, approved_models=frozenset()), "missing-pin"),
        (replace(opt_in, operator_pin=PinRequest("auto")), "auto"),
    ):
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$"):
            transport(invalid, lifecycle).ping()
    assert not log.exists()
    assert runner.ping() == version
    assert transport(replace(opt_in, operator_pin=PinRequest(lane.model)), lifecycle).ping() == version
    assert _argvs(log) == [["cloud", "--help"]] * 2


def test_for_host_factory_builds_transport_without_enabling(
    ready: Any, tmp_path: Path, work_root: Path, fake_cli: _FakeCli, no_rest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, opt_in = ready()
    _allow_lifecycle_cli(monkeypatch)
    monkeypatch.setattr(time, "time", lambda: NOW)
    fake_cli.configure({"help": _LIVE_HELP, "stdout": json.dumps(_SEND_REPLY)})
    sender = GrokCliSender(_config(fake_cli.binary, work_root))
    lifecycle, log, _ = _account_lifecycle(tmp_path, {"help": _raw(STOP_HELP)}, work_root)
    machines = MachinesConfig()
    invalid_reader: Any = object()
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        grok_cli.for_host_factory(opt_in, sender, clock=invalid_reader)
    for refused, code in (
        (replace(opt_in, enabled=False), "opt-in-disabled"),
        (_with_2_0_25_help(opt_in, _clap_help()), "contract-unverified"),
    ):
        build = grok_cli.for_host_factory(refused, sender, lifecycle=lifecycle, clock=lambda: NOW)
        blocked = build(machines, None)
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$"):
            blocked.launch(lane)
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$"):
            blocked.ping()
    assert not log.exists()
    state, login = AccountState(paused=True), _SIGNED_OUT
    factory = grok_cli.for_host_factory(
        opt_in, sender, lifecycle=lifecycle, read_status=lambda key: login, clock=lambda: NOW
    )
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        factory(machines, invalid_reader)
    assert "grok-cli" not in registered() and "grok-cli" not in qa_runners._FOR_HOST
    monkeypatch.setitem(qa_runners._FOR_HOST, "grok-cli", factory)
    runner = qa_runners.create_for_host("grok-cli", machines, lambda accounts: {ACCOUNT: state})
    assert isinstance(runner, GrokCliTransport)
    with pytest.raises(LaunchFailed, match="^grok-transport-paused$"):
        runner.launch(lane)
    state = AccountState()
    with pytest.raises(LaunchFailed, match="^grok-transport-signed-out$"):
        runner.launch(lane)
    assert _cli_calls(fake_cli) == (0, 0, 0)
    login = _SIGNED_IN
    agent = runner.launch(lane).agent_id
    bound = BoundRun(agent, agent, ACCOUNT, RequestedProfile(lane.model))
    assert lifecycle.load_state(agent) == PersistedRunState(bound)
    assert len(fake_cli.invocations()) == 1 and "grok-cli" not in registered()


# A send receipt names one ID, so a personal run's agent ID is also its remote run ID.
AGENT_ID = BC_ID
BINDING = replace(_SEPARATE_BINDING, attempt_id=AGENT_ID)
BOUND = replace(_SEPARATE_BOUND, agent_id=AGENT_ID)


class _Observed:
    def __init__(self, root: Path, sender: GrokCliSender) -> None:
        root.mkdir()
        self.root, self.sender = root, sender
        self.lifecycle, self.log = _bound_reader(root)
        self.lifecycle.register_run(BOUND)
        home, grok_home = str(root / "isolated-home"), str(root / "cli-home")
        key = measure_profile(ChildProfile(home, grok_home))
        assert isinstance(key, ProfileKey)
        lane = replace(
            _lane(PROFILE.requested_model, (("effort", PROFILE.requested_effort),)),
            environment_name=PROFILE.environment_name,
        )
        plan = replace(
            _launch_plan(), lane=lane, account=PROFILE.account,
            environment_fingerprint=environment_fingerprint(PROVIDER, PROFILE.environment_name),
            env=(("HOME", home), ("GROK_HOME", grok_home)),
        )
        self.saved: Any = SavedAttempt(BINDING, PROFILE, key, plan)
        evidence = Evidence()
        evidence.logins[key] = [LoginEvidence(key, "login-observed", NOW)]
        evidence.bindings["login-observed"] = [LoginBinding("login-observed", PROFILE.account, "scope", NOW)]
        self.opt_in: Any = SimpleNamespace(evidence=evidence)
        with grok_cli_send._open_lanes(Path(sender.config.work_root), None) as lanes:
            grok_cli_send._write_receipt(
                lanes, grok_cli_send._receipt_stem(lane.lane_id), grok_cli_send._binding(plan),
                Launched(AGENT_ID, f"https://grok.x.ai/runs/{AGENT_ID}"),
                owner=grok_cli_send.SendOwner(login_digest("login-observed"), key),
            )
        self.agent_id: Any = AGENT_ID
        self.status_result: Any = _SIGNED_IN
        self.status_reads: list[ProfileKey] = []
        self.wiring: dict[str, Any] = {
            "lifecycle": self.lifecycle, "attempts": lambda _agent_id: self.saved, "read_status": self.read_status,
        }

    def read_status(self, key: ProfileKey) -> tuple[int, bytes]:
        self.status_reads.append(key)
        return self.status_result

    def replies(self, **replies: str) -> None:
        self.wiring["lifecycle"], _ = _bound_reader(self.root, **{k: _raw(v) for k, v in replies.items()})

    def change_plan(self, **changes: Any) -> None:
        self.saved = replace(self.saved, plan=replace(self.saved.plan, **changes))

    def swap_grok_home(self) -> None:
        (self.root / "cli-home").rename(self.root / "moved")
        (self.root / "cli-home").mkdir()

    def transport(self) -> GrokCliTransport:
        return GrokCliTransport(self.opt_in, self.sender, **self.wiring)

    def cli_calls(self) -> list[list[str]]:
        return [json.loads(row)["argv"] for row in self.log.read_text().splitlines()] if self.log.exists() else []


@pytest.fixture
def observed(
    tmp_path: Path, fake_cli: _FakeCli, work_root: Path, no_rest: None, monkeypatch: pytest.MonkeyPatch
) -> _Observed:
    monkeypatch.setattr(subprocess, "Popen", _POPEN_WITHOUT_SENDER_GUARD)
    return _Observed(tmp_path / "observed", GrokCliSender(_config(fake_cli.binary, work_root)))


_READ_PAIR = [
    ["cloud", "get", BC_ID, "--format", "json"],
    ["cloud", "list", "--limit", "20", "--status", "all", "--format", "json"],
]


def test_status_and_restart_share_versioned_decoder(observed: _Observed, monkeypatch: pytest.MonkeyPatch) -> None:
    decoded: list[object] = []
    decode = grok_cli_observer.observe_versioned_records

    def spy(*args: Any, **kwargs: Any) -> Any:
        decoded.append((args, kwargs))
        return decode(*args, **kwargs)

    monkeypatch.setattr(grok_cli_observer, "observe_versioned_records", spy)
    saved_state = observed.lifecycle.load_state(AGENT_ID)

    polled = observed.transport().observe(AGENT_ID)
    observed.wiring["lifecycle"] = GrokCliLifecycle(observed.lifecycle._config)
    restarted = observed.transport()

    assert restarted.observe(AGENT_ID) == polled
    assert (polled.state, polled.reason, polled.terminal_observed) == ("ended", "matched-terminal", True)
    assert len(decoded) == 2 and decoded[0] == decoded[1]
    assert restarted.status(AGENT_ID) == "ended"
    assert observed.cli_calls() == _READ_PAIR * 3
    assert observed.status_reads == [observed.saved.profile_key] * 3
    assert saved_state is not None and observed.wiring["lifecycle"].load_state(AGENT_ID) == saved_state

    assert polled.absence_proven is False and polled.claims == DownstreamClaims()
    assert polled.attribution.served.model_status == "unknown"
    private = (AGENT_ID, BC_ID, WORKFLOW_ID, SESSION_ID, PROFILE.account, "secret brief", str(observed.root))
    assert not any(value in repr(shown) for value in private for shown in (polled, observed.saved))
    assert "grok-cli" not in registered()


def _bypassed(cls: type, **values: object) -> Any:
    made = object.__new__(cls)
    for name, value in values.items():
        object.__setattr__(made, name, value)
    return made


class _SubProfile(TrustedProfile):
    pass


def _set(name: str, value: object) -> Callable[[_Observed], None]:
    return lambda observed: setattr(observed, name, value)


def _wire(**changes: Any) -> Callable[[_Observed], None]:
    return lambda observed: observed.wiring.update(changes)


def _save(**changes: Any) -> Callable[[_Observed], None]:
    return lambda observed: setattr(observed, "saved", replace(observed.saved, **changes))


def _plan_with(**changes: Any) -> Callable[[_Observed], None]:
    return lambda observed: observed.change_plan(**changes)


def _lane_with(**changes: Any) -> Callable[[_Observed], None]:
    return lambda observed: observed.change_plan(lane=replace(observed.saved.plan.lane, **changes))


def _env_with(edit: Callable[[tuple[Any, ...]], Any]) -> Callable[[_Observed], None]:
    return lambda observed: observed.change_plan(env=edit(observed.saved.plan.env))


def _replies(**replies: str) -> Callable[[_Observed], None]:
    return lambda observed: observed.replies(**replies)


def _lifecycle_with(**changes: Any) -> Callable[[_Observed], None]:
    return lambda observed: observed.wiring.update(
        lifecycle=GrokCliLifecycle(replace(observed.lifecycle._config, **changes))
    )


def _raises(*_args: object) -> Any:
    raise RuntimeError("unreadable")


def _other_directory(observed: _Observed) -> str:
    other = observed.root / "other"
    other.mkdir()
    return str(other)


def _wrong_directory(observed: _Observed) -> None:
    home, _ = observed.saved.plan.env
    observed.change_plan(env=(home, ("GROK_HOME", _other_directory(observed))))


def _wrong_lifecycle_profile(observed: _Observed) -> None:
    _lifecycle_with(extra_env={"GROK_HOME": _other_directory(observed)})(observed)


def _swap_during_login(observed: _Observed) -> None:
    def read(_key: ProfileKey) -> tuple[int, bytes]:
        observed.swap_grok_home()
        return _SIGNED_IN

    observed.wiring["read_status"] = read


def _drop_receipt(observed: _Observed) -> None:
    _lifecycle_with(work_root=observed.root / "empty")(observed)


def _change_receipt(**changes: Any) -> Callable[[_Observed], None]:
    return lambda observed: observed.lifecycle.register_run(replace(BOUND, **changes))


_NO_IO, _LOGIN_ONLY, _GET_ONLY, _BOTH = (0, 0), (1, 0), (1, 1), (1, 2)
_ROWS = LIST.splitlines(keepends=True)
_OTHER_ROWS = "".join(row for row in _ROWS if BC_ID not in row)


@pytest.mark.parametrize(
    ("arrange", "reason", "io"),
    [
        pytest.param(lambda _observed: None, "matched-terminal", _BOTH, id="valid"),
        pytest.param(_wire(lifecycle=None), "absent-binding", _NO_IO, id="no-lifecycle"),
        pytest.param(_wire(attempts=None), "absent-binding", _NO_IO, id="no-attempts"),
        pytest.param(_wire(attempts=_raises), "absent-binding", _NO_IO, id="attempts-raises"),
        pytest.param(_set("agent_id", " "), "absent-binding", _NO_IO, id="blank-agent"),
        pytest.param(_set("agent_id", 7), "absent-binding", _NO_IO, id="non-str-agent"),
        pytest.param(_set("agent_id", "agent-other"), "absent-binding", _NO_IO, id="other-agent"),
        pytest.param(_set("saved", None), "absent-binding", _NO_IO, id="no-attempt"),
        pytest.param(_set("saved", _bypassed(SavedAttempt)), "absent-binding", _NO_IO, id="bypassed-attempt"),
        pytest.param(_save(cli_version="2.0.26"), "unsupported-cli-version", _NO_IO, id="attempt-version"),
        pytest.param(_save(cli_version=None), "unsupported-cli-version", _NO_IO, id="attempt-version-type"),
        pytest.param(_save(binding=None), "absent-binding", _NO_IO, id="no-binding"),
        pytest.param(
            _save(binding=_bypassed(AttemptBinding, attempt_id=AGENT_ID)), "absent-binding", _NO_IO,
            id="bypassed-binding",
        ),
        pytest.param(
            _save(binding=replace(BINDING, attempt_id="changed")), "absent-binding", _NO_IO, id="binding-attempt"
        ),
        pytest.param(
            _save(profile=replace(PROFILE, environment_name="other")), "absent-binding", _NO_IO, id="profile-drift"
        ),
        pytest.param(
            _save(binding=replace(BINDING, profile=replace(PROFILE, environment_name="other"))),
            "absent-binding", _NO_IO, id="binding-profile-drift",
        ),
        pytest.param(
            _save(profile=_SubProfile(**vars(PROFILE)), binding=replace(BINDING, profile=_SubProfile(**vars(PROFILE)))),
            "absent-binding", _NO_IO, id="profile-subclass",
        ),
        pytest.param(_save(profile=_bypassed(TrustedProfile)), "absent-binding", _NO_IO, id="bypassed-profile"),
        pytest.param(_save(profile_key=None), "absent-binding", _NO_IO, id="no-profile-key"),
        pytest.param(_save(profile_key=ProfileKey((1, 1), (2, 2))), "absent-binding", _NO_IO, id="wrong-profile-key"),
        pytest.param(_save(plan=None), "absent-binding", _NO_IO, id="no-plan"),
        pytest.param(_save(plan=_bypassed(LaunchPlan)), "absent-binding", _NO_IO, id="bypassed-plan"),
        pytest.param(_plan_with(lane=None), "absent-binding", _NO_IO, id="no-lane"),
        pytest.param(_plan_with(account="other"), "absent-binding", _NO_IO, id="plan-account"),
        pytest.param(_plan_with(environment_fingerprint="other"), "absent-binding", _NO_IO, id="plan-fingerprint"),
        pytest.param(_lane_with(environment_name="other"), "absent-binding", _NO_IO, id="plan-environment"),
        pytest.param(_lane_with(model="grok-4.7"), "absent-binding", _NO_IO, id="plan-model"),
        pytest.param(_lane_with(model=None), "absent-binding", _NO_IO, id="plan-no-model"),
        pytest.param(_lane_with(model_params=(("effort", "low"),)), "absent-binding", _NO_IO, id="plan-effort"),
        pytest.param(_lane_with(model_params=()), "absent-binding", _NO_IO, id="plan-no-effort"),
        pytest.param(_lane_with(model_params=(("effort",),)), "absent-binding", _NO_IO, id="plan-bad-params"),
        pytest.param(_env_with(list), "absent-binding", _NO_IO, id="env-not-tuple"),
        pytest.param(_env_with(lambda env: env[:1]), "absent-binding", _NO_IO, id="env-no-grok-home"),
        pytest.param(_env_with(lambda env: env[1:]), "absent-binding", _NO_IO, id="env-no-home"),
        pytest.param(_env_with(lambda env: (*env, env[0])), "absent-binding", _NO_IO, id="env-duplicate"),
        pytest.param(_env_with(lambda env: (*env, ("A",))), "absent-binding", _NO_IO, id="env-short-entry"),
        pytest.param(_env_with(lambda env: (*env, ("A", 1))), "absent-binding", _NO_IO, id="env-non-str"),
        pytest.param(_wrong_directory, "absent-binding", _NO_IO, id="env-wrong-directory"),
        pytest.param(_Observed.swap_grok_home, "absent-binding", _NO_IO, id="swapped-before-login"),
        pytest.param(_wire(read_status=None), "auth-failed", _NO_IO, id="no-login-reader"),
        pytest.param(_wire(read_status=_raises), "auth-failed", _NO_IO, id="login-raises"),
        pytest.param(_set("status_result", _SIGNED_OUT), "auth-failed", _LOGIN_ONLY, id="signed-out"),
        pytest.param(_set("status_result", (1, b"")), "auth-failed", _LOGIN_ONLY, id="login-fails"),
        pytest.param(_swap_during_login, "absent-binding", _NO_IO, id="swapped-during-login"),
        pytest.param(_wrong_lifecycle_profile, "absent-binding", _LOGIN_ONLY, id="lifecycle-profile"),
        pytest.param(
            _lifecycle_with(cli_version="2.0.26"), "unsupported-cli-version", _LOGIN_ONLY, id="lifecycle-version"
        ),
        pytest.param(_drop_receipt, "absent-binding", _LOGIN_ONLY, id="no-receipt"),
        pytest.param(_change_receipt(run_id="another"), "absent-binding", _LOGIN_ONLY, id="receipt-run"),
        pytest.param(_change_receipt(account="another"), "absent-binding", _LOGIN_ONLY, id="receipt-account"),
        pytest.param(
            _change_receipt(requested=RequestedProfile()), "absent-binding", _LOGIN_ONLY, id="receipt-profile"
        ),
        pytest.param(_replies(get="{"), "malformed", _BOTH, id="malformed-get"),
        pytest.param(_replies(listing="\n"), "no-remote-evidence", _BOTH, id="empty-list"),
        pytest.param(_replies(listing=_OTHER_ROWS), "not-listed", _BOTH, id="not-listed"),
        pytest.param(
            _replies(get=GET.replace("FINISHED", "RUNNING"), listing=GET.replace("FINISHED", "RUNNING")),
            "unrecognized-status", _BOTH, id="running",
        ),
        pytest.param(
            _replies(get=GET.replace("FINISHED", "RUNNING")), "conflicting-status", _BOTH, id="conflicting-status"
        ),
        *(
            pytest.param(
                _replies(get=GET.replace(f'"{flag}": false', f'"{flag}": true')), "contradictory-flags", _BOTH, id=flag
            )
            for flag in ("isKilled", "isArchived")
        ),
    ],
)
def test_terminal_only_with_valid_bindings(
    observed: _Observed, arrange: Callable[[_Observed], None], reason: str, io: tuple[int, int]
) -> None:
    arrange(observed)
    transport = observed.transport()

    seen = transport.observe(observed.agent_id)

    assert (len(observed.status_reads), len(observed.cli_calls())) == io
    terminal = reason == "matched-terminal"
    assert (seen.reason, seen.terminal_observed, seen.state == "ended") == (reason, terminal, terminal)
    assert seen.absence_proven is False and seen.claims == DownstreamClaims()
    assert transport.status(observed.agent_id) == ("ended" if terminal else "running")


@pytest.mark.parametrize("name", ["lifecycle", "attempts", "read_status", "read_synthetic", "clock"])
def test_transport_refuses_invalid_observation_wiring(observed: _Observed, name: str) -> None:
    observed.wiring[name] = object()
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        observed.transport()


def test_profile_swapped_between_binding_check_and_login_is_refused(
    observed: _Observed, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = grok_cli.whoami_gate

    def swap_then_gate(read: Any) -> Any:
        observed.swap_grok_home()
        return gate(read)

    monkeypatch.setattr(grok_cli, "whoami_gate", swap_then_gate)
    seen = observed.transport().observe(AGENT_ID)
    assert (seen.reason, seen.terminal_observed) == ("absent-binding", False)
    assert observed.status_reads == [] and observed.cli_calls() == []


_CLOUD_REPLY = {"id": "bc-7525", "url": "https://grok.x.ai/runs/bc-7525"}


class _CloudWorker:
    def __init__(self, tmp_path: Path, fake_cli: _FakeCli, work_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.cli, self.cli_root, self.rest_root = fake_cli, work_root, tmp_path / "rest-root"
        self.patch, self.tmp_path = monkeypatch, tmp_path
        self.state, self.login = AccountState(), _SIGNED_IN
        self.accounts: dict[str, AccountState] | None = None
        self.sender = GrokCliSender(_config(fake_cli.binary, work_root))
        self.use_lifecycle({"help": _raw(STOP_HELP)})
        monkeypatch.setenv(cursor_cloud.WORK_ROOT_ENV, str(self.rest_root))
        monkeypatch.setenv(cursor_cloud.DEFAULT_KEY_ENV, "test-cursor-key")
        self.switch("on")

    def use_lifecycle(self, scenario: dict[str, Any]) -> None:
        self.lifecycle, self.lifecycle_log, _ = _account_lifecycle(self.tmp_path, scenario, self.cli_root)

    def switch(self, value: str | None) -> None:
        if value is None:
            self.patch.delenv(grok_cli.PERSONAL_CLI_ENV, raising=False)
        else:
            self.patch.setenv(grok_cli.PERSONAL_CLI_ENV, value)

    def source(self, opt_in: object, **changes: Any) -> grok_cli.PersonalCliSource:
        fields = {
            "sender": self.sender, "read_status": lambda _key: self.login, "lifecycle": self.lifecycle,
            "clock": lambda: NOW, **changes,
        }
        return grok_cli.PersonalCliSource(opt_in, **fields)

    def runner(self, opt_in: object, **source: Any) -> CursorCloudRunner:
        built = cursor_cloud.create_for_worker(
            lambda _names: self.accounts or {ACCOUNT: self.state}, personal_cli=self.source(opt_in, **source)
        )
        assert built._allow_new_api_launches is False
        return built

    def refuses(self, opt_in: object, lane: Lane, code: str, *, uncertain: bool = False) -> None:
        calls = (self.cli.reads(), self.cli.invocations(), _receipts(self.cli_root))
        with pytest.raises(RunnerOutage, match=f"^grok-{code}$") as info:
            self.runner(opt_in).launch(lane)
        assert submission_uncertain(info.value) is uncertain
        assert (self.cli.reads(), self.cli.invocations(), _receipts(self.cli_root)) == calls


@pytest.fixture
def cloud_worker(
    tmp_path: Path, fake_cli: _FakeCli, work_root: Path, no_rest: None, monkeypatch: pytest.MonkeyPatch
) -> _CloudWorker:
    def refuse(_self: object, method: str, path: str, **_kwargs: object) -> None:
        raise AssertionError(f"unexpected REST call: {method} {path}")

    _allow_lifecycle_cli(monkeypatch)
    monkeypatch.setattr(CursorCloudRunner, "_request", refuse)
    monkeypatch.setattr(time, "time", lambda: NOW)
    fake_cli.configure({"help": _LIVE_HELP, "stdout": json.dumps(_CLOUD_REPLY)})
    return _CloudWorker(tmp_path, fake_cli, work_root, monkeypatch)


@pytest.mark.parametrize(
    ("model", "operator_pin"), [("grok-4.7", None), (None, OPERATOR_PIN)], ids=["project-pin", "operator-pin"]
)
def test_cursor_cloud_worker_sends_once_with_a_verified_pin(
    ready: Any, cloud_worker: _CloudWorker, model: str | None, operator_pin: PinRequest | None
) -> None:
    lane, opt_in = ready(model, operator_pin=operator_pin)
    launched = cloud_worker.runner(opt_in).launch(lane)
    assert launched == Launched(_CLOUD_REPLY["id"], _CLOUD_REPLY["url"]) and launched.adopted is False
    again = cloud_worker.runner(opt_in).launch(lane)
    assert again == launched and again.adopted is True
    [send] = cloud_worker.cli.invocations()
    assert "--stdin" in send["argv"] and _READY_BRIEF in send["stdin"]
    assert not any(_READY_BRIEF in value for value in (*send["argv"], *send["env"].values()))
    assert not list(cloud_worker.rest_root.glob("lanes/*.json"))
    if operator_pin is not None:
        cloud_worker.refuses(replace(opt_in, operator_pin=None), replace(lane, lane_id="other"), "transport-missing-pin")
    cloud_worker.patch.setattr(subprocess, "Popen", _POPEN_WITHOUT_SENDER_GUARD)
    assert cloud_worker.runner(opt_in).ping() == f"grok-cli-{opt_in.cli_version}"


@pytest.mark.parametrize(("gate", "remove", "code"), _REMOVALS, ids=[gate for gate, _, _ in _REMOVALS])
def test_cursor_cloud_worker_blocks_each_removed_proof(
    ready: Any, cloud_worker: _CloudWorker, gate: str, remove: Any, code: str
) -> None:
    lane, opt_in = ready()
    refused_lane, refused = remove(lane, opt_in)
    cloud_worker.refuses(refused, refused_lane, f"transport-{code}")
    assert _cli_calls(cloud_worker.cli) == (0, 0, 0) and _receipts(cloud_worker.cli_root) == []
    assert cloud_worker.runner(opt_in).launch(lane).adopted is False


@pytest.mark.parametrize(
    ("help_fixtures", "model_params", "reasons", "rejected"),
    [
        *(
            pytest.param(shape, params, reasons, rejected, id=f"{name}-{pin}")
            for name, shape in (("clap", _clap_help()), ("legacy", grok_cli_2_0_25_help()))
            for pin, params, reasons, rejected in (
                ("bare-pin", (), _HELP_ONLY_REASONS, ()),
                (
                    "pinned-params", _PINNED_PARAMS,
                    tuple(sorted((*_HELP_ONLY_REASONS, "incompatible-requested-flags", "unsupported-pin-or-param"))),
                    ("--effort", "--speed"),
                ),
            )
        ),
        *(pytest.param(*case.values, (), ("ambiguous-help",), (), id=f"malformed-{case.id}")
          for case in MALFORMED_2_0_25_HELP),
    ],
)
def test_cursor_cloud_worker_never_submits_from_2_0_25_help(
    ready: Any, cloud_worker: _CloudWorker, monkeypatch: pytest.MonkeyPatch,
    help_fixtures: HelpFixtures, model_params: Any, reasons: tuple[str, ...], rejected: tuple[str, ...],
) -> None:
    decisions: list[ContractDecision] = []
    evaluate = grok_cli.evaluate_versioned_contract

    def spy(*args: Any, **kwargs: Any) -> ContractDecision:
        decisions.append(evaluate(*args, **kwargs))
        return decisions[-1]

    monkeypatch.setattr(grok_cli, "evaluate_versioned_contract", spy)
    lane, opt_in = ready(model_params=model_params)
    cloud_worker.refuses(_with_2_0_25_help(opt_in, help_fixtures), lane, "transport-contract-unverified")
    [decision] = decisions
    assert (decision.status, decision.reasons, decision.rejected_flags) == ("unverified", reasons, rejected)
    assert _cli_calls(cloud_worker.cli) == (0, 0, 0) and _receipts(cloud_worker.cli_root) == []


def test_cursor_cloud_worker_refuses_pilot_pass_and_env_alone(ready: Any, cloud_worker: _CloudWorker) -> None:
    lane, opt_in = ready()
    pilot_only = replace(opt_in, proof_bundle=ProductionProofBundle(pilot_report=_PILOT_AUDIT))
    for refused in (_PILOT_AUDIT, pilot_only):
        cloud_worker.refuses(refused, lane, "transport-pilot-pass-only")
    cloud_worker.refuses(replace(opt_in, candidates=iter(opt_in.candidates)), lane, "transport-invalid-opt-in")
    unconfigured = qa_runners.create_for_host("cursor-cloud", MachinesConfig(), lambda _names: {ACCOUNT: AccountState()})
    for act in (lambda: unconfigured.launch(lane), unconfigured.ping):
        with pytest.raises(RunnerOutage, match=f"^{cursor_cloud.METERED_API_LAUNCH_DISABLED_REASON}$"):
            act()
    assert _cli_calls(cloud_worker.cli) == (0, 0, 0)


@pytest.mark.parametrize("value", [None, "", "off", "ON", "1", "on "])
def test_cursor_cloud_worker_rollback_keeps_control_of_sent_runs(
    ready: Any, cloud_worker: _CloudWorker, value: str | None
) -> None:
    lane, opt_in = ready()
    agent = cloud_worker.runner(opt_in).launch(lane).agent_id
    cloud_worker.switch(value)
    cloud_worker.refuses(opt_in, replace(lane, lane_id="fresh"), "transport-opt-in-disabled")
    adopted = cloud_worker.runner(opt_in).launch(lane)
    assert adopted.agent_id == agent and adopted.adopted is True and len(cloud_worker.cli.invocations()) == 1

    cloud_worker.patch.setattr(subprocess, "Popen", _POPEN_WITHOUT_SENDER_GUARD)

    def observation(status: str) -> dict[str, Any]:
        row = _item(agent, ACCOUNT, status, machine="worker-1", cli_version="1.4.0")
        return {"get": _j(row), "list": _j(_page([row]))}

    cloud_worker.use_lifecycle(_stop_scenario(
        [observation("running"), observation("stopped")],
        stop=_j({"id": agent, "account": ACCOUNT, "acknowledged": True}),
    ))
    rolled_back = cloud_worker.runner(opt_in)
    with pytest.raises(RunnerOutage, match="^grok-transport-opt-in-disabled$"):
        rolled_back.ping()
    assert rolled_back.status(agent) == "running" and rolled_back.activity(agent) == []
    rolled_back.stop(agent)
    saved = cloud_worker.lifecycle.load_state(agent)
    assert saved and saved.stop and saved.stop.status == "confirmed"
    assert rolled_back.describe(agent) == AgentInfo("worker-1", "grok-cli-1.4.0")


def test_cursor_cloud_worker_holds_a_lane_with_any_cli_receipt(ready: Any, cloud_worker: _CloudWorker) -> None:
    lane, opt_in = ready()
    cloud_worker.cli.configure({"help": _LIVE_HELP, "exit_code": 1})
    with pytest.raises(RunnerOutage, match="^grok-send-cli-failed$") as info:
        cloud_worker.runner(opt_in).launch(lane)
    assert submission_uncertain(info.value)
    unproved = replace(opt_in, proof_bundle=None)
    cloud_worker.refuses(unproved, lane, "transport-missing-proof", uncertain=True)
    [receipt] = _receipts(cloud_worker.cli_root)
    receipt.write_text("{", encoding="utf-8")
    cloud_worker.refuses(unproved, lane, "transport-missing-proof", uncertain=True)
    receipt.rename(receipt.with_suffix(".pending"))
    cloud_worker.refuses(unproved, lane, "transport-missing-proof", uncertain=True)
    assert len(cloud_worker.cli.invocations()) == 1


def test_cursor_cloud_worker_uses_live_policy_login_and_cli(
    ready: Any, cloud_worker: _CloudWorker, tmp_path: Path
) -> None:
    lane, opt_in = ready()
    for state, login, code in (
        (AccountState(paused=True), _SIGNED_IN, "paused"),
        (AccountState(limited=True), _SIGNED_IN, "exhausted"),
        (AccountState(), _SIGNED_OUT, "signed-out"),
    ):
        cloud_worker.state, cloud_worker.login = state, login
        cloud_worker.refuses(opt_in, lane, f"transport-{code}")
    cloud_worker.state, cloud_worker.login = AccountState(), _SIGNED_IN
    for changes, code in (
        ({"recorded_at": NOW - _BOUND_MAX_AGE - 1}, "stale-proof"), ({"head": "wrong-head"}, "scope-mismatch"),
    ):
        cloud_worker.refuses(_with_proof(opt_in, "billing", **changes), lane, f"transport-{code}")
    other = _candidate(tmp_path / "other", "personal-other")
    swapped = replace(opt_in, candidates=(replace(opt_in.candidates[0], profile=other.profile),))
    opt_in.evidence.enroll(other, "login-other")
    cloud_worker.refuses(swapped, lane, "transport-swapped-profile")
    assert _cli_calls(cloud_worker.cli) == (0, 0, 0)
    cloud_worker.cli.configure({"help": _send_help(_LEGACY_MESSAGE_ROW), "stdout": json.dumps(_CLOUD_REPLY)})
    cloud_worker.refuses(opt_in, lane, "send-private-delivery-unavailable")
    assert len(cloud_worker.cli.probes()) == 1


def test_cursor_cloud_worker_refuses_unsafe_composition(
    ready: Any, cloud_worker: _CloudWorker, tmp_path: Path, work_root: Path
) -> None:
    _, opt_in = ready()

    def refused(act: Callable[[], object]) -> None:
        with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
            act()

    transport = cloud_worker.runner(opt_in)._personal_cli
    refused(lambda: CursorCloudRunner(allow_new_api_launches=True, personal_cli=transport))
    refused(lambda: CursorCloudRunner(allow_new_api_launches=False, personal_cli=object()))  # type: ignore[arg-type]
    refused(lambda: cloud_worker.runner(opt_in, read_status=None))
    refused(lambda: cloud_worker.runner(opt_in, lifecycle=None))
    in_memory, _, _ = _make_lifecycle(tmp_path, {}, bind=False)
    refused(lambda: cloud_worker.runner(opt_in, lifecycle=in_memory))
    separate, _, _ = _make_lifecycle(tmp_path, {}, bind=False, work_root=tmp_path / "runs-root")
    for rest_root in (work_root, work_root.parent, work_root / "rest", tmp_path / "runs-root"):
        cloud_worker.patch.setenv(cursor_cloud.WORK_ROOT_ENV, str(rest_root))
        refused(lambda: cloud_worker.runner(opt_in, lifecycle=separate))


def test_cursor_cloud_worker_adopts_rest_receipts_and_frees_the_rest_lock(
    ready: Any, cloud_worker: _CloudWorker
) -> None:
    lane, opt_in = ready()
    lanes = cloud_worker.rest_root / "lanes"
    lanes.mkdir(parents=True)
    stem = hashlib.sha256(lane.lane_id.encode()).hexdigest()[:24]
    receipt = {"lane_id": lane.lane_id, "agent_id": "bc-rest", "url": "https://cursor.com/agents/bc-rest"}
    (lanes / f"{stem}.json").write_text(json.dumps(receipt), encoding="utf-8")
    runner = cloud_worker.runner(opt_in)
    assert runner.launch(lane) == Launched("bc-rest", receipt["url"]) and _cli_calls(cloud_worker.cli) == (0, 0, 0)
    for act in (runner.status, runner.stop, runner.activity):
        with pytest.raises(AssertionError, match="^unexpected REST call: GET "):
            act("bc-rest")
    (lanes / f"{stem}.json").unlink()

    cloud_worker.cli.configure({
        "help": _LIVE_HELP, "stdout": json.dumps(_CLOUD_REPLY), "hold_dir": str(cloud_worker.cli.dir),
        "hold_send_only": True,
    })
    with ThreadPoolExecutor(max_workers=1) as pool:
        sent = pool.submit(runner.launch, lane)
        deadline = time.monotonic() + 10
        while not (held := list(cloud_worker.cli.dir.glob("send-*.pid"))):
            assert not sent.done() and time.monotonic() < deadline
            time.sleep(0.01)
        try:
            with (lanes / f"{stem}.lock").open() as rest_lock:
                fcntl.flock(rest_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert not cursor_cloud._thread_lock_for(lanes / f"{stem}.lock").locked()
            with (cloud_worker.cli_root / "lanes" / f"{stem}.lock").open() as cli_lock:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(cli_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            held[0].with_suffix(".release").touch()
        assert sent.result() == Launched(_CLOUD_REPLY["id"], _CLOUD_REPLY["url"])


def test_transport_owns_only_its_saved_runs(observed: _Observed, tmp_path: Path) -> None:
    transport = observed.transport()
    assert transport.owns(AGENT_ID) and not transport.owns("bc-other")
    assert not any(transport.owns(bad) for bad in ("", " ", "../v1\n", None))  # type: ignore[arg-type]
    [state] = observed.root.rglob("runs/*.json")
    state.write_text("{", encoding="utf-8")
    with pytest.raises(RunnerOutage, match="^grok-cli state: malformed$"):
        transport.owns(AGENT_ID)
    observed.wiring["lifecycle"] = GrokCliLifecycle(replace(observed.lifecycle._config, work_root=tmp_path / "empty"))
    assert observed.transport().owns(AGENT_ID)
    observed.wiring["attempts"] = _raises
    assert not observed.transport().owns(AGENT_ID)


def _hold(cloud_worker: _CloudWorker, act: Callable[[], object], change: Callable[[], None]) -> Any:
    """Run ``act`` and apply ``change`` while its live help probe is still running."""
    cloud_worker.cli.configure({
        "help": _LIVE_HELP, "stdout": json.dumps(_CLOUD_REPLY), "hold_dir": str(cloud_worker.cli.dir),
    })
    with ThreadPoolExecutor(max_workers=1) as pool:
        launched = pool.submit(act)
        deadline = time.monotonic() + 10
        while not (held := list(cloud_worker.cli.dir.glob("probe-*.pid"))):
            assert not launched.done() and time.monotonic() < deadline
            time.sleep(0.01)
        change()
        cloud_worker.cli.configure({"help": _LIVE_HELP, "stdout": json.dumps(_CLOUD_REPLY)})
        held[0].with_suffix(".release").touch()
        launched.exception()
    return launched


_MID_PROBE: dict[str, tuple[str | None, Callable[[_CloudWorker, ProductionOptIn], None]]] = {
    "unchanged": (None, lambda _worker, _opt_in: None),
    "binding-cleared": ("transport-changed-sign-in", lambda _worker, o: o.evidence.bindings.clear()),
    "signed-out": ("transport-signed-out", lambda worker, _: setattr(worker, "login", _SIGNED_OUT)),
    "paused": ("transport-paused", lambda worker, _: setattr(worker, "state", AccountState(paused=True))),
    "limited": ("transport-exhausted", lambda worker, _: setattr(worker, "state", AccountState(limited=True))),
    "rebound": ("transport-plan-drift", lambda _worker, o: o.evidence.enroll(o.candidates[0], "login-new")),
}


@pytest.mark.parametrize("case", _MID_PROBE)
def test_cursor_cloud_worker_rechecks_live_policy_after_the_probe(
    ready: Any, cloud_worker: _CloudWorker, case: str
) -> None:
    code, change = _MID_PROBE[case]
    lane, opt_in = ready()

    def apply() -> None:
        if case == "rebound":
            opt_in.evidence.logins.clear()
        change(cloud_worker, opt_in)

    launched = _hold(cloud_worker, lambda: cloud_worker.runner(opt_in).launch(lane), apply)
    if code is None:
        assert launched.result().adopted is False and len(cloud_worker.cli.invocations()) == 1
        return
    with pytest.raises(RunnerOutage, match=f"^grok-{code}$") as info:
        launched.result()
    assert not submission_uncertain(info.value)
    assert cloud_worker.cli.invocations() == [] and _receipts(cloud_worker.cli_root) == []


@pytest.mark.parametrize("elapsed", [1, 2], ids=["at-the-limit", "past-the-limit"])
@pytest.mark.parametrize("dated", ["billing", "unattended_cancellation", "login"])
def test_cursor_cloud_worker_rechecks_dated_proof_after_the_probe(
    ready: Any, cloud_worker: _CloudWorker, dated: str, elapsed: int
) -> None:
    lane, opt_in = ready()
    when = NOW - _BOUND_MAX_AGE + 1
    if dated == "login":
        for key, [record] in opt_in.evidence.logins.items():
            opt_in.evidence.logins[key] = [replace(record, observed_at=when)]
    else:
        served = replace(opt_in.proof_bundle.served_profile, started_at=when)
        opt_in = _with_proof(
            replace(opt_in, proof_bundle=replace(opt_in.proof_bundle, served_profile=served)), dated, recorded_at=when
        )
    live = {"now": NOW}
    runner = cloud_worker.runner(opt_in, clock=lambda: live["now"])
    launched = _hold(cloud_worker, lambda: runner.launch(lane), lambda: live.update(now=NOW + elapsed))
    if elapsed == 1:
        assert launched.result().adopted is False and len(cloud_worker.cli.invocations()) == 1
        return
    code = "stale-binding" if dated == "login" else "stale-proof"
    with pytest.raises(RunnerOutage, match=f"^grok-transport-{code}$") as info:
        launched.result()
    assert not submission_uncertain(info.value)
    assert cloud_worker.cli.invocations() == [] and _receipts(cloud_worker.cli_root) == []


def test_cursor_cloud_worker_keeps_the_planned_account_when_load_changes(
    ready: Any, cloud_worker: _CloudWorker, tmp_path: Path
) -> None:
    lane, opt_in = ready()
    both = _with_other_account(opt_in, tmp_path)
    states = {ACCOUNT: AccountState(), "account-other": AccountState(running=1)}
    cloud_worker.accounts = states
    launched = _hold(
        cloud_worker, lambda: cloud_worker.runner(both).launch(lane),
        lambda: states.update({ACCOUNT: AccountState(running=2)}),
    )
    assert launched.result().adopted is False
    [receipt] = _receipts(cloud_worker.cli_root)
    assert json.loads(receipt.read_bytes())["binding"]["account"] == ACCOUNT


@pytest.mark.parametrize(
    ("sender_help", "lifecycle_help", "sends"),
    [
        pytest.param(CLAP_CLOUD_HELP, CLAP_CLOUD_HELP, 0, id="no-stop-command"),
        pytest.param(CLAP_CLOUD_HELP, STOP_HELP, 0, id="launch-profile-cannot-stop"),
        pytest.param(STOP_HELP, CLAP_CLOUD_HELP, 0, id="lifecycle-cannot-stop"),
        pytest.param(CANCEL_HELP, CANCEL_HELP, 0, id="only-an-unapproved-command"),
        pytest.param(STOP_HELP, CANCEL_HELP, 0, id="lifecycle-uses-an-unapproved-command"),
        pytest.param(STOP_HELP, STOP_HELP, 1, id="approved-command"),
    ],
)
def test_cursor_cloud_worker_needs_the_approved_stop_command_installed(
    ready: Any, cloud_worker: _CloudWorker, sender_help: str, lifecycle_help: str, sends: int
) -> None:
    lane, opt_in = ready()
    cloud_worker.cli.configure({
        "help": _LIVE_HELP, "stdout": json.dumps(_CLOUD_REPLY), "cloud_help": sender_help,
    })
    cloud_worker.use_lifecycle({"help": _raw(lifecycle_help)})
    runner = cloud_worker.runner(opt_in)
    if sends:
        assert runner.launch(lane).adopted is False
    else:
        with pytest.raises(RunnerOutage, match="^grok-transport-consumer-gate-refused$") as info:
            runner.launch(lane)
        assert not submission_uncertain(info.value) and _receipts(cloud_worker.cli_root) == []
    assert len(cloud_worker.cli.invocations()) == sends


class _VerifiedLane:
    """The registered worker runner, given the verified fixture's lane under the queue's lane ID."""

    def __init__(self, runner: CursorCloudRunner, lane: Lane) -> None:
        self.runner, self.lane = runner, lane

    def __getattr__(self, name: str) -> Any:
        return getattr(self.runner, name)

    def launch(self, lane: Lane) -> Launched:
        return self.runner.launch(replace(self.lane, lane_id=lane.lane_id))

    def recover(self, lane: Lane) -> Launched | None:
        return self.runner.recover(replace(self.lane, lane_id=lane.lane_id))


class _Killed(BaseException):
    pass


class _QueuedLane:
    def __init__(
        self, tmp_path: Path, worker: _CloudWorker, lane: Lane, opt_in: ProductionOptIn,
        runners: tuple[str, ...] = ("cursor-cloud",),
    ) -> None:
        self.worker, self.lane, self.opt_in = worker, lane, opt_in
        self.lab = Lab(tmp_path / "lab", lanes=1, runners=runners, gate="block")
        self.lab.current_head = lane.commits[0]
        self.job = self.lab.enqueue(ids=1, runner="cursor-cloud", head=lane.commits[0])
        self.lab.silent.add((0, 1))
        self.restart()

    def restart(self, runner: CursorCloudRunner | None = None) -> None:
        built = runner or self.worker.runner(self.opt_in)
        self.lab.fakes["cursor-cloud"] = _VerifiedLane(built, self.lane)  # type: ignore[assignment]
        self.lab.worker = self.lab.new_worker()
        self.lab.worker.base_commit = lambda *_: self.lane.commits[1]

    def crash(self) -> None:
        with pytest.raises(_Killed):
            self.lab.tick()

    def cancel(self) -> None:
        with self.lab.run.queue.connect() as connection:
            connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (self.job,))

    def cancel_run(self) -> None:
        """Cancel the QA run as a BLOCKED verdict does, leaving its job running."""
        with self.lab.run.queue.connect() as connection:
            connection.execute(
                "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at)"
                " SELECT DISTINCT run_id, lower(jobs.repo), jobs.ticket_id, jobs.head, 1, 'full', runner, 'primary',"
                " jobs.id, 'cancelled', launch_called_at FROM qa_lanes JOIN jobs ON jobs.id = job_id WHERE job_id = ?",
                (self.job,),
            )

    def row(self) -> tuple[Any, ...]:
        [row] = self.lab.run.rows("SELECT state, reason, agent_id FROM qa_lanes WHERE job_id = ?", self.job)
        return tuple(row)

    def can_stop(self, agent: str) -> None:
        self.worker.use_lifecycle(_stop_scenario(
            [_status_reply(agent, "running"), _status_reply(agent, "stopped")],
            stop=_j({"id": agent, "account": ACCOUNT, "acknowledged": True}),
        ))


def _status_reply(agent: str, status: str) -> dict[str, Any]:
    row = _item(agent, ACCOUNT, status, machine="worker-1", cli_version="1.4.0")
    return {"get": _j(row), "list": _j(_page([row]))}


@pytest.fixture
def queued(tmp_path: Path, ready: Any, cloud_worker: _CloudWorker) -> _QueuedLane:
    (tmp_path / "lab").mkdir()
    return _QueuedLane(tmp_path, cloud_worker, *ready())


def _kill(*_args: object, **_kwargs: object) -> None:
    raise _Killed


@pytest.mark.parametrize("value", ["on", "off"])
def test_cancelling_a_lane_that_never_submitted_sends_nothing(queued: _QueuedLane, value: str) -> None:
    queued.lab.fakes["cursor-cloud"].launch = _kill  # type: ignore[method-assign]
    queued.crash()
    assert queued.row() == ("launching", None, None)
    assert queued.lab.run.rows("SELECT launch_called_at IS NOT NULL FROM qa_lanes") == [(1,)]
    queued.cancel()
    queued.worker.switch(value)
    queued.restart()
    queued.lab.tick()
    assert _cli_calls(queued.worker.cli) == (0, 0, 0) and _receipts(queued.worker.cli_root) == []
    assert queued.row() == ("cancelled", None, None)


def _crash_after_receipt(queued: _QueuedLane) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(GrokCliLifecycle, "register_run", _kill)
        queued.crash()
    [receipt] = _receipts(queued.worker.cli_root)
    assert json.loads(receipt.read_bytes())["state"] == "launched" and queued.row() == ("launching", None, None)


def _confirmed_stop(queued: _QueuedLane, agent: str) -> bool:
    saved = queued.worker.lifecycle.load_state(agent)
    return bool(saved and saved.stop and saved.stop.status == "confirmed")


@pytest.mark.parametrize("value", ["on", "off"])
def test_cancelling_after_the_receipt_stops_the_submitted_run(queued: _QueuedLane, value: str) -> None:
    _crash_after_receipt(queued)
    agent = _CLOUD_REPLY["id"]
    queued.can_stop(agent)
    queued.cancel()
    queued.worker.switch(value)
    queued.worker.login = _SIGNED_OUT
    queued.restart()
    queued.lab.tick()
    assert _confirmed_stop(queued, agent)
    assert queued.row() == ("cancelled", None, agent)
    assert len(queued.worker.cli.invocations()) == 1


def _crash_before_reply(queued: _QueuedLane) -> dict[str, Any]:
    """Send the lane, lose the reply and return the remote run's record."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(grok_cli_send, "_commit_receipt", _kill)
        queued.crash()
    [receipt] = _receipts(queued.worker.cli_root)
    saved = json.loads(receipt.read_bytes())
    assert saved["state"] == "submitting" and queued.row() == ("launching", None, None)
    binding = saved["binding"]
    return {
        **_CLOUD_REPLY, "account": ACCOUNT, "lane_id": binding["lane_id"], "head": binding["head"],
        "environment": queued.lane.environment_name, "repo": binding["repo"],
    }


def _listed(run: dict[str, Any]) -> dict[str, Any]:
    return {"help": _LIVE_HELP, "get": json.dumps(run), "list_stdout": json.dumps({"runs": [run], "next_cursor": None})}


def test_cancelling_during_rollback_finds_a_run_whose_reply_was_lost(queued: _QueuedLane) -> None:
    run = _crash_before_reply(queued)
    queued.can_stop(run["id"])
    queued.cancel()
    queued.worker.switch("off")
    queued.worker.cli.configure({"help": _LIVE_HELP, "list_pages": _EMPTY_LISTING})
    queued.restart()
    queued.lab.tick()
    assert queued.row() == ("launching", None, None)
    queued.worker.cli.configure(_listed(run))
    queued.lab.tick()
    assert _confirmed_stop(queued, run["id"]) and queued.row() == ("cancelled", None, run["id"])
    assert len(queued.worker.cli.invocations()) == 1


def test_restart_during_rollback_keeps_a_submitted_lane_running(queued: _QueuedLane) -> None:
    _crash_after_receipt(queued)
    queued.worker.switch("off")
    queued.can_stop(_CLOUD_REPLY["id"])
    queued.restart()
    queued.lab.tick()
    assert queued.row() == ("running", None, _CLOUD_REPLY["id"])
    queued.cancel()
    queued.lab.tick()
    assert _confirmed_stop(queued, _CLOUD_REPLY["id"]) and queued.row()[0] == "cancelled"
    assert len(queued.worker.cli.invocations()) == 1


@pytest.mark.parametrize(
    "changes", [{"repo": "maxharris1/other"}, {"environment_name": "other"}, {"commits": ("0" * 40,)}],
    ids=["repo", "environment", "commits"],
)
def test_recover_refuses_a_receipt_bound_to_other_work(
    ready: Any, cloud_worker: _CloudWorker, changes: dict[str, Any]
) -> None:
    lane, opt_in = ready()
    launched = cloud_worker.runner(opt_in).launch(lane)
    cloud_worker.switch("off")
    runner = cloud_worker.runner(opt_in)
    with pytest.raises(RunnerOutage, match="^grok-send-receipt-binding-mismatch$") as info:
        runner.recover(replace(lane, **changes))
    assert submission_uncertain(info.value)
    assert runner.recover(lane) == launched
    assert runner.recover(replace(lane, lane_id="never-sent")) is None
    [receipt] = _receipts(cloud_worker.cli_root)
    receipt.write_text("{", encoding="utf-8")
    with pytest.raises(RunnerOutage, match="^grok-send-receipt-unreadable$") as info:
        runner.recover(lane)
    assert submission_uncertain(info.value) and len(cloud_worker.cli.invocations()) == 1


def test_cursor_cloud_worker_adopts_only_the_same_model_after_a_refusal(
    ready: Any, cloud_worker: _CloudWorker
) -> None:
    lane, opt_in = ready()
    launched = cloud_worker.runner(opt_in).launch(lane)
    stale = _with_proof(opt_in, "unattended_cancellation", recorded_at=NOW - _BOUND_MAX_AGE - 1)
    cloud_worker.refuses(stale, replace(lane, lane_id="fresh"), "transport-stale-proof")
    adopted = cloud_worker.runner(stale).launch(lane)
    assert adopted == launched and adopted.adopted is True
    cloud_worker.switch("off")
    other = replace(lane, model_params=(("effort", "high"),))
    cloud_worker.refuses(opt_in, other, "transport-opt-in-disabled", uncertain=True)
    assert len(cloud_worker.cli.invocations()) == 1


def test_recover_holds_the_lane_when_the_cli_source_is_detached(ready: Any, cloud_worker: _CloudWorker) -> None:
    lane, opt_in = ready()
    cloud_worker.runner(opt_in).launch(lane)
    detached = qa_runners.create_for_host("cursor-cloud", MachinesConfig(), lambda _names: {})
    with pytest.raises(RunnerOutage, match=f"^{cursor_cloud.METERED_API_LAUNCH_DISABLED_REASON}$"):
        detached.recover(lane)  # type: ignore[attr-defined]


class _TrustedHost:
    def __init__(self, tmp_path: Path, worker: _CloudWorker) -> None:
        self.worker, self.db, self.orch = worker, tmp_path / "orch.db", tmp_path / "orch.yml"
        self.argv = ["--db", str(self.db), "--orch", str(self.orch), "--once"]
        self.queue = SQLiteJobQueue(self.db, clock=lambda: NOW)
        self.orch.write_text("poll_seconds: 60\ntrusted_logins:\n  owner: [bot]\nprojects:\n  - repo: owner/repo\n", encoding="utf-8")
        self.machines: MachinesConfig | None = None
        self.built: list[QaWorker] = []
        host = self

        class Recorded(QaWorker):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                host.built.append(self)

        worker.patch.setattr(qa_command, "QaWorker", Recorded)
        worker.patch.setattr(qa_command, "_machines_config", lambda _path, *, required: self.machines)

    def _started(self, start: Callable[[], int]) -> CursorCloudRunner:
        count = len(self.built)
        assert start() == 0 and len(self.built) == count + 1
        runner = self.built[-1].runners["cursor-cloud"]
        assert isinstance(runner, CursorCloudRunner)
        return runner

    def trusted(self, opt_in: object) -> CursorCloudRunner:
        source = self.worker.source(opt_in)
        return self._started(lambda: qa_command.run_trusted_qa_worker(self.argv, personal_cli=source))

    def plain(self) -> CursorCloudRunner:
        return self._started(lambda: cli.main(["qa-worker", *self.argv]))

    def refuses(self, opt_in: object, lane: Lane, code: str) -> None:
        calls = _cli_calls(self.worker.cli)
        with pytest.raises(RunnerOutage, match=f"^grok-transport-{code}$") as info:
            self.trusted(opt_in).launch(lane)
        assert not submission_uncertain(info.value) and _cli_calls(self.worker.cli) == calls


@pytest.fixture
def host(tmp_path: Path, cloud_worker: _CloudWorker) -> _TrustedHost:
    return _TrustedHost(tmp_path, cloud_worker)


def _refuses_as_metered(runner: CursorCloudRunner, lane: Lane) -> None:
    for act in (lambda: runner.launch(lane), runner.ping):
        with pytest.raises(RunnerOutage, match=f"^{cursor_cloud.METERED_API_LAUNCH_DISABLED_REASON}$"):
            act()


def test_trusted_worker_entry_sends_once_and_reuses_its_receipt(ready: Any, host: _TrustedHost) -> None:
    lane, opt_in = ready()
    module, registry, for_host = dict(vars(cursor_cloud)), dict(qa_runners._REGISTRY), dict(qa_runners._FOR_HOST)

    launched = host.trusted(opt_in).launch(lane)
    assert launched == Launched(_CLOUD_REPLY["id"], _CLOUD_REPLY["url"]) and launched.adopted is False
    again = host.trusted(opt_in).launch(lane)
    assert again == launched and again.adopted is True
    _refuses_as_metered(host.plain(), replace(lane, lane_id="second-worker"))

    assert len(host.worker.cli.invocations()) == 1 and len(_receipts(host.worker.cli_root)) == 1
    assert not list(host.worker.rest_root.glob("lanes/*.json"))
    assert (vars(cursor_cloud), qa_runners._REGISTRY, qa_runners._FOR_HOST) == (module, registry, for_host)


def test_trusted_worker_entry_keeps_the_worker_lock(
    ready: Any, host: _TrustedHost, capsys: pytest.CaptureFixture[str]
) -> None:
    _, opt_in = ready()
    with open(f"{host.db}.qa-worker.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert qa_command.run_trusted_qa_worker(host.argv, personal_cli=host.worker.source(opt_in)) == 1
    assert capsys.readouterr().err == "orch qa-worker: another qa worker holds this database\n"
    assert host.built == [] and _cli_calls(host.worker.cli) == (0, 0, 0)
    assert host.trusted(opt_in) is host.built[0].runners["cursor-cloud"]


def test_trusted_worker_entry_keeps_the_account_checks(ready: Any, host: _TrustedHost) -> None:
    lane, opt_in = ready()

    def declare(**account: Any) -> None:
        device = Device("pc", 4, {"cursor": "cursor-bot"}, accounts={"cursor": ACCOUNT})
        host.machines = MachinesConfig(
            devices=(device,), orch_host="pc", accounts=(Account(ACCOUNT, "cursor", **account),)
        )

    declare(paused=True)
    host.refuses(opt_in, lane, "paused")
    host.machines = MachinesConfig(devices=host.machines.devices, orch_host="pc")
    host.refuses(opt_in, lane, "paused")

    declare()
    job = host.queue.enqueue(
        JobRequest("acme/app", "9", "build", "cursor", "go-9", 60), dedupe_key="build:9"
    ).id
    with host.queue.connect() as connection:
        lane_limit.record(
            connection, job_id=job, harness="cursor", bot="cursor-bot", account=ACCOUNT,
            limit=lane_limit.UsageLimit(int(NOW) + 600), now=NOW,
        )
    host.refuses(opt_in, lane, "exhausted")
    with host.queue.connect() as connection:
        connection.execute(f"DELETE FROM {lane_limit.ACCOUNT_TABLE}")
    assert _cli_calls(host.worker.cli) == (0, 0, 0) and _receipts(host.worker.cli_root) == []
    assert host.trusted(opt_in).launch(lane).adopted is False


def _swapped_profile(opt_in: ProductionOptIn, tmp_path: Path) -> ProductionOptIn:
    other = _candidate(tmp_path / "other", "personal-other")
    opt_in.evidence.enroll(other, "login-other")
    return replace(opt_in, candidates=(replace(opt_in.candidates[0], profile=other.profile),))


@pytest.mark.parametrize(
    ("change", "code"),
    [
        pytest.param(lambda o, _: _without_proof("billing")(None, o)[1], "missing-proof", id="billing-absent"),
        pytest.param(
            lambda o, _: _with_proof(o, "billing", recorded_at=NOW - _BOUND_MAX_AGE - 1), "stale-proof",
            id="billing-stale",
        ),
        pytest.param(lambda o, _: _with_proof(o, "billing", head="other"), "scope-mismatch", id="changed-head"),
        pytest.param(lambda o, _: _with_proof(o, "billing", account="other"), "scope-mismatch", id="changed-account"),
        pytest.param(_swapped_profile, "swapped-profile", id="changed-profile"),
        pytest.param(lambda o, _: _with_2_0_25_help(o, _clap_help()), "contract-unverified", id="2.0.25-clap"),
        pytest.param(
            lambda o, _: _with_2_0_25_help(o, grok_cli_2_0_25_help()), "contract-unverified", id="2.0.25-legacy"
        ),
    ],
)
def test_trusted_worker_entry_refusal_matrix(
    ready: Any, host: _TrustedHost, tmp_path: Path, change: Callable[[ProductionOptIn, Path], ProductionOptIn], code: str
) -> None:
    lane, opt_in = ready()
    host.refuses(change(opt_in, tmp_path), lane, code)
    assert _cli_calls(host.worker.cli) == (0, 0, 0) and _receipts(host.worker.cli_root) == []
    assert not list(host.worker.rest_root.glob("lanes/*.json"))


@pytest.mark.parametrize("value", [None, "off", "ON"])
def test_trusted_worker_entry_opt_out_keeps_receipts_reconcilable(
    ready: Any, host: _TrustedHost, value: str | None
) -> None:
    lane, opt_in = ready()
    agent = host.trusted(opt_in).launch(lane).agent_id
    host.worker.switch(value)
    host.refuses(opt_in, replace(lane, lane_id="fresh"), "opt-in-disabled")

    host.worker.patch.setattr(subprocess, "Popen", _POPEN_WITHOUT_SENDER_GUARD)
    host.worker.use_lifecycle(_stop_scenario(
        [_status_reply(agent, "running"), _status_reply(agent, "stopped")],
        stop=_j({"id": agent, "account": ACCOUNT, "acknowledged": True}),
    ))
    rolled_back = host.trusted(opt_in)
    adopted = rolled_back.launch(lane)
    assert adopted.agent_id == agent and adopted.adopted is True
    assert rolled_back.status(agent) == "running"
    rolled_back.stop(agent)
    saved = host.worker.lifecycle.load_state(agent)
    assert saved and saved.stop and saved.stop.status == "confirmed"
    assert len(host.worker.cli.invocations()) == 1


@pytest.mark.parametrize("cancelled_first", [True, False], ids=["cancel-then-restart", "restart-then-cancel"])
@pytest.mark.parametrize("enabled", [False, True], ids=["rollback", "still-enabled"])
def test_rollback_stops_a_lost_reply_run_in_either_order(
    queued: _QueuedLane, host: _TrustedHost, cancelled_first: bool, enabled: bool
) -> None:
    run = _crash_before_reply(queued)
    queued.can_stop(run["id"])
    queued.worker.cli.configure(_listed(run))
    queued.worker.switch("on" if enabled else None)

    def restart() -> None:
        queued.restart(host.trusted(queued.opt_in))
        queued.lab.tick()

    for step in (queued.cancel_run, restart) if cancelled_first else (restart, queued.cancel_run, restart):
        step()
    assert queued.row() == ("cancelled", None, run["id"])
    assert _confirmed_stop(queued, run["id"])
    assert len(queued.worker.cli.invocations()) == 1


@pytest.mark.parametrize("attached", [True, False], ids=["source-attached", "source-detached"])
@pytest.mark.parametrize("boundary", ["lost-reply", "saved-receipt"])
def test_rollback_never_hands_a_submitted_lane_to_another_provider(
    tmp_path: Path, ready: Any, host: _TrustedHost, attached: bool, boundary: str
) -> None:
    (tmp_path / "lab").mkdir()
    prepared, opt_in = ready()
    queued = _QueuedLane(tmp_path, host.worker, prepared, opt_in, runners=("cursor-cloud", "claude-cloud"))
    if boundary == "saved-receipt":
        _crash_after_receipt(queued)
    else:
        _crash_before_reply(queued)
    host.worker.switch(None)
    queued.restart(host.trusted(queued.opt_in) if attached else host.plain())
    queued.lab.tick()
    [lane] = queued.lab.run.rows("SELECT runner, state, reason, agent_id FROM qa_lanes")
    if attached and boundary == "saved-receipt":
        assert tuple(lane) == ("cursor-cloud", "running", None, _CLOUD_REPLY["id"])
    else:
        assert tuple(lane) == ("cursor-cloud", "gap", "launch-unresolved:RunnerOutage", None)
    assert len(host.worker.cli.invocations()) == 1
    [receipt] = _receipts(host.worker.cli_root)
    assert json.loads(receipt.read_bytes())["state"] == ("launched" if boundary == "saved-receipt" else "submitting")


def test_plain_worker_still_falls_back_before_first_send(tmp_path: Path, ready: Any, host: _TrustedHost) -> None:
    (tmp_path / "lab").mkdir()
    prepared, opt_in = ready()
    queued = _QueuedLane(tmp_path, host.worker, prepared, opt_in, runners=("cursor-cloud", "claude-cloud"))
    host.worker.switch(None)
    queued.restart(host.plain())
    queued.lab.tick()
    [lane] = queued.lab.run.rows("SELECT runner, state FROM qa_lanes")
    assert tuple(lane) == ("claude-cloud", "running")
    assert not host.worker.cli.invocations()


@pytest.mark.parametrize("attached", [True, False], ids=["source-attached", "source-detached"])
def test_missing_personal_receipt_holds_the_lane_in_the_worker(
    tmp_path: Path, ready: Any, host: _TrustedHost, attached: bool
) -> None:
    (tmp_path / "lab").mkdir()
    prepared, opt_in = ready()
    queued = _QueuedLane(tmp_path, host.worker, prepared, opt_in, runners=("cursor-cloud", "claude-cloud"))
    _crash_after_receipt(queued)
    [(lane_id,)] = queued.lab.run.rows("SELECT lane_id FROM qa_lanes")
    [receipt] = _receipts(host.worker.cli_root)
    receipt.unlink()
    queued.restart(host.trusted(queued.opt_in) if attached else host.plain())
    queued.lab.tick()
    [lane] = queued.lab.run.rows("SELECT runner, state, reason, agent_id FROM qa_lanes")
    assert tuple(lane) == ("cursor-cloud", "gap", "launch-unresolved:RunnerOutage", None)
    assert len(host.worker.cli.invocations()) == 1
    assert not _receipts(host.worker.cli_root)
    assert not list(host.worker.rest_root.glob("lanes/*.json"))
    marker = host.worker.rest_root / "personal" / "lanes" / hashlib.sha256(lane_id.encode("utf-8")).hexdigest()
    assert marker.is_file()


@pytest.mark.parametrize("value", [None, "off"], ids=["unset", "off"])
def test_trusted_refusal_falls_back_before_first_send(
    tmp_path: Path, ready: Any, host: _TrustedHost, value: str | None
) -> None:
    (tmp_path / "lab").mkdir()
    prepared, opt_in = ready()
    queued = _QueuedLane(tmp_path, host.worker, prepared, opt_in, runners=("cursor-cloud", "claude-cloud"))
    host.worker.switch(value)
    queued.restart(host.trusted(queued.opt_in))
    queued.lab.tick()
    [lane] = queued.lab.run.rows("SELECT runner, state, reason, agent_id FROM qa_lanes")
    assert tuple(lane) == ("claude-cloud", "running", None, "claude-cloud-1")
    assert not host.worker.cli.invocations()
    assert not _receipts(host.worker.cli_root)
    assert not list(host.worker.rest_root.glob("lanes/*.json"))
    assert not list((host.worker.rest_root / "personal" / "lanes").glob("*"))


def test_detached_personal_run_never_uses_rest(ready: Any, host: _TrustedHost) -> None:
    lane, opt_in = ready()
    agent = host.trusted(opt_in).launch(lane).agent_id
    plain = host.plain()
    for act in (plain.status, plain.stop, plain.activity, plain.describe):
        with pytest.raises(RunnerOutage):
            act(agent)
    # Existing legacy REST agents still use their original transport.
    with pytest.raises(AssertionError, match="^unexpected REST call: GET "):
        plain.status("bc-legacy")


def test_missing_personal_receipt_cannot_resubmit_or_fall_back(ready: Any, host: _TrustedHost) -> None:
    lane, opt_in = ready()
    agent = host.trusted(opt_in).launch(lane).agent_id
    [receipt] = _receipts(host.worker.cli_root)
    receipt.unlink()
    restarted = host.trusted(opt_in)
    for act in (restarted.launch, restarted.recover, host.plain().launch):
        with pytest.raises(RunnerOutage) as exc:
            act(lane)
        assert submission_uncertain(exc.value)
    assert len(host.worker.cli.invocations()) == 1
    assert agent == _CLOUD_REPLY["id"]


def test_rejected_preflight_leaves_no_false_submission(ready: Any, host: _TrustedHost) -> None:
    lane, opt_in = ready()
    host.worker.switch(None)
    host.refuses(opt_in, lane, "opt-in-disabled")
    host.worker.switch("on")
    assert host.trusted(opt_in).launch(lane).adopted is False
    assert len(host.worker.cli.invocations()) == 1


def test_live_cli_run_survives_unconfirmed_stop_and_plain_restart(queued: _QueuedLane, host: _TrustedHost) -> None:
    queued.lab.tick()
    agent = _CLOUD_REPLY["id"]
    assert queued.row() == ("running", None, agent)
    queued.worker.switch(None)
    queued.cancel_run()
    queued.worker.use_lifecycle(_stop_scenario(
        [_status_reply(agent, "running")] * 5,
        stop=_j({"id": agent, "account": ACCOUNT, "acknowledged": True}),
    ))
    queued.restart(host.trusted(queued.opt_in))
    queued.lab.tick()
    saved = queued.worker.lifecycle.load_state(agent)
    assert saved and saved.stop and saved.stop.status == "unconfirmed"
    queued.restart(host.plain())
    queued.lab.tick()
    assert queued.row() == ("running", None, agent) and not _confirmed_stop(queued, agent)
    queued.can_stop(agent)
    queued.restart(host.trusted(queued.opt_in))
    queued.lab.tick()
    ended = queued.worker.lifecycle.load_state(agent)
    assert ended and ended.stop and ended.stop.confirmed
    assert queued.row() == ("cancelled", None, agent)
    assert len(queued.worker.cli.invocations()) == 1


def test_legacy_receipt_stays_on_rest_during_cli_rollback(queued: _QueuedLane, host: _TrustedHost) -> None:
    host.worker.patch.setattr(queued.lab.fakes["cursor-cloud"], "launch", _kill)
    queued.crash()
    [(lane_id,)] = queued.lab.run.rows("SELECT lane_id FROM qa_lanes")
    stem = hashlib.sha256(lane_id.encode()).hexdigest()[:24]
    lanes = host.worker.rest_root / "lanes"
    lanes.mkdir(parents=True, exist_ok=True)
    receipt = {"lane_id": lane_id, "agent_id": "bc-legacy", "url": "https://cursor.com/agents/bc-legacy"}
    (lanes / f"{stem}.json").write_text(json.dumps(receipt), encoding="utf-8")
    calls = []

    def request(_self: object, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((method, path))
        assert path.startswith("/v1/agents/bc-legacy")
        if method == "GET":
            return {"latestRunId": "run-1", "status": "RUNNING"}
        assert method == "POST" and path.endswith("/runs/run-1/cancel")
        return {}

    host.worker.patch.setattr(CursorCloudRunner, "_request", request)
    queued.restart(host.trusted(queued.opt_in))
    queued.lab.tick()
    assert queued.row() == ("running", None, "bc-legacy")
    host.worker.switch(None)
    queued.cancel_run()
    queued.restart(host.trusted(queued.opt_in))
    queued.lab.tick()
    assert queued.row() == ("cancelled", None, "bc-legacy")
    assert [path for method, path in calls if method == "POST"] == ["/v1/agents/bc-legacy/runs/run-1/cancel"]
    assert not host.worker.cli.invocations()


def test_trusted_worker_entry_accepts_only_a_typed_source(
    ready: Any, host: _TrustedHost, capsys: pytest.CaptureFixture[str]
) -> None:
    _, opt_in = ready()

    class Subclass(grok_cli.PersonalCliSource):
        pass

    source = host.worker.source(opt_in)
    for refused in (None, dict(vars(source)), opt_in, _PILOT_AUDIT, "host:source", Subclass(**vars(source))):
        assert qa_command.run_trusted_qa_worker(host.argv, personal_cli=refused) == 1  # type: ignore[arg-type]
        assert capsys.readouterr().err == "orch qa-worker: personal_cli must be a PersonalCliSource\n"
    unsaved = replace(source, lifecycle=None)
    assert qa_command.run_trusted_qa_worker(host.argv, personal_cli=unsaved) == 1
    assert capsys.readouterr().err == "orch qa-worker: grok-transport-config\n"
    assert host.built == [] and _cli_calls(host.worker.cli) == (0, 0, 0)


def test_no_argument_project_or_job_payload_supplies_a_source(
    host: _TrustedHost, queued: _QueuedLane, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["qa-worker", *host.argv, "--personal-cli", "host:source"]) == 2
    config = host.orch.read_text(encoding="utf-8")
    host.orch.write_text(f"{config}personal_cli: host:source\n", encoding="utf-8")
    assert cli.main(["qa-worker", *host.argv]) == 1
    assert "unknown field 'personal_cli'" in capsys.readouterr().err and host.built == []
    host.orch.write_text(config, encoding="utf-8")

    plain = host.plain()
    _refuses_as_metered(plain, queued.lane)
    queued.lab.fakes["cursor-cloud"] = _VerifiedLane(plain, queued.lane)  # type: ignore[assignment]
    queued.lab.worker = queued.lab.new_worker()
    with queued.lab.run.queue.connect() as connection:
        [(detail,)] = connection.execute("SELECT detail FROM jobs WHERE id = ?", (queued.job,)).fetchall()
        claims = {"personal_cli": "host:source", "opt_in": {"enabled": True}, "ready": True}
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps({**json.loads(detail), **claims}), queued.job)
        )
    queued.lab.tick()
    assert cursor_cloud.METERED_API_LAUNCH_DISABLED_REASON in " ".join(queued.lab.logs)
    assert _cli_calls(host.worker.cli) == (0, 0, 0) and _receipts(host.worker.cli_root) == []


def test_trusted_host_runbook_example_runs_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runbook = (ROOT / "docs/qa-cursor-subscription.md").read_text(encoding="utf-8")
    [section] = re.findall(r"^## Trusted host worker startup\n(.*?)(?=^## )", runbook, re.M | re.S)
    [example] = re.findall(r"^```python\n(.*?)^```$", section, re.M | re.S)
    script = tmp_path / "example.py"
    script.write_text(example, encoding="utf-8")
    monkeypatch.setattr(subprocess, "Popen", _POPEN_WITHOUT_SENDER_GUARD)
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PYTHONPATH": str(ROOT),
        grok_cli.PERSONAL_CLI_ENV: "on",
    }
    ran = subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert (ran.returncode, ran.stdout) == (0, "worker exit status: 0\n"), ran.stderr
    assert "run_trusted_qa_worker" in example and not re.search(r"/Users/|/home/|@|personal-", section)


def _runbook_section(title: str) -> str:
    runbook = (ROOT / "docs/qa-cursor-subscription.md").read_text(encoding="utf-8")
    [section] = re.findall(rf"^## {re.escape(title)}\n(.*?)(?=^## )", runbook, re.M | re.S)
    return section


def _table_rows(section: str) -> list[list[str]]:
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in section.splitlines() if line.startswith("| `")]
    assert rows
    return rows


def _run_route_check(source: Callable[[], object], capsys: pytest.CaptureFixture[str]) -> str:
    [command] = re.findall(r"^```python\n(.*?)^```$", _runbook_section("Check the route without private data"), re.M | re.S)
    capsys.readouterr()
    exec(compile(command, "runbook", "exec"), {"build_source": source})
    return capsys.readouterr().out.strip()


def test_runbook_covers_every_prerequisite_in_the_order_the_worker_checks() -> None:
    section = _runbook_section("Prove the production prerequisites")
    gates = re.findall(r"^\d+\. `([a-z0-9-]+)`", section, re.M)
    rows = _table_rows(section)
    assert (*gates, *(row[0].strip("`") for row in rows)) == FIRST_MISSING_PROOF_ORDER
    assert len(gates) == 3 and len(rows) == 7
    records = "ProductionOptIn", *(type(getattr(_bound_bundle(), slot)).__name__ for _, slot in _BOUND_SLOTS)
    assert [name for name in records if f"`{name}`" not in section] == []
    codes = set(re.findall(r"refuses\s+with\s+`([a-z0-9-]+)`", section))
    assert {"pilot-pass-only", "cancellation-unverified"} <= codes <= TRANSPORT_REFUSAL_CODES


@pytest.mark.parametrize(("gate", "remove", "code"), _REMOVALS, ids=[gate for gate, _, _ in _REMOVALS])
def test_runbook_route_check_names_the_first_missing_proof(
    ready: Any, cloud_worker: _CloudWorker, capsys: pytest.CaptureFixture[str], gate: str, remove: Any, code: str
) -> None:
    lane, opt_in = ready()
    _, refused = remove(lane, opt_in)
    if gate == "explicit-grok-pin":
        refused = replace(opt_in, approved_models=frozenset())
    printed = _run_route_check(lambda: cloud_worker.source(refused), capsys)
    state = "rolled-back" if code == "opt-in-disabled" else "refused"
    assert printed == repr(TransportStatus("grok-cli", f"grok-cli-{opt_in.cli_version}", state, gate, code))
    [candidate] = opt_in.candidates
    private = (ACCOUNT, lane.brief, opt_in.checkout.checkout_dir, opt_in.checkout.head, candidate.profile.home, "login-7439")
    assert [value for value in private if str(value) in printed] == []
    assert _cli_calls(cloud_worker.cli) == (0, 0, 0) and _receipts(cloud_worker.cli_root) == []
    assert not cloud_worker.rest_root.exists()


def test_runbook_route_table_covers_every_state(
    ready: Any, host: _TrustedHost, capsys: pytest.CaptureFixture[str]
) -> None:
    _, opt_in = ready()

    def source() -> object:
        return host.worker.source(opt_in)

    seen = [host.plain().transport_status()]
    assert cursor_cloud.create_for_worker().transport_status() == seen[0]
    assert _run_route_check(source, capsys).endswith("state='ready', first_missing_proof=None, refusal_code=None)")
    seen.append(host.worker.runner(opt_in).transport_status())
    seen.append(host.worker.runner(replace(opt_in, proof_bundle=None)).transport_status())
    host.worker.switch(None)
    assert _run_route_check(source, capsys) == repr(host.trusted(opt_in).transport_status())
    seen.append(host.trusted(opt_in).transport_status())
    documented = [
        (transport.strip("`"), state.strip("`"))
        for transport, state, *_ in _table_rows(_runbook_section("Check the route without private data"))
        if state.strip("`") in TRANSPORT_STATES
    ]
    assert sorted(documented) == sorted((status.transport, status.state) for status in seen)
    assert {state for _, state in documented} == TRANSPORT_STATES


def _run_line_meanings() -> dict[str, str]:
    return {
        re.escape(line.strip("`")).replace("<name>", r"(?!unknown)[\w.+-]+").replace("<release>", r"(?:unknown|\d+\.\d+\.\d+)"):
            meaning
        for line, meaning, *_ in _table_rows(_runbook_section("Check the route without private data"))
        if line.startswith("`(machine ")
    }


def _run_line_meaning(runner: CursorCloudRunner, agent: str) -> str:
    worker: Any = SimpleNamespace(runners={"cursor-cloud": runner})
    row: Any = SimpleNamespace(runner="cursor-cloud", agent_id=agent)
    line = QaWorker._describe(worker, row)
    [meaning] = [meaning for pattern, meaning in _run_line_meanings().items() if re.fullmatch(pattern, line)]
    return meaning


def test_runbook_run_table_tells_a_legacy_run_from_a_verified_cli_run(ready: Any, host: _TrustedHost) -> None:
    lane, opt_in = ready()

    def verdict(runner: CursorCloudRunner, agent: str) -> str:
        return _run_line_meaning(runner, agent).split(".")[0]

    agent = host.trusted(opt_in).launch(lane).agent_id
    assert verdict(host.trusted(opt_in), agent) == "Unverified CLI run"
    item = _item(agent, ACCOUNT, "running", machine="worker-1", cli_version="1.4.0")
    host.worker.use_lifecycle({"get": _j(item), "list": _j(_page([item]))})
    host.worker.lifecycle.observe_run(agent)
    assert verdict(host.trusted(opt_in), agent) == "Verified CLI run"
    assert verdict(host.plain(), agent) == "Personal run without its source"

    def rest(_self: object, _method: str, path: str, **_kwargs: object) -> dict[str, object]:
        if path != "/v1/agents/bc-legacy":
            raise RunnerOutage("cursor-cloud GET /v1/agents/{id} failed")
        return {"env": {"id": "0e477120-dca1-11f1-8120-06b44be262b7"}}

    host.worker.patch.setattr(CursorCloudRunner, "_request", rest)
    for runner in (host.trusted(opt_in), host.plain()):
        assert verdict(runner, "bc-legacy") == "Legacy REST run"
        assert verdict(runner, "bc-unreadable") == "Undecided"
    assert len(_run_line_meanings()) == 5


@pytest.mark.parametrize(("cause", "get_label", "list_label"), [
    ("missing", {}, {}),
    ("withheld", {"machine": "QA Worker 1"}, {"machine": "QA Worker 1"}),
    ("conflicting", {"machine": "worker-1"}, {"machine": "worker-2"}),
])
def test_runbook_unverified_line_allows_for_a_matched_run(
    ready: Any, host: _TrustedHost, cause: str, get_label: dict[str, str], list_label: dict[str, str]
) -> None:
    lane, opt_in = ready()
    agent = host.trusted(opt_in).launch(lane).agent_id

    def observe(status: str, get_label: dict[str, str], list_label: dict[str, str]) -> str:
        got, listed = (_item(agent, ACCOUNT, status, cli_version="1.4.0", **label) for label in (get_label, list_label))
        host.worker.use_lifecycle({"get": _j(got), "list": _j(_page([listed]))})
        assert host.worker.lifecycle.observe_run(agent).reason == "matched"
        return _run_line_meaning(host.trusted(opt_in), agent)

    named = {"machine": "worker-1"}
    assert observe("running", named, named).startswith("Verified CLI run.")
    meaning = observe("completed", get_label, list_label)
    assert meaning.startswith("Unverified CLI run. This line alone cannot verify the run.")
    assert cause in meaning


@pytest.mark.parametrize(("cause", "env"), [("missing", {}), ("withheld", {"id": "QA Worker 1"})])
def test_runbook_undecided_line_allows_for_a_successful_rest_lookup(
    host: _TrustedHost, cause: str, env: dict[str, str]
) -> None:
    host.worker.patch.setattr(CursorCloudRunner, "_request", lambda *_args, **_kwargs: {"env": env})
    meaning = _run_line_meaning(host.plain(), "bc-legacy")
    assert meaning.startswith("Undecided.") and cause in meaning


_REST_STATUS = ("cursor-api-v1", "cursor-api-v1")
_CLI_STATUS = ("grok-cli", "grok-cli-1.4.0")
_ROLLED_BACK = ("rolled-back", "trusted-opt-in", "opt-in-disabled")
_READY_STATUS = ("ready", None, None)


def _diagnosis(status: TransportStatus) -> tuple[str, str | None, str | None]:
    assert status.transport == "grok-cli"
    return status.state, status.first_missing_proof, status.refusal_code


def test_cursor_cloud_diagnostics_transport_status_invariants() -> None:
    assert CONTROL_REFUSAL_CODES | READINESS_REFUSAL_CODES <= TRANSPORT_REFUSAL_CODES
    assert TRANSPORT_STATES == {"metered-disabled", "rolled-back", "refused", "ready"}
    for fields in (
        (*_REST_STATUS, "ready"), (*_REST_STATUS, "metered-disabled"), (*_CLI_STATUS, "ready"),
        ("grok-cli", "grok-cli-unknown", "ready"), (*_CLI_STATUS, *_ROLLED_BACK), ("grok-cli", "grok-cli-unknown", *_ROLLED_BACK),
        *((*_CLI_STATUS, "refused", FIRST_MISSING_PROOF_ORDER[0], code)
          for code in TRANSPORT_REFUSAL_CODES - {"opt-in-disabled"}),
        *((*_CLI_STATUS, "refused", step, "missing-proof") for step in FIRST_MISSING_PROOF_ORDER),
    ):
        TransportStatus(*fields)

    marker = "PRIVATE_MARKER_7526"
    subclass = type("Label", (str,), {})
    invalid: Any
    for invalid in (
        (marker, "cursor-api-v1", "ready"), ("cursor-api-v1", marker, "ready"), (*_REST_STATUS, marker),
        (*_REST_STATUS, "rolled-back"), (*_REST_STATUS, "metered-disabled", "cli-contract", "contract-unverified"),
        (*_CLI_STATUS, "metered-disabled"), (*_CLI_STATUS, marker), ("grok-cli", "grok-cli-1.4.0-login-7439", "ready"),
        ("grok-cli", "grok-cli-login-7439", "ready"), ("grok-cli", f"grok-cli-/{marker}", "ready"), ("grok-cli", f"grok-cli-token-{marker}", "ready"),
        ("grok-cli", f"grok-cli-xai-{marker}{'a' * 20}", "ready"), ("grok-cli", "1.4.0", "ready"),
        (*_CLI_STATUS, "ready", "cli-contract", "contract-unverified"), (*_CLI_STATUS, "refused"),
        (*_CLI_STATUS, "refused", marker, "missing-proof"), (*_CLI_STATUS, "refused", "cli-contract", marker),
        (*_CLI_STATUS, "refused", "trusted-opt-in", "opt-in-disabled"),
        (*_CLI_STATUS, "rolled-back", "cli-contract", "contract-unverified"),
        (subclass("grok-cli"), "grok-cli-1.4.0", "ready"), ("grok-cli", subclass("grok-cli-1.4.0"), "ready"),
        (*_CLI_STATUS, subclass("ready")), ([marker], "grok-cli-1.4.0", "ready"), (*_CLI_STATUS, [marker]),
        (*_CLI_STATUS, "refused", [marker], "missing-proof"), (*_CLI_STATUS, "refused", "cli-contract", [marker]),
    ):
        with pytest.raises(ValueError, match="^a transport status holds ") as info:
            TransportStatus(*invalid)
        assert marker not in str(info.value)


@pytest.mark.parametrize(("gate", "remove", "code"), _REMOVALS, ids=[gate for gate, _, _ in _REMOVALS])
def test_cursor_cloud_diagnostics_status_matches_removal_matrix(
    ready: Any, cloud_worker: _CloudWorker, gate: str, remove: Any, code: str
) -> None:
    lane, opt_in = ready()
    refused_lane, refused = remove(lane, opt_in)
    expected = _ROLLED_BACK if code == "opt-in-disabled" else ("refused", gate, code)
    runner = cloud_worker.runner(refused)
    assert _diagnosis(runner.transport_status(refused_lane)) == expected
    assert _diagnosis(runner.transport_status()) == (_READY_STATUS if gate == "explicit-grok-pin" else expected)
    with pytest.raises(RunnerOutage, match=f"^grok-transport-{code}$"):
        runner.launch(refused_lane)
    assert _diagnosis(runner.transport_status()) == expected
    assert _cli_calls(cloud_worker.cli) == (0, 0, 0) and _receipts(cloud_worker.cli_root) == []


def test_cursor_cloud_diagnostics_status_follows_the_worker(ready: Any, host: _TrustedHost) -> None:
    lane, opt_in = ready()
    worker = host.worker
    for plain in (
        qa_runners.create_for_host("cursor-cloud", MachinesConfig(), None), cursor_cloud.create_for_worker(),
        host.plain(),
    ):
        assert isinstance(plain, CursorCloudRunner)
        for named in (None, lane):
            assert plain.transport_status(named) == TransportStatus(*_REST_STATUS, "metered-disabled")
    assert CursorCloudRunner().transport_status() == TransportStatus(*_REST_STATUS, "ready")

    runner = host.trusted(opt_in)
    for named in (None, lane):
        assert runner.transport_status(named) == TransportStatus("grok-cli", f"grok-cli-{opt_in.cli_version}", "ready")
    assert _cli_calls(worker.cli) == (0, 0, 0) and _receipts(worker.cli_root) == []

    for refused, expected in (
        (_PILOT_AUDIT, ("trusted-opt-in", "pilot-pass-only")),
        (replace(opt_in, proof_bundle=ProductionProofBundle(pilot_report=_PILOT_AUDIT)), (_BILLING, "pilot-pass-only")),
        (_with_2_0_25_help(opt_in, _clap_help()), ("cli-contract", "contract-unverified")),
        (_with_proof(opt_in, "private_collection", recorded_at=NOW - _BOUND_MAX_AGE - 1), (_COLLECTION, "stale-proof")),
        (replace(opt_in, candidates=()), (_PROTECTION, "no-candidates")),
        (replace(opt_in, approved_models=frozenset()), ("explicit-grok-pin", "missing-pin")),
    ):
        assert _diagnosis(worker.runner(refused).transport_status()) == ("refused", *expected)

    worker.cli.configure({"help": _send_help(_LEGACY_MESSAGE_ROW), "stdout": json.dumps(_CLOUD_REPLY)})
    with pytest.raises(RunnerOutage, match="^grok-send-private-delivery-unavailable$"):
        runner.launch(lane)
    assert _diagnosis(runner.transport_status()) == ("refused", "cli-contract", "contract-incompatible")
    runner = worker.runner(opt_in)
    launched = _hold(worker, lambda: runner.launch(lane), lambda: setattr(worker, "state", AccountState(paused=True)))
    assert str(launched.exception()) == "grok-transport-paused"
    assert _diagnosis(runner.transport_status()) == ("refused", _PROTECTION, "paused")
    worker.state = AccountState()
    assert runner.launch(lane).adopted is False
    assert _diagnosis(runner.transport_status()) == _READY_STATUS

    for value in ("off", None):
        worker.switch(value)
        rolled_back = worker.runner(opt_in)
        assert _diagnosis(rolled_back.transport_status(lane)) == _ROLLED_BACK
        assert rolled_back.launch(lane).adopted is True
        assert _diagnosis(rolled_back.transport_status()) == _ROLLED_BACK


def test_cursor_cloud_diagnostics_distinguishes_rest_and_cli_runs(ready: Any, cloud_worker: _CloudWorker) -> None:
    lane, opt_in = ready()
    agent = cloud_worker.runner(opt_in).launch(lane).agent_id
    row = _item(agent, ACCOUNT, "running", machine="worker-1", cli_version="1.4.0")
    cloud_worker.use_lifecycle({"get": _j(row), "list": _j(_page([row]))})
    cloud_worker.lifecycle.observe_run(agent)
    runner = cloud_worker.runner(opt_in)
    machine = "0e477120-dca1-11f1-8120-06b44be262b7"
    env: dict[str, object] = {"id": machine}

    def rest(_self: object, method: str, path: str, **_kwargs: object) -> dict[str, object]:
        assert (method, path) == ("GET", "/v1/agents/bc-legacy")
        return {"env": env}

    cloud_worker.patch.setattr(CursorCloudRunner, "_request", rest)
    assert runner.describe("bc-legacy") == AgentInfo(machine, "cursor-api-v1")
    assert runner.describe(agent) == AgentInfo("worker-1", "grok-cli-1.4.0")
    for private in ("token-abc", "/Users/someone/checkout", f"xai-{'a' * 20}", "a" * 65, "line\nbreak", "", 7):
        env["id"] = private
        assert runner.describe("bc-legacy") == AgentInfo("unknown", "cursor-api-v1")

    unsafe = AgentInfo("a b", "grok-cli-token-abc")
    cloud_worker.patch.setattr(cloud_worker.lifecycle, "describe", lambda _agent: unsafe)
    assert runner.describe(agent) == AgentInfo("unknown", "grok-cli-unknown")
    for version in ("login-7439", "1.4", "1.4.0+login-7439", "token-abc", machine, "/Users/someone/grok", None):
        private_version = cloud_worker.runner(replace(opt_in, cli_version=version))
        assert private_version.transport_status().version == "grok-cli-unknown"
        assert private_version._personal_cli.describe("bc-unsaved") == AgentInfo("unknown", "grok-cli-unknown")

    [state] = (cloud_worker.cli_root / "runs").glob("*.json")
    state.write_text("{", encoding="utf-8")
    with pytest.raises(RunnerOutage, match="^grok-cli state: malformed$"):
        runner.describe(agent)


@pytest.mark.parametrize(
    ("observed", "published"),
    [
        ("login-7439", "unknown"), ("1.4", "unknown"), ("1.4.0", "1.4.0"), ("2.0.26-rc.1", "2.0.26-rc.1"),
        ("2.0.26-beta", "2.0.26-beta"), ("1.4.0-login-7439", "unknown"), ("1.4.0-rc.login-7439", "unknown"),
        ("1.4.0-rc.1-login-7439", "unknown"), ("1.4.0-rc.7439", "unknown"), ("1.4.0-7439", "unknown"),
    ],
)
def test_cursor_cloud_diagnostics_publishes_only_release_versions(
    ready: Any, cloud_worker: _CloudWorker, observed: str, published: str
) -> None:
    lane, opt_in = ready()
    agent = cloud_worker.runner(opt_in).launch(lane).agent_id
    item = _item(agent, ACCOUNT, "running", machine="worker-1", cli_version=observed)
    cloud_worker.use_lifecycle({"get": _j(item), "list": _j(_page([item]))})
    cloud_worker.lifecycle.observe_run(agent)
    runner = cloud_worker.runner(opt_in)
    assert runner.describe(agent) == AgentInfo("worker-1", f"grok-cli-{published}")
    worker: Any = SimpleNamespace(runners={"cursor-cloud": runner})
    row: Any = SimpleNamespace(runner="cursor-cloud", agent_id=agent)
    assert QaWorker._describe(worker, row) == f"(machine worker-1, agent grok-cli-{published})"
    configured = cloud_worker.runner(replace(opt_in, cli_version=observed)).transport_status()
    assert configured.version == f"grok-cli-{published}"


@pytest.mark.parametrize(
    ("mutate", "step", "code"),
    [
        pytest.param(lambda o: _with_proof(o, "billing", paid_credit_debit=1), _BILLING, "billing-not-settled-zero",
                     id="debit"),
        pytest.param(lambda o: _without_proof("private_collection")(None, _with_proof(o, "billing", paid_credit_debit=1))[1],
                     _BILLING, "billing-not-settled-zero", id="debit-before-missing-collection"),
        pytest.param(lambda o: _with_proof(o, "billing", head="other"), _BILLING, "scope-mismatch", id="other-head"),
        pytest.param(lambda o: _with_proof(o, "billing", account="other"), _BILLING, "scope-mismatch", id="other-account"),
        pytest.param(lambda o: _with_proof(o, "billing", attempt_id="attempt-2"), _BILLING, "scope-mismatch",
                     id="other-attempt"),
        pytest.param(lambda o: _with_receipt(o, model="grok-4.6"), _SERVED, "profile-not-qualified", id="other-model"),
        pytest.param(lambda o: _with_digests(o, "a" * 64, "b" * 64), _COLLECTION, "collection-unverified", id="archive"),
        pytest.param(lambda o: _with_proof(o, "one_send_recovery", duplicate_send=True), _RECOVERY, "recovery-unverified",
                     id="duplicate-send"),
        pytest.param(lambda o: _with_listing(o, truncated=True), _RECOVERY, "absence-unproved", id="listing"),
        pytest.param(lambda o: _with_proof(o, "unattended_cancellation", attended_only=True), _CANCEL,
                     "cancellation-unverified", id="attended-stop"),
        pytest.param(lambda o: _with_account_proof(paid_credits_blocked=False)(None, o)[1], _PROTECTION,
                     "spend-unprotected", id="unprotected-account"),
        pytest.param(lambda o: replace(o, checkout=replace(o.checkout, head="HEAD")), _REVISION, "invalid-checkout",
                     id="unpinned-checkout"),
    ],
)
def test_cursor_cloud_diagnostics_opt_in_check_finds_what_refuses_every_lane(
    ready: Any, cloud_worker: _CloudWorker, mutate: Any, step: str, code: str
) -> None:
    lane, opt_in = ready()
    runner = cloud_worker.runner(mutate(opt_in))
    assert _diagnosis(runner.transport_status()) == ("refused", step, code)
    assert _cli_calls(cloud_worker.cli) == (0, 0, 0)
    assert _diagnosis(runner.transport_status(lane)) == ("refused", step, code)
    with pytest.raises(RunnerOutage, match=f"^grok-transport-{code}$"):
        runner.launch(lane)


@pytest.mark.parametrize("model_params", [(), _PINNED_PARAMS], ids=["bare-pin", "pinned-params"])
def test_cursor_cloud_diagnostics_opt_in_check_allows_any_lane_it_can_serve(
    ready: Any, cloud_worker: _CloudWorker, model_params: Any
) -> None:
    lane, opt_in = ready(model_params=model_params)
    [candidate] = opt_in.candidates
    unusable = replace(candidate, proof={**candidate.proof, "paid_credits_blocked": False})
    runner = cloud_worker.runner(replace(
        opt_in, approved_models=opt_in.approved_models | {"grok-4.6"}, candidates=(unusable, candidate),
    ))
    assert _diagnosis(runner.transport_status()) == _READY_STATUS
    assert _diagnosis(cloud_worker.runner(opt_in).transport_status(lane)) == _READY_STATUS


def test_cursor_cloud_diagnostics_unrecognized_release_stays_launchable(ready: Any, cloud_worker: _CloudWorker) -> None:
    lane, opt_in = ready()
    version = "1.4.0-login-7439"
    opt_in = replace(
        opt_in, cli_version=version, help_fixtures=replace(opt_in.help_fixtures, cli_version=version),
        capability_evidence=_evidence_for(version),
    )
    runner = cloud_worker.runner(opt_in)
    for named in (None, lane):
        assert runner.transport_status(named) == TransportStatus("grok-cli", "grok-cli-unknown", "ready")
    assert runner.launch(lane).adopted is False


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        pytest.param(_with_account_proof(listing=[_row(efforts=["low"], speeds=["standard"])]), "unrepresentable",
                     id="unlisted-settings"),
        pytest.param(_with_account_proof(listing=[_row(speeds=["standard"])]), "unrepresentable", id="unlisted-speed"),
        pytest.param(_without_effort_flag, "contract-incompatible", id="no-effort-flag"),
    ],
)
def test_cursor_cloud_diagnostics_opt_in_check_needs_a_receipt_some_lane_can_use(
    ready: Any, cloud_worker: _CloudWorker, mutate: Any, code: str
) -> None:
    lane, opt_in = mutate(*ready(model_params=_PINNED_PARAMS))
    runner = cloud_worker.runner(opt_in)
    assert _diagnosis(runner.transport_status()) == ("refused", _SERVED, "profile-not-qualified")
    assert _diagnosis(runner.transport_status(lane))[2] == code
    for model_params in ((), (("effort", "low"),), (("speed", "standard"),), (("effort", "low"), ("speed", "standard"))):
        assert _diagnosis(runner.transport_status(replace(lane, model_params=model_params)))[0] == "refused"
    assert _cli_calls(cloud_worker.cli) == (0, 0, 0)


def test_cursor_cloud_diagnostics_ping_refusals_and_redaction(ready: Any, cloud_worker: _CloudWorker) -> None:
    lane, opt_in = ready()
    [candidate] = opt_in.candidates
    private = (
        lane.brief, str(opt_in.checkout.checkout_dir), str(candidate.profile.home), str(candidate.profile.grok_home),
        "login-7439", "test-cursor-key", "read message from stdin", _PILOT_MARKER,
    )
    rendered: list[object] = []

    def refused(runner: CursorCloudRunner, act: Callable[[], object], token: str) -> TransportStatus:
        with pytest.raises(RunnerOutage, match=f"^grok-transport-{token}$") as info:
            act()
        status = runner.transport_status()
        unsaved = runner._personal_cli.describe("bc-unsaved")
        rendered.extend((info.value, status, runner.transport_status(lane), unsaved))
        return status

    cloud_worker.patch.setattr(subprocess, "Popen", _POPEN_WITHOUT_SENDER_GUARD)
    for changed, step, code in (
        (_PILOT_AUDIT, "trusted-opt-in", "pilot-pass-only"),
        (replace(opt_in, approved_models=frozenset()), "explicit-grok-pin", "missing-pin"),
        (replace(opt_in, operator_pin=PinRequest("auto")), "explicit-grok-pin", "auto"),
        (_with_2_0_25_help(opt_in, _clap_help()), "cli-contract", "contract-unverified"),
    ):
        runner = cloud_worker.runner(changed)
        assert _diagnosis(refused(runner, runner.ping, code)) == ("refused", step, code)
    bare = GrokCliTransport(opt_in, cloud_worker.sender, clock=lambda: NOW)
    with pytest.raises(LaunchFailed, match="^grok-transport-stop-unconfigured$"):
        bare.ping()
    assert _diagnosis(bare.transport_status()) == ("refused", _CANCEL, "stop-unconfigured")

    offered = cloud_worker.lifecycle.probe_capabilities()
    live = {"capabilities": replace(offered, stop_command=None)}
    cloud_worker.patch.setattr(cloud_worker.lifecycle, "probe_capabilities", lambda: live["capabilities"])
    mismatched = ("refused", _BILLING, "scope-mismatch")
    for changed, before_ping in ((opt_in, _READY_STATUS), (_with_proof(opt_in, "billing", head="other"), mismatched)):
        runner = cloud_worker.runner(changed)
        if before_ping == mismatched:
            assert _diagnosis(refused(runner, lambda: runner.launch(lane), "scope-mismatch")) == mismatched
        live["capabilities"] = replace(offered, stop_command=None)
        status = refused(runner, runner.ping, "ping-refused: missing-remote-stop-command")
        assert _diagnosis(status) == ("refused", _CANCEL, "ping-refused")
        live["capabilities"] = offered
        assert runner.ping() == f"grok-cli-{opt_in.cli_version}"
        assert _diagnosis(runner.transport_status()) == before_ping

    for value in rendered:
        text = f"{value!r} {value}"
        assert [marker for marker in private if marker in text] == [], text


class _LocalAuthority:
    def __init__(self, auth: ControlAuthorization) -> None:
        self.auth = auth

    def authorization_for(self, _qualification_id: str) -> ControlAuthorization:
        return self.auth

    def is_revoked(self, _qualification_id: str) -> bool:
        return False


def _synthetic_reads(
    binding: SyntheticRunBinding, status: str, contract: ContractDecision | None = None
) -> Any:
    row = {
        "id": binding.id,
        "account": binding.account,
        "lane_id": binding.lane_id,
        "head": binding.head,
        "repo": binding.repo,
        "environment": binding.environment,
        "status": status,
    }
    pages = (
        (None, json.dumps({"runs": [], "next_cursor": "page-2"})),
        ("page-2", json.dumps({"runs": [row], "next_cursor": None})),
    )
    return grok_cli.SyntheticReads(
        get_raw=json.dumps(row),
        list_pages=pages,
        contract=contract or _compatible_contract(),
        listing=ListingObservation(truncated=False, paged=True, exhausted=True),
    )


def _record_2_0_25(agent_id: str, workflow_id: str, session_id: str, status: str) -> str:
    return json.dumps({
        "bcId": agent_id,
        "workflowId": workflow_id,
        "agentSessionId": session_id,
        "status": status,
        "isArchived": False,
        "isKilled": False,
    })


def test_cursor_cloud_for_host_factory_leaves_registry(ready: Any, cloud_worker: _CloudWorker) -> None:
    lane, opt_in = ready()
    before_registry = dict(qa_runners._REGISTRY)
    before_for_host = dict(qa_runners._FOR_HOST)
    assert qa_runners._FOR_HOST["cursor-cloud"] is cursor_cloud._for_host

    class SubSource(grok_cli.PersonalCliSource):
        pass

    source = cloud_worker.source(opt_in)
    bad_sources: tuple[Any, ...] = (None, object(), dict(vars(source)), SubSource(**vars(source)))
    for bad in bad_sources:
        with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
            cursor_cloud.for_host_factory(bad)

    factory = cursor_cloud.for_host_factory(source)
    assert qa_runners._REGISTRY == before_registry
    assert qa_runners._FOR_HOST == before_for_host
    assert qa_runners._FOR_HOST["cursor-cloud"] is cursor_cloud._for_host
    assert "grok-cli" not in registered()

    bad_reader: Any = object()
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        factory(MachinesConfig(), bad_reader)

    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(qa_runners._FOR_HOST, "cursor-cloud", factory)
        runner = qa_runners.create_for_host("cursor-cloud", MachinesConfig(), lambda _names: {ACCOUNT: AccountState()})
        assert isinstance(runner, CursorCloudRunner)
        assert runner._allow_new_api_launches is False
        assert runner.launch(lane).adopted is False

        cloud_worker.switch("off")
        disabled = qa_runners.create_for_host("cursor-cloud", MachinesConfig(), lambda _names: {ACCOUNT: AccountState()})
        assert isinstance(disabled, CursorCloudRunner)
        assert disabled._allow_new_api_launches is False
        with pytest.raises(RunnerOutage, match="^grok-transport-opt-in-disabled$"):
            disabled.launch(replace(lane, lane_id="fresh-lane"))

    assert qa_runners._FOR_HOST["cursor-cloud"] is cursor_cloud._for_host
    assert qa_runners._REGISTRY == before_registry
    assert "grok-cli" not in registered()


def test_2_0_25_finished_needs_independent_attempt_and_profile_binding(observed: _Observed) -> None:
    baseline = observed.transport().observe(AGENT_ID)
    assert (baseline.state, baseline.reason, baseline.terminal_observed) == ("ended", "matched-terminal", True)
    assert observed.transport().status(AGENT_ID) == "ended"

    calls_before = len(observed.cli_calls())
    synthetic_binding = SyntheticRunBinding(
        AGENT_ID, PROFILE.account, observed.saved.plan.lane.lane_id, observed.saved.plan.head,
        observed.saved.plan.lane.repo, PROFILE.environment_name,
    )
    missing_binding: Any = None
    swapped_cases = (
        replace(observed.saved, binding=replace(BINDING, attempt_id="swapped-attempt")),
        replace(observed.saved, profile=replace(PROFILE, account="swapped-account")),
        replace(observed.saved, profile=replace(PROFILE, environment_name="swapped-env")),
        replace(observed.saved, profile_key=ProfileKey((1, 1), (2, 2))),
        replace(observed.saved, binding=synthetic_binding),
        replace(observed.saved, binding=missing_binding),
    )
    for bad_saved in swapped_cases:
        observed.saved = bad_saved
        transport = observed.transport()
        seen = transport.observe(AGENT_ID)
        assert (seen.reason, seen.terminal_observed, seen.state) == ("absent-binding", False, "unknown")
        assert transport.status(AGENT_ID) == "running"
    assert len(observed.cli_calls()) == calls_before


def test_synthetic_observation_rejects_mismatched_receipt(
    ready: Any, cloud_worker: _CloudWorker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "Popen", _POPEN_WITHOUT_SENDER_GUARD)
    lane, opt_in = ready()
    prepared = grok_cli.plan_production_launch(lane, opt_in, now=NOW)
    assert isinstance(prepared, grok_cli.LaunchPreparation)
    plan = prepared.launch_plan
    agent_id = _CLOUD_REPLY["id"]
    launched = cloud_worker.runner(opt_in).launch(lane)
    assert launched.agent_id == agent_id
    assert len(cloud_worker.cli.invocations()) == 1

    candidate = opt_in.candidates[0]
    profile_key = measure_profile(candidate.profile)
    assert isinstance(profile_key, ProfileKey)
    profile = TrustedProfile(ACCOUNT, lane.environment_name, lane.model)
    binding = SyntheticRunBinding(agent_id, ACCOUNT, lane.lane_id, plan.head, lane.repo, lane.environment_name)
    saved = SavedAttempt(binding, profile, profile_key, plan, cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION)
    reads_called = 0
    side_effect: list[Callable[[], None]] = []

    def read_synthetic(key: ProfileKey, seen_binding: SyntheticRunBinding) -> Any:
        nonlocal reads_called
        reads_called += 1
        assert key == profile_key and seen_binding == binding
        if side_effect:
            side_effect.pop(0)()
        return _synthetic_reads(seen_binding, "completed")

    def make_transport(
        *, attempt: SavedAttempt = saved, hook: Any = read_synthetic
    ) -> GrokCliTransport:
        return GrokCliTransport(
            opt_in, cloud_worker.sender, lifecycle=cloud_worker.lifecycle,
            attempts=lambda aid: attempt if aid == agent_id else None,
            read_status=lambda _key: cloud_worker.login,
            read_synthetic=hook,
            clock=lambda: NOW,
        )

    ok = make_transport().observe(agent_id)
    assert (ok.cli_version, ok.state, ok.reason, ok.terminal_observed) == (
        SYNTHETIC_COMPATIBLE_CLI_VERSION, "ended", "matched-terminal", True
    )
    assert make_transport().status(agent_id) == "ended"
    via_factory = grok_cli.for_host_factory(
        opt_in, cloud_worker.sender, lifecycle=cloud_worker.lifecycle,
        attempts=lambda aid: saved if aid == agent_id else None,
        read_status=lambda _key: cloud_worker.login,
        read_synthetic=read_synthetic,
        clock=lambda: NOW,
    )(MachinesConfig(), None)
    assert via_factory.observe(agent_id).terminal_observed is True
    assert reads_called == 3

    without_hook = make_transport(hook=None)
    seen = without_hook.observe(agent_id)
    assert (seen.reason, seen.terminal_observed) == ("absent-binding", False)
    assert without_hook.status(agent_id) == "running"

    wrong_type = replace(saved, binding=replace(BINDING, attempt_id=agent_id, profile=profile))
    assert make_transport(attempt=wrong_type).observe(agent_id).reason == "absent-binding"

    for bad_binding in (
        replace(binding, id="other-agent"),
        replace(binding, account="other-account"),
        replace(binding, lane_id="other-lane"),
        replace(binding, environment="other-env"),
        replace(binding, head="0" * 40),
        replace(binding, repo="other/repo"),
    ):
        before = reads_called
        obs = make_transport(attempt=replace(saved, binding=bad_binding)).observe(agent_id)
        assert (obs.reason, obs.terminal_observed) == ("absent-binding", False)
        assert reads_called == before

    [receipt_path] = _receipts(cloud_worker.cli_root)
    original_receipt = receipt_path.read_bytes()
    receipt_data = json.loads(original_receipt)

    for mutate in (
        lambda: receipt_path.write_text(json.dumps({**receipt_data, "agent_id": "bc-other"}), encoding="utf-8"),
        lambda: receipt_path.write_text(
            json.dumps({**receipt_data, "binding": {**receipt_data["binding"], "account": "other-acct"}}),
            encoding="utf-8",
        ),
        lambda: receipt_path.write_text(
            json.dumps({**receipt_data, "binding": {**receipt_data["binding"], "branch": "qa/other"}}),
            encoding="utf-8",
        ),
        lambda: receipt_path.write_text(
            json.dumps({**receipt_data, "binding": {**receipt_data["binding"], "trusted_base": "0" * 40}}),
            encoding="utf-8",
        ),
        lambda: receipt_path.write_text(
            json.dumps({**receipt_data, "binding": {**receipt_data["binding"], "extra": "unexpected"}}),
            encoding="utf-8",
        ),
        lambda: receipt_path.unlink(),
    ):
        mutate()
        before = reads_called
        transport = make_transport()
        obs = transport.observe(agent_id)
        assert (obs.reason, obs.terminal_observed) == ("absent-binding", False)
        assert transport.status(agent_id) == "running"
        assert reads_called == before
        receipt_path.write_bytes(original_receipt)

    other_head = "b" * 40
    for mismatched_plan_attempt in (
        replace(saved, binding=replace(binding, head=other_head), plan=replace(plan, head=other_head)),
        replace(
            saved,
            binding=replace(binding, head=other_head),
            plan=replace(plan, head=other_head, lane=replace(plan.lane, commits=(other_head, plan.trusted_base))),
        ),
    ):
        plan_reads = 0

        def read_other_head(key: ProfileKey, seen_binding: SyntheticRunBinding) -> Any:
            nonlocal plan_reads
            plan_reads += 1
            assert key == profile_key
            return _synthetic_reads(seen_binding, "completed")

        mismatched_plan_transport = make_transport(attempt=mismatched_plan_attempt, hook=read_other_head)
        obs = mismatched_plan_transport.observe(agent_id)
        assert (obs.reason, obs.terminal_observed) == ("absent-binding", False)
        assert mismatched_plan_transport.status(agent_id) == "running"
        assert plan_reads == 0

    for hook_mutation in (
        lambda: receipt_path.write_text(json.dumps({**receipt_data, "agent_id": "bc-other"}), encoding="utf-8"),
        lambda: receipt_path.write_text(
            json.dumps({**receipt_data, "binding": {**receipt_data["binding"], "branch": "qa/other"}}),
            encoding="utf-8",
        ),
    ):
        side_effect.append(hook_mutation)
        obs = make_transport().observe(agent_id)
        assert (obs.reason, obs.terminal_observed) == ("absent-binding", False)
        receipt_path.write_bytes(original_receipt)

    expected_bound = BoundRun(agent_id, agent_id, ACCOUNT, RequestedProfile(lane.model))
    for bad_bound in (
        replace(expected_bound, run_id="bc-other"),
        replace(expected_bound, account="other-acct"),
        replace(expected_bound, requested=RequestedProfile("grok-4.6")),
        replace(expected_bound, requested=RequestedProfile(lane.model, "high")),
    ):
        cloud_worker.lifecycle.register_run(bad_bound)
        before = reads_called
        transport = make_transport()
        obs = transport.observe(agent_id)
        assert (obs.reason, obs.terminal_observed) == ("absent-binding", False)
        assert transport.status(agent_id) == "running"
        assert reads_called == before
        cloud_worker.lifecycle.register_run(expected_bound)

        side_effect.append(lambda target=bad_bound: cloud_worker.lifecycle.register_run(target))
        obs = make_transport().observe(agent_id)
        assert (obs.reason, obs.terminal_observed) == ("absent-binding", False)
        cloud_worker.lifecycle.register_run(expected_bound)

    assert make_transport().status(agent_id) == "ended"

    side_effect.append(lambda: setattr(cloud_worker, "login", _SIGNED_OUT))
    obs = make_transport().observe(agent_id)
    assert (obs.reason, obs.terminal_observed) == ("auth-failed", False)
    cloud_worker.login = _SIGNED_IN

    grok_home = Path(candidate.profile.grok_home)
    moved = tmp_path / "swapped-grok-home"

    def swap_profile() -> None:
        grok_home.rename(moved)
        grok_home.mkdir()

    side_effect.append(swap_profile)
    obs = make_transport().observe(agent_id)
    assert (obs.reason, obs.terminal_observed) == ("absent-binding", False)
    assert make_transport().status(agent_id) == "running"
    assert len(cloud_worker.cli.invocations()) == 1


@pytest.mark.parametrize("cli_version", [SYNTHETIC_COMPATIBLE_CLI_VERSION, PINNED_CLI_VERSION])
def test_worker_round_trips_head_and_base_check(
    cli_version: str, ready: Any, cloud_worker: _CloudWorker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane_a, opt_a = ready()
    prepared_a = grok_cli.plan_production_launch(lane_a, opt_a, now=NOW)
    assert isinstance(prepared_a, grok_cli.LaunchPreparation)
    record = ControlRecord("qual-7563", prepared_a.launch_plan, opt_a.proof_bundle)
    auth = ControlAuthorization(
        qualification_id="qual-7563", approver="owner", approval_policy_id="policy-owner-review",
        control_fixture_digest=control_fixture_digest(prepared_a.launch_plan.lane),
        control_head=prepared_a.launch_plan.head, control_trusted_base=prepared_a.launch_plan.trusted_base,
        control_attempt_id="attempt-1", repo=prepared_a.launch_plan.lane.repo, account=prepared_a.launch_plan.account,
        login_digest=prepared_a.scope.login_digest,
        subscription_scope_digest=prepared_a.scope.subscription_scope_digest,
        environment_fingerprint=prepared_a.launch_plan.environment_fingerprint,
        cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION, help_digest=help_digest(opt_a.help_fixtures),
        model=prepared_a.launch_plan.lane.model or "", model_params=(),
        issued_at=NOW - 10, expires_at=NOW + 10,
    )
    revision_control = RevisionControl(record, _LocalAuthority(auth), "policy-owner-review")

    remote = _git(Path(opt_a.checkout.checkout_dir), "remote", "get-url", "origin")
    head_dir = tmp_path / "head-checkout"
    _git(tmp_path, "clone", remote, str(head_dir))
    _git(head_dir, "switch", "qa/disposable-1")
    (head_dir / "file").write_text("B", encoding="utf-8")
    _git(head_dir, "commit", "-am", "B")
    _git(head_dir, "push")
    head_sha = _git(head_dir, "rev-parse", "HEAD")
    base_sha = opt_a.checkout.trusted_base
    base_dir = tmp_path / "base-checkout"
    _git(head_dir, "worktree", "add", "-b", "qa/disposable-base", str(base_dir), base_sha)
    _git(base_dir, "push", "-u", "origin", "HEAD")

    head_checkout = CheckoutSpec(head_dir, base_sha, head_sha, "factory-qa")
    base_checkout = CheckoutSpec(base_dir, base_sha, base_sha, "factory-qa")
    opt = replace(opt_a, checkout=head_checkout, base_checkout=base_checkout, proof_bundle=None)
    candidate = opt.candidates[0]
    profile_key = measure_profile(candidate.profile)
    assert isinstance(profile_key, ProfileKey)
    profile = TrustedProfile(ACCOUNT, "factory-qa", "grok-4.7")

    monkeypatch.setattr(test_qa_cloud, "BASE", base_sha)
    lab = Lab(tmp_path / "lab", lanes=1, runners=("cursor-cloud",), gate="block")
    trusted = lab.run.thread.base
    qa_cfg = trusted.factory.qa
    runner_cfg = replace(qa_cfg.runners[0], environment="factory-qa", model="grok-4.7")
    lab.run.thread.base = replace(trusted, factory=replace(trusted.factory, qa=replace(qa_cfg, runners=(runner_cfg,))))
    lab.current_head = head_sha
    lab.head_outcome["qa-1"] = "failed"

    lc_dir = tmp_path / "lifecycle-cli"
    lc_dir.mkdir()
    base_lc, _, _ = _make_lifecycle(
        lc_dir, {"help": _raw(STOP_HELP)}, bind=False, cli_version=cli_version,
        max_output_bytes=65536, work_root=cloud_worker.cli_root,
    )
    lc_config = replace(
        base_lc._config,
        home=Path(candidate.profile.home),
        extra_env={"GROK_HOME": str(candidate.profile.grok_home)},
        cli_version=cli_version,
    )

    def set_lifecycle_scenario(scenario: dict[str, Any]) -> None:
        (lc_dir / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")
        (lc_dir / "state.json").unlink(missing_ok=True)

    attempts: dict[str, SavedAttempt] = {}
    remote_status: dict[str, str] = {}
    synth_contract = _compatible_contract()

    def read_synthetic(key: ProfileKey, binding: SyntheticRunBinding) -> Any:
        assert key == profile_key
        return _synthetic_reads(binding, remote_status[binding.id], synth_contract)

    decoded: list[tuple[tuple[Any, ...], dict[str, Any], Any]] = []
    real_grok_decode = grok_cli.observe_versioned_records
    real_obs_decode = grok_cli_observer.observe_versioned_records

    def make_spy(fn: Callable[..., Any]) -> Callable[..., Any]:
        def spy(*args: Any, **kwargs: Any) -> Any:
            result = fn(*args, **kwargs)
            decoded.append((args, kwargs, result))
            return result
        return spy

    monkeypatch.setattr(grok_cli, "observe_versioned_records", make_spy(real_grok_decode))
    monkeypatch.setattr(grok_cli_observer, "observe_versioned_records", make_spy(real_obs_decode))

    def build_runner(patch: pytest.MonkeyPatch) -> tuple[CursorCloudRunner, GrokCliLifecycle]:
        fresh_lc = GrokCliLifecycle(lc_config)
        source = cloud_worker.source(
            opt,
            lifecycle=fresh_lc,
            attempts=attempts.get,
            read_synthetic=read_synthetic if cli_version == SYNTHETIC_COMPATIBLE_CLI_VERSION else None,
            revision_control=revision_control,
        )
        patch.setitem(qa_runners._FOR_HOST, "cursor-cloud", cursor_cloud.for_host_factory(source))
        runner = qa_runners.create_for_host("cursor-cloud", MachinesConfig(), lambda _names: {ACCOUNT: AccountState()})
        assert isinstance(runner, CursorCloudRunner)
        return runner, fresh_lc

    def save_attempt(agent_id: str, lane_id: str, commits: tuple[str, ...]) -> None:
        stub_lane = Lane(
            lane_id=lane_id, brief="stub", repo=REPO, base_ref="main",
            environment_name="factory-qa", model="grok-4.7", commits=commits,
        )
        prepared = grok_cli.plan_production_launch(stub_lane, opt, now=NOW)
        assert isinstance(prepared, grok_cli.LaunchPreparation)
        plan = prepared.launch_plan
        binding: AttemptBinding | SyntheticRunBinding
        if cli_version == SYNTHETIC_COMPATIBLE_CLI_VERSION:
            binding = SyntheticRunBinding(agent_id, ACCOUNT, lane_id, plan.head, REPO, "factory-qa")
        else:
            binding = AttemptBinding(agent_id, agent_id, f"wf-{agent_id}", f"sess-{agent_id}", profile)
        attempts[agent_id] = SavedAttempt(binding, profile, profile_key, plan, cli_version=cli_version)

    def upload_bundle_on_final_intake(run_id: str, lane_no: int, agent_id: str) -> None:
        prefix = lane_prefix(REPO, run_id, lane_no)
        bundle_key = f"{prefix}{BUNDLE_NAME}"
        raw_result = lab.storage.objects[f"{prefix}{RESULT_NAME}"]
        result_doc = json.loads(raw_result)
        sids = [item["id"] for item in result_doc["scenarios"]]
        bundle_bytes, _ = receipts_bundle(sids)
        orig_fetch = lab.storage.fetch

        def fetch(key: str, dest: Path, max_bytes: int) -> bool:
            if key == bundle_key and key not in lab.storage.objects:
                state = GrokCliLifecycle(lc_config).load_state(agent_id)
                if state is not None and state.stop is not None and state.stop.confirmed:
                    lab.storage.objects[key] = bundle_bytes
            return orig_fetch(key, dest, max_bytes)

        monkeypatch.setattr(lab.storage, "fetch", fetch)

    def configure_lane_cli(agent_id: str, phase: str) -> None:
        if cli_version == SYNTHETIC_COMPATIBLE_CLI_VERSION:
            remote_status[agent_id] = "running" if phase == "active" else "completed"
            if phase == "terminal":
                set_lifecycle_scenario({
                    "help": _raw(STOP_HELP),
                    f"stop:{agent_id}": _j({"id": agent_id, "account": ACCOUNT, "acknowledged": True}),
                    f"get:{agent_id}": [
                        _j(_item(agent_id, ACCOUNT, "running", machine="worker-1", cli_version=cli_version)),
                        _j(_item(agent_id, ACCOUNT, "stopped", machine="worker-1", cli_version=cli_version)),
                    ],
                    "list": [
                        _j(_page([_item(agent_id, ACCOUNT, "running", machine="worker-1", cli_version=cli_version)])),
                        _j(_page([_item(agent_id, ACCOUNT, "stopped", machine="worker-1", cli_version=cli_version)])),
                    ],
                })
            else:
                set_lifecycle_scenario({"help": _raw(STOP_HELP)})
        else:
            wf, sess = f"wf-{agent_id}", f"sess-{agent_id}"
            if phase == "active":
                rec = _record_2_0_25(agent_id, wf, sess, "RUNNING")
                set_lifecycle_scenario({
                    "help": _raw(STOP_HELP),
                    f"get:{agent_id}": _raw(rec),
                    "list": _raw(rec + "\n"),
                })
            else:
                fin = _record_2_0_25(agent_id, wf, sess, "FINISHED")
                set_lifecycle_scenario({
                    "help": _raw(STOP_HELP),
                    f"stop:{agent_id}": _j({"id": agent_id, "account": ACCOUNT, "acknowledged": True}),
                    f"get:{agent_id}": [
                        _raw(fin),
                        _j(_item(agent_id, ACCOUNT, "running", machine="worker-1", cli_version=cli_version)),
                        _j(_item(agent_id, ACCOUNT, "stopped", machine="worker-1", cli_version=cli_version)),
                    ],
                    "list": [
                        _raw(fin + "\n"),
                        _j(_page([_item(agent_id, ACCOUNT, "running", machine="worker-1", cli_version=cli_version)])),
                        _j(_page([_item(agent_id, ACCOUNT, "stopped", machine="worker-1", cli_version=cli_version)])),
                    ],
                })

    with pytest.MonkeyPatch.context() as patch:
        runner, active_lc = build_runner(patch)
        lab.worker = lab.new_worker()
        lab.worker.runners = {"cursor-cloud": runner}
        lab.enqueue(ids=1, runner="cursor-cloud", head=head_sha)

        head_agent = "bc-head-1"
        cloud_worker.cli.configure({
            "help": _LIVE_HELP, "list_pages": _EMPTY_LISTING,
            "stdout": json.dumps({"id": head_agent, "url": f"https://grok.x.ai/runs/{head_agent}"}),
        })
        configure_lane_cli(head_agent, "active")
        lab.silent.add((0, 1))
        lab.tick()
        assert len(cloud_worker.cli.invocations()) == 1
        [(head_lane_id, run_id, head_lane_no)] = lab.run.rows(
            "SELECT lane_id, run_id, lane_no FROM qa_lanes WHERE kind = 'head'"
        )
        save_attempt(head_agent, head_lane_id, (head_sha, base_sha))

        lab.tick()
        assert len(decoded) == 1 and decoded[-1][0][0] == cli_version and decoded[-1][2].terminal_observed is False
        assert lab.lanes() == [(0, "head", 1, "running", None, "cursor-cloud")]

        lab.silent.discard((0, 1))
        lab.unbundled.add((0, 1))
        lab.tick()
        poll_before_restart = decoded[-1][:2]
        assert decoded[-1][0][0] == cli_version and decoded[-1][2].terminal_observed is False
        head_progress = lab.worker.progress.load(Attempt(head_lane_id, run_id, 1, "cursor-cloud"))
        assert head_progress is not None and Milestone.CHECKPOINT.value in head_progress.observed

        runner, active_lc = build_runner(patch)
        lab.worker = lab.new_worker()
        lab.worker.runners = {"cursor-cloud": runner}
        lab.tick()
        reconcile_after_restart = decoded[-1][:2]
        assert reconcile_after_restart == poll_before_restart
        assert decoded[-1][0][0] == cli_version and decoded[-1][2].terminal_observed is False

        configure_lane_cli(head_agent, "terminal")
        upload_bundle_on_final_intake(run_id, head_lane_no, head_agent)
        lab.tick()
        assert decoded[-1][0][0] == cli_version and decoded[-1][2].terminal_observed is True
        head_state = active_lc.load_state(head_agent)
        assert head_state is not None and head_state.stop is not None and head_state.stop.confirmed is True
        head_manifest = json.loads((lane_dir(lab.root, REPO, "784", run_id, head_lane_no) / MANIFEST_NAME).read_bytes())
        assert head_manifest["files"] and head_manifest["mismatches"] == [] and head_manifest["commit"] == head_sha
        head_done = lab.worker.progress.load(Attempt(head_lane_id, run_id, 1, "cursor-cloud"))
        assert head_done is not None and Milestone.BUNDLE.value in head_done.observed

        base_agent = "bc-base-1"
        head_listing_row = {
            "id": head_agent, "url": f"https://grok.x.ai/runs/{head_agent}", "account": ACCOUNT,
            "lane_id": head_lane_id, "environment": "factory-qa", "head": head_sha, "repo": REPO,
        }
        cloud_worker.cli.configure({
            "help": _LIVE_HELP,
            "list_pages": {"": json.dumps({"runs": [head_listing_row], "next_cursor": None})},
            "stdout": json.dumps({"id": base_agent, "url": f"https://grok.x.ai/runs/{base_agent}"}),
        })
        configure_lane_cli(base_agent, "active")
        lab.silent.add((1, 1))
        lab.tick()
        assert len(cloud_worker.cli.invocations()) == 2
        [(base_lane_id, base_lane_no)] = lab.run.rows(
            "SELECT lane_id, lane_no FROM qa_lanes WHERE kind = 'base-check'"
        )
        save_attempt(base_agent, base_lane_id, (base_sha,))

        base_calls_start = len(decoded)
        lab.tick()
        assert len(decoded) == base_calls_start + 1
        assert decoded[-1][0][0] == cli_version and decoded[-1][2].terminal_observed is False

        lab.silent.discard((1, 1))
        lab.unbundled.add((1, 1))
        lab.tick()
        base_poll_before_restart = decoded[-1][:2]
        assert decoded[-1][0][0] == cli_version and decoded[-1][2].terminal_observed is False
        base_progress = lab.worker.progress.load(Attempt(base_lane_id, run_id, 1, "cursor-cloud"))
        assert base_progress is not None and Milestone.CHECKPOINT.value in base_progress.observed

        runner, active_lc = build_runner(patch)
        lab.worker = lab.new_worker()
        lab.worker.runners = {"cursor-cloud": runner}
        lab.tick()
        assert decoded[-1][:2] == base_poll_before_restart
        assert decoded[-1][0][0] == cli_version and decoded[-1][2].terminal_observed is False

        configure_lane_cli(base_agent, "terminal")
        upload_bundle_on_final_intake(run_id, base_lane_no, base_agent)
        lab.tick(2)
        assert any(call[0][0] == cli_version and call[2].terminal_observed is True for call in decoded[base_calls_start:])
        base_state = active_lc.load_state(base_agent)
        assert base_state is not None and base_state.stop is not None and base_state.stop.confirmed is True
        base_manifest = json.loads((lane_dir(lab.root, REPO, "784", run_id, base_lane_no) / MANIFEST_NAME).read_bytes())
        assert base_manifest["files"] and base_manifest["mismatches"] == [] and base_manifest["commit"] == base_sha
        base_done = lab.worker.progress.load(Attempt(base_lane_id, run_id, 1, "cursor-cloud"))
        assert base_done is not None and Milestone.BUNDLE.value in base_done.observed

    assert qa_runners._FOR_HOST["cursor-cloud"] is cursor_cloud._for_host
    head_send, base_send = cloud_worker.cli.invocations()
    assert len(_receipts(cloud_worker.cli_root)) == 2
    for sent, checkout, kind in ((head_send, head_checkout, "head"), (base_send, base_checkout, "base")):
        assert sent["cwd"] == str(checkout.checkout_dir)
        assert f"kind: {kind}" in sent["stdin"]
        assert f"tested commit: {checkout.head}" in sent["stdin"]
        assert f"Test commit `{checkout.head}`" in sent["stdin"]
        assert not any("Scenarios are fixed" in value for value in (*sent["argv"], *sent["env"].values()))
    assert lab.lanes() == [
        (0, "head", 1, "reported", None, "cursor-cloud"),
        (1, "base-check", 1, "reported", None, "cursor-cloud"),
    ]
    assert lab.header()["result"] == "FAIL" and lab.header()["cause"] == "product"
    assert lab.run.thread.base.factory.qa.gate == "block"
    assert not list(cloud_worker.rest_root.glob("lanes/*.json"))
    assert "grok-cli" not in registered()
    assert not lab.logs


def test_worker_synthetic_keeps_mismatched_stop_target_unresolved(
    ready: Any, cloud_worker: _CloudWorker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane_a, opt_a = ready()
    prepared_a = grok_cli.plan_production_launch(lane_a, opt_a, now=NOW)
    assert isinstance(prepared_a, grok_cli.LaunchPreparation)
    candidate = opt_a.candidates[0]
    profile_key = measure_profile(candidate.profile)
    assert isinstance(profile_key, ProfileKey)
    profile = TrustedProfile(ACCOUNT, "factory-qa", "grok-4.7")

    base_sha = opt_a.checkout.trusted_base
    head_sha = opt_a.checkout.head
    monkeypatch.setattr(test_qa_cloud, "BASE", base_sha)
    lab = Lab(tmp_path / "lab", lanes=1, runners=("cursor-cloud",), gate="block")
    trusted = lab.run.thread.base
    qa_cfg = trusted.factory.qa
    runner_cfg = replace(qa_cfg.runners[0], environment="factory-qa", model="grok-4.7")
    lab.run.thread.base = replace(trusted, factory=replace(trusted.factory, qa=replace(qa_cfg, runners=(runner_cfg,))))
    lab.current_head = head_sha

    lc_dir = tmp_path / "lifecycle-cli"
    lc_dir.mkdir()
    base_lc, _, _ = _make_lifecycle(
        lc_dir, {"help": _raw(STOP_HELP)}, bind=False, cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION,
        max_output_bytes=65536, work_root=cloud_worker.cli_root,
    )
    lc_config = replace(
        base_lc._config,
        home=Path(candidate.profile.home),
        extra_env={"GROK_HOME": str(candidate.profile.grok_home)},
        cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION,
    )
    active_lc = GrokCliLifecycle(lc_config)
    attempts: dict[str, SavedAttempt] = {}
    remote_status: dict[str, str] = {}
    synth_contract = _compatible_contract()

    def set_lifecycle_scenario(scenario: dict[str, Any]) -> None:
        (lc_dir / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")
        (lc_dir / "state.json").unlink(missing_ok=True)

    def read_synthetic(key: ProfileKey, binding: SyntheticRunBinding) -> Any:
        assert key == profile_key
        return _synthetic_reads(binding, remote_status[binding.id], synth_contract)

    with pytest.MonkeyPatch.context() as patch:
        source = cloud_worker.source(
            opt_a, lifecycle=active_lc, attempts=attempts.get, read_synthetic=read_synthetic,
        )
        patch.setitem(qa_runners._FOR_HOST, "cursor-cloud", cursor_cloud.for_host_factory(source))
        runner = qa_runners.create_for_host("cursor-cloud", MachinesConfig(), lambda _names: {ACCOUNT: AccountState()})
        assert isinstance(runner, CursorCloudRunner)
        lab.worker = lab.new_worker()
        lab.worker.runners = {"cursor-cloud": runner}
        lab.enqueue(ids=1, runner="cursor-cloud", head=head_sha)

        head_agent = "bc-head-1"
        cloud_worker.cli.configure({
            "help": _LIVE_HELP, "list_pages": _EMPTY_LISTING,
            "stdout": json.dumps({"id": head_agent, "url": f"https://grok.x.ai/runs/{head_agent}"}),
        })
        set_lifecycle_scenario({"help": _raw(STOP_HELP)})
        lab.silent.add((0, 1))
        lab.tick()
        [(head_lane_id,)] = lab.run.rows("SELECT lane_id FROM qa_lanes WHERE kind = 'head'")
        stub_lane = Lane(
            lane_id=head_lane_id, brief="stub", repo=REPO, base_ref="main",
            environment_name="factory-qa", model="grok-4.7", commits=(head_sha, base_sha),
        )
        plan = grok_cli.plan_production_launch(stub_lane, opt_a, now=NOW)
        assert isinstance(plan, grok_cli.LaunchPreparation)
        binding = SyntheticRunBinding(head_agent, ACCOUNT, head_lane_id, plan.launch_plan.head, REPO, "factory-qa")
        attempts[head_agent] = SavedAttempt(
            binding, profile, profile_key, plan.launch_plan, cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION
        )

        loaded = active_lc.load_state(head_agent)
        assert loaded is not None
        active_lc.register_run(replace(loaded.bound, run_id="bc-other"))
        remote_status[head_agent] = "completed"
        set_lifecycle_scenario({
            "help": _raw(STOP_HELP),
            "stop:bc-other": _j({"id": "bc-other", "account": ACCOUNT, "acknowledged": True}),
            "get:bc-other": [
                _j(_item("bc-other", ACCOUNT, "running", machine="worker-1", cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION)),
                _j(_item("bc-other", ACCOUNT, "stopped", machine="worker-1", cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION)),
            ],
            "list": [
                _j(_page([_item("bc-other", ACCOUNT, "running", machine="worker-1", cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION)])),
                _j(_page([_item("bc-other", ACCOUNT, "stopped", machine="worker-1", cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION)])),
            ],
        })
        lab.tick()
        mismatched_state = active_lc.load_state(head_agent)
        assert mismatched_state is not None and mismatched_state.stop is None
        assert lab.lanes() == [(0, "head", 1, "running", None, "cursor-cloud")]

        active_lc.register_run(BoundRun(head_agent, head_agent, ACCOUNT, RequestedProfile("grok-4.7")))
        set_lifecycle_scenario({
            "help": _raw(STOP_HELP),
            f"stop:{head_agent}": _j({"id": head_agent, "account": ACCOUNT, "acknowledged": True}),
            f"get:{head_agent}": [
                _j(_item(head_agent, ACCOUNT, "running", machine="worker-1", cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION)),
                _j(_item(head_agent, ACCOUNT, "stopped", machine="worker-1", cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION)),
            ],
            "list": [
                _j(_page([_item(head_agent, ACCOUNT, "running", machine="worker-1", cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION)])),
                _j(_page([_item(head_agent, ACCOUNT, "stopped", machine="worker-1", cli_version=SYNTHETIC_COMPATIBLE_CLI_VERSION)])),
            ],
        })
        lab.tick()
        restored_state = active_lc.load_state(head_agent)
        assert restored_state is not None and restored_state.stop is not None and restored_state.stop.confirmed is True
        assert restored_state.bound.run_id == head_agent


@pytest.fixture
def signed_cursor_lab(ready: Any, cloud_worker: _CloudWorker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A worker that sends its own rendered brief through the personal CLI, with full-size signed upload forms."""
    _, opt_in = ready()
    monkeypatch.setattr(test_qa_cloud, "BASE", opt_in.checkout.trusted_base)
    lab = test_qa_cloud._signed_lab(tmp_path / "lab", "cursor-cloud", gate="block")
    trusted = lab.run.thread.base
    qa_cfg = trusted.factory.qa
    runner_cfg = replace(qa_cfg.runners[0], environment="factory-qa", model="grok-4.7")
    lab.run.thread.base = replace(trusted, factory=replace(trusted.factory, qa=replace(qa_cfg, runners=(runner_cfg,))))
    lab.current_head = opt_in.checkout.head
    lab.silent.add((0, 1))

    def restart() -> None:
        lab.worker = lab.new_worker()
        lab.worker.environ = {}
        lab.worker.runners = {"cursor-cloud": cloud_worker.runner(opt_in)}

    restart()
    return lab, restart


@pytest.mark.parametrize(("ids", "telemetry_sent"), [(1, True), (75, False)], ids=["fits", "too-large"])
def test_worker_drops_telemetry_only_when_the_cursor_assignment_is_too_large(
    signed_cursor_lab: Any, cloud_worker: _CloudWorker, ids: int, telemetry_sent: bool
) -> None:
    lab, restart = signed_cursor_lab
    lab.enqueue(ids=ids, runner="cursor-cloud", head=lab.current_head)
    lab.tick()
    restart()
    lab.tick()

    [sent] = cloud_worker.cli.invocations()
    assert sent["stdin_len"] <= cloud_worker.sender.config.max_message_bytes
    assert (".orch-telemetry" in sent["stdin"]) is telemetry_sent
    assert test_qa_cloud.brief_ids(sent["stdin"]) == {test_qa_cloud.s_id(f"qa-{n}") for n in range(1, ids + 1)}
    assert lab.lanes() == [(0, "head", 1, "running", None, "cursor-cloud")]
    assert len(_receipts(cloud_worker.cli_root)) == 1


@pytest.mark.parametrize("cancelled", [False, True], ids=["restart", "cancel"])
def test_worker_recovers_a_lost_reply_after_dropping_telemetry(
    signed_cursor_lab: Any, cloud_worker: _CloudWorker, cancelled: bool
) -> None:
    lab, restart = signed_cursor_lab
    job = lab.enqueue(ids=75, runner="cursor-cloud", head=lab.current_head)
    with pytest.MonkeyPatch.context() as patch, pytest.raises(_Killed):
        patch.setattr(grok_cli_send, "_commit_receipt", _kill)
        lab.tick()
    [receipt] = _receipts(cloud_worker.cli_root)
    binding = json.loads(receipt.read_bytes())["binding"]
    run = {
        **_CLOUD_REPLY, "account": ACCOUNT, "lane_id": binding["lane_id"], "head": binding["head"],
        "environment": "factory-qa", "repo": binding["repo"],
    }
    cloud_worker.cli.configure(_listed(run))
    if cancelled:
        cloud_worker.use_lifecycle(_stop_scenario(
            [_status_reply(run["id"], "running"), _status_reply(run["id"], "stopped")],
            stop=_j({"id": run["id"], "account": ACCOUNT, "acknowledged": True}),
        ))
        with lab.run.queue.connect() as connection:
            connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job,))
    restart()
    lab.tick()

    [row] = lab.run.rows("SELECT state, reason, agent_id FROM qa_lanes")
    assert tuple(row) == ("cancelled" if cancelled else "running", None, run["id"])
    assert len(cloud_worker.cli.invocations()) == 1


@pytest.mark.parametrize("reason", ["disabled", "exhausted", "billing", "incompatible"])
def test_personal_preflight_refusal_preserves_worker_streak(
    tmp_path: Path, ready: Any, host: _TrustedHost, reason: str
) -> None:
    (tmp_path / "lab").mkdir()
    prepared, opt_in = ready()
    queued = _QueuedLane(tmp_path, host.worker, prepared, opt_in, runners=("cursor-cloud", "claude-cloud"))
    if reason == "disabled":
        host.worker.switch(None)
    elif reason == "exhausted":
        host.worker.state = AccountState(limited=True)
    elif reason == "billing":
        opt_in = replace(opt_in, proof_bundle=ProductionProofBundle(pilot_report=_PILOT_AUDIT))
    else:
        opt_in = _with_2_0_25_help(opt_in, _clap_help())
    queued.restart(host.worker.runner(opt_in))
    with queued.lab.run.queue.connect() as db:
        db.execute(
            "INSERT INTO qa_runner_failures (repo, runner, failures, last_error) "
            "SELECT lower(repo), 'cursor-cloud', 4, 'RunnerOutage' FROM jobs WHERE id = ?", (queued.job,)
        )
    queued.lab.tick()
    assert tuple(queued.lab.run.rows("SELECT runner, state FROM qa_lanes")[0]) == ("claude-cloud", "running")
    assert not host.worker.cli.invocations()
    assert not _receipts(host.worker.cli_root)
    assert queued.lab.run.rows("SELECT until FROM qa_runner_backoff WHERE runner = 'cursor-cloud'")
    assert [tuple(row) for row in queued.lab.run.rows(
        "SELECT failures, last_error FROM qa_runner_failures WHERE runner = 'cursor-cloud'"
    )] == [(4, "RunnerOutage")]


def test_worker_announces_subscription_transport_without_account_data(
    ready: Any, host: _TrustedHost, capsys: pytest.CaptureFixture[str]
) -> None:
    _, opt_in = ready()
    host.plain()
    host.trusted(opt_in)
    host.trusted(_with_2_0_25_help(opt_in, _clap_help()))
    lines = [line for line in capsys.readouterr().err.splitlines() if "cursor transport=" in line]
    assert lines == [
        "orch qa-worker: cursor transport=cursor-api-v1 state=metered-disabled",
        "orch qa-worker: cursor transport=grok-cli state=ready",
        "orch qa-worker: cursor transport=grok-cli state=refused step=cli-contract reason=contract-unverified",
    ]
    assert _cli_calls(host.worker.cli) == (0, 0, 0)


def test_trusted_reader_uses_the_bound_cli_profile_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from lib.qa_runners.grok_cli_lifecycle import GrokCliLifecycleConfig

    binary = tmp_path / "grok"
    binary.write_text("""#!/usr/bin/env python3
import os, sys
from pathlib import Path
assert sys.argv[1:] == ['whoami', '--format', 'json']
assert Path.cwd() == Path.home()
assert 'CURSOR_API_KEY' not in os.environ
assert 'GROK_API_KEY' not in os.environ
login = Path(os.environ['GROK_HOME'])
(Path.home() / 'called').touch()
print((login / 'fixture.json').read_text())
""")
    binary.chmod(0o700)
    monkeypatch.setenv("CURSOR_API_KEY", "unused")
    monkeypatch.setenv("GROK_API_KEY", "unused")

    def lifecycle(name: str, raw: str) -> GrokCliLifecycle:
        root = tmp_path / name
        (root / "home").mkdir(parents=True)
        (root / "grok").mkdir()
        (root / "grok/fixture.json").write_text(raw)
        return GrokCliLifecycle(GrokCliLifecycleConfig(
            str(binary), root / "home", extra_env={"GROK_HOME": str(root / "grok")},
            cli_version="2.0.25", work_root=root / "runs",
        ))

    first = lifecycle("first", '{"status":"unauthenticated","isAuthenticated":false}')
    second = lifecycle("second", '{"status":"authenticated","isAuthenticated":true,"name":"private"}')
    key1, key2 = first.profile_key(), second.profile_key()
    assert key1 is not None and key2 is not None
    read = grok_cli.profile_status_reader({"first": first, "second": second})
    assert read(key2) == (0, b'{"status":"authenticated","isAuthenticated":true}')
    assert not (tmp_path / "first/home/called").exists()
    assert read(key1) == (0, b'{"status":"unauthenticated","isAuthenticated":false}')
    (tmp_path / "first/grok/fixture.json").write_text('{"status":"authenticated","isAuthenticated":1}')
    assert read(key1) == (1, b"")
    other = GrokCliLifecycle(replace(second._config, work_root=tmp_path / "separate"))
    with pytest.raises(LaunchFailed, match="grok-transport-config"):
        grok_cli.profile_status_reader({"one": second, "two": other})
    (tmp_path / "second/home/called").unlink()
    old = GrokCliLifecycle(replace(second._config, cli_version="unknown"))
    assert old.read_signin(key2) == (1, b"")
    (tmp_path / "second/grok").rename(tmp_path / "moved")
    (tmp_path / "second/grok").mkdir()
    assert read(key2) == (1, b"")
    assert read(second.profile_key()) == (1, b"")
    assert not (tmp_path / "second/home/called").exists()
