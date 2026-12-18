from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from lib.factory_md import QaConfig
from lib.qa_capabilities import MEASURED
from lib.qa_observations import Observations, ProbeJob, read_observations
from lib.qa_runners import Lane, LaunchError, Runner, claude_cloud
from lib.qa_runners.claude_cloud import ClaudeCloudRunner
from lib.qa_runners.cursor_cloud import OBSERVATION_PREFIX, CursorCloudRunner, collect_cursor_observations
from lib.qa_runners.gemini_trial import (
    NEON_LOW, ArmOutcome, AttemptResult, GeminiTrialRunner, LocalProcessTransport, TrialWorkspace, build_invocation,
)
from lib.qa_trial_limits import (
    CLEAN_PAIR, LEDGER_FILE, MAX_ARM_TIMEOUT_SECONDS, NEON_PAIR, TRIAL_PAIRS, MeterObservation, PairBudgetApproval,
    PairOptIn, PairStopCapability, PreflightAuthorization, StopReason, TrialLedger, TrialPair, TrialTarget,
    check_launch_budget, safe_summary, validate_preflight,
)
from lib.qa_trial_profiles import (
    OMITTED, PIN, BoundProfile, Capabilities, ProfileRequest, ProfileVerdict, bind_profile, claude_receipt,
    cursor_receipt, environment_fingerprint, lane_for, qualify_attempt,
)
from lib.qa_trial_readiness import (
    DEFAULT_MAX_AGE_SECONDS, REQUIRED_BROWSER_SIGNALS, ArmReadinessReceipt, PairReadinessReport, _group_hex,
    _PRIVATE_PATH, _UNGROUPED_HEX, assert_blinded_payload, blinded_arm_payload, check_pair_readiness,
    render_readiness,
)
from lib.redact import redact
from lib.usage_readings import CLOCK_SKEW_SECONDS, LIVE, SOURCES, Reading, _number, used_fraction
from scripts.qa_gemini_stop_check import CASES, ISOLATION, SCHEMA_VERSION, _profile, _runtime
from scripts.qa_trial_preflight import (
    POLL_SECONDS, ArmDisposition, ArmObservation, CanaryAssessment, HostedArms, OperatorControl, PairLaunch,
    _BoundLauncher, _canonical, _frozen_digest_matches, _isolated_ledger, _record_fields, _stop_requested, _watch,
)

Collector = Callable[[Runner, str], Observations | None]
GeminiCollector = Callable[[GeminiTrialRunner, str], ArmOutcome]
ReadChunk = Callable[[], bytes | None]
MeterReader = Callable[[], tuple[Reading, str] | None]
MAX_READING_AGE_SECONDS = 300
GEMINI = "gemini-trial"
_TRUSTED_SOURCES = {"claude-cloud": SOURCES["claude"], "cursor-cloud": LIVE, GEMINI: SOURCES["gemini"]}
_RUNNERS = {"claude-cloud": ClaudeCloudRunner, "cursor-cloud": CursorCloudRunner, GEMINI: GeminiTrialRunner}
_NEON = BoundProfile(GEMINI, NEON_LOW, PIN, None, OMITTED, "")


def _registered(pair: object) -> bool:
    return type(pair) is TrialPair and pair in TRIAL_PAIRS.values()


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
    def __init__(
        self, readers: Mapping[str, MeterReader], *, pair: TrialPair = CLEAN_PAIR,
        clock: Callable[[], float] = time.time,
    ):
        self._readers = dict(readers)
        self._providers = pair.providers if _registered(pair) else None
        self._clock = clock

    def observe(self) -> MeterObservation:
        if self._providers is None:
            return MeterObservation(False, False)
        try:
            samples = {p: self._readers[p]() for p in self._providers}
            now = _number(self._clock())
        except Exception:
            return MeterObservation(False, False)
        available = now is not None and all(_usable_reading(p, sample, now) for p, sample in samples.items())
        return MeterObservation(available, available)


