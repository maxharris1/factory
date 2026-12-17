from __future__ import annotations

import hashlib
import os
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from lib.factory_md import QaConfig
from lib.qa_capabilities import MEASURED
from lib.qa_observations import Observations, ProbeJob, read_observations
from lib.qa_runners import LaunchError, Runner, claude_cloud
from lib.qa_runners.claude_cloud import ClaudeCloudRunner
from lib.qa_runners.cursor_cloud import OBSERVATION_PREFIX, CursorCloudRunner, collect_cursor_observations
from lib.qa_trial_limits import TRIAL_PROVIDERS, MeterObservation, StopReason, TrialLedger, TrialTarget
from lib.qa_trial_profiles import (
    BoundProfile, Capabilities, ProfileRequest, ProfileVerdict, bind_profile, claude_receipt,
    cursor_receipt, environment_fingerprint, lane_for, qualify_attempt,
)
from lib.qa_trial_readiness import (
    REQUIRED_BROWSER_SIGNALS, PairReadinessReport, _group_hex, _PRIVATE_PATH, _UNGROUPED_HEX, assert_blinded_payload,
)
from lib.redact import redact
from lib.usage_readings import CLOCK_SKEW_SECONDS, LIVE, SOURCES, Reading, _number, used_fraction
from scripts.qa_trial_preflight import ArmObservation, HostedArms, PairLaunch, _canonical

Collector = Callable[[Runner, str], Observations | None]
ReadChunk = Callable[[], bytes | None]
MeterReader = Callable[[], tuple[Reading, str] | None]
MAX_READING_AGE_SECONDS = 300
_TRUSTED_SOURCES = {"claude-cloud": SOURCES["claude"], "cursor-cloud": LIVE}


def _usable_reading(provider: str, sample: tuple[Reading, str] | None, now: float) -> bool:
    if not isinstance(sample, tuple) or len(sample) != 2:
        return False
    reading, source = sample
    if source != _TRUSTED_SOURCES[provider] or not isinstance(reading, Reading) or reading.absent:
        return False
    used = used_fraction(reading.used)
    if used is None or used >= 1:
        return False
    timestamps = [reading.observed_at]
    if reading.source_at is not None:
        timestamps.append(reading.source_at)
    for timestamp in timestamps:
        observed = _number(timestamp)
        if observed is None or not -CLOCK_SKEW_SECONDS <= now - observed <= MAX_READING_AGE_SECONDS:
            return False
    reset = _number(reading.resets_at)
    return reading.resets_at is None or (reset is not None and reset > now)


class LiveMeter:
    def __init__(self, readers: Mapping[str, MeterReader], *, clock: Callable[[], float] = time.time):
        self._readers = dict(readers)
        self._clock = clock

    def observe(self) -> MeterObservation:
        try:
            samples = {p: self._readers[p]() for p in TRIAL_PROVIDERS}
            now = _number(self._clock())
        except Exception:
            return MeterObservation(False, False)
        available = now is not None and all(_usable_reading(p, sample, now) for p, sample in samples.items())
        return MeterObservation(available, available)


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

    def confirm_terminal(self) -> dict[str, bool | None]:
        return {
            p: self.confirm_stopped("", p, self._started[p].agent_id) if p in self._started else None
            for p in TRIAL_PROVIDERS
        }


@dataclass(frozen=True)
class PairRecord:
    assignment: dict[str, object]
    served_profile: dict[str, dict[str, object] | None]
    stages: dict[str, list[str]]
    browser_evidence: dict[str, str]
    spend: dict | None
    shutdown: dict[str, object]
    reasons: dict[str, tuple[str, ...]]
    routing_authority: Literal["none"] = field(default="none", init=False)
    launch_authority: Literal["none"] = field(default="none", init=False)

    @classmethod
    def of(
        cls, launch: PairLaunch, arms: HostedPairArms, *, payload_digest: str, terminal: Mapping[str, bool | None],
    ) -> PairRecord:
        assignment = {
            "order": TRIAL_PROVIDERS,
            "lane_ids": {p: arms._arms[p].lane_id for p in TRIAL_PROVIDERS},
            "payload_digest": _group_hex(payload_digest, 64, 8),
        }
        profiles = {}
        stages = {}
        browser = {}
        for provider in TRIAL_PROVIDERS:
            bound = arms._arms[provider].bound
            outcome = launch.dispositions[provider].outcome
            started = provider in launch.attempted and provider in arms._started
            verdict = arms.verdicts.get(provider) if started else None
            profiles[provider] = None if verdict is None else {
                "model": bound.model, "model_kind": bound.model_kind, "effort_kind": bound.effort_kind,
                "platform_attributed": verdict.platform_attributed, "model_attributed": verdict.model_attributed,
                "profile_attributed": verdict.profile_attributed,
            }
            steps = ["reserved"] if provider in launch.attempted else []
            if started and outcome != "failed_start":
                steps.append("launched")
            stages[provider] = [*steps, outcome]
            ok = arms.browser_ok.get(provider) if started else None
            browser[provider] = "not_observed" if ok is None else "verified" if ok else "unverified"
        summary = launch.ledger or {}
        shutdown = {
            "stop_confirmed": {p: launch.dispositions[p].stop_confirmed for p in TRIAL_PROVIDERS},
            "terminal_confirmed": dict(terminal),
            "escalation_required": bool(summary.get("escalation_required"))
            or any(confirmed is False for confirmed in terminal.values()),
            "unconfirmed_stop_count": summary.get("unconfirmed_stop_count"),
        }
        reasons = {p: launch.dispositions[p].reasons for p in TRIAL_PROVIDERS}
        return cls(assignment, profiles, stages, browser, summary.get("spend"), shutdown, reasons)

    def render(self) -> str:
        if any(len(codes) > 32 or any(len(code) > 128 for code in codes) for codes in self.reasons.values()):
            raise ValueError("unsafe pair record")
        data = asdict(self)
        del data["routing_authority"], data["launch_authority"]
        out = _canonical(data)
        if redact(out) != out or _PRIVATE_PATH.search(out) or _UNGROUPED_HEX.search(out):
            raise ValueError("unsafe pair record")
        return _canonical(dict(data, routing_authority="none", launch_authority="none"))

    def write(self, ledger: TrialLedger) -> Path:
        out = self.render()
        path = ledger.dir / "pair-record.json"
        directory = os.open(ledger.dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(path.name, flags, 0o600, dir_fd=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OSError("unsafe pair record file")
                os.fchmod(fd, 0o600)
                os.ftruncate(fd, 0)
                stream.write(out)
                stream.flush()
                os.fsync(fd)
        finally:
            os.close(directory)
        return path
