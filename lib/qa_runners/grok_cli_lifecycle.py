from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
import errno
import fcntl
from functools import wraps
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import stat
import subprocess
import threading
import time
from types import MappingProxyType
from typing import Literal, ParamSpec, TypeVar

from lib.qa_runners import AgentInfo, AgentStatus, LaunchFailed, RunnerOutage
from lib.qa_runners.grok_cli_accounts import ProfileKey, measure_profile
from lib.qa_runners.grok_cli_plan import ChildProfile, _AUTO_SEGMENTS, _GROK_PIN_RE
from lib.redact import redact
from lib.schema import EFFORTS

RunState = Literal["active", "ended", "unknown", "conflicting"]
EvidenceState = Literal["observed", "unknown"]
AttributionState = Literal["observed", "unknown", "conflicting"]
StopStatus = Literal["confirmed", "already-ended", "unconfirmed", "refused"]
_StatusClass = Literal["active", "ended", "unrecognized"]

CLI_COMMANDS: Mapping[str, tuple[str, ...]] = MappingProxyType({"get": ("cloud", "get"), "list": ("cloud", "list")})
CLI_HELP_ARGS: tuple[str, ...] = ("cloud", "--help")
_WHOAMI_COMMAND = ("whoami", "--format", "json")
_KNOWN_STOP_COMMANDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {"stop": ("cloud", "stop"), "cancel": ("cloud", "cancel")}
)
_KNOWN_HELP_SUBCOMMANDS: frozenset[str] = frozenset({"get", "list", *_KNOWN_STOP_COMMANDS})
_COMMANDS_HEADER_PATTERN = re.compile(r"^(?:Commands|Subcommands):\s*$", re.IGNORECASE)
_HELP_COMMAND_SPEC = r"(?P<cmd>[a-z][a-z0-9_-]*)(?: (?:<[^<>\s]+>|\[[^\[\]\s]+\]))*"
_HELP_COMMAND_ENTRY_PATTERN = re.compile(rf"^{_HELP_COMMAND_SPEC}(?:\t| {{2,}})\S.*$")
_HELP_BARE_COMMAND_PATTERN = re.compile(rf"^{_HELP_COMMAND_SPEC}$")
_PROBE_ERROR_CODES: frozenset[str] = frozenset({"timeout", "oversize", "auth-failed", "cli-failed", "malformed"})
CLI_FORMAT_ARGS: tuple[str, ...] = ("--format", "json")
CLI_CURSOR_FLAG: str = "--cursor"
SCHEMA_RUN_ID_KEY: str = "id"
SCHEMA_ACCOUNT_KEY: str = "account"
SCHEMA_STATUS_KEY: str = "status"
SCHEMA_LIST_RUNS_KEY: str = "runs"
SCHEMA_LIST_NEXT_CURSOR_KEY: str = "next_cursor"
SCHEMA_SERVED_MODEL_KEY: str = "served_model"
SCHEMA_SERVED_EFFORT_KEY: str = "served_effort"
SCHEMA_ACTIVITY_EVIDENCE_KEY: str = "activity_evidence"
SCHEMA_EXECUTION_EVIDENCE_KEY: str = "execution_evidence"
SCHEMA_MACHINE_KEY: str = "machine"
SCHEMA_CLI_VERSION_KEY: str = "cli_version"
ACTIVE_STATUSES: frozenset[str] = frozenset({"queued", "running", "active"})
ENDED_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled", "stopped"})
SCHEMA_STOP_ACK_KEY: str = "acknowledged"
STOP_ACK_STATUSES: frozenset[str] = frozenset(
    {"acknowledged", "accepted", "stopping", "cancelling", "cancelled", "stopped"}
)
_PRECHECK_SKIP_STOP_REASONS: frozenset[str] = frozenset({"unbound-run", "auth-failed"})
_CONFIRM_STOP_EARLY_REASONS: frozenset[str] = frozenset(
    {"auth-failed", "account-mismatch", "duplicate-attempts", "unbound-run"}
)
MAX_STATE_BYTES: int = 16384
STATE_SCHEMA_VERSION: int = 1
_SHA256_HEX_PATTERN = re.compile(r"[0-9a-f]{64}")
_ATTRIBUTION_STATES: frozenset[str] = frozenset({"observed", "unknown", "conflicting"})
_EVIDENCE_STATES: frozenset[str] = frozenset({"observed", "unknown"})
_CONFLICTING_OBSERVATION_REASONS: frozenset[str] = frozenset(
    {"account-mismatch", "duplicate-attempts", "get-list-disagree"}
)
_UNKNOWN_OBSERVATION_REASONS: frozenset[str] = frozenset(
    {
        "auth-failed",
        "timeout",
        "oversize",
        "malformed",
        "unrecognized-status",
        "list-truncated",
        "no-remote-evidence",
        "cli-failed",
        "not-listed",
    }
)
_OBSERVATION_REASONS: frozenset[str] = (
    frozenset({"matched", "unbound-run"}) | _CONFLICTING_OBSERVATION_REASONS | _UNKNOWN_OBSERVATION_REASONS
)
_STOP_ACK_ERRORS: frozenset[str] = _PROBE_ERROR_CODES | {"mismatched-ack", "not-acknowledged"}
_STOP_ACTIVE_REASONS: frozenset[str] = frozenset(
    {"acknowledged-still-active", "local-exit-still-active", *(f"stop-{err}-still-active" for err in _STOP_ACK_ERRORS)}
)
_STOP_REASONS: frozenset[str] = (
    frozenset({"confirmed", "already-ended"}) | _OBSERVATION_REASONS | _STOP_ACTIVE_REASONS
)
_REFUSAL_REASONS: frozenset[str] = frozenset(
    {
        *(f"probe-{code}" for code in _PROBE_ERROR_CODES),
        "missing-cloud-get",
        "missing-cloud-list",
        "missing-remote-stop-command",
        "attended-receipt-not-unattended-capability",
    }
)
_STATE_KEYS: frozenset[str] = frozenset(
    {"schema_version", "account_sha256", "bound", "observation", "stop", "machine", "cli_version"}
)
_BOUND_KEYS: frozenset[str] = frozenset({"agent_id", "run_id", "account", "requested"})
_REQUESTED_KEYS: frozenset[str] = frozenset({"model", "effort"})
_SERVED_KEYS: frozenset[str] = frozenset({"model", "effort", "model_status", "effort_status"})
_OBSERVATION_KEYS: frozenset[str] = frozenset(
    {
        "state", "reason", "account", "run_id", "remote_status", "requested", "served",
        "activity_evidence", "execution_evidence", "machine", "cli_version",
    }
)
_STOP_KEYS: frozenset[str] = frozenset({"status", "confirmed", "acknowledged", "stop_invoked", "reason", "observation"})
_STOP_NON_ACK_ACTIVE_REASONS: frozenset[str] = _STOP_ACTIVE_REASONS - {"acknowledged-still-active"}
_MALFORMED_STATE = object()

_CLI_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "HOME", "HTTP_PROXY", "HTTPS_PROXY", "LANG", "LOGNAME", "NODE_EXTRA_CA_CERTS",
        "NO_PROXY", "PATH", "REQUESTS_CA_BUNDLE", "SHELL", "SSL_CERT_DIR", "SSL_CERT_FILE",
        "TERM", "TMPDIR", "TZ", "USER", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
        "http_proxy", "https_proxy", "no_proxy",
    }
)
_FORBIDDEN_ENV_NAMES: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
        "CURSOR_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
        "GROK_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY",
    }
)
_FORBIDDEN_ENV_PATTERN = re.compile(r"(?:API_?KEY|TOKEN|SECRET)", re.IGNORECASE)
_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_MAX_ACCOUNT_CHARS = 128
_UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_MODEL_PATTERN = re.compile(r"(?=.{1,64}\Z)(?:cursor-)?(?:grok|claude|composer|gemini|gpt)(?:[._-][a-z0-9]+)*")
_UNRESOLVED_MODEL_SEGMENTS: frozenset[str] = _AUTO_SEGMENTS | {"unknown"}
_LABEL_PATTERN = re.compile(r"[A-Za-z0-9._+-]{1,64}")
_EFFORT_PATTERN = re.compile("|".join(EFFORTS))
_EVIDENCE_PATTERN = re.compile("observed")
_SECRET_WORD_PATTERN = re.compile(r"key|token|secret|passw|bearer|cred", re.IGNORECASE)
# lib.redact has no xAI rule; this matches scripts/check_invariants.py.
_PROVIDER_KEY_PATTERN = re.compile(r"xai-[A-Za-z0-9_-]{20,}", re.IGNORECASE)
_AUTH_ERROR_PATTERN = re.compile(
    r"\b(?:unauthori[sz]ed|unauthenticated|authentication\s+failed|auth(?:entication)?\s+error|"
    r"not\s+logged\s+in|not\s+signed\s+in|not\s+authenticated|login\s+required|sign\s+in\s+required|"
    r"invalid\s+(?:token|credentials?|session|api[_ -]?key)|expired\s+(?:token|session|credentials?)|"
    r"token\s+expired|session\s+expired|forbidden)\b|(?:^|\b)(?:http|status|error:?)\s*40[13]\b",
    re.IGNORECASE,
)


