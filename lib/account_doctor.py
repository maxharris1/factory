from __future__ import annotations

import hashlib
import json
import re
import shlex
import sqlite3
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Literal, get_args

from lib import account_diagnostics, attention, epoch, lane_limit
from lib.github_app_token import TOKEN_VARIABLES as GH_TOKEN_VARIABLES, _owner_of_target
from lib.harness_env import account_environ, account_home_env, account_tokens, harness_env
from lib.harnesses.gemini import AUTH_OVERRIDES as GEMINI_AUTH_OVERRIDES, UNSET as _GEMINI_UNSET
from lib.machines_yml import Device, MachinesConfig
from lib.remote import (
    _UNTRACE,
    PROBE_TIMEOUT_SECONDS,
    SSH_BINARY,
    SSH_OPTIONS,
    SSH_UNREACHABLE,
    ByteTransport,
    _login,
)

Status = Literal["ok", "signed-out", "mismatch", "unreachable"]
Harness = Literal["claude", "codex", "cursor", "gemini"]
Source = Literal["preflight", "runtime", "doctor"]

TABLE = "account_signins"
GH_TABLE = "account_gh_statuses"
HOLDS = "signin_holds"
DROPS = "signin_drops"
REASON = "account-signin"
INTERVAL_SECONDS = 30 * 60
HELD_INTERVAL_SECONDS = 2 * 60
PROBE_RETRIES = 2
RETRY_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 2.0)
_sleep: Callable[[float], None] = time.sleep
_STATUSES: frozenset[str] = frozenset(get_args(Status))
_SOURCES: frozenset[str] = frozenset(get_args(Source))
SIGNOUTS = "signout_locks"
FENCES = "signin_fences"
SIGNOUT_LEASE_SECONDS = 10 * 60
FENCE_OWNER = "broker-restart"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    account TEXT NOT NULL,
    device TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok','signed-out','mismatch','unreachable')),
    auth_method TEXT,
    subscription_type TEXT,
    fingerprint TEXT,
    checked_at REAL NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account, device)
)
"""
_HOLDS_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {HOLDS} (
    account TEXT NOT NULL,
    device TEXT NOT NULL,
    since REAL NOT NULL,
    seen REAL NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('preflight','runtime','doctor')),
    reason TEXT NOT NULL,
    harness_seen REAL,
    harness_source TEXT CHECK (harness_source IS NULL OR harness_source IN ('preflight','runtime','doctor')),
    harness_reason TEXT,
    gh_seen REAL,
    gh_source TEXT CHECK (gh_source IS NULL OR gh_source IN ('preflight','runtime','doctor')),
    gh_reason TEXT,
    gh_owners TEXT,
    PRIMARY KEY (account, device)
)
"""
_HOLDS_TRACK_COLUMNS = (
    ("harness_seen", "REAL"),
    ("harness_source", "TEXT CHECK (harness_source IS NULL OR harness_source IN ('preflight','runtime','doctor'))"),
    ("harness_reason", "TEXT"),
    ("gh_seen", "REAL"),
    ("gh_source", "TEXT CHECK (gh_source IS NULL OR gh_source IN ('preflight','runtime','doctor'))"),
    ("gh_reason", "TEXT"),
    ("gh_owners", "TEXT"),
)
_DROPS_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {DROPS} (
    account TEXT NOT NULL,
    device TEXT NOT NULL,
    since REAL NOT NULL,
    announced INTEGER NOT NULL CHECK (announced IN (0,1)),
    PRIMARY KEY (account, device)
)
"""
_SIGNOUTS_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {SIGNOUTS} (
    account TEXT NOT NULL,
    device TEXT NOT NULL,
    since REAL NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account, device)
)
"""
_FENCES_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {FENCES} (
    owner TEXT PRIMARY KEY,
    since REAL NOT NULL
)
"""
_UPSERT_HOLD = (
    f"INSERT INTO {HOLDS} (account, device, since, seen, source, reason, "
    "harness_seen, harness_source, harness_reason, gh_seen, gh_source, gh_reason, gh_owners) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(account, device) DO UPDATE SET "
    "since = excluded.since, seen = excluded.seen, source = excluded.source, reason = excluded.reason, "
    "harness_seen = excluded.harness_seen, harness_source = excluded.harness_source, "
    "harness_reason = excluded.harness_reason, gh_seen = excluded.gh_seen, "
    "gh_source = excluded.gh_source, gh_reason = excluded.gh_reason, gh_owners = excluded.gh_owners"
)

NOT_LOGGED_IN = "not logged in"
NOT_UNDERSTOOD = "status reply not understood"
EXIT_NONZERO = "status command exited nonzero"
PARTIAL_LOGIN = "partly signed in"
CLI_NOT_FOUND = "harness CLI not found"
GH_NOT_LOGGED_IN = "gh auth missing or expired"
GH_CLI_NOT_FOUND = "gh CLI not found"
GH_UNPROBED = ""
GH_OK = "ok"
GH_INCONCLUSIVE = "inconclusive"
GH_FAILURES = frozenset({GH_NOT_LOGGED_IN, GH_CLI_NOT_FOUND})
_GH_STATUS_VALUES = (GH_UNPROBED, GH_OK, GH_INCONCLUSIVE, GH_NOT_LOGGED_IN, GH_CLI_NOT_FOUND)
_GH_STATUSES: frozenset[str] = frozenset(_GH_STATUS_VALUES)
_GH_TABLE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {GH_TABLE} (
    account TEXT NOT NULL,
    device TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ({", ".join(repr(value) for value in _GH_STATUS_VALUES)})),
    PRIMARY KEY (account, device)
)
"""
_GH_HOLD_REASONS = tuple(sorted(GH_FAILURES))
COMMAND_NOT_FOUND = 127
_INCONCLUSIVE = frozenset({NOT_UNDERSTOOD, EXIT_NONZERO})
_GH_STATES: dict[str, str] = {"success": GH_OK, "none": GH_NOT_LOGGED_IN, "error": GH_NOT_LOGGED_IN}
_GH_JQ = '[.hosts["github.com"][]? | .state] | first // "none"'
_GH_UNSET = "".join(f" -u {name}" for name in GH_TOKEN_VARIABLES)
_GH_LEGACY_NONE = ("not logged into any GitHub hosts", "not logged into any accounts on github.com")
_GH_LEGACY_ERROR = ("Failed to log in to github.com", "is invalid")
_GH_JSON_ARGV = ("gh", "auth", "status", "--active", "--hostname", "github.com", "--json", "hosts", "--jq", _GH_JQ)
NO_IDENTITY = "sign-in names no org and email"
TOKEN_AUTH = "auth from a token variable, not the account folder"
CODEX_API_KEY = "api key, not a ChatGPT sign-in"
METHOD_NOT_UNDERSTOOD = "auth method not understood"
SHARED_IDENTITY = "same sign-in as account {}"
SPLIT_IDENTITY = "another sign-in on device {}"
DISTURBED_ACCOUNT = "signing in changed account {}"
PLACEHOLDER_DEVICE = "device has install placeholders"
NO_SSH_ALIAS = "no ssh_alias for {} on {}"
SSH_DOWN = "device unreachable over ssh"
NO_REPLY = "no status reply"
AUTHENTICATION_FAILED = "authentication_failed"
HOLD_REASONS: frozenset[str] = frozenset({
    NOT_LOGGED_IN,
    AUTHENTICATION_FAILED,
    GH_NOT_LOGGED_IN,
    GH_CLI_NOT_FOUND,
})
_RETRYABLE_HARNESS_DETAILS: frozenset[str] = frozenset({NOT_LOGGED_IN, EXIT_NONZERO, NOT_UNDERSTOOD})
_RETRYABLE_UNREACHED_DETAILS: frozenset[str] = frozenset({SSH_DOWN, NO_REPLY})
_RETRYABLE_GH_STATES: frozenset[str] = frozenset({GH_INCONCLUSIVE, GH_NOT_LOGGED_IN})

_BEGIN = b"ORCH-ACCOUNTS-BEGIN"
_FRAME = re.compile(rb"ORCH-ACCOUNT (\d+) (\d+)")
_GH_FRAME = re.compile(rb"ORCH-GH (\d+) ([a-z]+)")
_GH_OWNER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38})$")
_GH_OWNER_FRAME = re.compile(rb"ORCH-GH-OWNER ([a-z0-9](?:[a-z0-9-]{0,38})) (\d+) ([a-z]+)")
_STDERR = b"ORCH-ACCOUNT-STDERR"
_SIGNED_OUT = {
    "claude": re.compile(r"OAuth session expired|not logged in|run /login", re.IGNORECASE),
    "codex": re.compile(r"not logged in|401 Unauthorized|Please (?:log out and )?sign in again", re.IGNORECASE),
    "cursor": re.compile(
        r"not logged in|not authenticated|run cursor-agent login|401 Unauthorized|invalid api key",
        re.IGNORECASE,
    ),
    "gemini": re.compile(
        r"Please sign in|not signed in|Launch the CLI without arguments to sign in|authentication required",
        re.IGNORECASE,
    ),
}

SUBSCRIPTION = re.compile(r"[a-z][a-z0-9_]{0,23}")
_CODEX_LINES = (
    ("Logged in using ChatGPT", "chatgpt", True),
    ("Logged in using an API key", "api_key", True),
    ("Not logged in", None, False),
)
_CURSOR_STATES: dict[str, tuple[bool, str]] = {
    "authenticated": (True, ""),
    "partially-authenticated": (False, PARTIAL_LOGIN),
    "unauthenticated": (False, NOT_LOGGED_IN),
    "error": (False, EXIT_NONZERO),
}
GEMINI_SIGNED_OUT = "Please sign in to view available models"
_GEMINI_MODEL_ROW = re.compile(r"(?P<model>[a-z0-9]+(?:\.[a-z0-9]+)*(?:-[a-z0-9]+(?:\.[a-z0-9]+)*)+)\s+(?P<name>\S.*)")


@dataclass(frozen=True)
class Probe:
    account: str
    device: str
    harness: Harness
    reached: bool
    logged_in: bool
    auth_method: str | None
    subscription_type: str | None
    fingerprint: str | None
    detail: str
    gh: str = ""
    gh_owners: tuple[tuple[str, str], ...] = ()
    auth_mode: str = "oauth"


@dataclass(frozen=True)
class SignIn:
    account: str
    device: str
    status: Status
    auth_method: str | None
    subscription_type: str | None
    fingerprint: str | None
    checked_at: float
    detail: str


