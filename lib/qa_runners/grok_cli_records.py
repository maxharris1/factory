from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from typing import Literal

from lib.qa_runners.grok_cli_lifecycle import (
    AttributionState,
    RunState,
    ServedAttribution,
    _loads_strict_json,
    _publishable_model,
    _require_nonempty_token,
    _require_positive_int,
)

CLI_VERSION_2_0_25 = "2.0.25"
SUPPORTED_CLI_VERSIONS = frozenset({CLI_VERSION_2_0_25})
TERMINAL_STATUSES_2_0_25 = frozenset({"FINISHED"})
_TEXT_KEYS = ("bcId", "workflowId", "agentSessionId", "status")
_REQUIRED_KEYS = frozenset((*_TEXT_KEYS, "isArchived", "isKilled"))
_DecodeError = Literal["unsupported-cli-version", "oversize", "malformed", "no-remote-evidence"]


@dataclass(frozen=True)
class DecodeLimits:
    max_get_bytes: int = 65536
    max_list_bytes: int = 262144
    max_record_bytes: int = 32768
    max_list_records: int = 20

    def __post_init__(self) -> None:
        for limit in fields(self):
            _require_positive_int(getattr(self, limit.name), limit.name)


@dataclass(frozen=True)
class TrustedProfile:
    account: str = field(repr=False)
    environment_name: str = field(repr=False)
    requested_model: str | None = field(default=None, repr=False)
    requested_effort: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _require_nonempty_token(self.account, "account")
        _require_nonempty_token(self.environment_name, "environment_name")
        if self.requested_model is not None:
            _require_nonempty_token(self.requested_model, "requested_model")
        if self.requested_effort is not None:
            _require_nonempty_token(self.requested_effort, "requested_effort")


@dataclass(frozen=True)
class AttemptBinding:
    attempt_id: str = field(repr=False)
    bc_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    agent_session_id: str = field(repr=False)
    profile: TrustedProfile = field(repr=False)

    def __post_init__(self) -> None:
        _require_nonempty_token(self.attempt_id, "attempt_id")
        _require_nonempty_token(self.bc_id, "bc_id")
        _require_nonempty_token(self.workflow_id, "workflow_id")
        _require_nonempty_token(self.agent_session_id, "agent_session_id")
        if not isinstance(self.profile, TrustedProfile):
            raise ValueError("profile must be a TrustedProfile")


@dataclass(frozen=True)
class DecodedRecord:
    cli_version: str
    bc_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    agent_session_id: str = field(repr=False)
    status: str = field(repr=False)
    is_archived: bool
    is_killed: bool
    model_name: str | None = None


@dataclass(frozen=True)
class GetDecodeResult:
    ok: bool
    record: DecodedRecord | None = None
    error: _DecodeError | None = None


@dataclass(frozen=True)
class ListDecodeResult:
    ok: bool
    records: tuple[DecodedRecord, ...] = ()
    at_limit: bool = False
    error: _DecodeError | None = None


@dataclass(frozen=True)
class RecordAttribution:
    reported_model_name: str | None = None
    reported_model_name_status: AttributionState = "unknown"
    served: ServedAttribution = ServedAttribution()
    remote_account: str = "unknown"
    remote_effort: str = "unknown"
    remote_speed: str = "unknown"
    remote_environment: str = "unknown"


@dataclass(frozen=True)
class DownstreamClaims:
    qa_success: str = "unknown"
    cancellation: str = "unknown"
    billing: str = "unknown"
    lane_release_permitted: bool = False


@dataclass(frozen=True)
class RecordObservation:
    cli_version: str
    state: RunState
    reason: str
    terminal_observed: bool = False
    remote_status: str = "unknown"
    matched_attempt: bool = False
    absence_proven: bool = False
    list_records_seen: int = 0
    list_at_limit: bool = False
    attribution: RecordAttribution = RecordAttribution()
    claims: DownstreamClaims = DownstreamClaims()


def _parse_record(raw: str) -> DecodedRecord:
    row = _loads_strict_json(raw)
    if not isinstance(row, dict) or not _REQUIRED_KEYS.issubset(row):
        raise ValueError
    if {"runs", "next_cursor", "cursor"}.intersection(row):
        raise ValueError
    for key in _TEXT_KEYS:
        _require_nonempty_token(row[key], key)
    archived, killed = row["isArchived"], row["isKilled"]
    if not isinstance(archived, bool) or not isinstance(killed, bool):
        raise ValueError
    return DecodedRecord(
        CLI_VERSION_2_0_25, row["bcId"], row["workflowId"], row["agentSessionId"],
        row["status"], archived, killed, _publishable_model(row.get("modelName")),
    )


