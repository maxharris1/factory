from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from lib.qa_runners.grok_cli_plan import SUPPORTED_CLI_PARAMS, PinRequest

MAX_HELP_BYTES = 16384
MAX_HELP_LINES = 256

CLOUD_SUBCOMMANDS: frozenset[str] = frozenset({"send", "get", "list", "stop", "cancel"})
SEND_FLAGS: frozenset[str] = frozenset(
    {"--message", "--model", "--format", "--effort", "--speed", "--stdin", "--environment"}
)
GET_FLAGS: frozenset[str] = frozenset({"--format"})
LIST_FLAGS: frozenset[str] = frozenset({"--limit", "--status", "--format", "--cursor"})

_FLAG_ALLOWLISTS: dict[str, frozenset[str]] = {
    "cloud": frozenset(),
    "send": SEND_FLAGS,
    "get": GET_FLAGS,
    "list": LIST_FLAGS,
}
_STOP_SUBCOMMANDS = frozenset({"stop", "cancel"})

_ARG = r"(?:<[^<>\s]+>|\[[^\[\]\s]+\])"
_DESCRIPTION = r"(?P<description>(?:\t| {2,})\S.*)?"
_USAGE_PATTERN = re.compile(rf"^Usage: grok cloud(?: (?P<command>send|get|list))?(?: {_ARG})*$")
_USAGE_HEADER_PATTERN = re.compile(r"^usage\s*:", re.IGNORECASE)
_OPTION_ROW_PATTERN = re.compile(
    rf"^(?:(?P<short>-[A-Za-z]), )?(?P<long>--[a-z][a-z0-9-]*)(?: (?P<arg>{_ARG}))?{_DESCRIPTION}$"
)
_COMMAND_ROW_PATTERN = re.compile(rf"^(?P<cmd>[a-z][a-z0-9_-]*)(?: {_ARG})*{_DESCRIPTION}$")
_SECTIONS = frozenset({"Options:", "Commands:"})

KNOWN_REASONS: frozenset[str] = frozenset(
    {
        "ambiguous-help",
        "incompatible-requested-flags",
        "missing-required-flags",
        "missing-required-subcommand",
        "missing-unattended-stop",
        "unproved-private-input",
        "unsupported-paging",
        "unsupported-pin-or-param",
    }
)
_REQUESTABLE_FLAGS = SEND_FLAGS | LIST_FLAGS
_REQUIRED_SUBCOMMANDS = frozenset({"send", "get", "list"})
_REQUIRED_SEND_FLAGS = frozenset({"--message", "--model", "--format"})

