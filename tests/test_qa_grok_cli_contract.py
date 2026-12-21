from __future__ import annotations

import ast
import json
import logging
from collections.abc import Callable
from dataclasses import asdict, fields, replace
from pathlib import Path
from typing import Any

import pytest

from lib.qa_runners import Lane, grok_cli_contract, grok_cli_plan, registered
from lib.qa_runners.grok_cli_contract import (
    ABSENCE_REASONS,
    CONSUMER_REASONS,
    KNOWN_REASONS,
    MAX_HELP_BYTES,
    MAX_HELP_LINES,
    PAGING_METHODS,
    PINNED_CLI_VERSION,
    PRIVATE_DELIVERY_METHODS,
    REMOTE_TERMINAL_METHODS,
    SAFE_REPLY_METHODS,
    SYNTHETIC_COMPATIBLE_CLI_VERSION,
    AbsenceDecision,
    CapabilityEvidence,
    CommandRequest,
    ContractDecision,
    HelpFixtures,
    ListingObservation,
    PagingEvidence,
    PrivateDeliveryEvidence,
    RemoteTerminalEvidence,
    SafeReplyEvidence,
    SyntheticCompatibleInputs,
    WorkerConsumerDecision,
    WorkerRuntimeProofs,
    capability_matrix,
    consume_contract_decision,
    contract_plan_gate,
    evaluate_contract,
    grok_cli_2_0_25_help,
    listing_proves_absence,
    parse_help,
    synthetic_compatible_contract_inputs,
    verify_capability_evidence,
)
from lib.qa_runners.grok_cli_lifecycle import _parse_cloud_help
from lib.qa_runners.grok_cli_plan import CheckoutSpec, ChildProfile, LaunchPlan, PinRequest, Refusal
from tests.test_qa_grok_cli_plan import ACCOUNT, NOW, _proof, _target
from tests.test_qa_grok_cli_plan import git_calls as git_calls
from tests.test_qa_grok_cli_plan import git_fixture as git_fixture
from tests.test_qa_grok_cli_plan import profile_fixture as profile_fixture

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "lib/qa_runners/grok_cli_contract.py"
UNSUPPORTED = {"--effort", "--speed", "--stdin", "--environment", "--cursor", "stop", "cancel"}


def _pad_to_bytes(text: str, size: int) -> str:
    return text + "x" * (size - len(text.encode("utf-8")) - 1) + "\n"


def test_2_0_25_help_shape() -> None:
    fixtures = grok_cli_2_0_25_help()
    assert fixtures.cli_version == "2.0.25"
    for text in (fixtures.cloud, fixtures.send, fixtures.get, fixtures.list_help):
        assert isinstance(text, str)
        assert len(text.encode("utf-8")) <= MAX_HELP_BYTES
        assert len(text.split("\n")) <= MAX_HELP_LINES

    matrix = capability_matrix(fixtures)
    assert matrix is not None
    assert matrix.subcommands == {"send", "get", "list"}
    assert matrix.send_flags == {"--message", "--model", "--format"}
    assert matrix.get_flags == {"--format"}
    assert matrix.list_flags == {"--limit", "--status", "--format"}
    assert matrix.stop_subcommand is False
    assert matrix.private_input_channel is False
    assert matrix.complete_paging is False
    for declared in (matrix.subcommands, matrix.send_flags, matrix.get_flags, matrix.list_flags):
        assert not declared & UNSUPPORTED


def test_lifecycle_probe_agrees_on_cloud_fixture() -> None:
    fixtures = grok_cli_2_0_25_help()
    matrix = capability_matrix(fixtures)
    assert matrix is not None
    caps = _parse_cloud_help(fixtures.cloud)
    assert caps.cloud_get is True and caps.cloud_get == ("get" in matrix.subcommands)
    assert caps.cloud_list is True and caps.cloud_list == ("list" in matrix.subcommands)
    assert caps.stop_command is None and matrix.stop_subcommand is False


def _request(pin: PinRequest = PinRequest("grok-x"), **flags: frozenset[str]) -> CommandRequest:
    return CommandRequest(pin=pin, approved_models=frozenset({"grok-x"}), **flags)


def _edit(field: str, change):  # type: ignore[no-untyped-def]
    def apply(fixtures: HelpFixtures) -> HelpFixtures:
        return replace(fixtures, **{field: change(getattr(fixtures, field))})

    return apply


_BAD_INPUTS = [
    pytest.param(lambda f: replace(f, list_help=f.send), id="send-help-as-list"),
    pytest.param(_edit("get", lambda t: t.split("\n", 1)[1]), id="missing-usage"),
    pytest.param(_edit("send", lambda t: _pad_to_bytes(t, MAX_HELP_BYTES + 1)), id="over-max-bytes"),
    pytest.param(
        _edit("send", lambda t: t + "\n" * (MAX_HELP_LINES + 1 - len(t.split("\n")) + 1)), id="over-max-lines"
    ),
    pytest.param(_edit("send", lambda t: t.replace("model to request", "model\x00to request")), id="nul"),
    pytest.param(_edit("list_help", lambda t: t.replace("output format", "\x1b[1moutput\x1b[0m format")), id="ansi"),
    pytest.param(_edit("get", lambda t: t.replace("\n", "\r\n")), id="carriage-return"),
    pytest.param(_edit("send", lambda t: t.replace("output format", "output \ud800format")), id="lone-surrogate"),
    pytest.param(_edit("send", lambda t: t.encode("utf-8")), id="bytes"),
    pytest.param(_edit("send", lambda t: t + "  --format <format>     again\n"), id="duplicate-flag"),
    pytest.param(
        _edit("cloud", lambda t: t.replace("  help [command]", "  get <id>          again\n  help [command]")),
        id="duplicate-subcommand",
    ),
    pytest.param(_edit("send", lambda t: t.replace("  --model <model>", "  --model=<model>")), id="malformed-option"),
    pytest.param(
        _edit("list_help", lambda t: t.replace("List cloud tasks\n", "List cloud tasks\n  --cursor <c>  next page\n")),
        id="indented-row-outside-section",
    ),
    pytest.param(_edit("get", lambda t: t + "\nOptions:\n  --format <format>  again\n"), id="second-options-header"),
    pytest.param(_edit("send", lambda t: t + "\nCommands:\n  stop  stop a task\n"), id="commands-in-send-help"),
    pytest.param(_edit("list_help", lambda t: t.split("\nOptions:\n", 1)[0] + "\n"), id="list-help-without-options"),
    pytest.param(
        _edit(
            "send", lambda t: t.replace("task message text\n", "task message text\n                        wrapped\n")
        ),
        id="wrapped-continuation",
    ),
    pytest.param(
        _edit("cloud", lambda t: t.replace("list cloud tasks", "List runs that require a manual\n  stop")),
        id="bare-stop-continuation",
    ),
    pytest.param(
        _edit("cloud", lambda t: t.replace("list cloud tasks", "List runs; cannot\n  cancel <id>")),
        id="bare-cancel-with-argument-continuation",
    ),
    pytest.param(
        _edit("send", lambda t: t.replace("task message text", "Never use\n  --stdin")),
        id="bare-stdin-continuation",
    ),
    pytest.param(
        _edit("list_help", lambda t: t.replace("filter by task status", "There is no\n  --cursor <c>")),
        id="bare-cursor-with-argument-continuation",
    ),
    pytest.param(
        _edit("send", lambda t: t.replace("Options:\n", "Options:\n  --stdin\n")),
        id="bare-option-before-described-rows",
    ),
    pytest.param(
        _edit(
            "send",
            lambda t: (
                "Usage: grok cloud send [options]\nUsage: grok cloud get [options] <id>\n"
                "Options:\n  --stdin  read input\n"
            ),
        ),
        id="second-usage-header",
    ),
    pytest.param(
        _edit("cloud", lambda t: t.replace("Commands:\n", "USAGE: grok cloud get <id>\nCommands:\n")),
        id="second-usage-header-between-sections",
    ),
    pytest.param(_edit("get", lambda t: t + "\nUsage: grok cloud get\n"), id="trailing-usage-header"),
]


@pytest.mark.parametrize("mutate", _BAD_INPUTS)
def test_parser_strictness(mutate) -> None:  # type: ignore[no-untyped-def]
    fixtures = grok_cli_2_0_25_help()
    assert capability_matrix(fixtures) is not None
    assert capability_matrix(mutate(fixtures)) is None
    decision = evaluate_contract(mutate(fixtures), _request())
    assert (decision.status, decision.reasons, decision.matrix) == ("unverified", ("ambiguous-help",), None)
    assert decision.launch_authorized is False


def test_parser_strictness_accepts_help_at_exact_bounds() -> None:
    fixtures = grok_cli_2_0_25_help()
    at_bytes = replace(fixtures, send=_pad_to_bytes(fixtures.send, MAX_HELP_BYTES))
    lines = fixtures.send.split("\n")
    at_lines = replace(fixtures, send=fixtures.send + "\n" * (MAX_HELP_LINES - len(lines) + 1))
    assert len(at_bytes.send.encode("utf-8")) == MAX_HELP_BYTES
    assert capability_matrix(at_bytes) == capability_matrix(fixtures)
    assert capability_matrix(at_lines) == capability_matrix(fixtures)


def test_parser_strictness_accepts_unambiguous_bare_rows_and_usage_prose() -> None:
    fixtures = grok_cli_2_0_25_help()
    unambiguous = replace(
        fixtures,
        cloud="Usage: grok cloud [command]\n\nCommands:\n  send\n  list\n  get <id>\n",
        get=fixtures.get.replace("output format", "Usage: json or text") + "\nUsage limits apply.\n",
    )
    assert capability_matrix(unambiguous) == capability_matrix(fixtures)


def test_parser_strictness_prose_grants_nothing() -> None:
    fixtures = grok_cli_2_0_25_help()
    mentioned = replace(
        fixtures,
        cloud=fixtures.cloud.replace("start a cloud task", "start a task; stop or cancel are unsupported")
        + "\nUse grok cloud stop or grok cloud cancel to end a task.\n",
        send=fixtures.send.replace("task message text", "task message text, or pipe it with --stdin")
        + "\nPass --stdin to read the message privately.\n",
        list_help=fixtures.list_help.replace("maximum tasks to show", "maximum tasks; use --cursor for more")
        + "\nSee --cursor and cloud stop.\n",
    )
    matrix = capability_matrix(mentioned)
    assert matrix is not None
    assert matrix == capability_matrix(fixtures)
    assert matrix.stop_subcommand is False
    assert matrix.private_input_channel is False
    assert matrix.complete_paging is False

    declared = replace(
        fixtures,
        send=fixtures.send.replace("  -h, --help", "  --stdin               read message from stdin\n  -h, --help"),
    )
    declared_matrix = capability_matrix(declared)
    assert declared_matrix is not None
    assert declared_matrix.private_input_channel is True