def _input_error(raw: str, cli_version: str, max_bytes: int) -> _DecodeError | None:
    if not isinstance(cli_version, str) or cli_version not in SUPPORTED_CLI_VERSIONS:
        return "unsupported-cli-version"
    if not isinstance(raw, str):
        return "malformed"
    try:
        if len(raw) > max_bytes or len(raw.encode()) > max_bytes:
            return "oversize"
    except UnicodeEncodeError:
        return "malformed"
    return None if raw.strip() else "no-remote-evidence"


def decode_get_record(raw: str, *, cli_version: str, limits: DecodeLimits = DecodeLimits()) -> GetDecodeResult:
    error = _input_error(raw, cli_version, limits.max_get_bytes)
    if error:
        return GetDecodeResult(False, error=error)
    try:
        return GetDecodeResult(True, _parse_record(raw))
    except (ValueError, RecursionError):
        return GetDecodeResult(False, error="malformed")


def decode_list_records(raw: str, *, cli_version: str, limits: DecodeLimits = DecodeLimits()) -> ListDecodeResult:
    error = _input_error(raw, cli_version, limits.max_list_bytes)
    if error:
        return ListDecodeResult(False, error=error)
    body = raw.removesuffix("\n")
    if body.count("\n") >= limits.max_list_records:
        return ListDecodeResult(False, error="oversize")
    lines = body.split("\n")
    if any(len(line.encode()) > limits.max_record_bytes for line in lines):
        return ListDecodeResult(False, error="oversize")
    try:
        records = tuple(_parse_record(line) for line in lines)
    except (ValueError, RecursionError):
        return ListDecodeResult(False, error="malformed")
    return ListDecodeResult(True, records, at_limit=len(records) == limits.max_list_records)


def _ids(run: AttemptBinding | DecodedRecord) -> tuple[str, str, str]:
    return run.bc_id, run.workflow_id, run.agent_session_id


def observe_records(
    binding: AttemptBinding | None,
    get_raw: str,
    list_raw: str,
    *,
    cli_version: str,
    limits: DecodeLimits = DecodeLimits(),
) -> RecordObservation:
    get = decode_get_record(get_raw, cli_version=cli_version, limits=limits)
    if get.error == "unsupported-cli-version":
        return RecordObservation("unknown", "unknown", get.error)
    if not isinstance(binding, AttemptBinding):
        return RecordObservation(cli_version, "unknown", "absent-binding")
    listing = decode_list_records(list_raw, cli_version=cli_version, limits=limits)
    obs = RecordObservation(
        cli_version, "unknown", get.error or listing.error or "not-listed",
        list_records_seen=len(listing.records), list_at_limit=listing.at_limit,
    )
    record = get.record
    if record is None or not listing.ok:
        return obs
    expected = _ids(binding)
    if _ids(record) != expected:
        return replace(obs, state="conflicting", reason="conflicting-identifiers")
    bound_ids = set(expected)
    listed = None
    for row in listing.records:
        ids = _ids(row)
        if ids == expected:
            if listed is not None:
                return replace(obs, state="conflicting", reason="ambiguous-match")
            listed = row
        elif not bound_ids.isdisjoint(ids):
            return replace(obs, state="conflicting", reason="conflicting-identifiers")
    if listed is None:
        return obs
    if record.status != listed.status:
        return replace(obs, reason="conflicting-status")
    if record.status not in TERMINAL_STATUSES_2_0_25:
        return replace(obs, reason="unrecognized-status")
    if record.is_archived or record.is_killed or listed.is_archived or listed.is_killed:
        return replace(obs, reason="contradictory-flags")

    attribution = RecordAttribution()
    if record.model_name != listed.model_name:
        attribution = RecordAttribution(reported_model_name_status="conflicting")
    elif record.model_name is not None:
        attribution = RecordAttribution(record.model_name, "observed")
    return replace(
        obs, state="ended", reason="matched-terminal", terminal_observed=True,
        remote_status=record.status, matched_attempt=True, attribution=attribution,
    )
