from __future__ import annotations

import ast
from collections.abc import Callable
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
    parse_help,
)
from lib.qa_runners.grok_cli_help import _normalize_clap_lines, capability_matrix_from_help

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "lib/qa_runners/grok_cli_help.py"

CLAP_CLOUD_HELP = (
    "Run and inspect Grok cloud tasks.\n"
    "\n"
    "Usage: grok cloud [OPTIONS] <COMMAND>\n"
    "\n"
    "Commands:\n"
    "  send  Start a cloud task\n"
    "        and print its identifier\n"
    "  list  List cloud tasks\n"
    "  get   Show one cloud task\n"
    "  help  Print this message or the help of the given subcommand(s)\n"
    "\n"
    "Options:\n"
    "      --color <WHEN>\n"
    "          Control ANSI color output for terminal logs.\n"
    "            Padded guidance line for multiline formatting.\n"
    "\n"
    "          [default: auto]\n"
    "\n"
    "  -h, --help\n"
    "          Print help (see a summary with '-h')\n"
    "\n"
    "Global Options:\n"
    "      --transcript <PATH>\n"
    "          Write a local session transcript to PATH.\n"
    "          Only declared flags affect capabilities.\n"
    "\n"
    "          [default: none]\n"
)

CLAP_SEND_HELP = (
    "Start a cloud task.\n"
    "\n"
    "Creates an asynchronous Grok cloud run using the configured workspace\n"
    "and returns the created task handle.\n"
    "\n"
    "Usage: grok cloud send [OPTIONS]\n"
    "\n"
    "Options:\n"
    "  -m, --message <TEXT>\n"
    "          Task message text sent to the cloud worker.\n"
    "            Padded continuation explaining multiline help layout.\n"
    "\n"
    "      --model <MODEL>\n"
    "          Model to request for the run.\n"
    "\n"
    "          [default: grok-code-fast]\n"
    "\n"
    "      --format <FORMAT>\n"
    "          Output format for the command response.\n"
    "            Padded note: text, json, or transcript output style.\n"
    "\n"
    "          [default: text]\n"
    "          [possible values: text, json, transcript]\n"
    "\n"
    "  -h, --help\n"
    "          Print help (see a summary with '-h')\n"
    "\n"
    "Global Options:\n"
    "      --transcript <PATH>\n"
    "          Write a local session transcript to PATH.\n"
    "\n"
    "          [default: none]\n"
)

CLAP_GET_HELP = (
    "Show one cloud task.\n"
    "\n"
    "Usage: grok cloud get [OPTIONS] <ID>\n"
    "\n"
    "Arguments:\n"
    "  <ID>\n"
    "          Cloud task identifier to inspect.\n"
    "            Padded detail about the required task id.\n"
    "\n"
    "Options:\n"
    "      --format <FORMAT>\n"
    "          Output format for task inspection.\n"
    "            Padded note: transcript is mentioned only in prose.\n"
    "\n"
    "          [default: text]\n"
    "          [possible values: text, json, transcript]\n"
    "\n"
    "  -h, --help\n"
    "          Print help (see a summary with '-h')\n"
    "\n"
    "Global Options:\n"
    "      --transcript <PATH>\n"
    "          Write a local session transcript to PATH.\n"
    "\n"
    "          [default: none]\n"
)

CLAP_LIST_HELP = (
    "List cloud tasks.\n"
    "\n"
    "Usage: grok cloud list [OPTIONS]\n"
    "\n"
    "Options:\n"
    "  -n, --limit <LIMIT>\n"
    "          Maximum number of tasks to show.\n"
    "            Padded continuation for numeric limit guidance.\n"
    "\n"
    "          [default: 20]\n"
    "\n"
    "      --status <STATUS>\n"
    "          Filter tasks by lifecycle status.\n"
    "\n"
    "      --format <FORMAT>\n"
    "          Output format for listed tasks.\n"
    "\n"
    "          [default: text]\n"
    "          [possible values: text, json, transcript]\n"
    "\n"
    "  -h, --help\n"
    "          Print help (see a summary with '-h')\n"
    "\n"
    "Global Options:\n"
    "      --transcript <PATH>\n"
    "          Write a local session transcript to PATH.\n"
    "\n"
    "          [default: none]\n"
)


