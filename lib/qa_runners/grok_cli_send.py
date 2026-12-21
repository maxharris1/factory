from __future__ import annotations

import math
import os
import re
import selectors
import stat
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from lib.qa_runners import Lane, Launched, LaunchFailed, RunnerOutage, uncertain_submission
from lib.qa_runners.grok_cli_lifecycle import (
    CLI_FORMAT_ARGS,
    SCHEMA_RUN_ID_KEY,
    _RUN_ID_PATTERN,
    _loads_strict_json,
    _terminate_process,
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
_HTTPS_URL_RE = re.compile(
    r"\Ahttps://[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
    r"(?:/[A-Za-z0-9._~/-]*)?\Z"
)
_MAX_URL_CHARS = 2048
_IO_CHUNK_BYTES = 8192
_BRIEF_SEPARATOR = "----- QA brief -----"
_FIXED_ENV: Mapping[str, str] = {"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
_ALLOWED_ENV = frozenset({*_FIXED_ENV, "HOME", "GROK_HOME", "GIT_CONFIG_NOSYSTEM", *APPROVED_GIT_CONFIG_VARS})
_HELP_OPTION_RE = re.compile(
    r"(?:-[A-Za-z0-9],[ \t]*)?--(?P<name>[a-z][a-z0-9-]*)"
    r"(?:[ =](?:<[^<>]*>|\[[^\[\]]*\]|[A-Z][A-Z0-9_-]*))?"
    r"(?:,[ \t]*-[A-Za-z0-9])?"
    r"(?:(?:\t|[ ]{2,})(?P<desc>.*))?"
)
_HELP_OPTIONS_HEADER_RE = re.compile(r"(?i)(?:(?:global|send|cloud send)[ \t]+)?(?:options|flags):")
_STDIN_LINK_RE = re.compile(
    r"(?i)(?:(?:^|[\s(,:])(?:'-'|\"-\"|`-`)|\b(?:pass|use|give|specify|or)\s+-)\s+(?:to\s+read|reads?|for|means)\s+"
    r"(?:(?:it|the\s+message|message)\s+)?(?:from\s+)?(?:stdin|standard\s+input)\b"
)
_DASH_TOKENS = frozenset({"-", "'-'", '"-"', "`-`"})
_PLAIN_DESCRIPTION_WORDS = frozenset(
    {
        *("a", "an", "the", "it", "or", "to", "for", "from", "means", "reads", "read"),
        *("use", "pass", "give", "specify", "set", "select", "choose", "run", "send", "cloud", "available"),
        *("message", "text", "prompt", "stdin", "standard", "input", "model", "effort", "speed", "format"),
        *("output", "reasoning", "level", "tier", "json"),
    }
)
_CLAP_TRAILER_RE = re.compile(r"\s*\[(?P<key>default|possible values): (?P<values>[^\[\]]*)\]\Z")
_CHOICE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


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
    choices: tuple[tuple[str, frozenset[str]], ...] = ()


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


def _validate_plan(plan: object, now: object) -> tuple[LaunchPlan, Lane, LaunchTarget, dict[str, str]]:
    if not isinstance(plan, LaunchPlan) or not isinstance(plan.lane, Lane):
        raise _fail("invalid-plan")
    lane = plan.lane
    for value in (lane.lane_id, lane.repo, lane.base_ref, lane.environment_name, plan.account, plan.branch):
        if not _header_value(value):
            raise _fail("invalid-plan")
    if not isinstance(lane.brief, str) or not lane.brief.strip():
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

    if type(now) not in (int, float) or not math.isfinite(now):
        raise _fail("invalid-now")
    if type(plan.observed_at) is not int or not (0 <= now - plan.observed_at <= DEFAULT_MAX_AGE_SECONDS):
        raise _fail("stale")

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
            lane.brief,
        )
    )
    payload = text.encode("utf-8", errors="replace")
    if payload.decode("utf-8") != text:
        raise _fail("assignment")
    if len(payload) > limit:
        raise _fail("assignment-size")
    return payload


def _argv(binary: str, model: str, params: Mapping[str, str]) -> tuple[str, ...]:
    argv = [binary, "cloud", "send", "--model", model]
    for name in ("effort", "speed"):
        if name in params:
            argv += [f"--{name}", params[name]]
    return (*argv, "--message", "-", *CLI_FORMAT_ARGS)


def build_send(plan: object, config: object, *, now: object) -> SendCommand:
    if not isinstance(config, GrokCliSendConfig):
        raise _fail("config")
    plan, lane, target, env = _validate_plan(plan, now)
    stdin = _assignment(plan, lane, config.max_message_bytes)

    measured = inspect_checkout(
        CheckoutSpec(plan.cwd, plan.trusted_base, plan.head, lane.environment_name),
        target,
        plan.environment_fingerprint,
    )
    if isinstance(measured, Refusal):
        raise _fail(measured.code)
    if measured != MeasuredCheckout(plan.cwd, plan.branch, plan.head, plan.trusted_base):
        raise _fail("checkout-drift")

    return SendCommand(
        argv=_argv(config.cli_binary, lane.model, dict(lane.model_params)),
        cwd=plan.cwd,
        env=env,
        stdin=stdin,
    )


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


