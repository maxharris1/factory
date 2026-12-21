from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from lib.qa_runners import Lane, LaunchFailed
from lib.qa_runners.grok_cli_lifecycle import CLI_FORMAT_ARGS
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

__all__ = ["GrokCliSendConfig", "SendCommand", "build_send"]

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_BRIEF_SEPARATOR = "----- QA brief -----"
_FIXED_ENV: Mapping[str, str] = {"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
_ALLOWED_ENV = frozenset({*_FIXED_ENV, "HOME", "GROK_HOME", "GIT_CONFIG_NOSYSTEM", *APPROVED_GIT_CONFIG_VARS})


def _fail(code: str) -> LaunchFailed:
    return LaunchFailed(f"grok-send-{code}")


@dataclass(frozen=True)
class GrokCliSendConfig:
    cli_binary: str
    max_message_bytes: int = 262144

    def __post_init__(self) -> None:
        binary = self.cli_binary
        if not (
            isinstance(binary, str)
            and os.path.isabs(binary)
            and not any(ch in binary for ch in ("\x00", "\n", "\r"))
            and type(self.max_message_bytes) is int
            and self.max_message_bytes > 0
        ):
            raise _fail("config")


@dataclass(frozen=True)
class SendCommand:
    argv: tuple[str, ...]
    cwd: str
    env: Mapping[str, str]
    stdin: bytes = field(repr=False)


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
