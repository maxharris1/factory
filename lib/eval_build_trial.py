from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal, NoReturn

from lib.experiment_replay import AsOfInput, WorkItem, _at, _sha256, as_of_input


@dataclass(frozen=True)
class Environment:
    base_revision: str
    fixtures: tuple[str, ...]
    tools: tuple[str, ...]
    timeout_seconds: int
    max_tokens: int

    def __post_init__(self) -> None:
        limits = (self.timeout_seconds, self.max_tokens)
        if not self.base_revision.strip() or any(type(n) is not int or n <= 0 for n in limits):
            raise ValueError("a trial requires an initial revision and positive limits")
        for name in ("fixtures", "tools"):
            pins = tuple(getattr(self, name))
            if any(not isinstance(pin, str) or not pin.strip() for pin in pins):
                raise ValueError(f"invalid {name} pin")
            object.__setattr__(self, name, pins)


@dataclass(frozen=True)
class BuildRequest:
    inputs: AsOfInput
    environment: Environment

    def publish(self, artifact: str) -> NoReturn:
        raise PermissionError("trial builds cannot publish")

    def dispatch(self, work_id: str) -> NoReturn:
        raise PermissionError("trial builds cannot dispatch")


@dataclass(frozen=True)
class Attempt:
    number: int
    cost_usd: float | None
    artifact: str | None = None
    status: Literal["built", "setup_failure", "timeout", "product_failure"] = "built"


@dataclass(frozen=True)
class Builder:
    name: str
    run: Callable[[BuildRequest], Sequence[Attempt]]


@dataclass(frozen=True)
class Case:
    requirement: str
    probe: str
    expected: str


@dataclass(frozen=True)
class Observation:
    actual: str
    cost_usd: float | None


@dataclass(frozen=True)
class Suite:
    version: str
    cases: tuple[Case, ...]
    observe: Callable[[str, str], Observation]

    def __post_init__(self) -> None:
        object.__setattr__(self, "cases", tuple(self.cases))


def _cost(values: Sequence[float | None]) -> float | None:
    known = [value for value in values if value is not None]
    if any(isinstance(v, bool) or not math.isfinite(v) or v < 0 for v in known):
        raise ValueError("invalid trial cost")
    return math.fsum(known) if len(known) == len(values) else None


def _build(builder: Builder, request: BuildRequest) -> list[Attempt]:
    try:
        attempts = list(builder.run(request))
    except TimeoutError:
        return [Attempt(1, None, status="timeout")]
    except Exception:
        return [Attempt(1, None, status="setup_failure")]
    if not attempts:
        raise ValueError("missing first attempt")
    attempts.sort(key=lambda a: a.number)
    for number, attempt in enumerate(attempts, 1):
        if type(attempt.number) is not int or attempt.number != number:
            raise ValueError("expected consecutive attempts starting at 1")
        if attempt.status not in ("built", "setup_failure", "timeout", "product_failure"):
            raise ValueError("invalid attempt status")
        if attempt.status == "built" and not attempt.artifact:
            raise ValueError("built attempt requires an artifact")
    return attempts


def _score(attempts: list[Attempt], suite: Suite) -> dict[str, Any]:
    first = attempts[0]
    checks: list[dict[str, Any]] = []
    status: str = first.status
    if first.status == "built":
        assert first.artifact is not None
        status = "passed"
        for case in suite.cases:
            check = {"requirement": case.requirement, "case_sha256": _sha256(asdict(case))}
            try:
                observed = suite.observe(first.artifact, case.probe)
            except Exception as error:
                status = "timeout" if isinstance(error, TimeoutError) else "setup_failure"
                checks.append({**check, "passed": None, "error": type(error).__name__, "cost_usd": None})
                break
            passed = observed.actual == case.expected
            checks.append({
                **check, "passed": passed, "actual_sha256": _sha256(observed.actual), "cost_usd": observed.cost_usd,
            })
            if not passed:
                status = "product_failure"
    return {
        "status": status,
        "attempts": [
            {
                "number": a.number, "status": a.status, "cost_usd": a.cost_usd,
                "artifact_sha256": _sha256(a.artifact) if a.artifact is not None else None,
            }
            for a in attempts
        ],
        "checks": checks,
        "cost_usd": _cost([a.cost_usd for a in attempts] + [c["cost_usd"] for c in checks]),
    }


def run_trial(
    record: Mapping[str, object],
    work: WorkItem,
    environment: Environment,
    left: Builder,
    right: Builder,
    suite: Suite,
) -> dict[str, Any]:
    """Compare two trusted offline runners with a versioned, independent observer.

    Runners supply numbered recordings including timeouts and retries. Each cost
    covers just that attempt or observation. Missing costs make the total unknown.
    Return product mismatches as observations. Exceptions signal a timeout or
    setup failure. Callbacks run in process and must enforce their own resource limits.
    """
    if record["id"] != work.id:
        raise ValueError("work id mismatch")
    if _at(work.recorded_at, "recorded_at") > _at(record["shipped_at"], "shipped_at"):
        raise ValueError("work recorded after shipment")
    if not left.name.strip() or not right.name.strip() or left.name == right.name:
        raise ValueError("a trial requires two distinct builder names")
    inputs = as_of_input(record, work)
    if any(v is not None and not isinstance(v, (str, int, float)) for v in inputs.record.values()):
        raise ValueError("replay metadata must be scalar")
    if not suite.version.strip():
        raise ValueError("a trial requires a versioned suite")
    if not suite.cases or {case.requirement for case in suite.cases} != set(inputs.criteria):
        raise ValueError("hidden checks must cover every requirement")

    builds = {builder.name: _build(builder, BuildRequest(inputs, environment)) for builder in (left, right)}
    arms = {name: _score(attempts, suite) for name, attempts in builds.items()}
    counts = Counter(arm["status"] for arm in arms.values())
    total = _cost([arm["cost_usd"] for arm in arms.values()])
    passed = counts["passed"]
    return {
        "id": work.id,
        "input_sha256": inputs.sha256(),
        "base_revision": environment.base_revision,
        "environment_sha256": _sha256(asdict(environment)),
        "suite_version": suite.version,
        "suite_sha256": _sha256({"version": suite.version, "cases": [asdict(c) for c in suite.cases]}),
        "arms": arms,
        "summary": {
            "assigned": len(arms),
            "passed": passed,
            "product_failure": counts["product_failure"],
            "setup_failure": counts["setup_failure"],
            "timeout": counts["timeout"],
            "first_build_pass_rate": passed / len(arms),
            "total_cost_usd": total,
            "cost_per_verified_outcome_usd": total / passed if passed and total is not None else None,
        },
    }