@dataclass(frozen=True)
class PairHealth:
    account: str
    device: str
    harness: Harness
    status: Status | None
    harness_status: Status | None
    gh_status: str
    held: bool
    hold_reason: str | None
    checked_at: float | None


@dataclass(frozen=True)
class Hold:
    account: str
    device: str
    since: float
    seen: float
    source: Source
    reason: str


@dataclass(frozen=True)
class _HarnessHold:
    seen: float
    source: Source
    reason: str


@dataclass(frozen=True)
class _GhOwnerHold:
    seen: float
    repo: str


@dataclass(frozen=True)
class _GhHold:
    seen: float
    source: Source
    reason: str
    owners: tuple[tuple[str, _GhOwnerHold], ...] = ()


@dataclass(frozen=True)
class _HoldState:
    since: float
    harness: _HarnessHold | None = None
    gh: _GhHold | None = None

    def visible(self, account: str, device: str) -> Hold:
        if self.harness is not None:
            seen = max(self.harness.seen, self.gh.seen) if self.gh is not None else self.harness.seen
            return Hold(account, device, self.since, seen, self.harness.source, self.harness.reason)
        assert self.gh is not None
        return Hold(account, device, self.since, self.gh.seen, self.gh.source, self.gh.reason)


@dataclass(frozen=True)
class Drop:
    account: str
    device: str
    harness: Harness
    since: float
    reading: str
    gh: bool = False


@dataclass(frozen=True)
class _Rule:
    status: Status
    detail: str = ""
    needs_fingerprint: bool = False


_UNKNOWN_METHOD = _Rule("signed-out", METHOD_NOT_UNDERSTOOD)
_TOKEN = _Rule("signed-out", TOKEN_AUTH)
_RULES: dict[Harness, dict[str | None, _Rule]] = {
    "claude": {
        "claude.ai": _Rule("ok", needs_fingerprint=True),
        "oauth_token": _TOKEN,
        "api_key": _TOKEN,
        "auth_token": _TOKEN,
        "apiKeyHelper": _TOKEN,
    },
    "codex": {
        "chatgpt": _Rule("ok"),
        "api_key": _Rule("signed-out", CODEX_API_KEY),
    },
    "cursor": {"login": _Rule("ok")},
    "gemini": {"login": _Rule("ok")},
}


_CLAUDE_METHODS = frozenset(_RULES["claude"]) | {"none"}
AUTH_METHODS: dict[Harness, frozenset[str]] = {
    "claude": _CLAUDE_METHODS | {"unknown", "endpoint"},
    "codex": frozenset(method for _, method, _ in _CODEX_LINES if method is not None) | {"endpoint"},
    "cursor": frozenset(_RULES["cursor"]) | {"api_key", "endpoint"},
    "gemini": frozenset(_RULES["gemini"]) | {"api_key", "endpoint"},
}


def _text(data: dict[str, object], key: str) -> str | None:
    value = data.get(key)
    return value if isinstance(value, str) and value else None


def _claude_method(value: object) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in _CLAUDE_METHODS else "unknown"


def _subscription(value: object) -> str | None:
    return value if isinstance(value, str) and SUBSCRIPTION.fullmatch(value) else None


def _id_text(value: object) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value if isinstance(value, str) and value else None


def _fingerprint(*parts: str | None) -> str | None:
    if None in parts:
        return None
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:12]


def _signed_in(code: int, logged_in: bool, signed_out: str = NOT_LOGGED_IN) -> tuple[bool, str]:
    if not logged_in:
        return False, signed_out
    if code != 0:
        return False, EXIT_NONZERO
    return True, ""


def _json_object(reply: bytes) -> dict[str, object] | None:
    try:
        data = json.loads(reply)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def parse_claude(account: str, device: str, code: int, reply: bytes) -> Probe:
    data = _json_object(reply)
    if data is None or not isinstance(data.get("loggedIn"), bool):
        return Probe(account, device, "claude", True, False, None, None, None, NOT_UNDERSTOOD)
    logged_in, detail = _signed_in(code, data["loggedIn"])
    return Probe(
        account=account,
        device=device,
        harness="claude",
        reached=True,
        logged_in=logged_in,
        auth_method=_claude_method(data.get("authMethod")),
        subscription_type=_subscription(data.get("subscriptionType")),
        fingerprint=_fingerprint(_text(data, "orgId"), _text(data, "email")),
        detail=detail,
    )


def parse_codex(account: str, device: str, code: int, reply: bytes) -> Probe:
    lines = reply.decode("utf-8", errors="replace").splitlines()
    first = lines[0].strip() if lines else ""
    for prefix, method, logged_in in _CODEX_LINES:
        if first.startswith(prefix):
            signed_in, detail = _signed_in(code, logged_in)
            return Probe(account, device, "codex", True, signed_in, method, None, None, detail)
    return Probe(account, device, "codex", True, False, None, None, None, NOT_UNDERSTOOD)


def parse_cursor(account: str, device: str, code: int, reply: bytes) -> Probe:
    data = _json_object(reply)
    state = _CURSOR_STATES.get(_text(data, "status") or "") if data is not None else None
    if state is None:
        return Probe(account, device, "cursor", True, False, None, None, None, NOT_UNDERSTOOD)
    logged_in, detail = _signed_in(code, *state)
    user = data.get("userInfo")
    user_id = _id_text(user.get("userId")) if isinstance(user, dict) else None
    return Probe(
        account=account,
        device=device,
        harness="cursor",
        reached=True,
        logged_in=logged_in,
        auth_method="login" if logged_in else None,
        subscription_type=None,
        fingerprint=_fingerprint("cursor", user_id),
        detail=detail,
    )


def _gemini_model_rows(text: str) -> list[tuple[str, str]]:
    rows = [_GEMINI_MODEL_ROW.fullmatch(line.strip()) for line in text.splitlines() if line.strip()]
    return [(row["model"], row["name"]) for row in rows] if all(rows) else []


def parse_gemini(account: str, device: str, code: int, stdout: bytes, stderr: bytes) -> Probe:
    out = stdout.decode("utf-8", errors="replace")
    if code == 0 and _gemini_model_rows(out):
        return Probe(account, device, "gemini", True, True, "login", None, None, "")
    if code == 1 and GEMINI_SIGNED_OUT in out + stderr.decode("utf-8", errors="replace"):
        return Probe(account, device, "gemini", True, False, None, None, None, NOT_LOGGED_IN)
    return Probe(account, device, "gemini", True, False, None, None, None, NOT_UNDERSTOOD)


def parse_gh(code: int, state: str | None) -> str:
    if code == COMMAND_NOT_FOUND:
        return GH_CLI_NOT_FOUND
    if code != 0 or state is None:
        return GH_INCONCLUSIVE
    return _GH_STATES.get(state, GH_INCONCLUSIVE)


def _gh_owner(repo: str | None) -> str | None:
    if not repo:
        return None
    text = repo.strip()
    if not text:
        return None
    owner = _owner_of_target(text, slug=True, api_path=False)
    if owner is None and "/" in text:
        owner = text.split("/", 1)[0].strip()
    if not owner:
        return None
    normalized = owner.casefold()
    return normalized if _GH_OWNER_RE.fullmatch(normalized) else None


def harness_status(row: SignIn) -> Status:
    if row.status == "signed-out" and row.detail in GH_FAILURES:
        return "ok"
    return row.status


def gh_login_command() -> str:
    return f"env{_GH_UNSET} gh auth login"


def _ignoring_stderr(parse: Callable[[str, str, int, bytes], Probe]) -> Callable[[str, str, int, bytes, bytes], Probe]:
    return lambda account, device, code, stdout, _stderr: parse(account, device, code, stdout)


@dataclass(frozen=True)
class _Status:
    command: str
    stderr: Literal["drop", "merge", "split"]
    home_variable: str
    token_variables: tuple[str, ...]
    parse: Callable[[str, str, int, bytes, bytes], Probe]


_STATUS: dict[Harness, _Status] = {
    "claude": _Status("claude auth status", "drop", "CLAUDE_CONFIG_DIR",
                      ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
                      _ignoring_stderr(parse_claude)),
    "codex": _Status("codex login status", "merge", "CODEX_HOME", ("OPENAI_API_KEY", "CODEX_API_KEY"),
                     _ignoring_stderr(parse_codex)),
    "cursor": _Status("cursor-agent status --format json", "drop", "CURSOR_CONFIG_DIR",
                      ("CURSOR_API_KEY", "CURSOR_AUTH_TOKEN"), _ignoring_stderr(parse_cursor)),
    "gemini": _Status("env" + "".join(f" -u {name}" for name in _GEMINI_UNSET) + " agy models", "split",
                      "GEMINI_CLI_HOME", GEMINI_AUTH_OVERRIDES, parse_gemini),
}
ACCOUNT_TOKEN_VARIABLES = tuple(name for status in _STATUS.values() for name in status.token_variables)


def _gh_shell_snippet(bot: str | None, repo: str, frame_prefix: str) -> str:
    assigns = ("" if bot is None else f" ORCH_JOB_BOT={shlex.quote(bot)}") + f" GH_REPO={shlex.quote(repo)}"
    legacy_none = "|".join(f'*"{marker}"*' for marker in _GH_LEGACY_NONE)
    legacy_error = "|".join(f'*"{marker}"*' for marker in _GH_LEGACY_ERROR)
    return (
        f"code=0; s=$(env{_GH_UNSET}{assigns} gh auth status --active --hostname github.com "
        f"--json hosts --jq {shlex.quote(_GH_JQ)} </dev/null 2>/dev/null) || code=$?; "
        "if [ \"$code\" -ne 0 ] && [ \"$code\" -ne 127 ] && [ -z \"$s\" ]; then "
        f"h=$(env{_GH_UNSET}{assigns} gh auth status --help </dev/null 2>&1); "
        "case \"$h\" in "
        "*--json*) ;; "
        "*--hostname*) "
        "set -- --hostname github.com; "
        "case \"$h\" in *--active*) set -- --active \"$@\";; esac; "
        f"code=0; o=$(env{_GH_UNSET}{assigns} gh auth status \"$@\" </dev/null 2>&1) || code=$?; "
        "if [ \"$code\" -eq 0 ]; then s=success; "
        "elif [ \"$code\" -eq 127 ]; then s=unclear; "
        "else case \"$o\" in "
        f"{legacy_none}) "
        "code=0; s=none;; "
        f"{legacy_error}) code=0; s=error;; "
        "*) s=unclear;; "
        "esac; fi;; "
        "esac; fi; "
        "case \"$s\" in success|error|timeout|none) ;; *) s=unclear;; esac; "
        f"printf '\\n{frame_prefix} %d %s\\n' \"$code\" \"$s\";"
    )


