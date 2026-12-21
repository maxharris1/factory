from __future__ import annotations

import re
from dataclasses import dataclass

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
_OPTION_ROW_PATTERN = re.compile(rf"^(?:(?P<short>-[A-Za-z]), )?(?P<long>--[a-z][a-z0-9-]*)(?: {_ARG})?{_DESCRIPTION}$")
_COMMAND_ROW_PATTERN = re.compile(rf"^(?P<cmd>[a-z][a-z0-9_-]*)(?: {_ARG})*{_DESCRIPTION}$")
_SECTIONS = frozenset({"Options:", "Commands:"})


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

    @property
    def stop_subcommand(self) -> bool:
        return bool(self.subcommands & _STOP_SUBCOMMANDS)

    @property
    def private_input_channel(self) -> bool:
        return "--stdin" in self.send_flags

    @property
    def complete_paging(self) -> bool:
        return "--cursor" in self.list_flags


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


def parse_help(text: object, command: str) -> tuple[frozenset[str], frozenset[str]] | None:
    """Return the allowlisted ``(subcommands, flags)`` declared by one help text, or ``None`` if it is not understood."""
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

    if required_section not in seen_sections:
        return None
    return frozenset(subcommands) & CLOUD_SUBCOMMANDS, frozenset(flags) & allowed_flags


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
    )
