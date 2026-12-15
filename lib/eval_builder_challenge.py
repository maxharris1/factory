from __future__ import annotations

import ast
import copy
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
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
    condition: str | None = None


@dataclass(frozen=True)
class Controls:
    """Hidden revisions the proposed test must pass on (positive) and fail on (negative, defective).

    Each negative control names the one condition from CONDITIONS its defect varies.
    """

    version: str
    cases: tuple[Control, ...]
    observe: Callable[[str, str], Observation]


@dataclass(frozen=True)
class ChallengeRun:
    attempts: Sequence[Attempt]
    condition: str | None = None
    report: str = ""


ChallengeRunner = Callable[[str, BuildRequest], ChallengeRun]


_Test = ast.FunctionDef | ast.AsyncFunctionDef


def _parse(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except SyntaxError:
        return None


def _tests(module: ast.Module) -> list[tuple[ast.ClassDef | None, _Test]]:
    return [
        (holder, node)
        for holder, body in [(None, module.body)] + [(n, n.body) for n in module.body if isinstance(n, ast.ClassDef)]
        for node in body if isinstance(node, _Test) and node.name.startswith("test")
    ]


_COLLECTION_HOOKS = frozenset({
    "*", "__test__", "pytestmark", "pytest_plugins", "pytest_generate_tests", "load_tests",
    "globals", "vars", "exec", "eval", "setattr", "__import__", "modules",
})


def _names(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        return [node.attr]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.alias):
        return node.name.split(".") + ([node.asname] if node.asname else [])
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return list(node.names)
    return []


def _one_test(module: ast.Module) -> _Test | None:
    """Return the one test pytest collects from the module, or None when it may collect any other count.

    Anything that can add, alias, parametrize or hide a test outside its own body rejects the source.
    """
    tests = _tests(module)
    if len(tests) != 1:
        return None
    holder, test = tests[0]
    stack: list[ast.AST] = [module]
    outside: list[ast.AST] = []
    while stack:
        node = stack.pop()
        outside.append(node)
        if node is not test:
            stack.extend(ast.iter_child_nodes(node))
    names = [name for node in outside for name in _names(node)]
    allowed = sorted([test.name] + ([holder.name] if holder else []))
    if (
        test.decorator_list
        or sorted(name for name in names if name.lower().startswith("test")) != allowed
        or _COLLECTION_HOOKS.intersection(names)
        or any(isinstance(n, ast.ClassDef) and (n.bases or n.keywords or n.decorator_list) for n in outside)
        or any(isinstance(n, ast.keyword) and n.arg in (None, "params") for n in outside)
    ):
        return None
    return test


def _bound(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
        return node.id
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return node.name
    if isinstance(node, ast.alias):
        return node.asname or node.name.partition(".")[0]
    return None


def _binds(stmt: ast.stmt) -> set[str]:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {stmt.name}
    return {name for node in ast.walk(stmt) if not isinstance(node, ast.arg) and (name := _bound(node)) is not None}


def _signature(test: _Test, module: ast.Module) -> str:
    """Dump one test and the module statements it reads, transitively.

    The test's name and docstring are dropped and every name these bind is made anonymous, so renaming a
    test, its locals or the module constants and helpers it reads keeps the signature, and changing
    their values changes it.
    """
    bindings = [(stmt, _binds(stmt)) for stmt in module.body if stmt is not test]
    used: set[int] = set()
    nodes: list[ast.AST] = [copy.deepcopy(test)]
    for node in nodes:
        for load in ast.walk(node):
            if isinstance(load, ast.Name) and isinstance(load.ctx, ast.Load):
                for stmt, bound in bindings:
                    if load.id in bound and id(stmt) not in used:
                        used.add(id(stmt))
                        nodes.append(copy.deepcopy(stmt))
    test = nodes[0]
    test.name = "_"
    first = test.body[0]
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        test.body = test.body[1:]
    names: dict[str, str] = {}
    for node in (n for root in nodes for n in ast.walk(root)):
        name = _bound(node)
        if name is not None and node is not test:
            names.setdefault(name, f"_{len(names)}")
    for node in (n for root in nodes for n in ast.walk(root)):
        if isinstance(node, ast.Name) and node.id in names:
            node.id = names[node.id]
        elif isinstance(node, ast.arg) and node.arg in names:
            node.arg = names[node.arg]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not test:
            node.name = names[node.name]
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name in names:
            node.name = names[node.name]
        elif isinstance(node, ast.alias):
            node.asname = names[node.asname or node.name.partition(".")[0]]
    return "\n".join(ast.dump(node) for node in nodes)


def _usd(costs: Sequence[float]) -> Decimal:
    return sum((Decimal(str(cost)) for cost in costs), Decimal(0))


def _verdict(
    arm: str, run: ChallengeRun | None, scored: dict[str, Any], checks: list[dict[str, Any]],
    budget: Budget, baseline: set[str],
) -> str:
    if run is None or scored["attempts"][0]["status"] != "built" or any(c["observed"] is None for c in checks):
        return scored["status"]
    costs = [a["cost_usd"] for a in scored["attempts"]]
    if len(costs) > budget.max_attempts or None in costs or _usd(costs) > _usd([budget.max_cost_usd]):
        return "over-budget"
    targeted = arm == "targeted"
    if not (run.condition in CONDITIONS if targeted else run.condition is None):
        return "invalid-condition"
    negatives = [c for c in checks if c["control"] == "negative" and (not targeted or c["condition"] == run.condition)]
    if not negatives:
        return "invalid-condition"
    module = _parse(next(a.artifact for a in run.attempts if a.number == 1))
    test = None if module is None else _one_test(module)
    if test is None:
        return "not-one-test"
    if _signature(test, module) in baseline:
        return "renamed-duplicate"
    if any(c["control"] == "positive" and c["observed"] != "pass" for c in checks):
        return "false-alarm"
    if any(c["observed"] != "fail" for c in negatives):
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

    A hit needs a first-attempt source from which pytest collects exactly one test, within budget, that
    is no baseline test with its names changed, and that passes every positive control. The general arm names no
    condition and must fail every negative control. The targeted arm names exactly one condition from
    CONDITIONS and must fail the negative controls of that condition, of which there is at least one.
    The runner's report is never read.
    """
    models = [pin for pin in environment.tools if pin.startswith("model:")]
    if len(models) != 1 or not models[0].removeprefix("model:").strip():
        raise ValueError("both arms need one pinned model")
    if {c.defective for c in controls.cases} != {True, False}:
        raise ValueError("hidden controls need a positive and a negative case")
    if any((c.condition not in CONDITIONS) if c.defective else (c.condition is not None) for c in controls.cases):
        raise ValueError("each negative control names one condition and each positive control none")
    cases: dict[str, Case] = {}
    conditions: dict[str, str | None] = {}
    for control in controls.cases:
        case = Case(control.requirement, control.revision, "fail" if control.defective else "pass")
        key = _sha256(asdict(case))
        if conditions.setdefault(key, control.condition) != control.condition:
            raise ValueError("a hidden control names one condition")
        cases[key] = case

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
    modules = [module for module in map(_parse, baseline) if module is not None]
    signatures = {_signature(test, module) for module in modules for _, test in _tests(module)}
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
                "condition": conditions[check["case_sha256"]], "expected": expected, "observed": observed,
            })
        costs = [a["cost_usd"] for a in scored["attempts"]]
        run = runs.get(arm)
        arms[arm] = {
            "verdict": _verdict(arm, run, scored, checks, budget, signatures),
            "condition": run.condition if run else None,
            "attempts": scored["attempts"],
            "spent_usd": None if None in costs else float(_usd(costs)),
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