def _requested_gh_owners(repo: str | None, extra_gh_repos: Sequence[str]) -> tuple[tuple[str, str], ...]:
    seen: set[str] = set()
    if repo and (primary := _gh_owner(repo)) is not None:
        seen.add(primary)
    owners: list[tuple[str, str]] = []
    for extra_repo in extra_gh_repos:
        owner = _gh_owner(extra_repo)
        if owner is None or owner in seen:
            continue
        seen.add(owner)
        owners.append((owner, extra_repo))
    return tuple(owners)


def _api_key_probe_cmd(home: str | None) -> str:
    if home is None:
        return "printf 'ORCH-API-KEY-MISSING\\n'; exit 1"
    secret = shlex.quote(f"{home}/secret")
    return f"test -s {secret} && printf 'ORCH-API-KEY-OK\\n' || {{ printf 'ORCH-API-KEY-MISSING\\n'; exit 1; }}"


_ENDPOINT_PROBE_PY = (
    "import json, os, sys, urllib.request, urllib.error\n"
    "url = sys.argv[1].rstrip('/') + '/models'\n"
    "secret_path = sys.argv[2] if len(sys.argv) > 2 else ''\n"
    "headers = {'Accept': 'application/json', 'User-Agent': 'factory-doctor'}\n"
    "if secret_path and os.path.isfile(secret_path):\n"
    "    try:\n"
    "        tok = open(secret_path, 'r', encoding='utf-8').read().strip()\n"
    "        if tok: headers['Authorization'] = 'Bearer ' + tok\n"
    "    except OSError:\n"
    "        pass\n"
    "req = urllib.request.Request(url, headers=headers)\n"
    "try:\n"
    "    with urllib.request.urlopen(req, timeout=10) as resp:\n"
    "        data = json.loads(resp.read(65536).decode('utf-8', 'replace'))\n"
    "        items = data.get('data') if isinstance(data, dict) else None\n"
    "        if items is None and isinstance(data, dict): items = data.get('models')\n"
    "        count = len(items) if isinstance(items, list) else 0\n"
    "        print(json.dumps({'status': 'ok', 'models': count}))\n"
    "except Exception as exc:\n"
    "    print(json.dumps({'status': 'error', 'detail': type(exc).__name__}))\n"
    "    raise SystemExit(1)\n"
)


def _endpoint_probe_cmd(endpoint: str, home: str | None) -> str:
    secret = "" if home is None else f"{home}/secret"
    return f"python3 -I -c {shlex.quote(_ENDPOINT_PROBE_PY)} {shlex.quote(endpoint)} {shlex.quote(secret)}"


def parse_api_key(account: str, device: str, harness: Harness, code: int, reply: bytes) -> Probe:
    out = reply.decode("utf-8", errors="replace").strip()
    if code == 0 and "ORCH-API-KEY-OK" in out:
        return Probe(account, device, harness, True, True, "api_key", None, None, "", auth_mode="api_key")
    return Probe(account, device, harness, True, False, None, None, None, NOT_LOGGED_IN, auth_mode="api_key")


def parse_endpoint(account: str, device: str, harness: Harness, code: int, reply: bytes) -> Probe:
    data = _json_object(reply)
    if code == 0 and data is not None and data.get("status") == "ok":
        return Probe(account, device, harness, True, True, "endpoint", None, None, "", auth_mode="endpoint")
    return Probe(account, device, harness, True, False, None, None, None, NOT_LOGGED_IN, auth_mode="endpoint")


def status_script(
    harness: Harness,
    homes: Sequence[str | None],
    *,
    drop_profile_login: bool = True,
    bot: str | None = None,
    repo: str | None = None,
    extra_gh_repos: Sequence[str] = (),
    modes: Sequence[tuple[str, str | None]] | None = None,
) -> str:
    status = _STATUS[harness]
    streams = {"drop": "2>/dev/null", "merge": "2>&1", "split": '2>"$err"'}[status.stderr]
    split = status.stderr == "split"
    calls: list[str] = []
    for index, home in enumerate(homes):
        auth_mode, endpoint = modes[index] if modes is not None else ("oauth", None)
        if auth_mode == "api_key":
            cmd = _api_key_probe_cmd(home)
            call = (
                ('err=$(mktemp); ' if split else "")
                + f"code=0; ({cmd} </dev/null {streams}) || code=$?; "
                + (f"printf '\\n%s\\n' {_STDERR.decode()}; cat \"$err\"; rm -f \"$err\"; " if split else "")
                + f"printf '\\nORCH-ACCOUNT %d %d\\n' {index} \"$code\";"
            )
        elif auth_mode == "endpoint" and endpoint:
            cmd = _endpoint_probe_cmd(endpoint, home)
            call = (
                ('err=$(mktemp); ' if split else "")
                + f"code=0; ({cmd} </dev/null {streams}) || code=$?; "
                + (f"printf '\\n%s\\n' {_STDERR.decode()}; cat \"$err\"; rm -f \"$err\"; " if split else "")
                + f"printf '\\nORCH-ACCOUNT %d %d\\n' {index} \"$code\";"
            )
        else:
            call = (
                ('err=$(mktemp); ' if split else "")
                + "code=0; ("
                + (
                    ""
                    if home is None
                    else "".join(
                        f"{name}={shlex.quote(value)} "
                        for name, value in sorted(account_home_env(harness, home).items())
                    )
                )
                + f"{status.command} </dev/null {streams}) || code=$?; "
                + (f"printf '\\n%s\\n' {_STDERR.decode()}; cat \"$err\"; rm -f \"$err\"; " if split else "")
                + f"printf '\\nORCH-ACCOUNT %d %d\\n' {index} \"$code\";"
            )
        calls.append(call)
    gh_calls = [_gh_shell_snippet(bot, repo, "ORCH-GH")] if repo else []
    gh_calls.extend(
        _gh_shell_snippet(bot, extra_repo, f"ORCH-GH-OWNER {owner}")
        for owner, extra_repo in _requested_gh_owners(repo, extra_gh_repos)
    )
    inner = " ".join([
        f"{_UNTRACE}set +e;",
        *([f"unset {' '.join(ACCOUNT_TOKEN_VARIABLES)} {status.home_variable};"] if drop_profile_login else []),
        f"printf '\\n%s\\n' {_BEGIN.decode()};",
        *calls,
        *gh_calls,
    ])
    return _login(inner, "orch-accounts", ())


def _streams(reply: list[bytes], split: bool) -> tuple[bytes, bytes]:
    if not split or _STDERR not in reply:
        return b"\n".join(reply), b""
    at = reply.index(_STDERR)
    return b"\n".join(reply[:at]), b"\n".join(reply[at + 1:])


def _replies(stdout: bytes, count: int, *, split: bool = False) -> dict[int, tuple[int, bytes, bytes]]:
    lines = stdout.split(b"\n")
    if _BEGIN not in lines:
        return {}
    replies: dict[int, tuple[int, bytes, bytes]] = {}
    reply: list[bytes] = []
    for line in lines[lines.index(_BEGIN) + 1:]:
        if len(replies) == count:
            break
        frame = _FRAME.fullmatch(line)
        if frame and int(frame[1]) == len(replies):
            replies[len(replies)] = (int(frame[2]), *_streams(reply, split))
            reply = []
        else:
            reply.append(line)
    return replies


def _after_account_frames(stdout: bytes, count: int) -> list[bytes]:
    lines = stdout.split(b"\n")
    if _BEGIN not in lines:
        return []
    tail = lines[lines.index(_BEGIN) + 1:]
    if count == 0:
        return tail
    seen = 0
    for index, line in enumerate(tail):
        frame = _FRAME.fullmatch(line)
        if frame and int(frame[1]) == seen:
            seen += 1
            if seen == count:
                return tail[index + 1:]
    return []


def _gh_reply(stdout: bytes, count: int) -> tuple[int, str] | None:
    for line in _after_account_frames(stdout, count):
        matched = _GH_FRAME.fullmatch(line)
        if matched:
            return int(matched[1]), matched[2].decode("ascii")
    return None


def _gh_owner_replies(
    stdout: bytes, count: int, expected_owners: Sequence[str] = ()
) -> tuple[tuple[str, str], ...]:
    parsed: dict[str, str] = {}
    for line in _after_account_frames(stdout, count):
        matched = _GH_OWNER_FRAME.fullmatch(line)
        if matched:
            owner = matched[1].decode("ascii")
            if owner not in parsed:
                parsed[owner] = parse_gh(int(matched[2]), matched[3].decode("ascii"))
    for owner in expected_owners:
        parsed.setdefault(owner, GH_INCONCLUSIVE)
    return tuple(sorted(parsed.items()))


def _unreached(
    account: str,
    device: str,
    harness: Harness,
    detail: str,
    *,
    gh: str = GH_UNPROBED,
    gh_owners: tuple[tuple[str, str], ...] = (),
) -> Probe:
    return Probe(account, device, harness, False, False, None, None, None, detail, gh=gh, gh_owners=gh_owners)


def no_ssh_path(device: Device, harness: str) -> str | None:
    if device.placeholder:
        return PLACEHOLDER_DEVICE
    if device.ssh_alias_for(harness) is None:
        return NO_SSH_ALIAS.format(harness, device.name)
    return None


def ssh_argv(device: Device, harness: str, script: str, *, tty: bool = False) -> list[str]:
    return [SSH_BINARY, *SSH_OPTIONS, *(["-tt"] if tty else []), "-l", device.login_for(harness), "--",
            device.ssh_alias_for(harness), script]


def probe(
    transport: ByteTransport,
    config: MachinesConfig,
    device: Device,
    harness: Harness,
    *,
    repo: str | None = None,
    extra_gh_repos: Sequence[str] = (),
) -> list[Probe]:
    return _probe_accounts(
        transport,
        config,
        device,
        harness,
        config.accounts_on(device.name, harness),
        repo=repo,
        extra_gh_repos=extra_gh_repos,
    )


