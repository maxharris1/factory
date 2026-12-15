from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from lib.eval_build_trial import Attempt, Builder, BuildRequest, Case, Environment, Observation, Suite, run_trial
from lib.eval_challenge_identity import IdentityComparison, compare_test_identity
from lib.eval_challenge_observation import ControlObservation
from lib.experiment_replay import AsOfInput, WorkItem, _at, _sha256, as_of_input
from lib.experiment_spec import AssignmentSubject, allocation_key_for

_DISCOVERY = frozenset({"5550", "5549", "5554", "5555", "5552", "5553"})
_MASKED_START = _at("2026-12-12T00:30:00Z", "study start")
_MASKED_END = _at("2026-12-15T00:30:00Z", "study end")


@dataclass(frozen=True)
class DatedArtifact:
    recorded_at: str
    revision: str
    kind: str
    text: str


@dataclass(frozen=True)
class HoldoutCandidate:
    subject: AssignmentSubject
    work: WorkItem
    first_revision: str
    recorded_at: str
    artifacts: tuple[DatedArtifact, ...] = ()
    calibration: bool = False
    follow_up: bool = False


@dataclass(frozen=True)
class FrozenRules:
    pass_rule: str
    fail_rule: str
    abstention_rule: str

    def __post_init__(self) -> None:
        if any(not isinstance(rule, str) or not rule.strip() for rule in asdict(self).values()):
            raise ValueError("pass, fail and abstention rules are required")


@dataclass(frozen=True)
class PinnedCase:
    work_id: str
    initiative: str
    first_revision: str
    recorded_at: str
    inputs: AsOfInput
    artifacts: tuple[DatedArtifact, ...]

    def sha256(self) -> str:
        return _sha256({
            "initiative": self.initiative, "first_revision": self.first_revision,
            "recorded_at": self.recorded_at, "inputs": self.inputs.sha256(),
            "artifacts": [asdict(a) for a in self.artifacts],
        })


@dataclass(frozen=True)
class HoldoutExclusion:
    work_id: str
    reason: str


@dataclass(frozen=True)
class PinnedHoldout:
    calibration: tuple[PinnedCase, ...]
    evaluation: tuple[PinnedCase, ...]
    excluded: tuple[HoldoutExclusion, ...]
    rules: FrozenRules
    rules_sha256: str
    holdout_sha256: str


def _project(c: HoldoutCandidate, at: datetime, key: str) -> PinnedCase | HoldoutExclusion:
    subject, work = c.subject, c.work
    repo, ticket = subject.repo.strip().lower(), subject.ticket_id.strip()
    if work.id != f"{repo}#{ticket}":
        raise ValueError("work id mismatch")
    if ticket in _DISCOVERY:
        return HoldoutExclusion(work.id, "discovery")
    if c.follow_up:
        return HoldoutExclusion(work.id, "follow-up")
    if subject.round_number != 1 or subject.attempt != 1:
        return HoldoutExclusion(work.id, "non-first-revision")
    if _MASKED_START <= at <= _MASKED_END:
        return HoldoutExclusion(work.id, "masked-window")
    if not re.fullmatch(r"[0-9a-f]{40}", c.first_revision):
        return HoldoutExclusion(work.id, "invalid-revision")
    if _at(work.recorded_at, "requirements") > at:
        return HoldoutExclusion(work.id, "input-after-as-of")
    record = {
        "id": work.id, "project": repo, "ticket_id": ticket,
        "work_type": subject.ticket_type, "risk": subject.risk,
    }
    artifacts = tuple(
        a for a in c.artifacts
        if a.kind in ("diff", "proof", "check") and a.revision == c.first_revision
        and _at(a.recorded_at, "artifact") <= at
    )
    return PinnedCase(work.id, key, c.first_revision, c.recorded_at, as_of_input(record, work), artifacts)


