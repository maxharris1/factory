from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
import errno
import fcntl
import hashlib
import http.client
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import socket
import ssl
import tempfile
import threading
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeVar
import urllib.error
import urllib.parse
import urllib.request

from lib import qa_capabilities
from lib.factory_md import QaConfig
from lib.qa_capabilities import APP_SERVICES, DATASTORE, UNAVAILABLE, Capability
from lib.qa_observations import DETAIL_CAP, Observations, ProbeJob, needs_docker, read_observations
from lib.qa_runners import (
    ActivityEntry,
    ActivityKind,
    AgentInfo,
    AgentStatus,
    Lane,
    LaunchError,
    LaunchFailed,
    Launched,
    Runner,
    RunnerOutage,
    UsageLimit,
    keeping_uncertain,
    register,
    submission_uncertain,
    uncertain_submission,
)
from lib.qa_runners.pool import AccountStateReader
from lib.redact import redact

if TYPE_CHECKING:
    from lib.qa_runners.grok_cli import GrokCliTransport, PersonalCliSource, ProductionOptIn, TransportStatus
    from lib.qa_runners.grok_cli_accounts import ProfileKey

RUNNER_NAME = "cursor-cloud"
METERED_API_LAUNCH_DISABLED_REASON = (
    "cursor-cloud metered API launches are disabled; no personal CLI transport is configured"
)


class LocalCursorRefusal(RunnerOutage):
    """A fresh launch refused by local policy before submission."""


class MeteredApiLaunchDisabled(LocalCursorRefusal):
    pass


DEFAULT_API_BASE = "https://api.cursor.com"
KEY_ENV_VAR = "ORCH_QA_CURSOR_API_KEY_ENV"
DEFAULT_KEY_ENV = "CURSOR_API_KEY"
WORK_ROOT_ENV = "ORCH_QA_CURSOR_WORK_ROOT"
DEFAULT_WORK_ROOT = Path("/tmp") / "factory-qa-cursor"
API_VERSION = "cursor-api-v1"
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_LAUNCH_TIMEOUT_SECONDS = 30.0
OBSERVATION_PREFIX = "qa-observation:"
MAX_OBSERVATION_LINES = 256
DEFAULT_COLLECTION_TIMEOUT_SECONDS = 600.0
DEFAULT_COLLECTION_POLL_INTERVAL_SECONDS = 5.0
_COLLECTION_NEXT_STEP = "inspect the agent conversation and re-run the lane"
_DOCKER_LIMITATION = "Cursor cloud lanes are Docker-free. Use Docker-free boot, doctor and seed commands."
CURSOR_CLOUD_LIMITS: Mapping[str, str] = MappingProxyType(
    {APP_SERVICES: _DOCKER_LIMITATION, DATASTORE: _DOCKER_LIMITATION}
)

