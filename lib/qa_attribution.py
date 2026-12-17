from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from lib.evidence.receipt import EvidenceReceipt, verify
from lib.intent_snapshot import IntentSnapshot
from lib.qa_audit import AskedScenario, Gap, LaneEvidence, RunIdentity, audit_observation, canonical_path
from lib.qa_storage import lane_prefix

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

    @property
    def product_failure(self) -> bool:
        return self.result == "failed" and self.cause == "product"


def scenario_result(entry: Mapping) -> ScenarioResult:
    observed = entry.get("observed")
    if not isinstance(observed, str) or not observed.strip():
        findings = entry.get("findings")
        if isinstance(findings, list) and findings and isinstance(findings[0], dict):
            observed = findings[0].get("observed")
    text = observed.strip() if isinstance(observed, str) else ""
    return ScenarioResult(entry["id"], entry["result"], text, entry.get("cause"))


def failure_match(head: ScenarioResult, base: ScenarioResult) -> Literal["same", "different", "incomplete"]:
    if not head.product_failure or not base.product_failure or not head.id.strip() or head.id != base.id:
        return "incomplete"
    current, previous = head.observed.strip(), base.observed.strip()
    if not current or not previous:
        return "incomplete"
    return "same" if current == previous else "different"


def observation_digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()[:12]


@dataclass(frozen=True)
class LaneChecks:
    boot: Check | None = None
    fixture: Check | None = None
    app: ScenarioResult | None = None
    artifact: Check | None = None
    gaps: tuple[Gap, ...] = ()


@dataclass(frozen=True)
class LaneProof:
    evidence: LaneEvidence
    boot: Check
    fixture: Check
    fixture_id: str | None
    receipt: EvidenceReceipt | None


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
    if app.product_failure or (app.result == "verified" and app.cause is None):
        return app
    return _unknown(f"{revision} {app.id} {app.result} (cause {app.cause}): {app.observed}")


def attribute_failure(head: LaneChecks, base: LaneChecks | None = None, *, new_journey: bool = False) -> Attribution:
    current = _assess("head", head)
    if isinstance(current, Attribution):
        return current
    detail = f"head {current.id} {current.result}: {current.observed}"
    if current.result != "failed":
        return _unknown(detail)
    if base is None:
        if new_journey:
            return _unknown(f"{detail} | new journey without a baseline")
        return _unknown(f"{detail} | no base observation")
    previous = _assess("base", base)
    if isinstance(previous, Attribution):
        return previous
    comparison = f"{detail} | base {previous.id} {previous.result}: {previous.observed}"
    if current.id != previous.id:
        return _unknown(comparison)
    if previous.result == "verified" and current.observed.strip() != previous.observed.strip():
        return Attribution("product-defect", "builder", comparison)
    if failure_match(current, previous) == "same":
        return Attribution("pre-existing", "product-owner", comparison)
    return _unknown(comparison)


def attribute_run_failure(
    scenario: AskedScenario,
    head: LaneProof,
    base: LaneProof | None = None,
    *,
    run: RunIdentity,
    snapshot: IntentSnapshot,
    now: int,
    fetch: Callable[[str], bytes | None],
    new_journey: bool = False,
) -> Attribution:
    def checks(side: Literal["head", "base"], proof: LaneProof) -> tuple[LaneChecks, EvidenceReceipt] | Attribution:
        lane, receipt = proof.evidence, proof.receipt
        if receipt is None:
            return _unknown(f"{side} missing receipt")
        audited = audit_observation(run, side, lane, scenario, receipt.sha256)
        if isinstance(audited, str):
            return _unknown(f"{side} evidence rejected ({audited})")
        entry = audited.entry
        try:
            prefix = lane_prefix(run.repo, run.run_id, lane.lane)
        except ValueError:
            return _unknown(f"{side} invalid evidence location")
        key = prefix + canonical_path(scenario.pass_output)
        if receipt.kind != "test-result" or receipt.object_key != key or receipt.observation != entry.get("observed"):
            return _unknown(f"{side} receipt does not match the scenario observation")
        commit = run.head if side == "head" else run.base_commit
        verified = verify(receipt, snapshot=snapshot, head=commit, fetch=fetch, now=now)
        if verified.status != "verified" or verified.requirement is None:
            return _unknown(f"{side} receipt {verified.status}")
        if verified.requirement.ac != entry.get("criterion"):
            return _unknown(f"{side} wrong criterion")
        for path, digest in audited.media.items():
            content = fetch(prefix + path)
            if not content or hashlib.sha256(content).hexdigest() != digest:
                return _unknown(f"{side} missing or mismatched artifact {path}")
        app = ScenarioResult(scenario.id, entry["result"], receipt.observation, entry.get("cause"))
        return LaneChecks(proof.boot, proof.fixture, app, Check(True, key)), receipt

    current = checks("head", head)
    if isinstance(current, Attribution):
        return current
    head_checks, head_receipt = current
    if base is None:
        return attribute_failure(head_checks, new_journey=new_journey)
    previous = checks("base", base)
    if isinstance(previous, Attribution):
        return previous
    base_checks, base_receipt = previous
    if not head.fixture_id or not head.fixture_id.strip() or head.fixture_id != base.fixture_id:
        return _unknown("head and base need the same fixture")
    if head.evidence.method != base.evidence.method or head.evidence.lane == base.evidence.lane:
        return _unknown("head and base need distinct lanes running the same method")
    if head_receipt.environment != base_receipt.environment or head_receipt.requirement_id != base_receipt.requirement_id:
        return _unknown("head and base need the same environment and requirement")
    return attribute_failure(head_checks, base_checks)
