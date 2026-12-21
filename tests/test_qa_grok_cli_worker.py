from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

from lib.qa_runners import Lane, registered
from lib.qa_runners.grok_cli import evaluate_versioned_contract, resolve_pin
from lib.qa_runners.grok_cli_contract import (
    PINNED_CLI_VERSION,
    SAFE_REPLY_METHODS,
    CapabilityEvidence,
    CapabilityMatrix,
    CommandRequest,
    HelpFixtures,
    SafeReplyEvidence,
    capability_matrix,
    evaluate_contract,
    grok_cli_2_0_25_help,
    synthetic_compatible_contract_inputs,
)
from lib.qa_runners.grok_cli_help import capability_matrix_from_help
from lib.qa_runners.grok_cli_plan import PinRequest, Refusal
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
