from __future__ import annotations

import ast
from dataclasses import fields, replace
from pathlib import Path

import pytest

from lib.qa_runners import grok_cli_contract, grok_cli_plan, registered
from lib.qa_runners.grok_cli_contract import (
    MAX_HELP_BYTES,
    MAX_HELP_LINES,
    CommandRequest,
    ContractDecision,
    HelpFixtures,
    capability_matrix,
    evaluate_contract,
    grok_cli_2_0_25_help,
)
from lib.qa_runners.grok_cli_lifecycle import _parse_cloud_help
from lib.qa_runners.grok_cli_plan import PinRequest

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
                assert {alias.name for alias in node.names} <= {"PinRequest", "SUPPORTED_CLI_PARAMS"}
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


def test_2_0_25_reasons() -> None:
    decision = evaluate_contract(grok_cli_2_0_25_help(), _request())
    assert decision.status == "incompatible"
    assert decision.reasons == ("missing-unattended-stop", "unproved-private-input", "unsupported-paging")
    assert decision.rejected_flags == decision.unsupported_params == ()
    assert decision.matrix == capability_matrix(grok_cli_2_0_25_help())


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
    assert evaluate_contract(_capable_help(), _request()).status == "compatible"
    decision = evaluate_contract(mutate(_capable_help()), request_)
    assert (decision.status, decision.reasons) == ("incompatible", (only,))


@pytest.mark.parametrize(
    ("field", "flag"),
    [("requested_send_flags", flag) for flag in ("--effort", "--speed", "--stdin", "--environment")]
    + [("requested_list_flags", "--cursor")],
)
def test_requested_flags_rejected_not_dropped(field: str, flag: str) -> None:
    decision = evaluate_contract(grok_cli_2_0_25_help(), _request(**{field: frozenset({flag, "--format"})}))
    assert set(decision.reasons) == _BASELINE_REASONS | {"incompatible-requested-flags"}
    assert decision.rejected_flags == (flag,)


def test_requested_flags_rejected_not_dropped_when_unknown() -> None:
    decision = evaluate_contract(_capable_help(), _request(requested_send_flags=frozenset({"--sentinel-7328"})))
    assert decision.reasons == ("incompatible-requested-flags",)
    assert decision.rejected_flags == ()
    assert "sentinel" not in repr(decision)


@pytest.mark.parametrize("param", ["effort", "speed"])
def test_pin_params_refused_not_dropped(param: str) -> None:
    request = _request(PinRequest("grok-x", **{param: "high"}))
    decision = evaluate_contract(_capable_help(), request)
    assert decision.reasons == ("incompatible-requested-flags", "unsupported-pin-or-param")
    assert decision.unsupported_params == (param,)
    assert decision.rejected_flags == (f"--{param}",)
    assert request == _request(PinRequest("grok-x", **{param: "high"}))

    declare = _edit("send", lambda t: t.replace("  -h, --help", f"  --{param} <value>      tune\n  -h, --help"))
    assert evaluate_contract(declare(_capable_help()), request).status == "compatible"
    for value in ("", "high;x"):
        refused = evaluate_contract(declare(_capable_help()), _request(PinRequest("grok-x", **{param: value})))
        assert (refused.reasons, refused.unsupported_params) == (("unsupported-pin-or-param",), (param,))


@pytest.mark.parametrize(
    "model", [None, "", "grok-auto", "grok-4-latest", "grok-default", "grok-unknown", "gpt-5", "Grok-x", "grok-x\n"]
)
def test_unsupported_models_refused_not_substituted(model: str | None) -> None:
    approved = frozenset({"grok-x"} | ({model} if model is not None else set()))
    request = CommandRequest(pin=PinRequest(model), approved_models=approved)
    decision = evaluate_contract(_capable_help(), request)
    assert (decision.status, decision.reasons) == ("incompatible", ("unsupported-pin-or-param",))
    assert request.pin == PinRequest(model)
    assert "model" not in {field.name for field in fields(ContractDecision)}
    assert "grok-x" not in repr(decision)
    with pytest.raises(TypeError):
        evaluate_contract(_capable_help(), replace(_request(), approved_models="grok-x-large"))  # type: ignore[arg-type]


def test_pin_rules_match_grok_cli_plan() -> None:
    assert grok_cli_contract._GROK_PIN_RE.pattern == grok_cli_plan._GROK_PIN_RE.pattern
    assert grok_cli_contract._PARAM_VALUE_RE.pattern == grok_cli_plan._PARAM_VALUE_RE.pattern
    assert grok_cli_contract._UNRESOLVED_SEGMENTS == grok_cli_plan._AUTO_SEGMENTS | {"unknown"}


def test_launch_never_authorized() -> None:
    compatible = evaluate_contract(_capable_help(), _request())
    assert compatible.status == "compatible"
    for help_ in (_capable_help(), grok_cli_2_0_25_help(), replace(_capable_help(), send="")):
        assert evaluate_contract(help_, _request()).launch_authorized is False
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
        decision = evaluate_contract(_with_send_option(row)(_capable_help()), request)
        assert decision.status == "incompatible"
        assert decision.reasons == ("incompatible-requested-flags", "unsupported-pin-or-param")
        assert decision.unsupported_params == (param,)
        assert decision.rejected_flags == (f"--{param}",)
    valued = _with_send_option(f"--{param} <value>       tune")(_capable_help())
    assert evaluate_contract(valued, request).status == "compatible"
    switch_only = evaluate_contract(
        _with_send_option(f"--{param}               tune")(_capable_help()),
        _request(requested_send_flags=frozenset({f"--{param}"})),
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
    assert evaluate_contract(_capable_help(), _request()).status == "compatible"
    decision = evaluate_contract(mutate(_capable_help()), _request())
    assert (decision.status, decision.reasons) == ("incompatible", reasons)
