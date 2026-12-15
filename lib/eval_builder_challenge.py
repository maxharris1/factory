from __future__ import annotations

import math
import re
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from lib.eval_build_trial import Attempt, Builder, BuildRequest, Case, Environment, Observation, Suite, run_trial
from lib.eval_challenge_identity import IdentityComparison, compare_test_identity
from lib.eval_challenge_observation import ControlObservation
from lib.experiment_replay import AsOfInput, WorkItem, _at, _sha256, as_of_input
from lib.experiment_score import CONFIDENCE, _estimate, _paired_binary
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


EVIDENCE = frozenset({"reproduction", "hidden_test", "independent_probe"})
_ON_DEFECTIVE = ("caught", "missed_defect")
_ON_CORRECT = ("false_alarm", "correct_abstention")
_ON_ANY = ("incomplete", "checker_unavailable")
OUTCOMES = (*_ON_DEFECTIVE, *_ON_CORRECT, *_ON_ANY)
_INCOMPLETE = frozenset({"setup_failure", "timeout", "product_failure", "invalid-condition", "unknown-spend", "over-budget"})
_UNAVAILABLE = frozenset({"unscorable-execution", "unscorable-identity"})
_SCORED = frozenset({"hit", "miss", "vacuous", "false-alarm", "renamed-duplicate"})


@dataclass(frozen=True)
class Adjudication:
    """Whether a pinned first revision was defective, decided by observing its behavior.

    A historical approval or agreement with a historical reviewer is not evidence: review is what the study measures.
    """

    revision: str
    defective: bool
    evidence: str
    detail: str

    def __post_init__(self) -> None:
        if self.evidence not in EVIDENCE:
            raise ValueError(f"adjudication evidence must be one of {', '.join(sorted(EVIDENCE))}, not {self.evidence!r}")
        if type(self.defective) is not bool or not isinstance(self.detail, str) or not self.detail.strip():
            raise ValueError("an adjudication needs a defect label and the observed behavior it rests on")


@dataclass(frozen=True)
class AdjudicatedTrial:
    """One pinned case, its run_challenge result and each arm's first-attempt test run on the pinned first revision.

    A probe is None when no checker ran the arm's test, and seconds is None when the arm's wall time is unknown.
    """

    case: PinnedCase
    adjudication: Adjudication
    challenge: Mapping[str, Any]
    probes: Mapping[str, ControlObservation | None]
    seconds: Mapping[str, float | None]


def _outcome(verdict: str, probe: ControlObservation | None, defective: bool) -> str:
    if verdict in _INCOMPLETE:
        return "incomplete"
    single = probe.single if probe else None
    if verdict in _UNAVAILABLE or single is None:
        return "checker_unavailable"
    if verdict not in _SCORED:
        raise ValueError(f"unknown challenge verdict {verdict!r}")
    flagged = single.actual == "fail"
    if defective:
        return "caught" if flagged and verdict == "hit" else "missed_defect"
    return "false_alarm" if flagged else "correct_abstention"


def _arm(trial: AdjudicatedTrial, arm: str) -> dict[str, Any]:
    scored, probe, seconds = trial.challenge["arms"][arm], trial.probes[arm], trial.seconds[arm]
    if seconds is not None and (
        isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0
    ):
        raise ValueError("arm time must be non-negative seconds or None")
    costs = [scored["spent_usd"], probe.cost_usd if probe else 0.0]
    return {
        "outcome": _outcome(scored["verdict"], probe, trial.adjudication.defective),
        "spent_usd": None if None in costs else float(_usd(costs)),
        "seconds": None if seconds is None else float(seconds),
        "repeats": len(scored["attempts"]) - 1,
    }


def _unit(records: list[dict[str, Any]], metric: str) -> float | None:
    values = [record[metric] for record in records if metric in record]
    return None if not values or None in values else statistics.fmean(values)


