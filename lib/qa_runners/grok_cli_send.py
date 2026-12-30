from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import selectors
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path

from lib.qa_runners import (
    Lane, Launched, LaunchFailed, RunnerOutage, keeping_uncertain, submission_uncertain, uncertain_submission,
)
from lib.qa_runners.grok_cli_accounts import ProfileKey, measure_profile
from lib.qa_runners.grok_cli_contract import (
    AbsenceDecision,
    ContractDecision,
    ListingObservation,
    listing_proves_absence,
)
from lib.qa_runners.grok_cli_lifecycle import (
    CLI_COMMANDS,
    CLI_CURSOR_FLAG,
    CLI_FORMAT_ARGS,
    CLI_HELP_ARGS,
    MAX_STATE_BYTES,
    SCHEMA_ACCOUNT_KEY,
    SCHEMA_LIST_NEXT_CURSOR_KEY,
    SCHEMA_LIST_RUNS_KEY,
    SCHEMA_RUN_ID_KEY,
    _RUN_ID_PATTERN,
    _STATE_FLAGS,
    BoundRun,
    RequestedProfile,
    _close_state_fd,
    _decode_json_bytes,
    _locked_run_file,
    _lstat_regular,
    _open_dir_nofollow,
    _parse_cloud_help,
    _read_state_bytes,
    _terminate_process,
    _thread_lock_for,
    _write_state_bytes,
    assess_capability,
)
from lib.qa_runners.grok_cli_plan import (
    _API_KEY_OVERRIDE_RE,
    _AUTO_SEGMENTS,
    _GROK_PIN_RE,
    _PARAM_VALUE_RE,
    APPROVED_GIT_CONFIG_VARS,
    PROVIDER,
    SUPPORTED_CLI_PARAMS,
    CheckoutSpec,
    ChildProfile,
    LaunchPlan,
    LaunchTarget,
    MeasuredCheckout,
    Refusal,
    _clean_abs_path,
    _is_encodable_str,
    _paths_overlap,
    _resolve_approved_git_config,
    _target_issue,
    _valid_branch,
    _validate_isolated_dir,
    inspect_checkout,
)
from lib.qa_trial_profiles import environment_fingerprint
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS

__all__ = [
    "GrokCliSendConfig",
    "GrokCliSender",
    "SendCapabilities",
    "SendCommand",
    "build_send",
    "probe_send_capabilities",
]

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9_.-]+")
_HTTPS_URL_RE = re.compile(
    r"\Ahttps://[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
    r"(?:/[A-Za-z0-9._~/-]*)?\Z"
)
_MAX_URL_CHARS = 2048
_IO_CHUNK_BYTES = 8192
_MAX_RECONCILE_PAGES = 5
_MAX_RECONCILE_ITEMS = 200
_SUBMITTING_KEYS = frozenset({"binding", "state"})
_LAUNCHED_KEYS = frozenset({"binding", "state", "agent_id", "url"})
_OWNER_KEYS = frozenset({"login_digest", "home", "grok_home"})
_LIST_PAGE_KEYS = frozenset({SCHEMA_LIST_RUNS_KEY, SCHEMA_LIST_NEXT_CURSOR_KEY})
_BRIEF_SEPARATOR = "----- QA brief -----"
_FIXED_ENV: Mapping[str, str] = {"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
_ALLOWED_ENV = frozenset({*_FIXED_ENV, "HOME", "GROK_HOME", "GIT_CONFIG_NOSYSTEM", *APPROVED_GIT_CONFIG_VARS})
_HELP_OPTION_RE = re.compile(
    r"(?:-[A-Za-z0-9],[ \t]*)?--(?P<name>[a-z][a-z0-9-]*)"
    r"(?:[ =](?P<arg><[^<>]*>|\[[^\[\]]*\]|[A-Z][A-Z0-9_-]*))?"
    r"(?:,[ \t]*-[A-Za-z0-9])?"
    r"(?:(?:\t|[ ]{2,})(?P<desc>.*))?"
)
_HELP_LONG_FLAG_RE = re.compile(r"(?:-[A-Za-z0-9],[ \t]*)?(?=--)")
_HELP_OPTIONS_HEADER_RE = re.compile(r"(?i)(?:(?:global|send|cloud send)[ \t]+)?(?:options|flags):")
_STDIN_DESCRIPTION_RE = re.compile(
    r"(?i)(?:(?:the\s+)?(?:message|prompt)(?:\s+text)?(?:[.,;]\s*|\s+))?"
    r"(?:(?:or|use|pass|give|specify)\s+)?(?:-|'-'|\"-\"|`-`)\s+(?:to\s+read|reads?|for|means)\s+"
    r"(?:(?:it|the\s+message|message)\s+)?(?:from\s+)?(?:stdin|standard\s+input)\.?"
)
_STDIN_FLAG_DESCRIPTION_RE = re.compile(
    r"(?i)reads?\s+(?:the\s+)?(?:message|prompt)(?:\s+text)?\s+from\s+(?:stdin|standard\s+input)\.?"
)
_FLAG_DESCRIPTION_RE = re.compile(
    r"(?i)(?:(?:(?:set|select|choose|use)\s+(?:the\s+)?)?(?:(?:output|reasoning|response|speed|effort)\s+)?"
    r"(?:model|effort|speed|format|level|tier)(?:\s+to\s+(?:run|use|request))?|available)(?:\s+for\s+cloud\s+send)?\.?"
)
_CLAP_TRAILER_RE = re.compile(r"\s*\[(?P<key>default|possible values): (?P<values>[^\[\]]*)\]\Z")
_CHOICE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_NO_CONTRACT = object()


def _fail(code: str) -> LaunchFailed:
    return LaunchFailed(f"grok-send-{code}")


def _uncertain(code: str) -> RunnerOutage:
    return uncertain_submission(RunnerOutage(f"grok-send-{code}"))


@dataclass(frozen=True)
class GrokCliSendConfig:
    cli_binary: str
    max_message_bytes: int = 262144
    timeout_seconds: float = 30.0
    max_output_bytes: int = 65536
    work_root: Path | str = field(kw_only=True)

    def __post_init__(self) -> None:
        binary = self.cli_binary
        if not (
            _is_encodable_str(binary)
            and os.path.isabs(binary)
            and not any(ch in binary for ch in ("\x00", "\n", "\r"))
            and type(self.max_message_bytes) is int
            and self.max_message_bytes > 0
            and type(self.timeout_seconds) in (int, float)
            and math.isfinite(self.timeout_seconds)
            and self.timeout_seconds > 0
            and type(self.max_output_bytes) is int
            and self.max_output_bytes > 0
        ):
            raise _fail("config")
        work_root = _clean_abs_path(self.work_root)
        if work_root is None:
            raise _fail("config")
        object.__setattr__(self, "work_root", work_root)


@dataclass(frozen=True)
class SendCommand:
    argv: tuple[str, ...]
    cwd: str
    env: Mapping[str, str]
    stdin: bytes = field(repr=False)


@dataclass(frozen=True)
class SendCapabilities:
    stdin_message: bool
    long_model: bool
    long_format: bool
    params: frozenset[str] = frozenset()
    probe_error: str | None = None
    stdin_flag: bool = False


def _header_value(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _single_line(value: object) -> bool:
    return _is_encodable_str(value) and not any(ch in value for ch in ("\x00", "\n", "\r"))


def _validate_env(raw: object, cwd: Path) -> dict[str, str]:
    if not isinstance(raw, tuple):
        raise _fail("env")
    env: dict[str, str] = {}
    for pair in raw:
        if not (isinstance(pair, tuple) and len(pair) == 2 and all(_single_line(item) for item in pair)):
            raise _fail("env")
        name, value = pair
        if not name or name in env or "=" in name:
            raise _fail("env")
        if _API_KEY_OVERRIDE_RE.search(name):
            raise _fail("api-key-override")
        env[name] = value
    if not env.keys() <= _ALLOWED_ENV or any(env.get(name) != value for name, value in _FIXED_ENV.items()):
        raise _fail("env")
    if env.get("GIT_CONFIG_NOSYSTEM") != (None if "GIT_CONFIG_SYSTEM" in env else "1"):
        raise _fail("env")
    for name in ("HOME", "GROK_HOME"):
        isolated = _validate_isolated_dir(env.get(name), name)
        if isinstance(isolated, Refusal) or str(isolated) != env[name] or _paths_overlap(isolated, cwd):
            raise _fail("profile-not-isolated")
    for name in APPROVED_GIT_CONFIG_VARS & env.keys():
        if _resolve_approved_git_config(name, Path(env[name]), env[name], cwd) != env[name]:
            raise _fail("env")
    return env


def _check_age(plan: LaunchPlan, now: object) -> None:
    if type(now) not in (int, float) or not math.isfinite(now):
        raise _fail("invalid-now")
    if type(plan.observed_at) is not int or not (0 <= now - plan.observed_at <= DEFAULT_MAX_AGE_SECONDS):
        raise _fail("stale")


def _check_new_send(plan: LaunchPlan, now: object) -> None:
    when = time.time() if now is None else now
    _check_age(plan, when)
    cutoff = plan.spend_start_before
    if cutoff is not None and (type(cutoff) is not int or when >= cutoff):
        raise _fail("spend-unprotected")


def _validate_plan(plan: object, now: object) -> tuple[LaunchPlan, Lane, LaunchTarget, dict[str, str]]:
    if not isinstance(plan, LaunchPlan) or not isinstance(plan.lane, Lane):
        raise _fail("invalid-plan")
    lane = plan.lane
    for value in (lane.lane_id, lane.repo, lane.base_ref, lane.environment_name, plan.account, plan.branch):
        if not _header_value(value):
            raise _fail("invalid-plan")
    briefs = (lane.brief,) if lane.smaller_brief is None else (lane.brief, lane.smaller_brief)
    if not all(isinstance(brief, str) and brief.strip() for brief in briefs):
        raise _fail("invalid-plan")
    cwd = _clean_abs_path(plan.cwd)
    if cwd is None or str(cwd.resolve(strict=False)) != plan.cwd:
        raise _fail("invalid-plan")
    if not _valid_branch(plan.branch) or plan.branch in {"main", "master", lane.base_ref.removeprefix("refs/heads/")}:
        raise _fail("invalid-plan")

    model = lane.model
    if not isinstance(model, str) or not _GROK_PIN_RE.fullmatch(model):
        raise _fail("model")
    if set(re.split(r"[^a-z0-9]+", model)) & (_AUTO_SEGMENTS | {"unknown"}):
        raise _fail("model")

    params: dict[str, str] = {}
    if not isinstance(lane.model_params, tuple):
        raise _fail("model-params")
    for pair in lane.model_params:
        if not (isinstance(pair, tuple) and len(pair) == 2):
            raise _fail("model-params")
        name, value = pair
        if name not in SUPPORTED_CLI_PARAMS or name in params:
            raise _fail("model-params")
        if not isinstance(value, str) or not _PARAM_VALUE_RE.fullmatch(value):
            raise _fail("model-params")
        params[name] = value

    for sha in (plan.head, plan.trusted_base):
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise _fail("invalid-plan")
    if lane.commits != tuple(dict.fromkeys((plan.head, plan.trusted_base))):
        raise _fail("commits")
    if environment_fingerprint(PROVIDER, lane.environment_name) != plan.environment_fingerprint:
        raise _fail("environment-mismatch")

    _check_age(plan, now)

    target = LaunchTarget(
        lane_id=lane.lane_id,
        brief=lane.brief,
        repo=lane.repo,
        base_ref=lane.base_ref,
        account=plan.account,
        environment_name=lane.environment_name,
        approved=frozenset({model}),
    )
    if _target_issue(target) is not None:
        raise _fail("invalid-plan")
    return plan, lane, target, _validate_env(plan.env, cwd)


def _assignment(plan: LaunchPlan, lane: Lane, limit: int) -> bytes:
    payload = _encoded_assignment(plan, lane, lane.brief)
    if len(payload) > limit and lane.smaller_brief is not None:
        payload = _encoded_assignment(plan, lane, lane.smaller_brief)
    if len(payload) > limit:
        raise _fail("assignment-size")
    return payload


def _encoded_assignment(plan: LaunchPlan, lane: Lane, brief: str) -> bytes:
    kind = "base" if plan.head == plan.trusted_base else "head"
    text = "\n".join(
        (
            f"lane: {lane.lane_id}",
            f"repo: {lane.repo}",
            f"environment: {lane.environment_name}",
            f"branch: {plan.branch}",
            f"kind: {kind}",
            f"tested commit: {plan.head}",
            f"trusted base: {plan.trusted_base}",
            "Before any other step, run `git rev-parse HEAD` in the checkout and stop unless it prints the tested commit.",
            "Never push, upload a branch, transfer a session or continue another session.",
            _BRIEF_SEPARATOR,
            brief,
        )
    )
    payload = text.encode("utf-8", errors="replace")
    if payload.decode("utf-8") != text:
        raise _fail("assignment")
    return payload


def _argv(binary: str, model: str, params: Mapping[str, str], stdin_flag: bool) -> tuple[str, ...]:
    argv = [binary, "cloud", "send", "--model", model]
    for name in ("effort", "speed"):
        if name in params:
            argv += [f"--{name}", params[name]]
    delivery = ("--stdin",) if stdin_flag else ("--message", "-")
    return (*argv, *delivery, *CLI_FORMAT_ARGS)


def _check_contract(contract: object, plan: object) -> None:
    matrix = contract.matrix if type(contract) is ContractDecision and contract.status == "compatible" else None
    lane = plan.lane if isinstance(plan, LaunchPlan) and isinstance(plan.lane, Lane) else None
    pairs = lane.model_params if lane is not None and isinstance(lane.model_params, tuple) else ()
    flags = {
        f"--{pair[0]}"
        for pair in pairs
        if isinstance(pair, tuple) and len(pair) == 2 and isinstance(pair[0], str) and pair[0] in SUPPORTED_CLI_PARAMS
    }
    if not (
        matrix is not None
        and "--stdin" in matrix.send_flags
        and "--stdin" not in matrix.send_value_flags
        and flags <= matrix.send_value_flags
    ):
        raise _fail("contract-unverified")


def build_send(
    plan: object, config: object, *, now: object, stdin_flag: bool = False,
    approved_profile: ChildProfile | None = None,
) -> SendCommand:
    if not isinstance(config, GrokCliSendConfig):
        raise _fail("config")
    plan, lane, target, env = _validate_plan(plan, now)
    stdin = _assignment(plan, lane, config.max_message_bytes)

    measured = inspect_checkout(
        CheckoutSpec(plan.cwd, plan.trusted_base, plan.head, lane.environment_name),
        target,
        plan.environment_fingerprint, profile=approved_profile, environ=env,
    )
    if isinstance(measured, Refusal):
        raise _fail(measured.code)
    if measured != MeasuredCheckout(plan.cwd, plan.branch, plan.head, plan.trusted_base):
        raise _fail("checkout-drift")

    return SendCommand(
        argv=_argv(config.cli_binary, lane.model, dict(lane.model_params), stdin_flag),
        cwd=plan.cwd,
        env=env,
        stdin=stdin,
    )


def read_monitor_run(command: SendCommand, config: GrokCliSendConfig) -> bytes:
    """Bounded read of one personal CLI run. No sends or credential overrides."""
    argv = command.argv
    if (len(argv) != 6 or argv[:3] != (config.cli_binary, "cloud", "get")
            or not re.fullmatch(r"bc-[a-z0-9-]+", argv[3]) or argv[4:] != ("--format", "json")
            or command.stdin):
        raise _fail("invalid-command")
    result, raw = _run_bounded(argv, command.cwd, command.env, b"", config)
    if result != "ok":
        raise _fail(result)
    return raw


def _run_bounded(
    argv: tuple[str, ...], cwd: str, env: Mapping[str, str], stdin: bytes, config: GrokCliSendConfig
) -> tuple[str, bytes]:
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            close_fds=True,
            start_new_session=True,
        )
    except OSError:
        proc = None
    if proc is None:
        return "spawn", b""

    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    stdout_buf, stderr_buf = bytearray(), bytearray()
    cap = config.max_output_bytes
    deadline = time.monotonic() + config.timeout_seconds
    view = memoryview(stdin)
    written = 0
    stdin_broken = oversize = timed_out = False

    selector = selectors.DefaultSelector()
    try:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(pipe.fileno(), False)
        if len(view) > 0:
            selector.register(proc.stdin, selectors.EVENT_WRITE, data="stdin")
        else:
            proc.stdin.close()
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
                if key.data == "stdin":
                    try:
                        chunk_written = os.write(key.fd, view[written : written + _IO_CHUNK_BYTES])
                    except BlockingIOError:
                        continue
                    except OSError:
                        stdin_broken = True
                        selector.unregister(key.fileobj)
                        proc.stdin.close()
                        continue
                    if chunk_written <= 0:
                        stdin_broken = True
                        selector.unregister(key.fileobj)
                        proc.stdin.close()
                        continue
                    written += chunk_written
                    if written >= len(view):
                        selector.unregister(key.fileobj)
                        proc.stdin.close()
                else:
                    buf: bytearray = key.data
                    read_limit = min(_IO_CHUNK_BYTES, cap + 1 - (len(stdout_buf) + len(stderr_buf)))
                    try:
                        chunk = os.read(key.fd, max(1, read_limit))
                    except BlockingIOError:
                        continue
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
        view.release()
        selector.close()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass

    if timed_out:
        return "timeout", b""
    if oversize:
        return "oversize", b""
    if proc.returncode != 0:
        return "cli-failed", b""
    if stdin_broken or written != len(stdin):
        return "stdin-failed", b""
    return "ok", bytes(stdout_buf)


@contextmanager
def _open_lanes(work_root: Path, cwd: Path | None, *, create: bool = True) -> Iterator[int]:
    path = _clean_abs_path(work_root)
    if path is None or (cwd is not None and _paths_overlap(path, cwd)):
        raise _fail("work-root")
    with ExitStack() as dirs:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            dirs.callback(_close_state_fd, fd)
            st = os.fstat(fd)
            real = os.path.realpath(path)
            real_st = os.stat(real)
        except OSError:
            real = None
        if not (
            real == str(path)
            and (st.st_dev, st.st_ino) == (real_st.st_dev, real_st.st_ino)
            and stat.S_ISDIR(st.st_mode)
            and st.st_uid == os.geteuid()
            and stat.S_IMODE(st.st_mode) == 0o700
        ):
            raise _fail("work-root")
        lanes = _open_dir_nofollow("lanes", dir_fd=fd, create=create)
        if lanes is None:
            raise _fail("work-root")
        dirs.callback(_close_state_fd, lanes)
        yield lanes


def _split_description(name: str, desc: str) -> tuple[str, frozenset[str] | None] | None:
    choices = None
    while match := _CLAP_TRAILER_RE.search(desc):
        values = match.group("values").split(", ")
        if not all(_CHOICE_RE.fullmatch(value) for value in values):
            return None
        if match.group("key") == "possible values":
            if choices is not None:
                return None
            choices = frozenset(values)
        desc = desc[: match.start()]
    if name == "model" and desc == "Model for the cloud agent, or omit it to let the backend pick one":
        return desc, choices
    grammar = {"message": _STDIN_DESCRIPTION_RE, "stdin": _STDIN_FLAG_DESCRIPTION_RE}.get(name, _FLAG_DESCRIPTION_RE)
    return (desc, choices) if not desc or grammar.fullmatch(desc) else None


def _requested_params(argv: tuple[str, ...]) -> dict[str, str]:
    return {argv[i][2:]: argv[i + 1] for i in range(len(argv) - 1) if argv[i] in ("--effort", "--speed")}


def _row_columns(line: str, stripped: str) -> set[tuple[str, int]]:
    """Columns a row shares with its siblings: its indent (legacy help) or its long flag (clap help)."""
    start = len(line) - len(stripped)
    indent = len(line[:start].expandtabs())
    flag = _HELP_LONG_FLAG_RE.match(stripped)
    # A short-only row still leaves room for "-x, " before the long-flag column.
    long_column = len(line[: start + flag.end()].expandtabs()) if flag else indent + 4
    return {("indent", indent), ("long", long_column)}


def _parse_send_help(text: str, requested: Mapping[str, str]) -> SendCapabilities:
    descriptions: dict[str, list[str]] = {}
    takes_value: set[str] = set()
    in_options = False
    active: list[str] | None = None
    active_indent = 0
    columns: set[tuple[str, int]] = set()
    for raw_line in text.split("\n"):
        line = raw_line.rstrip(" \t\r")
        stripped = line.lstrip(" \t")
        if not stripped:
            continue
        indent = len(line[: len(line) - len(stripped)].expandtabs())
        if indent == 0 and not stripped.startswith("-"):
            active = None
            columns = set()
            in_options = bool(_HELP_OPTIONS_HEADER_RE.fullmatch(stripped))
            continue
        if not in_options:
            continue
        row_columns = _row_columns(line, stripped)
        columns = columns or row_columns
        match = _HELP_OPTION_RE.fullmatch(stripped)
        if indent > max(column for _, column in columns) or (
            match is None and active is not None and indent > active_indent
        ):
            if active is not None:
                active.append(stripped)
            continue
        if match is None and stripped.startswith("-"):
            active = None
            continue
        columns &= row_columns
        if match is None or not columns:
            return SendCapabilities(False, False, False)
        active = descriptions.setdefault(match.group("name"), [])
        active_indent = indent
        if match.group("arg"):
            takes_value.add(match.group("name"))
        if match.group("desc"):
            active.append(match.group("desc"))

    supported: dict[str, str] = {}
    stdin_flag = False
    wanted = {"format": CLI_FORMAT_ARGS[1], **requested}
    for name, desc in descriptions.items():
        split = _split_description(name, " ".join(desc))
        if split is None:
            continue
        description, choices = split
        if name == "stdin":
            stdin_flag = bool(description) and choices is None and name not in takes_value
        if choices is None or name not in wanted or wanted[name] in choices:
            supported[name] = description
    return SendCapabilities(
        stdin_message=bool(supported.get("message")),
        long_model="model" in supported,
        long_format="format" in supported,
        params=frozenset(SUPPORTED_CLI_PARAMS & supported.keys()),
        stdin_flag=stdin_flag,
    )


def probe_send_capabilities(command: SendCommand, config: GrokCliSendConfig) -> SendCapabilities:
    if not isinstance(config, GrokCliSendConfig) or not isinstance(command, SendCommand):
        raise _fail("config")
    status, raw_stdout = _run_bounded(
        (config.cli_binary, "cloud", "send", "--help"), command.cwd, command.env, b"", config
    )
    if status != "ok":
        return SendCapabilities(False, False, False, probe_error=status)
    try:
        text = raw_stdout.decode("utf-8")
    except UnicodeDecodeError:
        text = ""
    if not text.strip():
        return SendCapabilities(False, False, False, probe_error="malformed")
    return _parse_send_help(text, _requested_params(command.argv))


def _require_private_delivery(caps: SendCapabilities, argv: tuple[str, ...]) -> None:
    if caps.probe_error is not None:
        raise _fail(f"probe-{caps.probe_error}")
    if not (caps.stdin_flag if "--stdin" in argv else caps.stdin_message):
        raise _fail("private-delivery-unavailable")
    if not (caps.long_model and caps.long_format and _requested_params(argv).keys() <= caps.params):
        raise _fail("send-flags-unavailable")


def _valid_run_id(value: object) -> bool:
    return type(value) is str and ".." not in value and bool(_RUN_ID_PATTERN.fullmatch(value))


def _launched(
    run_id: object, url: object, *, adopted: bool, error_code: str | None = None
) -> Launched:
    if not (
        _valid_run_id(run_id)
        and isinstance(url, str)
        and len(url) <= _MAX_URL_CHARS
        and ".." not in url
        and _HTTPS_URL_RE.fullmatch(url)
    ):
        raise _uncertain(error_code or ("receipt-unreadable" if adopted else "malformed-reply"))
    assert isinstance(run_id, str)
    return Launched(agent_id=run_id, url=url, adopted=adopted)


def _receipt_stem(lane_id: str) -> str:
    return hashlib.sha256(lane_id.encode()).hexdigest()[:24]


def _binding(plan: LaunchPlan) -> dict[str, object]:
    return {
        "lane_id": plan.lane.lane_id,
        "provider": PROVIDER,
        "account": plan.account,
        "environment_fingerprint": plan.environment_fingerprint,
        "repo": plan.lane.repo,
        "branch": plan.branch,
        "head": plan.head,
        "trusted_base": plan.trusted_base,
        "model": plan.lane.model,
        "model_params": [list(pair) for pair in plan.lane.model_params],
    }


@dataclass(frozen=True, repr=False)
class SendOwner:
    """The login and profile directories behind a submission. An account label can outlive both."""

    login_digest: str
    profile: ProfileKey


def _measure_owner(env: Mapping[str, str], login_digest: str | None) -> SendOwner | None:
    if login_digest is None:
        return None
    key = measure_profile(ChildProfile(env["HOME"], env["GROK_HOME"]))
    if not isinstance(key, ProfileKey):
        raise _fail("profile-not-isolated")
    return SendOwner(login_digest, key)


def _directory_pair(value: object) -> tuple[int, int] | None:
    if type(value) is not list or len(value) != 2 or not all(type(part) is int for part in value):
        return None
    return value[0], value[1]


def _decode_owner(raw: object) -> SendOwner | None:
    if type(raw) is not dict or raw.keys() != _OWNER_KEYS or type(raw["login_digest"]) is not str:
        return None
    home, grok_home = _directory_pair(raw["home"]), _directory_pair(raw["grok_home"])
    if home is None or grok_home is None:
        return None
    return SendOwner(raw["login_digest"], ProfileKey(home, grok_home))


def _parse_receipt(
    raw: bytes, expected_binding: dict[str, object] | None = None
) -> tuple[str, Launched | None]:
    if len(raw) > MAX_STATE_BYTES:
        raise _uncertain("receipt-unreadable")
    receipt = _decode_json_bytes(raw)
    if type(receipt) is not dict or type(receipt.get("binding")) is not dict:
        raise _uncertain("receipt-unreadable")
    if expected_binding is not None and receipt["binding"] != expected_binding:
        raise _fail("receipt-binding-mismatch")
    if "owner" in receipt and _decode_owner(receipt["owner"]) is None:
        raise _uncertain("receipt-unreadable")
    keys = receipt.keys() - {"owner"}
    state = receipt.get("state")
    if state == "submitting":
        if keys != _SUBMITTING_KEYS:
            raise _uncertain("receipt-unreadable")
        return "submitting", None
    extra = keys - _LAUNCHED_KEYS
    if (
        state == "launched"
        and _LAUNCHED_KEYS <= receipt.keys()
        and (not extra or (extra == {"reconciled"} and receipt["reconciled"] is True))
    ):
        return "launched", _launched(receipt.get("agent_id"), receipt.get("url"), adopted=True)
    raise _uncertain("receipt-unreadable")


def _read_optional_state(lanes: int, name: str) -> bytes | None:
    raw: bytes | None = None
    unreadable = False
    try:
        raw = _read_state_bytes(lanes, name)
    except RunnerOutage:
        unreadable = True
    if unreadable:
        raise _uncertain("receipt-unreadable")
    return raw


def _check_optional_regular(lanes: int, name: str) -> None:
    unreadable = False
    try:
        _lstat_regular(lanes, name)
    except RunnerOutage:
        unreadable = True
    if unreadable:
        raise _uncertain("receipt-unreadable")


def _load_receipt(lanes: int, stem: str) -> dict[str, object] | None:
    raw = _read_optional_state(lanes, f"{stem}.pending") or _read_optional_state(lanes, f"{stem}.json")
    if raw is None:
        return None
    _parse_receipt(raw)
    receipt = _decode_json_bytes(raw)
    assert isinstance(receipt, dict)
    return receipt


def _read_receipt(lanes: int, stem: str, binding: dict[str, object]) -> tuple[str, Launched | None]:
    pending_raw = _read_optional_state(lanes, f"{stem}.pending")
    if pending_raw is not None:
        state, _launched = _parse_receipt(pending_raw, binding)
        if state != "submitting":
            raise _uncertain("receipt-unreadable")
        _check_optional_regular(lanes, f"{stem}.json")
        return "submitting", None
    raw = _read_optional_state(lanes, f"{stem}.json")
    return ("absent", None) if raw is None else _parse_receipt(raw, binding)


def _receipt_bytes(
    binding: dict[str, object],
    launched: Launched | None = None,
    *,
    owner: SendOwner | None = None,
    reconciled: bool = False,
) -> bytes:
    receipt: dict[str, object] = {"binding": binding, "state": "submitting"}
    if owner is not None:
        receipt["owner"] = {
            "login_digest": owner.login_digest, "home": owner.profile.home, "grok_home": owner.profile.grok_home,
        }
    if launched is not None:
        receipt.update(state="launched", agent_id=launched.agent_id, url=launched.url)
        if reconciled:
            receipt["reconciled"] = True
    raw = json.dumps(receipt, separators=(",", ":")).encode()
    if len(raw) > MAX_STATE_BYTES:
        raise _fail("receipt-oversize")
    return raw


def _write_receipt(
    lanes: int,
    stem: str,
    binding: dict[str, object],
    launched: Launched | None = None,
    *,
    owner: SendOwner | None = None,
    reconciled: bool = False,
) -> None:
    raw = _receipt_bytes(binding, launched, owner=owner, reconciled=reconciled)
    _write_state_bytes(lanes, stem, f"{stem}.json", raw)


@contextmanager
def _locked_lanes_dir(lanes: int) -> Iterator[None]:
    lock: threading.Lock | None = None
    try:
        lock = _thread_lock_for(lanes, "")
    except (OSError, LaunchFailed, RunnerOutage):
        lock = None
    if lock is None:
        raise _uncertain("receipt-write")
    with lock:
        acquired = True
        try:
            fcntl.flock(lanes, fcntl.LOCK_EX)
        except OSError:
            acquired = False
        if not acquired:
            raise _uncertain("receipt-write")
        try:
            yield
        finally:
            with suppress(OSError):
                fcntl.flock(lanes, fcntl.LOCK_UN)


def _rollback_pending(lanes: int, pending_name: str, name: str) -> None:
    with suppress(OSError, LaunchFailed, RunnerOutage):
        if _lstat_regular(lanes, pending_name) and _lstat_regular(lanes, name):
            os.replace(pending_name, name, src_dir_fd=lanes, dst_dir_fd=lanes)
            with suppress(OSError):
                os.fsync(lanes)


def _write_all(fd: int, raw: bytes) -> bool:
    view = memoryview(raw)
    offset = 0
    while offset < len(view):
        written = os.write(fd, view[offset:])
        if not written:
            return False
        offset += written
    return True


def _create_recovery_file(lanes: int, file_name: str, raw: bytes) -> bool:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _STATE_FLAGS
    fd: int | None = None
    created = False
    try:
        fd = os.open(file_name, flags, 0o600, dir_fd=lanes)
        created = True
        os.fchmod(fd, 0o600)
        if not _write_all(fd, raw):
            with suppress(OSError):
                os.unlink(file_name, dir_fd=lanes)
            return False
        with suppress(OSError):
            os.fsync(fd)
        return True
    except OSError:
        if created:
            with suppress(OSError):
                os.unlink(file_name, dir_fd=lanes)
        return False
    finally:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)