def _probe_accounts(
    transport: ByteTransport,
    config: MachinesConfig,
    device: Device,
    harness: Harness,
    accounts: Sequence[str],
    *,
    drop_profile_login: bool = True,
    repo: str | None = None,
    extra_gh_repos: Sequence[str] = (),
) -> list[Probe]:
    if not accounts:
        return []
    gh_default = GH_INCONCLUSIVE if repo else GH_UNPROBED
    requested_owners = tuple(owner for owner, _ in _requested_gh_owners(repo, extra_gh_repos))
    gh_owners_default = tuple((owner, GH_INCONCLUSIVE) for owner in sorted(requested_owners))
    detail = no_ssh_path(device, harness)
    if detail is not None:
        return [
            _unreached(account, device.name, harness, detail, gh=gh_default, gh_owners=gh_owners_default)
            for account in accounts
        ]
    bot = device.harnesses.get(harness)
    modes = [
        (
            "oauth" if (acct := config.account(account)) is None else acct.auth_mode,
            None if (acct := config.account(account)) is None else acct.endpoint,
        )
        for account in accounts
    ]
    script = status_script(
        harness,
        [config.account_home(device.name, harness, account) for account in accounts],
        drop_profile_login=drop_profile_login,
        bot=bot,
        repo=repo,
        extra_gh_repos=extra_gh_repos,
        modes=modes,
    )
    exchanged = transport.exchange(ssh_argv(device, harness, script), timeout=PROBE_TIMEOUT_SECONDS)
    ssh_failed = exchanged.timed_out or exchanged.code == SSH_UNREACHABLE
    replies = _replies(exchanged.stdout, len(accounts), split=_STATUS[harness].stderr == "split")
    gh_stdout = exchanged.stdout
    gh_count = len(accounts)
    if (
        exchanged.timed_out
        and _BEGIN in exchanged.stdout.split(b"\n")
        and len(replies) < len(accounts)
        and (repo or requested_owners)
    ):
        fallback = status_script(
            harness,
            (),
            drop_profile_login=drop_profile_login,
            bot=bot,
            repo=repo,
            extra_gh_repos=extra_gh_repos,
        )
        gh_exchanged = transport.exchange(ssh_argv(device, harness, fallback), timeout=PROBE_TIMEOUT_SECONDS)
        gh_stdout = gh_exchanged.stdout
        gh_count = 0
    elif ssh_failed and not replies:
        return [
            _unreached(account, device.name, harness, SSH_DOWN, gh=gh_default, gh_owners=gh_owners_default)
            for account in accounts
        ]
    gh_frame = _gh_reply(gh_stdout, gh_count) if repo else None
    gh = parse_gh(*gh_frame) if gh_frame is not None else gh_default
    gh_owners = _gh_owner_replies(gh_stdout, gh_count, requested_owners) if requested_owners else ()
    missing = SSH_DOWN if ssh_failed else NO_REPLY
    return [
        replace(
            _read(harness, account, device.name, *replies[index], auth_mode=modes[index][0]),
            gh=gh,
            gh_owners=gh_owners,
        )
        if index in replies
        else _unreached(account, device.name, harness, missing, gh=gh, gh_owners=gh_owners)
        for index, account in enumerate(accounts)
    ]


class SignedOut(Exception):
    def __init__(
        self,
        account: str,
        device: str,
        harness: Harness,
        detail: str,
        *,
        repo: str | None = None,
        gh_detail: str | None = None,
    ) -> None:
        if gh_detail is None and detail in GH_FAILURES:
            gh_detail = detail
        summary = f"{detail}; {gh_detail}" if gh_detail is not None and gh_detail != detail else detail
        super().__init__(f"preflight-signed-out: {account}@{device} ({harness}): {summary}")
        self.account = account
        self.device = device
        self.harness = harness
        self.detail = detail
        self.repo = repo
        self.gh_detail = gh_detail


def _read(
    harness: Harness,
    account: str,
    device: str,
    code: int,
    stdout: bytes,
    stderr: bytes,
    *,
    auth_mode: str = "oauth",
) -> Probe:
    if auth_mode == "api_key":
        return parse_api_key(account, device, harness, code, stdout)
    if auth_mode == "endpoint":
        return parse_endpoint(account, device, harness, code, stdout)
    if code == COMMAND_NOT_FOUND:
        return Probe(account, device, harness, True, False, None, None, None, CLI_NOT_FOUND)
    return _STATUS[harness].parse(account, device, code, stdout, stderr)