def neon_profile(environment_name: str) -> BoundProfile:
    return replace(_NEON, environment_fingerprint=environment_fingerprint(GEMINI, environment_name))


def qualify_neon_attempt(bound: BoundProfile, agent_id: str, attempt: AttemptResult) -> ProfileVerdict:
    returned = attempt.outcome == "completed" and type(attempt.returncode) is int and attempt.returncode == 0
    platform = (
        attempt.agent_id == agent_id and attempt.torn_down and returned and bound.provider == GEMINI
        and isinstance(bound.environment_fingerprint, str)
        and re.fullmatch(r"[0-9a-f]{16}", bound.environment_fingerprint) is not None
    )
    model = (
        platform and replace(bound, environment_fingerprint="") == _NEON
        and attempt.reported_model == NEON_LOW and not attempt.refusals
    )
    return ProfileVerdict(GEMINI, returned, platform, model, (), profile_attributed=model)


def _proof_refusals(proof: object, *, now: float) -> tuple[str, ...]:
    if not isinstance(proof, Mapping) or set(proof) != {"recorded_at", "result"}:
        return ("teardown-proof-missing",)
    recorded_at, result = _number(proof["recorded_at"]), proof["result"]
    if recorded_at is None or not isinstance(result, Mapping) or result.get("check") != "gemini-stop":
        return ("teardown-proof-missing",)
    if (
        result.get("status") != "ready" or result.get("reason") is not None
        or result.get("cases") != dict.fromkeys(CASES, "pass") or result.get("isolation") != ISOLATION
    ):
        return ("teardown-proof-refused",)
    if result.get("schema_version") != SCHEMA_VERSION or not (
        -CLOCK_SKEW_SECONDS <= now - recorded_at <= DEFAULT_MAX_AGE_SECONDS
    ):
        return ("teardown-proof-stale",)
    return ()


def _runway_refusals(proof: object, *, now: float) -> tuple[str, ...]:
    return _proof_refusals(proof, now=now + MAX_ARM_TIMEOUT_SECONDS + POLL_SECONDS)


def teardown_refusals(proof: object, *, now: float, runner: GeminiTrialRunner, lane: Lane) -> tuple[str, ...]:
    if refused := _proof_refusals(proof, now=now):
        return refused
    result = proof["result"]
    workspace = runner.workspace
    if not isinstance(workspace, TrialWorkspace) or type(runner.transport) is not LocalProcessTransport:
        return ("teardown-proof-mismatch",)
    try:
        profile = _profile(build_invocation(replace(workspace, origin=None), lane))
    except ValueError:
        return ("teardown-proof-mismatch",)
    if result.get("runtime") != _runtime() or result.get("profile") != profile:
        return ("teardown-proof-mismatch",)
    return ()


_NEON_RECORDS = {
    "target": TrialTarget, "opt_in": PairOptIn, "approval": PairBudgetApproval, "meter": MeterObservation,
    "stop_capability": PairStopCapability,
}
NEON_INPUT_UNKNOWNS = (
    "evidence", *(f"receipt:{p}" for p in NEON_PAIR.providers), *(n.replace("_", "-") for n in _NEON_RECORDS),
    "teardown",
)