def test_module_is_offline_and_unregistered() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    allowed_modules = {"__future__", "re", "dataclasses", "typing", "collections.abc", "lib.qa_runners.grok_cli_plan"}
    banned_calls = {"open", "exec", "eval", "__import__", "register"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name in allowed_modules, alias.name
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module in allowed_modules, node.module
            if node.module == "lib.qa_runners.grok_cli_plan":
                assert {alias.name for alias in node.names} <= {
                    "Gate",
                    "LaunchPlan",
                    "PinRequest",
                    "Refusal",
                    "SUPPORTED_CLI_PARAMS",
                }
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            assert name not in banned_calls, name
    assert "grok-cli" not in registered()
    assert "grok_cli_contract" not in (ROOT / "lib/qa_runners/__init__.py").read_text(encoding="utf-8")


_ADD_STDIN = _edit("send", lambda t: t.replace("  -h, --help", "  --stdin               read stdin\n  -h, --help"))
_ADD_CURSOR = _edit("list_help", lambda t: t.replace("  -h, --help", "  --cursor <c>         next page\n  -h, --help"))
_ADD_STOP = _edit("cloud", lambda t: t.replace("  help [command]", "  stop <id>         stop a task\n  help [command]"))
_BASELINE_REASONS = {"unproved-private-input", "unsupported-paging", "missing-unattended-stop"}


def _capable_help() -> HelpFixtures:
    """Hypothetical help with every capability 2.0.25 lacks, except --effort, --speed and --environment."""
    return _ADD_STOP(_ADD_CURSOR(_ADD_STDIN(grok_cli_2_0_25_help())))


def _safe_reply_evidence(version: str = PINNED_CLI_VERSION) -> CapabilityEvidence:
    return CapabilityEvidence(
        cli_version=version,
        safe_reply_interpretation=SafeReplyEvidence(version, True, next(iter(SAFE_REPLY_METHODS))),
    )


def _evidence_for(fixtures: HelpFixtures) -> CapabilityEvidence:
    matrix = capability_matrix(fixtures)
    assert matrix is not None
    version = fixtures.cli_version
    stop_cmd = "stop" if "stop" in matrix.subcommands else "cancel"
    safe_reply_declared = (
        "--format" in matrix.send_value_flags
        and "--format" in matrix.get_value_flags
        and "--format" in matrix.list_value_flags
    )
    return CapabilityEvidence(
        cli_version=version,
        private_delivery=(
            PrivateDeliveryEvidence(version, True, next(iter(PRIVATE_DELIVERY_METHODS)))
            if matrix.private_input_channel
            else None
        ),
        remote_terminal_confirmation=(
            RemoteTerminalEvidence(version, True, next(iter(REMOTE_TERMINAL_METHODS)), stop_cmd)
            if matrix.stop_subcommand
            else None
        ),
        safe_reply_interpretation=(
            SafeReplyEvidence(version, True, next(iter(SAFE_REPLY_METHODS))) if safe_reply_declared else None
        ),
        paging=PagingEvidence(version, True, next(iter(PAGING_METHODS))) if matrix.complete_paging else None,
    )


def test_2_0_25_reasons() -> None:
    without_evidence = evaluate_contract(grok_cli_2_0_25_help(), _request())
    assert without_evidence.status == "unverified"
    assert without_evidence.reasons == (
        "incomplete-proof",
        "missing-unattended-stop",
        "unproved-private-input",
        "unproved-safe-reply-interpretation",
        "unsupported-paging",
    )
    assert without_evidence.rejected_flags == without_evidence.unsupported_params == ()
    assert without_evidence.matrix == capability_matrix(grok_cli_2_0_25_help())
    assert without_evidence.launch_authorized is False

    decision = evaluate_contract(grok_cli_2_0_25_help(), _request(), _safe_reply_evidence())
    assert decision.status == "incompatible"
    assert decision.reasons == ("missing-unattended-stop", "unproved-private-input", "unsupported-paging")
    assert decision.rejected_flags == decision.unsupported_params == ()
    assert decision.matrix == capability_matrix(grok_cli_2_0_25_help())
    assert decision.launch_authorized is False


def _drop(field: str, token: str):  # type: ignore[no-untyped-def]
    return _edit(field, lambda t: "".join(row for row in t.splitlines(True) if token not in row))


@pytest.mark.parametrize(
    ("mutate", "request_", "only"),
    [
        pytest.param(_drop("send", "--stdin"), _request(), "unproved-private-input", id="stdin"),
        pytest.param(_drop("list_help", "--cursor"), _request(), "unsupported-paging", id="cursor"),
        pytest.param(_drop("cloud", "  stop "), _request(), "missing-unattended-stop", id="stop"),
        pytest.param(_drop("cloud", "  get "), _request(), "missing-required-subcommand", id="get"),
        pytest.param(_drop("send", "--model"), _request(), "missing-required-flags", id="send-model"),
        pytest.param(_drop("get", "--format"), _request(), "missing-required-flags", id="get-format"),
        pytest.param(_drop("list_help", "--format"), _request(), "missing-required-flags", id="list-format"),
        pytest.param(
            lambda f: f,
            _request(requested_send_flags=frozenset({"--environment"})),
            "incompatible-requested-flags",
            id="environment",
        ),
        pytest.param(lambda f: f, _request(PinRequest("grok-y")), "unsupported-pin-or-param", id="unapproved-pin"),
    ],
)
def test_reasons_are_separate(mutate, request_: CommandRequest, only: str) -> None:  # type: ignore[no-untyped-def]
    assert evaluate_contract(_capable_help(), _request()).status == "unverified"
    assert evaluate_contract(_capable_help(), _request(), _strong_evidence()).status == "compatible"
    mutated = mutate(_capable_help())
    decision = evaluate_contract(mutated, request_, _evidence_for(mutated))
    assert (decision.status, decision.reasons) == ("incompatible", (only,))


@pytest.mark.parametrize(
    ("field", "flag"),
    [("requested_send_flags", flag) for flag in ("--effort", "--speed", "--stdin", "--environment")]
    + [("requested_list_flags", "--cursor")],
)
def test_requested_flags_rejected_not_dropped(field: str, flag: str) -> None:
    request = _request(**{field: frozenset({flag, "--format"})})
    decision = evaluate_contract(grok_cli_2_0_25_help(), request, _safe_reply_evidence())
    assert decision.status == "incompatible"
    assert set(decision.reasons) == _BASELINE_REASONS | {"incompatible-requested-flags"}
    assert decision.rejected_flags == (flag,)

    without_evidence = evaluate_contract(grok_cli_2_0_25_help(), request)
    assert without_evidence.status == "unverified"
    assert without_evidence.rejected_flags == (flag,)
    assert {"incomplete-proof", "unproved-safe-reply-interpretation", "incompatible-requested-flags"} <= set(
        without_evidence.reasons
    )


def test_requested_flags_rejected_not_dropped_when_unknown() -> None:
    decision = evaluate_contract(
        _capable_help(), _request(requested_send_flags=frozenset({"--sentinel-7328"})), _strong_evidence()
    )
    assert decision.status == "incompatible"
    assert decision.reasons == ("incompatible-requested-flags",)
    assert decision.rejected_flags == ()
    assert "sentinel" not in repr(decision)


@pytest.mark.parametrize("param", ["effort", "speed"])
def test_pin_params_refused_not_dropped(param: str) -> None:
    request = _request(PinRequest("grok-x", **{param: "high"}))
    decision = evaluate_contract(_capable_help(), request, _strong_evidence())
    assert decision.status == "incompatible"
    assert decision.reasons == ("incompatible-requested-flags", "unsupported-pin-or-param")
    assert decision.unsupported_params == (param,)
    assert decision.rejected_flags == (f"--{param}",)
    assert request == _request(PinRequest("grok-x", **{param: "high"}))

    declare = _edit("send", lambda t: t.replace("  -h, --help", f"  --{param} <value>      tune\n  -h, --help"))
    assert evaluate_contract(declare(_capable_help()), request, _strong_evidence()).status == "compatible"
    for value in ("", "high;x"):
        refused = evaluate_contract(
            declare(_capable_help()), _request(PinRequest("grok-x", **{param: value})), _strong_evidence()
        )
        assert (refused.status, refused.reasons, refused.unsupported_params) == (
            "incompatible",
            ("unsupported-pin-or-param",),
            (param,),
        )


@pytest.mark.parametrize(
    "model", [None, "", "grok-auto", "grok-4-latest", "grok-default", "grok-unknown", "gpt-5", "Grok-x", "grok-x\n"]
)
def test_unsupported_models_refused_not_substituted(model: str | None) -> None:
    approved = frozenset({"grok-x"} | ({model} if model is not None else set()))
    request = CommandRequest(pin=PinRequest(model), approved_models=approved)
    decision = evaluate_contract(_capable_help(), request, _strong_evidence())
    assert (decision.status, decision.reasons) == ("incompatible", ("unsupported-pin-or-param",))
    assert request.pin == PinRequest(model)
    assert "model" not in {field.name for field in fields(ContractDecision)}
    assert "grok-x" not in repr(decision)
    with pytest.raises(TypeError):
        evaluate_contract(
            _capable_help(),
            replace(_request(), approved_models="grok-x-large"),  # type: ignore[arg-type]
            _strong_evidence(),
        )


def test_pin_rules_match_grok_cli_plan() -> None:
    assert grok_cli_contract._GROK_PIN_RE.pattern == grok_cli_plan._GROK_PIN_RE.pattern
    assert grok_cli_contract._PARAM_VALUE_RE.pattern == grok_cli_plan._PARAM_VALUE_RE.pattern
    assert grok_cli_contract._UNRESOLVED_SEGMENTS == grok_cli_plan._AUTO_SEGMENTS | {"unknown"}


def test_launch_never_authorized() -> None:
    compatible = evaluate_contract(_capable_help(), _request(), _strong_evidence())
    assert compatible.status == "compatible"
    for help_, evidence in (
        (_capable_help(), None),
        (_capable_help(), _strong_evidence()),
        (grok_cli_2_0_25_help(), None),
        (grok_cli_2_0_25_help(), _safe_reply_evidence()),
        (replace(_capable_help(), send=""), None),
    ):
        assert evaluate_contract(help_, _request(), evidence).launch_authorized is False
    for change in (
        {"launch_authorized": True},
        {"launch_authorized": 0},
        {"reasons": ("free text",)},
        {"rejected_flags": ("--sentinel",)},
        {"unsupported_params": ("model",)},
    ):
        with pytest.raises(ValueError):
            replace(compatible, **change)


def _with_send_option(row: str):  # type: ignore[no-untyped-def]
    return _edit("send", lambda t: t.replace("  -h, --help", f"  {row}\n  -h, --help"))


@pytest.mark.parametrize("param", ["effort", "speed"])
def test_pin_params_need_an_option_that_takes_a_value(param: str) -> None:
    request = _request(PinRequest("grok-x", **{param: "slow"}))
    for row in (f"--{param}               tune", f"--{param} [value]       tune"):
        decision = evaluate_contract(_with_send_option(row)(_capable_help()), request, _strong_evidence())
        assert decision.status == "incompatible"
        assert decision.reasons == ("incompatible-requested-flags", "unsupported-pin-or-param")
        assert decision.unsupported_params == (param,)
        assert decision.rejected_flags == (f"--{param}",)
    valued = _with_send_option(f"--{param} <value>       tune")(_capable_help())
    assert evaluate_contract(valued, request, _strong_evidence()).status == "compatible"
    switch_only = evaluate_contract(
        _with_send_option(f"--{param}               tune")(_capable_help()),
        _request(requested_send_flags=frozenset({f"--{param}"})),
        _strong_evidence(),
    )
    assert switch_only.status == "compatible"


@pytest.mark.parametrize(
    ("mutate", "reasons"),
    [
        pytest.param(
            _edit("send", lambda t: t.replace("--model <model>  ", "--model          ")),
            ("missing-required-flags",),
            id="bare-model",
        ),
        pytest.param(
            _edit("send", lambda t: t.replace("--format <format>", "--format         ")),
            ("missing-required-flags",),
            id="bare-send-format",
        ),
        pytest.param(
            _edit("get", lambda t: t.replace("--format <format>", "--format         ")),
            ("missing-required-flags",),
            id="bare-get-format",
        ),
        pytest.param(
            _edit("list_help", lambda t: t.replace("--cursor <c>", "--cursor    ")),
            ("unsupported-paging",),
            id="bare-cursor",
        ),
    ],
)
def test_value_options_declared_without_a_value_are_refused(mutate, reasons: tuple[str, ...]) -> None:  # type: ignore[no-untyped-def]
    assert evaluate_contract(_capable_help(), _request(), _strong_evidence()).status == "compatible"
    mutated = mutate(_capable_help())
    decision = evaluate_contract(mutated, _request(), _evidence_for(mutated))
    assert (decision.status, decision.reasons) == ("incompatible", reasons)


def _strong_evidence(version: str = PINNED_CLI_VERSION, *, stop_subcommand: str = "stop") -> CapabilityEvidence:
    return CapabilityEvidence(
        cli_version=version,
        private_delivery=PrivateDeliveryEvidence(version, True, next(iter(PRIVATE_DELIVERY_METHODS))),
        remote_terminal_confirmation=RemoteTerminalEvidence(
            version, True, next(iter(REMOTE_TERMINAL_METHODS)), stop_subcommand
        ),
        safe_reply_interpretation=SafeReplyEvidence(version, True, next(iter(SAFE_REPLY_METHODS))),
        paging=PagingEvidence(version, True, next(iter(PAGING_METHODS))),
    )


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"send_flags": {"--message", "--model", "--format"}}, id="set-not-frozenset"),
        pytest.param({"send_flags": frozenset({123})}, id="non-str-element"),
        pytest.param({"send_flags": frozenset({"--message", "--sentinel"})}, id="unknown-send-flag"),
        pytest.param({"subcommands": frozenset({"send", "cancel2"})}, id="unknown-subcommand"),
        pytest.param(
            {"send_flags": frozenset({"--message"}), "send_value_flags": frozenset({"--format"})},
            id="send-value-flag-undeclared",
        ),
        pytest.param(
            {"get_flags": frozenset(), "get_value_flags": frozenset({"--format"})},
            id="get-value-flag-undeclared",
        ),
        pytest.param(
            {"list_flags": frozenset({"--limit"}), "list_value_flags": frozenset({"--cursor"})},
            id="list-value-flag-undeclared",
        ),
    ],
)
def test_capability_matrix_closed_vocabulary(changes: dict[str, Any]) -> None:
    base = capability_matrix(grok_cli_2_0_25_help())
    assert base is not None
    with pytest.raises(ValueError) as exc_info:
        replace(base, **changes)
    assert "sentinel" not in str(exc_info.value)


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"reasons": ["ambiguous-help"]}, id="list-reasons"),
        pytest.param({"reasons": ("unsupported-paging", "ambiguous-help")}, id="unsorted-reasons"),
        pytest.param({"reasons": ("ambiguous-help", "ambiguous-help")}, id="duplicate-reasons"),
        pytest.param({"reasons": (["ambiguous-help"],)}, id="unhashable-reason"),
        pytest.param({"rejected_flags": ["--stdin"]}, id="list-rejected-flags"),
        pytest.param({"rejected_flags": ("--stdin", "--cursor")}, id="unsorted-rejected-flags"),
        pytest.param({"rejected_flags": (["--stdin"],)}, id="unhashable-rejected-flag"),
        pytest.param({"unsupported_params": ("speed", "effort")}, id="unsorted-unsupported-params"),
        pytest.param({"unsupported_params": (["effort"],)}, id="unhashable-unsupported-param"),
        pytest.param({"matrix": object()}, id="non-matrix"),
    ],
)
def test_contract_decision_closed_vocabulary(changes: dict[str, Any]) -> None:
    base = evaluate_contract(_capable_help(), _request(), _strong_evidence())
    with pytest.raises(ValueError):
        replace(base, **changes)