def _write_recovery_atomic(
    lanes: int, stem: str, target_name: str, raw: bytes, *, must_exist: bool
) -> bool:
    tmp = f".{stem}.{secrets.token_hex(8)}.tmp"
    try:
        if _lstat_regular(lanes, target_name) != must_exist:
            return False
        if not _create_recovery_file(lanes, tmp, raw):
            return False
        if _lstat_regular(lanes, target_name) == must_exist:
            os.replace(tmp, target_name, src_dir_fd=lanes, dst_dir_fd=lanes)
            with suppress(OSError):
                os.fsync(lanes)
            return True
        with suppress(OSError):
            os.unlink(tmp, dir_fd=lanes)
        return False
    except (OSError, LaunchFailed, RunnerOutage):
        with suppress(OSError):
            os.unlink(tmp, dir_fd=lanes)
        return False


def _write_recovery_pending_direct(lanes: int, pending_name: str, raw: bytes) -> bool:
    try:
        if _lstat_regular(lanes, pending_name):
            return False
    except (OSError, LaunchFailed, RunnerOutage):
        return False
    if not _create_recovery_file(lanes, pending_name, raw):
        return False
    with suppress(OSError):
        os.fsync(lanes)
    return True


def _write_recovery_in_place(lanes: int, name: str, raw: bytes) -> bool:
    fd: int | None = None
    try:
        if not _lstat_regular(lanes, name):
            return False
        fd = os.open(name, os.O_WRONLY | _STATE_FLAGS, dir_fd=lanes)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        with suppress(OSError):
            os.fchmod(fd, 0o600)
        if not _write_all(fd, raw):
            return False
        os.ftruncate(fd, len(raw))
        with suppress(OSError):
            os.fsync(fd)
    except (OSError, LaunchFailed, RunnerOutage):
        return False
    finally:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
    with suppress(OSError):
        os.fsync(lanes)
    return True