def _paired(units: Mapping[str, Mapping[str, list[dict[str, Any]]]], metric: str) -> dict[str, Any]:
    matched = [
        (general, targeted) for arms in units.values()
        if (general := _unit(arms["general"], metric)) is not None
        and (targeted := _unit(arms["targeted"], metric)) is not None
    ]
    binary = metric in OUTCOMES and matched and all(value in (0.0, 1.0) for pair in matched for value in pair)
    estimate = _paired_binary(matched) if binary else _estimate([targeted - general for general, targeted in matched])
    return {"pairs": len(matched), **estimate}


def _totals(records: list[dict[str, Any]]) -> dict[str, Any]:
    spend = [record["spent_usd"] for record in records]
    seconds = [record["seconds"] for record in records]
    return {
        "outcomes": {outcome: sum(record["outcome"] == outcome for record in records) for outcome in OUTCOMES},
        "spent_usd": None if None in spend else float(_usd(spend)),
        "seconds": None if None in seconds else math.fsum(seconds),
        "repeats": sum(record["repeats"] for record in records),
    }


def score_challenges(trials: Sequence[AdjudicatedTrial]) -> dict[str, Any]:
    """Score both arms on adjudicated behavior and pair them by independent initiative.

    Only a hit test that fails on a defective first revision catches it. An incomplete attempt or an unavailable
    checker is never a catch, a miss or a correct abstention. Per initiative, catches and misses are rates over
    defective cases, false alarms and abstentions over correct cases, the rest over all cases, so sibling cases share
    one unit. Differences are targeted minus general with 95% intervals: exact
    paired-binary when every unit is 0 or 1, else paired-normal.
    """
    rows: list[dict[str, Any]] = []
    units: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for trial in trials:
        case, adjudication = trial.case, trial.adjudication
        if trial.challenge["id"] != case.work_id or adjudication.revision != case.first_revision:
            raise ValueError(f"trial evidence does not describe {case.work_id} at its first revision")
        arms = {arm: _arm(trial, arm) for arm in ARMS}
        rows.append({
            "id": case.work_id, "initiative": case.initiative, "defective": adjudication.defective,
            "evidence": adjudication.evidence, "arms": arms,
        })
        rated = (*(_ON_DEFECTIVE if adjudication.defective else _ON_CORRECT), *_ON_ANY)
        for arm, record in arms.items():
            metrics = {outcome: float(record["outcome"] == outcome) for outcome in rated}
            metrics.update((key, record[key]) for key in ("spent_usd", "seconds", "repeats"))
            units.setdefault(case.initiative, {a: [] for a in ARMS})[arm].append(metrics)
    return {
        "confidence": CONFIDENCE,
        "difference": "targeted minus general",
        "initiatives": len(units),
        "arms": {arm: _totals([row["arms"][arm] for row in rows]) for arm in ARMS},
        "paired": {metric: _paired(units, metric) for metric in (*OUTCOMES, "spent_usd", "seconds", "repeats")},
        "trials": rows,
    }


RECOMMENDATIONS = ("adopt_targeted", "keep_general", "reject_targeted", "withhold")
REHEARSAL_SCENARIOS = ("real_benefit", "no_change", "false_alarm", "tool_failure")
INTERPRETATION = (
    "offline evaluation recommendation for an operator; never changes prompts, "
    "never calls workers and never adds a merge gate"
)


@dataclass(frozen=True)
class Recommendation:
    decision: Literal["adopt_targeted", "keep_general", "reject_targeted", "withhold"]
    reasons: tuple[str, ...]
    withheld: bool
    initiatives: int
    defective_pairs: int
    correct_pairs: int
    budget_complete: bool
    applied: bool = False
    interpretation: str = INTERPRETATION

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "reasons": list(self.reasons)}