# Copies of the grok_cli_plan pin rules: lib/ may not add private cross-module imports.
_GROK_PIN_RE = re.compile(r"\Agrok-[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_PARAM_VALUE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_UNRESOLVED_SEGMENTS = frozenset({"auto", "default", "latest", "unknown"})


@dataclass(frozen=True)
class HelpFixtures:
    cli_version: str
    cloud: str
    send: str
    get: str
    list_help: str


@dataclass(frozen=True)
class CapabilityMatrix:
    subcommands: frozenset[str]
    send_flags: frozenset[str]
    get_flags: frozenset[str]
    list_flags: frozenset[str]
    # Flags declared with a required ``<value>``; a bare or ``[value]`` row cannot prove it takes one.
    send_value_flags: frozenset[str]
    get_value_flags: frozenset[str]
    list_value_flags: frozenset[str]

    @property
    def stop_subcommand(self) -> bool:
        return bool(self.subcommands & _STOP_SUBCOMMANDS)

    @property
    def private_input_channel(self) -> bool:
        return "--stdin" in self.send_flags

    @property
    def complete_paging(self) -> bool:
        return "--cursor" in self.list_value_flags


@dataclass(frozen=True)
class CommandRequest:
    pin: PinRequest
    approved_models: frozenset[str]
    requested_send_flags: frozenset[str] = frozenset()
    requested_list_flags: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ContractDecision:
    """What the help contract refuses. It never authorizes a launch, even when compatible."""

    reasons: tuple[str, ...]
    rejected_flags: tuple[str, ...]
    unsupported_params: tuple[str, ...]
    matrix: CapabilityMatrix | None
    launch_authorized: Literal[False] = False

    def __post_init__(self) -> None:
        if self.launch_authorized is not False:
            raise ValueError("a contract decision cannot authorize a launch")
        for name, allowed in (
            ("reasons", KNOWN_REASONS),
            ("rejected_flags", _REQUESTABLE_FLAGS),
            ("unsupported_params", SUPPORTED_CLI_PARAMS),
        ):
            if not set(getattr(self, name)) <= allowed:
                raise ValueError(f"{name} holds a value outside the closed vocabulary")

    @property
    def status(self) -> Literal["compatible", "incompatible", "unverified"]:
        if self.matrix is None:
            return "unverified"
        return "incompatible" if self.reasons else "compatible"


def grok_cli_2_0_25_help() -> HelpFixtures:
    """Synthetic help modelling only the publisher-pinned 2.0.25 surface, not captured CLI output."""
    return HelpFixtures(
        cli_version="2.0.25",
        cloud=(
            "Usage: grok cloud [options] [command]\n"
            "\n"
            "Run and inspect Grok cloud tasks\n"
            "\n"
            "Options:\n"
            "  -h, --help        display help for command\n"
            "\n"
            "Commands:\n"
            "  send [options]    start a cloud task\n"
            "  list [options]    list cloud tasks\n"
            "  get [options] <id>  show one cloud task\n"
            "  help [command]    display help for command\n"
        ),
        send=(
            "Usage: grok cloud send [options]\n"
            "\n"
            "Start a cloud task\n"
            "\n"
            "Options:\n"
            "  -m, --message <text>  task message text\n"
            "  --model <model>       model to request\n"
            "  --format <format>     output format\n"
            "  -h, --help            display help for command\n"
        ),
        get=(
            "Usage: grok cloud get [options] <id>\n"
            "\n"
            "Show one cloud task\n"
            "\n"
            "Options:\n"
            "  --format <format>  output format\n"
            "  -h, --help         display help for command\n"
        ),
        list_help=(
            "Usage: grok cloud list [options]\n"
            "\n"
            "List cloud tasks\n"
            "\n"
            "Options:\n"
            "  --limit <n>          maximum tasks to show\n"
            "  --status <status>    filter by task status\n"
            "  --format <format>    output format\n"
            "  -h, --help           display help for command\n"
        ),
    )


def _has_control_character(text: str) -> bool:
    return any((ord(ch) < 0x20 and ch not in "\n\t") or 0x7F <= ord(ch) <= 0x9F for ch in text)


def parse_help(text: object, command: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]] | None:
    """Return the allowlisted ``(subcommands, flags, value_flags)`` one help text declares, or ``None`` if not understood."""
    allowed_flags = _FLAG_ALLOWLISTS.get(command)
    if allowed_flags is None or not isinstance(text, str):
        return None
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None
    if size > MAX_HELP_BYTES or _has_control_character(text):
        return None
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    if not lines or len(lines) > MAX_HELP_LINES:
        return None

    usage = _USAGE_PATTERN.match(lines[0])
    if usage is None or usage.group("command") != (None if command == "cloud" else command):
        return None
    required_section = "Commands:" if command == "cloud" else "Options:"

    seen_sections: set[str] = set()
    subcommands: set[str] = set()
    flags: set[str] = set()
    value_flags: set[str] = set()
    section: str | None = None
    row_indent: str | None = None
    rows_described: bool | None = None
    for line in lines[1:]:
        if not line.strip():
            section = None
            continue
        body = line.lstrip(" \t")
        indent = line[: len(line) - len(body)]
        if not indent:
            if _USAGE_HEADER_PATTERN.match(body):
                return None
            section = None
            if body in _SECTIONS:
                if body in seen_sections or (body == "Commands:" and command != "cloud"):
                    return None
                seen_sections.add(body)
                section = body
                row_indent = None
                rows_described = None
            continue
        if section is None:
            return None
        if row_indent is None:
            row_indent = indent
        if indent != row_indent:
            return None
        row = (_OPTION_ROW_PATTERN if section == "Options:" else _COMMAND_ROW_PATTERN).match(body)
        if row is None:
            return None
        # A bare row beside described rows may be a wrapped description, so it cannot count as declared.
        described = row.group("description") is not None
        if rows_described is None:
            rows_described = described
        if described != rows_described:
            return None
        names = ("short", "long") if section == "Options:" else ("cmd",)
        tokens = [row[name] for name in names if row[name] is not None]
        target = flags if section == "Options:" else subcommands
        for token in tokens:
            if token in target:
                return None
            target.add(token)
            if section == "Options:" and (row["arg"] or "").startswith("<"):
                value_flags.add(token)

    if required_section not in seen_sections:
        return None
    return (
        frozenset(subcommands) & CLOUD_SUBCOMMANDS,
        frozenset(flags) & allowed_flags,
        frozenset(value_flags) & allowed_flags,
    )