def pin_holdout(
    candidates: Sequence[HoldoutCandidate],
    rules: FrozenRules,
    *,
    reveal_history: Callable[[PinnedHoldout], Mapping[tuple[str, str], Literal["approved", "revised"]]],
) -> PinnedHoldout:
    reserved: set[str] = set()
    exposed: set[str] = set()
    excluded: list[HoldoutExclusion] = []
    by_work: dict[str, PinnedCase] = {}
    eligible: list[tuple[datetime, bool, PinnedCase]] = []
    for c in candidates:
        at = _at(c.recorded_at, "handoff")
        key = allocation_key_for("initiative", c.subject)
        if c.calibration:
            reserved.add(key)
        case = _project(c, at, key)
        if isinstance(case, HoldoutExclusion):
            if case.reason in ("discovery", "masked-window"):
                exposed.add(key)
            excluded.append(case)
            continue
        if by_work.setdefault(case.work_id, case) != case:
            raise ValueError(f"conflicting first revision or initiative for {case.work_id}")
        eligible.append((at, c.calibration, case))

    seen: set[str] = set()
    calibration: list[PinnedCase] = []
    evaluation: list[PinnedCase] = []
    for _, calibrating, case in sorted(eligible, key=lambda row: (row[0], row[2].work_id)):
        key = case.initiative
        if key in exposed:
            excluded.append(HoldoutExclusion(case.work_id, "exposed-initiative"))
        elif not calibrating and key in reserved:
            excluded.append(HoldoutExclusion(case.work_id, "calibration-overlap"))
        elif key in seen:
            excluded.append(HoldoutExclusion(case.work_id, "repeated-sibling"))
        else:
            (calibration if calibrating else evaluation).append(case)
            seen.add(key)

    excluded.sort(key=lambda e: (e.work_id, e.reason))
    rules_sha256 = _sha256(asdict(rules))
    holdout_sha256 = _sha256({
        "rules_sha256": rules_sha256,
        "calibration": [case.sha256() for case in calibration],
        "evaluation": [case.sha256() for case in evaluation],
    })
    pinned = PinnedHoldout(tuple(calibration), tuple(evaluation), tuple(excluded), rules, rules_sha256, holdout_sha256)
    history = reveal_history(pinned)
    if {history.get((case.work_id, case.first_revision)) for case in evaluation} != {"approved", "revised"}:
        raise ValueError("evaluation requires approved and revised first revisions")
    return pinned


ARMS = ("general", "targeted")
CONDITIONS = frozenset({"identity", "timing", "ordering", "failure"})


@dataclass(frozen=True)
class Budget:
    max_attempts: int
    max_cost_usd: float

    def __post_init__(self) -> None:
        cost = self.max_cost_usd
        if (
            type(self.max_attempts) is not int or self.max_attempts <= 0
            or isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost <= 0
        ):
            raise ValueError("a challenge needs positive attempt and cost ceilings")


@dataclass(frozen=True)
class Control:
    requirement: str
    revision: str
    defective: bool
    condition: str | None = None


@dataclass(frozen=True)
class Controls:
    """Hidden revisions the proposed test must pass on (positive) and fail on (negative, defective).

    Each negative control names the one condition from CONDITIONS its defect varies. observe runs one
    proposed test source against one revision and reports what the test runner itself collected.
    """

    version: str
    cases: tuple[Control, ...]
    observe: Callable[[str, str], ControlObservation]


@dataclass(frozen=True)
class ChallengeRun:
    attempts: Sequence[Attempt]
    condition: str | None = None
    report: str = ""


ChallengeRunner = Callable[[str, BuildRequest], ChallengeRun]


class _ArmSource(str):
    """A proposed test source that remembers which arm proposed it, so identical sources keep separate evidence."""

    arm: str

    @classmethod
    def tag(cls, artifact: str | None, arm: str) -> str | None:
        if not isinstance(artifact, str):
            return artifact
        tagged = cls(artifact)
        tagged.arm = arm
        return tagged


def _usd(costs: Sequence[float]) -> Decimal:
    return sum((Decimal(str(cost)) for cost in costs), Decimal(0))


def _pin(tools: Sequence[str], prefix: str) -> str:
    pins = [pin for pin in tools if pin.startswith(prefix)]
    if len(pins) != 1 or not pins[0].removeprefix(prefix).strip():
        raise ValueError(f"both arms need one pinned {prefix.rstrip(':')}")
    return pins[0]


def _costs(scored: dict[str, Any]) -> list[Any]:
    return [a["cost_usd"] for a in scored["attempts"]] + [c["cost_usd"] for c in scored["checks"]]


def _verdict(
    arm: str, run: ChallengeRun | None, scored: dict[str, Any], checks: list[dict[str, Any]],
    identity: IdentityComparison | None, budget: Budget,
) -> str:
    status = scored["attempts"][0]["status"]
    if run is None or identity is None or status != "built":
        return status
    targeted = arm == "targeted"
    if not (isinstance(run.condition, str) and run.condition in CONDITIONS if targeted else run.condition is None):
        return "invalid-condition"
    negatives = [c for c in checks if c["control"] == "negative"]
    applicable = [c for c in negatives if not targeted or c["condition"] == run.condition]
    if not applicable:
        return "invalid-condition"
    if identity.is_duplicate:
        return "renamed-duplicate"
    if not identity.is_distinct:
        return "unscorable-identity"
    if any(c["observed"] is None for c in checks):
        return "unscorable-execution"
    costs = _costs(scored)
    if None in costs:
        return "unknown-spend"
    if len(scored["attempts"]) > budget.max_attempts or _usd(costs) > _usd([budget.max_cost_usd]):
        return "over-budget"
    if any(c["control"] == "positive" and c["observed"] != "pass" for c in checks):
        return "false-alarm"
    if all(c["observed"] == "pass" for c in negatives):
        return "vacuous"
    if any(c["observed"] != "fail" for c in applicable):
        return "miss"
    return "hit"