def test_contract_decision_closed_vocabulary_unverified_status() -> None:
    matrix = capability_matrix(_capable_help())
    assert matrix is not None
    for reason in ("ambiguous-help", "incomplete-proof", "unverified-release"):
        decision = ContractDecision(reasons=(reason,), rejected_flags=(), unsupported_params=(), matrix=matrix)
        assert decision.status == "unverified"
    for reason in ("unproved-remote-terminal-confirmation", "unproved-safe-reply-interpretation"):
        decision = ContractDecision(reasons=(reason,), rejected_flags=(), unsupported_params=(), matrix=matrix)
        assert decision.status == "incompatible"


@pytest.mark.parametrize(
    ("field", "command", "mutate"),
    [
        pytest.param("send", "send", lambda t: t.split("\nOptions:\n", 1)[0] + "\nOptions:\n", id="empty-options-eof"),
        pytest.param(
            "send",
            "send",
            lambda t: t.split("\nOptions:\n", 1)[0] + "\nOptions:\n\nFooter note.\n",
            id="empty-options-before-blank",
        ),
        pytest.param(
            "cloud",
            "cloud",
            lambda t: t.replace("  -h, --help        display help for command\n", ""),
            id="empty-cloud-options-before-commands",
        ),
        pytest.param(
            "cloud", "cloud", lambda t: t.split("\nCommands:\n", 1)[0] + "\nCommands:\n", id="empty-cloud-commands-eof"
        ),
        pytest.param(
            "cloud",
            "cloud",
            lambda t: t.split("\nCommands:\n", 1)[0] + "\nCommands:\n\nFooter note.\n",
            id="empty-cloud-commands-before-blank",
        ),
    ],
)
def test_parse_help_refuses_empty_sections(field: str, command: str, mutate: Callable[[str], str]) -> None:
    fixtures = grok_cli_2_0_25_help()
    mutated_text = mutate(getattr(fixtures, field))
    assert parse_help(mutated_text, command) is None
    assert capability_matrix(replace(fixtures, **{field: mutated_text})) is None


def test_capability_matrix_empty_sections_non_fixture() -> None:
    non_fixtures: tuple[Any, ...] = (object(), None)
    for bad in non_fixtures:
        assert capability_matrix(bad) is None


def test_verify_evidence_accepts_strong_matching_evidence() -> None:
    capable = _capable_help()
    capable_matrix = capability_matrix(capable)
    assert capable_matrix is not None
    assert verify_capability_evidence(capable, capable_matrix, _strong_evidence()) == ()
    assert verify_capability_evidence(capable, capable_matrix, _strong_evidence(), expected_cli_version="2.0.25") == ()

    cancel_help = replace(capable, cloud=capable.cloud.replace("  stop <id>", "  cancel <id>"))
    cancel_matrix = capability_matrix(cancel_help)
    assert cancel_matrix is not None
    assert verify_capability_evidence(cancel_help, cancel_matrix, _strong_evidence(stop_subcommand="cancel")) == ()

    pinned = grok_cli_2_0_25_help()
    pinned_matrix = capability_matrix(pinned)
    assert pinned_matrix is not None
    pinned_evidence = CapabilityEvidence(
        cli_version="2.0.25",
        safe_reply_interpretation=SafeReplyEvidence("2.0.25", True, "structured-format-schema-probe"),
    )
    assert verify_capability_evidence(pinned, pinned_matrix, pinned_evidence) == ()

    v26 = replace(capable, cli_version="2.0.26")
    assert verify_capability_evidence(
        v26, capable_matrix, _strong_evidence("2.0.26"), expected_cli_version="2.0.26"
    ) == ()


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe", "--stdin", True),
            id="dash-parsed-true-verified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", False, "stdin-isolation-probe", "--stdin", True),
            id="dash-parsed-true-unverified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe", "--stdin", 0),
            id="dash-parsed-non-bool",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe", flag="--message"),
            id="flag-message-verified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", False, "stdin-isolation-probe", flag="--message"),
            id="flag-message-unverified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe", flag="--message -"),
            id="flag-message-dash-verified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", False, "stdin-isolation-probe", flag="--message -"),
            id="flag-message-dash-unverified",
        ),
        pytest.param(PrivateDeliveryEvidence("2.0.25", True, "dash-message-parse"), id="method-dash-message-parse"),
    ],
)
def test_verify_evidence_rejects_dash_message_parse(record: PrivateDeliveryEvidence) -> None:
    capable = _capable_help()
    capable_matrix = capability_matrix(capable)
    assert capable_matrix is not None
    assert verify_capability_evidence(
        capable, capable_matrix, replace(_strong_evidence(), private_delivery=record)
    ) == ("incomplete-proof", "unproved-private-input")

    pinned = grok_cli_2_0_25_help()
    pinned_matrix = capability_matrix(pinned)
    assert pinned_matrix is not None
    pinned_evidence = CapabilityEvidence(
        cli_version="2.0.25",
        private_delivery=record,
        safe_reply_interpretation=SafeReplyEvidence("2.0.25", True, "structured-format-schema-probe"),
    )
    assert verify_capability_evidence(pinned, pinned_matrix, pinned_evidence) == (
        "incomplete-proof",
        "unproved-private-input",
    )


def _weak_record_cases() -> list[Any]:
    specs: tuple[tuple[str, str, Callable[..., Any], str, str, dict[str, Any], Any, bool], ...] = (
        (
            "private_delivery",
            "unproved-private-input",
            lambda v, m, **kw: PrivateDeliveryEvidence("2.0.25", v, m, **kw),
            "stdin-isolation-probe",
            "help-only",
            {"flag": "--model"},
            SafeReplyEvidence("2.0.25", True, "structured-format-schema-probe"),
            False,
        ),
        (
            "remote_terminal_confirmation",
            "unproved-remote-terminal-confirmation",
            lambda v, m, **kw: RemoteTerminalEvidence("2.0.25", v, m, kw.get("stop_subcommand", "stop")),
            "remote-terminal-state-probe",
            "ack-only",
            {"stop_subcommand": "stop"},
            object(),
            True,
        ),
        (
            "safe_reply_interpretation",
            "unproved-safe-reply-interpretation",
            lambda v, m, **kw: SafeReplyEvidence("2.0.25", v, m, **kw),
            "structured-format-schema-probe",
            "prose-scrape",
            {"format_flag": "--model"},
            PagingEvidence("2.0.25", True, "cursor-exhaustion-probe"),
            False,
        ),
        (
            "paging",
            "unsupported-paging",
            lambda v, m, **kw: PagingEvidence("2.0.25", v, m, **kw),
            "cursor-exhaustion-probe",
            "limit-only",
            {"cursor_flag": "--status"},
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe"),
            False,
        ),
    )
    cases: list[Any] = []
    for slot, token, make, strong_method, weak_method, mismatch_kw, wrong_type, cancel_mismatch in specs:
        cases.extend(
            [
                pytest.param(slot, token, None, False, id=f"{slot}-missing"),
                pytest.param(slot, token, make(False, strong_method), False, id=f"{slot}-verified-false"),
                pytest.param(slot, token, make(1, strong_method), False, id=f"{slot}-verified-int"),
                pytest.param(slot, token, make("true", strong_method), False, id=f"{slot}-verified-str"),
                pytest.param(slot, token, make(True, weak_method), False, id=f"{slot}-weak-method"),
                pytest.param(slot, token, make(True, [strong_method]), False, id=f"{slot}-list-method"),
                pytest.param(slot, token, wrong_type, False, id=f"{slot}-wrong-type"),
                pytest.param(
                    slot, token, make(True, strong_method, **mismatch_kw), cancel_mismatch, id=f"{slot}-mismatch"
                ),
            ]
        )
    cases.append(
        pytest.param(
            "remote_terminal_confirmation",
            "unproved-remote-terminal-confirmation",
            RemoteTerminalEvidence("2.0.25", True, "remote-terminal-state-probe", ["stop"]),
            False,
            id="remote-list-subcommand",
        )
    )
    return cases


@pytest.mark.parametrize(("slot", "token", "bad_record", "use_cancel_help"), _weak_record_cases())
def test_verify_evidence_rejects_missing_weak_mismatched(
    slot: str, token: str, bad_record: Any, use_cancel_help: bool
) -> None:
    fixtures = _capable_help()
    if use_cancel_help:
        fixtures = replace(fixtures, cloud=fixtures.cloud.replace("  stop <id>", "  cancel <id>"))
    matrix = capability_matrix(fixtures)
    assert matrix is not None
    stop_cmd = "cancel" if use_cancel_help else "stop"
    evidence = replace(_strong_evidence(stop_subcommand=stop_cmd), **{slot: bad_record})
    assert verify_capability_evidence(fixtures, matrix, evidence) == tuple(sorted({"incomplete-proof", token}))


@pytest.mark.parametrize(
    ("slot", "token", "true_record", "false_record", "non_bool_record"),
    [
        pytest.param(
            "private_delivery",
            "unproved-private-input",
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe"),
            PrivateDeliveryEvidence("2.0.25", False, "stdin-isolation-probe"),
            PrivateDeliveryEvidence("2.0.25", 0, "stdin-isolation-probe"),
            id="private-delivery",
        ),
        pytest.param(
            "remote_terminal_confirmation",
            "unproved-remote-terminal-confirmation",
            RemoteTerminalEvidence("2.0.25", True, "remote-terminal-state-probe", "stop"),
            RemoteTerminalEvidence("2.0.25", False, "remote-terminal-state-probe", "stop"),
            RemoteTerminalEvidence("2.0.25", 0, "remote-terminal-state-probe", "stop"),
            id="remote-terminal",
        ),
        pytest.param(
            "paging",
            "unsupported-paging",
            PagingEvidence("2.0.25", True, "cursor-exhaustion-probe"),
            PagingEvidence("2.0.25", False, "cursor-exhaustion-probe"),
            PagingEvidence("2.0.25", 0, "cursor-exhaustion-probe"),
            id="paging",
        ),
    ],
)
def test_verify_evidence_rejects_contradictory(
    slot: str, token: str, true_record: Any, false_record: Any, non_bool_record: Any
) -> None:
    pinned = grok_cli_2_0_25_help()
    matrix = capability_matrix(pinned)
    assert matrix is not None
    base = CapabilityEvidence(
        cli_version="2.0.25",
        safe_reply_interpretation=SafeReplyEvidence("2.0.25", True, "structured-format-schema-probe"),
    )
    expected = tuple(sorted({"incomplete-proof", token}))
    assert verify_capability_evidence(pinned, matrix, replace(base, **{slot: true_record})) == expected
    assert verify_capability_evidence(pinned, matrix, replace(base, **{slot: non_bool_record})) == expected
    assert verify_capability_evidence(pinned, matrix, replace(base, **{slot: false_record})) == ()

    no_format = _drop("get", "--format")(pinned)
    no_format_matrix = capability_matrix(no_format)
    assert no_format_matrix is not None
    assert verify_capability_evidence(no_format, no_format_matrix, CapabilityEvidence("2.0.25")) == ()
    assert verify_capability_evidence(
        no_format,
        no_format_matrix,
        CapabilityEvidence(
            "2.0.25",
            safe_reply_interpretation=SafeReplyEvidence("2.0.25", True, "structured-format-schema-probe"),
        ),
    ) == ("incomplete-proof", "unproved-safe-reply-interpretation")
    assert (
        verify_capability_evidence(
            no_format,
            no_format_matrix,
            CapabilityEvidence(
                "2.0.25",
                safe_reply_interpretation=SafeReplyEvidence("2.0.25", False, "structured-format-schema-probe"),
            ),
        )
        == ()
    )


@pytest.mark.parametrize(
    ("help_version", "evidence", "expected_cli_version"),
    [
        pytest.param("2.0.26", None, None, id="unpinned-help-no-evidence"),
        pytest.param("latest", None, None, id="invalid-latest"),
        pytest.param("2.0.25 ", None, None, id="invalid-trailing-space"),
        pytest.param("2025", None, None, id="invalid-short-number"),
        pytest.param("2.0.25-auto", None, None, id="invalid-unresolved-segment"),
        pytest.param("2.0.25-AUTO", None, None, id="invalid-unresolved-segment-upper"),
        pytest.param("2.0.25", _strong_evidence("2.0.25"), "2.0.24", id="expected-version-mismatch"),
        pytest.param("2.0.25", _strong_evidence("2.0.25"), "latest", id="expected-version-invalid"),
        pytest.param("2.0.25", replace(_strong_evidence("2.0.25"), cli_version="2.0.24"), None, id="top-drift"),
        pytest.param(
            "2.0.25",
            replace(_strong_evidence("2.0.25"), paging=PagingEvidence("2.0.24", True, "cursor-exhaustion-probe")),
            None,
            id="sub-record-drift",
        ),
    ],
)
def test_verify_evidence_rejects_version_drift(
    help_version: str, evidence: CapabilityEvidence | None, expected_cli_version: str | None
) -> None:
    fixtures = replace(_capable_help(), cli_version=help_version)
    matrix = capability_matrix(fixtures)
    assert matrix is not None
    reasons = verify_capability_evidence(fixtures, matrix, evidence, expected_cli_version=expected_cli_version)
    assert "unverified-release" in reasons
    decision = ContractDecision(reasons=reasons, rejected_flags=(), unsupported_params=(), matrix=matrix)
    assert decision.status == "unverified"


