from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, NamedTuple, get_args

from lib.handoff import HEAD_SHA
from lib.qa_attribution import Attribution, Cause
from lib.qa_audit import Gap, RunIdentity
from lib.qa_storage import check_id
from lib.types import repo_slug

Label = Cause | Literal["verified"]
_LABELS = {*get_args(Cause), "verified"}


@dataclass(frozen=True)
class ClassifiedRun:
    identity: RunIdentity
    runner: str
    result: Literal["PASS", "FAIL", "PARTIAL", "BLOCKED"] | None
    scenarios: Mapping[str, Attribution | Literal["verified"] | None]
    audit: Literal["clean"] | tuple[Gap, ...]

    @property
    def gaps(self) -> tuple[Gap, ...]:
        return () if self.audit == "clean" else self.audit

    @property
    def moved(self) -> bool:
        return _moved(self.identity) or any(gap.kind == "head-moved" for gap in self.gaps)


@dataclass(frozen=True)
class OperatorRuling:
    identity: RunIdentity
    ruled_by: str
    result: Literal["PASS", "FAIL"] | None
    scenarios: Mapping[str, Label]


@dataclass(frozen=True)
class RunLink:
    project: str
    run_id: str
    head: str
    copies: int
    moved_to: tuple[str, ...]


class Count(NamedTuple):
    numerator: int
    denominator: int

    def __str__(self) -> str:
        return f"{self.numerator}/{self.denominator}"


@dataclass(frozen=True)
class Report:
    false_passes: Count
    false_failures: Count
    unlabelled_runs: Count
    unlabelled_scenarios: Count
    confusion: dict[tuple[str, str], int]
    links: tuple[RunLink, ...]


def _key(run: RunIdentity) -> tuple[str, str]:
    if not all(HEAD_SHA.fullmatch(sha) for sha in (run.head, run.base_commit, run.current_head)):
        raise ValueError("invalid QA revision")
    try:
        project = repo_slug(run.repo.lower())
    except ValueError:
        raise ValueError("invalid QA project") from None
    return project, check_id(run.run_id, "run_id")


def _moved(run: RunIdentity) -> bool:
    return not run.head.startswith(run.current_head) or run.base_commit.startswith(run.current_head)


def _predictions(run: ClassifiedRun) -> tuple[str | None, dict[str, str]]:
    labels = {gap.scenario: "missing" for gap in run.gaps if gap.scenario is not None}
    lane_gap = any(gap.scenario is None for gap in run.gaps)
    for scenario, prediction in run.scenarios.items():
        label = prediction.cause if isinstance(prediction, Attribution) else prediction
        if label is not None and label not in _LABELS:
            raise ValueError("invalid QA cause")
        if (lane_gap or scenario in labels) and label in ("verified", "product-defect", "pre-existing"):
            label = None
        labels[scenario] = label or "missing"
    return None if run.gaps else run.result, labels


def _ruling(run: ClassifiedRun, rulings: Iterable[OperatorRuling]) -> tuple[str | None, Mapping[str, Label]]:
    truth = None
    for ruling in rulings:
        identity = ruling.identity
        if identity.head != run.identity.head or identity.base_commit != run.identity.base_commit or _moved(identity):
            continue
        operator = ruling.ruled_by.strip().lower()
        if not operator or operator == run.runner.lower():
            continue
        if ruling.result not in ("PASS", "FAIL", None):
            raise ValueError("invalid operator verdict")
        if any(label not in _LABELS for label in ruling.scenarios.values()):
            raise ValueError("invalid operator cause")
        outcomes = ruling.result, ruling.scenarios
        if truth is not None and truth != outcomes:
            raise ValueError("conflicting operator rulings")
        truth = outcomes
    return truth or (None, {})


def build(
    runs: Iterable[ClassifiedRun],
    rulings: Iterable[OperatorRuling],
    *,
    runner: str | None = None,
    project: str | None = None,
    scenario: str | None = None,
) -> Report:
    """Score each audited run once and compare causes per requested scenario.

    Supply operator verdicts and causes independently of QA. Confusion keys
    pair the operator cause with the QA prediction. A scenario filter limits
    cause counts to that scenario and verdict counts to runs containing it.
    Moved heads appear only in links. Only ruled, audited passes and failures
    contribute to their respective error denominators.
    """
    by_run: dict[tuple[str, str], list[OperatorRuling]] = defaultdict(list)
    for ruling in rulings:
        if isinstance(ruling, OperatorRuling):
            by_run[_key(ruling.identity)].append(ruling)
    copies: dict[tuple[str, str], list[ClassifiedRun]] = defaultdict(list)
    for run in runs:
        copies[_key(run.identity)].append(run)

    verdicts: Counter[tuple[str | None, str]] = Counter()
    confusion: Counter[tuple[str, str]] = Counter()
    links = []
    total = unlabelled = unlabelled_scenarios = 0
    for key, group in sorted(copies.items()):
        repo, run_id = key
        first = group[0]
        identities = {(run.runner, run.identity.head, run.identity.base_commit) for run in group}
        if len(identities) != 1:
            raise ValueError("conflicting QA run identities")
        if runner is not None and runner != first.runner:
            continue
        if project is not None and project.lower() != repo:
            continue
        moved = {run.identity.current_head for run in group if run.moved}
        observations = [_predictions(run) for run in group]
        if not moved and any(row != observations[0] for row in observations[1:]):
            raise ValueError("conflicting QA predictions")
        if scenario is not None and not any(scenario in labels for _, labels in observations):
            continue
        if len(group) > 1 or moved:
            links.append(RunLink(repo, run_id, first.identity.head, len(group), tuple(sorted(moved))))
        if moved:
            continue
        result, predictions = observations[0]
        expected, causes = _ruling(first, by_run.get(key, ()))
        total += 1
        if expected is None:
            unlabelled += 1
        else:
            verdicts[result, expected] += 1
        for name, predicted in predictions.items():
            if scenario is not None and name != scenario:
                continue
            actual = causes.get(name)
            if actual is None or actual == "unknown":
                unlabelled_scenarios += 1
            else:
                confusion[actual, predicted] += 1

    return Report(
        Count(verdicts["PASS", "FAIL"], verdicts["PASS", "FAIL"] + verdicts["PASS", "PASS"]),
        Count(verdicts["FAIL", "PASS"], verdicts["FAIL", "PASS"] + verdicts["FAIL", "FAIL"]),
        Count(unlabelled, total),
        Count(unlabelled_scenarios, unlabelled_scenarios + confusion.total()),
        dict(confusion),
        tuple(links),
    )


def render(report: Report) -> str:
    lines = [
        f"False passes {report.false_passes} ruled passes",
        f"False failures {report.false_failures} ruled failures",
        f"Unlabelled runs {report.unlabelled_runs}",
        f"Unlabelled scenarios {report.unlabelled_scenarios}",
        "Operator | QA | count / operator total",
    ]
    totals: Counter[str] = Counter()
    for (actual, _), count in report.confusion.items():
        totals[actual] += count
    for (actual, predicted), count in sorted(report.confusion.items()):
        lines.append(f"{actual} | {predicted} | {count}/{totals[actual]}")
    return "\n".join(lines) + "\n"