def _recover_post_unlink_sync_failure(
    lanes: int, stem: str, pending_name: str, name: str, submitting_raw: bytes
) -> None:
    if _write_recovery_atomic(lanes, stem, pending_name, submitting_raw, must_exist=False):
        return
    if _write_recovery_pending_direct(lanes, pending_name, submitting_raw):
        return
    if _write_recovery_atomic(lanes, stem, name, submitting_raw, must_exist=True):
        return
    _write_recovery_in_place(lanes, name, submitting_raw)


def _commit_receipt(
    lanes: int,
    stem: str,
    binding: dict[str, object],
    launched: Launched,
    *,
    owner: SendOwner | None = None,
    reconciled: bool = False,
) -> None:
    name = f"{stem}.json"
    pending_name = f"{stem}.pending"
    submitting_raw: bytes | None = None
    launched_raw: bytes | None = None
    try:
        submitting_raw = _receipt_bytes(binding, owner=owner)
        launched_raw = _receipt_bytes(binding, launched, owner=owner, reconciled=reconciled)
    except Exception:
        submitting_raw = None
    if submitting_raw is None or launched_raw is None:
        raise _uncertain("receipt-write")

    with _locked_lanes_dir(lanes):
        bound_ids = _bound_sibling_agent_ids(lanes, stem)
        if launched.agent_id in bound_ids:
            raise _uncertain("reconcile-not-listed" if reconciled else "agent-already-bound")

        pending_written = True
        try:
            _write_state_bytes(lanes, stem, pending_name, submitting_raw)
        except Exception:
            pending_written = False
        if not pending_written:
            current: bytes | None = None
            with suppress(Exception):
                current = _read_state_bytes(lanes, name)
            if current == submitting_raw:
                with suppress(OSError):
                    os.unlink(pending_name, dir_fd=lanes)
            raise _uncertain("receipt-write")

        replaced_and_synced = True
        try:
            _write_state_bytes(lanes, stem, name, launched_raw)
        except Exception:
            replaced_and_synced = False
        if not replaced_and_synced:
            current = None
            with suppress(Exception):
                current = _read_state_bytes(lanes, name)
            if current == submitting_raw:
                with suppress(OSError):
                    os.unlink(pending_name, dir_fd=lanes)
            else:
                _rollback_pending(lanes, pending_name, name)
            raise _uncertain("receipt-write")

        unlinked = False
        synced_unlink = True
        try:
            os.unlink(pending_name, dir_fd=lanes)
            unlinked = True
            os.fsync(lanes)
        except OSError:
            synced_unlink = False
        if not synced_unlink:
            if not unlinked:
                _rollback_pending(lanes, pending_name, name)
            else:
                _recover_post_unlink_sync_failure(lanes, stem, pending_name, name, submitting_raw)
            raise _uncertain("receipt-write")