def _probe_gh_local(device: Device, harness: Harness, environ: Mapping[str, str], repo: str | None) -> str:
    if not repo:
        return GH_UNPROBED
    env = {k: v for k, v in environ.items() if k not in GH_TOKEN_VARIABLES}
    env["GH_REPO"] = repo
    if (bot := device.harnesses.get(harness)) is not None:
        env["ORCH_JOB_BOT"] = bot

    def run(argv: Sequence[str], *, stderr: int) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )

    try:
        done = run(_GH_JSON_ARGV, stderr=subprocess.DEVNULL)
        code = done.returncode
        state = done.stdout.decode("utf-8", errors="replace").strip()
        if code == 0 or code == COMMAND_NOT_FOUND or state:
            return parse_gh(code, state)
        help_text = run(("gh", "auth", "status", "--help"), stderr=subprocess.STDOUT).stdout.decode(
            "utf-8", errors="replace"
        )
        if "--json" in help_text or "--hostname" not in help_text:
            return parse_gh(code, state)
        argv = ("gh", "auth", "status", *(["--active"] if "--active" in help_text else ()), "--hostname", "github.com")
        legacy = run(argv, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        return GH_CLI_NOT_FOUND
    except (OSError, subprocess.TimeoutExpired):
        return GH_INCONCLUSIVE
    if legacy.returncode == 0:
        return GH_OK
    if legacy.returncode == COMMAND_NOT_FOUND:
        return GH_CLI_NOT_FOUND
    output = legacy.stdout.decode("utf-8", errors="replace")
    if any(marker in output for marker in (*_GH_LEGACY_NONE, *_GH_LEGACY_ERROR)):
        return GH_NOT_LOGGED_IN
    return GH_INCONCLUSIVE


def _probe_local(
    device: Device,
    harness: Harness,
    account: str,
    home: str | None,
    environ: Mapping[str, str],
    *,
    repo: str | None = None,
) -> Probe:
    status = _STATUS[harness]
    try:
        done = subprocess.run(
            shlex.split(status.command),
            env=account_environ(environ, harness, home) | harness_env(harness, home),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr={"drop": subprocess.DEVNULL, "merge": subprocess.STDOUT, "split": subprocess.PIPE}[status.stderr],
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        probe = _read(harness, account, device.name, COMMAND_NOT_FOUND, b"", b"")
    except (OSError, subprocess.TimeoutExpired):
        probe = _unreached(account, device.name, harness, NO_REPLY)
    else:
        probe = _read(harness, account, device.name, done.returncode, done.stdout, done.stderr or b"")
    return replace(probe, gh=_probe_gh_local(device, harness, environ, repo))


def check_login(
    transport: ByteTransport,
    config: MachinesConfig,
    device: Device,
    harness: str,
    account: str,
    environ: Mapping[str, str],
    *,
    repo: str | None = None,
) -> None:
    if harness not in _STATUS:
        return
    home = config.account_home(device.name, harness, account)
    if device.local:
        reading = _probe_local(device, harness, account, home, environ, repo=repo)
    else:
        [reading] = _probe_accounts(
            transport, config, device, harness, (account,), drop_profile_login=home is not None, repo=repo
        )
    gh_detail = reading.gh if reading.gh in GH_FAILURES else None
    if reading.detail == NOT_LOGGED_IN:
        raise SignedOut(
            account,
            device.name,
            harness,
            reading.detail,
            repo=repo if gh_detail is not None else None,
            gh_detail=gh_detail,
        )
    if gh_detail is not None:
        raise SignedOut(account, device.name, harness, gh_detail, repo=repo, gh_detail=gh_detail)


def _rule(probe: Probe) -> _Rule:
    if not probe.logged_in:
        return _Rule("signed-out", probe.detail)
    if probe.auth_mode == "api_key" and probe.auth_method == "api_key":
        return _Rule("ok")
    if probe.auth_mode == "endpoint" and probe.auth_method == "endpoint":
        return _Rule("ok")
    rule = _RULES[probe.harness].get(probe.auth_method, _UNKNOWN_METHOD)
    if rule.needs_fingerprint and probe.fingerprint is None:
        return _Rule("signed-out", NO_IDENTITY)
    return rule


def _first_pass(probe: Probe, now: float) -> SignIn:
    if not probe.reached:
        return SignIn(probe.account, probe.device, "unreachable", None, None, None, now, probe.detail)
    rule = _rule(probe)
    return SignIn(
        account=probe.account,
        device=probe.device,
        status=rule.status,
        auth_method=probe.auth_method,
        subscription_type=probe.subscription_type,
        fingerprint=probe.fingerprint if rule.status == "ok" else None,
        checked_at=now,
        detail=rule.detail,
    )


def _mismatch(row: SignIn, accounts: dict[str, set[str]], devices: dict[str, dict[str, str]]) -> SignIn:
    shared = sorted(accounts[row.fingerprint] - {row.account})
    split = sorted(device for device, seen in devices[row.account].items() if seen != row.fingerprint)
    details = []
    if shared:
        details.append(SHARED_IDENTITY.format(", ".join(shared)))
    if split:
        details.append(SPLIT_IDENTITY.format(", ".join(split)))
    if not details:
        return row
    return SignIn(row.account, row.device, "mismatch", row.auth_method, row.subscription_type,
                  row.fingerprint, row.checked_at, "; ".join(details))


def _gh_failure(probe: Probe) -> str | None:
    if probe.gh in GH_FAILURES:
        return probe.gh
    for _, verdict in probe.gh_owners:
        if verdict in GH_FAILURES:
            return verdict
    return None


def judge(probes: Sequence[Probe], now: float) -> list[SignIn]:
    rows = [_first_pass(probe, now) for probe in probes]
    identified = [row for row in rows if row.status == "ok" and row.fingerprint is not None]
    accounts: dict[str, set[str]] = defaultdict(set)
    devices: dict[str, dict[str, str]] = defaultdict(dict)
    for row in identified:
        accounts[row.fingerprint].add(row.account)
        devices[row.account][row.device] = row.fingerprint
    checked = [
        _mismatch(row, accounts, devices) if row.status == "ok" and row.fingerprint is not None else row
        for row in rows
    ]
    return [
        replace(row, status="signed-out", detail=failure)
        if row.status == "ok" and (failure := _gh_failure(probe)) is not None else row
        for probe, row in zip(probes, checked)
    ]


_LOGIN: dict[Harness, tuple[tuple[str, ...], str]] = {
    "claude": (("CLAUDE_CODE_OAUTH_TOKEN",), "claude auth login"),
    "codex": ((), "codex login --device-auth"),
    "cursor": (("CURSOR_API_KEY", "CURSOR_AUTH_TOKEN"), "cursor-agent login"),
    "gemini": (GEMINI_AUTH_OVERRIDES, "agy"),
}
_THEN = ", then orch accounts doctor"
_STEP: dict[Status, str] = {
    "signed-out": "sign in as {login} on {device}: {command}" + _THEN,
    "mismatch": "sign {account} in to its own account as {login} on {device}: {command}" + _THEN,
    "unreachable": "fix ssh to {device} for {harness}" + _THEN,
}
_DETAIL_STEP = {
    TOKEN_AUTH: "remove the token export from {login}'s login profile on {device}" + _THEN,
    CLI_NOT_FOUND: "install the {harness} CLI for {login} on {device}" + _THEN,
    GH_NOT_LOGGED_IN: (
        f"sign {{login}} in to gh on {{device}}: {gh_login_command()}; "
        "a bot on the GitHub App instead needs its app-token gh wrapper and an unexpired token "
        "(deploy/app-token-service.sh install-harness, factory-app-token.timer)"
    ) + _THEN,
    GH_CLI_NOT_FOUND: "install gh for {login} on {device}" + _THEN,
}


def login_command(harness: Harness, home: str | None) -> str:
    unset, login = _LOGIN[harness]
    variable = _STATUS[harness].home_variable
    assign = ""
    if home is None:
        unset = (*unset, variable)
    else:
        home_env = account_home_env(harness, home)
        assign = "".join(f"{name}={shlex.quote(value)} " for name, value in sorted(home_env.items()))
        if variable not in home_env and variable not in unset:
            unset = (*unset, variable)
    env = "".join(f" -u {name}" for name in unset)
    return (f"env{env} " if env else "") + assign + login


def _step(row: SignIn, config: MachinesConfig) -> str:
    harness = config.account(row.account).harness
    path = None if row.status == "unreachable" else config.account_home(row.device, harness, row.account)
    template = _DETAIL_STEP.get(row.detail, _STEP[row.status])
    return template.format(
        account=row.account,
        device=row.device,
        harness=harness,
        login=config.device(row.device).login_for(harness),
        command=login_command(harness, path),
    )


def shown_status(status: Status | None, detail: object, hold_reason: str | None) -> tuple[Status | None, object]:
    if hold_reason is None:
        return status, detail
    if status == "mismatch" or (status == "signed-out" and detail not in _INCONCLUSIVE):
        return status, detail
    return "signed-out", hold_reason


def _shown(row: SignIn, hold: Hold | None) -> SignIn:
    status, detail = shown_status(row.status, row.detail, None if hold is None else hold.reason)
    if (status, detail) == (row.status, row.detail):
        return row
    return replace(row, status=status, detail=str(detail))


def _reading(row: SignIn, config: MachinesConfig) -> str:
    return f"{row.status}; run: {_step(row, config)}; {row.detail}"


def flags(
    rows: Sequence[SignIn], holds: Mapping[tuple[str, str], Hold], config: MachinesConfig, repo: str
) -> dict[tuple[str, str, str], str]:
    enabled_devices = {device.name for device in config.devices if device.enabled}
    shown = [_shown(row, holds.get((row.account, row.device))) for row in rows if row.device in enabled_devices]
    return {
        (repo.lower(), f"{row.account}@{row.device}", REASON): _reading(row, config)
        for row in shown
        if row.status != "ok"
    }


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute(_SCHEMA)


def _encode_gh_owners(owners: Sequence[tuple[str, _GhOwnerHold]]) -> str | None:
    if not owners:
        return None
    payload = {
        owner: {"seen": entry.seen, "repo": entry.repo}
        for owner, entry in sorted(owners, key=lambda item: item[0])
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _decode_gh_owners(raw: object) -> tuple[tuple[str, _GhOwnerHold], ...]:
    if not isinstance(raw, str) or not raw:
        return ()
    try:
        data = json.loads(raw)
    except ValueError:
        return ()
    if not isinstance(data, dict):
        return ()
    parsed: dict[str, _GhOwnerHold] = {}
    for owner, entry in data.items():
        if not isinstance(owner, str) or not _GH_OWNER_RE.fullmatch(owner):
            continue
        if not isinstance(entry, dict):
            continue
        seen = entry.get("seen")
        repo = entry.get("repo")
        if isinstance(seen, (int, float)) and not isinstance(seen, bool) and isinstance(repo, str) and repo:
            parsed[owner] = _GhOwnerHold(float(seen), repo)
    return tuple(sorted(parsed.items()))


def _ensure_holds(connection: sqlite3.Connection) -> None:
    connection.execute(_HOLDS_SCHEMA)
    existing = {row[1] for row in connection.execute(f"PRAGMA table_info({HOLDS})")}
    for name, definition in _HOLDS_TRACK_COLUMNS:
        if name not in existing:
            connection.execute(f"ALTER TABLE {HOLDS} ADD COLUMN {name} {definition}")
    if connection.execute(
        f"SELECT 1 FROM {HOLDS} WHERE harness_reason IS NULL AND gh_reason IS NULL LIMIT 1"
    ).fetchone() is not None:
        gh_placeholders = ", ".join("?" for _ in _GH_HOLD_REASONS)
        connection.execute(
            f"UPDATE {HOLDS} SET gh_seen = seen, gh_source = source, gh_reason = reason "
            f"WHERE harness_reason IS NULL AND gh_reason IS NULL AND reason IN ({gh_placeholders})",
            _GH_HOLD_REASONS,
        )
        connection.execute(
            f"UPDATE {HOLDS} SET harness_seen = seen, harness_source = source, harness_reason = reason "
            f"WHERE harness_reason IS NULL AND gh_reason IS NULL AND reason NOT IN ({gh_placeholders})",
            _GH_HOLD_REASONS,
        )
    if connection.execute(
        f"SELECT 1 FROM {HOLDS} WHERE gh_reason IS NOT NULL AND gh_source IS NULL LIMIT 1"
    ).fetchone() is not None:
        connection.execute(
            f"UPDATE {HOLDS} SET gh_source = CASE WHEN harness_reason IS NULL THEN source ELSE 'doctor' END "
            "WHERE gh_reason IS NOT NULL AND gh_source IS NULL"
        )


def hold(
    connection: sqlite3.Connection,
    account: str,
    device: str,
    source: Source,
    reason: str,
    now: float,
    *,
    repo: str | None = None,
    gh_reason: str | None = None,
) -> None:
    if gh_reason is not None and gh_reason not in GH_FAILURES:
        raise ValueError(f"invalid gh hold reason: {gh_reason!r}")
    harness_reason = None if reason in GH_FAILURES else reason
    gh_verdict = reason if reason in GH_FAILURES else gh_reason
    own_tx = connection.isolation_level is None and not connection.in_transaction
    if own_tx:
        connection.execute("BEGIN IMMEDIATE")
    try:
        _ensure_holds(connection)
        existing = _hold_state(connection, account, device)
        harness = None if existing is None else existing.harness
        if harness_reason is not None:
            if harness is None:
                harness = _HarnessHold(now, source, harness_reason)
            else:
                harness = _HarnessHold(max(harness.seen, now), harness.source, harness.reason)
        gh = None if existing is None else existing.gh
        if gh_verdict is not None:
            owner = _gh_owner(repo) if gh_verdict == GH_NOT_LOGGED_IN else None
            repo_text = repo.strip() if repo is not None and owner is not None else None
            gh = _merge_gh_failure(gh, source, gh_verdict, now, owner, repo_text)
        state = _HoldState(
            since=now if existing is None else existing.since,
            harness=harness,
            gh=gh,
        )
        connection.execute(_UPSERT_HOLD, _hold_row(account, device, state))
        if own_tx:
            connection.execute("COMMIT")
    except BaseException:
        if own_tx and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def detect_signout(harness: str, event: dict) -> bool:
    if harness == "claude" and event.get("error") == AUTHENTICATION_FAILED:
        return True
    pattern = _SIGNED_OUT.get(harness)
    text = lane_limit.error_text(harness, event)
    return pattern is not None and text is not None and pattern.search(text) is not None


def _holds(connection: sqlite3.Connection) -> dict[tuple[str, str], Hold]:
    connection.execute(_HOLDS_SCHEMA)
    return {
        (account, device): Hold(account, device, since, seen, source, reason)
        for account, device, since, seen, source, reason in connection.execute(
            f"SELECT account, device, since, seen, source, reason FROM {HOLDS}")
    }


def held(connection: sqlite3.Connection) -> frozenset[tuple[str, str]]:
    return frozenset(_holds(connection))


def _signouts(connection: sqlite3.Connection) -> None:
    connection.execute(_SIGNOUTS_SCHEMA)
    if "owner" not in {row[1] for row in connection.execute(f"PRAGMA table_info({SIGNOUTS})")}:
        connection.execute(f"ALTER TABLE {SIGNOUTS} ADD COLUMN owner TEXT NOT NULL DEFAULT ''")


def _fences(connection: sqlite3.Connection) -> None:
    connection.execute(_FENCES_SCHEMA)


def declared_pairs(config: MachinesConfig) -> list[tuple[str, str]]:
    return sorted({(a.id, d) for a in config.accounts for d in a.signed_in_on})


def reserve_pair(connection: sqlite3.Connection, account: str, device: str, owner: str, now: float) -> bool:
    _signouts(connection)
    _fences(connection)
    if connection.execute(
        f"SELECT 1 FROM {FENCES} WHERE since > ? LIMIT 1",
        (now - SIGNOUT_LEASE_SECONDS,),
    ).fetchone() is not None:
        return False
    taken = connection.execute(
        f"INSERT INTO {SIGNOUTS} (account, device, since, owner) VALUES (?1, ?2, ?3, ?4) "
        "ON CONFLICT(account, device) DO UPDATE SET since = excluded.since, owner = excluded.owner "
        "WHERE owner = excluded.owner OR since <= ?5",
        (account, device, now, owner, now - SIGNOUT_LEASE_SECONDS))
    return taken.rowcount == 1


def renew_pair(connection: sqlite3.Connection, account: str, device: str, owner: str, now: float) -> None:
    _signouts(connection)
    connection.execute(f"UPDATE {SIGNOUTS} SET since = ? WHERE account = ? AND device = ? AND owner = ?",
                       (now, account, device, owner))


def release_pair(connection: sqlite3.Connection, account: str, device: str, owner: str) -> None:
    _signouts(connection)
    connection.execute(f"DELETE FROM {SIGNOUTS} WHERE account = ? AND device = ? AND owner = ?",
                       (account, device, owner))


def signing_out(connection: sqlite3.Connection, now: float) -> frozenset[tuple[str, str]]:
    connection.execute(_SIGNOUTS_SCHEMA)
    epoch.register(connection)
    return frozenset(
        (str(account), str(device))
        for account, device in connection.execute(
            f"SELECT account, device FROM {SIGNOUTS} WHERE {epoch.sql('since')} > ?", (now - SIGNOUT_LEASE_SECONDS,)))


def fence_signins(connection: sqlite3.Connection, pairs: Collection[tuple[str, str]], now: float) -> bool:
    """Reserve every pair a sign-in could take, unless a sign-in, sign-out or
    restart fence already holds one. Any broker's admission then refuses the
    pair as signing out. The caller supplies the transaction."""
    _signouts(connection)
    _fences(connection)
    if signing_out(connection, now):
        return False
    if connection.execute(
        f"SELECT 1 FROM {FENCES} WHERE since > ? LIMIT 1",
        (now - SIGNOUT_LEASE_SECONDS,),
    ).fetchone() is not None:
        return False
    connection.execute(
        f"INSERT OR REPLACE INTO {FENCES} (owner, since) VALUES (?, ?)",
        (FENCE_OWNER, now),
    )
    connection.executemany(
        f"INSERT OR REPLACE INTO {SIGNOUTS} (account, device, since, owner) VALUES (?, ?, ?, ?)",
        [(account, device, now, FENCE_OWNER) for account, device in sorted(pairs)])
    return True


def extend_signin_fence(connection: sqlite3.Connection, pairs: Collection[tuple[str, str]]) -> None:
    """Extend an active restart fence to cover pairs newly added to machines.yml
    so even an un-upgraded broker refuses them under the same BEGIN IMMEDIATE
    transaction. Caller supplies the transaction."""
    _signouts(connection)
    _fences(connection)
    row = connection.execute(
        f"SELECT since FROM {FENCES} WHERE owner = ?", (FENCE_OWNER,)
    ).fetchone()
    if row is None:
        return
    fence_since = float(row[0])
    stale_cutoff = fence_since - SIGNOUT_LEASE_SECONDS
    connection.executemany(
        f"INSERT INTO {SIGNOUTS} (account, device, since, owner) VALUES (?1, ?2, ?3, ?4) "
        "ON CONFLICT(account, device) DO UPDATE SET since = excluded.since, owner = excluded.owner "
        "WHERE owner = excluded.owner OR since <= ?5",
        [(account, device, fence_since, FENCE_OWNER, stale_cutoff) for account, device in sorted(pairs)],
    )


def unfence_signins(connection: sqlite3.Connection) -> None:
    _signouts(connection)
    _fences(connection)
    connection.execute(f"DELETE FROM {FENCES} WHERE owner = ?", (FENCE_OWNER,))
    connection.execute(f"DELETE FROM {SIGNOUTS} WHERE owner = ?", (FENCE_OWNER,))


def newest_hold(connection: sqlite3.Connection) -> float | None:
    connection.execute(_HOLDS_SCHEMA)
    (newest,) = connection.execute(f"SELECT MAX(since) FROM {HOLDS}").fetchone()
    return newest


def due(last: float | None, newest: float | None, now: float) -> bool:
    if last is None or (newest is not None and newest > last):
        return True
    return now - last >= (INTERVAL_SECONDS if newest is None else HELD_INTERVAL_SECONDS)


def _gh_state(row: SignIn, repo: str | None, gh: Mapping[tuple[str, str], str] | None) -> str:
    if gh is not None:
        return gh.get((row.account, row.device), GH_UNPROBED)
    if row.status == "signed-out" and row.detail in GH_FAILURES:
        return row.detail
    if repo is not None and row.status == "ok":
        return GH_OK
    return GH_UNPROBED


def _parse_hold_state(
    since: float,
    harness_seen: float | None,
    harness_source: Source | None,
    harness_reason: str | None,
    gh_seen: float | None,
    gh_source: Source | None,
    gh_reason: str | None,
    gh_owners: object,
) -> _HoldState | None:
    harness = (
        _HarnessHold(harness_seen, harness_source, harness_reason)
        if harness_reason is not None and harness_source is not None and harness_seen is not None
        else None
    )
    gh = (
        _GhHold(gh_seen, gh_source, gh_reason, _decode_gh_owners(gh_owners))
        if gh_reason is not None and gh_source is not None and gh_seen is not None
        else None
    )
    if harness is None and gh is None:
        return None
    return _HoldState(since=since, harness=harness, gh=gh)


def _hold_state(connection: sqlite3.Connection, account: str, device: str) -> _HoldState | None:
    row = connection.execute(
        f"SELECT since, harness_seen, harness_source, harness_reason, gh_seen, gh_source, gh_reason, gh_owners "
        f"FROM {HOLDS} WHERE account = ? AND device = ?",
        (account, device),
    ).fetchone()
    return None if row is None else _parse_hold_state(*row)


def _hold_states(connection: sqlite3.Connection) -> dict[tuple[str, str], _HoldState]:
    states: dict[tuple[str, str], _HoldState] = {}
    for (
        account, device, since, harness_seen, harness_source, harness_reason, gh_seen, gh_source, gh_reason, gh_owners,
    ) in connection.execute(
        f"SELECT account, device, since, harness_seen, harness_source, harness_reason, "
        f"gh_seen, gh_source, gh_reason, gh_owners FROM {HOLDS}"
    ):
        parsed = _parse_hold_state(
            since, harness_seen, harness_source, harness_reason, gh_seen, gh_source, gh_reason, gh_owners
        )
        if parsed is not None:
            states[(account, device)] = parsed
    return states


def _hold_row(account: str, device: str, state: _HoldState) -> tuple[object, ...]:
    visible = state.visible(account, device)
    return (
        account,
        device,
        visible.since,
        visible.seen,
        visible.source,
        visible.reason,
        None if state.harness is None else state.harness.seen,
        None if state.harness is None else state.harness.source,
        None if state.harness is None else state.harness.reason,
        None if state.gh is None else state.gh.seen,
        None if state.gh is None else state.gh.source,
        None if state.gh is None else state.gh.reason,
        None if state.gh is None else _encode_gh_owners(state.gh.owners),
    )


def _merge_gh_failure(
    gh: _GhHold | None,
    source: Source,
    verdict: str,
    probed_at: float,
    probed_owner: str | None,
    probed_repo: str | None,
) -> _GhHold:
    owners = dict(gh.owners) if gh is not None else {}
    if verdict == GH_NOT_LOGGED_IN and probed_owner is not None and probed_repo:
        prev = owners.get(probed_owner)
        if prev is None or prev.seen <= probed_at:
            owners[probed_owner] = _GhOwnerHold(probed_at, probed_repo)
    sorted_owners = tuple(sorted(owners.items()))
    if gh is None:
        return _GhHold(probed_at, source, verdict, sorted_owners)
    seen = max(gh.seen, probed_at)
    reason = verdict if probed_at > gh.seen else gh.reason
    return _GhHold(seen, gh.source, reason, sorted_owners)


def _advance_gh_hold(
    gh: _GhHold | None,
    verdicts: Sequence[tuple[str | None, str, str | None]],
    probed_at: float,
) -> _GhHold | None:
    for probed_owner, verdict, probed_repo in verdicts:
        if verdict in GH_FAILURES:
            gh = _merge_gh_failure(gh, "doctor", verdict, probed_at, probed_owner, probed_repo)
            continue
        if verdict != GH_OK or gh is None:
            continue
        if not gh.owners:
            if gh.seen < probed_at:
                gh = None
            continue
        owners = dict(gh.owners)
        if probed_owner in owners:
            if owners[probed_owner].seen >= probed_at:
                continue
            del owners[probed_owner]
            if not owners:
                gh = None
                continue
            remaining = tuple(sorted(owners.items()))
            remaining_seen = max(entry.seen for _, entry in remaining)
            reason = GH_NOT_LOGGED_IN if gh.reason == GH_CLI_NOT_FOUND else gh.reason
            gh = _GhHold(remaining_seen, gh.source, reason, remaining)
        elif gh.reason == GH_CLI_NOT_FOUND and gh.seen < probed_at:
            gh = _GhHold(gh.seen, gh.source, GH_NOT_LOGGED_IN, gh.owners)
    return gh


def _advance_hold(
    existing: _HoldState | None,
    row: SignIn,
    gh_verdicts: Sequence[tuple[str | None, str, str | None]],
    probed_at: float,
) -> _HoldState | None:
    harness = None if existing is None else existing.harness
    gh = None if existing is None else existing.gh

    if row.status == "signed-out" and row.detail == NOT_LOGGED_IN:
        if harness is None:
            harness = _HarnessHold(probed_at, "doctor", NOT_LOGGED_IN)
        elif harness.seen < probed_at:
            harness = _HarnessHold(probed_at, harness.source, NOT_LOGGED_IN)
    elif harness_status(row) == "ok" and harness is not None and harness.seen < probed_at:
        harness = None

    gh = _advance_gh_hold(gh, gh_verdicts, probed_at)

    if harness is None and gh is None:
        return None
    return _HoldState(since=probed_at if existing is None else existing.since, harness=harness, gh=gh)


def _sync_holds(
    connection: sqlite3.Connection,
    verdicts: Sequence[tuple[SignIn, tuple[tuple[str | None, str, str | None], ...]]],
    probed_at: float,
    *,
    preserve_unlisted: bool = False,
    preserved_pairs: Collection[tuple[str, str]] = (),
) -> dict[tuple[str, str], Hold]:
    _ensure_holds(connection)
    existing = _hold_states(connection)
    listed = {(row.account, row.device) for row, _ in verdicts}
    preserved = set(preserved_pairs)
    upserts: list[tuple[object, ...]] = []
    deletes = (
        []
        if preserve_unlisted
        else [
            (account, device)
            for account, device in existing
            if (account, device) not in listed and (account, device) not in preserved
        ]
    )
    active: dict[tuple[str, str], Hold] = {
        pair: state.visible(*pair)
        for pair, state in existing.items()
        if (preserve_unlisted and pair not in listed) or pair in preserved
    }
    for row, row_verdicts in verdicts:
        pair = (row.account, row.device)
        before = existing.get(pair)
        after = _advance_hold(before, row, row_verdicts, probed_at)
        if after is None:
            if before is not None:
                deletes.append(pair)
            continue
        active[pair] = after.visible(row.account, row.device)
        if after != before:
            upserts.append(_hold_row(row.account, row.device, after))
    if upserts:
        connection.executemany(_UPSERT_HOLD, upserts)
    if deletes:
        connection.executemany(f"DELETE FROM {HOLDS} WHERE account = ? AND device = ?", deletes)
    return active


def _record_drops(
    connection: sqlite3.Connection,
    rows: Sequence[SignIn],
    holds: Mapping[tuple[str, str], Hold],
    probed_at: float,
    deliberate: tuple[str, str] | None,
    *,
    preserve_unlisted: bool = False,
    preserved_pairs: Collection[tuple[str, str]] = (),
) -> None:
    connection.executemany(
        f"INSERT INTO {DROPS} (account, device, since, announced) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(account, device) DO UPDATE SET announced = MAX(announced, excluded.announced)",
        [
            (
                row.account,
                row.device,
                probed_at,
                int((row.account, row.device) == deliberate and row.detail not in GH_FAILURES),
            )
            for row in rows
            if (row.status == "signed-out" and row.detail not in _INCONCLUSIVE)
            or ((row.account, row.device) in holds and row.status != "ok")
        ],
    )
    listed = {(row.account, row.device) for row in rows}
    preserved = set(preserved_pairs)
    unlisted = (
        []
        if preserve_unlisted
        else [
            (account, device)
            for account, device in connection.execute(f"SELECT account, device FROM {DROPS}")
            if (account, device) not in listed and (account, device) not in preserved
        ]
    )
    connection.executemany(
        f"DELETE FROM {DROPS} WHERE account = ? AND device = ?",
        [(row.account, row.device) for row in rows if row.status == "ok" and (row.account, row.device) not in holds]
        + unlisted,
    )


def _gh_verdicts(
    row: SignIn,
    repo: str | None,
    gh: Mapping[tuple[str, str], str] | None,
    gh_extra: Mapping[tuple[str, str], Sequence[tuple[str, str, str]]] | None,
) -> tuple[tuple[str | None, str, str | None], ...]:
    primary_repo = repo.strip() if repo and repo.strip() else None
    primary: tuple[str | None, str, str | None] = (
        _gh_owner(primary_repo),
        _gh_state(row, primary_repo, gh),
        primary_repo,
    )
    extras = () if gh_extra is None else tuple(gh_extra.get((row.account, row.device), ()))
    return (primary, *extras)


def _effective_gh_verdict(verdicts: Sequence[tuple[str | None, str, str | None]]) -> str:
    states = [verdict for _, verdict, _ in verdicts]
    for verdict in states:
        if verdict in GH_FAILURES:
            return verdict
    if GH_INCONCLUSIVE in states:
        return GH_INCONCLUSIVE
    if GH_OK in states:
        return GH_OK
    return GH_UNPROBED


def write(
    connection: sqlite3.Connection,
    rows: Sequence[SignIn],
    config: MachinesConfig,
    repo: str | None,
    probed_at: float,
    *,
    deliberate: tuple[str, str] | None = None,
    gh: Mapping[tuple[str, str], str] | None = None,
    gh_extra: Mapping[tuple[str, str], Sequence[tuple[str, str, str]]] | None = None,
    scoped: bool = False,
) -> None:
    ensure_table(connection)
    connection.execute(_GH_TABLE_SCHEMA)
    connection.execute(_DROPS_SCHEMA)
    attention.ensure_table(connection)
    connection.execute("BEGIN IMMEDIATE")
    try:
        existing_by_pair: dict[tuple[str, str], SignIn] = {
            (existing[0], existing[1]): SignIn(*existing)
            for existing in connection.execute(
                f"SELECT account, device, status, auth_method, subscription_type, "
                f"fingerprint, checked_at, detail FROM {TABLE}"
            )
        }
        incoming_pairs = {(row.account, row.device) for row in rows}
        fresh_rows: list[SignIn] = []
        stale_kept: dict[tuple[str, str], SignIn] = {}
        for row in rows:
            pair = (row.account, row.device)
            prev = existing_by_pair.get(pair)
            if prev is not None and prev.checked_at > row.checked_at:
                stale_kept[pair] = prev
            else:
                fresh_rows.append(row)
        preserved_rows: list[SignIn] = list(stale_kept.values())
        if scoped:
            preserved_rows.extend(
                existing
                for pair, existing in existing_by_pair.items()
                if pair not in incoming_pairs
            )
        else:
            removed = [pair for pair in existing_by_pair if pair not in incoming_pairs]
            if removed:
                connection.executemany(
                    f"DELETE FROM {TABLE} WHERE account = ? AND device = ?", removed
                )
            removed_gh = [
                (account, device)
                for account, device in connection.execute(f"SELECT account, device FROM {GH_TABLE}")
                if (account, device) not in incoming_pairs
            ]
            if removed_gh:
                connection.executemany(
                    f"DELETE FROM {GH_TABLE} WHERE account = ? AND device = ?", removed_gh
                )
        connection.executemany(
            f"INSERT OR REPLACE INTO {TABLE} (account, device, status, auth_method, subscription_type, "
            "fingerprint, checked_at, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(row.account, row.device, row.status, row.auth_method, row.subscription_type,
              row.fingerprint, row.checked_at, row.detail) for row in fresh_rows],
        )
        verdicts = [(row, _gh_verdicts(row, repo, gh, gh_extra)) for row in fresh_rows]
        connection.executemany(
            f"INSERT OR REPLACE INTO {GH_TABLE} (account, device, status) VALUES (?, ?, ?)",
            [(row.account, row.device, _effective_gh_verdict(row_verdicts)) for row, row_verdicts in verdicts],
        )
        holds = _sync_holds(
            connection,
            verdicts,
            probed_at,
            preserve_unlisted=scoped,
            preserved_pairs=stale_kept.keys(),
        )
        _record_drops(
            connection,
            fresh_rows,
            holds,
            probed_at,
            deliberate,
            preserve_unlisted=scoped,
            preserved_pairs=stale_kept.keys(),
        )
        account_diagnostics.ensure_table(connection)
        for row, row_verdicts in verdicts:
            account_diagnostics.record(
                connection,
                account=row.account,
                device=row.device,
                now=probed_at,
                source="doctor",
                fingerprint=row.fingerprint,
                gh_status=_effective_gh_verdict(row_verdicts),
                detail=row.detail,
            )
        if repo is not None:
            all_rows = [*preserved_rows, *fresh_rows]
            attention.sync(connection, (REASON,), (repo,), flags(all_rows, holds, config, repo), probed_at)
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


def take_unannounced(connection: sqlite3.Connection, config: MachinesConfig) -> list[Drop]:
    ensure_table(connection)
    connection.execute(_DROPS_SCHEMA)
    declared = {
        (account, device.name)
        for device in config.devices
        if device.enabled
        for harness in _STATUS
        for account in config.accounts_on(device.name, harness)
    }
    holds = _holds(connection)
    taken = [
        (since, SignIn(*row)) for since, *row in connection.execute(
            f"SELECT d.since, s.account, s.device, s.status, s.auth_method, s.subscription_type, s.fingerprint, "
            f"s.checked_at, s.detail FROM {DROPS} d JOIN {TABLE} s ON s.account = d.account AND s.device = d.device "
            "WHERE d.announced = 0 ORDER BY d.since, d.account, d.device")
        if (row[0], row[1]) in declared
    ]
    connection.executemany(f"UPDATE {DROPS} SET announced = 1 WHERE account = ? AND device = ?",
                           [(row.account, row.device) for _, row in taken])
    result = []
    for since, row in taken:
        shown = _shown(row, holds.get((row.account, row.device)))
        result.append(Drop(
            row.account,
            row.device,
            config.account(row.account).harness,
            since,
            _reading(shown, config),
            gh=shown.detail in GH_FAILURES,
        ))
    return result


def _held_gh_repos(
    connection: sqlite3.Connection, config: MachinesConfig, primary_owner: str | None
) -> dict[tuple[str, Harness], dict[str, str]]:
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({HOLDS})")}
    if "gh_owners" not in columns:
        return {}
    by_target: dict[tuple[str, Harness], dict[str, str]] = {}
    for account_id, device_name, raw_owners in connection.execute(
        f"SELECT account, device, gh_owners FROM {HOLDS} WHERE gh_owners IS NOT NULL ORDER BY account, device"
    ):
        account = config.account(account_id)
        if account is None or account.harness not in _STATUS:
            continue
        owners = _decode_gh_owners(raw_owners)
        if not owners:
            continue
        bucket = by_target.setdefault((device_name, account.harness), {})
        for owner, entry in owners:
            if owner != primary_owner and owner not in bucket:
                bucket[owner] = entry.repo
    return {target: dict(sorted(repos.items())) for target, repos in by_target.items() if repos}


def _retryable_harness(item: Probe) -> bool:
    if not item.reached:
        return item.detail in _RETRYABLE_UNREACHED_DETAILS
    rule = _rule(item)
    return rule.status != "ok" and rule.detail in _RETRYABLE_HARNESS_DETAILS


def _retryable_gh(verdict: str) -> bool:
    return verdict in _RETRYABLE_GH_STATES


def _retryable_probe(item: Probe) -> bool:
    return (
        _retryable_harness(item)
        or _retryable_gh(item.gh)
        or any(_retryable_gh(verdict) for _, verdict in item.gh_owners)
    )


def _needs_retry(probes: Sequence[Probe]) -> bool:
    return any(_retryable_probe(item) for item in probes)


def _merge_probe(previous: Probe, current: Probe) -> Probe:
    base = previous if not _retryable_harness(previous) else current
    merged_gh = previous.gh if not _retryable_gh(previous.gh) else current.gh
    prev_owners = dict(previous.gh_owners)
    curr_owners = dict(current.gh_owners)
    merged_owners = tuple(
        (
            owner,
            prev_owners[owner]
            if owner in prev_owners and not _retryable_gh(prev_owners[owner])
            else curr_owners.get(owner, prev_owners.get(owner, GH_INCONCLUSIVE)),
        )
        for owner in sorted(set(prev_owners) | set(curr_owners))
    )
    return replace(base, gh=merged_gh, gh_owners=merged_owners)


def _merge_probes(previous: Sequence[Probe], current: Sequence[Probe]) -> list[Probe]:
    by_account = {item.account: item for item in current}
    return [
        _merge_probe(prev, by_account[prev.account]) if prev.account in by_account else prev
        for prev in previous
    ]


def _probe_with_retry(
    transport: ByteTransport,
    config: MachinesConfig,
    device: Device,
    harness: Harness,
    *,
    repo: str | None = None,
    extra_gh_repos: Sequence[str] = (),
    sleep: Callable[[float], None] | None = None,
) -> list[Probe]:
    if no_ssh_path(device, harness) is not None:
        return probe(transport, config, device, harness, repo=repo, extra_gh_repos=extra_gh_repos)
    wait = _sleep if sleep is None else sleep
    attempts = max(PROBE_RETRIES, 0) + 1
    probes: list[Probe] = []
    for attempt in range(attempts):
        current = probe(transport, config, device, harness, repo=repo, extra_gh_repos=extra_gh_repos)
        probes = current if not probes else _merge_probes(probes, current)
        if attempt == attempts - 1 or not _needs_retry(probes):
            return probes
        wait(RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)])
    return probes


