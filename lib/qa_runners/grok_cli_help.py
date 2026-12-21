from __future__ import annotations

import re
from dataclasses import dataclass

from lib.qa_runners.grok_cli_contract import (
    MAX_HELP_BYTES,
    MAX_HELP_LINES,
    CapabilityMatrix,
    HelpFixtures,
    capability_matrix,
)

_ARG = r"(?:<[^<>\s]+>|\[[^\[\]\s]+\])"
_SAME_LINE_DESCRIPTION = r"(?: {2,}|\t)(?P<description>\S.*)"
_LEGACY_USAGE_PREFIX = re.compile(r"^Usage: grok cloud(?: |$)")
_USAGE_HEADER_PATTERN = re.compile(r"^usage\s*:", re.IGNORECASE)
_CLAP_USAGE_LINES = {
    "cloud": "Usage: grok cloud [OPTIONS] <COMMAND>",
    "send": "Usage: grok cloud send [OPTIONS]",
    "get": "Usage: grok cloud get [OPTIONS] <ID>",
    "list": "Usage: grok cloud list [OPTIONS]",
}
_CLAP_SECTIONS = frozenset({"Commands:", "Arguments:", "Options:", "Global Options:"})
_CLAP_OPTION_ROW_PATTERN = re.compile(
    rf"^(?:(?P<short>-[A-Za-z]), )?(?P<long>--[a-z][a-z0-9-]*)(?P<arg> {_ARG})?(?:{_SAME_LINE_DESCRIPTION})?$"
)
_CLAP_COMMAND_ROW_PATTERN = re.compile(rf"^(?P<cmd>[a-z][a-z0-9_-]*){_SAME_LINE_DESCRIPTION}$")
_CLAP_ARGUMENT_ROW_PATTERN = re.compile(rf"^(?P<arg><[A-Z][A-Z0-9_-]*>)(?:{_SAME_LINE_DESCRIPTION})?$")
_LEGACY_USAGE_LINES: dict[str, str] = {
    "cloud": "Usage: grok cloud [options]",
    "send": "Usage: grok cloud send [options]",
    "get": "Usage: grok cloud get [options] <id>",
    "list": "Usage: grok cloud list [options]",
}


def _has_control_character(text: str) -> bool:
    return any((ord(ch) < 0x20 and ch not in "\n\t") or 0x7F <= ord(ch) <= 0x9F for ch in text)


def _raw_lines(text: str) -> list[str] | None:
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
    return lines


def _split_spaces(line: str) -> tuple[int, str] | None:
    body = line.lstrip(" ")
    indent = len(line) - len(body)
    if indent == 0 or not body or body[0] == "\t":
        return None
    return indent, body


def _trim_section_lines(section_lines: list[str]) -> list[str] | None:
    trimmed = list(section_lines)
    while trimmed and not trimmed[-1].strip():
        trimmed.pop()
    if not trimmed or not trimmed[0].strip():
        return None
    return trimmed


@dataclass
class _DescriptionTracker:
    pending: bool = False
    section_indent: int | None = None
    row_indent: int = 0

    def start_row(self, line: str, match: re.Match[str]) -> None:
        description = match.group("description")
        self.pending = description is None
        if description is not None:
            column = len(line.removesuffix(description).expandtabs())
            self.row_indent = max(column, self.section_indent or 0)

    def accept_line(self, indent: int) -> bool:
        if self.pending:
            if self.section_indent is None:
                self.section_indent = indent
            elif indent != self.section_indent:
                return False
            self.row_indent = indent
            self.pending = False
            return True
        return indent >= self.row_indent


def _parse_commands_section(section_lines: list[str]) -> list[str] | None:
    lines = _trim_section_lines(section_lines)
    if lines is None:
        return None
    first = _split_spaces(lines[0])
    if first is None:
        return None
    row_indent = first[0]
    commands: list[str] = []
    desc = _DescriptionTracker()
    for line in lines:
        if not line.strip():
            continue
        split = _split_spaces(line)
        if split is None:
            return None
        indent, body = split
        if indent < row_indent:
            return None
        if indent == row_indent:
            match = _CLAP_COMMAND_ROW_PATTERN.match(body)
            if match is None:
                return None
            commands.append(match.group("cmd"))
            desc.start_row(line, match)
            continue
        if not desc.accept_line(indent):
            return None
    return commands


def _parse_arguments_section(section_lines: list[str]) -> set[str] | None:
    lines = _trim_section_lines(section_lines)
    if lines is None:
        return None
    first = _split_spaces(lines[0])
    if first is None:
        return None
    row_indent = first[0]
    seen_args: set[str] = set()
    desc = _DescriptionTracker()
    for line in lines:
        if not line.strip():
            if desc.pending:
                return None
            continue
        split = _split_spaces(line)
        if split is None:
            return None
        indent, body = split
        if indent < row_indent:
            return None
        if indent == row_indent:
            if desc.pending:
                return None
            match = _CLAP_ARGUMENT_ROW_PATTERN.match(body)
            if match is None:
                return None
            arg = match.group("arg")
            if arg in seen_args:
                return None
            seen_args.add(arg)
            desc.start_row(line, match)
            continue
        if not desc.accept_line(indent):
            return None
    return None if desc.pending else seen_args


