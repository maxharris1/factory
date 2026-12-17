from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from lib.factory_md import QaConfig
from lib.qa_capabilities import MEASURED
from lib.qa_observations import Observations, ProbeJob, read_observations
from lib.qa_runners import LaunchError, Runner, claude_cloud
from lib.qa_runners.claude_cloud import ClaudeCloudRunner
from lib.qa_runners.cursor_cloud import OBSERVATION_PREFIX, CursorCloudRunner, collect_cursor_observations
from lib.qa_trial_limits import TRIAL_PROVIDERS, StopReason, TrialTarget
from lib.qa_trial_profiles import (
    BoundProfile, Capabilities, ProfileRequest, ProfileVerdict, bind_profile, claude_receipt,
    cursor_receipt, environment_fingerprint, lane_for, qualify_attempt,
)
from lib.qa_trial_readiness import REQUIRED_BROWSER_SIGNALS, PairReadinessReport, assert_blinded_payload
from scripts.qa_trial_preflight import ArmObservation, HostedArms, _canonical

Collector = Callable[[Runner, str], Observations | None]
ReadChunk = Callable[[], bytes | None]


@dataclass(frozen=True)
class PairArm:
    runner: ClaudeCloudRunner | CursorCloudRunner
    request: ProfileRequest
    capabilities: Capabilities
    bound: BoundProfile
    environment_name: str
    work_root: Path
    lane_id: str
    collector: Collector


def cursor_collector(job: ProbeJob, qa: QaConfig) -> Collector:
    return lambda runner, agent: collect_cursor_observations(runner, agent, job, qa, browser=True)


def claude_collector(job: ProbeJob, qa: QaConfig, read_chunk_for: Callable[[str], ReadChunk]) -> Collector:
    @lru_cache(maxsize=1)
    def stream(agent: str) -> tuple[ReadChunk, bytearray]:
        return read_chunk_for(agent), bytearray()

    def collect(runner: Runner, agent: str) -> Observations | None:
        reader, pending = stream(agent)
        while chunk := reader():
            if len(pending) + len(chunk) > claude_cloud._MAX_OUTPUT_BYTES:
                raise ValueError("observation-stream-too-large")
            pending.extend(chunk)
            if read_observations(job, bytes(pending), qa, browser=True).complete:
                break
        if chunk == b"" and runner.status(agent) == "running":
            return None
        chunks = iter([bytes(pending) or None])
        obs = claude_cloud.collect_observations(runner, agent, job, qa, lambda: next(chunks, None), browser=True)
        if runner.status(agent) != "ended":
            raise LaunchError("Claude stop unconfirmed")
        return obs

    return collect


def arm_binding(arm: PairArm, target: TrialTarget) -> str:
    mapped = None
    if isinstance(arm.runner, ClaudeCloudRunner):
        mapped = arm.runner.config.environments.get(arm.environment_name.strip())
        if mapped is not None and not isinstance(mapped, str):
            raise ValueError("binding-mismatch:account-pool")
    data = (
        asdict(arm.bound), arm.environment_name, mapped, os.path.abspath(arm.work_root),
        os.path.realpath(arm.work_root), target.revision, target.manifest_digest,
    )
    return hashlib.sha256(_canonical(data).encode()).hexdigest()


@dataclass
class _Attempt:
    agent_id: str
    launched_at: float
    terminal: ArmObservation | None = None