def _read_signins_readonly(connection: sqlite3.Connection) -> dict[tuple[str, str], tuple[object, object, object]]:
    try:
        rows = connection.execute(
            f"SELECT account, device, status, checked_at, detail FROM {TABLE}"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {(str(account), str(device)): (status, checked_at, detail) for account, device, status, checked_at, detail in rows}


def _read_gh_statuses_readonly(connection: sqlite3.Connection) -> dict[tuple[str, str], str]:
    try:
        rows = connection.execute(f"SELECT account, device, status FROM {GH_TABLE}").fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        (str(account), str(device)): status if isinstance(status, str) and status in _GH_STATUSES else GH_UNPROBED
        for account, device, status in rows
    }


def _safe_source(value: object) -> Source:
    return value if isinstance(value, str) and value in _SOURCES else "doctor"


def _allow_hold_reason(reason: str) -> str:
    return reason if reason in HOLD_REASONS else "signed-out"


def _legacy_hold_state(since: object, seen: object, source: object, reason: object) -> _HoldState | None:
    since_ts = epoch.cell(since)
    seen_ts = epoch.cell(seen)
    if since_ts is None or seen_ts is None or not isinstance(reason, str):
        return None
    hold_source = _safe_source(source)
    if reason in GH_FAILURES:
        return _HoldState(since=since_ts, gh=_GhHold(seen_ts, hold_source, reason))
    return _HoldState(since=since_ts, harness=_HarnessHold(seen_ts, hold_source, reason))


