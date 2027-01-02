"""The Claude Code cloud QA runner (#785).

Implements lib.qa_runners.Runner against the scripted CLI behavior measured in
issue #780 (recorded in PR #1664):
- Launch runs `claude [--environment <ccpool_id>] [--model <model>] --cloud <brief>`
  in a PTY from a deterministic, clean base-branch checkout whose `origin`
  points to the project's remote URL. Claude Code 2.1.323 only accepts self-hosted
  `ccpool_...` pool IDs via `--environment`; logical environment names from
  `factory.md` (`qa.claude_cloud.environment`) are resolved via
  ORCH_QA_CLAUDE_ENVIRONMENTS to either a `ccpool_...` ID or a dedicated
  per-environment CLAUDE_CONFIG_DIR pre-configured with `/remote-env`, or to a
  list of such targets, one per Claude account. A list launches on the account
  with the most headroom among those whose usage forecast fits the job, and
  falls back to the next on UsageLimit. Unmapped
  non-`ccpool_` names fail closed with LaunchFailed.
- Pre-accepted folder trust for the checkout path is a one-time host step; an
  interactive trust prompt fails fast with LaunchFailed and is never accepted
  automatically.
- Stop queues a non-interactive stop message with
  `claude -p "stop" --cloud <session-id> --output-format json`.
- The runner passes CLAUDE_CONFIG_DIR under an allowlisted child environment
  (dropping ambient API/OAuth tokens and worker secrets) and never opens, reads,
  or lists files inside that directory. No brief text, upload link, or
  credential is logged or written to disk markers.
- A runner built with a `remote` target (such as `remote_target_from_machines`)
  sends `ping`, `describe`, `launch` and `stop` to that bot's sign-in over the
  build jobs' SSH path by piping one JSON request to the stdlib exec helper run
  under the login shell.
- ORCH_QA_CLAUDE_POOL_OBSERVATION=1: a pooled launch reports and records an
  opaque label for the accepting account, keyed by a file that never leaves
  this host. A first-account workspace refusal leaves a private record that only
  `refused-profile` on this host can resolve.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import hmac
import json
import math
import os
import pty
import pwd
import re
import select
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import tempfile
import termios
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from urllib.parse import unquote

from lib import config_home, qa_capabilities
from lib.factory_md import QaConfig
from lib.harness_env import account_environ
from lib.machines_yml import MachinesConfig, is_placeholder, load_machines_yml
from lib.qa_capabilities import APP_SERVICES, DATASTORE, UNAVAILABLE, Capability
from lib.qa_lane_progress import (
    CONFIRMED_STOP_REPLY_CLASSES, LaunchFailureClass, StopReply, StopReplyClass, UnresolvedCause,
)
from lib.qa_observations import DETAIL_CAP, Observations, ProbeJob, needs_docker, read_observations
from lib.qa_runners import (
    AgentInfo,
    AgentStatus,
    Lane,
    Launched,
    LaunchError,
    LaunchFailed,
    Runner,
    RunnerOutage,
    UsageLimit,
    keeping_uncertain,
    register,
    submission_uncertain,
    uncertain_submission,
)
from lib.qa_runners import _claude_cloud_exec
from lib.qa_runners._claude_cloud_exec import (
    POOL_MEMBER,
    LaunchAccount,
    LaunchRequest,
    StopRequest,
    VersionRequest,
    _sanitize_error_text as _shared_sanitize_error_text,
    is_usage_limit,
    repository_binding_tag,
)
from lib.qa_runners.pool import (
    ACCOUNT_ID,
    AccountPlan,
    AccountPool,
    AccountStateReader,
    AccountTarget,
    EnvironmentMap,
    parse_environment_map,
)
from lib.redact import redact
from lib.remote import (
    LOGIN_NAME,
    LOGIN_SHELL,
    SSH_UNREACHABLE,
    ByteTransport,
    Exchanged,
    RemoteError,
    RemoteTarget,
    SshTransport,
    ssh_argv,
)
from lib.worktrees import WorktreeError, check_remote_url

RUNNER_NAME = "claude-cloud"
_DOCKER_LIMITATION = (
    "This Claude capability probe skips Docker commands. Verify the actual lane's "
    "private daemon and disposable datastore from dispatched evidence."
)
CLAUDE_CLOUD_LIMITS: Mapping[str, str] = MappingProxyType(
    {APP_SERVICES: _DOCKER_LIMITATION, DATASTORE: _DOCKER_LIMITATION}
)

CONFIG_DIR_ENV = "ORCH_QA_CLAUDE_CONFIG_DIR"
ENVIRONMENTS_ENV = "ORCH_QA_CLAUDE_ENVIRONMENTS"
WORK_ROOT_ENV = "ORCH_QA_CLAUDE_WORK_ROOT"
REPO_CACHE_ENV = "ORCH_QA_CLAUDE_REPO_CACHE"
BINARY_ENV = "ORCH_QA_CLAUDE_BINARY"
LAUNCH_TIMEOUT_ENV = "ORCH_QA_CLAUDE_TIMEOUT_SECONDS"
STOP_TIMEOUT_ENV = "ORCH_QA_CLAUDE_STOP_TIMEOUT_SECONDS"
REPO_URL_TEMPLATE_ENV = "ORCH_QA_REPO_URL_TEMPLATE"
POOL_OBSERVATION_ENV = "ORCH_QA_CLAUDE_POOL_OBSERVATION"
_MAX_REFUSAL_BYTES = 512

DEFAULT_WORK_ROOT = Path("/tmp") / "factory-qa-claude"
DEFAULT_REPO_CACHE = Path("/tmp") / "factory-qa-repos"
DEFAULT_BINARY = "claude"
DEFAULT_LAUNCH_TIMEOUT_SECONDS = 180
DEFAULT_STOP_TIMEOUT_SECONDS = 30
DEFAULT_COLLECTION_TIMEOUT_SECONDS = 180.0
DEFAULT_COLLECTION_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_GIT_TIMEOUT_SECONDS = 180
DEFAULT_VERSION_TIMEOUT_SECONDS = 15
DEFAULT_STOP_MESSAGE = "stop"
DEFAULT_REPO_URL_TEMPLATE = "https://github.com/{repo}.git"

_PTY_ROWS = 40
_PTY_COLS = 500
_MAX_OUTPUT_BYTES = 256 * 1024
_KILL_GRACE_SECONDS = 1.0
# Linux caps one execve argument at 131072 bytes; the helper source rides in one.
LAUNCH_ARGUMENT_CAP = _claude_cloud_exec.LAUNCH_ARGUMENT_CAP
_MAX_HELPER_SCRIPT_BYTES = 120_000
_HELPER_SOURCE = Path(_claude_cloud_exec.__file__)
_HELPER_OPS: dict[type, str] = {VersionRequest: "version", LaunchRequest: "launch", StopRequest: "stop"}
_SSH_JOB_ID = "qa-claude"
_SSH_SLACK_SECONDS = 15
_LAUNCH_GIT_STEPS = 4
_SSH_AUTH_REFUSED = re.compile(
    r"permission denied|host key verification failed|remote host identification has changed|"
    r"too many authentication failures|no supported authentication methods",
    re.IGNORECASE,
)
_SSH_NEVER_CONNECTED = re.compile(
    r"ssh: connect to host |could not resolve hostname|kex_exchange_identification:"
    r"|unable to negotiate with |during banner exchange",
    re.IGNORECASE,
)

_FORBIDDEN_HOST_SUBPATHS = (
    Path(".local") / "state" / "factory",
    Path(".config") / "factory",
    Path(".ssh"),
)
_FORBIDDEN_ABSOLUTE_PREFIXES = (
    Path("/etc/factory"),
    Path("/etc/factory-dashboard"),
)

_SAFE_REPO = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_SAFE_REF = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_SIMPLE_SLUG = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_OPTION_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")
_CCPOOL_ID = re.compile(r"^ccpool_[A-Za-z0-9._-]{1,120}$")
_SAFE_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_URL_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$", re.DOTALL)
_REMOTE_SCHEMES = frozenset({"https", "http", "ssh", "git", "git+ssh", "ssh+git"})

_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|.)", re.DOTALL)
_VERSION_TOKEN = re.compile(r"\b(\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9._-]+)?)\b")

_LOCATION_IN_TEXT = re.compile(r"'[^'\n]*/[^'\n]*'|[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"]+")

_CLI_ENV_ALLOWLIST = frozenset(
    {
        "HOME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "LANG",
        "LOGNAME",
        "NODE_EXTRA_CA_CERTS",
        "NO_PROXY",
        "PATH",
        "REQUESTS_CA_BUNDLE",
        "SHELL",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "TERM",
        "TMPDIR",
        "TZ",
        "USER",
        "XDG_CACHE_HOME",
        "XDG_RUNTIME_DIR",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)

_OUTAGE_PATTERNS = (
    re.compile(r"\b(?:overloaded_error|api_error|service unavailable|bad gateway|gateway timeout)\b", re.IGNORECASE),
    re.compile(r"\b(?:internal server error|temporarily unavailable|server error|upstream connect error)\b", re.IGNORECASE),
    re.compile(r"(?:^|\b)(?:http|status|error:?)\s*(?:500|502|503|504|529)\b", re.IGNORECASE),
    re.compile(r"the requested url returned error:\s*(?:500|502|503|504|529)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:econnrefused|econnreset|etimedout|enotfound|eai_again|ehostunreach|enetunreach|epipe)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:connection refused|connection reset|connection timed out|could not resolve host(?:name)?|"
        r"getaddrinfo|fetch failed|network error|socket hang up|tls handshake|tls connection failed|"
        r"ssl handshake|ssl error|certificate has expired|x509:|request timed out|"
        r"unable to connect to (?:the )?api|check your internet connection|"
        r"failed to connect|could not connect|network is unreachable|"
        r"temporary failure in name resolution|name or service not known|"
        r"nodename nor servname provided|no route to host|operation timed out|connection closed by|"
        r"kex_exchange_identification|early eof|remote end hung up unexpectedly|"
        r"empty reply from server|broken pipe|recv failure|send failure|server returned nothing|"
        r"transfer closed with outstanding|unexpected eof|couldn't connect to server|"
        r"failure when receiving data)\b",
        re.IGNORECASE,
    ),
)
_SIGNIN_REFUSAL = re.compile(r"(?:error:[ \t]*)?cloud sessions require a claude\.ai sign-in\.?", re.IGNORECASE)
_ACCESS_DENIED_PATTERN = re.compile(
    r"\b(?:permission denied|authentication failed|repository(?:\s+<location>)?\s+not\s+found|access denied|"
    r"could not read (?:username|password)|terminal prompts disabled|host key verification failed)\b",
    re.IGNORECASE,
)
_GIT_TRANSPORT_PATTERN = re.compile(r"unable to access|rpc failed|curl \d+", re.IGNORECASE)
_HTTP_STATUS = re.compile(
    r"(?:returned error:\s*|\bresponse(?:\s+code)?(?:\s+|[:=]\s*)|\bHTTP\s+code(?:\s+|[:=]\s*)|\bHTTP(?:/[\d.]+)?\s+)(\d{3})\b",
    re.IGNORECASE,
)
_RETRYABLE_CLIENT_STATUSES = frozenset({408, 429})
_ALREADY_ENDED_PATTERNS = (
    re.compile(
        r"\b(?:session(?:\s+[A-Za-z0-9._-]+)?\s+(?:has\s+)?(?:already\s+)?(?:ended|stopped|completed|archived|expired|terminated)|"
        r"session(?:\s+[A-Za-z0-9._-]+)?\s+(?:is\s+)?(?:not\s+running|no\s+longer\s+active|already\s+closed)|"
        r"cannot\s+message\s+(?:an?\s+)?(?:ended|archived|completed|stopped)\s+session)\b",
        re.IGNORECASE,
    ),
)
_SESSION_NOT_FOUND_PATTERNS = (
    re.compile(r"\bsession(?:\s+[A-Za-z0-9._-]+)?\s+(?:is\s+)?not\s+found\b", re.IGNORECASE),
)
_STOP_REFUSED_PATTERN = re.compile(
    r"\b(?:(?:stop|request|access)(?:\s+[\w-]+)?\s+(?:was\s+|is\s+|has\s+been\s+)?"
    r"(?:rejected|refused|denied|forbidden|not\s+(?:allowed|permitted|authori[sz]ed))|"
    r"(?:rejected|refused|denied)\s+(?:(?:the|this|your|our|a)\s+)?(?:stop|request|access)|"
    r"(?:refused|declined)\s+to\s+stop|"
    r"not\s+(?:allowed|permitted|authori[sz]ed)\s+to\s+stop|forbidden|unauthori[sz]ed)\b",
    re.IGNORECASE,
)


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}


def claude_probe_job(qa: QaConfig, lane: str, run_id: str, *, browser: bool) -> ProbeJob:
    docker_needed = needs_docker(qa)
    probes = []
    limitations = []
    for name, needed in qa_capabilities.describe(qa, browser=browser).items():
        if not needed:
            continue
        if docker_needed and name in CLAUDE_CLOUD_LIMITS:
            limitations.append(Capability(name, UNAVAILABLE, CLAUDE_CLOUD_LIMITS[name]))
        else:
            probes.append(name)
    return ProbeJob(
        lane=lane, run_id=run_id, runner=RUNNER_NAME, probes=tuple(probes), limitations=tuple(limitations)
    )


class BriefTooLarge(LaunchFailed):
    pass


def check_brief(brief: str) -> None:
    """Both launch paths pass the brief to `claude --cloud` as one argument."""
    too_large = _claude_cloud_exec.brief_too_large(brief)
    if too_large is not None:
        raise BriefTooLarge(too_large)


def _sanitize_diagnostic(text: str) -> str:
    return " ".join(redact(text).split())[:DETAIL_CAP]


def collect_observations(
    runner: Runner,
    agent_id: str,
    job: ProbeJob,
    qa: QaConfig,
    read_chunk: Callable[[], bytes | None],
    *,
    browser: bool,
    timeout_seconds: float = DEFAULT_COLLECTION_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_COLLECTION_POLL_INTERVAL_SECONDS,
    max_bytes: int = _MAX_OUTPUT_BYTES,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Observations:
    if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("timeout_seconds must be a finite number >= 0")
    if isinstance(poll_interval, bool) or not math.isfinite(poll_interval) or poll_interval < 0:
        raise ValueError("poll_interval must be a finite number >= 0")
    if isinstance(max_bytes, bool) or max_bytes <= 0:
        raise ValueError("max_bytes must be > 0")

    buf = bytearray()
    extra_diagnostics: list[str] = []
    obs: Observations | None = None
    truncated = False
    deadline = clock() + timeout_seconds

    try:
        while True:
            try:
                chunk = read_chunk()
            except (OSError, TimeoutError, LaunchError) as exc:
                detail = _sanitize_diagnostic(str(exc) or type(exc).__name__)
                extra_diagnostics.append(
                    f"collection interrupted: {detail}; inspect runner logs and re-run the lane"
                )
                break

            if chunk is None:
                extra_diagnostics.append(
                    "collection interrupted: observation stream ended before done record; "
                    "inspect runner logs and re-run the lane"
                )
                break

            if chunk:
                if len(buf) + len(chunk) > max_bytes:
                    buf.extend(chunk[: max_bytes - len(buf)])
                    truncated = True
                    obs = None
                    extra_diagnostics.append(
                        f"collection truncated: observation stream exceeded {max_bytes} bytes; "
                        "reduce probe output and re-run the lane"
                    )
                    break
                buf.extend(chunk)
                obs = read_observations(job, bytes(buf), qa, browser=browser)
                if obs.complete:
                    break
                continue

            try:
                state = runner.status(agent_id)
            except (OSError, TimeoutError, LaunchError) as exc:
                detail = _sanitize_diagnostic(str(exc) or type(exc).__name__)
                extra_diagnostics.append(
                    f"collection interrupted: status check failed ({detail}); "
                    "inspect runner logs and re-run the lane"
                )
                break

            if state == "ended":
                extra_diagnostics.append(
                    "collection interrupted: runner session ended before done record; "
                    "inspect runner logs and re-run the lane"
                )
                break

            remaining = deadline - clock()
            if remaining <= 0:
                extra_diagnostics.append(
                    f"collection interrupted: timed out after {timeout_seconds:g}s waiting for observations; "
                    "inspect runner logs or raise timeout_seconds"
                )
                break
            sleep(min(poll_interval, remaining))
    finally:
        try:
            runner.stop(agent_id)
        except (LaunchError, OSError) as exc:
            detail = _sanitize_diagnostic(str(exc) or type(exc).__name__)
            safe_id = agent_id if _SAFE_AGENT_ID.fullmatch(agent_id) else _sanitize_diagnostic(agent_id)
            extra_diagnostics.append(
                f"cleanup failed for session {safe_id}: {detail}; "
                f"stop it manually with claude -p stop --cloud {safe_id}"
            )

    if obs is None:
        obs = read_observations(job, bytes(buf), qa, browser=browser)
    complete = False if truncated else obs.complete
    if not extra_diagnostics and complete == obs.complete:
        return obs
    return replace(obs, complete=complete, diagnostics=obs.diagnostics + tuple(extra_diagnostics))


def _thread_lock_for(lock_path: Path) -> threading.Lock:
    key = lock_path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


class _TrustPromptError(Exception):
    """Raised internally when the PTY stream hits Claude Code's workspace-trust dialog."""