def _load_neon_evidence(
    evidence: object,
) -> tuple[dict[str, ArmReadinessReceipt], PreflightAuthorization, object, set[str], tuple[str, ...]]:
    errors = set()
    if not isinstance(evidence, Mapping):
        if evidence is not None:
            errors.add("evidence-invalid:evidence")
        evidence = {}
    if set(evidence) - {"receipts", "teardown", *_NEON_RECORDS}:
        errors.add("evidence-invalid:evidence")

    raw = evidence.get("receipts", {})
    if not isinstance(raw, Mapping):
        errors.add("evidence-invalid:receipts")
        raw = {}
    elif set(raw) - set(NEON_PAIR.providers):
        errors.add("evidence-invalid:receipts")

    def load(source: Mapping[str, object], name: str, cls: type):
        if name not in source:
            return None
        try:
            return cls(**_record_fields(cls, source[name]))
        except ValueError:
            errors.add(f"evidence-invalid:{name}")
            return None

    receipts = {p: arm for p in NEON_PAIR.providers if (arm := load(raw, p, ArmReadinessReceipt)) is not None}
    auth = PreflightAuthorization(**{name: load(evidence, name, cls) for name, cls in _NEON_RECORDS.items()})
    missing = set() if evidence else {"evidence"}
    missing.update(f"receipt:{p}" for p in NEON_PAIR.providers if p not in receipts)
    missing.update(name.replace("_", "-") for name in _NEON_RECORDS if getattr(auth, name) is None)
    if "teardown" not in evidence:
        missing.add("teardown")
    unknowns = tuple(name for name in NEON_INPUT_UNKNOWNS if name in missing)
    return receipts, auth, evidence.get("teardown"), errors, unknowns


def assess_neon_pair(evidence: object, *, now: float, env: Mapping[str, str]) -> CanaryAssessment:
    receipts, auth, teardown, reasons, unknowns = _load_neon_evidence(evidence)
    if env is None:
        reasons.add("evidence-invalid:env")
        env = {}
    report = check_pair_readiness(receipts, now=now, target="live", env=env, pair=NEON_PAIR)
    rendered = json.loads(render_readiness(report))
    if not (rendered["capable"] and rendered["live_qualified"]):
        reasons.add("readiness-not-qualified")
    preflight = validate_preflight(auth, pair=NEON_PAIR)
    reasons.update(preflight.reasons)
    if preflight.budget is not None:
        first, second = NEON_PAIR.providers
        caps = preflight.budget.provider_caps
        second_reservation = check_launch_budget(
            preflight, provider=second, worst_case_cost=caps[second], total_reserved=caps[first],
        )
        reasons.update(second_reservation.reasons)
    if auth.target is not None:
        if not _frozen_digest_matches(auth.target.manifest_digest):
            reasons.add("manifest-digest-not-frozen")
        if any(arm.revision != auth.target.revision for arm in receipts.values()):
            reasons.add("receipt-revision-mismatch")
    if any(arm.control.control_id != "clean-dashboard" for arm in receipts.values()):
        reasons.add("control-not-frozen-clean")
    if "teardown" not in unknowns:
        reasons.update(_proof_refusals(teardown, now=now))
    return CanaryAssessment(
        decision="go" if preflight.allowed and not reasons and not unknowns else "no-go",
        reasons=tuple(sorted(reasons)),
        input_unknowns=unknowns,
        preflight_reasons=preflight.reasons,
        readiness=rendered,
    )


@dataclass(frozen=True)
class PairArm:
    runner: ClaudeCloudRunner | CursorCloudRunner | GeminiTrialRunner
    request: ProfileRequest | None
    capabilities: Capabilities | None
    bound: BoundProfile
    environment_name: str
    work_root: Path
    lane_id: str
    collector: Collector | GeminiCollector


def cursor_collector(job: ProbeJob, qa: QaConfig) -> Collector:
    return lambda runner, agent: collect_cursor_observations(runner, agent, job, qa, browser=True)


def gemini_collector(qa: QaConfig, *, run_id: str, lane_no: int, out_dir: Path) -> GeminiCollector:
    return lambda runner, agent: runner.collect(agent, qa=qa, run_id=run_id, lane_no=lane_no, out_dir=out_dir)