def _parse_readonly_hold_row(row: tuple[object, ...]) -> _HoldState | None:
    (
        since, seen, source, reason,
        harness_seen, harness_source, harness_reason,
        gh_seen, gh_source, gh_reason, gh_owners,
    ) = row
    since_ts = epoch.cell(since)
    if since_ts is not None:
        h_reason = harness_reason if isinstance(harness_reason, str) else None
        g_reason = gh_reason if isinstance(gh_reason, str) else None
        eff_gh_source = gh_source if gh_source is not None else (source if h_reason is None else "doctor")
        parsed = _parse_hold_state(
            since_ts,
            epoch.cell(harness_seen),
            None if h_reason is None else _safe_source(harness_source),
            h_reason,
            epoch.cell(gh_seen),
            None if g_reason is None else _safe_source(eff_gh_source),
            g_reason,
            gh_owners,
        )
        if parsed is not None:
            return parsed
    return _legacy_hold_state(since, seen, source, reason)


def _read_hold_states_readonly(connection: sqlite3.Connection) -> dict[tuple[str, str], _HoldState]:
    try:
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({HOLDS})")}
    except sqlite3.OperationalError:
        return {}
    if not columns:
        return {}
    track_columns = {name for name, _ in _HOLDS_TRACK_COLUMNS}
    states: dict[tuple[str, str], _HoldState] = {}
    try:
        if track_columns <= columns:
            rows = connection.execute(
                f"SELECT account, device, since, seen, source, reason, "
                "harness_seen, harness_source, harness_reason, gh_seen, gh_source, gh_reason, gh_owners "
                f"FROM {HOLDS}"
            ).fetchall()
            for account, device, *rest in rows:
                parsed = _parse_readonly_hold_row(tuple(rest))
                if parsed is not None:
                    states[(str(account), str(device))] = parsed
        elif {"account", "device", "since", "seen", "source", "reason"} <= columns:
            rows = connection.execute(
                f"SELECT account, device, since, seen, source, reason FROM {HOLDS}"
            ).fetchall()
            for account, device, since, seen, source, reason in rows:
                parsed = _legacy_hold_state(since, seen, source, reason)
                if parsed is not None:
                    states[(str(account), str(device))] = parsed
    except sqlite3.OperationalError:
        return {}
    return states


