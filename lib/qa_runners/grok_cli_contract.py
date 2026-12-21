from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal, TypeGuard

from lib.qa_runners.grok_cli_plan import SUPPORTED_CLI_PARAMS, Gate, LaunchPlan, PinRequest, Refusal

MAX_HELP_BYTES = 16384
MAX_HELP_LINES = 256
PINNED_CLI_VERSION = "2.0.25"
SYNTHETIC_COMPATIBLE_CLI_VERSION = "0.0.0-synthetic"

CLOUD_SUBCOMMANDS: frozenset[str] = frozenset({"send", "get", "list", "stop", "cancel"})
SEND_FLAGS: frozenset[str] = frozenset(
    {"--message", "--model", "--format", "--effort", "--speed", "--stdin", "--environment"}
)
GET_FLAGS: frozenset[str] = frozenset({"--format"})
LIST_FLAGS: frozenset[str] = frozenset({"--limit", "--status", "--format", "--cursor"})

PRIVATE_DELIVERY_METHODS: frozenset[str] = frozenset({"stdin-isolation-probe"})
REMOTE_TERMINAL_METHODS: frozenset[str] = frozenset({"remote-terminal-state-probe"})
SAFE_REPLY_METHODS: frozenset[str] = frozenset({"structured-format-schema-probe"})
PAGING_METHODS: frozenset[str] = frozenset({"cursor-exhaustion-probe"})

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
        "incomplete-proof",
        "missing-required-flags",
        "missing-required-subcommand",
        "missing-unattended-stop",
        "unproved-private-input",
        "unproved-remote-terminal-confirmation",
        "unproved-safe-reply-interpretation",
        "unsupported-paging",
        "unsupported-pin-or-param",
        "unverified-release",
    }
)
ABSENCE_REASONS: frozenset[str] = frozenset(
    {
        "contract-not-compatible",
        "filtered-listing",
        "invalid-decision",
        "invalid-listing",
        "limited-listing",
        "non-exhausted-listing",
        "truncated-listing",
        "unpaged-listing",
        "unsupported-paging",
    }
)
_CONTRACT_STATUSES: frozenset[str] = frozenset({"compatible", "incompatible", "unverified"})
CONSUMER_REASONS: frozenset[str] = KNOWN_REASONS | frozenset(
    {
        "contract-not-compatible",
        "duplicate-check-unproved",
        "invalid-decision",
        "invalid-launch-plan",
        "missing-expected-pin",
        "missing-launch-plan",
        "missing-runtime-proofs",
        "plan-pin-mismatch",
        "plan-refused",
        "stop-unproved",
    }
)
_UNVERIFIED_REASONS: frozenset[str] = frozenset({"ambiguous-help", "incomplete-proof", "unverified-release"})
_REQUESTABLE_FLAGS = SEND_FLAGS | LIST_FLAGS
_REQUIRED_SUBCOMMANDS = frozenset({"send", "get", "list"})
_REQUIRED_SEND_FLAGS = frozenset({"--message", "--model", "--format"})

# Copies of the grok_cli_plan pin rules: lib/ may not add private cross-module imports.
_GROK_PIN_RE = re.compile(r"\Agrok-[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_PARAM_VALUE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_CLI_VERSION_RE = re.compile(r"\A[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9][A-Za-z0-9._-]{0,31})?\Z")
_UNRESOLVED_SEGMENTS = frozenset({"auto", "default", "latest", "unknown"})


@dataclass(frozen=True)
class HelpFixtures:
    cli_version: str
    cloud: str
    send: str
    get: str
    list_help: str


@dataclass(frozen=True)
class PrivateDeliveryEvidence:
    cli_version: str
    verified: bool
    method: str
    flag: str = "--stdin"
    dash_message_parsed: bool = False


@dataclass(frozen=True)
class RemoteTerminalEvidence:
    cli_version: str
    verified: bool
    method: str
    stop_subcommand: str


@dataclass(frozen=True)
class SafeReplyEvidence:
    cli_version: str
    verified: bool
    method: str
    format_flag: str = "--format"