def _configured_root(runner: ClaudeCloudRunner | CursorCloudRunner | GeminiTrialRunner) -> Path | None:
    if isinstance(runner, GeminiTrialRunner):
        return runner.workspace.worker_root if isinstance(runner.workspace, TrialWorkspace) else None
    return runner.config.work_root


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
    elif isinstance(arm.runner, GeminiTrialRunner) and isinstance(ws := arm.runner.workspace, TrialWorkspace):
        mapped = (
            str(ws.worker_root), ws.revision, ws.origin,
            *((os.path.abspath(p), os.path.realpath(p)) for p in (ws.checkout, ws.client, ws.browser, *ws.outside)),
        )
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
        repo: str, pair: TrialPair = CLEAN_PAIR, teardown: object = None, clock: Callable[[], float] = time.time,
    ):
        if not _registered(pair):
            raise ValueError("pair-unknown")
        if set(arms) != set(pair.providers):
            raise ValueError("expected one arm per trial provider")
        for provider, arm in arms.items():
            if type(arm.runner) is not _RUNNERS[provider] or arm.bound.provider != provider:
                raise ValueError("wrong provider")
            if provider == GEMINI and arm.bound != neon_profile(arm.environment_name):
                raise ValueError("gemini-not-pinned")
        left, right = (arm.work_root.resolve() for arm in arms.values())
        if left.is_relative_to(right) or right.is_relative_to(left):
            raise ValueError("overlapping work roots")
        self._arms = dict(arms)
        self._pair = pair
        self._teardown = teardown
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
        canonical, lane = self._checked_lane(provider, payload)
        self._payload = canonical
        if provider == GEMINI and (refused := teardown_refusals(
            self._teardown, now=self._clock(), runner=arm.runner, lane=lane,
        )):
            raise ValueError(refused[0])
        launched = arm.runner.launch(lane)
        if launched.adopted:
            raise LaunchError("existing session cannot serve a fresh trial")
        self._started[provider] = _Attempt(launched.agent_id, self._clock())
        return launched.agent_id

    def _checked_lane(self, provider: str, payload: dict[str, object]) -> tuple[str, Lane]:
        arm = self._arms[provider]
        if provider == GEMINI:
            expected = neon_profile(arm.environment_name)
        else:
            expected = bind_profile(arm.request, arm.capabilities, self._readiness).profile
        if expected != arm.bound:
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
            not self._readiness.live_qualified or self._readiness.pair != self._pair.pair_id
            or self._readiness.providers != self._pair.providers
            or self._readiness.revision != revision
            or work["revision"] != bytes.fromhex(revision).hex(":", 4)
            or work["fixture_digest"] != bytes.fromhex(self._readiness.fixture_digest or "").hex(":", 8)
        ):
            raise ValueError("binding-mismatch:target")
        if provider == GEMINI:
            if not isinstance(workspace := arm.runner.workspace, TrialWorkspace):
                raise ValueError("binding-mismatch:work-root")
            if workspace.revision != revision:
                raise ValueError("binding-mismatch:target")
        canonical = _canonical(work)
        if self._payload is not None and self._payload != canonical:
            raise ValueError("binding-mismatch:payload")
        root = arm.work_root
        if root != _configured_root(arm.runner) or root.is_symlink() or (
            root.exists() and (not root.is_dir() or any(root.iterdir()))
        ):
            raise ValueError("binding-mismatch:work-root")
        return canonical, self._lane(provider, canonical)

    def _lane(self, provider: str, canonical: str) -> Lane:
        arm = self._arms[provider]
        brief = (
            f'Run the blinded control. Emit browser and data JSON lines ending in {{"kind":"done"}}. '
            f'Prefix each chat record with {OBSERVATION_PREFIX}\n{canonical}'
        )
        return lane_for(arm.bound, lane_id=arm.lane_id, brief=brief, repo=self._repo,
                        base_ref=self._target.revision, environment_name=arm.environment_name)

    def observe(self, provider: str, arm_id: str) -> ArmObservation:
        attempt = self._started[provider]
        if attempt.agent_id != arm_id:
            raise ValueError("binding-mismatch:arm-id")
        if attempt.terminal is not None:
            return attempt.terminal
        arm = self._arms[provider]
        runner = arm.runner
        if isinstance(runner, CursorCloudRunner | GeminiTrialRunner) and runner.status(arm_id) == "running":
            return ArmObservation("running", 0, 0)
        collected = arm.collector(runner, arm_id)
        if collected is None:
            return ArmObservation("running", 0, 0)
        if isinstance(runner, GeminiTrialRunner):
            obs = collected.observations
            verdict = qualify_neon_attempt(arm.bound, arm_id, collected.attempt)
        else:
            obs = collected
            if isinstance(runner, CursorCloudRunner):
                try:
                    receipt = cursor_receipt(runner._agent(arm_id), arm_id, self._clock())
                except LaunchError:
                    receipt = None
            else:
                receipt = claude_receipt(runner.describe(arm_id), arm_id, self._clock())
            verdict = qualify_attempt(
                arm.bound, arm_id, attempt.launched_at, obs.complete, [receipt], now=self._clock(),
            )
        self.verdicts[provider] = verdict
        self.browser_ok[provider] = bool(obs.browser) and all(
            isinstance(instrumentation := report.get("instrumentation"), Mapping)
            and all(instrumentation.get(signal) == MEASURED for signal in REQUIRED_BROWSER_SIGNALS)
            for report in obs.browser
        )
        attributed = verdict.model_attributed if provider == GEMINI else verdict.platform_attributed
        valid = obs.complete and attributed and self.browser_ok[provider]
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
            for p in self._pair.providers
        }