RunCommand = Callable[..., subprocess.CompletedProcess[str]]
RunPtyCommand = Callable[..., subprocess.CompletedProcess[str]]


def _strip_ansi(text: str) -> str:
    return _ESCAPE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def _sanitize_error_text(text: str, *, max_len: int = 160) -> str:
    return _shared_sanitize_error_text(text, max_len=max_len)


def _message_text(text: str) -> str:
    return _LOCATION_IN_TEXT.sub("<location>", _strip_ansi(text))


def _is_outage(text: str) -> bool:
    plain = _message_text(text)
    return any(pattern.search(plain) for pattern in _OUTAGE_PATTERNS)


def _is_client_error(status: int) -> bool:
    return 400 <= status < 500 and status not in _RETRYABLE_CLIENT_STATUSES


def _is_access_denied(text: str) -> bool:
    plain = _message_text(text)
    if _ACCESS_DENIED_PATTERN.search(plain):
        return True
    return any(_is_client_error(int(code)) for code in _HTTP_STATUS.findall(plain))


def _is_git_transport_failure(text: str) -> bool:
    plain = _message_text(text)
    return _GIT_TRANSPORT_PATTERN.search(plain) is not None


def _is_missing_remote_ref(text: str, ref: str) -> bool:
    raw = _strip_ansi(text)
    plain = _message_text(raw.replace(ref, "<ref>"))
    if _is_access_denied(plain) or _is_outage(plain) or _is_git_transport_failure(plain):
        return False
    return (
        re.search(
            rf"(?:^|\n)\s*(?:fatal|error):\s+(?:couldn't find remote ref|no such remote ref)\s+{re.escape(ref)}(?:\s|$)",
            raw,
            re.IGNORECASE,
        )
        is not None
    )


def _classify_stop_reply(
    returncode: int, stdout: str, stderr: str, *, under_launch_account: bool
) -> tuple[StopReplyClass, str]:
    combined = "\n".join(part for part in (stdout, stderr) if part)
    if returncode == 0:
        raw_out = stdout.strip()
        data = None
        if raw_out.startswith("{"):
            try:
                data = json.loads(raw_out)
            except ValueError:
                data = None
        if not (isinstance(data, dict) and data.get("ok") is False):
            return "acknowledged", combined
        combined = str(data.get("error") or data.get("message") or combined)
    plain = _message_text(combined)
    if is_usage_limit(plain):
        return "refused", combined
    if _is_outage(plain):
        return "unknown", combined
    if any(pattern.search(plain) for pattern in _ALREADY_ENDED_PATTERNS):
        return "already-ended", combined
    if any(pattern.search(plain) for pattern in _SESSION_NOT_FOUND_PATTERNS):
        return ("missing-session" if under_launch_account else "unknown"), combined
    if _is_access_denied(plain) or _STOP_REFUSED_PATTERN.search(plain):
        return "refused", combined
    return "unknown", combined


def _recorded_stop_reply(saved: Mapping[str, object]) -> StopReply | None:
    try:
        return StopReply(saved.get("stop_reply"), saved.get("stop_observed_at"))  # type: ignore[arg-type]
    except ValueError:
        return None


def _attributed(exc: LaunchError, failure: LaunchFailureClass) -> LaunchError:
    if isinstance(exc, LaunchFailed):
        vars(exc).setdefault("_launch_failure", failure)
    return exc


def _refuse_model_params(lane: Lane) -> None:
    if lane.model_params:
        refusal = LaunchFailed(f"{RUNNER_NAME} cannot send model_params on a cloud launch")
        raise _attributed(refusal, LaunchFailureClass.CONFIG)


