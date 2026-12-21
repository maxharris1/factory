from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
import json
from typing import Literal, TypeGuard

from lib.qa_runners.grok_cli_lifecycle import (
    AttributionState,
    RunState,
    ServedAttribution,
    _ATTRIBUTION_STATES,
    _parse_finite_float,
    _publishable_model,
    _reject_json_constant,
    _require_nonempty_token,
    _require_positive_int,
)

CLI_VERSION_2_0_25 = "2.0.25"
SUPPORTED_CLI_VERSIONS = frozenset({CLI_VERSION_2_0_25})
TERMINAL_STATUSES_2_0_25 = frozenset({"FINISHED"})
_TEXT_KEYS = ("bcId", "workflowId", "agentSessionId", "status")
_REQUIRED_KEYS = frozenset((*_TEXT_KEYS, "isArchived", "isKilled"))
_FORBIDDEN_WRAPPER_KEYS = frozenset(
    {
        "runs",
        "next_cursor",
        "cursor",
        "nextCursor",
        "page_token",
        "next_page_token",
        "pageToken",
        "nextPageToken",
    }
)
_DecodeError = Literal["unsupported-cli-version", "oversize", "duplicate-key", "malformed", "no-remote-evidence"]
_HARD_DECODE_ERRORS: tuple[_DecodeError, ...] = ("oversize", "duplicate-key", "malformed")
REASON_CODES: frozenset[str] = frozenset(
    {
        "matched-terminal",
        "absent-binding",
        "unsupported-cli-version",
        "oversize",
        "duplicate-key",
        "malformed",
        "no-remote-evidence",
        "not-listed",
        "list-incomplete",
        "conflicting-identifiers",
        "conflicting-status",
        "contradictory-flags",
        "ambiguous-match",
        "unrecognized-status",
    }
)


class _DuplicateKeyError(ValueError):
    pass


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateKeyError
        obj[key] = value
    return obj


def _loads_strict_json(raw: str) -> object:
    return json.loads(
        raw,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
        parse_float=_parse_finite_float,
    )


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
        _validate_profile(self)


@dataclass(frozen=True)
class AttemptBinding:
    attempt_id: str = field(repr=False)
    bc_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    agent_session_id: str = field(repr=False)
    profile: TrustedProfile = field(repr=False)

    def __post_init__(self) -> None:
        _validate_binding(self)


def _validate_profile(profile: TrustedProfile) -> None:
    _require_nonempty_token(profile.account, "account")
    _require_nonempty_token(profile.environment_name, "environment_name")
    if profile.requested_model is not None:
        _require_nonempty_token(profile.requested_model, "requested_model")
    if profile.requested_effort is not None:
        _require_nonempty_token(profile.requested_effort, "requested_effort")


def _validate_binding(binding: AttemptBinding) -> None:
    _require_nonempty_token(binding.attempt_id, "attempt_id")
    _require_nonempty_token(binding.bc_id, "bc_id")
    _require_nonempty_token(binding.workflow_id, "workflow_id")
    _require_nonempty_token(binding.agent_session_id, "agent_session_id")
    if len({binding.bc_id, binding.workflow_id, binding.agent_session_id}) != 3:
        raise ValueError("bc_id, workflow_id, and agent_session_id must be distinct")
    if not isinstance(binding.profile, TrustedProfile):
        raise ValueError("profile must be a TrustedProfile")
    _validate_profile(binding.profile)