def test_verify_evidence_non_fixture_and_non_evidence() -> None:
    fixtures = _capable_help()
    matrix = capability_matrix(fixtures)
    assert matrix is not None
    bad_help: Any = object()
    bad_evidence: Any = "not-evidence"
    assert verify_capability_evidence(bad_help, matrix, None) == ("ambiguous-help",)
    assert verify_capability_evidence(fixtures, None, None) == ("ambiguous-help",)
    assert verify_capability_evidence(replace(fixtures, cli_version="latest"), None, None) == (
        "ambiguous-help",
        "unverified-release",
    )
    assert verify_capability_evidence(fixtures, matrix, bad_evidence) == (
        "incomplete-proof",
        "unproved-private-input",
        "unproved-remote-terminal-confirmation",
        "unproved-safe-reply-interpretation",
        "unsupported-paging",
    )


def test_verify_evidence_closed_tokens_only() -> None:
    fixtures = replace(_capable_help(), cli_version="RAW_SENTINEL")
    matrix = capability_matrix(fixtures)
    assert matrix is not None
    poisoned = CapabilityEvidence(
        cli_version="RAW_SENTINEL",
        private_delivery=PrivateDeliveryEvidence("RAW_SENTINEL", True, "RAW_SENTINEL", flag="RAW_SENTINEL"),
        remote_terminal_confirmation=RemoteTerminalEvidence("RAW_SENTINEL", True, "RAW_SENTINEL", "RAW_SENTINEL"),
        safe_reply_interpretation=SafeReplyEvidence("RAW_SENTINEL", True, "RAW_SENTINEL", format_flag="RAW_SENTINEL"),
        paging=PagingEvidence("RAW_SENTINEL", True, "RAW_SENTINEL", cursor_flag="RAW_SENTINEL"),
    )
    for result in (
        verify_capability_evidence(fixtures, matrix, poisoned, expected_cli_version="RAW_SENTINEL"),
        verify_capability_evidence(fixtures, None, poisoned, expected_cli_version="RAW_SENTINEL"),
        verify_capability_evidence(grok_cli_2_0_25_help(), capability_matrix(grok_cli_2_0_25_help()), poisoned),
    ):
        assert type(result) is tuple
        assert tuple(sorted(set(result))) == result
        assert set(result) <= KNOWN_REASONS
        assert "RAW_SENTINEL" not in repr(result)


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe", "--stdin", True),
            id="dash-parsed-true-verified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", False, "stdin-isolation-probe", "--stdin", True),
            id="dash-parsed-true-unverified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe", "--stdin", 0),
            id="dash-parsed-non-bool",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe", flag="--message"),
            id="flag-message-verified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", False, "stdin-isolation-probe", flag="--message"),
            id="flag-message-unverified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe", flag="--message -"),
            id="flag-message-dash-verified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", False, "stdin-isolation-probe", flag="--message -"),
            id="flag-message-dash-unverified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", True, "dash-message-parse"),
            id="method-dash-message-parse-verified",
        ),
        pytest.param(
            PrivateDeliveryEvidence("2.0.25", False, "dash-message-parse"),
            id="method-dash-message-parse-unverified",
        ),
    ],
)
def test_negative_matrix_dash_message_never_proves_private_stdin(record: PrivateDeliveryEvidence) -> None:
    capable_decision = evaluate_contract(
        _capable_help(), _request(), replace(_strong_evidence(), private_delivery=record)
    )
    assert capable_decision.status == "unverified"
    assert capable_decision.reasons == ("incomplete-proof", "unproved-private-input")
    assert capable_decision.launch_authorized is False

    pinned = grok_cli_2_0_25_help()
    dash_prose_pinned = replace(
        pinned, send=pinned.send.replace("task message text", "task message text or - to read stdin")
    )
    for fixtures in (pinned, dash_prose_pinned):
        decision = evaluate_contract(fixtures, _request(), replace(_safe_reply_evidence(), private_delivery=record))
        assert decision.status == "unverified"
        assert {"incomplete-proof", "unproved-private-input"} <= set(decision.reasons)
        assert decision.launch_authorized is False


def test_negative_matrix_evidence_gaps_and_mismatches_stay_unverified() -> None:
    help_only = evaluate_contract(_capable_help(), _request())
    assert help_only.status == "unverified"
    assert help_only.reasons == (
        "incomplete-proof",
        "unproved-private-input",
        "unproved-remote-terminal-confirmation",
        "unproved-safe-reply-interpretation",
        "unsupported-paging",
    )
    assert help_only.launch_authorized is False

    bad_evidences: tuple[Any, ...] = ("not-evidence", {}, object(), True)
    for bad_evidence in bad_evidences:
        for fixtures in (_capable_help(), grok_cli_2_0_25_help()):
            decision = evaluate_contract(fixtures, _request(), bad_evidence)
            assert decision.status == "unverified"
            assert "incomplete-proof" in decision.reasons
            assert decision.launch_authorized is False

    for param in _weak_record_cases():
        slot, token, bad_record, use_cancel_help = param.values
        fixtures = _capable_help()
        if use_cancel_help:
            fixtures = replace(fixtures, cloud=fixtures.cloud.replace("  stop <id>", "  cancel <id>"))
        stop_cmd = "cancel" if use_cancel_help else "stop"
        decision = evaluate_contract(
            fixtures, _request(), replace(_strong_evidence(stop_subcommand=stop_cmd), **{slot: bad_record})
        )
        assert decision.status == "unverified"
        assert decision.reasons == tuple(sorted({"incomplete-proof", token}))
        assert decision.launch_authorized is False

    extra_weak: tuple[tuple[str, str, Any], ...] = (
        (
            "remote_terminal_confirmation",
            "unproved-remote-terminal-confirmation",
            RemoteTerminalEvidence("2.0.25", True, "local-exit-only", "stop"),
        ),
        (
            "remote_terminal_confirmation",
            "unproved-remote-terminal-confirmation",
            RemoteTerminalEvidence("2.0.25", True, "attended-ui-only", "stop"),
        ),
        (
            "remote_terminal_confirmation",
            "unproved-remote-terminal-confirmation",
            RemoteTerminalEvidence("2.0.25", True, "remote-terminal-state-probe", "cancel"),
        ),
        (
            "safe_reply_interpretation",
            "unproved-safe-reply-interpretation",
            SafeReplyEvidence("2.0.25", True, "stdout-regex"),
        ),
        (
            "paging",
            "unsupported-paging",
            PagingEvidence("2.0.25", True, "status-filter-only"),
        ),
    )
    for slot, token, bad_record in extra_weak:
        decision = evaluate_contract(_capable_help(), _request(), replace(_strong_evidence(), **{slot: bad_record}))
        assert decision.status == "unverified"
        assert decision.reasons == tuple(sorted({"incomplete-proof", token}))
        assert decision.launch_authorized is False

    pinned = grok_cli_2_0_25_help()
    contradictory_cases: tuple[tuple[str, str, Any], ...] = (
        (
            "private_delivery",
            "unproved-private-input",
            PrivateDeliveryEvidence("2.0.25", True, "stdin-isolation-probe"),
        ),
        (
            "remote_terminal_confirmation",
            "unproved-remote-terminal-confirmation",
            RemoteTerminalEvidence("2.0.25", True, "remote-terminal-state-probe", "stop"),
        ),
        ("paging", "unsupported-paging", PagingEvidence("2.0.25", True, "cursor-exhaustion-probe")),
    )
    for slot, token, positive_record in contradictory_cases:
        decision = evaluate_contract(pinned, _request(), replace(_safe_reply_evidence(), **{slot: positive_record}))
        assert decision.status == "unverified"
        assert {"incomplete-proof", token} <= set(decision.reasons)
        assert decision.launch_authorized is False

    no_format = _drop("get", "--format")(pinned)
    contradictory_safe_reply = evaluate_contract(no_format, _request(), _safe_reply_evidence())
    assert contradictory_safe_reply.status == "unverified"
    assert {"incomplete-proof", "unproved-safe-reply-interpretation", "missing-required-flags"} <= set(
        contradictory_safe_reply.reasons
    )
    assert contradictory_safe_reply.launch_authorized is False


def test_negative_matrix_new_release_and_ambiguous_help_stay_unverified() -> None:
    capable = _capable_help()
    v26 = replace(capable, cli_version="2.0.26")

    for fixtures, evidence, expected_ver in (
        (v26, None, None),
        (v26, _strong_evidence("2.0.25"), None),
        (v26, _strong_evidence("2.0.26"), "2.0.25"),
        (capable, _strong_evidence("2.0.25"), "2.0.26"),
        (replace(capable, cli_version="latest"), None, None),
        (replace(capable, cli_version="2.0.25-auto"), None, None),
        (replace(capable, cli_version="2.0.25 "), None, None),
        (replace(capable, cli_version="2.0.25-UNKNOWN"), _strong_evidence("2.0.25-UNKNOWN"), "2.0.25-UNKNOWN"),
        (capable, replace(_strong_evidence("2.0.25"), cli_version="2.0.24"), None),
        (
            capable,
            replace(
                _strong_evidence("2.0.25"),
                private_delivery=PrivateDeliveryEvidence("2.0.24", True, "stdin-isolation-probe"),
            ),
            None,
        ),
        (
            capable,
            replace(
                _strong_evidence("2.0.25"),
                remote_terminal_confirmation=RemoteTerminalEvidence(
                    "2.0.24", True, "remote-terminal-state-probe", "stop"
                ),
            ),
            None,
        ),
        (
            capable,
            replace(
                _strong_evidence("2.0.25"),
                safe_reply_interpretation=SafeReplyEvidence("2.0.24", True, "structured-format-schema-probe"),
            ),
            None,
        ),
        (
            capable,
            replace(
                _strong_evidence("2.0.25"),
                paging=PagingEvidence("2.0.24", True, "cursor-exhaustion-probe"),
            ),
            None,
        ),
    ):
        decision = evaluate_contract(fixtures, _request(), evidence, expected_cli_version=expected_ver)
        assert decision.status == "unverified"
        assert "unverified-release" in decision.reasons
        assert decision.launch_authorized is False

    malformed = replace(capable, send="broken help\n")
    assert (
        evaluate_contract(malformed, _request()).status,
        evaluate_contract(malformed, _request()).reasons,
        evaluate_contract(malformed, _request()).matrix,
    ) == ("unverified", ("ambiguous-help",), None)

    malformed_cases: tuple[tuple[Any, Any, str | None, tuple[str, ...]], ...] = (
        (replace(malformed, cli_version="2.0.26"), None, None, ("ambiguous-help", "unverified-release")),
        (replace(malformed, cli_version="latest"), None, None, ("ambiguous-help", "unverified-release")),
        (malformed, None, "2.0.26", ("ambiguous-help", "unverified-release")),
        (malformed, _strong_evidence("2.0.26"), None, ("ambiguous-help", "unverified-release")),
        (malformed, "not-evidence", None, ("ambiguous-help", "incomplete-proof")),
        (
            replace(capable, send=capable.send.split("\nOptions:\n", 1)[0] + "\nOptions:\n"),
            _strong_evidence(),
            None,
            ("ambiguous-help",),
        ),
        (
            replace(capable, cloud=capable.cloud.split("\nCommands:\n", 1)[0] + "\nCommands:\n"),
            _strong_evidence(),
            None,
            ("ambiguous-help",),
        ),
        (None, _strong_evidence(), "2.0.25", ("ambiguous-help",)),
        (object(), _strong_evidence(), "2.0.25", ("ambiguous-help",)),
    )
    for bad_help, evidence, expected_ver, expected_reasons in malformed_cases:
        decision = evaluate_contract(bad_help, _request(), evidence, expected_cli_version=expected_ver)
        assert (decision.status, decision.reasons, decision.matrix) == ("unverified", expected_reasons, None)
        assert decision.launch_authorized is False

    verified_v26 = evaluate_contract(v26, _request(), _strong_evidence("2.0.26"), expected_cli_version="2.0.26")
    assert verified_v26.status == "compatible"
    assert verified_v26.reasons == ()
    assert verified_v26.launch_authorized is False