def _clap_2_0_25_help() -> HelpFixtures:
    """Offline synthetic clap-layout fixtures reconstructed from the 2.0.25 anchors, not captured CLI output."""
    return HelpFixtures(
        cli_version="2.0.25",
        cloud=CLAP_CLOUD_HELP,
        send=CLAP_SEND_HELP,
        get=CLAP_GET_HELP,
        list_help=CLAP_LIST_HELP,
    )


def _pad_description_to_bytes(text: str, target_bytes: int) -> str:
    marker = "          Model to request for the run.\n"
    assert marker in text
    delta = target_bytes - len(text.encode("utf-8"))
    assert delta > 0
    return text.replace(marker, f"          Model to request for the run. {'a' * (delta - 1)}\n", 1)


def _pad_description_to_lines(text: str, target_lines: int) -> str:
    marker = "          Model to request for the run.\n"
    assert marker in text
    current = text.split("\n")
    if current[-1] == "":
        current.pop()
    extra = target_lines - len(current)
    assert extra > 0
    filler = "".join(
        "\n" if i % 2 == 0 else "          extra description line\n"
        for i in range(extra)
    )
    return text.replace(marker, marker + filler, 1)


def test_four_screens_match_synthetic_matrix() -> None:
    clap = _clap_2_0_25_help()
    for command, raw in (
        ("cloud", clap.cloud),
        ("send", clap.send),
        ("get", clap.get),
        ("list", clap.list_help),
    ):
        assert parse_help(raw, command) is None

    expected = capability_matrix(grok_cli_2_0_25_help())
    assert expected is not None
    actual = capability_matrix_from_help(clap)
    assert actual == expected
    assert actual.subcommands == {"send", "get", "list"}
    assert actual.send_flags == {"--message", "--model", "--format"}
    assert actual.get_flags == {"--format"}
    assert actual.list_flags == {"--limit", "--status", "--format"}
    assert actual.stop_subcommand is False
    assert actual.private_input_channel is False
    assert actual.complete_paging is False


def test_legacy_screens_pass_through() -> None:
    legacy = grok_cli_2_0_25_help()
    assert capability_matrix_from_help(legacy) == capability_matrix(legacy)


def test_only_declared_rows_count() -> None:
    clap = _clap_2_0_25_help()
    expected = capability_matrix(grok_cli_2_0_25_help())
    assert expected is not None

    prose_only = replace(
        clap,
        cloud=clap.cloud.replace(
            "Start a cloud task",
            "Start a cloud task; stop and cancel are not subcommands",
        ).replace(
            "Only declared flags affect capabilities.",
            "Do not treat stop or cancel prose as subcommands.",
        ),
        send=clap.send.replace(
            "Task message text sent to the cloud worker.",
            "Task message text; --stdin and --effort are prose mentions only.\n          --stdin",
        ).replace(
            "[default: grok-code-fast]",
            "[default: grok-code-fast --speed fast --environment prod]",
        ),
        list_help=clap.list_help.replace(
            "Maximum number of tasks to show.",
            "Maximum number of tasks; --cursor is mentioned only here.",
        ),
    )
    assert capability_matrix_from_help(prose_only) == expected

    with_stdin = replace(
        clap,
        send=clap.send.replace(
            "  -h, --help\n",
            "      --stdin\n          Read task message from standard input.\n\n  -h, --help\n",
        ),
    )
    stdin_matrix = capability_matrix_from_help(with_stdin)
    assert stdin_matrix is not None
    assert stdin_matrix.private_input_channel is True
    assert "--stdin" in stdin_matrix.send_flags

    with_cursor = replace(
        clap,
        list_help=clap.list_help.replace(
            "  -h, --help\n",
            "      --cursor <CURSOR>\n          Resume listing from a page cursor.\n\n  -h, --help\n",
        ),
    )
    cursor_matrix = capability_matrix_from_help(with_cursor)
    assert cursor_matrix is not None
    assert cursor_matrix.complete_paging is True
    assert "--cursor" in cursor_matrix.list_flags

    with_stop = replace(
        clap,
        cloud=clap.cloud.replace(
            "  help  Print",
            "  stop  Stop a running cloud task\n  help  Print",
        ),
    )
    stop_matrix = capability_matrix_from_help(with_stop)
    assert stop_matrix is not None
    assert stop_matrix.stop_subcommand is True
    assert "stop" in stop_matrix.subcommands