def capability_matrix(help: HelpFixtures) -> CapabilityMatrix | None:
    cloud = parse_help(help.cloud, "cloud")
    send = parse_help(help.send, "send")
    get = parse_help(help.get, "get")
    list_help = parse_help(help.list_help, "list")
    if cloud is None or send is None or get is None or list_help is None:
        return None
    return CapabilityMatrix(
        subcommands=cloud[0],
        send_flags=send[1],
        get_flags=get[1],
        list_flags=list_help[1],
        send_value_flags=send[2],
        get_value_flags=get[2],
        list_value_flags=list_help[2],
    )


def _model_supported(request: CommandRequest) -> bool:
    model = request.pin.model
    if not isinstance(model, str) or _GROK_PIN_RE.fullmatch(model) is None:
        return False
    # Set operators raise on a plain str, where `in` would match a substring.
    return not set(re.split(r"[^a-z0-9]+", model)) & _UNRESOLVED_SEGMENTS and {model} <= request.approved_models


def evaluate_contract(help: HelpFixtures, request: CommandRequest) -> ContractDecision:
    matrix = capability_matrix(help)
    reasons: set[str] = set()
    pinned = {name: value for name in SUPPORTED_CLI_PARAMS if (value := getattr(request.pin, name)) is not None}
    unsupported_params = {
        name for name, value in pinned.items() if not isinstance(value, str) or _PARAM_VALUE_RE.fullmatch(value) is None
    }
    rejected: frozenset[str] = frozenset()

    if matrix is None:
        reasons.add("ambiguous-help")
    else:
        pinned_flags = {f"--{name}" for name in pinned}
        rejected = (
            (request.requested_send_flags - matrix.send_flags)
            | (pinned_flags - matrix.send_value_flags)
            | (request.requested_list_flags - matrix.list_flags)
        )
        unsupported_params |= {name for name in pinned if f"--{name}" not in matrix.send_value_flags}
        if rejected:
            reasons.add("incompatible-requested-flags")
        if not _REQUIRED_SUBCOMMANDS <= matrix.subcommands:
            reasons.add("missing-required-subcommand")
        if not (
            _REQUIRED_SEND_FLAGS <= matrix.send_value_flags
            and "--format" in matrix.get_value_flags
            and "--format" in matrix.list_value_flags
        ):
            reasons.add("missing-required-flags")
        if not matrix.private_input_channel:
            reasons.add("unproved-private-input")
        if not matrix.complete_paging:
            reasons.add("unsupported-paging")
        if not matrix.stop_subcommand:
            reasons.add("missing-unattended-stop")

    if unsupported_params or not _model_supported(request):
        reasons.add("unsupported-pin-or-param")
    return ContractDecision(
        reasons=tuple(sorted(reasons)),
        rejected_flags=tuple(sorted(rejected & _REQUESTABLE_FLAGS)),
        unsupported_params=tuple(sorted(unsupported_params)),
        matrix=matrix,
    )