def test_negative_matrix_empty_evidence_for_new_release_stays_unverified() -> None:
    pinned = grok_cli_2_0_25_help()
    no_format = _drop("get", "--format")(pinned)
    new_no_caps = replace(no_format, cli_version="2.0.26")
    new_with_format = replace(pinned, cli_version="2.0.26")
    new_malformed = replace(no_format, cli_version="2.0.26", send="broken help\n")

    for fixtures, proof, expected_ver in (
        (new_no_caps, None, None),
        (new_no_caps, CapabilityEvidence("2.0.26"), None),
        (new_no_caps, CapabilityEvidence("2.0.26"), "2.0.26"),
        (new_with_format, CapabilityEvidence("2.0.26"), None),
        (new_malformed, CapabilityEvidence("2.0.26"), None),
        (
            new_no_caps,
            CapabilityEvidence("2.0.26", paging=PagingEvidence("2.0.26", False, "weak-method")),
            None,
        ),
        (
            new_no_caps,
            CapabilityEvidence(
                "2.0.26",
                remote_terminal_confirmation=RemoteTerminalEvidence(
                    "2.0.26", False, "remote-terminal-state-probe", "list"
                ),
            ),
            None,
        ),
        (
            new_no_caps,
            CapabilityEvidence(
                "2.0.26",
                private_delivery=SafeReplyEvidence(  # type: ignore[arg-type]
                    "2.0.26", False, "structured-format-schema-probe"
                ),
            ),
            None,
        ),
    ):
        decision = evaluate_contract(fixtures, _request(), proof, expected_cli_version=expected_ver)
        assert decision.status == "unverified"
        assert "unverified-release" in decision.reasons
        assert decision.launch_authorized is False

    for valid_new_proof in (
        CapabilityEvidence(
            "2.0.26",
            safe_reply_interpretation=SafeReplyEvidence("2.0.26", False, "structured-format-schema-probe"),
        ),
        CapabilityEvidence(
            "2.0.26",
            remote_terminal_confirmation=RemoteTerminalEvidence("2.0.26", False, "remote-terminal-state-probe", "stop"),
        ),
    ):
        verified_missing = evaluate_contract(new_no_caps, _request(), valid_new_proof)
        assert verified_missing.status == "incompatible"
        assert "unverified-release" not in verified_missing.reasons
        assert "incomplete-proof" not in verified_missing.reasons
        assert verified_missing.launch_authorized is False

    verified_format_only = evaluate_contract(
        new_with_format,
        _request(),
        CapabilityEvidence(
            "2.0.26",
            safe_reply_interpretation=SafeReplyEvidence("2.0.26", True, "structured-format-schema-probe"),
        ),
    )
    assert verified_format_only.status == "incompatible"
    assert "unverified-release" not in verified_format_only.reasons
    assert "incomplete-proof" not in verified_format_only.reasons

    pinned_empty = evaluate_contract(no_format, _request(), CapabilityEvidence("2.0.25"))
    assert pinned_empty.status == "incompatible"
    assert "unverified-release" not in pinned_empty.reasons


def test_negative_matrix_negative_evidence_validates_target() -> None:
    pinned = grok_cli_2_0_25_help()
    no_format = _drop("get", "--format")(pinned)
    v = pinned.cli_version
    valid_reply = SafeReplyEvidence(v, True, "structured-format-schema-probe")

    bad_negative_cases: tuple[tuple[HelpFixtures, CapabilityEvidence, str], ...] = (
        (
            pinned,
            CapabilityEvidence(
                v,
                remote_terminal_confirmation=RemoteTerminalEvidence(v, False, "remote-terminal-state-probe", "list"),
                safe_reply_interpretation=valid_reply,
            ),
            "unproved-remote-terminal-confirmation",
        ),
        (
            pinned,
            CapabilityEvidence(
                v,
                remote_terminal_confirmation=RemoteTerminalEvidence(
                    v, False, "remote-terminal-state-probe", ["stop"]  # type: ignore[arg-type]
                ),
                safe_reply_interpretation=valid_reply,
            ),
            "unproved-remote-terminal-confirmation",
        ),
        (
            no_format,
            CapabilityEvidence(
                v,
                safe_reply_interpretation=SafeReplyEvidence(
                    v, False, "structured-format-schema-probe", format_flag="--model"
                ),
            ),
            "unproved-safe-reply-interpretation",
        ),
        (
            no_format,
            CapabilityEvidence(
                v,
                safe_reply_interpretation=SafeReplyEvidence(
                    v, False, "structured-format-schema-probe", format_flag=["--format"]  # type: ignore[arg-type]
                ),
            ),
            "unproved-safe-reply-interpretation",
        ),
        (
            pinned,
            CapabilityEvidence(
                v,
                safe_reply_interpretation=valid_reply,
                paging=PagingEvidence(v, False, "cursor-exhaustion-probe", cursor_flag="--limit"),
            ),
            "unsupported-paging",
        ),
        (
            pinned,
            CapabilityEvidence(
                v,
                safe_reply_interpretation=valid_reply,
                paging=PagingEvidence(
                    v, False, "cursor-exhaustion-probe", cursor_flag=["--cursor"]  # type: ignore[arg-type]
                ),
            ),
            "unsupported-paging",
        ),
        (
            pinned,
            CapabilityEvidence(
                v,
                private_delivery=PrivateDeliveryEvidence(v, False, "stdin-isolation-probe", flag="--model"),
                safe_reply_interpretation=valid_reply,
            ),
            "unproved-private-input",
        ),
        (
            pinned,
            CapabilityEvidence(
                v,
                private_delivery=PrivateDeliveryEvidence(
                    v, False, "stdin-isolation-probe", flag="--stdin", dash_message_parsed=True
                ),
                safe_reply_interpretation=valid_reply,
            ),
            "unproved-private-input",
        ),
    )
    for fixtures, proof, token in bad_negative_cases:
        matrix = capability_matrix(fixtures)
        assert matrix is not None
        assert verify_capability_evidence(fixtures, matrix, proof) == tuple(sorted({"incomplete-proof", token}))
        decision = evaluate_contract(fixtures, _request(), proof)
        assert decision.status == "unverified"
        assert {"incomplete-proof", token} <= set(decision.reasons)
        assert decision.launch_authorized is False

    valid_negative_cases: tuple[tuple[HelpFixtures, CapabilityEvidence], ...] = (
        (
            pinned,
            CapabilityEvidence(
                v,
                remote_terminal_confirmation=RemoteTerminalEvidence(v, False, "remote-terminal-state-probe", "stop"),
                safe_reply_interpretation=valid_reply,
            ),
        ),
        (
            pinned,
            CapabilityEvidence(
                v,
                remote_terminal_confirmation=RemoteTerminalEvidence(v, False, "remote-terminal-state-probe", "cancel"),
                safe_reply_interpretation=valid_reply,
            ),
        ),
        (
            no_format,
            CapabilityEvidence(
                v,
                safe_reply_interpretation=SafeReplyEvidence(
                    v, False, "structured-format-schema-probe", format_flag="--format"
                ),
            ),
        ),
        (
            pinned,
            CapabilityEvidence(
                v,
                safe_reply_interpretation=valid_reply,
                paging=PagingEvidence(v, False, "cursor-exhaustion-probe", cursor_flag="--cursor"),
            ),
        ),
        (
            pinned,
            CapabilityEvidence(
                v,
                private_delivery=PrivateDeliveryEvidence(
                    v, False, "stdin-isolation-probe", flag="--stdin", dash_message_parsed=False
                ),
                safe_reply_interpretation=valid_reply,
            ),
        ),
    )
    for fixtures, proof in valid_negative_cases:
        matrix = capability_matrix(fixtures)
        assert matrix is not None
        assert verify_capability_evidence(fixtures, matrix, proof) == ()
        decision = evaluate_contract(fixtures, _request(), proof)
        assert decision.status == "incompatible"
        assert "incomplete-proof" not in decision.reasons
        assert decision.launch_authorized is False