@pytest.mark.parametrize(
    ("arg", "takes_value"),
    [
        pytest.param(" <VALUE>", True, id="required-value"),
        pytest.param(" [VALUE]", False, id="optional-value"),
        pytest.param(" [<VALUE>]", False, id="optional-clap-value"),
        pytest.param("", False, id="switch"),
    ],
)
@pytest.mark.parametrize(
    ("screen", "row", "flag"),
    [
        pytest.param("send", "  -m, --message <TEXT>", "--message", id="send-message"),
        pytest.param("send", "      --model <MODEL>", "--model", id="send-model"),
        pytest.param("send", "      --format <FORMAT>", "--format", id="send-format"),
        pytest.param("get", "      --format <FORMAT>", "--format", id="get-format"),
        pytest.param("list", "  -n, --limit <LIMIT>", "--limit", id="list-limit"),
        pytest.param("list", "      --status <STATUS>", "--status", id="list-status"),
        pytest.param("list", "      --format <FORMAT>", "--format", id="list-format"),
    ],
)
def test_option_value_shape_survives_normalization(
    screen: str, row: str, flag: str, arg: str, takes_value: bool
) -> None:
    clap = _clap_2_0_25_help()
    field = "list_help" if screen == "list" else screen
    text = getattr(clap, field)
    assert text.count(row) == 1
    baseline = capability_matrix(grok_cli_2_0_25_help())
    matrix = capability_matrix_from_help(replace(clap, **{field: text.replace(row, row.rsplit(" ", 1)[0] + arg)}))
    assert baseline is not None and matrix is not None
    value_field = f"{screen}_value_flags"
    declared = getattr(baseline, value_field)
    expected = declared if takes_value else declared - {flag}
    assert matrix == replace(baseline, **{value_field: expected})


@pytest.mark.parametrize(
    ("mutator", "check_normalized_passes"),
    [
        pytest.param(
            lambda t: _pad_description_to_bytes(t, MAX_HELP_BYTES + 1),
            True,
            id="over-max-bytes-in-description",
        ),
        pytest.param(
            lambda t: _pad_description_to_lines(t, MAX_HELP_LINES + 1),
            True,
            id="over-max-lines-in-description",
        ),
        pytest.param(
            lambda t: t.replace("Model to request", "\x1b[1mModel\x1b[0m to request"),
            True,
            id="ansi-escape-in-description",
        ),
        pytest.param(
            lambda t: t.encode("utf-8"),
            False,
            id="bytes-input",
        ),
        pytest.param(
            lambda t: t.replace("Model to request", "Model \ud800to request"),
            False,
            id="lone-surrogate",
        ),
    ],
)
def test_raw_bounds_checked_before_normalization(
    mutator: Callable[[str], object], check_normalized_passes: bool
) -> None:
    clap = _clap_2_0_25_help()
    mutated_send = mutator(clap.send)
    assert capability_matrix_from_help(replace(clap, **{"send": mutated_send})) is None
    if check_normalized_passes:
        assert isinstance(mutated_send, str)
        raw_lines = mutated_send.split("\n")
        if raw_lines[-1] == "":
            raw_lines.pop()
        normalized = _normalize_clap_lines(raw_lines, "send")
        assert normalized is not None
        assert parse_help(normalized, "send") is not None