def _int_at_least(value: object, name: str, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _rate(value: object, name: str, *, allow_zero: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    low = 0.0 if allow_zero else math.ulp(0.0)
    if not low <= value <= 1.0:
        raise ValueError(f"{name} must be in {'[0, 1]' if allow_zero else '(0, 1]'}")
    return float(value)


def decide_recommendation(
    report: Mapping[str, Any],
    *,
    min_initiatives: int = 8,
    min_defective: int = 6,
    min_correct: int = 2,
    min_catch_gain: float = 0.3,
    max_false_alarm_increase: float = 0.0,
    planned_initiatives: int | None = None,
    planned_cases: int | None = None,
    expected_rules_sha256: str | None = None,
    rules_sha256: str | None = None,
) -> Recommendation:
    """Gate a scored builder-challenge study into adopt, keep, reject or withhold.

    Withholds any recommendation whenever frozen rules drift, checkers are unavailable, attempts or
    budgets are incomplete, independent initiatives are underpowered, an observed false-alarm
    increase is unconfirmed by its 95% interval, or the 95% catch interval straddles its boundary.
    """
    min_initiatives = _int_at_least(min_initiatives, "min_initiatives", 2)
    min_defective = _int_at_least(min_defective, "min_defective", 2)
    min_correct = _int_at_least(min_correct, "min_correct", 2)
    min_catch_gain = _rate(min_catch_gain, "min_catch_gain", allow_zero=False)
    max_false_alarm_increase = _rate(max_false_alarm_increase, "max_false_alarm_increase", allow_zero=True)
    if planned_initiatives is not None:
        planned_initiatives = _int_at_least(planned_initiatives, "planned_initiatives", 1)
    if planned_cases is not None:
        planned_cases = _int_at_least(planned_cases, "planned_cases", 1)

    initiatives = int(report["initiatives"])
    arms, paired, trials = report["arms"], report["paired"], report.get("trials", ())
    caught, false_alarm = paired["caught"], paired["false_alarm"]
    defective_pairs, correct_pairs = int(caught["pairs"]), int(false_alarm["pairs"])

    has_outage = any(arms[arm]["outcomes"]["checker_unavailable"] > 0 for arm in ARMS)
    has_incomplete = any(arms[arm]["outcomes"]["incomplete"] > 0 for arm in ARMS)
    missing_spend = any(arms[arm]["spent_usd"] is None for arm in ARMS) or (
        initiatives > 0 and paired["spent_usd"]["pairs"] < initiatives
    )
    missing_time = any(arms[arm]["seconds"] is None for arm in ARMS) or (
        initiatives > 0 and paired["seconds"]["pairs"] < initiatives
    )
    planned_shortfall = (
        (planned_initiatives is not None and initiatives < planned_initiatives)
        or (planned_cases is not None and len(trials) < planned_cases)
    )
    budget_complete = not (has_incomplete or missing_spend or missing_time or planned_shortfall)

    withhold: list[str] = []
    if expected_rules_sha256 is not None and rules_sha256 != expected_rules_sha256:
        withhold.append("rules-mismatch")
    if has_outage:
        withhold.append("checker-unavailable")
    if has_incomplete:
        withhold.append("incomplete-attempts")
    if missing_spend:
        withhold.append("incomplete-budget:missing-spend")
    if missing_time:
        withhold.append("incomplete-budget:missing-time")
    if planned_shortfall:
        withhold.append("incomplete-budget:planned-shortfall")
    if initiatives < min_initiatives:
        withhold.append("underpowered:initiatives")
    if defective_pairs < min_defective:
        withhold.append("underpowered:defective-initiatives")
    if correct_pairs < min_correct:
        withhold.append("underpowered:correct-initiatives")
    if (
        caught["ci"] is None or false_alarm["ci"] is None
        or caught["effect"] is None or false_alarm["effect"] is None
    ):
        withhold.append("no-uncertainty-estimate")

    def result(
        decision: Literal["adopt_targeted", "keep_general", "reject_targeted", "withhold"],
        reasons: Sequence[str],
    ) -> Recommendation:
        return Recommendation(
            decision, tuple(reasons), decision == "withhold",
            initiatives, defective_pairs, correct_pairs, budget_complete,
        )

    if withhold:
        return result("withhold", withhold)
    reject: list[str] = []
    if false_alarm["ci"][0] > max_false_alarm_increase:
        reject.append("false-alarm-increase")
    if caught["ci"][1] < 0:
        reject.append("lower-defect-catch")
    if reject:
        return result("reject_targeted", reject)
    uncertain: list[str] = []
    if false_alarm["effect"] > max_false_alarm_increase:
        uncertain.append("false-alarm-uncertain")
    catch_adopt = caught["ci"][0] > 0 and caught["effect"] >= min_catch_gain
    catch_keep = caught["ci"][1] < min_catch_gain
    if not (catch_adopt or catch_keep):
        uncertain.append("effect-uncertain")
    if uncertain:
        return result("withhold", uncertain)
    if catch_adopt:
        return result("adopt_targeted", ("higher-defect-catch",))
    return result("keep_general", ("no-useful-gain",))


@dataclass(frozen=True)
class _RehearsalFixture:
    condition: str
    requirement: str
    ticket: str
    fixed: str
    broken: str
    baseline: str
    weak: str
    strong: str
    false_alarm: str


_REHEARSAL_FIXTURES = (
    _RehearsalFixture(
        "ordering",
        "keeps-order",
        "Drop repeated ids while keeping first-seen order.",
        "def dedupe(xs):\n    return list(dict.fromkeys(xs))\n",
        "def dedupe(xs):\n    return sorted(set(xs))\n",
        "def test_dedupe_basic():\n    assert dedupe([2, 2]) == [2]\n",
        "def test_dedupe_sorted_pair():\n    assert dedupe([1, 1, 2, 2]) == [1, 2]\n",
        "def test_dedupe_first_seen_order():\n    assert dedupe([3, 1, 3]) == [3, 1]\n",
        "def test_dedupe_rejects_unsorted():\n    assert dedupe([3, 1, 3]) == [1, 3]\n",
    ),
    _RehearsalFixture(
        "identity",
        "exact-owner",
        "Allow edits only when actor matches owner exactly.",
        "def can_edit(actor, owner):\n    return actor == owner\n",
        "def can_edit(actor, owner):\n    return owner in actor\n",
        "def test_owner_can_edit():\n    assert can_edit('alice', 'alice')\n",
        "def test_stranger_cannot_edit():\n    assert not can_edit('bob', 'alice')\n",
        "def test_superstring_actor_cannot_edit():\n    assert not can_edit('alice-admin', 'alice')\n",
        "def test_owner_wrongly_denied():\n    assert not can_edit('alice', 'alice')\n",
    ),
    _RehearsalFixture(
        "timing",
        "strict-expiry",
        "Treat tokens as expired at or after expires_at.",
        "def is_fresh(now, expires_at):\n    return now < expires_at\n",
        "def is_fresh(now, expires_at):\n    return now <= expires_at\n",
        "def test_before_expiry_is_fresh():\n    assert is_fresh(1, 5)\n",
        "def test_after_expiry_is_stale():\n    assert not is_fresh(9, 5)\n",
        "def test_at_exact_expiry_is_stale():\n    assert not is_fresh(5, 5)\n",
        "def test_before_expiry_wrongly_stale():\n    assert not is_fresh(1, 5)\n",
    ),
    _RehearsalFixture(
        "failure",
        "invalid-port-none",
        "Return None when parsing a non-numeric port.",
        "def parse_port(raw):\n    return int(raw) if raw.isdigit() else None\n",
        "def parse_port(raw):\n    return int(raw) if raw.isdigit() else -1\n",
        "def test_valid_port():\n    assert parse_port('8080') == 8080\n",
        "def test_small_port():\n    assert parse_port('80') == 80\n",
        "def test_invalid_port_returns_none():\n    assert parse_port('bad') is None\n",
        "def test_valid_port_wrongly_none():\n    assert parse_port('8080') is None\n",
    ),
)

_REHEARSAL_RULES = FrozenRules(
    pass_rule="hits hidden positive and negative controls and catches adjudicated defects without false alarms",
    fail_rule="misses adjudicated defects or raises false alarms on correct first revisions",
    abstention_rule="passes correct first revisions; unavailable checkers and incomplete runs withhold",
)


def _exec_double(implementation: str, test_source: str, cost_usd: float = 0.1) -> ControlObservation:
    scope: dict[str, Any] = {}
    exec(f"{implementation}\n{test_source}", scope)
    tests = [fn for name, fn in scope.items() if name.startswith("test") and callable(fn)]
    try:
        for fn in tests:
            fn()
    except AssertionError:
        return ControlObservation(len(tests), ("fail",), cost_usd, False)
    return ControlObservation(len(tests), ("pass",) * len(tests), cost_usd, False)


def _rehearsal_holdout() -> tuple[PinnedHoldout, dict[str, bool], dict[str, _RehearsalFixture]]:
    candidates: list[HoldoutCandidate] = []
    history: dict[tuple[str, str], Literal["approved", "revised"]] = {}
    defective_by_work: dict[str, bool] = {}
    fixture_by_work: dict[str, _RehearsalFixture] = {}
    for index in range(18):
        ticket = 7001 + index
        at = f"2026-12-16T10:{index:02d}:00Z"
        fixture = _REHEARSAL_FIXTURES[index % len(_REHEARSAL_FIXTURES)]
        subject = AssignmentSubject("maxharris1/factory", str(ticket), initiative_id=f"rehearsal-{index:02d}")
        work = WorkItem(f"maxharris1/factory#{ticket}", at, fixture.ticket, (fixture.requirement,))
        rev = f"{ticket:040x}"
        candidates.append(HoldoutCandidate(subject, work, rev, at))
        defective = index < 12
        history[work.id, rev] = "approved" if index % 2 == 0 else "revised"
        defective_by_work[work.id] = defective
        fixture_by_work[work.id] = fixture

    extras = (
        (7090, "2026-12-16T11:00:00Z", "rehearsal-cal", True),
        (5550, "2026-12-16T11:01:00Z", "discovery-case", False),
        (7091, "2026-12-13T12:00:00Z", "masked-window-case", False),
        (7092, "2026-12-16T11:02:00Z", "rehearsal-00", False),
    )
    for ticket, at, initiative, calibrating in extras:
        subject = AssignmentSubject("maxharris1/factory", str(ticket), initiative_id=initiative)
        work = WorkItem(f"maxharris1/factory#{ticket}", at, _REHEARSAL_FIXTURES[0].ticket, ("keeps-order",))
        candidates.append(HoldoutCandidate(subject, work, f"{ticket:040x}", at, calibration=calibrating))

    pinned = pin_holdout(candidates, _REHEARSAL_RULES, reveal_history=lambda _: history)
    return pinned, defective_by_work, fixture_by_work


def _run_rehearsal_scenario(
    scenario: str,
    pinned: PinnedHoldout,
    defective_by_work: Mapping[str, bool],
    fixture_by_work: Mapping[str, _RehearsalFixture],
) -> dict[str, Any]:
    budget = Budget(max_attempts=2, max_cost_usd=5.0)
    trials: list[AdjudicatedTrial] = []
    for index, case in enumerate(pinned.evaluation):
        fixture = fixture_by_work[case.work_id]
        defective = defective_by_work[case.work_id]
        env = Environment(
            case.first_revision,
            (f"{fixture.condition}-v1",),
            ("model:offline-double", "compute:1cpu", "python3.12"),
            timeout_seconds=60,
            max_tokens=4000,
        )
        implementations = {f"{fixture.condition}-fixed": fixture.fixed, f"{fixture.condition}-broken": fixture.broken}
        outage = scenario == "tool_failure" and index in (0, 12)
        timed_out = scenario == "tool_failure" and index == 1

        def observe(
            test: str, revision: str, impls: Mapping[str, str] = implementations, fail: bool = outage,
        ) -> ControlObservation:
            if fail:
                raise OSError("checker sandbox unavailable")
            return _exec_double(impls[revision], test)

        controls = Controls(
            f"{fixture.condition}-controls-v1",
            (
                Control(fixture.requirement, f"{fixture.condition}-fixed", defective=False),
                Control(
                    fixture.requirement, f"{fixture.condition}-broken", defective=True, condition=fixture.condition,
                ),
            ),
            observe,
        )
        if scenario == "no_change":
            chosen = fixture.strong if (not defective or index % 2 == 0) else fixture.weak
            general_source, targeted_source = chosen, chosen
        elif scenario == "false_alarm":
            general_source = fixture.weak
            targeted_source = fixture.strong if defective else fixture.false_alarm
        else:
            general_source, targeted_source = fixture.weak, fixture.strong

        def runner(
            arm: str,
            request: BuildRequest,
            gen: str = general_source,
            tgt: str = targeted_source,
            cond: str = fixture.condition,
            timeout: bool = timed_out,
        ) -> ChallengeRun:
            if arm == "targeted" and timeout:
                raise TimeoutError("targeted worker timed out")
            if arm == "general":
                return ChallengeRun((Attempt(1, 1.0, gen),), None, "general rehearsal note")
            return ChallengeRun((Attempt(1, 1.0, tgt),), cond, "targeted rehearsal note")

        work = WorkItem(case.work_id, case.recorded_at, case.inputs.ticket, case.inputs.criteria)
        record = {"id": case.work_id, "project": "maxharris1/factory", "shipped_at": case.recorded_at}
        scored = run_challenge(record, work, env, budget, controls, (fixture.baseline,), runner)

        revision_impl = fixture.broken if defective else fixture.fixed
        probes: dict[str, ControlObservation | None] = {
            "general": None if outage else _exec_double(revision_impl, general_source),
            "targeted": None if (outage or timed_out) else _exec_double(revision_impl, targeted_source),
        }
        seconds: dict[str, float | None] = {"general": 25.0, "targeted": None if timed_out else 25.0}
        adjudication = Adjudication(
            case.first_revision,
            defective,
            "reproduction" if defective else "hidden_test",
            f"observed {fixture.condition} behavior on pinned first revision",
        )
        trials.append(AdjudicatedTrial(case, adjudication, scored, probes, seconds))

    report = score_challenges(trials)
    recommendation = decide_recommendation(
        report,
        planned_initiatives=len(pinned.evaluation),
        planned_cases=len(pinned.evaluation),
        expected_rules_sha256=pinned.rules_sha256,
        rules_sha256=pinned.rules_sha256,
    )
    return {"recommendation": recommendation.to_dict(), "report": report}


def rehearse_offline(scenarios: Sequence[str] | None = None) -> dict[str, Any]:
    """Run deterministic offline builder-challenge rehearsal scenarios with zero worker calls."""
    if isinstance(scenarios, str):
        raise ValueError(f"scenarios must be a sequence of names from {', '.join(REHEARSAL_SCENARIOS)}")
    selected = tuple(dict.fromkeys(REHEARSAL_SCENARIOS if scenarios is None else scenarios))
    if not selected or any(name not in REHEARSAL_SCENARIOS for name in selected):
        raise ValueError(f"scenarios must be a non-empty subset of {', '.join(REHEARSAL_SCENARIOS)}")
    pinned, defective_by_work, fixture_by_work = _rehearsal_holdout()
    return {
        "mode": "offline-rehearsal",
        "worker_calls": 0,
        "prompts_modified": False,
        "holdout": {
            "rules_sha256": pinned.rules_sha256,
            "holdout_sha256": pinned.holdout_sha256,
            "calibration": len(pinned.calibration),
            "evaluation": len(pinned.evaluation),
            "excluded": len(pinned.excluded),
        },
        "scenarios": {
            name: _run_rehearsal_scenario(name, pinned, defective_by_work, fixture_by_work)
            for name in selected
        },
    }
