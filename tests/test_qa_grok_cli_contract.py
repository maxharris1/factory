from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

from lib.qa_runners import registered
from lib.qa_runners.grok_cli_contract import (
    MAX_HELP_BYTES,
    MAX_HELP_LINES,
    HelpFixtures,
    capability_matrix,
    grok_cli_2_0_25_help,
)
from lib.qa_runners.grok_cli_lifecycle import _parse_cloud_help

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
    allowed_modules = {"__future__", "re", "dataclasses", "typing", "collections.abc"}
    banned_calls = {"open", "exec", "eval", "__import__", "register"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name in allowed_modules, alias.name
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module in allowed_modules, node.module
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            assert name not in banned_calls, name
    assert "grok-cli" not in registered()
    assert "grok_cli_contract" not in (ROOT / "lib/qa_runners/__init__.py").read_text(encoding="utf-8")