def _run_send(command: SendCommand, config: GrokCliSendConfig) -> bytes:
    status, stdout = _run_bounded(command.argv, command.cwd, command.env, command.stdin, config)
    if status == "spawn":
        raise _fail("spawn")
    if status != "ok":
        raise _uncertain(status)
    return stdout


def _check_work_root(work_root: Path, cwd: Path) -> None:
    path = _clean_abs_path(work_root)
    if path is None or _paths_overlap(path, cwd):
        raise _fail("work-root")
    real: str | None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            real = os.path.realpath(path)
            real_st = os.stat(real)
        finally:
            os.close(fd)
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


def _is_plain_description(desc: str) -> bool:
    for token in desc.split():
        word = token.rstrip(",.") if token not in _DASH_TOKENS else ""
        if word and not (word.isascii() and word.isalpha() and word.lower() in _PLAIN_DESCRIPTION_WORDS):
            return False
    return True


def _split_description(desc: str) -> tuple[str, frozenset[str] | None] | None:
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
    return (desc, choices) if _is_plain_description(desc) else None


def _parse_send_help(text: str) -> SendCapabilities:
    descriptions: dict[str, list[str]] = {}
    in_options = True
    active: list[str] | None = None
    active_indent = 0
    for raw_line in text.split("\n"):
        line = raw_line.rstrip(" \t\r")
        stripped = line.lstrip(" \t")
        indent = len(line) - len(stripped)
        if not stripped:
            active = None
            continue
        if indent == 0 and not stripped.startswith("-"):
            active = None
            in_options = bool(_HELP_OPTIONS_HEADER_RE.fullmatch(stripped))
            continue
        if not in_options:
            continue
        match = _HELP_OPTION_RE.fullmatch(stripped)
        if match is None:
            if active is not None and indent > active_indent:
                active.append(stripped)
            else:
                active = None
            continue
        active = descriptions.setdefault(match.group("name"), [])
        active_indent = indent
        if match.group("desc"):
            active.append(match.group("desc"))

    supported: dict[str, str] = {}
    choices: dict[str, frozenset[str]] = {}
    for name, desc in descriptions.items():
        split = _split_description(" ".join(desc))
        if split is not None:
            supported[name] = split[0]
            if split[1] is not None:
                choices[name] = split[1]
    params = frozenset(SUPPORTED_CLI_PARAMS & supported.keys())
    return SendCapabilities(
        stdin_message=bool(_STDIN_LINK_RE.search(supported.get("message", ""))),
        long_model="model" in supported,
        long_format="format" in supported and CLI_FORMAT_ARGS[1] in choices.get("format", {CLI_FORMAT_ARGS[1]}),
        params=params,
        choices=tuple(sorted((name, choices[name]) for name in params & choices.keys())),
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
    return _parse_send_help(text)


def _require_private_delivery(caps: SendCapabilities, argv: tuple[str, ...]) -> None:
    requested = {argv[i][2:]: argv[i + 1] for i in range(len(argv) - 1) if argv[i] in ("--effort", "--speed")}
    choices = dict(caps.choices)
    if caps.probe_error is not None:
        raise _fail(f"probe-{caps.probe_error}")
    if not caps.stdin_message:
        raise _fail("private-delivery-unavailable")
    if (
        not (caps.long_model and caps.long_format)
        or not requested.keys() <= caps.params
        or any(value not in choices.get(name, {value}) for name, value in requested.items())
    ):
        raise _fail("send-flags-unavailable")


def _parse_send_reply(raw_stdout: bytes) -> Launched:
    text: str | None
    try:
        text = raw_stdout.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is None or not text.strip():
        raise _uncertain("malformed-reply")

    payload: object = None
    try:
        payload = _loads_strict_json(text)
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        raise _uncertain("malformed-reply")

    run_id = payload.get(SCHEMA_RUN_ID_KEY)
    url = payload.get("url")
    if not (
        isinstance(run_id, str)
        and ".." not in run_id
        and _RUN_ID_PATTERN.fullmatch(run_id)
        and isinstance(url, str)
        and len(url) <= _MAX_URL_CHARS
        and ".." not in url
        and _HTTPS_URL_RE.fullmatch(url)
    ):
        raise _uncertain("malformed-reply")
    return Launched(agent_id=run_id, url=url, adopted=False)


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

    def probe_send_capabilities(self, plan: object, *, now: object = None) -> SendCapabilities:
        command = build_send(plan, self._config, now=time.time() if now is None else now)
        return probe_send_capabilities(command, self._config)

    def send(self, plan: object, *, now: object = None) -> Launched:
        command = build_send(plan, self._config, now=time.time() if now is None else now)
        _check_work_root(Path(self._config.work_root), Path(command.cwd))
        _require_private_delivery(probe_send_capabilities(command, self._config), command.argv)
        raw_stdout = _run_send(command, self._config)
        return _parse_send_reply(raw_stdout)