def _run_send(command: SendCommand, config: GrokCliSendConfig, lanes: int, name: str) -> Launched:
    crashed = False
    status, stdout = "", b""
    try:
        status, stdout = _run_bounded(command.argv, command.cwd, command.env, command.stdin, config)
    except Exception:
        crashed = True
    if crashed:
        raise _uncertain("crash")
    if status == "spawn":
        cleaned = True
        try:
            os.unlink(name, dir_fd=lanes)
        except OSError:
            cleaned = False
        if not cleaned:
            raise _fail("receipt-cleanup")
        raise _fail("spawn")
    if status != "ok":
        raise _uncertain(status)
    launched: Launched | None = None
    try:
        reply = _decode_json_bytes(stdout)
        if not isinstance(reply, dict):
            raise _uncertain("malformed-reply")
        launched = _launched(reply.get(SCHEMA_RUN_ID_KEY), reply.get("url"), adopted=False)
    except RunnerOutage as exc:
        if submission_uncertain(exc):
            raise
    except Exception:
        pass
    if launched is None:
        raise _uncertain("crash")
    return launched


def _record_matches(record: dict[str, object], expected: Mapping[str, str]) -> bool:
    return all(type(record.get(key)) is str and record[key] == value for key, value in expected.items())


def _valid_binding_value(key: str, value: object) -> bool:
    pattern = {"head": _SHA_RE, "repo": _REPO_RE}.get(key)
    return isinstance(value, str) and _header_value(value) and (pattern is None or bool(pattern.fullmatch(value)))


