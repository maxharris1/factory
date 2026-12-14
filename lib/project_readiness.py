"""Whether a fresh lane can build, run and validate a project under its selected profile.

Readiness only reports and never changes `qa.gate`; promotion keeps the bar in docs/architecture/qa.md.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from lib.project_manifest import ProjectManifest

READY = "ready"
MISSING = "missing"
FAILED = "failed"
INAPPLICABLE = "inapplicable"

CHECKS = (
    "config", "installation", "build", "checks", "app", "data",
    "browser", "evidence", "isolation", "pilot",
)
_SERVICE_CHECKS = frozenset({"app", "data", "browser"})
_SERVICE_PROFILES = frozenset({"full-stack", "supabase"})
CLEAN_RUNS_NEEDED = 3

_REMEDIES = {
    "config": "run `orch check-config` and fix each finding in orch.yml, factory.md and the project manifest",
    "installation": "install dependencies with qa.setup in a fresh lane checkout and link the passing log",
    "build": "build the project in a fresh lane checkout and link the passing build log",
    "checks": "run the project's tests and linters in the lane and link the passing run",
    "app": "run qa.lane.boot and every qa.lane.doctor command in the lane and link a passing probe",
    "data": "load qa.fixtures.load into a disposable database the lane owns and link a probe that reads it back",
    "browser": "open qa.lane.base_url in the lane's browser and link its captured console and network logs",
    "evidence": "run `orch qa smoke --repo {repo} --runner <runner>` until its evidence write passes and link it",
    "isolation": "run two lanes at once and link proof that each kept its own checkout, ports and datastore",
    "pilot": (
        "let the dispatcher queue a QA run on a qa.runners lane at a real PR head with live scenarios, "
        "and link its `kind=qa result=PASS` comment with stored evidence; a smoke or manual rehearsal does not count"
    ),
}


@dataclass(frozen=True)
class Proof:
    check: str
    ok: bool
    link: str
    detail: str = ""

    def __post_init__(self) -> None:
        if not self.link.strip():
            raise ValueError(f"{self.check} proof needs a link")


@dataclass(frozen=True)
class QaRun:
    link: str
    source: Literal["dispatched", "smoke", "manual"]
    result: Literal["PASS", "FAIL", "BLOCKED", "PARTIAL"]
    configured_lane: bool
    live_scenarios: bool
    evidence_stored: bool
    env_failed: bool = False

    def __post_init__(self) -> None:
        if not self.link.strip():
            raise ValueError("a QA run needs a link")

    @property
    def clean(self) -> bool:
        return (
            self.source == "dispatched"
            and self.configured_lane
            and self.live_scenarios
            and self.result == "PASS"
            and not self.env_failed
        )

    def stand_in_reason(self) -> str | None:
        if self.source != "dispatched":
            return f"a {self.source} rehearsal that no dispatcher queued"
        if not self.configured_lane:
            return "not on the configured lane"
        if not self.live_scenarios:
            return "drove no live scenarios"
        if self.result != "PASS":
            return f"result {self.result}"
        if not self.evidence_stored:
            return "stored no evidence"
        return None


@dataclass(frozen=True)
class Item:
    check: str
    status: str
    links: tuple[str, ...] = ()
    detail: str = ""
    remedy: str | None = None


@dataclass(frozen=True)
class Promotion:
    real_proof: str | None
    clean_runs: tuple[str, ...]
    needed: int = CLEAN_RUNS_NEEDED
    operator_approval_required: bool = True

    @property
    def bar_met(self) -> bool:
        return self.real_proof is not None and len(self.clean_runs) >= self.needed


@dataclass(frozen=True)
class Readiness:
    items: tuple[Item, ...]
    promotion: Promotion

    @property
    def ready(self) -> bool:
        return all(item.status in (READY, INAPPLICABLE) for item in self.items)

    @property
    def remediation(self) -> tuple[tuple[str, str], ...]:
        return tuple((item.check, item.remedy) for item in self.items if item.remedy)

    def item(self, check: str) -> Item:
        return next(item for item in self.items if item.check == check)


def assess(manifest: ProjectManifest, proofs: Iterable[Proof], runs: Iterable[QaRun]) -> Readiness:
    """`runs` is oldest first."""
    by_check: dict[str, list[Proof]] = {}
    for proof in proofs:
        if proof.check not in CHECKS or proof.check == "pilot":
            raise ValueError(f"unknown readiness check {proof.check!r}")
        by_check.setdefault(proof.check, []).append(proof)
    runs = tuple(runs)
    seen: set[str] = set()
    for run in runs:
        link = run.link.strip()
        if link in seen:
            raise ValueError(f"QA run {link} is listed more than once")
        seen.add(link)
    services = manifest.verification.profile in _SERVICE_PROFILES
    items = []
    for check in CHECKS:
        remedy = _REMEDIES[check].format(repo=manifest.repos[0].repo)
        if check in _SERVICE_CHECKS and not services:
            items.append(Item(check, INAPPLICABLE))
        elif check == "pilot":
            items.append(_pilot(runs, remedy))
        else:
            items.append(_from_proofs(check, by_check.get(check, []), remedy))
    return Readiness(tuple(items), _promotion(runs))


def _from_proofs(check: str, proofs: list[Proof], remedy: str) -> Item:
    links = tuple(proof.link for proof in proofs)
    if not proofs:
        return Item(check, MISSING, detail="no proof has run", remedy=remedy)
    failed = next((proof for proof in proofs if not proof.ok), None)
    if failed is not None:
        return Item(check, FAILED, links, failed.detail, remedy)
    return Item(check, READY, links, proofs[-1].detail)


def _pilot(runs: tuple[QaRun, ...], remedy: str) -> Item:
    real = next((run for run in runs if run.stand_in_reason() is None), None)
    if real is not None:
        return Item("pilot", READY, (real.link,), "dispatched real-lane proof")
    links = tuple(run.link for run in runs)
    if not runs:
        return Item("pilot", MISSING, detail="no QA run has been recorded", remedy=remedy)
    reasons = "; ".join(f"{run.link}: {run.stand_in_reason()}" for run in runs)
    failed = any(run.source == "dispatched" and run.result in ("FAIL", "BLOCKED") for run in runs)
    return Item("pilot", FAILED if failed else MISSING, links, f"no run counts as a pilot: {reasons}", remedy)


def _promotion(runs: tuple[QaRun, ...]) -> Promotion:
    real: str | None = None
    clean: list[str] = []
    for run in runs:
        if real is None:
            if run.stand_in_reason() is None:
                real = run.link
        elif run.clean:
            clean.append(run.link)
        elif run.source == "dispatched":
            clean = []
    return Promotion(real, tuple(clean))
