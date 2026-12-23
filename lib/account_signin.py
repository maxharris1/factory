from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from lib import harnesses
from lib.account_doctor import ACCOUNT_TOKEN_VARIABLES, TOKEN_AUTH, Harness, SignIn, harness_status
from lib.harness_env import account_home_env, account_unset
from lib.harnesses import SignInFlow
from lib.remote import _UNTRACE, _login


@dataclass(frozen=True)
class Prompt:
    url: str
    code: str | None


End = Literal["exit", "expired", "cancelled", "unrecognized-output"]
GROUP_MARKER = b"ORCH-SIGNIN-PGID "
GROUP_LINE_BYTES = len(GROUP_MARKER) + 12
PGID = re.compile(re.escape(GROUP_MARKER) + rb"([0-9]{1,10})\r?\n")
KILL_GRACE_SECONDS = 3


@dataclass(frozen=True)
class Outcome:
    result: Literal["ok", "mismatch", "failed", "expired", "cancelled"]
    error: str | None
    doctor: str | None


@dataclass(frozen=True)
class _Allow:
    url: re.Pattern[str]
    code: re.Pattern[str] | None


def _specs() -> dict[str, harnesses.SignInSpec]:
    specs: dict[str, harnesses.SignInSpec] = {}
    for driver in harnesses.all_drivers():
        spec = harnesses.signin_spec_for(driver.name)
        if spec is not None:
            specs[driver.name] = spec
    return specs


_SPECS = _specs()
_ALLOW: dict[Harness, _Allow] = {
    name: _Allow(re.compile(spec.url_pattern), None if spec.code_pattern is None else re.compile(spec.code_pattern))
    for name, spec in _SPECS.items()
}
_FLOW: dict[str, SignInFlow] = {name: spec.flow for name, spec in _SPECS.items()}
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|.)", re.DOTALL)
_CALLBACK_MAX_BYTES = 2048
_CALLBACK_ALLOWED = re.compile(r"^[!-~]{1,2048}$")


def signin_flow(harness: str) -> SignInFlow:
    spec = harnesses.signin_spec_for(harness)
    if spec is not None:
        return spec.flow
    return _FLOW[harness]


def parse_output(harness: Harness, output: bytes) -> Prompt | None:
    allow = _ALLOW[harness]
    tokens = _ESCAPE.sub(" ", output.decode("utf-8", errors="replace")).split()
    url = next(
        (token for token in tokens if allow.url.fullmatch(token) and ".." not in urlsplit(token).path),
        None,
    )
    code = None if allow.code is None else next((token for token in tokens if allow.code.fullmatch(token)), None)
    if url is None or (allow.code is not None and code is None):
        return None
    return Prompt(url, code)


def callback_port(url: str) -> int | None:
    """Return the localhost redirect_uri port declared in an OAuth authorize URL, or None."""
    try:
        query = parse_qs(urlsplit(url).query)
    except ValueError:
        return None
    for raw in query.get("redirect_uri", ()):
        try:
            parts = urlsplit(raw)
            port = parts.port
        except ValueError:
            continue
        if (
            parts.scheme == "http"
            and parts.hostname in ("127.0.0.1", "localhost")
            and parts.username is None
            and parts.password is None
            and port is not None
            and 1024 <= port <= 65535
        ):
            return port
    return None


def validate_callback_url(raw: bytes, expected_port: int | None = None) -> str | None:
    """Strictly validate a user-pasted localhost OAuth callback URL."""
    if len(raw) > _CALLBACK_MAX_BYTES:
        return None
    try:
        text = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if not text or _CALLBACK_ALLOWED.fullmatch(text) is None or "#" in text:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme != "http"
        or parts.hostname not in ("127.0.0.1", "localhost")
        or parts.username is not None
        or parts.password is not None
        or port is None
        or not (1024 <= port <= 65535)
    ):
        return None
    if expected_port is not None and port != expected_port:
        return None
    return text


def callback_script(url: str) -> str:
    """Invoke a validated localhost OAuth callback URL on the target device."""
    validated = validate_callback_url(url.encode("ascii"))
    if validated is None:
        raise ValueError("invalid localhost callback URL")
    inner = f"{_UNTRACE}curl -fsS --max-time 15 -- {shlex.quote(validated)} >/dev/null 2>&1"
    return _login(inner, "orch-signin-callback", ())