def _not_ruled_out(record: dict[str, object], expected: Mapping[str, str]) -> bool:
    """Only a valid field that differs rules a run out. A missing field does not, and an invalid one is malformed."""
    if not all(_valid_binding_value(key, record[key]) for key in expected if key in record):
        raise _uncertain("reconcile-list-malformed")
    return all(record.get(key, value) == value for key, value in expected.items())


def _own_binding(plan: LaunchPlan) -> dict[str, str]:
    return {
        SCHEMA_ACCOUNT_KEY: plan.account,
        "lane_id": plan.lane.lane_id,
        "environment": plan.lane.environment_name,
        "head": plan.head,
        "repo": plan.lane.repo,
    }


def _run_reconcile_cmd(
    argv: tuple[str, ...], command: SendCommand, config: GrokCliSendConfig, phase: str
) -> object:
    crashed = False
    status, stdout = "", b""
    try:
        status, stdout = _run_bounded(argv, command.cwd, command.env, b"", config)
    except Exception:
        crashed = True
    if crashed:
        raise _uncertain(f"reconcile-{phase}-crash")
    if status != "ok":
        raise _uncertain(f"reconcile-{phase}-{status}")
    return _decode_json_bytes(stdout)


def _list_matching_runs(
    command: SendCommand,
    expected: Mapping[str, str],
    config: GrokCliSendConfig,
    is_match: Callable[[dict[str, object], Mapping[str, str]], bool] = _record_matches,
) -> list[dict[str, object]]:
    matches: list[dict[str, object]] = []
    seen_by_id: dict[str, str] = {}
    duplicate_ids: set[str] = set()
    conflicting = False
    cursor: str | None = None
    seen_cursors: set[str] = set()
    pages = total_items = 0
    while True:
        argv = (config.cli_binary, *CLI_COMMANDS["list"], *CLI_FORMAT_ARGS)
        if cursor is not None:
            argv = (*argv, CLI_CURSOR_FLAG, cursor)
        payload = _run_reconcile_cmd(argv, command, config, "list")
        pages += 1
        if type(payload) is not dict or payload.keys() != _LIST_PAGE_KEYS:
            raise _uncertain("reconcile-list-malformed")
        runs = payload[SCHEMA_LIST_RUNS_KEY]
        next_cursor = payload[SCHEMA_LIST_NEXT_CURSOR_KEY]
        if type(runs) is not list or (
            next_cursor is not None
            and not (
                type(next_cursor) is str
                and bool(next_cursor.strip())
                and not next_cursor.startswith("-")
                and _single_line(next_cursor)
                and next_cursor not in seen_cursors
            )
        ):
            raise _uncertain("reconcile-list-malformed")
        for item in runs:
            total_items += 1
            if total_items > _MAX_RECONCILE_ITEMS:
                raise _uncertain("reconcile-list-truncated")
            if type(item) is not dict or not _valid_run_id(item.get(SCHEMA_RUN_ID_KEY)):
                raise _uncertain("reconcile-list-malformed")
            run_id = item[SCHEMA_RUN_ID_KEY]
            assert isinstance(run_id, str)
            canonical = json.dumps(item, sort_keys=True, separators=(",", ":"))
            prior = seen_by_id.get(run_id)
            if prior is None:
                seen_by_id[run_id] = canonical
            else:
                duplicate_ids.add(run_id)
                if canonical != prior:
                    conflicting = True
            if is_match(item, expected):
                matches.append(item)
        if next_cursor is None:
            if conflicting or any(item[SCHEMA_RUN_ID_KEY] in duplicate_ids for item in matches):
                raise _uncertain("reconcile-ambiguous")
            return matches
        if pages >= _MAX_RECONCILE_PAGES:
            raise _uncertain("reconcile-list-truncated")
        cursor = next_cursor
        seen_cursors.add(cursor)


