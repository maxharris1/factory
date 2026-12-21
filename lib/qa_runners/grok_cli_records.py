from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
import json
from typing import Literal, TypeGuard

from lib.qa_runners.grok_cli_contract import (
    SYNTHETIC_COMPATIBLE_CLI_VERSION,
    ContractDecision,
    ListingObservation,
    listing_proves_absence,
)
from lib.qa_runners.grok_cli_lifecycle import (
    ACTIVE_STATUSES,
    ENDED_STATUSES,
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


VERSIONED_REASON_CODES = REASON_CODES | {"matched-active", "auth-failed", "cli-failed", "timeout"}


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


def valid_attempt_binding(binding: object) -> TypeGuard[AttemptBinding]:
    if type(binding) is not AttemptBinding:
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
    if not valid_attempt_binding(binding):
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


@dataclass(frozen=True, repr=False)
class SyntheticRunBinding:
    """Only for the paged offline fixture. Real CLI output lacks these fields."""
    id: str
    account: str
    lane_id: str
    head: str
    repo: str
    environment: str

    def __post_init__(self) -> None:
        for key in fields(self):
            _require_nonempty_token(getattr(self, key.name), key.name)


def _fixture_row(raw: object) -> tuple[SyntheticRunBinding, str]:
    if type(raw) is not dict or raw.keys() != {f.name for f in fields(SyntheticRunBinding)} | {"status"}:
        raise ValueError
    _require_nonempty_token(raw["status"], "status")
    return SyntheticRunBinding(**{f.name: raw[f.name] for f in fields(SyntheticRunBinding)}), raw["status"]


def _fixture_pages(
    pages: tuple[tuple[str | None, str], ...], limits: DecodeLimits,
) -> list[tuple[SyntheticRunBinding, str]]:
    """Require the actual cursor chain, including an explicit null final cursor."""
    expected = None
    seen: set[str] = set()
    rows: list[tuple[SyntheticRunBinding, str]] = []
    remaining = limits.max_list_bytes
    for index, (key, raw) in enumerate(pages):
        if key != expected or (index and expected is None):
            raise ValueError
        if type(raw) is not str or len(raw) > remaining:
            raise ValueError
        remaining -= len(raw.encode())
        if remaining < 0:
            raise ValueError
        page = _loads_strict_json(raw)
        if type(page) is not dict or page.keys() != {"runs", "next_cursor"}:
            raise ValueError
        runs, expected = page["runs"], page["next_cursor"]
        if type(runs) is not list or len(rows) + len(runs) > limits.max_list_records:
            raise ValueError
        for row in runs:
            if len(json.dumps(row, ensure_ascii=False).encode()) > limits.max_record_bytes:
                raise ValueError
            rows.append(_fixture_row(row))
        if expected is not None:
            _require_nonempty_token(expected, "cursor", allow_leading_dash=False)
            if expected in seen:
                raise ValueError
            seen.add(expected)
    if expected is not None:
        raise ValueError
    return rows


def observe_versioned_records(
    cli_version: str,
    binding: AttemptBinding | SyntheticRunBinding | None,
    get_raw: str,
    list_raw: str | tuple[tuple[str | None, str], ...],
    *,
    limits: DecodeLimits = DecodeLimits(),
    list_complete: bool = True,
    contract: ContractDecision | None = None,
    listing: ListingObservation | None = None,
) -> RecordObservation:
    """Use one decoder for poll and restart. Never infer a binding from the replies."""
    if type(cli_version) is str and cli_version == CLI_VERSION_2_0_25:
        if type(list_raw) is not str:
            return RecordObservation(cli_version, "unknown", "malformed")
        return observe_records(
            binding if isinstance(binding, AttemptBinding) else None, get_raw, list_raw,
            cli_version=cli_version,
            limits=limits, list_complete=list_complete,
        )
    if type(cli_version) is not str or cli_version != SYNTHETIC_COMPATIBLE_CLI_VERSION:
        return RecordObservation("unknown", "unknown", "unsupported-cli-version")
    obs = RecordObservation(cli_version, "unknown", "absent-binding")
    if type(binding) is not SyntheticRunBinding:
        return obs
    # Check coverage only. The result below never authorizes a resend, even on a miss.
    if list_complete is not True or not listing_proves_absence(contract, listing).proves_absence:
        return replace(obs, reason="list-incomplete")
    if type(list_raw) is str:
        list_raw = ((None, list_raw),)
    if type(list_raw) is not tuple or not 1 <= len(list_raw) <= 5:
        return replace(obs, reason="list-incomplete")
    try:
        if type(get_raw) is not str or len(get_raw) > limits.max_get_bytes or len(get_raw.encode()) > limits.max_get_bytes:
            return replace(obs, reason="oversize")
        target = _fixture_row(_loads_strict_json(get_raw))
        rows = _fixture_pages(list_raw, limits)
    except _DuplicateKeyError:
        return replace(obs, reason="duplicate-key")
    except (ValueError, TypeError, RecursionError):
        return replace(obs, reason="malformed")
    obs = replace(obs, list_records_seen=len(rows))
    if target[0] != binding:
        return replace(obs, state="conflicting", reason="conflicting-identifiers")
    matches = [(row, status) for row, status in rows if row.id == binding.id or row.lane_id == binding.lane_id]
    if not matches:
        return replace(obs, reason="not-listed")
    if len(matches) > 1 or len({row.id for row, _ in rows}) != len(rows):
        return replace(obs, state="conflicting", reason="ambiguous-match")
    if matches[0][0] != binding:
        return replace(obs, state="conflicting", reason="conflicting-identifiers")
    status = target[1]
    if matches[0][1] != status:
        return replace(obs, state="conflicting", reason="conflicting-status")
    if status in ACTIVE_STATUSES:
        return replace(obs, state="active", reason="matched-active", matched_attempt=True, remote_status=status)
    if status in ENDED_STATUSES:
        return replace(obs, state="ended", reason="matched-terminal", matched_attempt=True,
                       terminal_observed=True, remote_status=status)
    return replace(obs, reason="unrecognized-status")