def launch_failure_class(exc: Exception) -> LaunchFailureClass:
    failure = getattr(exc, "_launch_failure", None) if isinstance(exc, LaunchFailed) else None
    return failure if isinstance(failure, LaunchFailureClass) else LaunchFailureClass.UNKNOWN


def _unresolved(exc: RunnerOutage, cause: UnresolvedCause) -> RunnerOutage:
    vars(exc)["_unresolved_cause"] = cause
    return uncertain_submission(exc)


def unresolved_cause(exc: Exception) -> UnresolvedCause:
    cause = getattr(exc, "_unresolved_cause", None) if submission_uncertain(exc) else None
    return cause if isinstance(cause, UnresolvedCause) else UnresolvedCause.UNKNOWN


def _may_have_submitted(exc: LaunchError) -> bool:
    return submission_uncertain(exc) or (
        isinstance(exc, LaunchFailed)
        and not isinstance(exc, BriefTooLarge)
        and launch_failure_class(exc) in (LaunchFailureClass.NO_REPLY, LaunchFailureClass.UNKNOWN)
    )


class ProjectSetupFailure(StrEnum):
    ENVIRONMENT_UNMAPPED = "environment-unmapped"
    BASE_MISSING = "base-missing"
    WORKSPACE_REFUSED = "workspace-refused"


def _project_setup(exc: LaunchFailed, failure: ProjectSetupFailure) -> LaunchFailed:
    vars(exc).setdefault("_project_setup_failure", failure)
    return exc


def project_setup_failure(exc: Exception) -> ProjectSetupFailure | None:
    """Return the ProjectSetupFailure the runner tagged on ``exc``.

    None for any untagged failure, including one rebuilt from message text.
    """
    failure = getattr(exc, "_project_setup_failure", None) if isinstance(exc, LaunchFailed) else None
    return failure if isinstance(failure, ProjectSetupFailure) else None


def _has_session_evidence(output: str) -> bool:
    session, url, _ = _claude_cloud_exec.launch_fields(output)
    return bool(
        session or url or '"session_id"' in output or '"url"' in output
        or _claude_cloud_exec._CLOUD_SESSION_CREATED.search(_strip_ansi(output))
        or _claude_cloud_exec._ends_in_session_banner(output)
    )


def _workspace_refusal(location: str, output: str, *, first_account: bool, has_session: bool = False) -> LaunchError:
    refusal = LaunchFailed(
        f"claude workspace trust is not accepted for {location}; "
        "pre-trust this folder once with the QA worker's Claude config directory"
    )
    if not first_account or has_session or _has_session_evidence(output):
        return _attributed(refusal, LaunchFailureClass.UNKNOWN)
    refused = _attributed(refusal, LaunchFailureClass.WORKSPACE_REFUSED)
    return _project_setup(refused, ProjectSetupFailure.WORKSPACE_REFUSED)


def _classify_cli_failure(prefix: str, text: str, returncode: int) -> LaunchFailed | RunnerOutage | UsageLimit:
    plain = _message_text(text)
    detail = _sanitize_error_text(text) or f"exit {returncode}"
    if is_usage_limit(plain):
        return UsageLimit(f"{prefix}: {detail}")
    if _is_access_denied(plain):
        return LaunchFailed(f"{prefix}: {detail}")
    if _is_outage(plain):
        return RunnerOutage(f"{prefix}: {detail}")
    return LaunchFailed(f"{prefix}: {detail}")


def _git_failure(prefix: str, stdout: str, stderr: str, returncode: int) -> LaunchError:
    combined = "\n".join(part for part in (stderr, stdout) if part)
    err = _sanitize_error_text(combined) or f"exit {returncode}"
    if not _is_access_denied(combined) and (_is_outage(combined) or _is_git_transport_failure(combined)):
        return RunnerOutage(f"{prefix}: {err}")
    return _attributed(LaunchFailed(f"{prefix}: {err}"), LaunchFailureClass.CHECKOUT)


def _assert_safe_host_path(path: Path, *, home: Path) -> Path:
    resolved = path.resolve()
    home_resolved = home.resolve()
    protected = (
        *((home_resolved / sub).resolve() for sub in _FORBIDDEN_HOST_SUBPATHS),
        *(prefix.resolve() for prefix in _FORBIDDEN_ABSOLUTE_PREFIXES),
    )
    for item in protected:
        if resolved == item or item in resolved.parents or resolved in item.parents:
            raise LaunchFailed(f"refusing host path that overlaps a protected directory: {item}")
    return resolved


def _assert_safe_source(url: str, *, home: Path) -> str:
    try:
        check_remote_url(url)
    except WorktreeError as exc:
        raise LaunchFailed(str(exc)) from None
    match = _URL_SCHEME.match(url)
    if match and match.group(1).lower() in _REMOTE_SCHEMES:
        return url
    if match and match.group(1) == "file":
        decoded = unquote(match.group(2))
        if "/" not in decoded:
            raise LaunchFailed(f"unsupported repository source: {url!r}")
        _assert_safe_host_path(Path(decoded[decoded.index("/"):]), home=home)
        return url
    first = url.split("/", 1)[0]
    if match or "::" in first or first.lower().startswith("file:"):
        raise LaunchFailed(f"unsupported repository source: {url!r}")
    _assert_safe_host_path(Path(url), home=home)
    return url


def _branch_slug(base_ref: str) -> str:
    if _SIMPLE_SLUG.fullmatch(base_ref) and base_ref not in (".", ".."):
        return base_ref
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "__", base_ref).strip("._-") or "ref"
    digest = hashlib.sha256(base_ref.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned[:48]}-{digest}"


def _lane_marker_stem(lane_id: str) -> str:
    return hashlib.sha256(lane_id.encode("utf-8")).hexdigest()[:24]


def _lane_marker_name(lane_id: str) -> str:
    return f"{_lane_marker_stem(lane_id)}.json"