class NeonRefusal(ValueError):
    def __init__(self, reasons: set[str]):
        self.reasons = tuple(sorted(reasons))
        super().__init__(",".join(self.reasons))


@dataclass(frozen=True)
class PreparedNeonPair:
    arms: HostedPairArms
    authorization: PreflightAuthorization
    payload: dict[str, object]
    meter: LiveMeter
    ledger_dir: Path


def _refuse(reasons: set[str]) -> None:
    if reasons:
        raise NeonRefusal(reasons)


def _ledger_reasons(ledger_dir: Path, receipts: Mapping[str, ArmReadinessReceipt], env: Mapping[str, str]) -> set[str]:
    try:
        mode = os.lstat(ledger_dir).st_mode
    except FileNotFoundError:
        mode = None
    except OSError:
        return {"ledger-invalid"}
    if mode is not None and not stat.S_ISDIR(mode):
        return {"ledger-invalid"}
    if not _isolated_ledger(ledger_dir, receipts, env):
        return {"ledger-not-isolated"}
    if mode is None:
        return set() if ledger_dir.parent.is_dir() else {"ledger-invalid"}
    try:
        used = os.lstat(ledger_dir / LEDGER_FILE).st_size > 0
    except FileNotFoundError:
        used = False
    except OSError:
        used = True
    return {"ledger-used"} if used else set()


def _fresh_work_root(
    root: Path, runner: ClaudeCloudRunner | CursorCloudRunner | GeminiTrialRunner, ledger_dir: Path,
    receipts: Mapping[str, ArmReadinessReceipt], env: Mapping[str, str],
) -> bool:
    try:
        if root != _configured_root(runner) or root.is_symlink():
            return False
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            return False
        for left, right in ((root, ledger_dir), (root.resolve(), ledger_dir.resolve())):
            if left.is_relative_to(right) or right.is_relative_to(left):
                return False
    except (OSError, RuntimeError):
        return False
    return _isolated_ledger(root, receipts, env) and _isolated_ledger(root.resolve(), receipts, env)