_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_ERROR_DETAIL_CHARS = 200
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ENV_NAME_PATTERN = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_USAGE_PATTERN = re.compile(
    r"(?:usage\s+limit|quota|rate[\s_]+limit|too\s+many\s+requests)",
    re.IGNORECASE,
)
_AUTH_TOKEN_PATTERN = re.compile(r"\b(?:Bearer|Basic)\s+\S+", re.IGNORECASE)
_AUTH_WORD_PATTERN = re.compile(r"authorization", re.IGNORECASE)
_REPO_PATTERN = re.compile(r"\A[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_BASE_REF_PATTERN = re.compile(r"\A[A-Za-z0-9._/-]{1,128}\Z")
_MODEL_PARAM_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_AGENT_ID_PATTERN = re.compile(r"\Abc-[A-Za-z0-9-]+\Z")
# redact masks a UUID as an opaque token, but Cursor names its environments with one.
_ENV_ID_PATTERN = re.compile(r"\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
_RUN_ID_PATTERN = re.compile(r"\Arun-[A-Za-z0-9-]+\Z")
_ALIVE_RUN_STATUSES = frozenset({"CREATING", "RUNNING", "WAITING_FOR_BACKGROUND_WORK"})
_ENDED_RUN_STATUSES = frozenset({"FINISHED", "ERROR", "CANCELLED", "EXPIRED"})
_RUN_NOT_CANCELLABLE = frozenset({(409, "run_not_cancellable")})
_ABSENT_STATUSES = frozenset({404, 405, 501})
_MESSAGE_KINDS: dict[str, ActivityKind] = {"assistant_message": "assistant"}
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}


def cursor_probe_job(qa: QaConfig, lane: str, run_id: str, *, browser: bool) -> ProbeJob:
    docker_needed = needs_docker(qa)
    probes = []
    limitations = []
    for name, needed in qa_capabilities.describe(qa, browser=browser).items():
        if not needed:
            continue
        if docker_needed and name in CURSOR_CLOUD_LIMITS:
            limitations.append(Capability(name, UNAVAILABLE, CURSOR_CLOUD_LIMITS[name]))
        else:
            probes.append(name)
    return ProbeJob(
        lane=lane, run_id=run_id, runner=RUNNER_NAME, probes=tuple(probes), limitations=tuple(limitations)
    )


def cursor_probe_prompt(job: ProbeJob) -> str:
    return "\n".join(
        [
            "Run each QA capability probe in this job and report every result in your replies.",
            f"Probe job: {json.dumps(job.payload(), sort_keys=True)}",
            f"Report each record on its own line that starts with `{OBSERVATION_PREFIX}` followed by one JSON object:",
            f'- `{OBSERVATION_PREFIX} {{"kind":"probe","capability":"<name>","ok":true,"detail":"<what you saw>"}}`'
            " for each listed probe, with `ok` false when it fails;",
            f'- `{OBSERVATION_PREFIX} {{"kind":"data", ...}}` for the lane database evidence record;',
            f'- `{OBSERVATION_PREFIX} {{"kind":"browser", ...}}` for each browser inspection report.',
            f'Finish with `{OBSERVATION_PREFIX} {{"kind":"done"}}`. Probe only the capabilities listed.',
        ]
    )


def _observation_payloads(entries: Sequence[ActivityEntry]) -> Iterator[str]:
    for entry in entries:
        for raw in entry.text.splitlines():
            line = raw.strip()
            if line.startswith(OBSERVATION_PREFIX):
                yield line.removeprefix(OBSERVATION_PREFIX).strip() or line


def cursor_observation_lines(entries: Sequence[ActivityEntry], *, max_lines: int = MAX_OBSERVATION_LINES) -> bytes:
    if max_lines < 1:
        raise ValueError("max_lines must be at least 1")
    return "".join(f"{line}\n" for line in islice(_observation_payloads(entries), max_lines)).encode("utf-8")


def _sanitize_diagnostic(text: str) -> str:
    return " ".join(redact(text).split())[:DETAIL_CAP]


def check_collection_bound(value: float, label: str) -> None:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be a finite number >= 0")


def _stop_and_confirm(runner: Runner, agent_id: str) -> str | None:
    try:
        runner.stop(agent_id)
        if runner.status(agent_id) == "ended":
            return None
        detail = "the agent is still running after cancel"
    except (LaunchError, OSError) as exc:
        detail = _sanitize_diagnostic(str(exc) or type(exc).__name__)
    safe_id = agent_id if _AGENT_ID_PATTERN.fullmatch(agent_id) else _sanitize_diagnostic(agent_id)
    return f"cleanup failed for agent {safe_id}: {detail}; cancel it from the Cursor agents dashboard"


def collect_cursor_observations(
    runner: Runner,
    agent_id: str,
    job: ProbeJob,
    qa: QaConfig,
    *,
    browser: bool,
    timeout_seconds: float = DEFAULT_COLLECTION_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_COLLECTION_POLL_INTERVAL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Observations:
    interrupted: str | None = None
    try:
        check_collection_bound(timeout_seconds, "timeout_seconds")
        check_collection_bound(poll_interval, "poll_interval")
        obs = read_observations(job, b"", qa, browser=browser)
        deadline = clock() + timeout_seconds
        timed_out = f"timed out after {timeout_seconds:g}s waiting for the done record"
        while True:
            try:
                state = runner.status(agent_id)
                lines = cursor_observation_lines(runner.activity(agent_id))
            except (LaunchError, OSError, TimeoutError) as exc:
                interrupted = _sanitize_diagnostic(str(exc) or type(exc).__name__)
                break
            if lines:
                obs = read_observations(job, lines, qa, browser=browser)
            remaining = deadline - clock()
            if remaining < 0:
                interrupted = timed_out
                break
            if obs.complete:
                break
            if state == "ended":
                interrupted = "Cursor run ended before done record"
                break
            if remaining == 0:
                interrupted = timed_out
                break
            sleep(min(poll_interval, remaining))
    except BaseException as exc:
        cleanup = _stop_and_confirm(runner, agent_id)
        if cleanup:
            exc.add_note(cleanup)
        raise
    cleanup = _stop_and_confirm(runner, agent_id)

    if interrupted is None and cleanup is None:
        return obs
    extra = [f"collection interrupted: {interrupted}; {_COLLECTION_NEXT_STEP}"] if interrupted else []
    return replace(
        obs,
        complete=obs.complete and interrupted is None,
        diagnostics=obs.diagnostics + tuple(extra + ([cleanup] if cleanup else [])),
    )


class _NotFound(LaunchFailed):
    pass


class _BadPayload(LaunchFailed):
    pass


class _RedirectRefusedError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"redirect refused ({status})")
        self.status = status


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        raise _RedirectRefusedError(code)

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
    ) -> object:
        close = getattr(fp, "close", None)
        if callable(close):
            try:
                close()
            except (OSError, http.client.HTTPException):
                pass
        raise _RedirectRefusedError(code)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _tolerated_body(
    status: int,
    body: bytes,
    tolerated: frozenset[tuple[int, str]],
) -> dict[str, object] | None:
    text = body.decode("utf-8", errors="replace")
    if (status, _parse_error_body(text).code) not in tolerated:
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass(frozen=True)
class _ParsedError:
    code: str
    message: str
    fallback: str