def health_matrix(connection: sqlite3.Connection, config: MachinesConfig) -> list[PairHealth]:
    signins = _read_signins_readonly(connection)
    gh_statuses = _read_gh_statuses_readonly(connection)
    holds = _read_hold_states_readonly(connection)
    seen: set[tuple[str, str]] = set()
    matrix: list[PairHealth] = []
    for device in config.devices:
        for harness in _STATUS:
            for account in config.accounts_on(device.name, harness):
                pair = (account, device.name)
                if pair in seen:
                    continue
                seen.add(pair)
                raw_status, raw_checked_at, raw_detail_obj = signins.get(pair, (None, None, ""))
                raw_detail = raw_detail_obj if isinstance(raw_detail_obj, str) else ""
                row_status: Status | None = raw_status if isinstance(raw_status, str) and raw_status in _STATUSES else None
                checked_at = epoch.cell(raw_checked_at)
                hold_state = holds.get(pair)
                held = hold_state is not None
                hold_reason = (
                    None if hold_state is None else _allow_hold_reason(hold_state.visible(account, device.name).reason)
                )
                effective_status, _ = shown_status(row_status, raw_detail, hold_reason)
                gh_only_row = row_status == "signed-out" and raw_detail in GH_FAILURES
                base_harness_status: Status | None = "ok" if gh_only_row else row_status
                base_harness_detail = "" if gh_only_row else raw_detail
                harness_hold_reason = (
                    None
                    if hold_state is None or hold_state.harness is None
                    else _allow_hold_reason(hold_state.harness.reason)
                )
                effective_harness_status, _ = shown_status(
                    base_harness_status, base_harness_detail, harness_hold_reason
                )
                if hold_state is not None and hold_state.gh is not None:
                    gh_status = hold_state.gh.reason if hold_state.gh.reason in GH_FAILURES else GH_NOT_LOGGED_IN
                elif pair in gh_statuses:
                    gh_status = gh_statuses[pair]
                elif gh_only_row:
                    gh_status = raw_detail
                else:
                    gh_status = GH_UNPROBED
                matrix.append(
                    PairHealth(
                        account=account,
                        device=device.name,
                        harness=harness,
                        status=effective_status,
                        harness_status=effective_harness_status,
                        gh_status=gh_status,
                        held=held,
                        hold_reason=hold_reason,
                        checked_at=checked_at,
                    )
                )
    return matrix


def _observe_probes(
    config: MachinesConfig,
    transport: ByteTransport,
    *,
    repo: str | None = None,
    extra_repos: Mapping[tuple[str, Harness], Mapping[str, str]] | None = None,
    sleep: Callable[[float], None] | None = None,
    devices: Collection[str] | None = None,
    harnesses: Collection[str] | None = None,
) -> list[Probe]:
    target_devices = [d for d in config.devices if d.enabled and (devices is None or d.name in devices)]
    target_harnesses = [h for h in _STATUS if harnesses is None or h in harnesses]
    pairs = [(device, harness) for device in target_devices for harness in target_harnesses]
    extras = extra_repos or {}
    with ThreadPoolExecutor(max_workers=max(len(pairs), 1)) as pool:
        probed = list(
            pool.map(
                lambda pair: _probe_with_retry(
                    transport,
                    config,
                    *pair,
                    repo=repo,
                    extra_gh_repos=tuple(extras.get((pair[0].name, pair[1]), {}).values()),
                    sleep=sleep,
                ),
                pairs,
            )
        )
    return [item for items in probed for item in items]


def observe_with_gh(
    config: MachinesConfig,
    transport: ByteTransport,
    now: float,
    *,
    repo: str | None = None,
    sleep: Callable[[float], None] | None = None,
    devices: Collection[str] | None = None,
    harnesses: Collection[str] | None = None,
) -> tuple[list[SignIn], dict[tuple[str, str], str]]:
    probes = _observe_probes(
        config, transport, repo=repo, sleep=sleep, devices=devices, harnesses=harnesses
    )
    gh = {(item.account, item.device): item.gh for item in probes}
    return judge(probes, now), gh


def observe(
    config: MachinesConfig,
    transport: ByteTransport,
    now: float,
    *,
    repo: str | None = None,
    sleep: Callable[[float], None] | None = None,
    devices: Collection[str] | None = None,
    harnesses: Collection[str] | None = None,
) -> list[SignIn]:
    rows, _ = observe_with_gh(
        config, transport, now, repo=repo, sleep=sleep, devices=devices, harnesses=harnesses
    )
    return rows


def run(
    connection: sqlite3.Connection,
    config: MachinesConfig,
    transport: ByteTransport,
    now: float,
    repo: str | None,
    *,
    deliberate: tuple[str, str] | None = None,
    sleep: Callable[[float], None] | None = None,
    devices: Collection[str] | None = None,
    harnesses: Collection[str] | None = None,
) -> list[SignIn]:
    extra_repos = _held_gh_repos(connection, config, _gh_owner(repo)) if repo is not None else {}
    probes = _observe_probes(
        config,
        transport,
        repo=repo,
        extra_repos=extra_repos,
        sleep=sleep,
        devices=devices,
        harnesses=harnesses,
    )
    rows = judge(probes, now)
    gh = {(item.account, item.device): item.gh for item in probes}
    gh_extra = {
        (item.account, item.device): entries
        for item in probes
        if item.gh_owners
        and (by_owner := extra_repos.get((item.device, item.harness)))
        and (entries := tuple((owner, verdict, by_owner[owner]) for owner, verdict in item.gh_owners if owner in by_owner))
    }
    write(
        connection,
        rows,
        config,
        repo,
        now,
        deliberate=deliberate,
        gh=gh,
        gh_extra=gh_extra or None,
        scoped=devices is not None or harnesses is not None,
    )
    return rows
