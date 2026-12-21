from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from lib.qa_runners import Lane, LaunchFailed
from lib.qa_runners.grok_cli_lifecycle import CLI_FORMAT_ARGS
from lib.qa_runners.grok_cli_plan import (
    _API_KEY_OVERRIDE_RE,
    _AUTO_SEGMENTS,
    _GROK_PIN_RE,
    _PARAM_VALUE_RE,
    PROVIDER,
    SUPPORTED_CLI_PARAMS,
    CheckoutSpec,
    LaunchPlan,
    LaunchTarget,
    MeasuredCheckout,
    Refusal,
    inspect_checkout,
)
from lib.qa_trial_profiles import environment_fingerprint
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS

__all__ = ["GrokCliSendConfig", "SendCommand", "build_send"]

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_BRIEF_SEPARATOR = "----- QA brief -----"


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
    return isinstance(value, str) and bool(value) and value.isprintable()


def _validate_plan(plan: object, now: object) -> tuple[LaunchPlan, Lane, dict[str, str]]:
    if not isinstance(plan, LaunchPlan) or not isinstance(plan.lane, Lane):
        raise _fail("invalid-plan")
    lane = plan.lane
    for value in (lane.lane_id, lane.repo, lane.base_ref, lane.environment_name, plan.account, plan.cwd, plan.branch):
        if not _header_value(value):
            raise _fail("invalid-plan")
    if not isinstance(lane.brief, str) or not lane.brief.strip():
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

    if not isinstance(plan.env, tuple):
        raise _fail("env")
    env: dict[str, str] = {}
    for pair in plan.env:
        if not (isinstance(pair, tuple) and len(pair) == 2 and all(isinstance(item, str) for item in pair)):
            raise _fail("env")
        name, value = pair
        if not name or name in env or any(ch in name for ch in ("=", "\x00")) or "\x00" in value:
            raise _fail("env")
        if _API_KEY_OVERRIDE_RE.search(name):
            raise _fail("api-key-override")
        env[name] = value
    return plan, lane, env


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
    plan, lane, env = _validate_plan(plan, now)
    stdin = _assignment(plan, lane, config.max_message_bytes)

    measured = inspect_checkout(
        CheckoutSpec(plan.cwd, plan.trusted_base, plan.head, lane.environment_name),
        LaunchTarget(
            lane_id=lane.lane_id,
            brief=lane.brief,
            repo=lane.repo,
            base_ref=lane.base_ref,
            account=plan.account,
            environment_name=lane.environment_name,
            approved=frozenset({lane.model}),
        ),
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