def _parse_options_section(section_lines: list[str]) -> list[tuple[str | None, str, str]] | None:
    lines = _trim_section_lines(section_lines)
    if lines is None:
        return None
    first_split = _split_spaces(lines[0])
    if first_split is None:
        return None
    first_indent, first_body = first_split
    first_match = _CLAP_OPTION_ROW_PATTERN.match(first_body)
    if first_match is None:
        return None

    long_indent = first_indent + 4 if first_match.group("short") is not None else first_indent
    options: list[tuple[str | None, str, str]] = [
        (first_match.group("short"), first_match.group("long"), first_match.group("arg") or "")
    ]
    desc = _DescriptionTracker()
    desc.start_row(lines[0], first_match)

    for line in lines[1:]:
        if not line.strip():
            if desc.pending:
                return None
            continue
        split = _split_spaces(line)
        if split is None:
            return None
        indent, body = split
        if indent > long_indent:
            if not desc.accept_line(indent):
                return None
            continue

        if desc.pending:
            return None
        match = _CLAP_OPTION_ROW_PATTERN.match(body)
        if match is None:
            return None
        expected_indent = long_indent - 4 if match.group("short") is not None else long_indent
        if indent != expected_indent:
            return None
        options.append((match.group("short"), match.group("long"), match.group("arg") or ""))
        desc.start_row(line, match)

    if desc.pending:
        return None
    return options


def _normalize_clap_lines(lines: list[str], command: str) -> str | None:
    usage = _CLAP_USAGE_LINES.get(command)
    if usage is None or not lines:
        return None

    seen_desc = False
    prev_blank = False
    usage_index: int | None = None
    for index, line in enumerate(lines):
        if not line.strip():
            if not seen_desc:
                return None
            prev_blank = True
            continue
        if line[0] in " \t":
            return None
        if line == usage:
            if not (seen_desc and prev_blank):
                return None
            usage_index = index
            break
        if _USAGE_HEADER_PATTERN.match(line) or line in _CLAP_SECTIONS:
            return None
        seen_desc = True
        prev_blank = False

    if usage_index is None:
        return None

    seen_sections: set[str] = set()
    sections: list[tuple[str, list[str]]] = []
    current_header: str | None = None
    current_lines: list[str] = []
    for line in lines[usage_index + 1 :]:
        if not line.strip():
            if current_header is not None:
                current_lines.append(line)
            continue
        if line[0] not in " \t":
            if line not in _CLAP_SECTIONS or line in seen_sections:
                return None
            if line == "Commands:" and command != "cloud":
                return None
            if current_header is not None:
                sections.append((current_header, current_lines))
            seen_sections.add(line)
            current_header = line
            current_lines = []
            continue
        if current_header is None:
            return None
        current_lines.append(line)

    if current_header is not None:
        sections.append((current_header, current_lines))

    if "Options:" not in seen_sections or (command == "cloud" and "Commands:" not in seen_sections):
        return None

    commands: list[str] = []
    arguments: set[str] = set()
    options: list[tuple[str | None, str, str]] = []
    for header, section_lines in sections:
        if header == "Commands:":
            parsed_commands = _parse_commands_section(section_lines)
            if parsed_commands is None:
                return None
            commands.extend(parsed_commands)
        elif header == "Arguments:":
            # Linux 2.0.25 leaves the get ID description blank. The exact
            # synopsis and required Options section are still checked above.
            if command == "get" and _trim_section_lines(section_lines) == ["  <ID>"]:
                arguments = {"<ID>"}
                continue
            parsed_args = _parse_arguments_section(section_lines)
            if parsed_args is None:
                return None
            arguments = parsed_args
        else:
            parsed_options = _parse_options_section(section_lines)
            if parsed_options is None:
                return None
            options.extend(parsed_options)

    positional = set(usage.partition("[OPTIONS]")[2].split()) - {"<COMMAND>"}
    if arguments != positional:
        return None

    emitted = [_LEGACY_USAGE_LINES[command]]
    if commands:
        emitted.extend(["", "Commands:"])
        emitted.extend(f"  {cmd}  d" for cmd in commands)
    if options:
        emitted.extend(["", "Options:"])
        emitted.extend(
            f"  {short}, {long}{arg}  d" if short is not None else f"  {long}{arg}  d"
            for short, long, arg in options
        )
    return "\n".join(emitted) + "\n"


@dataclass(frozen=True)
class _Screen:
    layout: str
    text: str


def _normalize_screen(text: object, command: str) -> _Screen | None:
    if not isinstance(text, str):
        return None
    lines = _raw_lines(text)
    if lines is None:
        return None
    if _LEGACY_USAGE_PREFIX.match(lines[0]):
        return _Screen("legacy", text)
    if not text.endswith("\n"):
        return None
    normalized = _normalize_clap_lines(lines, command)
    return _Screen("clap", normalized) if normalized is not None else None


def capability_matrix_from_help(help: HelpFixtures) -> CapabilityMatrix | None:
    """Evaluate raw legacy or clap-formatted help screens against the bounded capability contract."""
    if not isinstance(help, HelpFixtures):
        return None
    if type(help.cli_version) is not str or help.cli_version != "2.0.25":
        return None
    cloud = _normalize_screen(help.cloud, "cloud")
    send = _normalize_screen(help.send, "send")
    get = _normalize_screen(help.get, "get")
    list_help = _normalize_screen(help.list_help, "list")
    if cloud is None or send is None or get is None or list_help is None:
        return None
    if not (cloud.layout == send.layout == get.layout == list_help.layout):
        return None
    return capability_matrix(
        HelpFixtures(
            cli_version=help.cli_version,
            cloud=cloud.text,
            send=send.text,
            get=get.text,
            list_help=list_help.text,
        )
    )