def prepare_neon_pair(
    evidence: object, arms: Mapping[str, PairArm] | None, *, repo: str, meter_readers: Mapping[str, MeterReader],
    ledger_dir: Path | None, env: Mapping[str, str], clock: Callable[[], float] = time.time,
) -> PreparedNeonPair:
    now = clock()
    try:
        snapshot = json.loads(_canonical(evidence))
    except (TypeError, ValueError, RecursionError):
        raise NeonRefusal({"evidence-invalid:evidence"}) from None
    assessment = assess_neon_pair(snapshot, now=now, env=env)
    arms = dict(arms or {})
    meter_readers = dict(meter_readers or {})
    reasons = {*assessment.reasons, *(f"input-unknown:{name}" for name in assessment.input_unknowns)}
    reasons.update(f"input-unknown:arm:{p}" for p in NEON_PAIR.providers if p not in arms)
    reasons.update(f"input-unknown:meter-reader:{p}" for p in NEON_PAIR.providers if p not in meter_readers)
    if ledger_dir is None:
        reasons.add("input-unknown:ledger-dir")
    _refuse(reasons)

    receipts, auth, teardown, _, _ = _load_neon_evidence(snapshot)
    readiness = check_pair_readiness(receipts, now=now, target="live", env=env, pair=NEON_PAIR)
    try:
        pair_arms = HostedPairArms(
            arms, target=auth.target, readiness=readiness, repo=repo, pair=NEON_PAIR, teardown=teardown, clock=clock,
        )
    except ValueError:
        raise NeonRefusal({"pair-invalid:arms"}) from None
    _refuse({
        f"profile-unbound:{p}" for p, arm in arms.items()
        if p != GEMINI and bind_profile(arm.request, arm.capabilities, readiness).profile != arm.bound
    })

    ledger_dir = Path(os.path.abspath(ledger_dir))
    _refuse(_ledger_reasons(ledger_dir, receipts, env))
    _refuse({
        f"work-root-not-fresh:{p}" for p, arm in arms.items()
        if not _fresh_work_root(arm.work_root, arm.runner, ledger_dir, receipts, env)
    })

    forbidden = [
        value for arm in arms.values() for value in (arm.bound.model, arm.environment_name, arm.lane_id)
        if value is not None
    ]
    try:
        payload, other = (blinded_arm_payload(receipts[p], forbidden_values=forbidden) for p in NEON_PAIR.providers)
    except ValueError:
        raise NeonRefusal({"payload-unsafe"}) from None
    _refuse(set() if _canonical(payload) == _canonical(other) else {"payload-mismatch"})
    lanes, mismatched = {}, set()
    for provider in NEON_PAIR.providers:
        try:
            _, lanes[provider] = pair_arms._checked_lane(provider, payload)
        except ValueError as error:
            mismatched.add(str(error))
    _refuse(mismatched)
    refused = teardown_refusals(teardown, now=now, runner=arms[GEMINI].runner, lane=lanes[GEMINI])
    _refuse(set(refused or _runway_refusals(teardown, now=now)))

    meter = LiveMeter(meter_readers, pair=NEON_PAIR, clock=clock)
    _refuse(set() if meter.observe().available else {"meter-not-live"})
    unreachable = set()
    for provider, arm in arms.items():
        try:
            arm.runner.ping()
        except Exception:
            unreachable.add(f"stop-capability-unreachable:{provider}")
    _refuse(unreachable)
    _refuse(set(_runway_refusals(teardown, now=clock())))
    return PreparedNeonPair(pair_arms, auth, payload, meter, ledger_dir)