def test_exact_raw_bounds_accepted() -> None:
    clap = _clap_2_0_25_help()
    expected = capability_matrix(grok_cli_2_0_25_help())
    at_bytes = replace(clap, send=_pad_description_to_bytes(clap.send, MAX_HELP_BYTES))
    at_lines = replace(clap, send=_pad_description_to_lines(clap.send, MAX_HELP_LINES))
    assert len(at_bytes.send.encode("utf-8")) == MAX_HELP_BYTES
    assert capability_matrix_from_help(at_bytes) == expected
    assert capability_matrix_from_help(at_lines) == expected


@pytest.mark.parametrize(
    "suffix",
    [
        pytest.param("      --for", id="truncated-eof"),
        pytest.param("      --for\n", id="truncated-newline"),
    ],
)
def test_truncated_row_refuses(suffix: str) -> None:
    clap = _clap_2_0_25_help()
    prefix = clap.send.split("      --format <FORMAT>", 1)[0]
    truncated = replace(clap, send=prefix + suffix)
    assert capability_matrix_from_help(truncated) is None


@pytest.mark.parametrize(
    ("field", "mutator"),
    [
        pytest.param(
            "send",
            lambda t: t.replace("      --format <FORMAT>", "    --format <FORMAT>"),
            id="intermediate-indent-row",
        ),
        pytest.param(
            "send",
            lambda t: t.replace("          [default: grok-code-fast]", "        [default: grok-code-fast]"),
            id="intermediate-indent-description",
        ),
        pytest.param(
            "send",
            lambda t: t.replace("      --format <FORMAT>", "      not-an-option"),
            id="unparseable-row-indent-line",
        ),
        pytest.param(
            "send",
            lambda t: t.replace(
                "Global Options:\n",
                "Global Options:\n      --format <FORMAT>\n          Duplicate format option.\n\n",
            ),
            id="duplicate-flag-across-options-and-global-options",
        ),
        pytest.param(
            "send",
            lambda t: t + "\nUsage: grok cloud send [OPTIONS]\n",
            id="second-usage-line",
        ),
        pytest.param(
            "list_help",
            lambda _: CLAP_SEND_HELP,
            id="send-help-passed-as-list",
        ),
        pytest.param(
            "cloud",
            lambda t: t.replace("Usage: grok cloud [OPTIONS] <COMMAND>", "Usage: grok cloud [OPTIONS]"),
            id="root-synopsis-missing-command",
        ),
        pytest.param(
            "get",
            lambda t: t.replace("Usage: grok cloud get [OPTIONS] <ID>", "Usage: grok cloud get [OPTIONS]"),
            id="get-synopsis-missing-id",
        ),
    ],
)
def test_clap_structural_strictness(field: str, mutator: Callable[[str], str]) -> None:
    clap = _clap_2_0_25_help()
    assert capability_matrix_from_help(replace(clap, **{field: mutator(getattr(clap, field))})) is None


def test_help_adapter_is_offline_and_unregistered() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    allowed_modules = {
        "__future__",
        "re",
        "dataclasses",
        "typing",
        "collections.abc",
        "lib.qa_runners.grok_cli_contract",
    }
    banned_calls = {"open", "exec", "eval", "__import__", "register"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name in allowed_modules, alias.name
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module in allowed_modules, node.module
            if node.module == "lib.qa_runners.grok_cli_contract":
                for alias in node.names:
                    assert not alias.name.startswith("_"), alias.name
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            assert name not in banned_calls, name
    assert "grok-cli" not in registered()
    assert "grok_cli_help" not in (ROOT / "lib/qa_runners/__init__.py").read_text(encoding="utf-8")