def _read_json(path: Path) -> dict:
    try:
        if path.is_symlink():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise LaunchFailed(f"refusing to write symlink marker: {path.name}")
    body = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_json_if_absent(path: Path, data: Mapping[str, object]) -> bool:
    """Atomically write JSON only if `path` does not already exist."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(data, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        try:
            os.link(tmp_name, path)
            return True
        except FileExistsError:
            return False
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _observation_key_path(work_root: Path) -> Path:
    return work_root / "pool-observation.key"


def _read_observation_key(work_root: Path) -> bytes | None:
    try:
        key = _observation_key_path(work_root).read_bytes()
    except OSError:
        return None
    return key if len(key) == 32 else None


def _ensure_observation_key(work_root: Path) -> bytes | None:
    path = _observation_key_path(work_root)
    try:
        if not path.exists():
            work_root.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(work_root))
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(os.urandom(32))
                try:
                    os.link(tmp_name, path)
                except FileExistsError:
                    pass
            finally:
                os.unlink(tmp_name)
    except OSError:
        return None
    return _read_observation_key(work_root)


def _mac(key: bytes, *parts: str) -> str:
    return hmac.new(key, "\0".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


def _pool_labels(key: bytes, repo: str, environment: str, accounts: Sequence[str]) -> dict[str, str]:
    members = sorted(accounts)
    scope = _mac(key, "scope", repo, environment, *members)[:10]
    labels = {account: f"{scope}.{_mac(key, 'member', scope, account)[:10]}" for account in members}
    return labels if len(set(labels.values())) == len(labels) else {}


def _pool_member(record: Mapping[str, object]) -> str | None:
    value = record.get("pool_member")
    return value if isinstance(value, str) and POOL_MEMBER.fullmatch(value) else None


def _without_pool_member(record: Mapping[str, object]) -> dict[str, object]:
    return {key: value for key, value in record.items() if key != "pool_member"}


def _read_refusal(path: Path) -> dict:
    try:
        info = path.lstat()
    except OSError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_REFUSAL_BYTES:
        return {}
    return _read_json(path)


def _lane_record(session_record: Mapping[str, object]) -> dict[str, object]:
    return {key: value for key, value in session_record.items() if key != "state"}


def _parse_int_env(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return default


def _default_run(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_STOP_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=None if cwd is None else str(cwd),
        env=None if env is None else dict(env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        proc.terminate()
    deadline = time.monotonic() + _KILL_GRACE_SECONDS
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            proc.kill()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _default_run_pty(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_LAUNCH_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    master_fd, slave_fd = pty.openpty()
    proc: subprocess.Popen[bytes] | None = None
    try:
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", _PTY_ROWS, _PTY_COLS, 0, 0))
        except OSError:
            pass

        def _attach_ctty() -> None:
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        proc = subprocess.Popen(
            list(argv),
            cwd=None if cwd is None else str(cwd),
            env=None if env is None else dict(env),
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            preexec_fn=_attach_ctty,
        )
    except Exception:
        os.close(master_fd)
        os.close(slave_fd)
        raise

    os.close(slave_fd)
    buf = bytearray()
    deadline = time.monotonic() + timeout
    trust_detected = False
    timed_out = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            poll_wait = min(0.1, remaining) if proc.poll() is None else 0.05
            ready, _, _ = select.select([master_fd], [], [], poll_wait)
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                if len(buf) < _MAX_OUTPUT_BYTES:
                    buf.extend(chunk[: _MAX_OUTPUT_BYTES - len(buf)])
                if _claude_cloud_exec._looks_like_trust_prompt(buf.decode("utf-8", errors="replace")):
                    trust_detected = True
                    break
            elif proc.poll() is not None:
                break

        if trust_detected:
            _claude_cloud_exec._drain_queued_output(master_fd, buf, deadline)
        if trust_detected or timed_out:
            _terminate_process_group(proc)
        else:
            remaining = max(0.5, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_process_group(proc)
    finally:
        os.close(master_fd)

    output = buf.decode("utf-8", errors="replace")
    if trust_detected:
        raise _TrustPromptError(output)
    if timed_out:
        raise subprocess.TimeoutExpired(list(argv), timeout, output=output)
    return subprocess.CompletedProcess(list(argv), proc.returncode, output, "")


@dataclass(frozen=True)
class _Account:
    cli_environment: str | None
    config_dir: str


@dataclass(frozen=True)
class _Started:
    launched: Launched
    machine: str
    checkout: str
    config_dir: str
    pool_member: str | None = None
    adopted: bool = False
    account: str | None = None


def _started(
    proc: subprocess.CompletedProcess[str], checkout: str, config_dir: str, *, first_account: bool,
    helper_reply: Mapping[str, object] | None = None,
) -> _Started:
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    if _claude_cloud_exec._looks_like_trust_prompt(combined):
        raise _workspace_refusal(checkout, combined, first_account=first_account)
    err_text = combined if proc.returncode != 0 else _claude_cloud_exec.launch_payload_error(combined)
    if err_text is not None:
        failure = _classify_cli_failure("claude --cloud failed", err_text, proc.returncode)
        if (
            proc.returncode != 0 and first_account and isinstance(failure, LaunchFailed)
            and _SIGNIN_REFUSAL.fullmatch(_strip_ansi(combined).strip())
            and not _is_access_denied(combined) and not _has_session_evidence(combined)
            and (helper_reply is None or _unambiguous_cli_exit(helper_reply))
        ):
            refusal = LaunchFailed("claude --cloud refused the launch: account sign-in required")
            raise _attributed(refusal, LaunchFailureClass.SIGNIN_REFUSED)
        raise _attributed(failure, LaunchFailureClass.CLI_REJECTED)
    launched, machine = parse_launch_output(combined)
    return _Started(launched, machine, checkout, config_dir)


def parse_launch_output(output: str) -> tuple[Launched, str]:
    """Parse session ID, URL, and optional machine from `claude --cloud` output."""
    agent_id, url, machine = _claude_cloud_exec.launch_fields(output)
    if not agent_id or not url:
        raise _attributed(
            LaunchFailed("claude --cloud did not print a session id and view URL"), LaunchFailureClass.NO_REPLY,
        )
    return _validated_launched(agent_id, url), machine


def _validated_launched(agent_id: str, url: str) -> Launched:
    if not _SAFE_AGENT_ID.fullmatch(agent_id) or ".." in agent_id:
        raise _attributed(
            LaunchFailed(f"claude --cloud returned an unsafe session id: {agent_id!r}"), LaunchFailureClass.NO_REPLY,
        )
    if not url.startswith("https://") or any(ch.isspace() for ch in url):
        raise _attributed(
            LaunchFailed("claude --cloud returned an invalid session URL"), LaunchFailureClass.NO_REPLY,
        )
    from_url = _claude_cloud_exec._SESSION_FROM_URL.search(url)
    if from_url and from_url.group(1) != agent_id:
        raise _attributed(
            LaunchFailed("claude --cloud session link and session id disagree"), LaunchFailureClass.NO_REPLY,
        )
    return Launched(agent_id=agent_id, url=url)


@dataclass(frozen=True)
class BotSshTarget:
    device: str
    alias: str
    user: str
    workdir_root: str

    def __post_init__(self) -> None:
        self._remote_target()

    def _remote_target(self) -> RemoteTarget:
        try:
            return RemoteTarget(self.device, self.alias, self.user, self.workdir_root, job_id=_SSH_JOB_ID)
        except RemoteError as exc:
            raise _attributed(
                LaunchFailed(f"claude bot on {self.device}: {exc}"), LaunchFailureClass.CONFIG,
            ) from None

    @property
    def label(self) -> str:
        return f"{self.user}@{self.alias}"

    @property
    def work_root(self) -> str:
        return f"{self.workdir_root}/qa-claude"

    @property
    def repo_cache(self) -> str:
        return f"{self.workdir_root}/qa-claude/repos"

    def argv(self, script: str) -> list[str]:
        return ssh_argv(self._remote_target(), script)


def _no_remote() -> BotSshTarget | None:
    return None


def remote_target_from_machines(
    machines: MachinesConfig, *, current_user: str | None = None
) -> BotSshTarget | None:
    device = machines.device(machines.orch_host)
    if device is None or device.local or "claude" not in device.harnesses:
        return None
    user = pwd.getpwuid(os.geteuid()).pw_name if current_user is None else current_user
    if user == device.harnesses["claude"]:
        return None
    fields = {
        "ssh_alias": device.ssh_alias_for("claude"),
        "ssh_user": device.login_for("claude"),
        "workdir_root": device.workdir_for("claude"),
    }
    for name, value in fields.items():
        if not value or is_placeholder(value):
            raise _attributed(
                LaunchFailed(f"machines.yml device {device.name} has no usable {name} for the claude bot"),
                LaunchFailureClass.CONFIG,
            )
    return BotSshTarget(device.name, fields["ssh_alias"], fields["ssh_user"], fields["workdir_root"])


def _helper_script() -> str:
    source = _HELPER_SOURCE.read_text(encoding="utf-8")
    inner = shlex.quote('echo; exec python3 -I -S -c "$1"')
    script = f"exec {LOGIN_SHELL} -lc {inner} {LOGIN_NAME} {shlex.quote(source)}"
    if len(script.encode("utf-8")) > _MAX_HELPER_SCRIPT_BYTES:
        raise LaunchFailed(f"claude exec helper exceeds {_MAX_HELPER_SCRIPT_BYTES} bytes as one ssh argument")
    return script


_HELPER_UNRESOLVED: Mapping[object, UnresolvedCause] = MappingProxyType({
    "timeout": UnresolvedCause.CLI_TIMEOUT,
    "unresolved": UnresolvedCause.SUBMISSION_UNRESOLVED,
})


def _helper_outage(label: str, reply: Mapping[str, object]) -> Exception:
    detail = _reply_error(reply)
    if reply.get("kind") == "timeout":
        snippet = _sanitize_error_text(_reply_text(reply, "output"))
        if snippet:
            detail = f"{detail}; output: {snippet}"
    outage = RunnerOutage(f"claude helper on {label} failed ({reply.get('kind')}): {detail}")
    cause = _HELPER_UNRESOLVED.get(reply.get("kind"))
    return outage if cause is None else _unresolved(outage, cause)


def _helper_refused(label: str, reply: Mapping[str, object]) -> Exception:
    return LaunchFailed(f"claude helper on {label} failed ({reply.get('kind')}): {_reply_error(reply)}")


def _first_account(reply: Mapping[str, object], account_count: int) -> bool:
    # A legacy pooled reply cannot rule out an earlier usage limit.
    return reply.get("first_account", account_count == 1) is True


def _recorded_account(record: Mapping[str, object]) -> str | None:
    account = record.get("account")
    return account if isinstance(account, str) and ACCOUNT_ID.fullmatch(account) else None


def _served_account(record: Mapping[str, object], pool: Sequence[AccountTarget[_Account]]) -> str | None:
    if (account := _recorded_account(record)) is not None:
        return account
    # A record from before accounts were recorded names only its config directory.
    in_dir = [member.account for member in pool if member.target.config_dir == record.get("config_dir")]
    return in_dir[0] if len(in_dir) == 1 else None


def _missing_base(prefix: str, stdout: str, stderr: str, base_ref: str) -> LaunchFailed | None:
    """The tagged failure when git's output says the base branch is not on the remote."""
    combined = "\n".join(part for part in (stderr, stdout) if part)
    if not _is_missing_remote_ref(combined, f"refs/heads/{base_ref}"):
        return None
    missing = LaunchFailed(f"{prefix}: {_sanitize_error_text(combined)}")
    return _project_setup(_attributed(missing, LaunchFailureClass.CHECKOUT), ProjectSetupFailure.BASE_MISSING)


def _helper_git_error(label: str, reply: Mapping[str, object]) -> Exception:
    return _git_failure(
        f"git {_reply_text(reply, 'subcommand')} failed on {label}",
        _reply_text(reply, "stdout"),
        _reply_text(reply, "stderr"),
        _reply_returncode(reply),
    )


class _NoEligibleAccount(Exception):
    pass


def _helper_no_account(_label: str, _reply: Mapping[str, object]) -> Exception:
    return _NoEligibleAccount()


def _helper_brief_too_large(_label: str, reply: Mapping[str, object]) -> Exception:
    return BriefTooLarge(_reply_error(reply))


_HELPER_FAILURES: dict[str, Callable[[str, Mapping[str, object]], Exception]] = {
    "brief_too_large": _helper_brief_too_large,
    "no_account": _helper_no_account,
    "timeout": _helper_outage,
    "unresolved": _helper_outage,
    "not_found": _helper_outage,
    "os_error": _helper_outage,
    "git_timeout": _helper_outage,
    "git_error": _helper_git_error,
}


# The helper raises these only after it has checked for an earlier send of the lane.
_AFTER_PRIOR_CHECK = (
    "brief_too_large", "no_account", "not_found", "git_error", "git_timeout", "git_not_found", "git_os_error",
)


def _reply_text(reply: Mapping[str, object], key: str) -> str:
    value = reply.get(key)
    return value if isinstance(value, str) else ""


def _reply_stdout(reply: Mapping[str, object]) -> str:
    return _reply_text(reply, "stdout") or _reply_text(reply, "output")


def _reply_error(reply: Mapping[str, object]) -> str:
    return _sanitize_error_text(_reply_text(reply, "error")) or "no detail"


def _reply_returncode(reply: Mapping[str, object]) -> int:
    code = reply.get("returncode")
    return code if type(code) is int and code != 0 else 1


def _unambiguous_cli_exit(reply: Mapping[str, object]) -> bool:
    code = reply.get("returncode")
    return (
        type(code) is int and code != 0
        and "session_id" not in reply and "url" not in reply
        and not (reply.get("stdout") and reply.get("output"))
    )