def launch_neon_pair(
    evidence: object, arms: Mapping[str, PairArm] | None, *, repo: str, meter_readers: Mapping[str, MeterReader],
    ledger_dir: Path | None, env: Mapping[str, str], operator: OperatorControl,
    clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[PairLaunch, PairRecord]:
    prepared = prepare_neon_pair(
        evidence, arms, repo=repo, meter_readers=meter_readers, ledger_dir=ledger_dir, env=env, clock=clock,
    )
    return _launch_prepared(prepared, operator=operator, monotonic=monotonic, sleep=sleep)


def _launch_prepared(
    prepared: PreparedNeonPair, *, operator: OperatorControl, monotonic: Callable[[], float],
    sleep: Callable[[float], None],
) -> tuple[PairLaunch, PairRecord]:
    pair_arms, auth = prepared.arms, prepared.authorization
    _refuse(set(_runway_refusals(pair_arms._teardown, now=pair_arms._clock())))
    budget = validate_preflight(auth, pair=NEON_PAIR).budget
    assert budget is not None
    ledger = TrialLedger(prepared.ledger_dir, pair=NEON_PAIR)
    payload_json = _canonical(prepared.payload)
    attempted: list[str] = []
    started: dict[str, str] = {}
    timing = dict.fromkeys(NEON_PAIR.providers, "unknown")
    outcomes = dict.fromkeys(NEON_PAIR.providers, ("not_launched", ("pair-stopped",)))
    for provider in NEON_PAIR.providers:
        if attempted and _stop_requested(operator):
            outcomes[provider] = ("not_launched", (StopReason.OPERATOR_CANCELLED.value,))
            break
        bound = _BoundLauncher(pair_arms, payload_json)
        decision = ledger.launch(
            auth, bound, provider=provider, worst_case_cost=budget.provider_caps[provider],
            meter_probe=prepared.meter, stopper=pair_arms,
        )
        if bound.attempted:
            attempted.append(provider)
        if decision.arm_id is not None:
            started[provider] = decision.reservation_id
        if decision.allowed:
            outcomes[provider] = _watch(ledger, pair_arms, operator, provider, decision, monotonic, sleep, timing)
        else:
            outcome = "stopped" if decision.arm_id is not None else "failed_start" if bound.attempted else "not_launched"
            outcomes[provider] = (outcome, decision.reasons)
        if outcomes[provider][0] != "returned":
            break

    confirmation = None
    if any(outcome != "returned" for outcome, _ in outcomes.values()):
        if not ledger.snapshot().stopped:
            ledger.request_stop(StopReason.OPERATOR_CANCELLED, stopper=pair_arms)
        confirmation = ledger.confirm_stop(pair_arms)
    final = ledger.snapshot()
    summary = safe_summary(final)
    confirmed = set(confirmation.confirmed if confirmation else ()) - final.stale_confirmations
    dispositions = {
        provider: ArmDisposition(
            outcome, reasons,
            None if provider not in started or not final.stopped else started[provider] in confirmed,
        )
        for provider, (outcome, reasons) in outcomes.items()
    }
    unresolved = sum(d.stop_confirmed is False for d in dispositions.values())
    summary["stop_confirmation_reasons"] = list(confirmation.reasons) if confirmation else []
    summary["unconfirmed_stop_count"] = max(summary["unconfirmed_stop_count"], unresolved)
    if unresolved or summary["stop_confirmation_reasons"]:
        summary["escalation_required"] = True
    launch = PairLaunch(tuple(attempted), dispositions, ledger=summary, timing=timing)
    digest = hashlib.sha256(payload_json.encode()).hexdigest()
    record = PairRecord.of(launch, pair_arms, payload_digest=digest, terminal=pair_arms.confirm_terminal())
    record.write(ledger)
    return launch, record

@dataclass(frozen=True)
class PairRecord:
    assignment: dict[str, object]
    served_profile: dict[str, dict[str, object] | None]
    stages: dict[str, list[str]]
    browser_evidence: dict[str, str]
    spend: dict | None
    shutdown: dict[str, object]
    reasons: dict[str, tuple[str, ...]]
    pair: str | None = None
    routing_authority: Literal["none"] = field(default="none", init=False)
    launch_authority: Literal["none"] = field(default="none", init=False)

    @classmethod
    def of(
        cls, launch: PairLaunch, arms: HostedPairArms, *, payload_digest: str, terminal: Mapping[str, bool | None],
    ) -> PairRecord:
        providers = arms._pair.providers
        assignment = {
            "order": providers,
            "lane_ids": {p: arms._arms[p].lane_id for p in providers},
            "payload_digest": _group_hex(payload_digest, 64, 8),
        }
        profiles = {}
        stages = {}
        browser = {}
        for provider in providers:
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
            "stop_confirmed": {p: launch.dispositions[p].stop_confirmed for p in providers},
            "terminal_confirmed": dict(terminal),
            "escalation_required": bool(summary.get("escalation_required"))
            or any(confirmed is False for confirmed in terminal.values()),
            "unconfirmed_stop_count": summary.get("unconfirmed_stop_count"),
        }
        reasons = {p: launch.dispositions[p].reasons for p in providers}
        pair = None if arms._pair == CLEAN_PAIR else arms._pair.pair_id
        return cls(assignment, profiles, stages, browser, summary.get("spend"), shutdown, reasons, pair)

    def render(self) -> str:
        if any(len(codes) > 32 or any(len(code) > 128 for code in codes) for codes in self.reasons.values()):
            raise ValueError("unsafe pair record")
        data = asdict(self)
        del data["routing_authority"], data["launch_authority"]
        if data["pair"] is None:
            del data["pair"]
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