def run_challenge(
    record: Mapping[str, object],
    work: WorkItem,
    environment: Environment,
    budget: Budget,
    controls: Controls,
    baseline: Sequence[str],
    runner: ChallengeRunner,
) -> dict[str, Any]:
    """Run the general and targeted arms on one request and score each proposed test on hidden controls.

    Both arms get the same blind inputs, environment and budget. A hit needs a first-attempt test within a
    known budget that compare_test_identity finds distinct from every baseline test, and that the runner
    observes as exactly one collected case passing every positive control. The general arm names no condition
    and must fail every negative control. The targeted arm names one condition from CONDITIONS and must
    fail every negative control of that condition, of which there is at least one. The report is never read.
    """
    model, compute = _pin(environment.tools, "model:"), _pin(environment.tools, "compute:")
    if {c.defective for c in controls.cases} != {True, False}:
        raise ValueError("hidden controls need a positive and a negative case")
    if any((c.condition not in CONDITIONS) if c.defective else (c.condition is not None) for c in controls.cases):
        raise ValueError("each negative control names one condition and each positive control none")
    if {c.revision for c in controls.cases} & {environment.base_revision, *environment.fixtures, *environment.tools}:
        raise ValueError("a hidden control revision is visible to the builders")
    cases: dict[str, Case] = {}
    conditions: dict[str, str | None] = {}
    for control in controls.cases:
        case = Case(control.requirement, control.revision, "fail" if control.defective else "pass")
        key = _sha256(asdict(case))
        if conditions.setdefault(key, control.condition) != control.condition:
            raise ValueError("a hidden control names one condition")
        cases[key] = case

    evidence: dict[str, list[tuple[str, ControlObservation]]] = {arm: [] for arm in ARMS}

    def observe(test: str, revision: str) -> Observation:
        assert isinstance(test, _ArmSource)
        observed = controls.observe(str(test), revision)
        evidence[test.arm].append((revision, observed))
        if observed.single is None:
            raise ValueError("the runner did not observe exactly one case")
        return observed.single

    runs: dict[str, ChallengeRun] = {}

    def builder(arm: str) -> Builder:
        def build(request: BuildRequest) -> Sequence[Attempt]:
            run = runner(arm, request)
            attempts = tuple(replace(a, artifact=_ArmSource.tag(a.artifact, arm)) for a in run.attempts)
            runs[arm] = replace(run, attempts=attempts)
            return runs[arm].attempts
        return Builder(arm, build)

    suite = Suite(controls.version, tuple(cases.values()), observe)
    trial = run_trial(record, work, environment, builder("general"), builder("targeted"), suite)
    arms = {}
    for arm in ARMS:
        scored = trial["arms"][arm]
        run = runs.get(arm)
        test = next((a.artifact for a in run.attempts if a.number == 1), None) if run else None
        identity = compare_test_identity(test, baseline) if isinstance(test, str) else None
        log = evidence[arm]
        checks = []
        for index, (key, case) in enumerate(cases.items()):
            revision, observed = log[index] if index < len(log) else (None, None)
            observed = observed if revision == case.probe else None
            single = observed.single if observed else None
            checks.append({
                "requirement": case.requirement, "control": "negative" if case.expected == "fail" else "positive",
                "condition": conditions[key], "expected": case.expected,
                "observed": single.actual if single else None,
                "collected": observed.collected if observed else None,
            })
        costs = _costs(scored)
        verdict = _verdict(arm, run, scored, checks, identity, budget)
        arms[arm] = {
            "verdict": verdict,
            "hit": verdict == "hit",
            "condition": run.condition if run else None,
            "identity": {"status": identity.status, "reason": identity.reason} if identity else None,
            "attempts": scored["attempts"],
            "spent_usd": None if None in costs else float(_usd(costs)),
            "checks": checks,
        }
    return {
        "id": work.id,
        "input_sha256": trial["input_sha256"],
        "base_revision": environment.base_revision,
        "environment_sha256": trial["environment_sha256"],
        "model": model,
        "compute": compute,
        "max_tokens": environment.max_tokens,
        "timeout_seconds": environment.timeout_seconds,
        "budget": asdict(budget),
        "controls_version": controls.version,
        "controls_sha256": trial["suite_sha256"],
        "arms": arms,
    }