def _helper_reply(label: str, result: Exchanged, *, launch: bool) -> Mapping[str, object]:
    stderr = _sanitize_error_text(result.stderr)
    if result.code == SSH_UNREACHABLE and not result.timed_out and _SSH_AUTH_REFUSED.search(result.stderr):
        # Even a lone newline can be the login shell's echo before the helper starts.
        raise _attributed(
            LaunchFailed(f"ssh to {label} was refused: {stderr}"),
            LaunchFailureClass.UNKNOWN if result.stdout else LaunchFailureClass.CONFIG,
        )
    if result.timed_out or result.code == SSH_UNREACHABLE:
        detail = stderr or ("timed out" if result.timed_out else f"exit {SSH_UNREACHABLE}")
        outage = RunnerOutage(f"cannot reach {label} over ssh: {detail}")
        # A launch exchange that dropped after connecting may already have started the session.
        if launch and (result.timed_out or not _SSH_NEVER_CONNECTED.search(result.stderr)):
            raise _unresolved(outage, UnresolvedCause.TRANSPORT_LOST)
        raise outage
    if result.code != 0:
        raise _attributed(
            LaunchFailed(f"claude helper on {label} exited {result.code}: {stderr or 'no detail'}"),
            LaunchFailureClass.NO_REPLY,
        )
    lines = [line for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    try:
        reply = json.loads(lines[-1]) if lines else None
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        raise _attributed(
            LaunchFailed(f"claude helper on {label} did not answer with a JSON reply"), LaunchFailureClass.NO_REPLY,
        )
    return reply


@dataclass(frozen=True)
class _RemoteHelper:
    target: BotSshTarget
    transport: ByteTransport

    def run(
        self, request: VersionRequest | LaunchRequest | StopRequest, *, timeout: float, sent_before: bool = False
    ) -> tuple[subprocess.CompletedProcess[str], Mapping[str, object]]:
        with keeping_uncertain(sent_before):
            argv = self.target.argv(_helper_script())
            payload = json.dumps(asdict(request) | {"op": _HELPER_OPS[type(request)]}).encode("utf-8")
            reply = _helper_reply(
                self.target.label, self.transport.exchange(argv, timeout=timeout, input=payload),
                launch=isinstance(request, LaunchRequest),
            )
        if reply.get("ok") is True:
            return subprocess.CompletedProcess(argv, 0, _reply_stdout(reply), _reply_text(reply, "stderr")), reply
        kind = reply.get("kind")
        if kind == "trust_prompt":
            output = "\n".join(_reply_text(reply, key) for key in ("output", "stdout", "stderr"))
            raise _workspace_refusal(
                f"{reply.get('checkout')} on {self.target.label}", output,
                first_account=isinstance(request, LaunchRequest) and _first_account(reply, len(request.accounts)),
                has_session="session_id" in reply or "url" in reply,
            )
        if kind == "cli_error":
            proc = subprocess.CompletedProcess(
                argv, _reply_returncode(reply), _reply_stdout(reply), _reply_text(reply, "stderr")
            )
            return proc, reply
        failure = _HELPER_FAILURES.get(kind, _helper_refused) if isinstance(kind, str) else _helper_refused
        with keeping_uncertain(sent_before and kind not in _AFTER_PRIOR_CHECK):
            if (
                kind == "git_error"
                and isinstance(request, LaunchRequest)
                and _reply_text(reply, "subcommand") == "fetch"
                and (missing := _missing_base(
                    f"git fetch failed on {self.target.label}",
                    _reply_text(reply, "stdout"), _reply_text(reply, "stderr"), request.base_ref,
                )) is not None
            ):
                raise missing
            raise failure(self.target.label, reply)


@dataclass(frozen=True)
class ClaudeCloudConfig:
    config_dir: Path | None
    work_root: Path = DEFAULT_WORK_ROOT
    repo_cache_root: Path = DEFAULT_REPO_CACHE
    claude_binary: str = DEFAULT_BINARY
    git_binary: str = "git"
    launch_timeout_seconds: int = DEFAULT_LAUNCH_TIMEOUT_SECONDS
    stop_timeout_seconds: int = DEFAULT_STOP_TIMEOUT_SECONDS
    repo_url_template: str = DEFAULT_REPO_URL_TEMPLATE
    stop_message: str = DEFAULT_STOP_MESSAGE
    environments: EnvironmentMap = field(default_factory=lambda: MappingProxyType({}))
    pool_observation: bool = False

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ClaudeCloudConfig:
        env = os.environ if environ is None else environ
        raw_config = env.get(CONFIG_DIR_ENV, "").strip()
        config_dir = Path(raw_config) if raw_config else None
        work_root = Path(env.get(WORK_ROOT_ENV) or DEFAULT_WORK_ROOT)
        repo_cache = Path(env.get(REPO_CACHE_ENV) or DEFAULT_REPO_CACHE)
        binary = env.get(BINARY_ENV) or DEFAULT_BINARY
        launch_timeout = _parse_int_env(env, LAUNCH_TIMEOUT_ENV, DEFAULT_LAUNCH_TIMEOUT_SECONDS)
        stop_timeout = _parse_int_env(env, STOP_TIMEOUT_ENV, DEFAULT_STOP_TIMEOUT_SECONDS)
        url_template = env.get(REPO_URL_TEMPLATE_ENV) or DEFAULT_REPO_URL_TEMPLATE
        environments = parse_environment_map(env.get(ENVIRONMENTS_ENV, ""))
        return cls(
            config_dir=config_dir,
            work_root=work_root,
            repo_cache_root=repo_cache,
            claude_binary=binary,
            launch_timeout_seconds=launch_timeout,
            stop_timeout_seconds=stop_timeout,
            repo_url_template=url_template,
            environments=environments,
            pool_observation=env.get(POOL_OBSERVATION_ENV, "").strip() == "1",
        )


class ClaudeCloudRunner:
    def __init__(
        self,
        config: ClaudeCloudConfig | None = None,
        *,
        run: RunCommand = _default_run,
        run_pty: RunPtyCommand = _default_run_pty,
        home: Path | None = None,
        environ: Mapping[str, str] | None = None,
        remote: Callable[[], BotSshTarget | None] = _no_remote,
        transport: ByteTransport | None = None,
        account_states: AccountStateReader | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config or ClaudeCloudConfig.from_env(environ)
        self._clock = clock
        self._stop_replies: dict[str, StopReply] = {}
        self._account_states = account_states
        self._run = run
        self._run_pty = run_pty
        self._home = Path.home() if home is None else Path(home)
        self._environ = os.environ if environ is None else environ
        self._by_lane: dict[str, Launched] = {}
        self._version: str | None = None
        self._remote = remote
        self._transport = transport or SshTransport()
        self._remote_helper: _RemoteHelper | None = None
        self._remote_resolved = False

    def _helper(self) -> _RemoteHelper | None:
        if not self._remote_resolved:
            target = self._remote()
            self._remote_helper = None if target is None else _RemoteHelper(target, self._transport)
            self._remote_resolved = True
        return self._remote_helper

    def _work_root(self) -> Path:
        return _assert_safe_host_path(self.config.work_root, home=self._home)

    def _repo_cache_root(self) -> Path:
        return _assert_safe_host_path(self.config.repo_cache_root, home=self._home)

    def _lane_marker(self, lane_id: str) -> Path:
        return _assert_safe_host_path(
            self._work_root() / "lanes" / _lane_marker_name(lane_id),
            home=self._home,
        )

    def _lane_lock(self, lane_id: str) -> Path:
        return _assert_safe_host_path(
            self._work_root() / "lanes" / f"{_lane_marker_stem(lane_id)}.lock",
            home=self._home,
        )

    def _dispatch_marker(self, lane_id: str) -> Path:
        return _assert_safe_host_path(
            self._work_root() / "lanes" / f"{_lane_marker_stem(lane_id)}.dispatched",
            home=self._home,
        )

    def _submission_marker(self, lane_id: str) -> Path:
        return _assert_safe_host_path(
            self._work_root() / "lanes" / f"{_lane_marker_stem(lane_id)}.submitting",
            home=self._home,
        )

    def _sent_before(self, lane_id: str) -> bool:
        for marker in (self._dispatch_marker(lane_id), self._submission_marker(lane_id)):
            try:
                marker.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                return True
            return True
        return False

    @contextmanager
    def _submitting(self, lane_id: str) -> Iterator[None]:
        """Leave a marker behind unless the CLI definitely refused, so a replay never submits the lane again."""
        marker = self._submission_marker(lane_id)
        marker.touch()
        try:
            yield
        except LaunchError as exc:
            if not _may_have_submitted(exc):
                marker.unlink(missing_ok=True)
            raise

    def _sessions_dir(self) -> Path:
        return _assert_safe_host_path(self._work_root() / "sessions", home=self._home)

    def _session_marker(self, agent_id: str) -> Path:
        if not _SAFE_AGENT_ID.fullmatch(agent_id) or ".." in agent_id:
            raise LaunchFailed(f"unsafe agent_id: {agent_id!r}")
        return _assert_safe_host_path(
            self._sessions_dir() / f"{agent_id}.json",
            home=self._home,
        )

    def _session_lock(self, agent_id: str) -> Path:
        if not _SAFE_AGENT_ID.fullmatch(agent_id) or ".." in agent_id:
            raise LaunchFailed(f"unsafe agent_id: {agent_id!r}")
        return _assert_safe_host_path(
            self._sessions_dir() / f"{agent_id}.lock",
            home=self._home,
        )

    def _validate_config_dir(self, value: str, label: str) -> str:
        raw = value.strip()
        if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
            raise LaunchFailed(f"{label} is invalid")
        return raw

    def _config_dir(self) -> str:
        if self.config.config_dir is None:
            raise LaunchFailed(f"{CONFIG_DIR_ENV} is not set")
        return self._validate_config_dir(str(self.config.config_dir), CONFIG_DIR_ENV)

    def _version_config_dir(self) -> str:
        if self.config.config_dir is not None:
            return self._config_dir()
        for name, mapped in self.config.environments.items():
            targets = (mapped,) if isinstance(mapped, str) else tuple(entry.target for entry in mapped)
            for target in targets:
                if Path(target.strip()).is_absolute():
                    return self._validate_config_dir(target, f"{ENVIRONMENTS_ENV}[{name}]")
        raise LaunchFailed(f"{CONFIG_DIR_ENV} is not set")

    def _cli_env(self, config_dir: str | None = None) -> dict[str, str]:
        resolved = self._config_dir() if config_dir is None else self._validate_config_dir(config_dir, CONFIG_DIR_ENV)
        base = {
            name: value
            for name, value in self._environ.items()
            if name in _CLI_ENV_ALLOWLIST or name.startswith("LC_")
        }
        return account_environ(base, "claude", resolved)

    def _resolve_target(self, name: str, mapped: str) -> _Account:
        target = mapped.strip()
        if _CCPOOL_ID.fullmatch(target):
            return _Account(target, self._config_dir())
        if Path(target).is_absolute():
            return _Account(None, self._validate_config_dir(target, f"{ENVIRONMENTS_ENV}[{name}]"))
        raise LaunchFailed(
            f"invalid {ENVIRONMENTS_ENV} target for {name!r}: expected a ccpool_... id or absolute config directory path"
        )

    def _resolve_environment(self, environment: str | None) -> _Account | tuple[AccountTarget[_Account], ...]:
        name = (environment or "").strip()
        if not name:
            raise LaunchFailed("qa.claude_cloud.environment is empty")
        if not _SAFE_OPTION_VALUE.fullmatch(name):
            raise LaunchFailed(f"unsafe environment name: {environment!r}")
        mapped = self.config.environments.get(name)
        if isinstance(mapped, str):
            return self._resolve_target(name, mapped)
        if mapped is not None:
            return tuple(AccountTarget(entry.account, self._resolve_target(name, entry.target)) for entry in mapped)
        if _CCPOOL_ID.fullmatch(name):
            return _Account(name, self._config_dir())
        unmapped = LaunchFailed(
            f"Claude Code --environment expects a self-hosted environment id (ccpool_...), got {name!r}; "
            f"map {name!r} in {ENVIRONMENTS_ENV} to a ccpool_... id or a dedicated /remote-env config directory"
        )
        raise _project_setup(unmapped, ProjectSetupFailure.ENVIRONMENT_UNMAPPED)

    def _validate_lane(self, lane: Lane) -> str:
        if not _SAFE_REPO.fullmatch(lane.repo) or ".." in lane.repo:
            raise LaunchFailed(f"unsafe repository name: {lane.repo!r}")
        if not _SAFE_REF.fullmatch(lane.base_ref) or ".." in lane.base_ref or lane.base_ref.startswith("-"):
            raise LaunchFailed(f"unsafe base_ref: {lane.base_ref!r}")
        if lane.model is not None and not _SAFE_OPTION_VALUE.fullmatch(lane.model):
            raise LaunchFailed(f"unsafe model name: {lane.model!r}")
        for sha in lane.commits:
            if not _SHA.fullmatch(sha):
                raise LaunchFailed(f"unsafe commit: {sha!r}")
        return _assert_safe_source(self.config.repo_url_template.format(repo=lane.repo), home=self._home)

    def checkout_path_for(self, repo: str, base_ref: str) -> Path:
        if not _SAFE_REPO.fullmatch(repo) or ".." in repo:
            raise LaunchFailed(f"unsafe repository name: {repo!r}")
        if not _SAFE_REF.fullmatch(base_ref) or ".." in base_ref or base_ref.startswith("-"):
            raise LaunchFailed(f"unsafe base_ref: {base_ref!r}")
        owner, name = repo.split("/", 1)
        return _assert_safe_host_path(
            self._work_root() / "checkouts" / f"{owner}__{name}" / _branch_slug(base_ref),
            home=self._home,
        )

    @contextmanager
    def _lock(self, lock_path: Path) -> Iterator[None]:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        thread_lock = _thread_lock_for(lock_path)
        with thread_lock:
            with lock_path.open("a+", encoding="utf-8") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _git(
        self,
        *args: str,
        cwd: Path | None = None,
        timeout: int = DEFAULT_GIT_TIMEOUT_SECONDS,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._run([self.config.git_binary, *args], cwd=cwd, env=self._environ, timeout=timeout)
        except FileNotFoundError:
            raise _attributed(LaunchFailed("git binary is not installed"), LaunchFailureClass.CHECKOUT) from None
        except subprocess.TimeoutExpired:
            raise RunnerOutage("git command timed out") from None
        except OSError as exc:
            raise _attributed(LaunchFailed(f"git invocation failed: {exc}"), LaunchFailureClass.CHECKOUT) from None

    def _raise_git_failure(self, subcommand: str, proc: subprocess.CompletedProcess[str]) -> None:
        raise _git_failure(f"git {subcommand} failed", proc.stdout or "", proc.stderr or "", proc.returncode)

    def _git_ok(self, *args: str, cwd: Path | None = None, timeout: int = DEFAULT_GIT_TIMEOUT_SECONDS) -> str:
        proc = self._git(*args, cwd=cwd, timeout=timeout)
        if proc.returncode != 0:
            self._raise_git_failure(args[0], proc)
        return (proc.stdout or "").strip()

    def _drop_export_tags(self, repo: Path) -> None:
        for tag in self._git_ok("for-each-ref", "--format=%(refname)", "refs/tags/factory-qa", cwd=repo).split():
            self._git_ok("update-ref", "-d", tag, cwd=repo)

    def _prepare_checkout(self, lane: Lane, remote_url: str) -> Path:
        owner, name = lane.repo.split("/", 1)
        cache_root = self._repo_cache_root()
        repo_cache = _assert_safe_host_path(cache_root / f"{owner}__{name}.git", home=self._home)
        cache_lock = cache_root / f"{owner}__{name}.lock"
        checkout = self.checkout_path_for(lane.repo, lane.base_ref)
        lane_refs = f"refs/factory-qa/{_lane_marker_stem(lane.lane_id)}"
        temp_ref = f"{lane_refs}/base"
        commit_refs = [f"{lane_refs}/c{index}" for index in range(len(lane.commits))]

        with self._lock(cache_lock):
            if not repo_cache.exists():
                repo_cache.parent.mkdir(parents=True, exist_ok=True)
                self._git_ok("clone", "--bare", "--", remote_url, str(repo_cache))
            else:
                self._git_ok("remote", "set-url", "origin", remote_url, cwd=repo_cache)
                self._drop_export_tags(repo_cache)

            if _SHA.fullmatch(lane.base_ref):
                branch_ref = f"refs/heads/{lane.base_ref}"
                branch_proc = self._git(
                    "fetch", "origin", f"+{branch_ref}:{temp_ref}", cwd=repo_cache
                )
                if branch_proc.returncode == 0:
                    is_branch = True
                else:
                    combined = "\n".join(part for part in (branch_proc.stderr, branch_proc.stdout) if part)
                    if not _is_missing_remote_ref(combined, branch_ref):
                        self._raise_git_failure("fetch", branch_proc)
                    self._git_ok("fetch", "origin", f"+{lane.base_ref}:{temp_ref}", cwd=repo_cache)
                    is_branch = False
            else:
                branch_ref = f"refs/heads/{lane.base_ref}"
                branch_proc = self._git("fetch", "origin", f"+{branch_ref}:{temp_ref}", cwd=repo_cache)
                if branch_proc.returncode != 0:
                    missing = _missing_base(
                        "git fetch failed", branch_proc.stdout or "", branch_proc.stderr or "", lane.base_ref
                    )
                    if missing is None:
                        self._raise_git_failure("fetch", branch_proc)
                    raise missing
                is_branch = True
            try:
                for ref, sha in zip(commit_refs, lane.commits):
                    self._git_ok("fetch", "origin", f"+{sha}:{ref}", cwd=repo_cache)
                base_sha = self._git_ok("rev-parse", "--verify", f"{temp_ref}^{{commit}}", cwd=repo_cache)
                if not (checkout / ".git").exists():
                    if checkout.exists() or checkout.is_symlink():
                        if checkout.is_symlink() or checkout.is_file():
                            checkout.unlink()
                        else:
                            shutil.rmtree(checkout)
                    checkout.parent.mkdir(parents=True, exist_ok=True)
                    staging = _assert_safe_host_path(checkout.parent / f".{checkout.name}.init", home=self._home)
                    if staging.exists() or staging.is_symlink():
                        if staging.is_symlink() or staging.is_file():
                            staging.unlink()
                        else:
                            shutil.rmtree(staging)
                    self._git_ok("init", "--quiet", str(staging))
                    staging.rename(checkout)
                self._git_ok("config", "remote.origin.url", remote_url, cwd=checkout)
                self._git_ok("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=checkout)
                self._drop_export_tags(checkout)
                self._git_ok(
                    "fetch", "--force", str(repo_cache), f"+{temp_ref}:refs/remotes/origin/{lane.base_ref}",
                    cwd=checkout,
                )
                self._drop_export_tags(checkout)
                for ref, sha in zip(commit_refs, lane.commits):
                    self._git_ok(
                        "fetch", "--no-tags", str(repo_cache), f"+{ref}:refs/tags/factory-qa/{sha}", cwd=checkout
                    )
                self._git_ok("update-ref", repository_binding_tag(lane.repo), base_sha, cwd=checkout)
            finally:
                for ref in (temp_ref, *commit_refs):
                    self._git("update-ref", "-d", ref, cwd=repo_cache)

        # Clean any local drift (including nested git repos) before checkout so advancing base_ref stays clean.
        if self._git("rev-parse", "--verify", "HEAD", cwd=checkout).returncode == 0:
            self._git_ok("reset", "--hard", "--quiet", "HEAD", cwd=checkout)
        self._git_ok("clean", "-ffdx", "-q", cwd=checkout)
        if is_branch:
            self._git_ok("checkout", "--quiet", "-B", lane.base_ref, base_sha, cwd=checkout)
            self._git_ok("config", f"branch.{lane.base_ref}.remote", "origin", cwd=checkout)
            self._git_ok("config", f"branch.{lane.base_ref}.merge", f"refs/heads/{lane.base_ref}", cwd=checkout)
        else:
            self._git_ok("checkout", "--quiet", "--detach", base_sha, cwd=checkout)
        self._git_ok("reset", "--hard", "--quiet", base_sha, cwd=checkout)
        self._git_ok("clean", "-ffdx", "-q", cwd=checkout)
        return checkout

    def build_launch_argv(self, lane: Lane, *, cli_environment: str | None = None) -> list[str]:
        _refuse_model_params(lane)
        argv = [self.config.claude_binary]
        if cli_environment:
            argv.extend(["--environment", cli_environment])
        if lane.model:
            argv.extend(["--model", lane.model])
        argv.extend(["--cloud", lane.brief])
        return argv

    def build_stop_argv(self, agent_id: str) -> list[str]:
        return [
            self.config.claude_binary,
            "-p",
            self.config.stop_message,
            "--cloud",
            agent_id,
            "--output-format",
            "json",
        ]

    def served_account(self, lane_id: str, agent_id: str, environment: str | None) -> str | None:
        """Return the pooled account a launched lane runs on, or None if its markers do not prove one."""
        record = _read_json(self._lane_marker(lane_id)) or _read_json(self._session_marker(agent_id))
        if record.get("agent_id") != agent_id:
            return None
        try:
            pool = self._resolve_environment(environment)
        except LaunchFailed:
            pool = ()
        return _served_account(record, () if isinstance(pool, _Account) else pool)

    def _saved_lane(self, lane_id: str) -> Launched | None:
        observing = self.config.pool_observation
        saved = _read_json(self._lane_marker(lane_id))
        if saved.get("lane_id") == lane_id:
            agent_id = saved.get("agent_id")
            url = saved.get("url")
            if isinstance(agent_id, str) and isinstance(url, str) and agent_id and url:
                session_marker = self._session_marker(agent_id)
                config_dir = saved.get("config_dir")
                member = _pool_member(saved)
                with self._lock(self._session_lock(agent_id)):
                    if isinstance(config_dir, str) and config_dir and not session_marker.exists():
                        rebuilt = saved if observing else _without_pool_member(saved)
                        _write_json_if_absent(session_marker, {**rebuilt, "state": "running"})
                    session = _read_json(session_marker)
                    if session and _pool_member(session) != member:
                        # Drop the label from both markers, even when not observing, so losing either one
                        # cannot promote the other's.
                        _write_json_atomic(session_marker, _without_pool_member(session))
                        _write_json_atomic(self._lane_marker(lane_id), _without_pool_member(saved))
                        member = None
                return Launched(
                    agent_id=agent_id, url=url, served_by=member if observing else None, adopted=True,
                    served_account=_recorded_account(saved),
                )
        sessions_dir = self._sessions_dir()
        if sessions_dir.is_dir():
            for marker in sorted(sessions_dir.glob("*.json")):
                record = _read_json(marker)
                if record.get("lane_id") != lane_id:
                    continue
                agent_id = record.get("agent_id")
                url = record.get("url")
                if isinstance(agent_id, str) and isinstance(url, str) and agent_id and url:
                    if not observing:
                        record = _without_pool_member(record)
                    adopted = Launched(
                        agent_id=agent_id, url=url, served_by=_pool_member(record), adopted=True,
                        served_account=_recorded_account(record),
                    )
                    _write_json_atomic(self._lane_marker(lane_id), _lane_record(record))
                    return adopted
        return None

    def _persist_markers(
        self,
        lane: Lane,
        launched: Launched,
        *,
        checkout: str,
        machine: str,
        config_dir: str,
        host: str | None,
    ) -> None:
        record: dict[str, object] = {
            "agent_id": launched.agent_id,
            "checkout": checkout,
            "config_dir": config_dir,
            "lane_id": lane.lane_id,
            "machine": machine,
            "state": "running",
            "url": launched.url,
        }
        if host is not None:
            record["host"] = host
        if launched.served_by is not None:
            record["pool_member"] = launched.served_by
        if launched.served_account is not None:
            record["account"] = launched.served_account
        _write_json_atomic(self._session_marker(launched.agent_id), record)
        _write_json_atomic(self._lane_marker(lane.lane_id), _lane_record(record))

    def launch(self, lane: Lane) -> Launched:
        with ExitStack() as held:
            with keeping_uncertain(lane.lane_id not in self._by_lane and self._sent_before(lane.lane_id)):
                _refuse_model_params(lane)
                if lane.lane_id in self._by_lane:
                    return replace(self._by_lane[lane.lane_id], adopted=True)
                held.enter_context(self._lock(self._lane_lock(lane.lane_id)))
            if lane.lane_id in self._by_lane:
                return replace(self._by_lane[lane.lane_id], adopted=True)

            sent_before = self._sent_before(lane.lane_id)
            with keeping_uncertain(sent_before):
                saved = self._saved_lane(lane.lane_id)
                if saved is not None:
                    account = self.served_account(lane.lane_id, saved.agent_id, lane.environment_name)
                    saved = replace(saved, served_account=account)
                    self._by_lane[lane.lane_id] = saved
                    return saved

                helper = self._helper()
                dispatched = self._dispatch_marker(lane.lane_id)
                if sent_before and (helper is None or self._submission_marker(lane.lane_id).exists()):
                    raise _unresolved(
                        RunnerOutage("claude --cloud previous launch submission is unresolved"),
                        UnresolvedCause.SUBMISSION_UNRESOLVED,
                    )
                # Only a lane sent to the helper before can hold a receipt the helper adopts ahead of its size check.
                if not sent_before:
                    check_brief(lane.brief)
                try:
                    remote_url = self._validate_lane(lane)
                    accounts = self._resolve_environment(lane.environment_name)
                except LaunchFailed as exc:
                    _attributed(exc, LaunchFailureClass.CONFIG)
                    raise
                labels = self._observed_labels(lane, accounts)
                if helper is not None:
                    _write_json_if_absent(dispatched, {"lane_id": lane.lane_id})
            attempted: list[AccountTarget[_Account]] = []
            with self._noting_refusal(lane, accounts, attempted):
                if helper is None:
                    started = self._local_launch(lane, remote_url, accounts, labels, attempted)
                else:
                    try:
                        started = self._remote_launch(
                            helper, lane, remote_url, accounts, labels, attempted, sent_before=sent_before
                        )
                    except LaunchError as exc:
                        if not _may_have_submitted(exc):
                            dispatched.unlink(missing_ok=True)
                        raise
            launched = replace(
                started.launched, served_by=started.pool_member, adopted=started.adopted, served_account=started.account
            )
            with keeping_uncertain(True):
                self._persist_markers(
                    lane,
                    launched,
                    checkout=started.checkout,
                    machine=started.machine,
                    config_dir=started.config_dir,
                    host=None if helper is None else helper.target.label,
                )
            self._by_lane[lane.lane_id] = launched
            return launched

    def _observed_labels(
        self, lane: Lane, accounts: _Account | tuple[AccountTarget[_Account], ...]
    ) -> Mapping[str, str]:
        if not self.config.pool_observation or isinstance(accounts, _Account):
            return {}
        key = _ensure_observation_key(self._work_root())
        if key is None:
            return {}
        return _pool_labels(key, lane.repo, lane.environment_name.strip(), [target.account for target in accounts])

    def _refusal_path(self, lane_id: str) -> Path:
        return self._work_root() / "refusals" / _lane_marker_name(lane_id)

    def _refusal_record(
        self, key: bytes, lane: Lane, pool: Sequence[AccountTarget[_Account]], member: AccountTarget[_Account]
    ) -> dict[str, object]:
        helper = self._helper()
        host, work_root = (
            ("local", str(self._work_root())) if helper is None else (helper.target.label, helper.target.work_root)
        )
        scope = _mac(
            key, "refusal-scope", host, work_root, lane.repo, lane.base_ref, lane.environment_name.strip(),
            *sorted(target.account for target in pool),
        )
        target = member.target
        return {
            "v": 1,
            "attempt": _mac(key, "refusal-attempt", lane.lane_id),
            "scope": scope,
            "member": _mac(key, "refusal-member", scope, member.account),
            "binding": _mac(
                key, "refusal-binding", scope, member.account, target.config_dir, target.cli_environment or ""
            ),
        }

    @contextmanager
    def _noting_refusal(
        self,
        lane: Lane,
        accounts: _Account | tuple[AccountTarget[_Account], ...],
        attempted: Sequence[AccountTarget[_Account]],
    ) -> Iterator[None]:
        try:
            yield
        except Exception as exc:
            if self.config.pool_observation and not isinstance(accounts, _Account) and attempted:
                refused = project_setup_failure(exc) is ProjectSetupFailure.WORKSPACE_REFUSED
                try:
                    self._note_refusal(lane, accounts, attempted[0] if refused else None)
                except (OSError, ValueError, LaunchFailed):
                    pass
            raise

    def _note_refusal(
        self, lane: Lane, pool: Sequence[AccountTarget[_Account]], refused: AccountTarget[_Account] | None
    ) -> None:
        path = self._refusal_path(lane.lane_id)
        key = _read_observation_key(self._work_root())
        record = None if refused is None or key is None else self._refusal_record(key, lane, pool, refused)
        if not os.path.lexists(path):
            if record is not None:
                _write_json_if_absent(path, record)
        elif record is None or _read_refusal(path) != record:
            path.unlink()
            _write_json_if_absent(path, {"v": 1, "conflict": True})

    def _has_session_marker(self, lane_id: str) -> bool:
        return self._lane_marker(lane_id).exists() or any(
            _read_json(marker).get("lane_id") == lane_id for marker in self._sessions_dir().glob("*.json")
        )

    def refused_profile(self, lane_id: str, *, repo: str, base_ref: str, environment: str) -> str | None:
        """Return the pooled account whose workspace refusal ended this launch attempt, or None if unproven.

        Host-operator diagnostic: the account id must not reach logs, events or reports.
        """
        if not self.config.pool_observation:
            return None
        lane = Lane(lane_id, "", repo, base_ref, environment, None)
        try:
            key = _read_observation_key(self._work_root())
            pool = self._resolve_environment(environment)
            if key is None or isinstance(pool, _Account) or self._has_session_marker(lane_id):
                return None
            record = _read_refusal(self._refusal_path(lane_id))
            return next(
                (member.account for member in pool if record == self._refusal_record(key, lane, pool, member)), None
            )
        except (OSError, ValueError, LaunchFailed):
            return None

    def _local_launch(
        self,
        lane: Lane,
        remote_url: str,
        accounts: _Account | tuple[AccountTarget[_Account], ...],
        labels: Mapping[str, str],
        attempted_members: list[AccountTarget[_Account]],
    ) -> _Started:
        checkout = self.checkout_path_for(lane.repo, lane.base_ref)
        checkout_lock = checkout.parent / f"{checkout.name}.lock"
        attempted = False

        def attempt(account: _Account) -> _Started:
            nonlocal attempted
            first_account = not attempted
            cli_env = self._cli_env(account.config_dir)
            if first_account:
                self._prepare_checkout(lane, remote_url)
            argv = self.build_launch_argv(lane, cli_environment=account.cli_environment)
            attempted = True
            with self._submitting(lane.lane_id):
                try:
                    proc = self._run_pty(
                        argv,
                        cwd=checkout,
                        env=cli_env,
                        timeout=self.config.launch_timeout_seconds,
                    )
                except _TrustPromptError as exc:
                    raise _workspace_refusal(str(checkout), str(exc), first_account=first_account) from None
                except FileNotFoundError:
                    raise RunnerOutage("claude binary is not installed") from None
                except subprocess.TimeoutExpired as exc:
                    raw_out = exc.output.decode("utf-8", "replace") if isinstance(exc.output, bytes) else (exc.output or "")
                    snippet = _sanitize_error_text(raw_out)
                    msg = f"claude --cloud launch timed out; output: {snippet}" if snippet else "claude --cloud launch timed out"
                    raise _unresolved(RunnerOutage(msg), UnresolvedCause.CLI_TIMEOUT) from None
                except OSError as exc:
                    raise RunnerOutage(f"claude invocation failed: {exc}") from None
                return _started(proc, str(checkout), account.config_dir, first_account=first_account)

        with self._lock(checkout_lock):
            if isinstance(accounts, _Account):
                return attempt(accounts)

            def attempt_member(member: AccountTarget[_Account]) -> tuple[str, _Started]:
                attempted_members.append(member)
                return member.account, attempt(member.target)

            account, started = AccountPool(accounts, self._account_states, lane.repo).launch(attempt_member)
            return replace(started, pool_member=labels.get(account), account=account)

    def _remote_launch(
        self,
        helper: _RemoteHelper,
        lane: Lane,
        remote_url: str,
        accounts: _Account | tuple[AccountTarget[_Account], ...],
        labels: Mapping[str, str],
        attempted_members: list[AccountTarget[_Account]],
        *,
        sent_before: bool,
    ) -> _Started:
        if isinstance(accounts, _Account):
            pool: tuple[AccountTarget[_Account], ...] = ()
            plan = AccountPlan((AccountTarget(lane.lane_id, accounts),), limited=False)
        else:
            pool = accounts
            with keeping_uncertain(sent_before):
                plan = AccountPool(accounts, self._account_states, lane.repo).plan()
            # A lane sent before may hold a receipt only the helper can adopt.
            if plan.paced and not plan.order and not sent_before:
                raise plan.exhausted(None)
            attempted_members.extend(plan.order)
        launch_timeout = self.config.launch_timeout_seconds
        try:
            proc, reply = helper.run(
                LaunchRequest(
                    repo=lane.repo,
                    base_ref=lane.base_ref,
                    remote_url=remote_url,
                    brief=lane.brief,
                    work_root=helper.target.work_root,
                    repo_cache=helper.target.repo_cache,
                    lane_id=lane.lane_id,
                    commits=lane.commits,
                    accounts=tuple(
                        LaunchAccount(
                            target.target.config_dir, target.target.cli_environment, labels.get(target.account),
                            target.account if pool else None,
                        )
                        for target in plan.order
                    ),
                    model=lane.model,
                    claude_binary=self.config.claude_binary,
                    git_binary=self.config.git_binary,
                    timeout=float(launch_timeout),
                    git_timeout=float(DEFAULT_GIT_TIMEOUT_SECONDS),
                ),
                timeout=max(len(plan.order), 1) * launch_timeout
                + (_LAUNCH_GIT_STEPS + 2 * len(lane.commits)) * DEFAULT_GIT_TIMEOUT_SECONDS
                + _SSH_SLACK_SECONDS,
                sent_before=sent_before,
            )
        except _NoEligibleAccount:
            raise plan.exhausted(None) from None
        launch_config_dir = reply.get("config_dir", plan.order[0].target.config_dir if plan.order else None)
        adopted = reply.get("adopted") is True
        with keeping_uncertain(adopted):
            started = _started(
                proc, _reply_text(reply, "checkout"), launch_config_dir if isinstance(launch_config_dir, str) else "",
                first_account=_first_account(reply, len(plan.order)), helper_reply=reply,
            )
        member = reply.get("member")
        return replace(
            started,
            pool_member=member if member in labels.values() else None,
            adopted=adopted,
            account=_served_account(reply, pool),
        )

    def status(self, agent_id: str) -> AgentStatus:
        """Return the locally recorded session state.

        Claude Code 2.1.322 exposes no non-interactive CLI command or flag to
        query the live status of a ``--cloud`` session (#780; ``claude cloud``
        and ``claude sessions`` do not exist, and ``attach``/``logs``/``stop``/
        ``rm``/``respawn`` apply to background sessions only). ``status()``
        therefore reflects the session marker written by ``launch()`` and
        flipped to ``"ended"`` once ``stop()`` gets a confirmed stop reply.
        Silent remote exits that never upload a result are reclaimed by the
        worker's ``qa.timeout_minutes`` deadline, which invokes ``stop()`` and
        records ``timed-out``.
        """
        saved = _read_json(self._session_marker(agent_id))
        if saved.get("state") == "ended":
            return "ended"
        return "running"

    def stop_reply(self, agent_id: str) -> StopReply | None:
        return self._latest_stop_reply(agent_id, _read_json(self._session_marker(agent_id)))

    def _latest_stop_reply(self, agent_id: str, saved: Mapping[str, object]) -> StopReply | None:
        recorded = _recorded_stop_reply(saved)
        remembered = self._stop_replies.get(agent_id)
        if recorded is None or (remembered is not None and remembered.observed_at > recorded.observed_at):
            return remembered
        return recorded

    def stop(self, agent_id: str) -> None:
        marker = self._session_marker(agent_id)
        with self._lock(self._session_lock(agent_id)):
            saved = _read_json(marker)
            if saved.get("state") == "ended":
                return

            saved_config = saved.get("config_dir")
            has_launch_account = isinstance(saved_config, str) and bool(saved_config)
            launched_locally = has_launch_account and "host" not in saved
            helper = None if launched_locally else self._helper()
            same_host = saved.get("host") == (helper.target.label if helper is not None else None)
            under_launch_account = same_host and has_launch_account
            if helper is None:
                proc = self._local_stop(agent_id, saved, saved_config if under_launch_account else None)
            else:
                proc = self._remote_stop(helper, agent_id, saved, saved_config if under_launch_account else None)
            reply_class, err_text = _classify_stop_reply(
                proc.returncode, proc.stdout or "", proc.stderr or "", under_launch_account=under_launch_account
            )
            reply = StopReply(reply_class, self._clock())
            prior = self._latest_stop_reply(agent_id, saved)
            if reply.reply_class == "unknown" and prior is not None and prior.reply_class == "refused":
                reply = prior
            fields = {"stop_reply": reply.reply_class, "stop_observed_at": reply.observed_at}

            if reply.reply_class in CONFIRMED_STOP_REPLY_CLASSES:
                _write_json_atomic(marker, {**saved, **fields, "agent_id": agent_id, "state": "ended"})
                self._stop_replies.pop(agent_id, None)
                return
            self._stop_replies[agent_id] = reply
            if saved:
                try:
                    _write_json_atomic(marker, {**saved, **fields})
                except (OSError, LaunchFailed):
                    pass
            raise _classify_cli_failure("claude stop failed", err_text, proc.returncode)

    def _local_stop(
        self, agent_id: str, saved: Mapping[str, object], config_dir: str | None
    ) -> subprocess.CompletedProcess[str]:
        cli_env = self._cli_env(config_dir)
        checkout_raw = saved.get("checkout")
        cwd: Path | None = None
        if isinstance(checkout_raw, str) and checkout_raw and "host" not in saved:
            candidate = Path(checkout_raw)
            if candidate.is_dir():
                cwd = candidate

        try:
            return self._run(
                self.build_stop_argv(agent_id),
                cwd=cwd,
                env=cli_env,
                timeout=self.config.stop_timeout_seconds,
            )
        except FileNotFoundError:
            raise RunnerOutage("claude binary is not installed") from None
        except subprocess.TimeoutExpired:
            raise RunnerOutage("claude stop command timed out") from None
        except OSError as exc:
            raise RunnerOutage(f"claude stop invocation failed: {exc}") from None

    def _remote_stop(
        self, helper: _RemoteHelper, agent_id: str, saved: Mapping[str, object], config_dir: str | None
    ) -> subprocess.CompletedProcess[str]:
        checkout = saved.get("checkout")
        same_host = saved.get("host") == helper.target.label and isinstance(checkout, str) and checkout
        proc, _reply = helper.run(
            StopRequest(
                agent_id=agent_id,
                stop_message=self.config.stop_message,
                claude_binary=self.config.claude_binary,
                config_dir=self._config_dir() if config_dir is None else config_dir,
                checkout=checkout if same_host else None,
                timeout=float(self.config.stop_timeout_seconds),
            ),
            timeout=self.config.stop_timeout_seconds + _SSH_SLACK_SECONDS,
        )
        return proc

    def _local_version(self) -> subprocess.CompletedProcess[str]:
        try:
            return self._run(
                [self.config.claude_binary, "--version"],
                env=self._cli_env(self._version_config_dir()),
                timeout=DEFAULT_VERSION_TIMEOUT_SECONDS,
            )
        except FileNotFoundError:
            raise RunnerOutage("claude binary is not installed") from None
        except subprocess.TimeoutExpired:
            raise RunnerOutage("claude --version timed out") from None
        except OSError as exc:
            raise RunnerOutage(f"claude --version failed: {exc}") from None

    def _cli_version(self) -> str:
        helper = self._helper()
        if helper is None:
            proc = self._local_version()
        else:
            proc, _reply = helper.run(
                VersionRequest(
                    claude_binary=self.config.claude_binary,
                    config_dir=self._version_config_dir(),
                    timeout=float(DEFAULT_VERSION_TIMEOUT_SECONDS),
                ),
                timeout=DEFAULT_VERSION_TIMEOUT_SECONDS + _SSH_SLACK_SECONDS,
            )
        if proc.returncode != 0:
            combined = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
            raise RunnerOutage(
                f"claude --version failed: {_sanitize_error_text(combined) or f'exit {proc.returncode}'}"
            )
        out = _strip_ansi(proc.stdout or "").strip()
        match = _VERSION_TOKEN.search(out)
        version = match.group(1) if match else (out.splitlines()[0].strip() if out else "unknown")
        self._version = version
        return version

    def describe(self, agent_id: str) -> AgentInfo:
        saved = _read_json(self._session_marker(agent_id))
        raw_machine = saved.get("machine")
        machine = raw_machine.strip() if isinstance(raw_machine, str) and raw_machine.strip() else "unknown"
        version = self._version
        if version is None:
            try:
                version = self._cli_version()
            except (LaunchFailed, RunnerOutage, UsageLimit):
                version = "unknown"
        agent_version = version if version.startswith("claude-") else f"claude-{version}"
        return AgentInfo(machine=machine, version=agent_version)

    def ping(self) -> str:
        return self._cli_version()


def _for_host(machines: MachinesConfig, account_states: AccountStateReader | None = None) -> ClaudeCloudRunner:
    return ClaudeCloudRunner(remote=lambda: remote_target_from_machines(machines), account_states=account_states)


register(RUNNER_NAME, ClaudeCloudRunner, accepts_account_states=True, for_host=_for_host)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="claude_cloud")
    command = parser.add_subparsers(dest="command", required=True).add_parser(
        "refused-profile", help="print the pooled account that hit a workspace refusal, or unknown"
    )
    for option in ("--lane", "--repo", "--base", "--environment"):
        command.add_argument(option, required=True)
    command.add_argument("--machines", type=Path, default=config_home.machines_yml())
    args = parser.parse_args(argv)
    account = None
    try:
        machines, findings = load_machines_yml(args.machines)
        if machines is not None and not any(finding.severity == "error" for finding in findings):
            account = _for_host(machines).refused_profile(
                args.lane, repo=args.repo, base_ref=args.base, environment=args.environment
            )
    except (OSError, ValueError, LaunchFailed):
        pass
    print(account or "unknown")
    return 0 if account else 1


if __name__ == "__main__":
    raise SystemExit(main())
