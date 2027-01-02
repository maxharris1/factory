"""Stdlib-only remote exec helper for Claude Code cloud QA runs (#2029).

Usable both as an imported module and as `python3 -I -c <source>` over SSH,
reading one JSON request on stdin and writing one JSON response on stdout for
`version`, `launch`, and `stop`. Never writes briefs or upload links to disk,
and never touches `CLAUDE_CONFIG_DIR` on the filesystem.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import pty
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import unquote, urlsplit

DEFAULT_CLAUDE_BINARY = "claude"
DEFAULT_GIT_BINARY = "git"
DEFAULT_VERSION_TIMEOUT = 15.0
DEFAULT_LAUNCH_TIMEOUT = 180.0
DEFAULT_GIT_TIMEOUT = 180.0
DEFAULT_STOP_TIMEOUT = 30.0
DEFAULT_STOP_MESSAGE = "stop"
# Linux caps one execve argument at 131072 bytes, its trailing NUL included; the brief rides in one.
LAUNCH_ARGUMENT_CAP = 131072

_PTY_ROWS = 40
_PTY_COLS = 500
_MAX_OUTPUT_BYTES = 256 * 1024
_KILL_GRACE_SECONDS = 1.0
_DRAIN_IDLE_SECONDS = 0.05
_POST_KILL_WAIT_SECONDS = 0.5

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
_SAFE_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
POOL_MEMBER = re.compile(r"^[0-9a-f]{10}\.[0-9a-f]{10}$")
_URL_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$", re.DOTALL)
_REMOTE_SCHEMES = frozenset({"https", "http", "ssh", "git", "git+ssh", "ssh+git"})
_SSH_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git"})

_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|.)", re.DOTALL)
_VIEW_URL = re.compile(r"^[ \t]*View:[ \t]*(https://\S+)", re.MULTILINE)
_RESUME_ID = re.compile(
    r"^[ \t]*Resume with:[ \t]*claude[ \t]+--teleport[ \t]+([A-Za-z0-9][A-Za-z0-9._-]{0,127})", re.MULTILINE
)
_SESSION_FROM_URL = re.compile(r"/code/(session_[A-Za-z0-9._-]+)")
_MACHINE_LINE = re.compile(r"(?:^|\n)Machine:\s*([A-Za-z0-9][A-Za-z0-9._-]{0,63})\b")
_VERSION_TOKEN = re.compile(r"\b(\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9._-]+)?)\b")
_URL_IN_TEXT = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://\S+|\b[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^\s'\"]+",
    re.IGNORECASE,
)
_LOCATION_IN_TEXT = re.compile(r"'[^'\n]*/[^'\n]*'|[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"]+")
# PEM/OpenSSH/PGP armor. A block without its END runs to the end of the text.
_KEY_BLOCK = re.compile(
    r"-----\s*BEGIN [A-Z0-9 ]{1,60}-----[\s\S]*?(?:-----\s*END [A-Z0-9 ]{1,60}-----|\Z)"
)
_SECRET_IN_TEXT = re.compile(
    r"(?:"
    r"(?:(?:Proxy-)?Authorization|Cookie|Set-Cookie)[\"']?\s*[:=]\s*[^\r\n]+"
    r"|(?:password|passwd|pwd|passphrase|secret|api[_-]?key|token)[\"']?\s*[:=]\s*"
    r"(?:\"(?:[^\"\\\n]|\\.)*\"?|'(?:[^'\\\n]|\\.)*'?|[^\s,;}\]]+)"
    r"|sk-ant-[A-Za-z0-9_-]+"
    r"|Bearer\s+\S+"
    r"|gh[pousr]_[A-Za-z0-9_]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|(?:X-Amz-[A-Za-z0-9-]+|sig|token|up|down)=[^&\s]+"
    r")",
    re.IGNORECASE,
)
_USAGE_LIMIT_PATTERNS = (
    re.compile(r"\b(?:usage limit|limit reached|hit your limit|rate limit|rate_limit_error)\b", re.IGNORECASE),
    re.compile(r"\b(?:too many requests|quota exceeded|spending limit|out of extra usage)\b", re.IGNORECASE),
    re.compile(r"\b(?:credit balance is too low|exceeded (?:your |the )?(?:usage|rate|monthly|weekly|daily) limit)\b", re.IGNORECASE),
    re.compile(r"(?:^|\b)(?:http|status|error:?)\s*429\b|\b429\s+too many requests\b", re.IGNORECASE),
)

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
_FORBIDDEN_CLAUDE_ENV = frozenset(
    {
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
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

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}

_CHECKOUT_GIT_STATE_ENTRIES = (
    "rebase-merge",
    "rebase-apply",
    "sequencer",
    "MERGE_HEAD",
    "MERGE_MODE",
    "MERGE_MSG",
    "AUTO_MERGE",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "REBASE_HEAD",
    "BISECT_START",
    "BISECT_LOG",
    "BISECT_NAMES",
    "BISECT_TERMS",
    "BISECT_RUN",
    "BISECT_EXPECTED_REV",
    "BISECT_ANCESTORS_OK",
    "BISECT_FIRST_PARENT",
    "modules",
)


class _ExecError(Exception):
    def __init__(self, kind: str, error: str, **extra: object) -> None:
        super().__init__(error)
        self.kind = kind
        self.error = error
        self.extra = extra

    def to_response(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "ok": False,
            "kind": self.kind,
            "error": _sanitize_error_text(self.error, max_len=512),
        }
        for key, value in self.extra.items():
            if value is not None:
                payload[key] = value
        return payload


class _TrustPromptDetected(Exception):
    def __init__(self, output: str) -> None:
        super().__init__("trust prompt detected")
        self.output = output


@dataclass(frozen=True)
class VersionRequest:
    claude_binary: str = DEFAULT_CLAUDE_BINARY
    config_dir: str | None = None
    timeout: float = DEFAULT_VERSION_TIMEOUT


@dataclass(frozen=True)
class LaunchAccount:
    config_dir: str | None = None
    cli_environment: str | None = None
    member: str | None = None
    account: str | None = None


@dataclass(frozen=True)
class LaunchRequest:
    repo: str
    base_ref: str
    remote_url: str
    brief: str
    work_root: str
    repo_cache: str
    lane_id: str
    accounts: tuple[LaunchAccount, ...] = (LaunchAccount(),)
    commits: tuple[str, ...] = ()
    model: str | None = None
    claude_binary: str = DEFAULT_CLAUDE_BINARY
    git_binary: str = DEFAULT_GIT_BINARY
    timeout: float = DEFAULT_LAUNCH_TIMEOUT
    git_timeout: float = DEFAULT_GIT_TIMEOUT


@dataclass(frozen=True)
class StopRequest:
    agent_id: str
    stop_message: str = DEFAULT_STOP_MESSAGE
    claude_binary: str = DEFAULT_CLAUDE_BINARY
    config_dir: str | None = None
    checkout: str | None = None
    timeout: float = DEFAULT_STOP_TIMEOUT


def _strip_ansi(text: str) -> str:
    return _ESCAPE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def launch_payload_error(output: str) -> str | None:
    plain = _strip_ansi(output).strip()
    if not plain.startswith("{"):
        return None
    try:
        payload = json.loads(plain)
    except ValueError:
        return None
    if isinstance(payload, dict) and payload.get("ok") is False:
        return str(payload.get("error") or payload.get("message") or output)
    return None


def launch_fields(output: str) -> tuple[str | None, str | None, str]:
    plain = _strip_ansi(output).strip()
    machine = "unknown"
    if plain.startswith("{"):
        try:
            data = json.loads(plain)
        except ValueError:
            data = None
        if isinstance(data, dict):
            sid = data.get("session_id")
            url = data.get("url")
            raw_machine = data.get("machine")
            if isinstance(raw_machine, str) and raw_machine.strip():
                machine = raw_machine.strip()
            if isinstance(sid, str) and isinstance(url, str):
                return sid, url, machine

    view_match = _VIEW_URL.search(plain)
    resume_match = _RESUME_ID.search(plain)
    view_url = view_match.group(1).rstrip(".,;)") if view_match else None
    agent_id = resume_match.group(1) if resume_match else None
    if agent_id is None and view_url is not None:
        from_url = _SESSION_FROM_URL.search(view_url)
        if from_url:
            agent_id = from_url.group(1)
    machine_match = _MACHINE_LINE.search(plain)
    if machine_match:
        machine = machine_match.group(1)
    return agent_id, view_url, machine


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    return re.compile(r"\s*".join(re.escape(word) for word in phrase.split()), re.IGNORECASE)


_TRUST_PROMPT_MARKERS = (
    (_phrase_pattern("quick safety check"), _phrase_pattern("trust this folder")),
    (_phrase_pattern("quick safety check"), _phrase_pattern("project you created")),
    (_phrase_pattern("yes, i trust this folder"), _phrase_pattern("no, exit")),
)
_CLOUD_SESSION_CREATED = re.compile(r"created\s*cloud\s*session\s*:", re.IGNORECASE)
_CLOUD_SESSION_PHRASE = "createdcloudsession:"


def _ends_in_session_banner(text: str) -> bool:
    """True when a cut-off read ends partway through ``Created cloud session:``."""
    tail = re.sub(r"\s+", "", _strip_ansi(text))[-len(_CLOUD_SESSION_PHRASE):].lower()
    return any(_CLOUD_SESSION_PHRASE.startswith(tail[start:]) for start in range(len(tail)))


def _looks_like_trust_prompt(text: str) -> bool:
    plain = _strip_ansi(text)
    if plain.lstrip().startswith("{"):
        return False
    before_launch = _CLOUD_SESSION_CREATED.split(plain, maxsplit=1)[0]
    return any(all(marker.search(before_launch) for marker in group) for group in _TRUST_PROMPT_MARKERS)


def _sanitize_error_text(text: str, *, max_len: int = 240) -> str:
    cleaned = _strip_ansi(text.encode("utf-8", errors="replace").decode("utf-8"))
    cleaned = _KEY_BLOCK.sub("<redacted>", cleaned)
    cleaned = _URL_IN_TEXT.sub("<url>", cleaned)
    cleaned = _SECRET_IN_TEXT.sub("<redacted>", cleaned)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    summary = re.sub(r"\s+", " ", " ".join(lines)).strip()
    return summary[:max_len]


def _message_text(text: str) -> str:
    return _LOCATION_IN_TEXT.sub("<location>", _strip_ansi(text))


def is_usage_limit(text: str) -> bool:
    plain = _message_text(text)
    return any(pattern.search(plain) for pattern in _USAGE_LIMIT_PATTERNS)


def _hit_usage_limit(returncode: int, output: str) -> bool:
    if _looks_like_trust_prompt(output):
        return False
    if returncode != 0:
        return is_usage_limit(output)
    err_text = launch_payload_error(output)
    return err_text is not None and is_usage_limit(err_text)


def _is_outage(text: str) -> bool:
    plain = _message_text(text)
    return any(pattern.search(plain) for pattern in _OUTAGE_PATTERNS)


def _is_access_denied(text: str) -> bool:
    plain = _message_text(text)
    if _ACCESS_DENIED_PATTERN.search(plain):
        return True
    for code in _HTTP_STATUS.findall(plain):
        status = int(code)
        if 400 <= status < 500 and status not in _RETRYABLE_CLIENT_STATUSES:
            return True
    return False


def _is_git_transport_failure(text: str) -> bool:
    return _GIT_TRANSPORT_PATTERN.search(_message_text(text)) is not None


def _is_missing_remote_ref(text: str, ref: str) -> bool:
    plain = _message_text(text)
    if _is_access_denied(plain) or _is_outage(plain) or _is_git_transport_failure(plain):
        return False
    raw = _strip_ansi(text)
    return (
        re.search(
            rf"(?:^|\n)\s*(?:fatal|error):\s+(?:couldn't find remote ref|no such remote ref)\s+{re.escape(ref)}(?:\s|$)",
            raw,
            re.IGNORECASE,
        )
        is not None
    )


def _bounded_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value[:_MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
    return value[:_MAX_OUTPUT_BYTES]


def _validate_single_line_str(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise _ExecError("invalid_request", f"{field_name} must be a string")
    raw = value.strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise _ExecError("invalid_request", f"{field_name} is invalid")
    return raw


def _validate_optional_single_line_str(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _validate_single_line_str(value, field_name)


def _str_or_default(raw: Mapping[str, object], field_name: str, default: str) -> str:
    value = raw.get(field_name)
    return default if value is None else _validate_single_line_str(value, field_name)


def _validate_timeout(value: object, field_name: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _ExecError("invalid_request", f"{field_name} must be a positive number")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise _ExecError("invalid_request", f"{field_name} must be a positive number")
    return result


def build_claude_env(
    environ: Mapping[str, str],
    config_dir: str | None = None,
    *,
    claude_binary: str,
    home: Path,
) -> dict[str, str]:
    env = {
        name: value
        for name, value in environ.items()
        if (name in _CLI_ENV_ALLOWLIST or name.startswith("LC_"))
        and name not in _FORBIDDEN_CLAUDE_ENV
    }
    if config_dir is not None:
        env["CLAUDE_CONFIG_DIR"] = _validate_single_line_str(config_dir, "config_dir")
    path = env.get("PATH", os.defpath)
    local_bin = str(home / ".local" / "bin")
    if (
        os.sep not in claude_binary
        and shutil.which(claude_binary, path=path) is None
        and shutil.which(claude_binary, path=local_bin) is not None
    ):
        env["PATH"] = path + os.pathsep + local_bin
    return env


def _expand_host_path(path: str | Path, *, home: Path) -> Path:
    text = str(path)
    if text == "~":
        return home
    if text.startswith("~/"):
        return home / text[2:]
    if text.startswith("~"):
        return Path(os.path.expanduser(text))
    return Path(text)


def assert_safe_host_path(path: str | Path, *, home: Path) -> Path:
    try:
        resolved = _expand_host_path(path, home=home).resolve()
        home_resolved = home.resolve()
        protected = (
            *((home_resolved / sub).resolve() for sub in _FORBIDDEN_HOST_SUBPATHS),
            *(prefix.resolve() for prefix in _FORBIDDEN_ABSOLUTE_PREFIXES),
        )
    except (OSError, RuntimeError) as exc:
        raise _ExecError("os_error", f"cannot resolve host path: {exc}") from None
    for item in protected:
        if resolved == item or item in resolved.parents or resolved in item.parents:
            raise _ExecError(
                "protected_path",
                f"refusing host path that overlaps a protected directory: {item}",
            )
    return resolved


def _check_remote_url_credentials(url: str) -> None:
    if url.startswith("-"):
        raise _ExecError("invalid_request", "remote_url must not start with '-'")
    if "://" in url:
        scheme = url.split("://", 1)[0].lower()
        authority = urlsplit(url).netloc
        user_allowed = scheme in _SSH_SCHEMES
    else:
        authority = url.split("/", 1)[0]
        user_allowed = True
    userinfo, at, _host = authority.rpartition("@")
    if at and (":" in userinfo or not user_allowed):
        raise _ExecError(
            "invalid_request",
            "the git URL carries credentials before '@'; "
            "remove them and let a git credential helper authenticate",
        )


def _assert_safe_source(url: str, *, home: Path) -> str:
    _check_remote_url_credentials(url)
    match = _URL_SCHEME.match(url)
    if match and match.group(1).lower() in _REMOTE_SCHEMES:
        return url
    if match and match.group(1).lower() == "file":
        decoded = unquote(match.group(2))
        if "/" not in decoded:
            raise _ExecError("invalid_request", "unsupported repository source")
        assert_safe_host_path(Path(decoded[decoded.index("/"):]), home=home)
        return url
    first = url.split("/", 1)[0]
    if match or "::" in first or first.lower().startswith("file:"):
        raise _ExecError("invalid_request", "unsupported repository source")
    assert_safe_host_path(url, home=home)
    return url


def _branch_slug(base_ref: str) -> str:
    if _SIMPLE_SLUG.fullmatch(base_ref) and base_ref not in (".", ".."):
        return base_ref
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "__", base_ref).strip("._-") or "ref"
    digest = hashlib.sha256(base_ref.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned[:48]}-{digest}"


def checkout_lock_path(checkout: Path) -> Path:
    return checkout.parent / f"{checkout.name}.lock"


def checkout_staging_path(checkout: Path) -> Path:
    return checkout.parent / f".{checkout.name}.init"


def checkout_entry_locks(entry: Path) -> tuple[Path, ...]:
    staged = re.fullmatch(r"\.(.+)\.init", entry.name)
    if staged and staged[1] not in (".", ".."):
        return checkout_lock_path(entry), checkout_lock_path(entry.with_name(staged[1]))
    return (checkout_lock_path(entry),)


def cache_lock_path(repo_cache: Path) -> Path:
    return repo_cache.with_suffix(".lock")


def _lane_stem(lane_id: str) -> str:
    return hashlib.sha256(lane_id.encode("utf-8")).hexdigest()[:24]


def _thread_lock_for(lock_path: Path) -> threading.Lock:
    key = lock_path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        thread_lock = _thread_lock_for(lock_path)
    except (OSError, RuntimeError) as exc:
        raise _ExecError("os_error", f"cannot acquire lock {lock_path.name}: {exc}") from None
    with thread_lock:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(str(lock_path), flags, 0o600)
        except OSError as exc:
            raise _ExecError("os_error", f"cannot acquire lock {lock_path.name}: {exc}") from None
        try:
            handle = os.fdopen(fd, "a+", encoding="utf-8")
        except OSError as exc:
            os.close(fd)
            raise _ExecError("os_error", f"cannot acquire lock {lock_path.name}: {exc}") from None
        with handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except OSError as exc:
                raise _ExecError("os_error", f"cannot acquire lock {lock_path.name}: {exc}") from None
            try:
                yield
            finally:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_group(
    proc: subprocess.Popen[bytes],
    *,
    grace_seconds: float = _KILL_GRACE_SECONDS,
) -> None:
    pgid = proc.pid
    if proc.poll() is not None and not _pgid_alive(pgid):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError:
        if proc.poll() is None:
            proc.terminate()

    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        # Poll proc first so a reaped leader no longer keeps os.killpg(pgid, 0) alive.
        if proc.poll() is not None and not _pgid_alive(pgid):
            break
        time.sleep(0.02)

    if proc.poll() is None or _pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            if proc.poll() is None:
                proc.kill()
        kill_deadline = time.monotonic() + _POST_KILL_WAIT_SECONDS
        while time.monotonic() < kill_deadline:
            if proc.poll() is not None and not _pgid_alive(pgid):
                break
            time.sleep(0.01)

    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _drain_queued_output(master_fd: int, buf: bytearray, deadline: float) -> None:
    """Read output already queued behind a trust prompt, such as a session banner."""
    while len(buf) < _MAX_OUTPUT_BYTES and time.monotonic() < deadline:
        ready, _, _ = select.select([master_fd], [], [], _DRAIN_IDLE_SECONDS)
        if not ready:
            return
        try:
            chunk = os.read(master_fd, 4096)
        except OSError:
            return
        if not chunk:
            return
        buf.extend(chunk[: _MAX_OUTPUT_BYTES - len(buf)])


def _run_pty(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float,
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
            cwd=str(cwd),
            env=dict(env),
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
            exited = proc.poll() is not None
            poll_wait = min(0.1, remaining) if not exited else min(0.05, remaining)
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
                if _looks_like_trust_prompt(buf.decode("utf-8", errors="replace")):
                    trust_detected = True
                    break
            elif exited:
                break

        if trust_detected:
            _drain_queued_output(master_fd, buf, deadline)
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
        raise _TrustPromptDetected(output)
    if timed_out:
        raise subprocess.TimeoutExpired(list(argv), timeout, output=output)
    return subprocess.CompletedProcess(list(argv), proc.returncode, output, "")


def _git_subcommand(args: Sequence[str | bytes]) -> str:
    if not args:
        return ""
    raw_sub = args[0]
    return raw_sub.decode("utf-8", errors="replace") if isinstance(raw_sub, bytes) else raw_sub


def _run_git_bytes(
    git_binary: str,
    args: Sequence[str | bytes],
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    timeout: float,
) -> subprocess.CompletedProcess[bytes]:
    subcommand = _git_subcommand(args)
    try:
        return subprocess.run(
            [git_binary, *args],
            cwd=None if cwd is None else str(cwd),
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise _ExecError("git_not_found", "git binary is not installed", subcommand=subcommand) from None
    except subprocess.TimeoutExpired as exc:
        raise _ExecError(
            "git_timeout",
            f"git {subcommand} timed out",
            subcommand=subcommand,
            stdout=_bounded_text(exc.stdout),
            stderr=_bounded_text(exc.stderr),
        ) from None
    except OSError as exc:
        raise _ExecError("git_os_error", f"git {subcommand} invocation failed: {exc}", subcommand=subcommand) from None


def _raise_git_error(subcommand: str, proc: subprocess.CompletedProcess[bytes]) -> None:
    stdout = _bounded_text(proc.stdout)
    stderr = _bounded_text(proc.stderr)
    combined = "\n".join(part for part in (stderr, stdout) if part)
    detail = _sanitize_error_text(combined) or f"exit {proc.returncode}"
    raise _ExecError(
        "git_error",
        f"git {subcommand} failed: {detail}",
        subcommand=subcommand,
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _lstat_if_exists(path: Path | str | bytes) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _stat_if_exists(path: Path) -> os.stat_result | None:
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _make_tree_writable(path: Path | bytes) -> None:
    st = _lstat_if_exists(path)
    if st is None or stat.S_ISLNK(st.st_mode):
        return
    if stat.S_ISDIR(st.st_mode):
        os.chmod(path, stat.S_IMODE(st.st_mode) | 0o700)
    for root, dirnames, _filenames in os.walk(path, topdown=True, followlinks=False):
        for name in dirnames:
            entry = os.path.join(root, name)
            entry_st = _lstat_if_exists(entry)
            if entry_st is not None and stat.S_ISDIR(entry_st.st_mode):
                os.chmod(entry, stat.S_IMODE(entry_st.st_mode) | 0o700)


def _remove_path(path: Path | bytes) -> None:
    st = _lstat_if_exists(path)
    if st is None:
        return
    if stat.S_ISDIR(st.st_mode):
        try:
            shutil.rmtree(path)
        except PermissionError:
            _make_tree_writable(path)
            shutil.rmtree(path)
    else:
        os.unlink(path)


def _clear_checkout_git_state(checkout: Path) -> None:
    git_dir = checkout / ".git"
    for name in _CHECKOUT_GIT_STATE_ENTRIES:
        _remove_path(git_dir / name)


def _split_safe_rel_bytes(rel: bytes) -> list[bytes] | None:
    if not rel or rel.startswith(b"/") or b"\x00" in rel:
        return None
    parts = rel.split(b"/")
    if any(part in (b"", b".", b"..") for part in parts):
        return None
    return parts


def _list_gitlink_paths(
    checkout: Path,
    git: Callable[..., subprocess.CompletedProcess[bytes]],
) -> list[bytes]:
    ls_proc = git("ls-files", "--stage", "-z", cwd=checkout)
    if ls_proc.returncode != 0:
        _raise_git_error("ls-files", ls_proc)
    paths: dict[bytes, None] = {}
    for entry in ls_proc.stdout.split(b"\x00"):
        if not entry.startswith(b"160000 ") or b"\t" not in entry:
            continue
        _, rel = entry.split(b"\t", 1)
        paths[rel] = None
    return list(paths)


def _clear_gitlink_path(checkout_bytes: bytes, rel: bytes) -> None:
    parts = _split_safe_rel_bytes(rel)
    if parts is None:
        return
    current = checkout_bytes
    for part in parts[:-1]:
        current = os.path.join(current, part)
        st = _lstat_if_exists(current)
        if st is None:
            return
        if stat.S_ISLNK(st.st_mode):
            os.unlink(current)
            return
        if not stat.S_ISDIR(st.st_mode):
            return
        if (st.st_mode & 0o700) != 0o700:
            os.chmod(current, stat.S_IMODE(st.st_mode) | 0o700)
    target = os.path.join(current, parts[-1])
    target_st = _lstat_if_exists(target)
    if target_st is None:
        return
    if not stat.S_ISDIR(target_st.st_mode):
        os.unlink(target)
        return
    if (target_st.st_mode & 0o700) != 0o700:
        os.chmod(target, stat.S_IMODE(target_st.st_mode) | 0o700)
    for child in os.listdir(target):
        _remove_path(os.path.join(target, child))


def _clean_submodules_and_gitlinks(
    checkout: Path,
    git: Callable[..., subprocess.CompletedProcess[bytes]],
) -> None:
    _remove_path(checkout / ".git" / "modules")
    cfg_proc = git(
        "config",
        "--local",
        "--name-only",
        "--null",
        "--get-regexp",
        r"^submodule\.",
        cwd=checkout,
    )
    if cfg_proc.returncode not in (0, 1):
        _raise_git_error("config", cfg_proc)
    if cfg_proc.returncode == 0 and cfg_proc.stdout:
        sections = dict.fromkeys(
            entry.rsplit(b".", 1)[0]
            for entry in cfg_proc.stdout.split(b"\x00")
            if b"." in entry
        )
        for section in sections:
            rm_proc = git("config", "--local", "--remove-section", section, cwd=checkout)
            if rm_proc.returncode != 0:
                _raise_git_error("config", rm_proc)
    checkout_bytes = os.fsencode(checkout)
    for rel in _list_gitlink_paths(checkout, git):
        _clear_gitlink_path(checkout_bytes, rel)


def _unset_local_git_config(
    checkout: Path,
    git: Callable[..., subprocess.CompletedProcess[bytes]],
    key: str,
) -> None:
    proc = git("config", "--local", "--unset-all", key, cwd=checkout)
    if proc.returncode not in (0, 5):
        _raise_git_error("config", proc)


def _verify_clean_checkout(
    checkout: Path,
    git: Callable[..., subprocess.CompletedProcess[bytes]],
    *,
    expected_sha: str,
) -> None:
    head_proc = git("rev-parse", "--verify", "HEAD^{commit}", cwd=checkout)
    if head_proc.returncode != 0:
        _raise_git_error("rev-parse", head_proc)
    actual_sha = head_proc.stdout.strip()
    if actual_sha != expected_sha.encode("ascii"):
        raise _ExecError(
            "git_error",
            f"checkout HEAD mismatch: expected {expected_sha}, got {_bounded_text(actual_sha)}",
            subcommand="rev-parse",
        )

    status_proc = git(
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignored=matching",
        "--ignore-submodules=none",
        cwd=checkout,
    )
    if status_proc.returncode != 0:
        _raise_git_error("status", status_proc)
    if status_proc.stdout != b"":
        detail = _sanitize_error_text(_bounded_text(status_proc.stdout.replace(b"\x00", b"\n")))
        raise _ExecError(
            "git_error",
            f"checkout is not clean after reset: {detail}",
            subcommand="status",
        )

    checkout_bytes = os.fsencode(checkout)
    for rel in _list_gitlink_paths(checkout, git):
        parts = _split_safe_rel_bytes(rel)
        if parts is None:
            raise _ExecError(
                "git_error",
                f"unsafe gitlink path in checkout: {_bounded_text(rel)}",
                subcommand="ls-files",
            )
        current = checkout_bytes
        for part in parts[:-1]:
            current = os.path.join(current, part)
            st = _lstat_if_exists(current)
            if st is None:
                break
            if stat.S_ISLNK(st.st_mode):
                raise _ExecError(
                    "git_error",
                    f"gitlink ancestor is a symlink: {_bounded_text(rel)}",
                    subcommand="ls-files",
                )
            if not stat.S_ISDIR(st.st_mode):
                raise _ExecError(
                    "git_error",
                    f"gitlink ancestor is not a directory: {_bounded_text(rel)}",
                    subcommand="ls-files",
                )
        else:
            target = os.path.join(current, parts[-1])
            target_st = _lstat_if_exists(target)
            if target_st is not None and (not stat.S_ISDIR(target_st.st_mode) or os.listdir(target)):
                raise _ExecError(
                    "git_error",
                    f"gitlink path is not an empty directory: {_bounded_text(rel)}",
                    subcommand="ls-files",
                )

    git_dir = checkout / ".git"
    for name in _CHECKOUT_GIT_STATE_ENTRIES:
        if _lstat_if_exists(git_dir / name) is not None:
            raise _ExecError(
                "git_error",
                f"in-progress git state remains in checkout: {name}",
                subcommand="status",
            )


def repository_binding_tag(repo: str) -> str:
    return f"refs/tags/factory-qa/repo-{hashlib.sha256(repo.lower().encode()).hexdigest()[:16]}"


def _prepare_checkout(
    req: LaunchRequest,
    *,
    checkout: Path,
    repo_cache: Path,
    cache_lock: Path,
    env: Mapping[str, str],
    home: Path,
) -> Path:
    lane_refs = f"refs/factory-qa/{_lane_stem(req.lane_id)}"
    temp_ref = f"{lane_refs}/base"
    commit_refs = [f"{lane_refs}/c{index}" for index in range(len(req.commits))]

    def git(*args: str | bytes, cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
        return _run_git_bytes(req.git_binary, args, cwd=cwd, env=env, timeout=req.git_timeout)

    def git_ok(*args: str | bytes, cwd: Path | None = None) -> str:
        proc = git(*args, cwd=cwd)
        if proc.returncode != 0:
            _raise_git_error(_git_subcommand(args), proc)
        return proc.stdout.decode("utf-8", errors="replace").strip()

    def drop_export_tags(repo: Path) -> None:
        for tag in git_ok("for-each-ref", "--format=%(refname)", "refs/tags/factory-qa", cwd=repo).split():
            git_ok("update-ref", "-d", tag, cwd=repo)

    with _file_lock(cache_lock):
        cache_st = _lstat_if_exists(repo_cache)
        head_st = (
            _lstat_if_exists(repo_cache / "HEAD")
            if cache_st is not None and stat.S_ISDIR(cache_st.st_mode)
            else None
        )
        if (
            cache_st is None
            or not stat.S_ISDIR(cache_st.st_mode)
            or head_st is None
            or not stat.S_ISREG(head_st.st_mode)
        ):
            _remove_path(repo_cache)
            repo_cache.parent.mkdir(parents=True, exist_ok=True)
            git_ok("clone", "--bare", "--", req.remote_url, str(repo_cache))
        else:
            git_ok("remote", "set-url", "origin", "--", req.remote_url, cwd=repo_cache)
            drop_export_tags(repo_cache)

        if _SHA.fullmatch(req.base_ref):
            branch_ref = f"refs/heads/{req.base_ref}"
            branch_proc = git("fetch", "origin", f"+{branch_ref}:{temp_ref}", cwd=repo_cache)
            if branch_proc.returncode == 0:
                is_branch = True
            else:
                combined = "\n".join(
                    part for part in (_bounded_text(branch_proc.stderr), _bounded_text(branch_proc.stdout)) if part
                )
                if not _is_missing_remote_ref(combined, branch_ref):
                    _raise_git_error("fetch", branch_proc)
                git_ok("fetch", "origin", f"+{req.base_ref}:{temp_ref}", cwd=repo_cache)
                is_branch = False
        else:
            git_ok("fetch", "origin", f"+refs/heads/{req.base_ref}:{temp_ref}", cwd=repo_cache)
            is_branch = True

        try:
            for ref, sha in zip(commit_refs, req.commits):
                git_ok("fetch", "origin", f"+{sha}:{ref}", cwd=repo_cache)
            base_sha = git_ok("rev-parse", "--verify", f"{temp_ref}^{{commit}}", cwd=repo_cache)
            checkout_st = _lstat_if_exists(checkout)
            git_dir_st = (
                _lstat_if_exists(checkout / ".git")
                if checkout_st is not None and stat.S_ISDIR(checkout_st.st_mode)
                else None
            )
            if (
                checkout_st is None
                or not stat.S_ISDIR(checkout_st.st_mode)
                or git_dir_st is None
                or not stat.S_ISDIR(git_dir_st.st_mode)
            ):
                _remove_path(checkout)
                checkout.parent.mkdir(parents=True, exist_ok=True)
                staging = checkout_staging_path(checkout)
                assert_safe_host_path(staging, home=home)
                _remove_path(staging)
                git_ok("init", "--quiet", str(staging))
                staging.rename(checkout)
            git_ok("config", "remote.origin.url", req.remote_url, cwd=checkout)
            git_ok("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=checkout)
            drop_export_tags(checkout)
            git_ok(
                "fetch",
                "--force",
                "--no-recurse-submodules",
                str(repo_cache),
                f"+{temp_ref}:refs/remotes/origin/{req.base_ref}",
                cwd=checkout,
            )
            drop_export_tags(checkout)
            for ref, sha in zip(commit_refs, req.commits):
                git_ok(
                    "fetch", "--no-tags", "--no-recurse-submodules", str(repo_cache),
                    f"+{ref}:refs/tags/factory-qa/{sha}", cwd=checkout,
                )
            git_ok("update-ref", repository_binding_tag(req.repo), base_sha, cwd=checkout)
        finally:
            for ref in (temp_ref, *commit_refs):
                try:
                    git("update-ref", "-d", ref, cwd=repo_cache)
                except _ExecError:
                    pass

    _clear_checkout_git_state(checkout)
    _unset_local_git_config(checkout, git, "core.worktree")
    sparse_file = checkout / ".git" / "info" / "sparse-checkout"
    if (
        _lstat_if_exists(sparse_file) is not None
        or git("config", "--local", "--get", "core.sparseCheckout", cwd=checkout).returncode == 0
    ):
        git("sparse-checkout", "disable", cwd=checkout)
        _remove_path(sparse_file)
    for key in ("core.sparseCheckout", "core.sparseCheckoutCone"):
        _unset_local_git_config(checkout, git, key)
    _remove_path(checkout / ".git" / "index")
    if git("rev-parse", "--verify", "HEAD", cwd=checkout).returncode == 0:
        git_ok("reset", "--hard", "--quiet", "--no-recurse-submodules", "HEAD", cwd=checkout)
    _clean_submodules_and_gitlinks(checkout, git)
    git_ok("clean", "-ffdx", "-q", cwd=checkout)
    if is_branch:
        git_ok("checkout", "--quiet", "--no-recurse-submodules", "-B", req.base_ref, base_sha, cwd=checkout)
        git_ok("config", f"branch.{req.base_ref}.remote", "origin", cwd=checkout)
        git_ok("config", f"branch.{req.base_ref}.merge", f"refs/heads/{req.base_ref}", cwd=checkout)
    else:
        git_ok("checkout", "--quiet", "--no-recurse-submodules", "--detach", base_sha, cwd=checkout)
    git_ok("reset", "--hard", "--quiet", "--no-recurse-submodules", base_sha, cwd=checkout)
    _clean_submodules_and_gitlinks(checkout, git)
    git_ok("clean", "-ffdx", "-q", cwd=checkout)
    _verify_clean_checkout(checkout, git, expected_sha=base_sha)
    try:
        return checkout.resolve()
    except (OSError, RuntimeError) as exc:
        raise _ExecError("os_error", f"cannot resolve checkout path: {exc}") from None


def _parse_version_request(raw: Mapping[str, object]) -> VersionRequest:
    return VersionRequest(
        claude_binary=_str_or_default(raw, "claude_binary", DEFAULT_CLAUDE_BINARY),
        config_dir=_validate_optional_single_line_str(raw.get("config_dir"), "config_dir"),
        timeout=_validate_timeout(raw.get("timeout"), "timeout", DEFAULT_VERSION_TIMEOUT),
    )


def _parse_launch_request(raw: Mapping[str, object]) -> LaunchRequest:
    repo = _validate_single_line_str(raw.get("repo"), "repo")
    if not _SAFE_REPO.fullmatch(repo) or ".." in repo:
        raise _ExecError("invalid_request", f"unsafe repository name: {repo!r}")

    base_ref = _validate_single_line_str(raw.get("base_ref"), "base_ref")
    if not _SAFE_REF.fullmatch(base_ref) or ".." in base_ref or base_ref.startswith("-"):
        raise _ExecError("invalid_request", f"unsafe base_ref: {base_ref!r}")

    brief_raw = raw.get("brief")
    if not isinstance(brief_raw, str) or not brief_raw or "\x00" in brief_raw:
        raise _ExecError("invalid_request", "brief must be a non-empty string without NUL bytes")

    model = _validate_optional_single_line_str(raw.get("model"), "model")
    if model is not None and not _SAFE_OPTION_VALUE.fullmatch(model):
        raise _ExecError("invalid_request", f"unsafe model: {model!r}")

    return LaunchRequest(
        repo=repo,
        base_ref=base_ref,
        remote_url=_validate_single_line_str(raw.get("remote_url"), "remote_url"),
        brief=brief_raw,
        work_root=_validate_single_line_str(raw.get("work_root"), "work_root"),
        repo_cache=_validate_single_line_str(raw.get("repo_cache"), "repo_cache"),
        lane_id=_validate_single_line_str(raw.get("lane_id"), "lane_id"),
        accounts=_parse_launch_accounts(raw.get("accounts", [{}])),
        commits=_parse_commits(raw.get("commits", [])),
        model=model,
        claude_binary=_str_or_default(raw, "claude_binary", DEFAULT_CLAUDE_BINARY),
        git_binary=_str_or_default(raw, "git_binary", DEFAULT_GIT_BINARY),
        timeout=_validate_timeout(raw.get("timeout"), "timeout", DEFAULT_LAUNCH_TIMEOUT),
        git_timeout=_validate_timeout(raw.get("git_timeout"), "git_timeout", DEFAULT_GIT_TIMEOUT),
    )


def _parse_commits(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(sha, str) and _SHA.fullmatch(sha) for sha in raw):
        raise _ExecError("invalid_request", "commits must be a list of 40-character lowercase hex shas")
    return tuple(raw)


def _parse_launch_accounts(raw: object) -> tuple[LaunchAccount, ...]:
    if not isinstance(raw, list):
        raise _ExecError("invalid_request", "accounts must be a list")
    accounts: list[LaunchAccount] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise _ExecError("invalid_request", "each account must be a JSON object")
        cli_environment = _validate_optional_single_line_str(entry.get("cli_environment"), "cli_environment")
        if cli_environment is not None and not _SAFE_OPTION_VALUE.fullmatch(cli_environment):
            raise _ExecError("invalid_request", f"unsafe cli_environment: {cli_environment!r}")
        config_dir = _validate_optional_single_line_str(entry.get("config_dir"), "config_dir")
        member = entry.get("member")
        if member is not None and not (isinstance(member, str) and POOL_MEMBER.fullmatch(member)):
            raise _ExecError("invalid_request", "member must be an opaque pool label")
        account = _validate_optional_single_line_str(entry.get("account"), "account")
        accounts.append(
            LaunchAccount(config_dir=config_dir, cli_environment=cli_environment, member=member, account=account)
        )
    return tuple(accounts)


def _parse_stop_request(raw: Mapping[str, object]) -> StopRequest:
    agent_id = _validate_single_line_str(raw.get("agent_id"), "agent_id")
    if not _SAFE_AGENT_ID.fullmatch(agent_id) or ".." in agent_id:
        raise _ExecError("invalid_request", f"unsafe agent_id: {agent_id!r}")

    stop_msg_raw = raw.get("stop_message")
    if stop_msg_raw is None:
        stop_message = DEFAULT_STOP_MESSAGE
    elif not isinstance(stop_msg_raw, str) or not stop_msg_raw or "\x00" in stop_msg_raw:
        raise _ExecError("invalid_request", "stop_message is invalid")
    else:
        stop_message = stop_msg_raw

    return StopRequest(
        agent_id=agent_id,
        stop_message=stop_message,
        claude_binary=_str_or_default(raw, "claude_binary", DEFAULT_CLAUDE_BINARY),
        config_dir=_validate_optional_single_line_str(raw.get("config_dir"), "config_dir"),
        checkout=_validate_optional_single_line_str(raw.get("checkout"), "checkout"),
        timeout=_validate_timeout(raw.get("timeout"), "timeout", DEFAULT_STOP_TIMEOUT),
    )


def _run_cli(
    argv: Sequence[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    timeout: float,
    label: str,
) -> tuple[str, str]:
    try:
        proc = subprocess.run(
            list(argv),
            cwd=None if cwd is None else str(cwd),
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise _ExecError("not_found", "claude binary is not installed") from None
    except subprocess.TimeoutExpired as exc:
        raise _ExecError(
            "timeout",
            f"{label} timed out",
            stdout=_bounded_text(exc.stdout),
            stderr=_bounded_text(exc.stderr),
        ) from None
    except OSError as exc:
        raise _ExecError("os_error", f"{label} failed: {exc}") from None

    stdout = _bounded_text(proc.stdout)
    stderr = _bounded_text(proc.stderr)
    if proc.returncode != 0:
        combined = "\n".join(part for part in (stderr, stdout) if part)
        detail = _sanitize_error_text(combined) or f"exit {proc.returncode}"
        raise _ExecError(
            "cli_error",
            f"{label} failed: {detail}",
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
        )
    return stdout, stderr


def _op_version(req: VersionRequest, environ: Mapping[str, str], home: Path) -> dict[str, object]:
    stdout, stderr = _run_cli(
        [req.claude_binary, "--version"],
        cwd=None,
        env=build_claude_env(environ, req.config_dir, claude_binary=req.claude_binary, home=home),
        timeout=req.timeout,
        label="claude --version",
    )
    out = _strip_ansi(stdout).strip()
    match = _VERSION_TOKEN.search(out)
    version = match.group(1) if match else (out.splitlines()[0].strip() if out else "unknown")
    return {"ok": True, "returncode": 0, "stdout": stdout, "stderr": stderr, "version": version}


def _read_launch_receipt(path: Path, lane_id: str) -> dict[str, str | None] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _ExecError("unresolved", f"cannot read launch receipt {path.name}: {exc}") from None
    fields = ("lane_id", "session_id", "url", "machine", "checkout")
    if not isinstance(data, dict) or data.get("lane_id") != lane_id:
        return None
    if not all(isinstance(data.get(key), str) for key in fields):
        return None
    if "config_dir" not in data or not isinstance(data["config_dir"], (str, type(None))):
        return None
    member, account = data.get("member"), data.get("account")
    return {
        **{key: data[key] for key in (*fields, "config_dir")},
        "member": member if isinstance(member, str) and POOL_MEMBER.fullmatch(member) else None,
        "account": account if isinstance(account, str) else None,
    }


def brief_too_large(brief: str) -> str | None:
    size = len(brief.encode())
    if size < LAUNCH_ARGUMENT_CAP:
        return None
    return f"brief is {size} bytes; one claude launch argument holds at most {LAUNCH_ARGUMENT_CAP - 1}"


def _write_launch_receipt(path: Path, receipt: Mapping[str, str | None]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(tmp), flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(dict(receipt), handle)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise _ExecError("os_error", f"cannot write launch receipt {path.name}: {exc}") from None


def _op_launch(req: LaunchRequest, environ: Mapping[str, str], home: Path) -> dict[str, object]:
    work_root = assert_safe_host_path(req.work_root, home=home)
    stem = _lane_stem(req.lane_id)
    receipt_path = assert_safe_host_path(work_root / "launches" / f"{stem}.json", home=home)
    submitting = assert_safe_host_path(work_root / "launches" / f"{stem}.submitting", home=home)
    lane_lock = assert_safe_host_path(work_root / "launches" / f"{stem}.lock", home=home)
    with _file_lock(lane_lock):
        receipt = _read_launch_receipt(receipt_path, req.lane_id)
        if receipt is not None:
            output = json.dumps(
                {"session_id": receipt["session_id"], "url": receipt["url"], "machine": receipt["machine"]}
            )
            return {
                "ok": True,
                "returncode": 0,
                "output": output,
                "checkout": receipt["checkout"],
                "config_dir": receipt["config_dir"],
                "member": receipt["member"],
                "account": receipt["account"],
                "adopted": True,
            }
        if submitting.exists():
            raise _ExecError("unresolved", "previous launch submission is unresolved")
        too_large = brief_too_large(req.brief)
        if too_large is not None:
            raise _ExecError("brief_too_large", too_large)
        if not req.accounts:
            raise _ExecError("no_account", "no account is eligible to launch this lane")
        try:
            reply, account = _launch_session(req, environ, home, work_root, submitting)
        except _ExecError as exc:
            if exc.kind != "timeout":
                submitting.unlink(missing_ok=True)
            raise
        launch_output = str(reply["output"])
        session_id, view_url, machine = launch_fields(launch_output)
        failed = launch_payload_error(launch_output) is not None or _looks_like_trust_prompt(launch_output)
        if failed:
            submitting.unlink(missing_ok=True)
        elif session_id and view_url:
            try:
                _write_launch_receipt(
                    receipt_path,
                    {
                        "lane_id": req.lane_id,
                        "session_id": session_id,
                        "url": view_url,
                        "machine": machine,
                        "checkout": str(reply["checkout"]),
                        "config_dir": account.config_dir,
                        "member": account.member,
                        "account": account.account,
                    },
                )
            except _ExecError as exc:
                raise _ExecError("unresolved", exc.error) from None
        return {
            **reply, "config_dir": account.config_dir, "member": account.member, "account": account.account,
        }


def _launch_session(
    req: LaunchRequest, environ: Mapping[str, str], home: Path, work_root: Path, submitting: Path
) -> tuple[dict[str, object], LaunchAccount]:
    cache_root = assert_safe_host_path(req.repo_cache, home=home)
    _assert_safe_source(req.remote_url, home=home)

    owner, name = req.repo.split("/", 1)
    repo_cache = cache_root / f"{owner}__{name}.git"
    assert_safe_host_path(repo_cache, home=home)
    cache_lock = assert_safe_host_path(cache_lock_path(repo_cache), home=home)

    raw_checkout = work_root / "checkouts" / f"{owner}__{name}" / _branch_slug(req.base_ref)
    assert_safe_host_path(raw_checkout, home=home)
    checkout_lock = assert_safe_host_path(checkout_lock_path(raw_checkout), home=home)

    with _file_lock(checkout_lock):
        checkout = _prepare_checkout(
            req,
            checkout=raw_checkout,
            repo_cache=repo_cache,
            cache_lock=cache_lock,
            env=environ,
            home=home,
        )
        _write_launch_receipt(submitting, {"lane_id": req.lane_id})
        last = len(req.accounts) - 1
        for index, account in enumerate(req.accounts):
            proc = _launch_claude(req, account, checkout, environ, home, first_account=index == 0)
            if index == last or not _hit_usage_limit(proc.returncode, proc.stdout or ""):
                break

    output = proc.stdout or ""
    # With a pool, the caller cannot infer which attempt rejected sign-in
    # from the number of eligible accounts. Keep earlier attempts ambiguous.
    history = {"first_account": index == 0} if proc.returncode != 0 or _looks_like_trust_prompt(output) else {}
    if proc.returncode != 0:
        detail = _sanitize_error_text(output) or f"exit {proc.returncode}"
        raise _ExecError(
            "cli_error",
            f"claude --cloud failed: {detail}",
            returncode=proc.returncode,
            output=output,
            checkout=str(checkout),
            **history,
        )
    return {"ok": True, "returncode": 0, "output": output, "checkout": str(checkout), **history}, account


def _launch_claude(
    req: LaunchRequest, account: LaunchAccount, checkout: Path, environ: Mapping[str, str], home: Path,
    *, first_account: bool,
) -> subprocess.CompletedProcess[str]:
    argv = [req.claude_binary]
    if account.cli_environment:
        argv.extend(["--environment", account.cli_environment])
    if req.model:
        argv.extend(["--model", req.model])
    argv.extend(["--cloud", req.brief])
    try:
        env = build_claude_env(environ, account.config_dir, claude_binary=req.claude_binary, home=home)
        return _run_pty(argv, cwd=checkout, env=env, timeout=req.timeout)
    except _TrustPromptDetected as exc:
        raise _ExecError(
            "trust_prompt",
            f"claude workspace trust is not accepted for {checkout}",
            output=exc.output,
            checkout=str(checkout),
            first_account=first_account,
        ) from None
    except FileNotFoundError:
        raise _ExecError("not_found", "claude binary is not installed", checkout=str(checkout)) from None
    except subprocess.TimeoutExpired as exc:
        raise _ExecError(
            "timeout",
            "claude --cloud launch timed out",
            output=_bounded_text(exc.output),
            checkout=str(checkout),
        ) from None
    except OSError as exc:
        raise _ExecError("os_error", f"claude invocation failed: {exc}", checkout=str(checkout)) from None


def _op_stop(req: StopRequest, environ: Mapping[str, str], home: Path) -> dict[str, object]:
    cwd: Path | None = None
    if req.checkout is not None:
        resolved_checkout = assert_safe_host_path(req.checkout, home=home)
        st = _stat_if_exists(resolved_checkout)
        if st is not None and stat.S_ISDIR(st.st_mode):
            cwd = resolved_checkout

    stdout, stderr = _run_cli(
        [req.claude_binary, "-p", req.stop_message, "--cloud", req.agent_id, "--output-format", "json"],
        cwd=cwd,
        env=build_claude_env(environ, req.config_dir, claude_binary=req.claude_binary, home=home),
        timeout=req.timeout,
        label="claude stop",
    )
    return {"ok": True, "returncode": 0, "stdout": stdout, "stderr": stderr}


@dataclass(frozen=True)
class _OperationSpec:
    parse: Callable[[Mapping[str, object]], Any]
    run: Callable[[Any, Mapping[str, str], Path], dict[str, object]]


OPERATIONS: dict[str, _OperationSpec] = {
    "version": _OperationSpec(_parse_version_request, _op_version),
    "launch": _OperationSpec(_parse_launch_request, _op_launch),
    "stop": _OperationSpec(_parse_stop_request, _op_stop),
}


def _resolve_home(
    *,
    environ: Mapping[str, str] | None,
    home: Path | str | None,
) -> Path:
    try:
        if home is not None:
            return Path(home)
        if environ is not None and environ.get("HOME"):
            return Path(environ["HOME"])
        return Path.home()
    except (OSError, RuntimeError) as exc:
        raise _ExecError("os_error", f"cannot resolve home directory: {exc}") from None


def dispatch(
    request: object,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> dict[str, object]:
    env = os.environ if environ is None else environ
    try:
        resolved_home = _resolve_home(environ=environ, home=home)
        if not isinstance(request, Mapping):
            raise _ExecError("invalid_request", "request must be a JSON object")
        op = request.get("op")
        if not isinstance(op, str) or op not in OPERATIONS:
            raise _ExecError("invalid_request", f"unknown op: {op!r}")
        spec = OPERATIONS[op]
        return spec.run(spec.parse(request), env, resolved_home)
    except _ExecError as exc:
        return exc.to_response()
    except OSError as exc:
        return _ExecError("os_error", f"filesystem operation failed: {exc}").to_response()


def main(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> int:
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    try:
        payload = json.loads(in_stream.read())
    except ValueError:
        response: dict[str, object] = {
            "ok": False,
            "kind": "invalid_request",
            "error": "request must be a JSON object",
        }
    except OSError as exc:
        response = _ExecError("os_error", f"failed to read request: {exc}").to_response()
    else:
        response = dispatch(payload, environ=environ, home=home)
    out_stream.write(json.dumps(response, allow_nan=False) + "\n")
    out_stream.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
