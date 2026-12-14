from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from lib.qa_audit import Gap

Cause = Literal["product-defect", "pre-existing", "setup-failure", "fixture-unavailable", "invalid-evidence", "unknown"]
Role = Literal["builder", "product-owner", "lane-operator", "fixture-owner", "qa"]


@dataclass(frozen=True)
class Check:
    ok: bool
    detail: str


@dataclass(frozen=True)
class ScenarioResult:
    id: str
    result: Literal["verified", "failed", "inconclusive", "needs-human"]
    observed: str
    cause: Literal["product", "drift"] | None = None


@dataclass(frozen=True)
class LaneChecks:
    boot: Check | None = None
    fixture: Check | None = None
    app: ScenarioResult | None = None
    artifact: Check | None = None
    gaps: tuple[Gap, ...] = ()


@dataclass(frozen=True)
class Attribution:
    cause: Cause
    role: Role
    observation: str

    @property
    def inconclusive(self) -> bool:
        return self.cause not in ("product-defect", "pre-existing")


def _unknown(observation: str) -> Attribution:
    return Attribution("unknown", "qa", observation)


def _assess(revision: str, lane: LaneChecks) -> Attribution | ScenarioResult:
    problems: list[Attribution] = []
    missing = []
    checks: tuple[tuple[str, Check | None, Cause, Role], ...] = (
        ("boot", lane.boot, "setup-failure", "lane-operator"),
        ("fixture", lane.fixture, "fixture-unavailable", "fixture-owner"),
        ("artifact", lane.artifact, "invalid-evidence", "qa"),
    )
    for name, check, cause, role in checks:
        if check is None or not check.detail.strip():
            missing.append(name)
        elif not check.ok:
            problems.append(Attribution(cause, role, f"{revision} {name}: {check.detail}"))
    for gap in lane.gaps:
        detail = f"{revision} {gap.kind}: {gap.detail}"
        if gap.kind == "scenario-missing":
            missing.append(gap.detail)
        elif gap.kind == "head-moved":
            problems.append(_unknown(detail))
        else:
            problems.append(Attribution("invalid-evidence", "qa", detail))

    app = lane.app
    if problems:
        causes = {problem.cause for problem in problems}
        details = " | ".join(problem.observation for problem in problems)
        if causes & {"setup-failure", "fixture-unavailable"} and app and app.result in ("verified", "failed"):
            return _unknown(f"{details} conflicts with {app.id} {app.result}: {app.observed}")
        if len(causes) > 1:
            return _unknown(details)
        return Attribution(problems[0].cause, problems[0].role, details)

    if missing:
        return _unknown(f"{revision} missing observations: {', '.join(missing)}")
    if app is None or not app.observed.strip() or not app.id.strip():
        return _unknown(f"{revision} missing app observation or scenario id")
    if (app.result == "failed" and app.cause == "product") or (app.result == "verified" and app.cause is None):
        return app
    return _unknown(f"{revision} {app.id} {app.result} (cause {app.cause}): {app.observed}")


def attribute_failure(head: LaneChecks, base: LaneChecks | None = None) -> Attribution:
    current = _assess("head", head)
    if isinstance(current, Attribution):
        return current
    detail = f"head {current.id} {current.result}: {current.observed}"
    if current.result != "failed":
        return _unknown(detail)
    if base is None:
        return _unknown(f"{detail} | no base observation")
    previous = _assess("base", base)
    if isinstance(previous, Attribution):
        return previous
    comparison = f"{detail} | base {previous.id} {previous.result}: {previous.observed}"
    if current.id != previous.id:
        return _unknown(comparison)
    same_observation = current.observed.strip() == previous.observed.strip()
    if previous.result == "verified" and not same_observation:
        return Attribution("product-defect", "builder", comparison)
    if previous.result == "failed" and same_observation:
        return Attribution("pre-existing", "product-owner", comparison)
    return _unknown(comparison)
