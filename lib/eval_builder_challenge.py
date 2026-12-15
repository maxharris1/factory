from __future__ import annotations

import ast
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal

from lib.eval_build_trial import Attempt, Builder, BuildRequest, Case, Environment, Observation, Suite, run_trial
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


@dataclass(frozen=True)
class Controls:
    """Hidden revisions the proposed test must pass on (positive) and fail on (negative, defective)."""

    version: str
    cases: tuple[Control, ...]
    observe: Callable[[str, str], Observation]


@dataclass(frozen=True)
class ChallengeRun:
    attempts: Sequence[Attempt]
    condition: str | None = None
    report: str = ""


ChallengeRunner = Callable[[str, BuildRequest], ChallengeRun]


class _Anonymous(ast.NodeTransformer):
    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        node.name = "_"
        first = node.body[0] if node.body else None
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            node.body = node.body[1:]
        return self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef


def _signature(source: str) -> str:
    try:
        return ast.dump(_Anonymous().visit(ast.parse(source)))
    except SyntaxError:
        return " ".join(source.split())


def _verdict(
    arm: str, run: ChallengeRun | None, scored: dict[str, Any], checks: list[dict[str, Any]],
    budget: Budget, baseline: set[str],
) -> str:
    if run is None or scored["attempts"][0]["status"] != "built" or any(c["observed"] is None for c in checks):
        return scored["status"]
    costs = [a["cost_usd"] for a in scored["attempts"]]
    if len(costs) > budget.max_attempts or None in costs or math.fsum(costs) > budget.max_cost_usd:
        return "over-budget"
    if not (run.condition in CONDITIONS if arm == "targeted" else run.condition is None):
        return "invalid-condition"
    test = next(a.artifact for a in run.attempts if a.number == 1)
    if _signature(test) in baseline:
        return "renamed-duplicate"
    if any(c["control"] == "positive" and c["observed"] != "pass" for c in checks):
        return "false-alarm"
    if any(c["control"] == "negative" and c["observed"] != "fail" for c in checks):
        return "vacuous"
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
    """Run the general and targeted arms and score each proposed test on hidden controls.

    A hit needs a first-attempt test within budget that is no renamed baseline test, passes every
    positive control and fails every negative one. The targeted arm names exactly one condition from
    CONDITIONS; the general arm names none. The runner's report is never read.
    """
    models = [pin for pin in environment.tools if pin.startswith("model:")]
    if len(models) != 1:
        raise ValueError("both arms need one pinned model")
    if {c.defective for c in controls.cases} != {True, False}:
        raise ValueError("hidden controls need a positive and a negative case")
    cases = {}
    for control in controls.cases:
        case = Case(control.requirement, control.revision, "fail" if control.defective else "pass")
        cases[_sha256(asdict(case))] = case

    def observe(test: str, revision: str) -> Observation:
        observed = controls.observe(test, revision)
        if observed.actual not in ("pass", "fail"):
            raise ValueError("a control observation is pass or fail")
        return observed

    runs: dict[str, ChallengeRun] = {}

    def builder(arm: str) -> Builder:
        def build(request: BuildRequest) -> Sequence[Attempt]:
            runs[arm] = runner(arm, request)
            return runs[arm].attempts
        return Builder(arm, build)

    suite = Suite(controls.version, tuple(cases.values()), observe)
    trial = run_trial(record, work, environment, builder("general"), builder("targeted"), suite)
    signatures = {_signature(test) for test in baseline}
    arms = {}
    for arm in ARMS:
        scored = trial["arms"][arm]
        checks = []
        for check in scored["checks"]:
            expected = cases[check["case_sha256"]].expected
            observed = None
            if check["passed"] is not None:
                observed = expected if check["passed"] else {"pass": "fail", "fail": "pass"}[expected]
            checks.append({
                "requirement": check["requirement"], "control": "negative" if expected == "fail" else "positive",
                "expected": expected, "observed": observed,
            })
        costs = [a["cost_usd"] for a in scored["attempts"]]
        run = runs.get(arm)
        arms[arm] = {
            "verdict": _verdict(arm, run, scored, checks, budget, signatures),
            "condition": run.condition if run else None,
            "attempts": scored["attempts"],
            "spent_usd": None if None in costs else math.fsum(costs),
            "checks": checks,
        }
    return {
        "id": work.id,
        "input_sha256": trial["input_sha256"],
        "base_revision": environment.base_revision,
        "environment_sha256": trial["environment_sha256"],
        "model": models[0],
        "budget": asdict(budget),
        "controls_version": controls.version,
        "controls_sha256": trial["suite_sha256"],
        "arms": arms,
    }