def _is_forbidden_env_name(name: str) -> bool:
    return name in _FORBIDDEN_ENV_NAMES or bool(_FORBIDDEN_ENV_PATTERN.search(name))


def _is_encodable_token(value: str) -> bool:
    try:
        value.encode("utf-8")
        os.fsencode(value)
    except UnicodeEncodeError:
        return False
    return True


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"non-JSON constant: {token}")


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON float")
    return value


def _loads_strict_json(raw: str) -> object:
    return json.loads(
        raw,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
        parse_float=_parse_finite_float,
    )


def _require_nonempty_token(value: str, field_name: str, *, allow_leading_dash: bool = True) -> None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(ch in value for ch in ("\x00", "\n", "\r"))
        or not _is_encodable_token(value)
    ):
        raise ValueError(f"{field_name} must be a non-empty single-line string")
    if not allow_leading_dash and value.startswith("-"):
        raise ValueError(f"{field_name} must not start with '-'")


def _publish_text(value: str) -> str:
    return _PROVIDER_KEY_PATTERN.sub("[redacted-token]", redact(value))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _publish_account(account: str) -> str:
    redacted = _publish_text(account)
    if not redacted.strip() or len(redacted) > _MAX_ACCOUNT_CHARS:
        return "[redacted-account]"
    return redacted


def _publishable(value: object, pattern: re.Pattern[str]) -> str | None:
    # The pattern runs first so oversized text never reaches redact's cache.
    if (
        isinstance(value, str)
        and pattern.fullmatch(value)
        and not _SECRET_WORD_PATTERN.search(value)
        and _publish_text(value) == value
    ):
        return value
    return None


def _publishable_model(value: object) -> str | None:
    model = _publishable(value, _MODEL_PATTERN)
    if model is None or set(re.split(r"[^a-z0-9]+", model)) & _UNRESOLVED_MODEL_SEGMENTS:
        return None
    if model.startswith("grok") and not _GROK_PIN_RE.fullmatch(model):
        return None
    return model


def _published_run_id(run_id: str) -> str:
    return run_id if _UUID_PATTERN.fullmatch(run_id) else _publish_text(run_id)


_REMOTE_LABELS: Mapping[str, Callable[[object], str | None]] = MappingProxyType(
    {
        SCHEMA_SERVED_MODEL_KEY: _publishable_model,
        SCHEMA_SERVED_EFFORT_KEY: lambda value: _publishable(value, _EFFORT_PATTERN),
        SCHEMA_ACTIVITY_EVIDENCE_KEY: lambda value: _publishable(value, _EVIDENCE_PATTERN),
        SCHEMA_EXECUTION_EVIDENCE_KEY: lambda value: _publishable(value, _EVIDENCE_PATTERN),
        SCHEMA_MACHINE_KEY: lambda value: _publishable(value, _LABEL_PATTERN),
        SCHEMA_CLI_VERSION_KEY: lambda value: _publishable(value, _LABEL_PATTERN),
    }
)