def _validate_api_base(raw: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise LaunchFailed("api_base must be a non-empty URL")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise LaunchFailed("api_base contains whitespace or control characters")
    if "?" in raw or "#" in raw:
        raise LaunchFailed("api_base must not contain a query or fragment")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise LaunchFailed("api_base must not contain embedded credentials")
    try:
        _ = parsed.port
    except ValueError:
        raise LaunchFailed("api_base has an invalid port") from None
    host = parsed.hostname
    if not host:
        raise LaunchFailed("api_base must include a hostname")
    scheme = parsed.scheme.lower()
    if scheme == "http":
        if host.lower() not in _LOOPBACK_HOSTS:
            raise LaunchFailed("api_base must use https except for loopback hosts")
    elif scheme != "https":
        raise LaunchFailed("api_base must use https or loopback http")
    return f"{scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"


def _validate_timeout(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise LaunchFailed(f"{label} must be a positive finite number")
    return float(value)


def _validate_key_env(name: str) -> str:
    if not isinstance(name, str) or not _ENV_NAME_PATTERN.fullmatch(name):
        raise LaunchFailed("key_env must be a valid environment variable name")
    return name


def _validate_work_root(value: Path) -> Path:
    if not isinstance(value, (Path, str)):
        raise LaunchFailed("work_root must be a valid path")
    raw = str(value)
    if not raw.strip() or "\x00" in raw or "\r" in raw or "\n" in raw:
        raise LaunchFailed("work_root is invalid")
    return Path(raw)


def _redact(text: str, secret: str) -> str:
    cleaned = text
    if secret:
        cleaned = cleaned.replace(secret, "<redacted>")
    cleaned = _AUTH_TOKEN_PATTERN.sub("<redacted>", cleaned)
    cleaned = _AUTH_WORD_PATTERN.sub("<redacted>", cleaned)
    return cleaned


def _redact_value(value: object, secret: str) -> object:
    if isinstance(value, str):
        return _redact(value, secret)
    if isinstance(value, list):
        return [_redact_value(item, secret) for item in value]
    if isinstance(value, dict):
        return {_redact(key, secret): _redact_value(item, secret) for key, item in value.items()}
    return value


def _redact_record(line: str, secret: str) -> str | None:
    body = line.rstrip("\r\n")
    stripped = body.strip()
    if not stripped.startswith(OBSERVATION_PREFIX):
        return None
    try:
        record = json.loads(stripped.removeprefix(OBSERVATION_PREFIX))
    except (ValueError, RecursionError):
        return None
    redacted = json.dumps(_redact_value(record, secret), separators=(",", ":"))
    return f"{OBSERVATION_PREFIX} {redacted}{line[len(body):]}"


def _redact_message(text: str, secret: str) -> str:
    parts: list[str] = []
    ordinary: list[str] = []
    for line in text.splitlines(keepends=True):
        record = _redact_record(line, secret)
        if record is None:
            ordinary.append(line)
            continue
        parts.append(_redact("".join(ordinary), secret))
        ordinary.clear()
        parts.append(record)
    parts.append(_redact("".join(ordinary), secret))
    return "".join(parts)


def activity_text(text: str) -> str:
    """One transcript message as `CursorCloudRunner.activity` returns it."""
    return _redact_message(text, "")


def _activity_entries(reply: dict[str, object], secret: str) -> list[ActivityEntry]:
    messages = reply.get("messages")
    if not isinstance(messages, list):
        return []
    entries: list[ActivityEntry] = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        entry_id = item.get("id")
        message_type = item.get("type")
        text = item.get("text")
        if (
            isinstance(entry_id, str)
            and entry_id
            and isinstance(message_type, str)
            and message_type in _MESSAGE_KINDS
            and isinstance(text, str)
        ):
            entries.append(ActivityEntry(entry_id, _MESSAGE_KINDS[message_type], _redact_message(text, secret)))
    return entries


def _trim_detail(text: str, secret: str) -> str:
    redacted = _redact(text, secret)
    compact = re.sub(r"\s+", " ", redacted).strip()
    return compact[:_MAX_ERROR_DETAIL_CHARS]


def _parse_error_body(raw_text: str) -> _ParsedError:
    stripped = raw_text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            nested = data.get("error")
            source = nested if isinstance(nested, dict) else data
            code = source.get("code") if isinstance(source.get("code"), str) else ""
            message = source.get("message") if isinstance(source.get("message"), str) else ""
            if code or message:
                return _ParsedError(code=code, message=message, fallback="")
    return _ParsedError(code="", message="", fallback=stripped)


_UNCONNECTED = frozenset({errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH})


def _never_sent(exc: BaseException) -> bool:
    """True when connection setup failed, so the request never reached the provider.

    urllib wraps only connect and send errors in URLError, so a TLS error there precedes a complete request.
    """
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else None
    return isinstance(reason, (socket.gaierror, ssl.SSLError)) or (
        isinstance(reason, OSError) and reason.errno in _UNCONNECTED
    )


def _classify(
    status: int | None,
    body: bytes | str,
    *,
    method: str,
    path_template: str,
    reason: str = "",
    secret: str = "",
) -> LaunchError:
    raw_text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    parsed = _parse_error_body(raw_text)

    if status == 429:
        exc_type: type[LaunchError] = UsageLimit
    elif status is None or 500 <= status < 600:
        exc_type = RunnerOutage
    elif status == 404:
        exc_type = _NotFound
    elif (
        status == 400
        and method == "POST"
        and path_template == "/v1/agents"
        and parsed.code == "usage_limit_exceeded"
    ):
        exc_type = UsageLimit
    elif any(_USAGE_PATTERN.search(part) for part in (parsed.code, parsed.message, raw_text) if part):
        exc_type = UsageLimit
    else:
        exc_type = LaunchFailed

    code = _trim_detail(parsed.code, secret)
    detail = _trim_detail(parsed.message or parsed.fallback or reason, secret)

    context_parts: list[str] = []
    if status is not None:
        context_parts.append(f"HTTP {status}")
    if code:
        context_parts.append(code)
    context = f" ({', '.join(context_parts)})" if context_parts else ""
    suffix = f": {detail}" if detail else ""
    summary = _redact(f"{RUNNER_NAME} {method} {path_template} failed{context}{suffix}", secret)
    return exc_type(summary)


def _thread_lock_for(lock_path: Path) -> threading.Lock:
    key = lock_path.resolve()
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.Lock())


@contextmanager
def _lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock_for(lock_path), lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _receipt_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous launch receipt")
    return fields


def _read_receipt(path: Path) -> dict[str, object] | None:
    if path.is_symlink():
        raise LaunchFailed(f"refusing to read symlink marker: {path.name}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_receipt_fields)
    except FileNotFoundError:
        return None
    except OSError as exc:
        detail = _trim_detail(str(exc) or type(exc).__name__, "")
        raise uncertain_submission(
            RunnerOutage(f"{RUNNER_NAME} POST /v1/agents launch receipt read failed: {detail}")
        ) from None
    except (ValueError, RecursionError):
        raise uncertain_submission(
            RunnerOutage(f"{RUNNER_NAME} POST /v1/agents launch receipt is unreadable")
        ) from None
    if not isinstance(data, dict):
        raise uncertain_submission(
            RunnerOutage(f"{RUNNER_NAME} POST /v1/agents launch receipt is unreadable")
        )
    return data


def _write_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise LaunchFailed(f"refusing to write symlink marker: {path.name}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(payload), sort_keys=True) + "\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _validate_lane(lane: Lane) -> None:
    if not isinstance(lane.repo, str) or not _REPO_PATTERN.fullmatch(lane.repo) or ".." in lane.repo:
        raise LaunchFailed("lane repo must be <owner>/<name>")
    ref = lane.base_ref
    if not isinstance(ref, str) or not _BASE_REF_PATTERN.fullmatch(ref) or ".." in ref or ref.startswith("-"):
        raise LaunchFailed("lane base_ref is not a safe branch name")
    if lane.model_params and not (isinstance(lane.model, str) and lane.model.strip()):
        raise LaunchFailed("lane model_params need a model")
    for entry in lane.model_params:
        pair = entry if isinstance(entry, tuple) and len(entry) == 2 else ("",)
        if not all(isinstance(part, str) and _MODEL_PARAM_PATTERN.fullmatch(part) for part in pair):
            raise LaunchFailed("lane model_params must be safe (id, value) pairs")


def _checked_id(value: object, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise LaunchFailed(f"{RUNNER_NAME} {label} is malformed")
    return value


def _launched(agent_id: object, url: object) -> Launched | None:
    if not isinstance(agent_id, str) or not _AGENT_ID_PATTERN.fullmatch(agent_id):
        return None
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    return Launched(agent_id, url)


def _launched_from_reply(reply: dict[str, object]) -> Launched:
    agent = reply.get("agent")
    fields = agent if isinstance(agent, dict) else {}
    agent_id = fields.get("id")
    if not isinstance(agent_id, str) or not _AGENT_ID_PATTERN.fullmatch(agent_id):
        raise LaunchFailed(f"{RUNNER_NAME} launch reply has no valid agent.id")
    launched = _launched(agent_id, fields.get("url"))
    if launched is None:
        raise LaunchFailed(f"{RUNNER_NAME} launch reply has no valid agent.url")
    return launched


@dataclass(frozen=True)
class CursorCloudConfig:
    api_base: str = DEFAULT_API_BASE
    key_env: str = DEFAULT_KEY_ENV
    work_root: Path = DEFAULT_WORK_ROOT
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    launch_timeout_seconds: float = DEFAULT_LAUNCH_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "api_base", _validate_api_base(self.api_base))
        object.__setattr__(self, "key_env", _validate_key_env(self.key_env))
        object.__setattr__(self, "work_root", _validate_work_root(self.work_root))
        object.__setattr__(
            self,
            "timeout_seconds",
            _validate_timeout(self.timeout_seconds, "timeout_seconds"),
        )
        object.__setattr__(
            self,
            "launch_timeout_seconds",
            _validate_timeout(self.launch_timeout_seconds, "launch_timeout_seconds"),
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> CursorCloudConfig:
        env = os.environ if environ is None else environ
        raw_key_env = env.get(KEY_ENV_VAR, "").strip()
        key_env = raw_key_env if raw_key_env else DEFAULT_KEY_ENV
        raw_work_root = env.get(WORK_ROOT_ENV, "").strip()
        work_root = Path(raw_work_root) if raw_work_root else DEFAULT_WORK_ROOT
        return cls(
            api_base=DEFAULT_API_BASE,
            key_env=key_env,
            work_root=work_root,
        )


class _RedactedEnv:
    __slots__ = ("_environ",)

    def __init__(self, environ: Mapping[str, str]) -> None:
        self._environ = environ

    def get(self, name: str) -> str:
        return self._environ.get(name, "")

    def __repr__(self) -> str:
        return "_RedactedEnv(<redacted>)"


_T = TypeVar("_T")


def _refusal_as_outage(
    call: Callable[[], _T], may_have_sent: Callable[[], bool] = lambda: False, *, fresh: bool = False
) -> _T:
    try:
        return call()
    except (LaunchFailed, RunnerOutage) as exc:
        if submission_uncertain(exc):
            raise
        from lib.qa_runners.grok_cli import TransportRefused

        if may_have_sent():
            raise uncertain_submission(RunnerOutage(str(exc))) from None
        if fresh and isinstance(exc, TransportRefused) and exc.step != "one-send-recovery":
            raise LocalCursorRefusal(str(exc)) from None
        raise RunnerOutage(str(exc)) from None


def _check_personal_cli(transport: object, rest_root: Path, allow_new_api_launches: bool) -> None:
    from lib.qa_runners.grok_cli import GrokCliTransport

    roots = transport.work_roots if isinstance(transport, GrokCliTransport) else (None,)
    rest = rest_root.resolve()
    for root in roots:
        # Without saved run state, a restart would poll a personal run through the REST API.
        saved = None if root is None else root.resolve()
        if allow_new_api_launches or saved is None or rest.is_relative_to(saved) or saved.is_relative_to(rest):
            raise LaunchFailed("grok-transport-config")


class CursorCloudRunner:
    def __init__(
        self,
        config: CursorCloudConfig | None = None,
        *,
        environ: Mapping[str, str] | None = None,
        allow_new_api_launches: bool = True,
        account_states: AccountStateReader | None = None,
        personal_cli: GrokCliTransport | None = None,
    ) -> None:
        if not isinstance(allow_new_api_launches, bool):
            raise LaunchFailed("allow_new_api_launches must be a boolean")
        self._allow_new_api_launches = allow_new_api_launches
        self._account_states = account_states
        env = os.environ if environ is None else environ
        self.config = config if config is not None else CursorCloudConfig.from_env(env)
        self._env = _RedactedEnv(env)
        self._opener = urllib.request.build_opener(_NoRedirectHandler())
        if personal_cli is not None:
            _check_personal_cli(personal_cli, self.config.work_root, allow_new_api_launches)
        self._personal_cli = personal_cli

    def subscription_inputs(
        self, opt_in: ProductionOptIn, read_status: Callable[[ProfileKey], tuple[int, bytes]],
    ) -> ProductionOptIn:
        """Bind a lane's readiness inputs to the worker's live account policy, never the caller's."""
        from lib.qa_runners.grok_cli_accounts import worker_states

        candidates = tuple(opt_in.candidates)
        states = worker_states(candidates, self._account_states, read_status)
        return replace(opt_in, candidates=candidates, states=states)

    def _read_api_key(self) -> str:
        raw = self._env.get(self.config.key_env)
        if "\r" in raw or "\n" in raw or "\x00" in raw:
            raise LaunchFailed(f"{self.config.key_env} is invalid")
        key = raw.strip()
        if not key:
            raise LaunchFailed(f"{self.config.key_env} is not set")
        return key

    def _request(
        self,
        method: str,
        path: str,
        *,
        path_template: str | None = None,
        payload: Mapping[str, object] | None = None,
        timeout: float | None = None,
        tolerated: frozenset[tuple[int, str]] = frozenset(),
        absent: frozenset[int] = frozenset(),
        key: str | None = None,
    ) -> dict[str, object]:
        if not path.startswith("/") or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in path):
            raise LaunchFailed("request path must start with '/' and contain no control characters")
        template = path if path_template is None else path_template
        effective_timeout = self.config.timeout_seconds if timeout is None else _validate_timeout(timeout, "timeout")
        if key is None:
            key = self._read_api_key()
        url = f"{self.config.api_base}{path}"
        data = json.dumps(dict(payload)).encode("utf-8") if payload is not None else None

        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        req.add_unredirected_header("Authorization", f"Bearer {key}")

        try:
            with self._opener.open(req, timeout=effective_timeout) as response:
                raw_body = response.read(_MAX_RESPONSE_BYTES + 1)
        except _RedirectRefusedError as exc:
            raise _classify(
                exc.status,
                b"",
                method=method,
                path_template=template,
                reason="redirect refused",
                secret=key,
            ) from None
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read(_MAX_RESPONSE_BYTES + 1)
            except (OSError, http.client.HTTPException):
                err_body = b""
            finally:
                try:
                    exc.close()
                except (OSError, http.client.HTTPException):
                    pass
            if exc.code in absent:
                return {}
            if tolerated:
                tolerated_body = _tolerated_body(exc.code, err_body[:_MAX_RESPONSE_BYTES], tolerated)
                if tolerated_body is not None:
                    return tolerated_body
            raise _classify(
                exc.code,
                err_body[:_MAX_RESPONSE_BYTES],
                method=method,
                path_template=template,
                reason=str(exc.reason or ""),
                secret=key,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            reason = str(exc.reason) if isinstance(exc, urllib.error.URLError) and exc.reason else str(exc)
            lost = _classify(
                None,
                b"",
                method=method,
                path_template=template,
                reason=reason or type(exc).__name__,
                secret=key,
            )
            posted = method == "POST" and template == "/v1/agents" and not _never_sent(exc)
            if posted and isinstance(lost, RunnerOutage):
                uncertain_submission(lost)
            raise lost from None

        if len(raw_body) > _MAX_RESPONSE_BYTES:
            raise _BadPayload(f"{RUNNER_NAME} {method} {template} response exceeded size limit")
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise _BadPayload(f"{RUNNER_NAME} {method} {template} returned invalid JSON") from None
        if not isinstance(parsed, dict):
            raise _BadPayload(f"{RUNNER_NAME} {method} {template} returned unexpected JSON payload") from None
        return parsed

    def _personal_marker(self, kind: str, key: str) -> Path:
        # Stable across worker configurations. A marker can block a transport
        # change, never authorize a send or supply a run ID.
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.config.work_root / "personal" / kind / digest

    def _owner(self, agent_id: str) -> GrokCliTransport | None:
        cli = self._personal_cli
        if cli is not None and cli.owns(agent_id):
            return cli
        if isinstance(agent_id, str) and _read_receipt(self._personal_marker("runs", agent_id)) is not None:
            raise RunnerOutage("grok-transport-original-source-required")
        return None

    def _remember_run(self, launched: Launched) -> Launched:
        with keeping_uncertain(True):
            _write_json_atomic(self._personal_marker("runs", launched.agent_id), {"personal": True})
        return launched

    def _prior_personal(self, lane: Lane, adopted: Launched | None) -> bool:
        """Called under the shared lane lock, including on a plain worker."""
        if _read_receipt(self._personal_marker("lanes", lane.lane_id)) is None:
            return False
        cli = self._personal_cli
        if cli is None:
            raise uncertain_submission(RunnerOutage(METERED_API_LAUNCH_DISABLED_REASON))
        if adopted is not None or not cli.may_have_sent(lane.lane_id):
            raise uncertain_submission(RunnerOutage("grok-transport-original-source-required"))
        return True

    def monitor_busy(self) -> bool:
        busy = getattr(self._personal_cli, "monitor_busy", None)
        return callable(busy) and busy() is True

    def poll_monitor(self) -> str | None:
        poll = getattr(self._personal_cli, "poll_monitor", None)
        return poll() if callable(poll) else None

    def transport_status(self, lane: Lane | None = None) -> TransportStatus:
        """Name the transport for new launches and the first proof it lacks, without sending or private text."""
        if self._personal_cli is not None:
            return self._personal_cli.transport_status(lane)
        from lib.qa_runners.grok_cli import TransportStatus

        state = "ready" if self._allow_new_api_launches else "metered-disabled"
        return TransportStatus(API_VERSION, API_VERSION, state)

    def ping(self) -> str:
        if self._personal_cli is not None:
            return _refusal_as_outage(self._personal_cli.ping)
        if not self._allow_new_api_launches:
            raise RunnerOutage(METERED_API_LAUNCH_DISABLED_REASON)
        self._request("GET", "/v1/environments", path_template="/v1/environments")
        return API_VERSION

    def _adopt(self, marker: Path, lane: Lane) -> Launched | None:
        recorded = _read_receipt(marker)
        if recorded is None:
            return None
        # Personal CLI receipts can also contain a bc- identifier and HTTPS URL.
        # Only an unambiguous, completed REST receipt belongs to this transport.
        if recorded.keys() == {"lane_id", "agent_id", "url"} and recorded["lane_id"] == lane.lane_id:
            replayed = _launched(recorded["agent_id"], recorded["url"])
            if replayed is not None:
                return replace(replayed, adopted=True)
        if recorded.get("state") == "submitting":
            raise uncertain_submission(
                RunnerOutage(f"{RUNNER_NAME} POST /v1/agents previous launch submission is unresolved")
            )
        raise uncertain_submission(RunnerOutage(f"{RUNNER_NAME} POST /v1/agents launch receipt is unreadable"))

    def recover(self, lane: Lane) -> Launched | None:
        """Find this lane's earlier launch so it can be stopped. It never sends.

        None means nothing was submitted.
        """
        _validate_lane(lane)
        stem = hashlib.sha256(lane.lane_id.encode("utf-8")).hexdigest()[:24]
        lanes = self.config.work_root / "lanes"
        with _lock(lanes / f"{stem}.lock"):
            adopted = self._adopt(lanes / f"{stem}.json", lane)
            self._prior_personal(lane, adopted)
        cli = self._personal_cli
        if adopted is not None or (cli is None and self._allow_new_api_launches):
            return adopted
        if cli is None:
            # A CLI source detached since then may have sent this lane, so no REST receipt proves nothing.
            raise RunnerOutage(METERED_API_LAUNCH_DISABLED_REASON)
        saved = _refusal_as_outage(lambda: cli.recover(lane), lambda: cli.may_have_sent(lane.lane_id))
        return self._remember_run(saved) if saved is not None else None

    def launch(self, lane: Lane) -> Launched:
        _validate_lane(lane)
        stem = hashlib.sha256(lane.lane_id.encode("utf-8")).hexdigest()[:24]
        lanes = self.config.work_root / "lanes"
        marker = lanes / f"{stem}.json"
        cli = self._personal_cli
        if cli is not None:
            owner = self._personal_marker("lanes", lane.lane_id)
            with _lock(lanes / f"{stem}.lock"):
                adopted = self._adopt(marker, lane)
                prior = self._prior_personal(lane, adopted)
                if adopted is not None:
                    return adopted
                if not prior:
                    _write_json_atomic(owner, {"personal": True})
            # The CLI takes its own lock. Never hold the REST lock while sending.
            try:
                launched = _refusal_as_outage(
                    lambda: cli.launch(lane), lambda: cli.may_have_sent(lane.lane_id), fresh=not prior
                )
            except (RunnerOutage, UsageLimit) as exc:
                # The sender verified the original binding under its receipt lock.
                # Only a prior, unresolved submission can be looked up here. Never
                # retry a fresh failed send, or reconcile an unrelated refusal.
                if prior and submission_uncertain(exc) and str(exc) == "grok-send-submission-unresolved":
                    with keeping_uncertain(True):
                        recovered = _refusal_as_outage(lambda: cli.recover(lane))
                        if recovered is not None:
                            return self._remember_run(recovered)
                if not prior and not submission_uncertain(exc) and not cli.may_have_sent(lane.lane_id):
                    owner.unlink()
                raise
            return self._remember_run(launched)
        with _lock(lanes / f"{stem}.lock"):
            adopted = self._adopt(marker, lane)
            self._prior_personal(lane, adopted)
            if adopted is not None:
                return adopted
            if not self._allow_new_api_launches:
                raise MeteredApiLaunchDisabled(METERED_API_LAUNCH_DISABLED_REASON)
            key = self._read_api_key()
            payload: dict[str, object] = {
                "prompt": {"text": lane.brief},
                "repos": [{"url": f"https://github.com/{lane.repo}", "startingRef": lane.base_ref}],
                "autoCreatePR": False,
            }
            if lane.model_params:
                payload["model"] = {
                    "id": lane.model,
                    "params": [{"id": param_id, "value": value} for param_id, value in lane.model_params],
                }
            elif lane.model:
                payload["model"] = {"id": lane.model}
            _write_json_atomic(marker, {"lane_id": lane.lane_id, "state": "submitting"})
            try:
                reply = self._request(
                    "POST",
                    "/v1/agents",
                    payload=payload,
                    timeout=self.config.launch_timeout_seconds,
                    key=key,
                )
            except _BadPayload as exc:
                raise uncertain_submission(RunnerOutage(str(exc))) from None
            except LaunchError as exc:
                if not submission_uncertain(exc):
                    marker.unlink(missing_ok=True)
                raise
            try:
                launched = _launched_from_reply(reply)
            except LaunchFailed as exc:
                raise uncertain_submission(RunnerOutage(str(exc))) from None
            try:
                _write_json_atomic(
                    marker,
                    {"lane_id": lane.lane_id, "agent_id": launched.agent_id, "url": launched.url},
                )
            except (OSError, LaunchFailed) as exc:
                detail = _trim_detail(str(exc) or type(exc).__name__, key)
                raise uncertain_submission(
                    RunnerOutage(f"{RUNNER_NAME} POST /v1/agents launch receipt write failed: {detail}")
                ) from None
            return replace(launched, adopted=False)

    def _agent(self, agent_id: str) -> dict[str, object]:
        checked = _checked_id(agent_id, _AGENT_ID_PATTERN, "agent id")
        return self._request("GET", f"/v1/agents/{checked}", path_template="/v1/agents/{id}")

    def _latest_run_id(self, agent: dict[str, object]) -> str | None:
        run_id = agent.get("latestRunId")
        if run_id is None:
            return None
        return _checked_id(run_id, _RUN_ID_PATTERN, "run id")

    def status(self, agent_id: str) -> AgentStatus:
        if (cli := self._owner(agent_id)) is not None:
            return cli.status(agent_id)
        try:
            run_id = self._latest_run_id(self._agent(agent_id))
            if run_id is None:
                return "running"
            run = self._request(
                "GET",
                f"/v1/agents/{agent_id}/runs/{run_id}",
                path_template="/v1/agents/{id}/runs/{runId}",
            )
        except _NotFound:
            return "ended"
        return "ended" if run.get("status") in _ENDED_RUN_STATUSES else "running"

    def stop(self, agent_id: str) -> None:
        if (cli := self._owner(agent_id)) is not None:
            return cli.stop(agent_id)
        try:
            run_id = self._latest_run_id(self._agent(agent_id))
            if run_id is None:
                return
            self._request(
                "POST",
                f"/v1/agents/{agent_id}/runs/{run_id}/cancel",
                path_template="/v1/agents/{id}/runs/{runId}/cancel",
                tolerated=_RUN_NOT_CANCELLABLE,
            )
        except _NotFound:
            return

    def describe(self, agent_id: str) -> AgentInfo:
        if (cli := self._owner(agent_id)) is not None:
            return cli.describe(agent_id)
        try:
            agent = self._agent(agent_id)
        except LaunchError:
            return AgentInfo("unknown", API_VERSION)
        from lib.qa_runners.grok_cli import publishable_label

        env = agent.get("env")
        machine = env.get("id") if isinstance(env, dict) else None
        if not (isinstance(machine, str) and _ENV_ID_PATTERN.fullmatch(machine)):
            machine = publishable_label(machine)
        return AgentInfo(machine, API_VERSION)

    def activity(self, agent_id: str) -> list[ActivityEntry]:
        if self._owner(agent_id) is not None:
            return []
        checked = _checked_id(agent_id, _AGENT_ID_PATTERN, "agent id")
        key = self._read_api_key()
        try:
            reply = self._request(
                "GET",
                f"/v0/agents/{checked}/conversation",
                path_template="/v0/agents/{id}/conversation",
                absent=_ABSENT_STATUSES,
                key=key,
            )
        except _BadPayload:
            return []
        return _activity_entries(reply, key)


def create_for_worker(
    account_states: AccountStateReader | None = None, *, personal_cli: PersonalCliSource | None = None
) -> CursorCloudRunner:
    runner = CursorCloudRunner(allow_new_api_launches=False, account_states=account_states)
    if personal_cli is None:
        return runner
    from lib.qa_runners.grok_cli import load_personal_transport

    transport = load_personal_transport(os.environ, personal_cli, bind=runner.subscription_inputs)
    return CursorCloudRunner(
        runner.config, allow_new_api_launches=False, account_states=account_states, personal_cli=transport
    )


def for_host_factory(
    personal_cli: PersonalCliSource,
) -> Callable[[object, AccountStateReader | None], CursorCloudRunner]:
    """Return a ``_FOR_HOST`` builder bound to ``personal_cli`` without registering or enabling anything."""
    from lib.qa_runners.grok_cli import PersonalCliSource as _PersonalCliSource

    if type(personal_cli) is not _PersonalCliSource:
        raise LaunchFailed("grok-transport-config")

    def for_host(_machines: object, account_states: AccountStateReader | None = None) -> CursorCloudRunner:
        if account_states is not None and not callable(account_states):
            raise LaunchFailed("grok-transport-config")
        return create_for_worker(account_states, personal_cli=personal_cli)

    return for_host


def _for_host(_machines: object, account_states: AccountStateReader | None = None) -> CursorCloudRunner:
    return create_for_worker(account_states)


register(RUNNER_NAME, create_for_worker, accepts_account_states=True, for_host=_for_host)