@dataclass(frozen=True)
class PagingEvidence:
    cli_version: str
    verified: bool
    method: str
    cursor_flag: str = "--cursor"


@dataclass(frozen=True)
class CapabilityEvidence:
    cli_version: str
    private_delivery: PrivateDeliveryEvidence | None = None
    remote_terminal_confirmation: RemoteTerminalEvidence | None = None
    safe_reply_interpretation: SafeReplyEvidence | None = None
    paging: PagingEvidence | None = None


_EVIDENCE_SLOTS: tuple[tuple[str, type[Any]], ...] = (
    ("private_delivery", PrivateDeliveryEvidence),
    ("remote_terminal_confirmation", RemoteTerminalEvidence),
    ("safe_reply_interpretation", SafeReplyEvidence),
    ("paging", PagingEvidence),
)
_EVIDENCE_RECORD_TYPES = tuple(record_type for _, record_type in _EVIDENCE_SLOTS)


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

    def __post_init__(self) -> None:
        for name, allowed in (
            ("subcommands", CLOUD_SUBCOMMANDS),
            ("send_flags", SEND_FLAGS),
            ("get_flags", GET_FLAGS),
            ("list_flags", LIST_FLAGS),
            ("send_value_flags", SEND_FLAGS),
            ("get_value_flags", GET_FLAGS),
            ("list_value_flags", LIST_FLAGS),
        ):
            values = getattr(self, name)
            if (
                type(values) is not frozenset
                or not all(type(item) is str for item in values)
                or not (values <= allowed)
            ):
                raise ValueError(f"{name} must be a frozenset of closed-vocabulary strings")
        for value_name, flag_name in (
            ("send_value_flags", "send_flags"),
            ("get_value_flags", "get_flags"),
            ("list_value_flags", "list_flags"),
        ):
            if not (getattr(self, value_name) <= getattr(self, flag_name)):
                raise ValueError(f"{value_name} must be a subset of {flag_name}")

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
        if self.matrix is not None and not isinstance(self.matrix, CapabilityMatrix):
            raise ValueError("matrix must be a CapabilityMatrix or None")
        for name, allowed in (
            ("reasons", KNOWN_REASONS),
            ("rejected_flags", _REQUESTABLE_FLAGS),
            ("unsupported_params", SUPPORTED_CLI_PARAMS),
        ):
            values = getattr(self, name)
            if (
                type(values) is not tuple
                or not all(type(item) is str for item in values)
                or tuple(sorted(set(values))) != values
                or not (set(values) <= allowed)
            ):
                raise ValueError(f"{name} holds a value outside the closed vocabulary")

    @property
    def status(self) -> Literal["compatible", "incompatible", "unverified"]:
        if self.matrix is None or bool(set(self.reasons) & _UNVERIFIED_REASONS):
            return "unverified"
        return "incompatible" if self.reasons else "compatible"