def _is_valid_binding(binding: object) -> TypeGuard[AttemptBinding]:
    if not isinstance(binding, AttemptBinding):
        return False
    try:
        _validate_binding(binding)
    except (AttributeError, ValueError):
        return False
    return True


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
    served: ServedAttribution = field(init=False, default=ServedAttribution())
    remote_account: str = field(init=False, default="unknown")
    remote_effort: str = field(init=False, default="unknown")
    remote_speed: str = field(init=False, default="unknown")
    remote_environment: str = field(init=False, default="unknown")

    def __post_init__(self) -> None:
        if (
            not isinstance(self.reported_model_name_status, str)
            or self.reported_model_name_status not in _ATTRIBUTION_STATES
        ):
            raise ValueError("reported_model_name_status must be one of observed, unknown, or conflicting")
        if self.reported_model_name_status == "observed":
            if _publishable_model(self.reported_model_name) is None:
                raise ValueError("observed reported_model_name must be a publishable model slug")
        elif self.reported_model_name is not None:
            raise ValueError("non-observed reported_model_name must be None")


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
    if _FORBIDDEN_WRAPPER_KEYS.intersection(row):
        raise ValueError
    for key in _TEXT_KEYS:
        _require_nonempty_token(row[key], key)
    archived, killed = row["isArchived"], row["isKilled"]
    if not isinstance(archived, bool) or not isinstance(killed, bool):
        raise ValueError
    return DecodedRecord(
        CLI_VERSION_2_0_25,
        row["bcId"],
        row["workflowId"],
        row["agentSessionId"],
        row["status"],
        archived,
        killed,
        _publishable_model(row.get("modelName")),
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
    if "\x00" in raw:
        return "malformed"
    return None if raw.strip() else "no-remote-evidence"


def decode_get_record(raw: str, *, cli_version: str, limits: DecodeLimits = DecodeLimits()) -> GetDecodeResult:
    error = _input_error(raw, cli_version, limits.max_get_bytes)
    if error:
        return GetDecodeResult(False, error=error)
    try:
        return GetDecodeResult(True, _parse_record(raw))
    except _DuplicateKeyError:
        return GetDecodeResult(False, error="duplicate-key")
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
    if any(len(line) > limits.max_record_bytes or len(line.encode()) > limits.max_record_bytes for line in lines):
        return ListDecodeResult(False, error="oversize")
    parsed: list[DecodedRecord] = []
    malformed = False
    for line in lines:
        try:
            parsed.append(_parse_record(line))
        except _DuplicateKeyError:
            return ListDecodeResult(False, error="duplicate-key")
        except (ValueError, RecursionError):
            malformed = True
    if malformed:
        return ListDecodeResult(False, error="malformed")
    records = tuple(parsed)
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
    list_complete: bool = True,
) -> RecordObservation:
    if not isinstance(cli_version, str) or cli_version not in SUPPORTED_CLI_VERSIONS:
        return RecordObservation("unknown", "unknown", "unsupported-cli-version")
    if not _is_valid_binding(binding):
        return RecordObservation(cli_version, "unknown", "absent-binding")

    get = decode_get_record(get_raw, cli_version=cli_version, limits=limits)
    listing = decode_list_records(list_raw, cli_version=cli_version, limits=limits)
    obs = RecordObservation(
        cli_version,
        "unknown",
        "not-listed",
        list_records_seen=len(listing.records),
        list_at_limit=listing.at_limit,
    )
    decode_errors = {err for err in (get.error, listing.error) if err is not None}
    for code in _HARD_DECODE_ERRORS:
        if code in decode_errors:
            return replace(obs, reason=code)

    expected = _ids(binding)
    record = get.record
    if record is not None and _ids(record) != expected:
        return replace(obs, state="conflicting", reason="conflicting-identifiers")

    bound_ids = set(expected)
    exact_matches: list[DecodedRecord] = []
    for row in listing.records:
        ids = _ids(row)
        if ids == expected:
            exact_matches.append(row)
        elif not bound_ids.isdisjoint(ids):
            return replace(obs, state="conflicting", reason="conflicting-identifiers")
    if len(exact_matches) > 1:
        return replace(obs, state="conflicting", reason="ambiguous-match")
    listed = exact_matches[0] if exact_matches else None

    if record is not None and listed is not None and record.status != listed.status:
        return replace(obs, state="conflicting", reason="conflicting-status")
    if list_complete is not True:
        return replace(obs, reason="list-incomplete")
    if record is None or listing.error == "no-remote-evidence":
        return replace(obs, reason="no-remote-evidence")
    if listed is None:
        return replace(obs, reason="list-incomplete" if listing.at_limit else "not-listed")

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
        obs,
        state="ended",
        reason="matched-terminal",
        terminal_observed=True,
        remote_status=record.status,
        matched_attempt=True,
        attribution=attribution,
    )