class HostedPairArms(HostedArms):
    def __init__(
        self, arms: Mapping[str, PairArm], *, target: TrialTarget, readiness: PairReadinessReport,
        repo: str, clock: Callable[[], float] = time.time,
    ):
        if set(arms) != set(TRIAL_PROVIDERS):
            raise ValueError("expected one arm per trial provider")
        runners = {"claude-cloud": ClaudeCloudRunner, "cursor-cloud": CursorCloudRunner}
        for provider, arm in arms.items():
            if type(arm.runner) is not runners[provider] or arm.bound.provider != provider:
                raise ValueError("wrong provider")
        left, right = (arm.work_root.resolve() for arm in arms.values())
        if left.is_relative_to(right) or right.is_relative_to(left):
            raise ValueError("overlapping work roots")
        self._arms = dict(arms)
        self._bindings = {p: arm_binding(arm, target) for p, arm in arms.items()}
        self._target = target
        self._readiness = readiness
        self._repo = repo
        self._clock = clock
        self._payload: str | None = None
        self._remaining = set(arms)
        self._started: dict[str, _Attempt] = {}
        self.verdicts: dict[str, ProfileVerdict] = {}
        self.browser_ok: dict[str, bool] = {}

    def launch(self, provider: str, worst_case_cost: Decimal, payload: dict[str, object]) -> str:
        arm = self._arms[provider]
        try:
            self._remaining.remove(provider)
        except KeyError:
            raise ValueError("arm-already-attempted") from None
        if bind_profile(arm.request, arm.capabilities, self._readiness).profile != arm.bound:
            raise ValueError("binding-mismatch:profile")
        if environment_fingerprint(provider, arm.environment_name) != arm.bound.environment_fingerprint:
            raise ValueError("binding-mismatch:environment")
        if arm_binding(arm, self._target) != self._bindings[provider]:
            raise ValueError("binding-mismatch:arm")
        try:
            work = assert_blinded_payload(payload)
        except ValueError:
            raise ValueError("binding-mismatch:payload") from None
        revision = self._target.revision
        if (
            not self._readiness.live_qualified or self._readiness.revision != revision
            or work["revision"] != bytes.fromhex(revision).hex(":", 4)
            or work["fixture_digest"] != bytes.fromhex(self._readiness.fixture_digest or "").hex(":", 8)
        ):
            raise ValueError("binding-mismatch:target")
        canonical = _canonical(work)
        if self._payload is not None and self._payload != canonical:
            raise ValueError("binding-mismatch:payload")
        self._payload = canonical
        brief = (
            f'Run the blinded control. Emit browser and data JSON lines ending in {{"kind":"done"}}. '
            f'Prefix each chat record with {OBSERVATION_PREFIX}\n{canonical}'
        )
        lane = lane_for(arm.bound, lane_id=arm.lane_id, brief=brief, repo=self._repo,
                        base_ref=revision, environment_name=arm.environment_name)
        root = arm.work_root
        if root != arm.runner.config.work_root or root.is_symlink() or (
            root.exists() and (not root.is_dir() or any(root.iterdir()))
        ):
            raise ValueError("binding-mismatch:work-root")
        launched = arm.runner.launch(lane)
        if launched.adopted:
            raise LaunchError("existing session cannot serve a fresh trial")
        self._started[provider] = _Attempt(launched.agent_id, self._clock())
        return launched.agent_id

    def observe(self, provider: str, arm_id: str) -> ArmObservation:
        attempt = self._started[provider]
        if attempt.agent_id != arm_id:
            raise ValueError("binding-mismatch:arm-id")
        if attempt.terminal is not None:
            return attempt.terminal
        arm = self._arms[provider]
        runner = arm.runner
        if isinstance(runner, CursorCloudRunner) and runner.status(arm_id) == "running":
            return ArmObservation("running", 0, 0)
        obs = arm.collector(runner, arm_id)
        if obs is None:
            return ArmObservation("running", 0, 0)
        if isinstance(runner, CursorCloudRunner):
            try:
                receipt = cursor_receipt(runner._agent(arm_id), arm_id, self._clock())
            except LaunchError:
                receipt = None
        else:
            receipt = claude_receipt(runner.describe(arm_id), arm_id, self._clock())
        verdict = qualify_attempt(arm.bound, arm_id, attempt.launched_at, obs.complete, [receipt], now=self._clock())
        self.verdicts[provider] = verdict
        self.browser_ok[provider] = bool(obs.browser) and all(
            isinstance(instrumentation := report.get("instrumentation"), Mapping)
            and all(instrumentation.get(signal) == MEASURED for signal in REQUIRED_BROWSER_SIGNALS)
            for report in obs.browser
        )
        valid = obs.complete and verdict.platform_attributed and self.browser_ok[provider]
        result = len(_canonical({"kind": "done"}).encode()) if obs.complete else 0
        bundle = len(_canonical(obs.data + obs.browser).encode())
        attempt.terminal = ArmObservation("returned" if valid else "bad_evidence", result, bundle)
        return attempt.terminal

    def request_stop(self, reservation_id: str, provider: str, arm_id: str | None, reason: StopReason) -> None:
        if arm_id is not None:
            self._arms[provider].runner.stop(arm_id)

    def confirm_stopped(self, reservation_id: str, provider: str, arm_id: str | None) -> bool:
        try:
            return arm_id is not None and self._arms[provider].runner.status(arm_id) == "ended"
        except Exception:
            return False