def _prove_own_absence(
    command: SendCommand, plan: LaunchPlan, contract: object, config: GrokCliSendConfig
) -> AbsenceDecision:
    if _list_matching_runs(command, _own_binding(plan), config, _not_ruled_out):
        raise _uncertain("duplicate-listed")
    absence = listing_proves_absence(contract, ListingObservation(truncated=False, paged=True, exhausted=True))
    if not absence.proves_absence:
        raise _fail("absence-unproved")
    return absence


def _read_sibling_receipt(lanes: int, entry: str) -> tuple[str, Launched | None] | None:
    raw: bytes | None = None
    unreadable = False
    try:
        raw = _read_state_bytes(lanes, entry)
    except (LaunchFailed, RunnerOutage):
        unreadable = True
    if unreadable:
        raise _uncertain("receipt-unreadable")
    return None if raw is None else _parse_receipt(raw)


def _bound_sibling_agent_ids(lanes: int, own_stem: str) -> set[str]:
    entries: list[str] | None = None
    try:
        entries = sorted(os.listdir(lanes))
    except OSError:
        entries = None
    if entries is None:
        raise _uncertain("receipt-unreadable")
    own_json = f"{own_stem}.json"
    own_pending = f"{own_stem}.pending"
    for entry in entries:
        if entry == own_pending or entry.startswith(".") or not entry.endswith(".pending"):
            continue
        parsed = _read_sibling_receipt(lanes, entry)
        if parsed is not None and parsed[0] != "submitting":
            raise _uncertain("receipt-unreadable")
    bound: set[str] = set()
    for entry in entries:
        if entry == own_json or entry.startswith(".") or not entry.endswith(".json"):
            continue
        parsed = _read_sibling_receipt(lanes, entry)
        if parsed is None:
            continue
        state, launched = parsed
        if state == "launched" and launched is not None:
            bound.add(launched.agent_id)
    return bound


def _verify_get_match(
    command: SendCommand,
    match: dict[str, object],
    expected: Mapping[str, str],
    config: GrokCliSendConfig,
) -> Launched:
    run_id = match[SCHEMA_RUN_ID_KEY]
    assert isinstance(run_id, str)
    argv = (config.cli_binary, *CLI_COMMANDS["get"], run_id, *CLI_FORMAT_ARGS)
    payload = _run_reconcile_cmd(argv, command, config, "get")
    if type(payload) is not dict or not _valid_run_id(payload.get(SCHEMA_RUN_ID_KEY)):
        raise _uncertain("reconcile-get-malformed")
    if payload[SCHEMA_RUN_ID_KEY] != run_id or not _record_matches(payload, expected):
        raise _uncertain("reconcile-get-mismatch")
    launched = _launched(run_id, payload.get("url"), adopted=True, error_code="reconcile-get-malformed")
    if "url" in match and match["url"] is not None and match["url"] != launched.url:
        raise _uncertain("reconcile-get-mismatch")
    return launched


@dataclass(frozen=True, repr=False)
class SavedRun:
    """A lane's receipt. ``launched`` is None while its submission is unresolved."""

    lane: Lane
    account: str
    launched: Launched | None


@dataclass(frozen=True, repr=False)
class SentRun:
    """What a completed receipt says was submitted. ``owner`` is None on a receipt that predates it."""

    bound: BoundRun
    owner: SendOwner | None


def _sent_run(receipt: dict[str, object], agent_id: str) -> SentRun:
    binding = receipt["binding"]
    assert isinstance(binding, dict)
    params = dict(binding["model_params"])
    requested = RequestedProfile(model=binding["model"], effort=params.get("effort"))
    return SentRun(BoundRun(agent_id, agent_id, binding["account"], requested), _decode_owner(receipt.get("owner")))