_PROVIDER_KEYED = (
    ("assignment", "lane_ids"), ("served_profile",), ("stages",), ("browser_evidence",), ("reasons",),
    ("shutdown", "stop_confirmed"), ("shutdown", "terminal_confirmed"),
)


@dataclass(frozen=True)
class PairReconciliation:
    pairs: dict[str, dict[str, object]]
    kind: Literal["functional-smoke"] = field(default="functional-smoke", init=False)
    routing_authority: Literal["none"] = field(default="none", init=False)
    launch_authority: Literal["none"] = field(default="none", init=False)

    def render(self) -> str:
        data = {"pairs": self.pairs, "kind": self.kind}
        out = _canonical(data)
        if redact(out) != out or _PRIVATE_PATH.search(out) or _UNGROUPED_HEX.search(out):
            raise ValueError("unsafe pair reconciliation")
        return _canonical(dict(data, routing_authority="none", launch_authority="none"))


def _reject_constant(name: str) -> object:
    raise ValueError(name)


def _at(data: object, path: tuple[str, ...]) -> object:
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _reconcile_slot(text: str | None, pair: TrialPair) -> dict[str, object]:
    if text is None:
        return {"status": "missing"}
    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except (TypeError, ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return {"status": "invalid", "reasons": ["record-unparseable"]}
    providers = list(pair.providers)
    tag = ("pair" in data, data.get("pair"))
    reasons = []
    if tag != ((False, None) if pair == CLEAN_PAIR else (True, pair.pair_id)):
        reasons.append("record-pair-mismatch")
    keyed = [_at(data, path) for path in _PROVIDER_KEYED]
    if _at(data, ("assignment", "order")) != providers or not all(
        isinstance(mapping, dict) and sorted(mapping) == sorted(providers) for mapping in keyed
    ):
        reasons.append("record-providers-mismatch")
    if data.get("routing_authority") != "none" or data.get("launch_authority") != "none":
        reasons.append("record-authority-invalid")
    if reasons:
        return {"status": "invalid", "reasons": reasons}
    stages, reasons_by_arm, browser = data["stages"], data["reasons"], data["browser_evidence"]
    escalation = data["shutdown"].get("escalation_required")
    if not isinstance(escalation, bool) or not all(
        _strings(stages[p]) and stages[p] and _strings(reasons_by_arm[p]) for p in providers
    ):
        return {"status": "invalid", "reasons": ["record-unparseable"]}
    arms = {
        p: {
            "stages": stages[p], "outcome": stages[p][-1], "reasons": reasons_by_arm[p], "browser_evidence": browser[p],
            "stop_confirmed": data["shutdown"]["stop_confirmed"][p],
        }
        for p in providers
    }
    return {"status": "recorded", "providers": providers, "arms": arms, "escalation_required": escalation}


def reconcile_pairs(clean: str | None, neon: str | None) -> PairReconciliation:
    return PairReconciliation({
        CLEAN_PAIR.pair_id: _reconcile_slot(clean, CLEAN_PAIR), NEON_PAIR.pair_id: _reconcile_slot(neon, NEON_PAIR),
    })