def judge(new: SignIn, before: Mapping[str, SignIn], after: Mapping[str, SignIn]) -> Outcome:
    shared = new.fingerprint is not None and any(row.fingerprint == new.fingerprint for row in after.values())
    if shared or new.status == "mismatch":
        return Outcome("mismatch", "shared-identity", new.status)
    if disturbed(before, after):
        return Outcome("mismatch", "disturbed-account", new.status)
    if new.status == "ok" and new.auth_method != "oauth_token":
        return Outcome("ok", None, new.status)
    if new.auth_method == "oauth_token" or new.detail == TOKEN_AUTH:
        return Outcome("failed", "token-auth", new.status)
    return Outcome("failed", "unreachable" if new.status == "unreachable" else "signed-out", new.status)


def settle(end: End, outcome: Outcome) -> Outcome:
    if end == "exit" or outcome.result == "mismatch":
        return outcome
    if end in ("expired", "cancelled"):
        return Outcome(end, None, outcome.doctor)
    return Outcome("failed", end, outcome.doctor)


def disturbed(before: Mapping[str, SignIn], after: Mapping[str, SignIn]) -> list[str]:
    return sorted(account for account, row in before.items()
                  if harness_status(row) == "ok" and not _unchanged(row, after.get(account)))


def _unchanged(row: SignIn, later: SignIn | None) -> bool:
    if later is None:
        return False
    if later.status == "unreachable":
        return True
    return (harness_status(later), later.fingerprint) == (harness_status(row), row.fingerprint)


_TOKENS = " ".join(ACCOUNT_TOKEN_VARIABLES)
_LOGIN: dict[Harness, str] = {name: spec.login_command for name, spec in _SPECS.items()}
_LOGOUT: dict[Harness, str] = {name: spec.logout_command for name, spec in _SPECS.items()}


def login_script(harness: Harness, home: str | None) -> str:
    group = "printf '\\nORCH-SIGNIN-PGID %s\\n' \"$(ps -o pgid= -p $$ | tr -d ' ')\"; "
    return _account_cli(harness, home, _LOGIN[harness], "orch-accounts-login", group)


def logout_script(harness: Harness, home: str | None) -> str:
    return _account_cli(harness, home, f"{_LOGOUT[harness]} </dev/null >/dev/null 2>&1", "orch-accounts-logout")


def kill_script(pgid: int) -> str:
    if pgid < 2:
        raise ValueError("no process group to kill")
    group = f"-{pgid}"
    inner = (f"{_UNTRACE}kill -TERM -- {group} 2>/dev/null; i=0; "
             f"while [ $i -lt {KILL_GRACE_SECONDS} ] && kill -0 -- {group} 2>/dev/null; do sleep 1; i=$((i+1)); done; "
             f"kill -KILL -- {group} 2>/dev/null; exit 0")
    return _login(inner, "orch-signin-kill", ())


def first_process_group(output: bytes) -> int | None:
    at = output.find(GROUP_MARKER)
    found = None if at < 0 else PGID.match(output, at)
    return None if found is None or int(found[1]) < 2 else int(found[1])


def _account_cli(harness: Harness, home: str | None, command: str, name: str, before: str = "") -> str:
    home_env = account_home_env(harness, home) if home is not None else {}
    assigns = " ".join(f"{key}={shlex.quote(val)}" for key, val in sorted(home_env.items()))
    extra_unset: list[str] = []
    if home is not None:
        extra_unset.extend(account_unset(harness, home))
    else:
        driver = harnesses.find(harness)
        isolation = None if driver is None else driver.account_isolation()
        if isolation is not None:
            extra_unset.append(isolation.home)
            extra_unset.extend(isolation.tokens)
        if driver is not None:
            extra_unset.extend(driver.dropped_account_env())
    dedup = list(dict.fromkeys([
        *ACCOUNT_TOKEN_VARIABLES,
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        *(var for var in extra_unset if var not in home_env),
    ]))
    unset_list = " ".join(dedup)
    exec_part = f"exec env {assigns} {command}" if assigns else f"exec {command}"
    inner = f"{_UNTRACE}{before}unset {unset_list}; {exec_part}"
    return _login(inner, name, ())