class GrokCliSender:
    def __init__(self, config: GrokCliSendConfig) -> None:
        if not isinstance(config, GrokCliSendConfig):
            raise _fail("config")
        self._config = config

    @property
    def config(self) -> GrokCliSendConfig:
        return self._config

    def __repr__(self) -> str:
        return f"GrokCliSender(config={self._config!r})"

    def saved_account(self, lane_id: str) -> str | None:
        """Return the account on the lane's readable receipt, or None, without creating or locking anything.

        It is a hint for planning. ``send`` and ``reconcile`` reread the receipt and check its whole binding.
        """
        try:
            stem = _receipt_stem(lane_id)
            with _open_lanes(Path(self._config.work_root), None, create=False) as lanes:
                receipt = _load_receipt(lanes, stem)
        except (LaunchFailed, RunnerOutage, UnicodeEncodeError):
            return None
        binding = None if receipt is None else receipt["binding"]
        account = binding.get("account") if isinstance(binding, dict) else None
        return account if type(account) is str else None

    def sent_run(self, agent_id: str) -> SentRun | None:
        """Return what the receipts say about ``agent_id``, or None without one. A conflicting or damaged one raises."""
        named = 0
        receipts: list[dict[str, object]] = []
        try:
            with _open_lanes(Path(self._config.work_root), None, create=False) as lanes:
                for entry in os.listdir(lanes):
                    if entry.startswith(".") or not entry.endswith(".json"):
                        continue
                    with suppress(LaunchFailed, RunnerOutage):
                        raw = _decode_json_bytes(_read_optional_state(lanes, entry) or b"")
                        if type(raw) is not dict or raw.get("agent_id") != agent_id:
                            continue
                        named += 1
                        receipt = _load_receipt(lanes, entry.removesuffix(".json"))
                        if receipt is not None and receipt.get("agent_id") == agent_id:
                            receipts.append(receipt)
        except (LaunchFailed, RunnerOutage, OSError):
            return None
        try:
            found = {_sent_run(receipt, agent_id) for receipt in receipts}
        except (KeyError, TypeError, ValueError):
            raise _fail("receipt-binding-mismatch") from None
        if len(found) > 1 or named != len(receipts):
            raise _fail("receipt-binding-mismatch")
        return found.pop() if found else None

    def may_have_sent(self, lane_id: str) -> bool:
        """Report whether the lane has a receipt, readable or not, without creating or locking anything."""
        path = Path(self._config.work_root) / "lanes" / _receipt_stem(lane_id)
        for suffix in (".pending", ".json"):
            try:
                os.lstat(path.with_suffix(suffix))
            except FileNotFoundError:
                continue
            except OSError:
                pass
            return True
        return False

    def saved_run(self, lane: Lane) -> SavedRun | None:
        """Read the lane's receipt without any live policy, or return None when nothing was submitted.

        ``SavedRun.lane`` carries the submitted model. A receipt that is unreadable, or bound to another repo,
        environment or commits, raises an uncertain outage.
        """
        if not self.may_have_sent(lane.lane_id):
            return None
        stem = _receipt_stem(lane.lane_id)
        with (
            keeping_uncertain(True),
            _open_lanes(Path(self._config.work_root), None, create=False) as lanes,
            _locked_run_file(lanes, f"{stem}.lock"),
        ):
            receipt = _load_receipt(lanes, stem)
            if receipt is None:
                return None
            binding = receipt["binding"]
            assert isinstance(binding, dict)
            expected = {
                "lane_id": lane.lane_id, "provider": PROVIDER, "repo": lane.repo,
                "environment_fingerprint": environment_fingerprint(PROVIDER, lane.environment_name),
            }
            if (
                any(binding.get(key) != value for key, value in expected.items())
                or tuple(dict.fromkeys((binding.get("head"), binding.get("trusted_base")))) != lane.commits
            ):
                raise _fail("receipt-binding-mismatch")
            _, launched = _read_receipt(lanes, stem, binding)
            model, account = binding.get("model"), binding.get("account")
            if type(model) is not str or type(account) is not str:
                raise _fail("receipt-unreadable")
            params = tuple((name, value) for name, value in binding["model_params"])
            return SavedRun(replace(lane, model=model, model_params=params), account, launched)

    def saved_launch(self, plan: LaunchPlan) -> Launched | None:
        """Read a completed launch receipt whose full binding matches ``plan``, without creating files."""
        if type(plan) is not LaunchPlan or type(plan.lane) is not Lane or type(plan.lane.lane_id) is not str:
            raise _fail("invalid-plan")
        if not plan.lane.lane_id.strip() or not self.may_have_sent(plan.lane.lane_id):
            return None
        stem = _receipt_stem(plan.lane.lane_id)
        with (
            keeping_uncertain(True),
            _open_lanes(Path(self._config.work_root), None, create=False) as lanes,
            _locked_run_file(lanes, f"{stem}.lock"),
        ):
            _, launched = _read_receipt(lanes, stem, _binding(plan))
            return launched

    def probe_send_capabilities(self, plan: object, *, now: object = None) -> SendCapabilities:
        command = build_send(plan, self._config, now=time.time() if now is None else now)
        return probe_send_capabilities(command, self._config)

    def probe_stop_command(self, plan: object, *, now: object = None) -> tuple[str, ...] | None:
        """Return the unattended stop command the executable offers in this launch's own environment, or None.

        It is the command ``GrokCliLifecycle`` would pick from the same help. It reads help only and stops nothing.
        """
        command = build_send(plan, self._config, now=time.time() if now is None else now)
        status, raw = _run_bounded(
            (self._config.cli_binary, *CLI_HELP_ARGS), command.cwd, command.env, b"", self._config
        )
        if status != "ok":
            return None
        assessment = assess_capability(_parse_cloud_help(raw.decode("utf-8", errors="replace")))
        return assessment.stop_command if assessment.unattended_capable else None

    @contextmanager
    def _lane_session(
        self, plan: object, now: object, *, stdin_flag: bool = False
    ) -> Iterator[tuple[LaunchPlan, SendCommand, int, str, str, dict[str, object]]]:
        command = build_send(plan, self._config, now=time.time() if now is None else now, stdin_flag=stdin_flag)
        assert isinstance(plan, LaunchPlan)
        stem = _receipt_stem(plan.lane.lane_id)
        name = f"{stem}.json"
        with (
            _open_lanes(Path(self._config.work_root), Path(command.cwd)) as lanes,
            _locked_run_file(lanes, f"{stem}.lock"),
        ):
            yield plan, command, lanes, stem, name, _binding(plan)

    def send(
        self,
        plan: object,
        *,
        contract: object = _NO_CONTRACT,
        now: object = None,
        login_digest: str | None = None,
        revision_gate: Callable[[AbsenceDecision], None] | None = None,
        submission_gate: Callable[[], None] | None = None,
    ) -> Launched:
        """Send once per lane receipt.

        Both gates run after the live probe and the submitting receipt, and before the CLI send. They refuse by
        raising ``LaunchFailed``. ``revision_gate`` also needs a complete listing without this binding.
        ``login_digest`` puts the login and its profile directories on the receipt, for ``reconcile`` to compare.
        """
        stdin_flag = contract is not _NO_CONTRACT or revision_gate is not None
        if stdin_flag:
            _check_contract(contract, plan)
        with self._lane_session(plan, now, stdin_flag=stdin_flag) as (validated, command, lanes, stem, name, binding):
            state, adopted = _read_receipt(lanes, stem, binding)
            if state == "submitting":
                raise _uncertain("submission-unresolved")
            if adopted is not None:
                return adopted
            _check_new_send(validated, now)
            _require_private_delivery(probe_send_capabilities(command, self._config), command.argv)
            absence = (
                None if revision_gate is None else _prove_own_absence(command, validated, contract, self._config)
            )
            _check_new_send(validated, now)
            owner = _measure_owner(command.env, login_digest)
            _write_receipt(lanes, stem, binding, owner=owner)
            try:
                if revision_gate is not None and absence is not None:
                    revision_gate(absence)
                if submission_gate is not None:
                    submission_gate()
                _check_new_send(validated, now)
            except LaunchFailed:
                # The receipt is ours and no submission was attempted.
                try:
                    os.unlink(name, dir_fd=lanes)
                except OSError:
                    raise _fail("receipt-cleanup") from None
                raise
            launched = _run_send(command, self._config, lanes, name)
            _commit_receipt(lanes, stem, binding, launched, owner=owner)
            return launched

    def reconcile(
        self, plan: object, *, now: object = None, login_digest: str | None = None,
        login_gate: Callable[[], None] | None = None,
    ) -> Launched:
        """Look up a lost reply, only under the login and profile directories that the receipt names.

        ``login_gate`` raises unless ``login_digest`` is still the trusted login. It runs before the lookup and
        again before the result is saved.
        """
        with self._lane_session(plan, now) as (validated, command, lanes, stem, _name, binding):
            state, adopted = _read_receipt(lanes, stem, binding)
            if state == "absent":
                raise _fail("nothing-to-reconcile")
            if adopted is not None:
                return adopted
            receipt = _load_receipt(lanes, stem)
            owner = None if receipt is None else _decode_owner(receipt.get("owner"))

            def check_owner() -> None:
                if login_gate is not None:
                    login_gate()
                if _measure_owner(command.env, login_digest) != owner:
                    raise _fail("receipt-binding-mismatch")

            check_owner()
            expected = _own_binding(validated)
            matches = _list_matching_runs(command, expected, self._config)
            with _locked_lanes_dir(lanes):
                bound_ids = _bound_sibling_agent_ids(lanes, stem)
            candidates = [item for item in matches if item[SCHEMA_RUN_ID_KEY] not in bound_ids]
            if not candidates:
                raise _uncertain("reconcile-not-listed")
            if len(candidates) > 1:
                raise _uncertain("reconcile-ambiguous")
            launched = _verify_get_match(command, candidates[0], expected, self._config)
            check_owner()
            _commit_receipt(lanes, stem, binding, launched, owner=owner, reconciled=True)
            return launched