def _require_positive_int(value: int, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer")


@dataclass(frozen=True)
class RequestedProfile:
    model: str | None = None
    effort: str | None = None

    def __post_init__(self) -> None:
        if self.model is not None and _publishable_model(self.model) is None:
            raise ValueError("requested model must be a known model slug of at most 64 characters")
        if self.effort is not None and _publishable(self.effort, _EFFORT_PATTERN) is None:
            raise ValueError("requested effort must be one of the known efforts")


@dataclass(frozen=True)
class ServedAttribution:
    model: str | None = None
    effort: str | None = None
    model_status: AttributionState = "unknown"
    effort_status: AttributionState = "unknown"

    def __post_init__(self) -> None:
        if not isinstance(self.model_status, str) or self.model_status not in _ATTRIBUTION_STATES:
            raise ValueError("served model_status must be one of observed, unknown, or conflicting")
        if not isinstance(self.effort_status, str) or self.effort_status not in _ATTRIBUTION_STATES:
            raise ValueError("served effort_status must be one of observed, unknown, or conflicting")
        if self.model_status == "observed":
            if _publishable_model(self.model) is None:
                raise ValueError("observed served model must be a known model slug of at most 64 characters")
        elif self.model is not None:
            raise ValueError("non-observed served model must be None")
        if self.effort_status == "observed":
            if _publishable(self.effort, _EFFORT_PATTERN) is None:
                raise ValueError("observed served effort must be one of the known efforts")
        elif self.effort is not None:
            raise ValueError("non-observed served effort must be None")
        if self.model_status == "conflicting" and self.effort_status == "observed":
            raise ValueError("served effort_status cannot be observed when model_status is conflicting")


@dataclass(frozen=True)
class BoundRun:
    agent_id: str
    run_id: str
    account: str
    requested: RequestedProfile = field(default_factory=RequestedProfile)

    def __post_init__(self) -> None:
        _require_nonempty_token(self.agent_id, "agent_id")
        if not isinstance(self.run_id, str) or not _RUN_ID_PATTERN.fullmatch(self.run_id):
            raise ValueError("run_id must be 1-128 characters from [A-Za-z0-9._:-] starting alphanumeric")
        _require_nonempty_token(self.account, "account")
        if len(self.account) > _MAX_ACCOUNT_CHARS:
            raise ValueError(f"account must be at most {_MAX_ACCOUNT_CHARS} characters")
        if not isinstance(self.requested, RequestedProfile):
            raise ValueError("requested must be a RequestedProfile")


@dataclass(frozen=True)
class RunObservation:
    state: RunState
    reason: str
    account: str
    run_id: str
    remote_status: str
    requested: RequestedProfile = field(default_factory=RequestedProfile)
    served: ServedAttribution = field(default_factory=ServedAttribution)
    activity_evidence: EvidenceState = "unknown"
    execution_evidence: EvidenceState = "unknown"
    machine: str = "unknown"
    cli_version: str = "unknown"


@dataclass(frozen=True)
class StopOutcome:
    status: StopStatus
    confirmed: bool
    acknowledged: bool
    reason: str
    observation: RunObservation | None
    stop_invoked: bool


@dataclass(frozen=True)
class PersistedRunState:
    bound: BoundRun
    observation: RunObservation | None = None
    stop: StopOutcome | None = None
    machine: str = "unknown"
    cli_version: str = "unknown"


@dataclass(frozen=True)
class _LoadedState:
    state: PersistedRunState
    account_sha256: str


_FileStamp = tuple[int, int, int, int, int]


@dataclass(frozen=True)
class _StateSnapshot:
    entry: _LoadedState
    stamp: _FileStamp


@dataclass(frozen=True)
class _BoundTarget:
    bound: BoundRun
    account_sha256: str
    snapshot: _StateSnapshot | None = None
    version: int | None = None


def _is_valid_label(value: object) -> bool:
    return type(value) is str and (value == "unknown" or _publishable(value, _LABEL_PATTERN) is not None)


def _is_opt_str(value: object) -> bool:
    return value is None or type(value) is str


def _exact_object(raw: object, keys: frozenset[str]) -> dict[str, object] | None:
    return raw if type(raw) is dict and raw.keys() == keys else None


def _require_state(valid: bool) -> None:
    if not valid:
        raise RunnerOutage("grok-cli state: invalid")


def _check_observation(obs: object, bound: BoundRun) -> None:
    if not isinstance(obs, RunObservation):
        raise RunnerOutage("grok-cli state: invalid")
    _require_state(
        all(
            type(v) is str
            for v in (
                obs.state, obs.reason, obs.account, obs.run_id, obs.remote_status,
                obs.activity_evidence, obs.execution_evidence, obs.machine, obs.cli_version,
            )
        )
        and isinstance(obs.requested, RequestedProfile)
        and _is_opt_str(obs.requested.model)
        and _is_opt_str(obs.requested.effort)
        and obs.requested == bound.requested
        and isinstance(obs.served, ServedAttribution)
        and _is_opt_str(obs.served.model)
        and _is_opt_str(obs.served.effort)
        and type(obs.served.model_status) is str
        and type(obs.served.effort_status) is str
        and obs.account == bound.account
        and obs.run_id == _published_run_id(bound.run_id)
    )
    if obs.state in ("active", "ended"):
        valid_statuses = ACTIVE_STATUSES if obs.state == "active" else ENDED_STATUSES
        _require_state(
            obs.reason == "matched"
            and obs.remote_status in valid_statuses
            and obs.activity_evidence in _EVIDENCE_STATES
            and obs.execution_evidence in _EVIDENCE_STATES
            and _is_valid_label(obs.machine)
            and _is_valid_label(obs.cli_version)
        )
        return
    valid_reasons = (
        _CONFLICTING_OBSERVATION_REASONS
        if obs.state == "conflicting"
        else _UNKNOWN_OBSERVATION_REASONS
        if obs.state == "unknown"
        else None
    )
    _require_state(
        valid_reasons is not None
        and obs.reason in valid_reasons
        and obs.remote_status == "unknown"
        and obs.served == ServedAttribution()
        and obs.activity_evidence == "unknown"
        and obs.execution_evidence == "unknown"
        and obs.machine == "unknown"
        and obs.cli_version == "unknown"
    )


def _check_stop(stop: object, bound: BoundRun) -> None:
    if not isinstance(stop, StopOutcome):
        raise RunnerOutage("grok-cli state: invalid")
    _require_state(
        type(stop.status) is str
        and type(stop.reason) is str
        and type(stop.confirmed) is bool
        and type(stop.acknowledged) is bool
        and type(stop.stop_invoked) is bool
    )
    if stop.status == "refused":
        parts = stop.reason.split(", ")
        _require_state(
            not stop.confirmed
            and not stop.acknowledged
            and not stop.stop_invoked
            and stop.observation is None
            and len(parts) == len(set(parts))
            and all(part in _REFUSAL_REASONS for part in parts)
        )
        return
    if stop.observation is None:
        raise RunnerOutage("grok-cli state: invalid")
    _check_observation(stop.observation, bound)
    obs = stop.observation
    if stop.status == "confirmed":
        _require_state(stop.confirmed and stop.stop_invoked and stop.reason == "confirmed" and obs.state == "ended")
    elif stop.status == "already-ended":
        _require_state(
            stop.confirmed
            and not stop.acknowledged
            and not stop.stop_invoked
            and stop.reason == "already-ended"
            and obs.state == "ended"
        )
    elif stop.status == "unconfirmed":
        _require_state(not stop.confirmed and obs.state != "ended")
        if not stop.stop_invoked:
            _require_state(
                not stop.acknowledged
                and stop.reason == obs.reason
                and (obs.state == "conflicting" or obs.reason == "auth-failed")
            )
        elif obs.state == "active":
            _require_state(
                stop.reason == "acknowledged-still-active"
                if stop.acknowledged
                else stop.reason in _STOP_NON_ACK_ACTIVE_REASONS
            )
        else:
            _require_state(stop.reason == obs.reason)
    else:
        raise RunnerOutage("grok-cli state: invalid")


def _check_state(loaded: object, expected_agent_id: str) -> None:
    if not isinstance(loaded, _LoadedState):
        raise RunnerOutage("grok-cli state: invalid")
    state = loaded.state
    if not isinstance(state, PersistedRunState):
        raise RunnerOutage("grok-cli state: invalid")
    bound = state.bound
    if not isinstance(bound, BoundRun):
        raise RunnerOutage("grok-cli state: invalid")
    _require_state(
        type(loaded.account_sha256) is str
        and _SHA256_HEX_PATTERN.fullmatch(loaded.account_sha256) is not None
        and type(expected_agent_id) is str
        and type(bound.agent_id) is str
        and type(bound.run_id) is str
        and type(bound.account) is str
        and isinstance(bound.requested, RequestedProfile)
        and _is_opt_str(bound.requested.model)
        and _is_opt_str(bound.requested.effort)
        and bound.agent_id == expected_agent_id
        and bound.account == _publish_account(bound.account)
        and _is_valid_label(state.machine)
        and _is_valid_label(state.cli_version)
    )
    if state.observation is not None:
        _check_observation(state.observation, bound)
    if state.stop is not None:
        _check_stop(state.stop, bound)


def _encode_observation(obs: RunObservation) -> dict[str, object]:
    return {
        "state": obs.state,
        "reason": obs.reason,
        "account": obs.account,
        "run_id": obs.run_id,
        "remote_status": obs.remote_status,
        "requested": {"model": obs.requested.model, "effort": obs.requested.effort},
        "served": {
            "model": obs.served.model,
            "effort": obs.served.effort,
            "model_status": obs.served.model_status,
            "effort_status": obs.served.effort_status,
        },
        "activity_evidence": obs.activity_evidence,
        "execution_evidence": obs.execution_evidence,
        "machine": obs.machine,
        "cli_version": obs.cli_version,
    }


def _serialize_state(loaded: _LoadedState) -> bytes:
    _require_state(
        isinstance(loaded, _LoadedState)
        and isinstance(loaded.state, PersistedRunState)
        and isinstance(loaded.state.bound, BoundRun)
    )
    _check_state(loaded, loaded.state.bound.agent_id)
    state = loaded.state
    stop_payload = (
        None
        if state.stop is None
        else {
            "status": state.stop.status,
            "confirmed": state.stop.confirmed,
            "acknowledged": state.stop.acknowledged,
            "stop_invoked": state.stop.stop_invoked,
            "reason": state.stop.reason,
            "observation": None if state.stop.observation is None else _encode_observation(state.stop.observation),
        }
    )
    payload = {
        "schema_version": STATE_SCHEMA_VERSION,
        "account_sha256": loaded.account_sha256,
        "bound": {
            "agent_id": state.bound.agent_id,
            "run_id": state.bound.run_id,
            "account": state.bound.account,
            "requested": {"model": state.bound.requested.model, "effort": state.bound.requested.effort},
        },
        "observation": None if state.observation is None else _encode_observation(state.observation),
        "stop": stop_payload,
        "machine": state.machine,
        "cli_version": state.cli_version,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")
    if len(raw) > MAX_STATE_BYTES:
        raise RunnerOutage("grok-cli state: oversize")
    return raw


def _decode_json_bytes(raw: bytes) -> object:
    try:
        return _loads_strict_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _MALFORMED_STATE


def _decode_requested(raw: object) -> RequestedProfile | None:
    obj = _exact_object(raw, _REQUESTED_KEYS)
    if obj is None or not (_is_opt_str(obj["model"]) and _is_opt_str(obj["effort"])):
        return None
    try:
        return RequestedProfile(obj["model"], obj["effort"])
    except ValueError:
        return None


def _decode_served(raw: object) -> ServedAttribution | None:
    obj = _exact_object(raw, _SERVED_KEYS)
    if obj is None or not (
        _is_opt_str(obj["model"])
        and _is_opt_str(obj["effort"])
        and type(obj["model_status"]) is str
        and type(obj["effort_status"]) is str
    ):
        return None
    try:
        return ServedAttribution(obj["model"], obj["effort"], obj["model_status"], obj["effort_status"])
    except ValueError:
        return None


def _decode_bound(raw: object) -> BoundRun | None:
    obj = _exact_object(raw, _BOUND_KEYS)
    if obj is None or not all(type(obj[k]) is str for k in ("agent_id", "run_id", "account")):
        return None
    requested = _decode_requested(obj["requested"])
    if requested is None:
        return None
    try:
        return BoundRun(obj["agent_id"], obj["run_id"], obj["account"], requested)
    except ValueError:
        return None


def _decode_observation(raw: object) -> RunObservation | None:
    obj = _exact_object(raw, _OBSERVATION_KEYS)
    if obj is None:
        return None
    requested, served = _decode_requested(obj["requested"]), _decode_served(obj["served"])
    str_keys = (
        "state", "reason", "account", "run_id", "remote_status",
        "activity_evidence", "execution_evidence", "machine", "cli_version",
    )
    if requested is None or served is None or not all(type(obj[k]) is str for k in str_keys):
        return None
    return RunObservation(
        obj["state"], obj["reason"], obj["account"], obj["run_id"], obj["remote_status"],
        requested, served, obj["activity_evidence"], obj["execution_evidence"], obj["machine"], obj["cli_version"],
    )


def _decode_stop(raw: object) -> StopOutcome | None:
    obj = _exact_object(raw, _STOP_KEYS)
    if obj is None or not (
        type(obj["status"]) is str
        and type(obj["reason"]) is str
        and type(obj["confirmed"]) is bool
        and type(obj["acknowledged"]) is bool
        and type(obj["stop_invoked"]) is bool
    ):
        return None
    obs = None if obj["observation"] is None else _decode_observation(obj["observation"])
    if obj["observation"] is not None and obs is None:
        return None
    return StopOutcome(obj["status"], obj["confirmed"], obj["acknowledged"], obj["reason"], obs, obj["stop_invoked"])


def _decode_loaded_state(raw: object) -> _LoadedState | None:
    obj = _exact_object(raw, _STATE_KEYS)
    if (
        obj is None
        or type(obj["schema_version"]) is not int
        or obj["schema_version"] != STATE_SCHEMA_VERSION
        or not all(type(obj[k]) is str for k in ("account_sha256", "machine", "cli_version"))
    ):
        return None
    bound = _decode_bound(obj["bound"])
    if bound is None:
        return None
    obs = None if obj["observation"] is None else _decode_observation(obj["observation"])
    if obj["observation"] is not None and obs is None:
        return None
    stop = None if obj["stop"] is None else _decode_stop(obj["stop"])
    if obj["stop"] is not None and stop is None:
        return None
    return _LoadedState(
        PersistedRunState(bound, obs, stop, obj["machine"], obj["cli_version"]),
        obj["account_sha256"],
    )


def _deserialize_state(raw: bytes, expected_agent_id: str) -> _LoadedState:
    if type(raw) is not bytes:
        raise RunnerOutage("grok-cli state: malformed")
    if len(raw) > MAX_STATE_BYTES:
        raise RunnerOutage("grok-cli state: oversize")
    payload = _decode_json_bytes(raw)
    if payload is _MALFORMED_STATE:
        raise RunnerOutage("grok-cli state: malformed")
    loaded = _decode_loaded_state(payload)
    if loaded is None:
        raise RunnerOutage("grok-cli state: invalid")
    _check_state(loaded, expected_agent_id)
    return loaded


_UNSAFE_PATH_ERRNOS = {errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.ENXIO}
_STATE_FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[tuple[int, int, str], threading.Lock] = {}
_P = ParamSpec("_P")
_T = TypeVar("_T")


def _state_file_names(agent_id: str) -> tuple[str, str, str]:
    _require_nonempty_token(agent_id, "agent_id")
    stem = _sha256_hex(agent_id)
    return stem, f"{stem}.json", f"{stem}.lock"


def _state_io(operation: Callable[_P, _T]) -> Callable[_P, _T]:
    @wraps(operation)
    def checked(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return operation(*args, **kwargs)
        except OSError as exc:
            unsafe = exc.errno in _UNSAFE_PATH_ERRNOS
        if unsafe:
            raise LaunchFailed("grok-cli state: unsafe path")
        raise RunnerOutage("grok-cli state: io-error")

    return checked


@_state_io
def _open_dir_nofollow(name: Path | str, *, dir_fd: int | None, create: bool) -> int | None:
    if create:
        if dir_fd is None:
            Path(name).parent.mkdir(parents=True, exist_ok=True)
        with suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=dir_fd)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | _STATE_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        if not create:
            return None
        raise
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise LaunchFailed("grok-cli state: unsafe path")
        return fd
    except BaseException:
        os.close(fd)
        raise


@_state_io
def _close_state_fd(fd: int) -> None:
    os.close(fd)


@contextmanager
def _open_runs_dir(work_root: Path, *, create: bool) -> Iterator[int | None]:
    with ExitStack() as dirs:
        root_fd = _open_dir_nofollow(work_root, dir_fd=None, create=create)
        if root_fd is None:
            yield None
            return
        dirs.callback(_close_state_fd, root_fd)
        runs_fd = _open_dir_nofollow("runs", dir_fd=root_fd, create=create)
        if runs_fd is not None:
            dirs.callback(_close_state_fd, runs_fd)
        yield runs_fd


def _file_stamp(info: os.stat_result) -> _FileStamp:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@_state_io
def _stat_regular_stamp(runs_fd: int, name: str) -> _FileStamp | None:
    try:
        info = os.lstat(name, dir_fd=runs_fd)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise LaunchFailed("grok-cli state: unsafe path")
    return _file_stamp(info)


def _lstat_regular(runs_fd: int, name: str) -> bool:
    return _stat_regular_stamp(runs_fd, name) is not None


@_state_io
def _thread_lock_for(runs_fd: int, lock_name: str) -> threading.Lock:
    info = os.fstat(runs_fd)
    key = (info.st_dev, info.st_ino, lock_name)
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.Lock())


@_state_io
def _acquire_run_lock(runs_fd: int, lock_name: str) -> int:
    _lstat_regular(runs_fd, lock_name)
    fd = os.open(lock_name, os.O_RDWR | os.O_CREAT | _STATE_FLAGS, 0o600, dir_fd=runs_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchFailed("grok-cli state: unsafe path")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _locked_run_file(runs_fd: int, lock_name: str) -> Iterator[None]:
    with _thread_lock_for(runs_fd, lock_name):
        fd = _acquire_run_lock(runs_fd, lock_name)
        try:
            yield
        finally:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            _close_state_fd(fd)


@_state_io
def _read_state_bytes_with_stamp(runs_fd: int, state_name: str) -> tuple[bytes, _FileStamp] | None:
    if not _lstat_regular(runs_fd, state_name):
        return None
    try:
        fd = os.open(state_name, os.O_RDONLY | _STATE_FLAGS, dir_fd=runs_fd)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise LaunchFailed("grok-cli state: unsafe path")
        raw = bytearray()
        limit = MAX_STATE_BYTES + 1
        while len(raw) < limit and (chunk := os.read(fd, limit - len(raw))):
            raw.extend(chunk)
        return bytes(raw), _file_stamp(info)
    finally:
        os.close(fd)


def _read_state_bytes(runs_fd: int, state_name: str) -> bytes | None:
    loaded = _read_state_bytes_with_stamp(runs_fd, state_name)
    return None if loaded is None else loaded[0]


@_state_io
def _write_state_bytes(runs_fd: int, stem: str, state_name: str, raw: bytes) -> None:
    _lstat_regular(runs_fd, state_name)
    tmp = f".{stem}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _STATE_FLAGS
    fd = os.open(tmp, flags, 0o600, dir_fd=runs_fd)
    try:
        try:
            os.fchmod(fd, 0o600)
            remaining = memoryview(raw)
            while remaining:
                written = os.write(fd, remaining)
                if not written:
                    raise RunnerOutage("grok-cli state: io-error")
                remaining = remaining[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        _lstat_regular(runs_fd, state_name)
        os.replace(tmp, state_name, src_dir_fd=runs_fd, dst_dir_fd=runs_fd)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp, dir_fd=runs_fd)
        raise
    os.fsync(runs_fd)


@dataclass(frozen=True)
class CliCapabilities:
    cloud_get: bool
    cloud_list: bool
    stop_command: tuple[str, ...] | None
    probe_error: str | None = None


@dataclass(frozen=True)
class AttendedStopReceipt:
    run_id: str
    account: str
    remote_terminal_confirmed: bool

    def __post_init__(self) -> None:
        _require_nonempty_token(self.run_id, "run_id", allow_leading_dash=False)
        _require_nonempty_token(self.account, "account")
        if not isinstance(self.remote_terminal_confirmed, bool):
            raise ValueError("remote_terminal_confirmed must be a bool")


@dataclass(frozen=True)
class CapabilityAssessment:
    unattended_capable: bool
    can_observe: bool
    can_stop: bool
    stop_command: tuple[str, ...] | None
    attended_stop_receipt_seen: bool
    refusal_reasons: tuple[str, ...]


@dataclass(frozen=True)
class GrokCliLifecycleConfig:
    cli_binary: str
    home: Path
    timeout_seconds: float = 20.0
    max_output_bytes: int = 65536
    max_list_pages: int = 5
    max_list_items: int = 200
    confirm_polls: int = 1
    extra_env: Mapping[str, str] = field(default_factory=dict)
    cli_version: str = "unknown"
    work_root: Path | None = None

    def __post_init__(self) -> None:
        _require_nonempty_token(self.cli_binary, "cli_binary")
        if not isinstance(self.home, Path):
            object.__setattr__(self, "home", Path(self.home))
        if not _is_encodable_token(str(self.home)):
            raise ValueError("home must be an encodable path")
        if self.work_root is not None:
            if not isinstance(self.work_root, (str, Path)):
                raise ValueError("work_root must be a path or None")
            _require_nonempty_token(str(self.work_root), "work_root")
            object.__setattr__(self, "work_root", Path(self.work_root))
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a positive finite number")
        _require_positive_int(self.max_output_bytes, "max_output_bytes")
        _require_positive_int(self.max_list_pages, "max_list_pages")
        _require_positive_int(self.max_list_items, "max_list_items")
        _require_positive_int(self.confirm_polls, "confirm_polls")
        if _publishable(self.cli_version, _LABEL_PATTERN) is None:
            raise ValueError("cli_version must be a label of at most 64 characters from [A-Za-z0-9._+-]")

        frozen_extra: dict[str, str] = {}
        for name, value in self.extra_env.items():
            if not isinstance(name, str) or not name or "=" in name or "\x00" in name or not _is_encodable_token(name):
                raise ValueError("extra_env keys must be valid environment variable names")
            if not isinstance(value, str) or "\x00" in value or not _is_encodable_token(value):
                raise ValueError("extra_env values must be strings without NUL bytes")
            if _is_forbidden_env_name(name):
                raise ValueError(f"forbidden environment override: {name}")
            frozen_extra[name] = value
        object.__setattr__(self, "extra_env", MappingProxyType(frozen_extra))


@dataclass(frozen=True)
class _CliResult:
    ok: bool
    stdout: str = ""
    error_reason: str | None = None


@dataclass(frozen=True)
class BoundRecordPair:
    """Transient private output for the pinned decoder. Never persisted."""
    error: str | None = None
    limit: int = 20
    get_raw: str = field(default="", repr=False)
    list_raw: str = field(default="", repr=False)


@dataclass(frozen=True)
class _StopAck:
    acknowledged: bool
    error: str | None = None


@dataclass(frozen=True)
class _RunRecord:
    run_id: str
    account: str
    status: str
    status_class: _StatusClass
    # "" means the remote value was present but failed validation.
    labels: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _GetEvidence:
    record: _RunRecord | None = None
    error: str | None = None


@dataclass(frozen=True)
class _ListEvidence:
    matches: tuple[_RunRecord, ...] = ()
    truncated: bool = False
    error: str | None = None


def build_child_env(config: GrokCliLifecycleConfig, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    env = {
        name: value
        for name, value in source.items()
        if (name in _CLI_ENV_ALLOWLIST or name.startswith("LC_")) and not _is_forbidden_env_name(name)
    }
    env.update(config.extra_env)
    env["HOME"] = str(config.home)
    return env


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _run_cli(config: GrokCliLifecycleConfig, args: Sequence[str]) -> _CliResult:
    signin = tuple(args) == _WHOAMI_COMMAND
    env = (
        {"PATH": "/usr/bin:/bin", "HOME": str(config.home), "GROK_HOME": config.extra_env["GROK_HOME"]}
        if signin else build_child_env(config)
    )
    try:
        proc = subprocess.Popen(
            [config.cli_binary, *args],
            cwd=config.home if signin else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            close_fds=True,
            start_new_session=True,
        )
    except OSError:
        return _CliResult(ok=False, error_reason="cli-failed")

    assert proc.stdout is not None and proc.stderr is not None
    stdout_buf, stderr_buf = bytearray(), bytearray()
    cap = config.max_output_bytes
    deadline = time.monotonic() + config.timeout_seconds
    oversize = timed_out = False

    selector = selectors.DefaultSelector()
    try:
        selector.register(proc.stdout, selectors.EVENT_READ, data=stdout_buf)
        selector.register(proc.stderr, selectors.EVENT_READ, data=stderr_buf)

        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            events = selector.select(timeout=remaining)
            if not events:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                continue
            for key, _mask in events:
                buf: bytearray = key.data
                read_limit = min(8192, cap + 1 - (len(stdout_buf) + len(stderr_buf)))
                try:
                    chunk = os.read(key.fd, max(1, read_limit))
                except OSError:
                    chunk = b""
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                buf.extend(chunk)
                if len(stdout_buf) + len(stderr_buf) > cap:
                    oversize = True
                    break
            if oversize:
                break

        if timed_out or oversize:
            _terminate_process(proc)
        else:
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_process(proc)
    finally:
        if proc.poll() is None:
            _terminate_process(proc)
        selector.close()
        proc.stdout.close()
        proc.stderr.close()

    if timed_out:
        return _CliResult(ok=False, error_reason="timeout")
    if oversize:
        return _CliResult(ok=False, error_reason="oversize")
    if proc.returncode != 0:
        stderr_text = stderr_buf.decode("utf-8", errors="replace")
        reason = "auth-failed" if _AUTH_ERROR_PATTERN.search(stderr_text) else "cli-failed"
        return _CliResult(ok=False, error_reason=reason)
    try:
        return _CliResult(ok=True, stdout=stdout_buf.decode("utf-8"))
    except UnicodeDecodeError:
        return _CliResult(ok=False, error_reason="malformed")


def _parse_run_record(raw: object) -> _RunRecord | None:
    if not isinstance(raw, dict):
        return None
    run_id, account, status = raw.get(SCHEMA_RUN_ID_KEY), raw.get(SCHEMA_ACCOUNT_KEY), raw.get(SCHEMA_STATUS_KEY)
    if not (isinstance(run_id, str) and isinstance(account, str) and isinstance(status, str)):
        return None
    if not run_id.strip() or not account.strip():
        return None
    status_class: _StatusClass = (
        "active" if status in ACTIVE_STATUSES else "ended" if status in ENDED_STATUSES else "unrecognized"
    )
    labels = {
        key: publishable(raw[key]) or ""
        for key, publishable in _REMOTE_LABELS.items()
        if raw.get(key) is not None
    }
    return _RunRecord(run_id=run_id, account=account, status=status, status_class=status_class, labels=labels)


def _merge_label(records: Sequence[_RunRecord], key: str) -> tuple[AttributionState, str | None]:
    reported = {record.labels[key] for record in records if key in record.labels}
    if not reported or reported == {""}:
        return "unknown", None
    if len(reported) > 1:
        return "conflicting", None
    return "observed", reported.pop()


def _attributed(base: RunObservation, records: Sequence[_RunRecord]) -> RunObservation:
    model_status, model = _merge_label(records, SCHEMA_SERVED_MODEL_KEY)
    effort_status, effort = _merge_label(records, SCHEMA_SERVED_EFFORT_KEY)
    if model_status == "conflicting" and effort_status == "observed":
        effort_status, effort = "conflicting", None

    def evidence(key: str) -> EvidenceState:
        return "observed" if _merge_label(records, key)[0] == "observed" else "unknown"

    return replace(
        base,
        served=ServedAttribution(model, effort, model_status, effort_status),
        activity_evidence=evidence(SCHEMA_ACTIVITY_EVIDENCE_KEY),
        execution_evidence=evidence(SCHEMA_EXECUTION_EVIDENCE_KEY),
        machine=_merge_label(records, SCHEMA_MACHINE_KEY)[1] or "unknown",
        cli_version=_merge_label(records, SCHEMA_CLI_VERSION_KEY)[1] or "unknown",
    )


def _parse_get(result: _CliResult, expected_run_id: str) -> _GetEvidence:
    if not result.ok:
        return _GetEvidence(error=result.error_reason or "cli-failed")
    if not result.stdout.strip():
        return _GetEvidence(error="no-remote-evidence")
    try:
        payload = _loads_strict_json(result.stdout)
    except (ValueError, RecursionError):
        return _GetEvidence(error="malformed")
    record = _parse_run_record(payload)
    if record is None or record.run_id != expected_run_id:
        return _GetEvidence(error="malformed")
    return _GetEvidence(record=record)


def _observe_list(config: GrokCliLifecycleConfig, expected_run_id: str) -> _ListEvidence:
    matches: list[_RunRecord] = []
    cursor: str | None = None
    pages_read = total_items = 0

    while True:
        args: list[str] = [*CLI_COMMANDS["list"], *CLI_FORMAT_ARGS]
        if cursor is not None:
            args.extend((CLI_CURSOR_FLAG, cursor))
        result = _run_cli(config, args)
        pages_read += 1

        if not result.ok:
            return _ListEvidence(matches=tuple(matches), error=result.error_reason or "cli-failed")
        if not result.stdout.strip():
            return _ListEvidence(matches=tuple(matches), error="no-remote-evidence")
        try:
            payload = _loads_strict_json(result.stdout)
        except (ValueError, RecursionError):
            return _ListEvidence(matches=tuple(matches), error="malformed")

        if (
            not isinstance(payload, dict)
            or SCHEMA_LIST_RUNS_KEY not in payload
            or SCHEMA_LIST_NEXT_CURSOR_KEY not in payload
        ):
            return _ListEvidence(matches=tuple(matches), error="malformed")

        runs, next_cursor = payload[SCHEMA_LIST_RUNS_KEY], payload[SCHEMA_LIST_NEXT_CURSOR_KEY]
        if not isinstance(runs, list):
            return _ListEvidence(matches=tuple(matches), error="malformed")
        if next_cursor is not None and (
            not isinstance(next_cursor, str)
            or not next_cursor.strip()
            or next_cursor.startswith("-")
            or any(ch in next_cursor for ch in ("\x00", "\n", "\r"))
            or not _is_encodable_token(next_cursor)
        ):
            return _ListEvidence(matches=tuple(matches), error="malformed")

        for item in runs:
            total_items += 1
            if total_items > config.max_list_items:
                return _ListEvidence(matches=tuple(matches), truncated=True)
            record = _parse_run_record(item)
            if record is None:
                return _ListEvidence(matches=tuple(matches), error="malformed")
            if record.run_id == expected_run_id:
                matches.append(record)

        if next_cursor is None:
            return _ListEvidence(matches=tuple(matches))
        if pages_read >= config.max_list_pages:
            return _ListEvidence(matches=tuple(matches), truncated=True)
        cursor = next_cursor


def _account_matches(remote_account: str, bound: BoundRun, account_sha256: str | None) -> bool:
    expected = _sha256_hex(bound.account) if account_sha256 is None else account_sha256
    try:
        actual = _sha256_hex(remote_account)
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(actual, expected)


def _classify_observation(
    bound: BoundRun,
    get_ev: _GetEvidence,
    list_ev: _ListEvidence,
    *,
    account_sha256: str | None = None,
) -> RunObservation:
    def obs(state: RunState, reason: str, remote_status: str = "unknown") -> RunObservation:
        return RunObservation(
            state, reason, _publish_account(bound.account), _published_run_id(bound.run_id), remote_status, bound.requested
        )

    def matched(state: RunState, remote_status: str) -> RunObservation:
        list_complete = list_ev.error is None and not list_ev.truncated
        records = [
            record
            for record, valid_source in ((get_rec, True), (list_rec, list_complete))
            if record is not None and valid_source and record.status_class != "unrecognized"
        ]
        return _attributed(obs(state, "matched", remote_status), records)

    get_rec = get_ev.record
    if get_rec is not None and not _account_matches(get_rec.account, bound, account_sha256):
        return obs("conflicting", "account-mismatch")
    if any(not _account_matches(match.account, bound, account_sha256) for match in list_ev.matches):
        return obs("conflicting", "account-mismatch")
    if len(list_ev.matches) > 1:
        return obs("conflicting", "duplicate-attempts")

    list_rec = list_ev.matches[0] if list_ev.matches else None
    if (
        get_rec is not None
        and list_rec is not None
        and {get_rec.status_class, list_rec.status_class} == {"active", "ended"}
    ):
        return obs("conflicting", "get-list-disagree")

    if (
        get_rec is not None
        and get_rec.status_class == "ended"
        and list_ev.error is None
        and not list_ev.truncated
        and list_rec is not None
        and list_rec.status_class == "ended"
    ):
        return matched("ended", get_rec.status)

    if get_rec is not None and get_rec.status_class == "active":
        return matched("active", get_rec.status)
    if list_rec is not None and list_rec.status_class == "active":
        return matched("active", list_rec.status)

    errors = {err for err in (get_ev.error, list_ev.error) if err is not None}
    for code in ("auth-failed", "timeout", "oversize", "malformed"):
        if code in errors:
            return obs("unknown", code)
    if (get_rec is not None and get_rec.status_class == "unrecognized") or (
        list_rec is not None and list_rec.status_class == "unrecognized"
    ):
        return obs("unknown", "unrecognized-status")
    if list_ev.truncated:
        return obs("unknown", "list-truncated")
    for code in ("no-remote-evidence", "cli-failed"):
        if code in errors:
            return obs("unknown", code)
    return obs("unknown", "not-listed")


def _parse_stop_ack(
    result: _CliResult,
    bound: BoundRun,
    *,
    account_sha256: str | None = None,
) -> _StopAck:
    if not result.ok:
        return _StopAck(False, result.error_reason or "cli-failed")
    if not result.stdout.strip():
        return _StopAck(False, "no-ack")
    try:
        payload = _loads_strict_json(result.stdout)
    except (ValueError, RecursionError):
        return _StopAck(False, "malformed")
    if not isinstance(payload, dict):
        return _StopAck(False, "malformed")
    run_id, account = payload.get(SCHEMA_RUN_ID_KEY), payload.get(SCHEMA_ACCOUNT_KEY)
    if not (isinstance(run_id, str) and isinstance(account, str)):
        return _StopAck(False, "malformed")
    if run_id != bound.run_id or not _account_matches(account, bound, account_sha256):
        return _StopAck(False, "mismatched-ack")
    acknowledged, status = payload.get(SCHEMA_STOP_ACK_KEY), payload.get(SCHEMA_STATUS_KEY)
    if (acknowledged is not None and not isinstance(acknowledged, bool)) or (
        status is not None and not isinstance(status, str)
    ):
        return _StopAck(False, "malformed")
    if acknowledged is False or not (acknowledged is True or status in STOP_ACK_STATUSES):
        return _StopAck(False, "not-acknowledged")
    return _StopAck(True)


def _unconfirmed_stop_reason(post: RunObservation, ack: _StopAck) -> str:
    if post.state != "active":
        return post.reason
    if ack.acknowledged:
        return "acknowledged-still-active"
    if ack.error == "no-ack":
        return "local-exit-still-active"
    return f"stop-{ack.error}-still-active"


def _parse_cloud_help(text: str) -> CliCapabilities:
    found: set[str] = set()
    in_commands = False
    command_indent: str | None = None
    block_described: set[str] = set()
    block_bare: set[str] = set()
    block_has_described = False
    block_has_other = False

    def flush_block() -> None:
        nonlocal command_indent, block_has_described, block_has_other
        if block_has_described:
            found.update(block_described)
        elif not block_has_other:
            found.update(block_bare)
        block_described.clear()
        block_bare.clear()
        command_indent = None
        block_has_described = False
        block_has_other = False

    for raw_line in text.split("\n"):
        line = raw_line.rstrip(" \t\r")
        if not line.strip():
            flush_block()
            in_commands = False
            continue
        stripped_left = line.lstrip(" \t")
        indent = line[: len(line) - len(stripped_left)]
        if not indent:
            flush_block()
            in_commands = bool(_COMMANDS_HEADER_PATTERN.match(stripped_left))
            continue
        if not in_commands:
            continue
        if command_indent is None:
            command_indent = indent
        if indent != command_indent:
            block_has_other = True
            continue
        described_match = _HELP_COMMAND_ENTRY_PATTERN.match(stripped_left)
        if described_match is not None:
            block_has_described = True
            token = described_match.group("cmd")
            if token in _KNOWN_HELP_SUBCOMMANDS:
                block_described.add(token)
            continue
        bare_match = _HELP_BARE_COMMAND_PATTERN.match(stripped_left)
        if bare_match is not None:
            token = bare_match.group("cmd")
            if token in _KNOWN_HELP_SUBCOMMANDS:
                block_bare.add(token)
            continue
        block_has_other = True

    flush_block()

    stop_command: tuple[str, ...] | None = None
    for name in ("stop", "cancel"):
        if name in found:
            stop_command = _KNOWN_STOP_COMMANDS[name]
            break

    return CliCapabilities(
        cloud_get="get" in found,
        cloud_list="list" in found,
        stop_command=stop_command,
        probe_error=None,
    )


def assess_capability(
    caps: CliCapabilities,
    attended_receipt: AttendedStopReceipt | None = None,
) -> CapabilityAssessment:
    probe_ok = caps.probe_error is None
    can_observe = probe_ok and caps.cloud_get and caps.cloud_list
    valid_stop = caps.stop_command if (probe_ok and caps.stop_command in _KNOWN_STOP_COMMANDS.values()) else None
    can_stop = valid_stop is not None
    unattended_capable = can_observe and can_stop and probe_ok

    reasons: list[str] = []
    if caps.probe_error is not None:
        code = caps.probe_error if caps.probe_error in _PROBE_ERROR_CODES else "cli-failed"
        reasons.append(f"probe-{code}")
    else:
        if not caps.cloud_get:
            reasons.append("missing-cloud-get")
        if not caps.cloud_list:
            reasons.append("missing-cloud-list")
        if not can_stop:
            reasons.append("missing-remote-stop-command")
    if attended_receipt is not None and not can_stop:
        reasons.append("attended-receipt-not-unattended-capability")

    return CapabilityAssessment(
        unattended_capable=unattended_capable,
        can_observe=can_observe,
        can_stop=can_stop,
        stop_command=valid_stop,
        attended_stop_receipt_seen=attended_receipt is not None,
        refusal_reasons=tuple(reasons),
    )


class GrokCliLifecycle:
    def __init__(self, config: GrokCliLifecycleConfig) -> None:
        self._config = config
        self._bindings: dict[str, BoundRun] = {}
        self._described: dict[str, AgentInfo] = {}
        self._binding_versions: dict[str, int] = {}

    @property
    def work_root(self) -> Path | None:
        return self._config.work_root

    def profile_key(self) -> ProfileKey | None:
        """Measure the directories this lifecycle's commands use now, or None unless both are isolated."""
        grok_home = self._config.extra_env.get("GROK_HOME")
        key = measure_profile(ChildProfile(self._config.home, grok_home)) if grok_home else None
        return key if type(key) is ProfileKey else None

    def read_signin(self, expected: ProfileKey) -> tuple[int, bytes]:
        """Return only the sign-in flags for this exact profile. No identity or billing inference."""
        refused = (1, b"")
        if self._config.cli_version != "2.0.25" or type(expected) is not ProfileKey or self.profile_key() != expected:
            return refused
        config = replace(self._config, max_output_bytes=min(self._config.max_output_bytes, 65536))
        result = _run_cli(config, _WHOAMI_COMMAND)
        if not result.ok or self.profile_key() != expected:
            return refused
        data = _decode_json_bytes(result.stdout.encode("utf-8"))
        if isinstance(data, dict):
            if data.get("status") == "authenticated" and data.get("isAuthenticated") is True:
                return 0, b'{"status":"authenticated","isAuthenticated":true}'
            if data.get("status") == "unauthenticated" and data.get("isAuthenticated") is False:
                return 0, b'{"status":"unauthenticated","isAuthenticated":false}'
        return refused

    def register_run(self, bound: BoundRun) -> None:
        if not isinstance(bound, BoundRun):
            raise ValueError("bound must be a BoundRun")
        if self._config.work_root is not None:
            persisted = replace(bound, account=_publish_account(bound.account))
            self._write_state_entry(_LoadedState(PersistedRunState(persisted), _sha256_hex(bound.account)))
            return
        self._bindings[bound.agent_id] = bound
        self._described.pop(bound.agent_id, None)
        self._binding_versions[bound.agent_id] = self._binding_versions.get(bound.agent_id, 0) + 1

    def load_state(self, agent_id: str) -> PersistedRunState | None:
        entry = self._load_state_entry(agent_id)
        return None if entry is None else entry.state

    def _load_state_snapshot(self, agent_id: str) -> _StateSnapshot | None:
        _, state_name, lock_name = _state_file_names(agent_id)
        root = self._config.work_root
        if root is None:
            return None
        with _open_runs_dir(root, create=False) as runs_fd:
            if runs_fd is None:
                return None
            has_lock = _lstat_regular(runs_fd, lock_name)
            has_state = _lstat_regular(runs_fd, state_name)
            if not has_lock and not has_state:
                return None
            with _locked_run_file(runs_fd, lock_name):
                loaded = _read_state_bytes_with_stamp(runs_fd, state_name)
                if loaded is None:
                    return None
                raw, stamp = loaded
                return _StateSnapshot(_deserialize_state(raw, agent_id), stamp)

    def _load_state_entry(self, agent_id: str) -> _LoadedState | None:
        snapshot = self._load_state_snapshot(agent_id)
        return None if snapshot is None else snapshot.entry

    def _write_state_entry(self, loaded: _LoadedState) -> None:
        raw = _serialize_state(loaded)
        stem, state_name, lock_name = _state_file_names(loaded.state.bound.agent_id)
        root = self._config.work_root
        if root is None:
            return
        with _open_runs_dir(root, create=True) as runs_fd:
            assert runs_fd is not None
            with _locked_run_file(runs_fd, lock_name):
                _write_state_bytes(runs_fd, stem, state_name, raw)

    def _update_state_entry(
        self, agent_id: str, updater: Callable[[_LoadedState | None], _LoadedState | None]
    ) -> _LoadedState | None:
        stem, state_name, lock_name = _state_file_names(agent_id)
        root = self._config.work_root
        if root is None:
            return None
        with _open_runs_dir(root, create=True) as runs_fd:
            assert runs_fd is not None
            with _locked_run_file(runs_fd, lock_name):
                raw = _read_state_bytes(runs_fd, state_name)
                current = None if raw is None else _deserialize_state(raw, agent_id)
                updated = updater(current)
                if updated is None:
                    return current
                _check_state(updated, agent_id)
                _write_state_bytes(runs_fd, stem, state_name, _serialize_state(updated))
                return updated

    def probe_capabilities(self) -> CliCapabilities:
        result = _run_cli(self._config, CLI_HELP_ARGS)
        if not result.ok:
            return CliCapabilities(
                cloud_get=False,
                cloud_list=False,
                stop_command=None,
                probe_error=result.error_reason or "cli-failed",
            )
        return _parse_cloud_help(result.stdout)

    def _resolve_binding(self, agent_id: str) -> _BoundTarget | None:
        if self._config.work_root is not None:
            snapshot = self._load_state_snapshot(agent_id)
            if snapshot is None:
                return None
            return _BoundTarget(snapshot.entry.state.bound, snapshot.entry.account_sha256, snapshot=snapshot)
        bound = self._bindings.get(agent_id)
        if bound is None:
            return None
        return _BoundTarget(bound, _sha256_hex(bound.account), version=self._binding_versions.get(agent_id, 0))

    def _persist_bound(
        self,
        expected: _StateSnapshot,
        update: Callable[[PersistedRunState], PersistedRunState],
    ) -> _StateSnapshot | None:
        root = self._config.work_root
        if root is None:
            return None
        agent_id = expected.entry.state.bound.agent_id
        stem, state_name, lock_name = _state_file_names(agent_id)
        with _open_runs_dir(root, create=False) as runs_fd:
            if runs_fd is None:
                return None
            has_lock = _lstat_regular(runs_fd, lock_name)
            has_state = _lstat_regular(runs_fd, state_name)
            if not has_lock and not has_state:
                return None
            with _locked_run_file(runs_fd, lock_name):
                loaded = _read_state_bytes_with_stamp(runs_fd, state_name)
                if loaded is None:
                    return None
                raw, stamp = loaded
                current = _deserialize_state(raw, agent_id)
                if current != expected.entry or stamp != expected.stamp:
                    return None
                updated = _LoadedState(update(current.state), current.account_sha256)
                _check_state(updated, agent_id)
                _write_state_bytes(runs_fd, stem, state_name, _serialize_state(updated))
                new_stamp = _stat_regular_stamp(runs_fd, state_name)
                return None if new_stamp is None else _StateSnapshot(updated, new_stamp)

    def _matching_target(self, expected: BoundRun) -> _BoundTarget | None:
        target = self._resolve_binding(expected.agent_id)
        if (
            target is None
            or target.bound.run_id != expected.run_id
            or target.bound.requested != expected.requested
            or not _account_matches(expected.account, target.bound, target.account_sha256)
        ):
            return None
        return target

    def bound_snapshot(self, expected: BoundRun) -> object | None:
        """Return an opaque token for a matching lifecycle binding, or None on mismatch or read error."""
        if type(expected) is not BoundRun:
            return None
        try:
            return self._matching_target(expected)
        except (LaunchFailed, RunnerOutage, ValueError):
            return None

    def conflicts_with(self, expected: BoundRun) -> bool:
        """Report whether the run is bound to anything other than ``expected``. An unbound run is no conflict."""
        return self.is_bound(expected.agent_id) and self.bound_snapshot(expected) is None

    def is_bound(self, agent_id: str) -> bool:
        return self._resolve_binding(agent_id) is not None

    def read_bound_pair(self, expected: BoundRun, *, profile_key: ProfileKey) -> BoundRecordPair:
        """Read the pinned CLI's flat pair for an independently recorded attempt.

        Re-check the receipt after each command, without holding a lock over
        provider I/O. A concurrent replacement invalidates both observations.
        """
        if self._config.cli_version != "2.0.25":
            return BoundRecordPair("unsupported-cli-version")
        # Use the launch-time directory identities, never the current pool ranking.
        if type(profile_key) is not ProfileKey or self.profile_key() != profile_key:
            return BoundRecordPair("absent-binding")
        target = self._matching_target(expected)
        if target is None:
            return BoundRecordPair("absent-binding")
        limit = min(20, self._config.max_list_items)
        get = _run_cli(self._config, (*CLI_COMMANDS["get"], target.bound.run_id, *CLI_FORMAT_ARGS))
        if not get.ok:
            return BoundRecordPair(get.error_reason or "cli-failed")
        if self._resolve_binding(expected.agent_id) != target or self.profile_key() != profile_key:
            return BoundRecordPair("absent-binding")
        listing = _run_cli(self._config, (
            *CLI_COMMANDS["list"], "--limit", str(limit), "--status", "all", *CLI_FORMAT_ARGS,
        ))
        if not listing.ok:
            return BoundRecordPair(listing.error_reason or "cli-failed")
        if self._resolve_binding(expected.agent_id) != target or self.profile_key() != profile_key:
            return BoundRecordPair("absent-binding")
        return BoundRecordPair(limit=limit, get_raw=get.stdout, list_raw=listing.stdout)

    def _observe_binding(self, target: _BoundTarget) -> tuple[RunObservation, _BoundTarget]:
        bound = target.bound
        get_result = _run_cli(self._config, (*CLI_COMMANDS["get"], bound.run_id, *CLI_FORMAT_ARGS))
        get_ev = _parse_get(get_result, bound.run_id)
        list_ev = _observe_list(self._config, bound.run_id)
        observation = _classify_observation(bound, get_ev, list_ev, account_sha256=target.account_sha256)
        if self._config.work_root is not None:
            if target.snapshot is None:
                return observation, target

            def _apply_observation(state: PersistedRunState) -> PersistedRunState:
                if observation.reason == "matched":
                    return replace(
                        state,
                        observation=observation,
                        machine=observation.machine,
                        cli_version=observation.cli_version,
                    )
                return replace(state, observation=observation)

            next_snapshot = self._persist_bound(target.snapshot, _apply_observation)
            return observation, replace(target, snapshot=next_snapshot)
        if observation.reason == "matched" and self._binding_versions.get(bound.agent_id, 0) == target.version:
            next_version = (target.version or 0) + 1
            self._described[bound.agent_id] = AgentInfo(observation.machine, self._version(observation.cli_version))
            self._binding_versions[bound.agent_id] = next_version
            return observation, replace(target, version=next_version)
        return observation, target

    def observe_run(self, agent_id: str) -> RunObservation:
        target = self._resolve_binding(agent_id)
        if target is None:
            return RunObservation("unknown", "unbound-run", "", "", "unknown")
        observation, _ = self._observe_binding(target)
        return observation

    def _version(self, remote_cli_version: str) -> str:
        version = remote_cli_version if remote_cli_version != "unknown" else self._config.cli_version
        return f"grok-cli-{version}"

    def describe(self, agent_id: str) -> AgentInfo:
        if self._config.work_root is not None:
            state = self.load_state(agent_id)
            if state is None:
                return AgentInfo("unknown", self._version("unknown"))
            return AgentInfo(state.machine, self._version(state.cli_version))
        return self._described.get(agent_id) or AgentInfo("unknown", self._version("unknown"))

    def status(self, agent_id: str) -> AgentStatus:
        return "ended" if self.observe_run(agent_id).state == "ended" else "running"

    def _persist_stop(self, target: _BoundTarget, outcome: StopOutcome) -> None:
        if target.snapshot is not None:
            self._persist_bound(target.snapshot, lambda state: replace(state, stop=outcome))

    def stop_run(
        self, agent_id: str, *, attended_receipt: AttendedStopReceipt | None = None,
        profile_key: ProfileKey | None = None, expected: BoundRun | None = None,
        login_unchanged: Callable[[], bool] = lambda: True,
    ) -> StopOutcome:
        """Stop the bound run, or only ``expected`` when given.

        Raise if the profile is or becomes other than ``profile_key``, or its login changes.
        """
        def check_profile() -> None:
            if (profile_key is not None and self.profile_key() != profile_key) or not login_unchanged():
                raise RunnerOutage("stop-unconfirmed: changed-profile")

        check_profile()
        target = self._resolve_binding(agent_id) if expected is None else self._matching_target(expected)
        assessment = assess_capability(self.probe_capabilities(), attended_receipt=attended_receipt)
        if not assessment.unattended_capable or assessment.stop_command is None:
            outcome = StopOutcome("refused", False, False, ", ".join(assessment.refusal_reasons), None, False)
            if target is not None:
                self._persist_stop(target, outcome)
            return outcome

        if target is None:
            unbound = RunObservation("unknown", "unbound-run", "", "", "unknown")
            return StopOutcome("unconfirmed", False, False, "unbound-run", unbound, False)

        check_profile()
        pre, target = self._observe_binding(target)
        check_profile()
        if pre.state == "ended":
            outcome = StopOutcome("already-ended", True, False, "already-ended", pre, False)
        elif pre.state == "conflicting" or pre.reason in _PRECHECK_SKIP_STOP_REASONS:
            outcome = StopOutcome("unconfirmed", False, False, pre.reason, pre, False)
        else:
            ack = _parse_stop_ack(
                _run_cli(self._config, (*assessment.stop_command, target.bound.run_id, *CLI_FORMAT_ARGS)),
                target.bound,
                account_sha256=target.account_sha256,
            )
            for _ in range(self._config.confirm_polls):
                post, target = self._observe_binding(target)
                if post.state == "ended" or post.reason in _CONFIRM_STOP_EARLY_REASONS:
                    break
            check_profile()
            if post.state == "ended":
                outcome = StopOutcome("confirmed", True, ack.acknowledged, "confirmed", post, True)
            else:
                reason = _unconfirmed_stop_reason(post, ack)
                outcome = StopOutcome("unconfirmed", False, ack.acknowledged, reason, post, True)

        self._persist_stop(target, outcome)
        return outcome

    def stop(
        self, agent_id: str, *, attended_receipt: AttendedStopReceipt | None = None,
        profile_key: ProfileKey | None = None, expected: BoundRun | None = None,
        login_unchanged: Callable[[], bool] = lambda: True,
    ) -> None:
        outcome = self.stop_run(
            agent_id, attended_receipt=attended_receipt, profile_key=profile_key, expected=expected,
            login_unchanged=login_unchanged,
        )
        if outcome.status == "refused":
            raise LaunchFailed(f"unattended-stop-refused: {outcome.reason}")
        if not outcome.confirmed:
            raise RunnerOutage(f"stop-unconfirmed: {outcome.reason}")