def test_negative_matrix_zero_raw_provider_material(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    sentinels = (
        "SENTINEL_HELP_DESC_7393",
        "sentinel-flag-7393",
        "sentinel_cmd_7393",
        "SENTINEL_HELP_VER_7393",
        "grok-sentinel-model-7393",
        "grok-sentinel-approved-7393",
        "SENTINEL_PARAM_VAL_7393",
        "sentinel-req-flag-7393",
        "SENTINEL_EVID_TOP_7393",
        "SENTINEL_EVID_PRIV_7393",
        "SENTINEL_EVID_TERM_7393",
        "SENTINEL_EVID_SAFE_7393",
        "SENTINEL_EVID_PAGE_7393",
        "SENTINEL_RAW_EVID_OBJ_7393",
        "SENTINEL_EXPECTED_VER_7393",
        "SENTINEL_BAD_HELP_7393",
    )
    base = _capable_help()
    poisoned_help = replace(
        base,
        cli_version="SENTINEL_HELP_VER_7393",
        cloud=base.cloud.replace(
            "  help [command]",
            "  sentinel_cmd_7393  SENTINEL_HELP_DESC_7393\n  help [command]",
        ),
        send=base.send.replace(
            "  -h, --help",
            "  --sentinel-flag-7393 <val>  SENTINEL_HELP_DESC_7393\n  -h, --help",
        ),
    )
    poisoned_2025 = replace(poisoned_help, cli_version=PINNED_CLI_VERSION)
    malformed_poisoned = replace(poisoned_help, send="SENTINEL_HELP_DESC_7393\n")
    poisoned_request = CommandRequest(
        pin=PinRequest("grok-sentinel-model-7393", effort="SENTINEL_PARAM_VAL_7393", speed="SENTINEL_PARAM_VAL_7393"),
        approved_models=frozenset({"grok-sentinel-approved-7393"}),
        requested_send_flags=frozenset({"--sentinel-req-flag-7393"}),
        requested_list_flags=frozenset({"--sentinel-req-flag-7393"}),
    )
    poisoned_evidence = CapabilityEvidence(
        cli_version="SENTINEL_EVID_TOP_7393",
        private_delivery=PrivateDeliveryEvidence(
            "SENTINEL_EVID_PRIV_7393", True, "SENTINEL_EVID_PRIV_7393", flag="--sentinel-flag-7393"
        ),
        remote_terminal_confirmation=RemoteTerminalEvidence(
            "SENTINEL_EVID_TERM_7393", True, "SENTINEL_EVID_TERM_7393", "sentinel_cmd_7393"
        ),
        safe_reply_interpretation=SafeReplyEvidence(
            "SENTINEL_EVID_SAFE_7393", True, "SENTINEL_EVID_SAFE_7393", format_flag="--sentinel-flag-7393"
        ),
        paging=PagingEvidence(
            "SENTINEL_EVID_PAGE_7393", True, "SENTINEL_EVID_PAGE_7393", cursor_flag="--sentinel-flag-7393"
        ),
    )

    raw_evidence: Any = "SENTINEL_RAW_EVID_OBJ_7393"
    raw_bad_help: Any = "SENTINEL_BAD_HELP_7393"
    with caplog.at_level(logging.DEBUG):
        decisions = [
            evaluate_contract(
                poisoned_help,
                poisoned_request,
                poisoned_evidence,
                expected_cli_version="SENTINEL_EXPECTED_VER_7393",
            ),
            evaluate_contract(poisoned_2025, poisoned_request, raw_evidence),
            evaluate_contract(
                malformed_poisoned,
                poisoned_request,
                poisoned_evidence,
                expected_cli_version="SENTINEL_EXPECTED_VER_7393",
            ),
            evaluate_contract(
                raw_bad_help,
                poisoned_request,
                raw_evidence,
                expected_cli_version="SENTINEL_EXPECTED_VER_7393",
            ),
        ]

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert caplog.records == []

    for decision in decisions:
        assert decision.status == "unverified"
        assert decision.launch_authorized is False
        assert set(decision.reasons) <= KNOWN_REASONS
        serialized = (
            repr(decision),
            str(decision),
            repr(asdict(decision)),
            json.dumps(asdict(decision), default=lambda v: sorted(v) if isinstance(v, frozenset) else str(v)),
        )
        for text in serialized:
            lowered = text.lower()
            assert "sentinel" not in lowered, text
            for sentinel in sentinels:
                assert sentinel not in text, text


@pytest.mark.parametrize("stop_subcommand", ["stop", "cancel"])
def test_synthetic_compatible_inputs_evaluate_compatible(stop_subcommand: str) -> None:
    inputs = synthetic_compatible_contract_inputs(stop_subcommand=stop_subcommand)
    assert inputs.help.cli_version == inputs.expected_cli_version == SYNTHETIC_COMPATIBLE_CLI_VERSION
    assert inputs.expected_cli_version != PINNED_CLI_VERSION
    assert inputs.request.pin == PinRequest("grok-4.7")
    decision = evaluate_contract(**vars(inputs))
    assert decision.status == "compatible"
    assert decision.reasons == ()
    assert decision.matrix is not None and decision.matrix.complete_paging is True
    assert decision.matrix.subcommands & {"stop", "cancel"} == {stop_subcommand}
    assert decision.launch_authorized is False


def test_synthetic_compatible_inputs_reject_unknown_stop_subcommand() -> None:
    with pytest.raises(ValueError):
        synthetic_compatible_contract_inputs(stop_subcommand="halt")


def test_synthetic_compatible_inputs_pin_variants() -> None:
    pin = PinRequest("grok-x", effort="high", speed="fast")
    inputs = synthetic_compatible_contract_inputs(approved_model="grok-x", pin=pin)
    assert inputs.request.pin == pin
    assert evaluate_contract(**vars(inputs)).status == "compatible"
    unapproved = synthetic_compatible_contract_inputs(pin=pin)
    refused = evaluate_contract(**vars(unapproved))
    assert (refused.status, refused.reasons) == ("incompatible", ("unsupported-pin-or-param",))


_COMPLETE_LISTING = ListingObservation(truncated=False, paged=True, exhausted=True)


def test_listing_proves_absence_complete_cursor_exhausted() -> None:
    decision = evaluate_contract(**vars(synthetic_compatible_contract_inputs()))
    result = listing_proves_absence(decision, _COMPLETE_LISTING)
    assert result.proves_absence is True
    assert result.reasons == ()
    assert result.launch_authorized is False


@pytest.mark.parametrize(
    ("proves_absence", "reasons", "launch_authorized"),
    [
        (True, (), True),
        (True, (), 0),
        (1, (), False),
        (True, ("invalid-listing",), False),
        (False, (), False),
        (False, ("unknown",), False),
        (False, ("limited-listing", "filtered-listing"), False),
        (False, ("invalid-listing", "invalid-listing"), False),
        (False, ["invalid-listing"], False),
        (False, ([],), False),
    ],
)
def test_absence_decision_closed_vocabulary(proves_absence: Any, reasons: Any, launch_authorized: Any) -> None:
    with pytest.raises(ValueError):
        AbsenceDecision(proves_absence, reasons, launch_authorized)


@pytest.mark.parametrize(
    ("listing", "reasons"),
    [
        (replace(_COMPLETE_LISTING, limit=0), ("limited-listing",)),
        (replace(_COMPLETE_LISTING, limit=50), ("limited-listing",)),
        (replace(_COMPLETE_LISTING, status_filter="running"), ("filtered-listing",)),
        (replace(_COMPLETE_LISTING, status_filter=""), ("filtered-listing",)),
        (replace(_COMPLETE_LISTING, truncated=True), ("truncated-listing",)),
        (replace(_COMPLETE_LISTING, truncated=0), ("truncated-listing",)),
        (replace(_COMPLETE_LISTING, paged=False), ("unpaged-listing",)),
        (replace(_COMPLETE_LISTING, paged=1), ("unpaged-listing",)),
        (replace(_COMPLETE_LISTING, exhausted=False), ("non-exhausted-listing",)),
        (replace(_COMPLETE_LISTING, exhausted=1), ("non-exhausted-listing",)),
        (replace(_COMPLETE_LISTING, exhausted="true"), ("non-exhausted-listing",)),
        (replace(_COMPLETE_LISTING, exhausted=None), ("non-exhausted-listing",)),
        (ListingObservation(), ("non-exhausted-listing", "truncated-listing", "unpaged-listing")),
        (asdict(_COMPLETE_LISTING), ("invalid-listing",)),
        ("raw", ("invalid-listing",)),
    ],
)
def test_listing_proves_absence_refuses_listing(listing: object, reasons: tuple[str, ...]) -> None:
    decision = evaluate_contract(**vars(synthetic_compatible_contract_inputs()))
    result = listing_proves_absence(decision, listing)
    assert result.proves_absence is False
    assert result.reasons == reasons
    assert result.launch_authorized is False


def test_listing_proves_absence_requires_compatible_contract_and_cursor() -> None:
    inputs = synthetic_compatible_contract_inputs()
    compatible = evaluate_contract(**vars(inputs))
    pinned = grok_cli_2_0_25_help()
    unsupported = ("contract-not-compatible", "unsupported-paging")
    no_cursor = replace(compatible, matrix=capability_matrix(pinned))
    assert no_cursor.status == "compatible"
    for decision, reasons in (
        (None, ("invalid-decision",)),
        (object(), ("invalid-decision",)),
        (evaluate_contract(pinned, _request()), unsupported),
        (evaluate_contract(pinned, _request(), _safe_reply_evidence()), unsupported),
        (replace(compatible, matrix=None), unsupported),
        (evaluate_contract(inputs.help, inputs.request), ("contract-not-compatible",)),
        (evaluate_contract(inputs.help, _request(PinRequest("grok-y")), inputs.evidence), ("contract-not-compatible",)),
        (no_cursor, ("unsupported-paging",)),
    ):
        result = listing_proves_absence(decision, _COMPLETE_LISTING)
        assert result.proves_absence is False
        assert result.reasons == reasons
        assert result.launch_authorized is False


def test_absence_decision_zero_raw_material(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    compatible = evaluate_contract(**vars(synthetic_compatible_contract_inputs()))
    listing = ListingObservation(
        limit="SENTINEL_LIMIT_7399",
        status_filter="SENTINEL_FILTER_7399",
        truncated="SENTINEL_TRUNCATED_7399",
        paged="SENTINEL_PAGED_7399",
        exhausted="SENTINEL_EXHAUSTED_7399",
    )
    with caplog.at_level(logging.DEBUG):
        results = (
            listing_proves_absence(compatible, listing),
            listing_proves_absence({"status": "SENTINEL_DECISION_7399"}, "SENTINEL_LISTING_7399"),
        )
        with pytest.raises(ValueError) as bad_command:
            synthetic_compatible_contract_inputs(stop_subcommand="SENTINEL_COMMAND_7399")
        with pytest.raises(ValueError) as bad_reason:
            AbsenceDecision(False, ("SENTINEL_REASON_7399",))

    assert capsys.readouterr() == ("", "")
    assert caplog.records == []
    assert "sentinel" not in str(bad_command.value).lower()
    assert "sentinel" not in str(bad_reason.value).lower()
    assert results[0].reasons == (
        "filtered-listing",
        "limited-listing",
        "non-exhausted-listing",
        "truncated-listing",
        "unpaged-listing",
    )
    assert results[1].reasons == ("invalid-decision", "invalid-listing")
    for result in results:
        assert result.proves_absence is result.launch_authorized is False
        assert set(result.reasons) <= ABSENCE_REASONS
        for text in (repr(result), str(result), repr(asdict(result)), json.dumps(asdict(result))):
            assert "sentinel" not in text.lower()


class _StrSub(str):
    pass


_UNSET = object()


def _launch_plan(
    model: Any = "grok-4.7",
    model_params: Any = (),
    *,
    lane: Any = _UNSET,
    account: str = "personal-acct",
    cwd: str = "/offline/worktree",
    env: tuple[tuple[str, str], ...] = (("HOME", "/offline/home"),),
) -> LaunchPlan:
    built_lane = (
        Lane(
            lane_id="lane-7405",
            brief="offline test brief",
            repo="maxharris1/factory",
            base_ref="main",
            environment_name="qa-env",
            model=model,
            commits=("deadbeef",),
            model_params=model_params,
        )
        if lane is _UNSET
        else lane
    )
    return LaunchPlan(
        lane=built_lane,
        account=account,
        observed_at=1_700_000_000,
        environment_fingerprint="env-fp",
        cwd=cwd,
        branch="factory/issue-7405",
        head="deadbeef",
        trusted_base="cafebabe",
        env=env,
    )


def test_contract_plan_gate() -> None:
    bare_inputs = synthetic_compatible_contract_inputs()
    bare_decision = evaluate_contract(**vars(bare_inputs))
    assert bare_decision.status == "compatible"
    assert contract_plan_gate(bare_decision, verified_pin=bare_inputs.request.pin)(_launch_plan()) is None

    tuned_pin = PinRequest("grok-4.7", effort="high", speed="fast")
    tuned_inputs = synthetic_compatible_contract_inputs(pin=tuned_pin)
    tuned_decision = evaluate_contract(**vars(tuned_inputs))
    assert tuned_decision.status == "compatible"
    tuned_plan = _launch_plan("grok-4.7", (("effort", "high"), ("speed", "fast")))
    assert contract_plan_gate(tuned_decision, verified_pin=tuned_pin)(tuned_plan) is None

    pinned = grok_cli_2_0_25_help()
    for bad_decision in (
        None,
        object(),
        {"status": "compatible"},
        evaluate_contract(pinned, _request(), _safe_reply_evidence()),
        evaluate_contract(pinned, _request()),
        replace(bare_decision, matrix=None),
    ):
        gate = contract_plan_gate(bad_decision, verified_pin=bare_inputs.request.pin)
        assert gate(_launch_plan()) == Refusal("contract-not-compatible", "contract")

    bare_gate = contract_plan_gate(bare_decision, verified_pin=bare_inputs.request.pin)
    bad_plans: tuple[Any, ...] = (
        None,
        object(),
        Refusal("not-personal", "personal"),
        _launch_plan(lane=None),
        _launch_plan(lane=object()),
    )
    for bad_plan in bad_plans:
        assert bare_gate(bad_plan) == Refusal("invalid-launch-plan", "plan")

    for bad_pin in (None, "grok-4.7", PinRequest(None), PinRequest("grok-auto"), PinRequest("gpt-5")):
        assert contract_plan_gate(bare_decision, verified_pin=bad_pin)(_launch_plan()) == Refusal(
            "contract-pin-mismatch", "model"
        )

    non_str_effort: Any = 1
    for bad_param_pin in (
        PinRequest("grok-4.7", effort="high;x"),
        PinRequest("grok-4.7", effort=non_str_effort),
        PinRequest("grok-4.7", speed=_StrSub("fast")),
    ):
        assert contract_plan_gate(bare_decision, verified_pin=bad_param_pin)(_launch_plan()) == Refusal(
            "contract-pin-mismatch", "model_params"
        )

    no_effort_decision = evaluate_contract(_capable_help(), _request(), _strong_evidence())
    assert no_effort_decision.status == "compatible"
    assert contract_plan_gate(
        no_effort_decision, verified_pin=PinRequest("grok-x", effort="high")
    )(_launch_plan("grok-x", (("effort", "high"),))) == Refusal("contract-pin-mismatch", "model_params")

    for bad_model_plan in (
        _launch_plan(model=None),
        _launch_plan(model="grok-other"),
        _launch_plan(model=_StrSub("grok-4.7")),
    ):
        assert bare_gate(bad_model_plan) == Refusal("contract-pin-mismatch", "model")

    tuned_gate = contract_plan_gate(tuned_decision, verified_pin=tuned_pin)
    for bad_params_plan in (
        _launch_plan("grok-4.7", [("effort", "high"), ("speed", "fast")]),
        _launch_plan("grok-4.7", (["effort", "high"], ["speed", "fast"])),
        _launch_plan("grok-4.7", (("speed", "fast"), ("effort", "high"))),
        _launch_plan("grok-4.7", (("effort", "low"), ("speed", "fast"))),
        _launch_plan("grok-4.7", ((_StrSub("effort"), "high"), ("speed", "fast"))),
        _launch_plan("grok-4.7", (("effort", _StrSub("high")), ("speed", "fast"))),
        _launch_plan("grok-4.7", ()),
    ):
        assert tuned_gate(bad_params_plan) == Refusal("contract-pin-mismatch", "model_params")
    assert bare_gate(tuned_plan) == Refusal("contract-pin-mismatch", "model_params")


@pytest.mark.parametrize(
    ("pin", "model_params"),
    [
        pytest.param(PinRequest("grok-4.7"), (), id="bare-pin"),
        pytest.param(
            PinRequest("grok-4.7", effort="high", speed="fast"),
            (("effort", "high"), ("speed", "fast")),
            id="effort-and-speed-pin",
        ),
    ],
)
def test_consume_contract_decision_ready(pin: PinRequest, model_params: tuple[tuple[str, str], ...]) -> None:
    inputs = synthetic_compatible_contract_inputs(pin=pin)
    decision = evaluate_contract(**vars(inputs))
    absence = listing_proves_absence(decision, _COMPLETE_LISTING)
    assert absence.proves_absence is True
    result = consume_contract_decision(
        decision,
        plan_result=_launch_plan("grok-4.7", model_params),
        runtime_proofs=WorkerRuntimeProofs(no_duplicate=absence, stop_ready=True),
        expected_pin=pin,
    )
    assert result.ready_for_launch_gate is True
    assert result.contract_status == "compatible"
    assert result.reasons == ()
    assert result.launch_authorized is False


def test_consume_contract_decision_reasons() -> None:
    inputs = synthetic_compatible_contract_inputs()
    compatible = evaluate_contract(**vars(inputs))
    valid_pin = inputs.request.pin
    valid_plan = _launch_plan()
    valid_absence = listing_proves_absence(compatible, _COMPLETE_LISTING)
    valid_proofs = WorkerRuntimeProofs(no_duplicate=valid_absence, stop_ready=True)
    limited_absence = listing_proves_absence(compatible, replace(_COMPLETE_LISTING, limit=50))
    assert limited_absence.proves_absence is False

    pinned = grok_cli_2_0_25_help()
    incompatible_2025 = evaluate_contract(pinned, _request(), _safe_reply_evidence())
    unverified_missing_evidence = evaluate_contract(inputs.help, inputs.request)
    ambiguous = evaluate_contract(replace(inputs.help, send="broken\n"), inputs.request, inputs.evidence)
    no_effort_compatible = evaluate_contract(_capable_help(), _request(), _strong_evidence())
    no_effort_absence = listing_proves_absence(no_effort_compatible, _COMPLETE_LISTING)

    cases: list[tuple[str, Any, Any, Any, Any, str, tuple[str, ...]]] = [
        ("invalid-decision-none", None, valid_plan, valid_proofs, valid_pin, "unverified", ("invalid-decision",)),
        (
            "invalid-decision-obj",
            object(),
            valid_plan,
            valid_proofs,
            valid_pin,
            "unverified",
            ("invalid-decision",),
        ),
        (
            "contract-incompatible",
            incompatible_2025,
            _launch_plan("grok-x"),
            valid_proofs,
            PinRequest("grok-x"),
            "incompatible",
            ("contract-not-compatible", "missing-unattended-stop", "unproved-private-input", "unsupported-paging"),
        ),
        (
            "contract-unverified",
            unverified_missing_evidence,
            valid_plan,
            valid_proofs,
            valid_pin,
            "unverified",
            tuple(sorted({"contract-not-compatible", *unverified_missing_evidence.reasons})),
        ),
        (
            "contract-ambiguous-help",
            ambiguous,
            valid_plan,
            valid_proofs,
            valid_pin,
            "unverified",
            ("ambiguous-help", "contract-not-compatible"),
        ),
        (
            "contract-ambiguous-help-pin-mismatch",
            ambiguous,
            _launch_plan("grok-other"),
            valid_proofs,
            valid_pin,
            "unverified",
            ("ambiguous-help", "contract-not-compatible", "plan-pin-mismatch"),
        ),
        ("missing-plan", compatible, None, valid_proofs, valid_pin, "compatible", ("missing-launch-plan",)),
        (
            "plan-refused",
            compatible,
            Refusal("not-personal", "personal"),
            valid_proofs,
            valid_pin,
            "compatible",
            ("plan-refused",),
        ),
        ("invalid-plan-obj", compatible, object(), valid_proofs, valid_pin, "compatible", ("invalid-launch-plan",)),
        (
            "invalid-plan-lane-none",
            compatible,
            _launch_plan(lane=None),
            valid_proofs,
            valid_pin,
            "compatible",
            ("invalid-launch-plan",),
        ),
        (
            "invalid-plan-lane-obj",
            compatible,
            _launch_plan(lane=object()),
            valid_proofs,
            valid_pin,
            "compatible",
            ("invalid-launch-plan",),
        ),
        ("missing-expected-pin", compatible, valid_plan, valid_proofs, None, "compatible", ("missing-expected-pin",)),
        (
            "pin-mismatch-model",
            compatible,
            _launch_plan("grok-other"),
            valid_proofs,
            valid_pin,
            "compatible",
            ("plan-pin-mismatch",),
        ),
        (
            "pin-mismatch-lane-model-none",
            compatible,
            _launch_plan(model=None),
            valid_proofs,
            valid_pin,
            "compatible",
            ("plan-pin-mismatch",),
        ),
        (
            "pin-mismatch-params-order",
            compatible,
            _launch_plan("grok-4.7", (("speed", "fast"), ("effort", "high"))),
            valid_proofs,
            PinRequest("grok-4.7", effort="high", speed="fast"),
            "compatible",
            ("plan-pin-mismatch",),
        ),
        (
            "pin-mismatch-params-list",
            compatible,
            _launch_plan("grok-4.7", [("effort", "high")]),
            valid_proofs,
            PinRequest("grok-4.7", effort="high"),
            "compatible",
            ("plan-pin-mismatch",),
        ),
        (
            "pin-mismatch-invalid-pin",
            compatible,
            valid_plan,
            valid_proofs,
            PinRequest("grok-auto"),
            "compatible",
            ("plan-pin-mismatch",),
        ),
        (
            "pin-mismatch-undeclared-flag",
            no_effort_compatible,
            _launch_plan("grok-x", (("effort", "high"),)),
            WorkerRuntimeProofs(no_duplicate=no_effort_absence, stop_ready=True),
            PinRequest("grok-x", effort="high"),
            "compatible",
            ("plan-pin-mismatch",),
        ),
        ("missing-proofs-none", compatible, valid_plan, None, valid_pin, "compatible", ("missing-runtime-proofs",)),
        (
            "missing-proofs-dict",
            compatible,
            valid_plan,
            {"no_duplicate": valid_absence, "stop_ready": True},
            valid_pin,
            "compatible",
            ("missing-runtime-proofs",),
        ),
        (
            "duplicate-limited-listing",
            compatible,
            valid_plan,
            WorkerRuntimeProofs(no_duplicate=limited_absence, stop_ready=True),
            valid_pin,
            "compatible",
            ("duplicate-check-unproved",),
        ),
        (
            "duplicate-non-absence-bool",
            compatible,
            valid_plan,
            WorkerRuntimeProofs(no_duplicate=True, stop_ready=True),
            valid_pin,
            "compatible",
            ("duplicate-check-unproved",),
        ),
        (
            "stop-false",
            compatible,
            valid_plan,
            WorkerRuntimeProofs(no_duplicate=valid_absence, stop_ready=False),
            valid_pin,
            "compatible",
            ("stop-unproved",),
        ),
        (
            "stop-int-1",
            compatible,
            valid_plan,
            WorkerRuntimeProofs(no_duplicate=valid_absence, stop_ready=1),
            valid_pin,
            "compatible",
            ("stop-unproved",),
        ),
        (
            "stop-str-true",
            compatible,
            valid_plan,
            WorkerRuntimeProofs(no_duplicate=valid_absence, stop_ready="true"),
            valid_pin,
            "compatible",
            ("stop-unproved",),
        ),
        (
            "stop-none",
            compatible,
            valid_plan,
            WorkerRuntimeProofs(no_duplicate=valid_absence, stop_ready=None),
            valid_pin,
            "compatible",
            ("stop-unproved",),
        ),
        (
            "default-runtime-proofs",
            compatible,
            valid_plan,
            WorkerRuntimeProofs(),
            valid_pin,
            "compatible",
            ("duplicate-check-unproved", "stop-unproved"),
        ),
        (
            "multi-reason-accumulation",
            None,
            _launch_plan("grok-other"),
            WorkerRuntimeProofs(no_duplicate=limited_absence, stop_ready=False),
            valid_pin,
            "unverified",
            ("duplicate-check-unproved", "invalid-decision", "plan-pin-mismatch", "stop-unproved"),
        ),
        (
            "multi-reason-missing-both",
            compatible,
            None,
            None,
            None,
            "compatible",
            ("missing-launch-plan", "missing-runtime-proofs"),
        ),
    ]
    for case_id, decision, plan_result, proofs, expected_pin, expected_status, expected_reasons in cases:
        result = consume_contract_decision(
            decision,
            plan_result=plan_result,
            runtime_proofs=proofs,
            expected_pin=expected_pin,
        )
        assert result.ready_for_launch_gate is False, case_id
        assert result.contract_status == expected_status, case_id
        assert result.reasons == expected_reasons, case_id
        assert result.launch_authorized is False, case_id
        assert set(result.reasons) <= CONSUMER_REASONS, case_id


@pytest.mark.parametrize(
    ("ready", "status", "reasons", "launch_authorized"),
    [
        pytest.param(True, "compatible", (), True, id="launch-authorized-true"),
        pytest.param(True, "compatible", (), 0, id="launch-authorized-zero"),
        pytest.param(1, "compatible", (), False, id="ready-int"),
        pytest.param("true", "compatible", (), False, id="ready-str"),
        pytest.param(False, "ok", ("plan-refused",), False, id="unknown-status"),
        pytest.param(False, _StrSub("incompatible"), ("plan-refused",), False, id="status-str-subclass"),
        pytest.param(False, "compatible", ("stop-unproved", "plan-refused"), False, id="unsorted-reasons"),
        pytest.param(False, "compatible", ("plan-refused", "plan-refused"), False, id="duplicate-reasons"),
        pytest.param(False, "compatible", ("unknown-reason",), False, id="unknown-reason"),
        pytest.param(False, "compatible", (123,), False, id="non-str-reason"),
        pytest.param(False, "compatible", (_StrSub("plan-refused"),), False, id="reason-str-subclass"),
        pytest.param(False, "compatible", (["plan-refused"],), False, id="unhashable-reason"),
        pytest.param(False, "compatible", ["plan-refused"], False, id="list-reasons"),
        pytest.param(True, "compatible", ("plan-refused",), False, id="ready-with-reasons"),
        pytest.param(True, "incompatible", (), False, id="ready-incompatible"),
        pytest.param(True, "unverified", (), False, id="ready-unverified"),
        pytest.param(False, "compatible", (), False, id="not-ready-empty-compatible"),
        pytest.param(False, "incompatible", (), False, id="not-ready-empty-incompatible"),
        pytest.param(False, "unverified", (), False, id="not-ready-empty-unverified"),
    ],
)
def test_worker_consumer_decision_closed_vocabulary(
    ready: Any, status: Any, reasons: Any, launch_authorized: Any
) -> None:
    with pytest.raises(ValueError):
        WorkerConsumerDecision(ready, status, reasons, launch_authorized)


def test_worker_consumer_zero_raw_material(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    compatible = evaluate_contract(**vars(synthetic_compatible_contract_inputs()))
    poisoned_plan = _launch_plan(
        model="grok-sentinel-model-7405",
        model_params=(("effort", "SENTINEL_PARAM_7405"),),
        account="SENTINEL_ACCOUNT_7405",
        cwd="/SENTINEL_CWD_7405",
        env=(("SENTINEL_ENV_KEY_7405", "SENTINEL_ENV_VAL_7405"),),
    )
    poisoned_pin = PinRequest("grok-sentinel-pin-7405", effort="SENTINEL_PIN_EFFORT_7405")
    poisoned_refusal = Refusal("SENTINEL_REFUSAL_CODE_7405", "SENTINEL_REFUSAL_FIELD_7405")
    poisoned_proofs = WorkerRuntimeProofs(no_duplicate="SENTINEL_NODUP_7405", stop_ready="SENTINEL_STOP_7405")

    with caplog.at_level(logging.DEBUG):
        decisions = (
            consume_contract_decision(
                {"status": "SENTINEL_DECISION_7405"},
                plan_result=poisoned_plan,
                runtime_proofs=poisoned_proofs,
                expected_pin=poisoned_pin,
            ),
            consume_contract_decision(
                compatible,
                plan_result=poisoned_refusal,
                runtime_proofs="SENTINEL_PROOFS_7405",
                expected_pin=poisoned_pin,
            ),
            consume_contract_decision(
                compatible,
                plan_result=poisoned_plan,
                runtime_proofs=poisoned_proofs,
                expected_pin=poisoned_pin,
            ),
        )
        bad_plan: Any = "SENTINEL_PLAN_7405"
        gate_refusals = (
            contract_plan_gate("SENTINEL_DECISION_7405", verified_pin=poisoned_pin)(poisoned_plan),
            contract_plan_gate(compatible, verified_pin=poisoned_pin)(poisoned_plan),
            contract_plan_gate(compatible, verified_pin="SENTINEL_PIN_7405")(poisoned_plan),
            contract_plan_gate(compatible, verified_pin=PinRequest("grok-4.7"))(bad_plan),
        )
        bad_status_val: Any = "SENTINEL_STATUS_7405"
        with pytest.raises(ValueError) as bad_status:
            WorkerConsumerDecision(False, bad_status_val, ("plan-refused",))
        with pytest.raises(ValueError) as bad_reason:
            WorkerConsumerDecision(False, "compatible", ("SENTINEL_REASON_7405",))

    assert capsys.readouterr() == ("", "")
    assert caplog.records == []
    assert "sentinel" not in str(bad_status.value).lower()
    assert "sentinel" not in str(bad_reason.value).lower()

    for decision in decisions:
        assert decision.launch_authorized is False
        assert set(decision.reasons) <= CONSUMER_REASONS
        for text in (repr(decision), str(decision), repr(asdict(decision)), json.dumps(asdict(decision))):
            assert "sentinel" not in text.lower(), text

    for refusal in gate_refusals:
        assert type(refusal) is Refusal
        for text in (repr(refusal), str(refusal), repr(asdict(refusal)), json.dumps(asdict(refusal))):
            assert "sentinel" not in text.lower(), text


def _without_row(text: str, needle: str) -> str:
    lines = text.splitlines(keepends=True)
    kept = [line for line in lines if needle not in line]
    assert len(kept) == len(lines) - 1, f"expected {needle!r} on exactly one line"
    return "".join(kept)


@pytest.mark.parametrize(
    ("pin", "expected_params"),
    [
        pytest.param(PinRequest("grok-4.7"), (), id="bare-pin"),
        pytest.param(
            PinRequest("grok-4.7", effort="high", speed="fast"),
            (("effort", "high"), ("speed", "fast")),
            id="effort-and-speed-pin",
        ),
    ],
)
def test_consumer_positive_synthetic_flow(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    pin: PinRequest,
    expected_params: tuple[tuple[str, str], ...],
) -> None:
    inputs = synthetic_compatible_contract_inputs(pin=pin)
    decision = evaluate_contract(**vars(inputs))
    assert decision.status == "compatible"
    assert decision.reasons == ()
    assert decision.launch_authorized is False

    gate = contract_plan_gate(decision, verified_pin=pin)
    plan_result = grok_cli_plan.plan(
        pin, _proof(), _target(), NOW, git_fixture, profile_fixture, {}, post_gates=(gate,)
    )
    assert type(plan_result) is LaunchPlan
    assert plan_result.lane.model == "grok-4.7"
    assert plan_result.lane.model_params == expected_params

    absence = listing_proves_absence(decision, _COMPLETE_LISTING)
    assert absence.proves_absence is True
    assert absence.reasons == ()
    assert absence.launch_authorized is False

    consumer = consume_contract_decision(
        decision,
        plan_result=plan_result,
        runtime_proofs=WorkerRuntimeProofs(absence, True),
        expected_pin=pin,
    )
    assert consumer.ready_for_launch_gate is True
    assert consumer.contract_status == "compatible"
    assert consumer.reasons == ()
    assert consumer.launch_authorized is False

    for listing, expected_absence_reason in (
        (replace(_COMPLETE_LISTING, limit=50), "limited-listing"),
        (replace(_COMPLETE_LISTING, status_filter="running"), "filtered-listing"),
    ):
        unproved = listing_proves_absence(decision, listing)
        assert unproved.proves_absence is False
        assert expected_absence_reason in unproved.reasons
        assert unproved.launch_authorized is False
        blocked = consume_contract_decision(
            decision,
            plan_result=plan_result,
            runtime_proofs=WorkerRuntimeProofs(unproved, True),
            expected_pin=pin,
        )
        assert blocked.ready_for_launch_gate is False
        assert blocked.contract_status == "compatible"
        assert blocked.reasons == ("duplicate-check-unproved",)
        assert blocked.launch_authorized is False


@pytest.mark.parametrize(
    ("mutate", "expected_tokens", "expected_rejected_flags"),
    [
        pytest.param(
            lambda inp: replace(inp, help=replace(inp.help, send=_without_row(inp.help.send, "--stdin"))),
            ("unproved-private-input",),
            (),
            id="stdin",
        ),
        pytest.param(
            lambda inp: replace(inp, help=replace(inp.help, list_help=_without_row(inp.help.list_help, "--cursor"))),
            ("unsupported-paging",),
            (),
            id="cursor",
        ),
        pytest.param(
            lambda inp: replace(inp, help=replace(inp.help, cloud=_without_row(inp.help.cloud, "stop <id>"))),
            ("missing-unattended-stop",),
            (),
            id="stop",
        ),
        pytest.param(
            lambda inp: replace(inp, help=replace(inp.help, cloud=_without_row(inp.help.cloud, "  get "))),
            ("missing-required-subcommand",),
            (),
            id="get-subcommand",
        ),
        pytest.param(
            lambda inp: replace(inp, help=replace(inp.help, cloud=_without_row(inp.help.cloud, "  list "))),
            ("missing-required-subcommand",),
            (),
            id="list-subcommand",
        ),
        pytest.param(
            lambda inp: replace(inp, help=replace(inp.help, send=_without_row(inp.help.send, "--message"))),
            ("missing-required-flags",),
            (),
            id="message",
        ),
        pytest.param(
            lambda inp: replace(inp, help=replace(inp.help, send=_without_row(inp.help.send, "--model <model>"))),
            ("missing-required-flags",),
            (),
            id="model",
        ),
        pytest.param(
            lambda inp: replace(inp, help=replace(inp.help, send=_without_row(inp.help.send, "--format"))),
            ("missing-required-flags",),
            (),
            id="format",
        ),
        pytest.param(
            lambda inp: replace(inp, evidence=replace(inp.evidence, private_delivery=None)),
            ("unproved-private-input",),
            (),
            id="evidence-private-delivery",
        ),
        pytest.param(
            lambda inp: replace(inp, evidence=replace(inp.evidence, remote_terminal_confirmation=None)),
            ("unproved-remote-terminal-confirmation",),
            (),
            id="evidence-remote-terminal",
        ),
        pytest.param(
            lambda inp: replace(inp, evidence=replace(inp.evidence, safe_reply_interpretation=None)),
            ("unproved-safe-reply-interpretation",),
            (),
            id="evidence-safe-reply",
        ),
        pytest.param(
            lambda inp: replace(inp, evidence=replace(inp.evidence, paging=None)),
            ("unsupported-paging",),
            (),
            id="evidence-paging",
        ),
        pytest.param(
            lambda inp: replace(inp, help=replace(inp.help, send=_without_row(inp.help.send, "--effort"))),
            ("incompatible-requested-flags", "unsupported-pin-or-param"),
            ("--effort",),
            id="requested-flag-support",
        ),
        pytest.param(
            lambda inp: replace(inp, request=replace(inp.request, approved_models=frozenset())),
            ("unsupported-pin-or-param",),
            (),
            id="approved-model",
        ),
        pytest.param(
            lambda inp: replace(inp, expected_cli_version="0.0.1-synthetic"),
            ("unverified-release",),
            (),
            id="release-version",
        ),
    ],
)
def test_consumer_one_missing_capability(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    mutate: Callable[[SyntheticCompatibleInputs], SyntheticCompatibleInputs],
    expected_tokens: tuple[str, ...],
    expected_rejected_flags: tuple[str, ...],
) -> None:
    pin = PinRequest("grok-4.7", effort="high", speed="fast")
    base_inputs = synthetic_compatible_contract_inputs(pin=pin)
    compatible_decision = evaluate_contract(**vars(base_inputs))
    proved_absence = listing_proves_absence(compatible_decision, _COMPLETE_LISTING)
    assert proved_absence.proves_absence is True

    decision = evaluate_contract(**vars(mutate(base_inputs)))
    assert decision.status != "compatible"
    assert decision.launch_authorized is False
    for token in expected_tokens:
        assert token in decision.reasons
    if expected_rejected_flags:
        assert decision.rejected_flags == expected_rejected_flags

    plan_result = grok_cli_plan.plan(
        pin,
        _proof(),
        _target(),
        NOW,
        git_fixture,
        profile_fixture,
        {},
        post_gates=(contract_plan_gate(decision, verified_pin=pin),),
    )
    assert plan_result == Refusal("contract-not-compatible", "contract")

    decision_absence = listing_proves_absence(decision, _COMPLETE_LISTING)
    assert decision_absence.proves_absence is False
    assert decision_absence.launch_authorized is False

    consumer = consume_contract_decision(
        decision,
        plan_result=plan_result,
        runtime_proofs=WorkerRuntimeProofs(proved_absence, True),
        expected_pin=pin,
    )
    assert consumer.ready_for_launch_gate is False
    assert consumer.launch_authorized is False
    assert consumer.contract_status == decision.status
    assert consumer.reasons == tuple(sorted({"plan-refused", "contract-not-compatible", *decision.reasons}))


@pytest.mark.parametrize(
    ("pin", "proof_factory", "target_factory", "expected_refusal"),
    [
        pytest.param(
            PinRequest("grok-4.7"),
            lambda: _proof(personal=False),
            _target,
            Refusal("not-personal", "personal"),
            id="not-personal",
        ),
        pytest.param(
            PinRequest("grok-4.7"),
            lambda: _proof(account="other"),
            _target,
            Refusal("wrong-account", "account"),
            id="wrong-account",
        ),
        pytest.param(
            PinRequest("grok-4.7"),
            lambda: _proof(observed_at=NOW - 10**6),
            _target,
            Refusal("stale", "observed_at"),
            id="stale",
        ),
        pytest.param(
            PinRequest("grok-4.7"),
            _proof,
            lambda: _target(account=""),
            Refusal("invalid-target", "account"),
            id="invalid-target",
        ),
        pytest.param(
            PinRequest("grok-4.7"),
            _proof,
            lambda: _target(approved=frozenset()),
            Refusal("unknown", "model"),
            id="unapproved-model",
        ),
        pytest.param(
            PinRequest("grok-4.8"),
            _proof,
            lambda: _target(approved=frozenset({"grok-4.7", "grok-4.8"})),
            Refusal("unknown", "model"),
            id="model-not-in-listing",
        ),
    ],
)
def test_consumer_preserves_plan_refusals(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    pin: PinRequest,
    proof_factory: Callable[[], dict[str, object]],
    target_factory: Callable[[], grok_cli_plan.LaunchTarget],
    expected_refusal: Refusal,
) -> None:
    proof = proof_factory()
    target = target_factory()
    expected = grok_cli_plan.plan(pin, proof, target, NOW, git_fixture, profile_fixture, {})
    assert expected == expected_refusal

    compatible = evaluate_contract(**vars(synthetic_compatible_contract_inputs(approved_model=pin.model, pin=pin)))
    assert compatible.status == "compatible"
    incompatible = evaluate_contract(
        grok_cli_2_0_25_help(),
        CommandRequest(pin=pin, approved_models=frozenset({pin.model})),
        _safe_reply_evidence(),
    )
    assert incompatible.status == "incompatible"

    for decision in (compatible, incompatible):
        gated = grok_cli_plan.plan(
            pin,
            proof,
            target,
            NOW,
            git_fixture,
            profile_fixture,
            {},
            post_gates=(contract_plan_gate(decision, verified_pin=pin),),
        )
        assert gated == expected

    calls = 0
    inner_gate = contract_plan_gate(incompatible, verified_pin=pin)

    def counting_gate(launch_plan: LaunchPlan) -> Refusal | None:
        nonlocal calls
        calls += 1
        return inner_gate(launch_plan)

    assert (
        grok_cli_plan.plan(
            pin, proof, target, NOW, git_fixture, profile_fixture, {}, post_gates=(counting_gate,)
        )
        == expected
    )
    assert calls == 0

    absence = listing_proves_absence(compatible, _COMPLETE_LISTING)
    consumer = consume_contract_decision(
        compatible,
        plan_result=expected,
        runtime_proofs=WorkerRuntimeProofs(absence, True),
        expected_pin=pin,
    )
    assert consumer.ready_for_launch_gate is False
    assert consumer.contract_status == "compatible"
    assert consumer.reasons == ("plan-refused",)
    assert consumer.launch_authorized is False


def test_consumer_gate_refuses_pin_mismatch(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
) -> None:
    bare_pin = PinRequest("grok-4.7")
    tuned_pin = PinRequest("grok-4.7", effort="high", speed="fast")
    decision = evaluate_contract(**vars(synthetic_compatible_contract_inputs(pin=tuned_pin)))
    assert decision.status == "compatible"

    plan_result = grok_cli_plan.plan(
        bare_pin,
        _proof(),
        _target(),
        NOW,
        git_fixture,
        profile_fixture,
        {},
        post_gates=(contract_plan_gate(decision, verified_pin=tuned_pin),),
    )
    assert plan_result == Refusal("contract-pin-mismatch", "model_params")

    absence = listing_proves_absence(decision, _COMPLETE_LISTING)
    consumer = consume_contract_decision(
        decision,
        plan_result=plan_result,
        runtime_proofs=WorkerRuntimeProofs(absence, True),
        expected_pin=tuned_pin,
    )
    assert consumer.ready_for_launch_gate is False
    assert consumer.contract_status == "compatible"
    assert consumer.reasons == ("plan-refused",)
    assert consumer.launch_authorized is False


def test_consumer_integration_zero_raw_material(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    pin = PinRequest("grok-4.7", effort="high", speed="fast")
    inputs = synthetic_compatible_contract_inputs(pin=pin)
    compatible = evaluate_contract(**vars(inputs))
    missing_inputs = replace(inputs, help=replace(inputs.help, send=_without_row(inputs.help.send, "--stdin")))
    missing_decision = evaluate_contract(**vars(missing_inputs))

    with caplog.at_level(logging.DEBUG):
        positive_plan = grok_cli_plan.plan(
            pin,
            _proof(),
            _target(),
            NOW,
            git_fixture,
            profile_fixture,
            {},
            post_gates=(contract_plan_gate(compatible, verified_pin=pin),),
        )
        assert type(positive_plan) is LaunchPlan
        positive_absence = listing_proves_absence(compatible, _COMPLETE_LISTING)
        positive_consumer = consume_contract_decision(
            compatible,
            plan_result=positive_plan,
            runtime_proofs=WorkerRuntimeProofs(positive_absence, True),
            expected_pin=pin,
        )

        missing_plan = grok_cli_plan.plan(
            pin,
            _proof(),
            _target(),
            NOW,
            git_fixture,
            profile_fixture,
            {},
            post_gates=(contract_plan_gate(missing_decision, verified_pin=pin),),
        )
        assert type(missing_plan) is Refusal
        missing_absence = listing_proves_absence(missing_decision, _COMPLETE_LISTING)
        missing_consumer = consume_contract_decision(
            missing_decision,
            plan_result=missing_plan,
            runtime_proofs=WorkerRuntimeProofs(missing_absence, True),
            expected_pin=pin,
        )

        refused_plan = grok_cli_plan.plan(
            pin,
            _proof(account="other"),
            _target(),
            NOW,
            git_fixture,
            profile_fixture,
            {},
            post_gates=(contract_plan_gate(compatible, verified_pin=pin),),
        )
        assert type(refused_plan) is Refusal
        refused_consumer = consume_contract_decision(
            compatible,
            plan_result=refused_plan,
            runtime_proofs=WorkerRuntimeProofs(positive_absence, True),
            expected_pin=pin,
        )

    assert capsys.readouterr() == ("", "")
    assert caplog.records == []

    sensitive = (
        ACCOUNT,
        _target().brief,
        str(git_fixture.checkout_dir),
        git_fixture.head,
        git_fixture.trusted_base,
        str(profile_fixture.home),
        str(profile_fixture.grok_home),
        *(value for _, value in positive_plan.env),
    )
    assert all(sensitive)

    for artifact in (
        positive_consumer,
        missing_consumer,
        refused_consumer,
        positive_absence,
        missing_absence,
        missing_plan,
        refused_plan,
    ):
        if isinstance(artifact, (WorkerConsumerDecision, AbsenceDecision)):
            assert artifact.launch_authorized is False
        for text in (repr(artifact), str(artifact), json.dumps(asdict(artifact))):
            for raw in sensitive:
                assert raw not in text, (raw, text)