def grok_cli_2_0_25_help() -> HelpFixtures:
    """Synthetic help modelling only the publisher-pinned 2.0.25 surface, not captured CLI output."""
    return HelpFixtures(
        cli_version=PINNED_CLI_VERSION,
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


@dataclass(frozen=True)
class SyntheticCompatibleInputs:
    help: HelpFixtures
    request: CommandRequest
    evidence: CapabilityEvidence
    expected_cli_version: str


def synthetic_compatible_contract_inputs(
    *, approved_model: str = "grok-4.7", pin: PinRequest | None = None, stop_subcommand: str = "stop"
) -> SyntheticCompatibleInputs:
    """Build offline inputs for a hypothetical release. No CLI output or probes were captured."""
    if type(stop_subcommand) is not str or stop_subcommand not in _STOP_SUBCOMMANDS:
        raise ValueError("stop subcommand must be stop or cancel")
    version = SYNTHETIC_COMPATIBLE_CLI_VERSION
    base = grok_cli_2_0_25_help()
    return SyntheticCompatibleInputs(
        help=replace(
            base,
            cli_version=version,
            cloud=base.cloud + f"  {stop_subcommand} <id>  end a cloud task\n",
            send=base.send + (
                "  --stdin           read message from stdin\n"
                "  --effort <level>  reasoning effort\n"
                "  --speed <speed>   response speed\n"
            ),
            list_help=base.list_help + "  --cursor <cursor>    next page\n",
        ),
        request=CommandRequest(
            pin=PinRequest(approved_model) if pin is None else pin,
            approved_models=frozenset({approved_model}),
        ),
        evidence=CapabilityEvidence(
            cli_version=version,
            private_delivery=PrivateDeliveryEvidence(version, True, "stdin-isolation-probe"),
            remote_terminal_confirmation=RemoteTerminalEvidence(
                version, True, "remote-terminal-state-probe", stop_subcommand
            ),
            safe_reply_interpretation=SafeReplyEvidence(version, True, "structured-format-schema-probe"),
            paging=PagingEvidence(version, True, "cursor-exhaustion-probe"),
        ),
        expected_cli_version=version,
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
    sections_with_rows: set[str] = set()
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
        sections_with_rows.add(section)
        names = ("short", "long") if section == "Options:" else ("cmd",)
        tokens = [row[name] for name in names if row[name] is not None]
        target = flags if section == "Options:" else subcommands
        for token in tokens:
            if token in target:
                return None
            target.add(token)
            if section == "Options:" and (row["arg"] or "").startswith("<"):
                value_flags.add(token)

    if required_section not in seen_sections or not (seen_sections <= sections_with_rows):
        return None
    return (
        frozenset(subcommands) & CLOUD_SUBCOMMANDS,
        frozenset(flags) & allowed_flags,
        frozenset(value_flags) & allowed_flags,
    )


def capability_matrix(help: HelpFixtures) -> CapabilityMatrix | None:
    if not isinstance(help, HelpFixtures):
        return None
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


def _valid_cli_version(version: object) -> bool:
    if type(version) is not str or len(version) > 64 or _CLI_VERSION_RE.fullmatch(version) is None:
        return False
    return not (set(re.split(r"[^a-z0-9]+", version.lower())) & _UNRESOLVED_SEGMENTS)


def _version_matches(version: object, help_version: str, help_version_valid: bool) -> bool:
    return help_version_valid and _valid_cli_version(version) and version == help_version


def verify_capability_evidence(
    help: HelpFixtures,
    matrix: CapabilityMatrix | None,
    evidence: CapabilityEvidence | None,
    *,
    expected_cli_version: str | None = None,
) -> tuple[str, ...]:
    reasons: set[str] = set()
    if not isinstance(help, HelpFixtures):
        return ("ambiguous-help",)
    if not isinstance(matrix, CapabilityMatrix):
        reasons.add("ambiguous-help")

    help_version = help.cli_version
    help_version_valid = _valid_cli_version(help_version)
    is_pinned = help_version_valid and help_version == PINNED_CLI_VERSION
    if not help_version_valid:
        reasons.add("unverified-release")
    if expected_cli_version is not None and not _version_matches(
        expected_cli_version, help_version, help_version_valid
    ):
        reasons.add("unverified-release")

    valid_evidence: CapabilityEvidence | None = None
    if evidence is None:
        if not is_pinned:
            reasons.add("unverified-release")
    elif type(evidence) is CapabilityEvidence:
        valid_evidence = evidence
        if not _version_matches(evidence.cli_version, help_version, help_version_valid):
            reasons.add("unverified-release")
        has_typed_slot = False
        for slot, expected_type in _EVIDENCE_SLOTS:
            sub = getattr(evidence, slot)
            if type(sub) is expected_type:
                has_typed_slot = True
            if type(sub) in _EVIDENCE_RECORD_TYPES and not _version_matches(
                sub.cli_version, help_version, help_version_valid
            ):
                reasons.add("unverified-release")
        if not is_pinned and not has_typed_slot:
            reasons.add("unverified-release")
    else:
        reasons.add("incomplete-proof")
        if not is_pinned:
            reasons.add("unverified-release")

    if not isinstance(matrix, CapabilityMatrix):
        return tuple(sorted(reasons))

    safe_reply_declared = (
        "--format" in matrix.send_value_flags
        and "--format" in matrix.get_value_flags
        and "--format" in matrix.list_value_flags
    )
    stop_allowed = _STOP_SUBCOMMANDS & matrix.subcommands
    private_target: Callable[[Any], bool] = (
        lambda r: type(r.flag) is str and r.flag == "--stdin" and r.dash_message_parsed is False
    )
    format_target: Callable[[Any], bool] = lambda r: type(r.format_flag) is str and r.format_flag == "--format"
    cursor_target: Callable[[Any], bool] = lambda r: type(r.cursor_flag) is str and r.cursor_flag == "--cursor"
    checks: tuple[
        tuple[bool, object, type[Any], frozenset[str], Callable[[Any], bool], Callable[[Any], bool], str], ...
    ] = (
        (
            matrix.private_input_channel,
            None if valid_evidence is None else valid_evidence.private_delivery,
            PrivateDeliveryEvidence,
            PRIVATE_DELIVERY_METHODS,
            private_target,
            private_target,
            "unproved-private-input",
        ),
        (
            matrix.stop_subcommand,
            None if valid_evidence is None else valid_evidence.remote_terminal_confirmation,
            RemoteTerminalEvidence,
            REMOTE_TERMINAL_METHODS,
            lambda r: type(r.stop_subcommand) is str and r.stop_subcommand in stop_allowed,
            lambda r: type(r.stop_subcommand) is str and r.stop_subcommand in _STOP_SUBCOMMANDS,
            "unproved-remote-terminal-confirmation",
        ),
        (
            safe_reply_declared,
            None if valid_evidence is None else valid_evidence.safe_reply_interpretation,
            SafeReplyEvidence,
            SAFE_REPLY_METHODS,
            format_target,
            format_target,
            "unproved-safe-reply-interpretation",
        ),
        (
            matrix.complete_paging,
            None if valid_evidence is None else valid_evidence.paging,
            PagingEvidence,
            PAGING_METHODS,
            cursor_target,
            cursor_target,
            "unsupported-paging",
        ),
    )
    valid_probes = 0
    for declared, record, record_type, methods, positive_matches, negative_matches, token in checks:
        if declared:
            strong = (
                type(record) is record_type
                and _version_matches(record.cli_version, help_version, help_version_valid)
                and record.verified is True
                and type(record.method) is str
                and record.method in methods
                and positive_matches(record)
            )
            if strong:
                valid_probes += 1
            else:
                reasons.add("incomplete-proof")
                reasons.add(token)
        elif record is not None:
            consistent_negative = (
                type(record) is record_type
                and _version_matches(record.cli_version, help_version, help_version_valid)
                and record.verified is False
                and type(record.method) is str
                and record.method in methods
                and negative_matches(record)
            )
            if consistent_negative:
                valid_probes += 1
            else:
                reasons.add("incomplete-proof")
                reasons.add(token)

    if not is_pinned and valid_probes == 0:
        reasons.add("unverified-release")

    return tuple(sorted(reasons))


def _valid_pin_model(model: object) -> TypeGuard[str]:
    if type(model) is not str or _GROK_PIN_RE.fullmatch(model) is None:
        return False
    return not (set(re.split(r"[^a-z0-9]+", model)) & _UNRESOLVED_SEGMENTS)


def _model_supported(request: CommandRequest) -> bool:
    model = request.pin.model
    # Set operators raise on a plain str, where `in` would match a substring.
    return _valid_pin_model(model) and {model} <= request.approved_models


def _validated_pin_params(
    matrix: CapabilityMatrix | None, pin: object
) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    if type(pin) is not PinRequest or not _valid_pin_model(pin.model):
        return None
    params: list[tuple[str, str]] = []
    for name in sorted(SUPPORTED_CLI_PARAMS):
        val = getattr(pin, name)
        if val is None:
            continue
        if type(val) is not str or _PARAM_VALUE_RE.fullmatch(val) is None:
            return None
        if matrix is not None and f"--{name}" not in matrix.send_value_flags:
            return None
        params.append((name, val))
    return pin.model, tuple(params)


def _exact_model_params_match(actual: object, expected: tuple[tuple[str, str], ...]) -> bool:
    if type(actual) is not tuple or len(actual) != len(expected):
        return False
    for pair, expected_pair in zip(actual, expected):
        if (
            type(pair) is not tuple
            or len(pair) != 2
            or type(pair[0]) is not str
            or type(pair[1]) is not str
            or pair != expected_pair
        ):
            return False
    return True


def evaluate_contract(
    help: HelpFixtures,
    request: CommandRequest,
    evidence: CapabilityEvidence | None = None,
    *,
    expected_cli_version: str | None = None,
) -> ContractDecision:
    matrix = capability_matrix(help)
    reasons: set[str] = set()
    pinned = {name: value for name in SUPPORTED_CLI_PARAMS if (value := getattr(request.pin, name)) is not None}
    unsupported_params = {
        name for name, value in pinned.items() if not isinstance(value, str) or _PARAM_VALUE_RE.fullmatch(value) is None
    }
    rejected: frozenset[str] = frozenset()

    if matrix is not None:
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

    reasons.update(verify_capability_evidence(help, matrix, evidence, expected_cli_version=expected_cli_version))

    if unsupported_params or not _model_supported(request):
        reasons.add("unsupported-pin-or-param")
    return ContractDecision(
        reasons=tuple(sorted(reasons)),
        rejected_flags=tuple(sorted(rejected & _REQUESTABLE_FLAGS)),
        unsupported_params=tuple(sorted(unsupported_params)),
        matrix=matrix,
    )


@dataclass(frozen=True)
class ListingObservation:
    limit: object = None
    status_filter: object = None
    truncated: object = True
    paged: object = False
    exhausted: object = False


@dataclass(frozen=True)
class AbsenceDecision:
    proves_absence: bool
    reasons: tuple[str, ...]
    launch_authorized: Literal[False] = False

    def __post_init__(self) -> None:
        if self.launch_authorized is not False:
            raise ValueError("an absence decision cannot authorize a launch")
        if (
            type(self.reasons) is not tuple
            or not all(type(reason) is str and reason in ABSENCE_REASONS for reason in self.reasons)
            or tuple(sorted(set(self.reasons))) != self.reasons
        ):
            raise ValueError("expected sorted, unique absence reasons from the closed vocabulary")
        if self.proves_absence is not (self.reasons == ()):
            raise ValueError("proves_absence must be true exactly when reasons are empty")


def listing_proves_absence(decision: object, listing: object) -> AbsenceDecision:
    """Check whether a listing the caller searched without a match covers every task."""
    reasons: set[str] = set()
    if type(decision) is not ContractDecision:
        reasons.add("invalid-decision")
    else:
        if decision.status != "compatible":
            reasons.add("contract-not-compatible")
        if decision.matrix is None or not decision.matrix.complete_paging:
            reasons.add("unsupported-paging")

    if type(listing) is not ListingObservation:
        reasons.add("invalid-listing")
    else:
        if listing.limit is not None:
            reasons.add("limited-listing")
        if listing.status_filter is not None:
            reasons.add("filtered-listing")
        if listing.truncated is not False:
            reasons.add("truncated-listing")
        if listing.paged is not True:
            reasons.add("unpaged-listing")
        if listing.exhausted is not True:
            reasons.add("non-exhausted-listing")

    return AbsenceDecision(proves_absence=not reasons, reasons=tuple(sorted(reasons)))


@dataclass(frozen=True)
class WorkerRuntimeProofs:
    no_duplicate: object = None
    stop_ready: object = False


@dataclass(frozen=True)
class WorkerConsumerDecision:
    ready_for_launch_gate: bool
    contract_status: Literal["compatible", "incompatible", "unverified"]
    reasons: tuple[str, ...]
    launch_authorized: Literal[False] = False

    def __post_init__(self) -> None:
        if self.launch_authorized is not False:
            raise ValueError("a worker consumer decision cannot authorize a launch")
        if type(self.ready_for_launch_gate) is not bool:
            raise ValueError("ready_for_launch_gate must be a bool")
        if type(self.contract_status) is not str or self.contract_status not in _CONTRACT_STATUSES:
            raise ValueError("contract_status must be in the closed contract status vocabulary")
        if (
            type(self.reasons) is not tuple
            or not all(type(reason) is str and reason in CONSUMER_REASONS for reason in self.reasons)
            or tuple(sorted(set(self.reasons))) != self.reasons
        ):
            raise ValueError("expected sorted, unique consumer reasons from the closed vocabulary")
        if self.ready_for_launch_gate is not (self.reasons == ()):
            raise ValueError("ready_for_launch_gate must be true exactly when reasons are empty")
        if self.ready_for_launch_gate and self.contract_status != "compatible":
            raise ValueError("ready_for_launch_gate requires a compatible contract")


def contract_plan_gate(decision: object, *, verified_pin: object) -> Gate:
    """Return a plan post-gate verifying compatibility and pin binding.

    Callers must pass the same PinRequest evaluated by evaluate_contract().
    """

    def _gate(launch_plan: LaunchPlan) -> Refusal | None:
        if type(decision) is not ContractDecision or decision.status != "compatible" or decision.matrix is None:
            return Refusal("contract-not-compatible", "contract")
        if type(launch_plan) is not LaunchPlan or not (
            hasattr(launch_plan.lane, "model") and hasattr(launch_plan.lane, "model_params")
        ):
            return Refusal("invalid-launch-plan", "plan")
        expected = _validated_pin_params(decision.matrix, verified_pin)
        if expected is None:
            bad_model = type(verified_pin) is not PinRequest or not _valid_pin_model(verified_pin.model)
            return Refusal("contract-pin-mismatch", "model" if bad_model else "model_params")
        expected_model, expected_params = expected
        lane = launch_plan.lane
        if type(lane.model) is not str or lane.model != expected_model:
            return Refusal("contract-pin-mismatch", "model")
        if not _exact_model_params_match(lane.model_params, expected_params):
            return Refusal("contract-pin-mismatch", "model_params")
        return None

    return _gate


def consume_contract_decision(
    decision: object,
    *,
    plan_result: object = None,
    runtime_proofs: object = None,
    expected_pin: object = None,
) -> WorkerConsumerDecision:
    """Gate entry to the worker launch gate using a contract decision, LaunchPlan, and runtime proofs.

    Callers must pass the same PinRequest evaluated by evaluate_contract() as expected_pin.
    """
    reasons: set[str] = set()

    if type(decision) is not ContractDecision:
        contract_status: Literal["compatible", "incompatible", "unverified"] = "unverified"
        matrix: CapabilityMatrix | None = None
        reasons.add("invalid-decision")
    else:
        contract_status = decision.status
        matrix = decision.matrix
        if contract_status != "compatible":
            reasons.add("contract-not-compatible")
            reasons.update(decision.reasons)

    if plan_result is None:
        reasons.add("missing-launch-plan")
    elif type(plan_result) is Refusal:
        reasons.add("plan-refused")
    elif type(plan_result) is not LaunchPlan or not (
        hasattr(plan_result.lane, "model") and hasattr(plan_result.lane, "model_params")
    ):
        reasons.add("invalid-launch-plan")
    elif expected_pin is None:
        reasons.add("missing-expected-pin")
    else:
        expected = _validated_pin_params(matrix, expected_pin)
        if (
            expected is None
            or type(plan_result.lane.model) is not str
            or plan_result.lane.model != expected[0]
            or not _exact_model_params_match(plan_result.lane.model_params, expected[1])
        ):
            reasons.add("plan-pin-mismatch")

    if type(runtime_proofs) is not WorkerRuntimeProofs:
        reasons.add("missing-runtime-proofs")
    else:
        if (
            type(runtime_proofs.no_duplicate) is not AbsenceDecision
            or runtime_proofs.no_duplicate.proves_absence is not True
        ):
            reasons.add("duplicate-check-unproved")
        if runtime_proofs.stop_ready is not True:
            reasons.add("stop-unproved")

    return WorkerConsumerDecision(
        ready_for_launch_gate=not reasons and contract_status == "compatible",
        contract_status=contract_status,
        reasons=tuple(sorted(reasons)),
    )
