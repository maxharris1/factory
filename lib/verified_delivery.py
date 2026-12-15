from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from lib import epoch, eval_route_outcomes, eval_route_units, initiative_acceptance, post_ship
from lib.evidence.receipt import Verification
from lib.initiative_acceptance import AcceptanceRun, Check
from lib.initiative_evidence import Proof
from lib.initiative_requirements import Initiative

DeliveryOutcome = Literal["verified", "missing_proof", "failed", "pending"]
Production = Literal["clean", "escaped", "observing", "unknown"]
_PRODUCTION: dict[str, Production] = {
    "verified": "clean",
    "escaped": "escaped",
    "immature": "observing",
    "unadjudicated": "unknown",
}


@dataclass(frozen=True)
class AcceptanceSpec:
    initiative: Initiative
    integrated_head: str | None
    merged_slices: tuple[str, ...]
    slice_evidence: tuple[Proof, ...] = ()
    checks: tuple[Check, ...] = ()
    history: tuple[AcceptanceRun, ...] = ()


@dataclass(frozen=True)
class UnitDelivery:
    project: str
    allocation_key: str
    work_keys: tuple[str, ...]
    distinct_attempts: int
    cost_usd: float | None
    known_cost_usd: float
    merged: bool
    outcome: DeliveryOutcome
    acceptance_run: AcceptanceRun | None
    production: Production | None


@dataclass(frozen=True)
class DeliveryCounts:
    assigned: int
    merged: int
    verified: int
    missing_proof: int
    failed: int
    pending: int

    @property
    def merged_unverified(self) -> int:
        return self.merged - self.verified


@dataclass(frozen=True)
class VerifiedDeliverySnapshot:
    cutoff: float
    observation_window_seconds: int
    units: tuple[UnitDelivery, ...]
    unresolved: tuple[eval_route_units.UnresolvedRow, ...]
    counts: DeliveryCounts
    known_cost_usd: float
    total_cost_usd: float | None

    @property
    def verified_fraction(self) -> float | None:
        return self.counts.verified / self.counts.assigned if self.counts.assigned else None


def _at_cutoff(row: Mapping[str, Any], cutoff: float) -> Mapping[str, Any]:
    shipped = epoch.cell(row.get("shipped_at"))
    observed = row.get("observed_seconds")
    if shipped is None:
        if str(row.get("status")).strip().lower() in {"complete", "completed", "done", "passed", "succeeded"}:
            return {**row, "status": "pending"}
        if observed is None and row.get("post_ship_source"):
            return {**row, "post_ship_source": "undated"}
        return row
    if shipped > cutoff:
        return {**row, "status": "pending", "shipped_at": None, "post_ship_source": None}
    if isinstance(observed, (int, float)) and observed > cutoff - shipped:
        return {**row, "observed_seconds": cutoff - shipped}
    return row


def _work_key(project: object, work_key: object) -> tuple[str | None, str | None]:
    return eval_route_outcomes._norm_project(project), eval_route_outcomes._norm_text(work_key)


def _within_window(
    record: post_ship.Outcome, ships: Mapping[tuple[str | None, str | None], float], window: int
) -> post_ship.Outcome:
    ship = ships.get(_work_key(*record.key))
    if record.regressed and ship is not None and record.settled_at > ship + window:
        return post_ship.Outcome(record.key, ship + window, False, False, False)
    return record


def _unexpired(check: Check, cutoff: float) -> Check:
    receipt = check.verification.receipt
    if receipt is not None and receipt.expires_at is not None and receipt.expires_at <= cutoff:
        return replace(check, verification=Verification("expired"))
    return check


def _classify(
    unit: eval_route_outcomes.UnitOutcome,
    spec: AcceptanceSpec | None,
    cutoff: float,
) -> tuple[bool, DeliveryOutcome, AcceptanceRun | None]:
    if unit.status == "lost":
        return False, "failed", None
    if unit.status == "pending":
        return False, "pending", None
    if unit.status != "complete":
        return False, "missing_proof", None
    if unit.delivery_status == "escaped":
        return True, "failed", None
    if spec is None or unit.allocation_key not in {
        f"initiative:{spec.initiative.id}",
        f"parent:{unit.project}:{spec.initiative.id}",
    }:
        return True, "missing_proof", None
    if set(spec.merged_slices) != {s.id for s in spec.initiative.slices}:
        return False, "pending", None
    if spec.integrated_head is None or not spec.initiative.outcomes:
        return True, "missing_proof", None

    run = initiative_acceptance.accept(
        spec.initiative,
        spec.slice_evidence,
        [_unexpired(check, cutoff) for check in spec.checks],
        head=spec.integrated_head,
        merged=spec.merged_slices,
        history=spec.history,
    )[-1]
    if any(v.status in ("failed", "conflict") for v in run.gaps):
        return True, "failed", run
    if not run.passed:
        return True, "missing_proof", run
    if unit.delivery_status == "immature":
        return True, "pending", run
    if not unit.verified_delivery:
        return True, "missing_proof", run
    return True, "verified", run


def evaluate(
    rows: Iterable[Mapping[str, Any]],
    *,
    cutoff: float | str,
    acceptance: Mapping[tuple[str, str], AcceptanceSpec] | None = None,
    post_ship_records: Iterable[post_ship.Outcome] = (),
    observation_window_seconds: int = post_ship.OBSERVED_SECONDS,
) -> VerifiedDeliverySnapshot:
    cutoff_ts = epoch.cell(cutoff)
    if cutoff_ts is None:
        raise ValueError("a fixed cutoff is required")
    observed = [_at_cutoff(row, cutoff_ts) for row in rows]
    ships: dict[tuple[str | None, str | None], float] = {}
    for row in observed:
        if (shipped := epoch.cell(row.get("shipped_at"))) is not None:
            key = _work_key(
                eval_route_outcomes._first_present(row, "project", "repo"),
                eval_route_outcomes._first_present(row, "work_key", "ticket_id", "ticket", "work_id"),
            )
            ships[key] = min(shipped, ships.get(key, shipped))
    report = eval_route_outcomes.build(
        observed,
        cutoff=cutoff_ts,
        maturity_seconds=observation_window_seconds,
        post_ship_records=[_within_window(record, ships, observation_window_seconds) for record in post_ship_records],
        pricing={},
    )
    specs = acceptance or {}
    units = []
    for unit in report.units:
        if not unit.assigned:
            continue
        merged, outcome, run = _classify(unit, specs.get((unit.project, unit.allocation_key)), cutoff_ts)
        units.append(
            UnitDelivery(
                project=unit.project,
                allocation_key=unit.allocation_key,
                work_keys=unit.work_keys,
                distinct_attempts=unit.distinct_attempts,
                cost_usd=unit.cost_usd,
                known_cost_usd=unit.known_cost_usd,
                merged=merged,
                outcome=outcome,
                acceptance_run=run,
                production=_PRODUCTION.get(unit.delivery_status) if merged else None,
            )
        )

    outcomes = Counter(unit.outcome for unit in units)
    counts = DeliveryCounts(
        assigned=len(units),
        merged=sum(unit.merged for unit in units),
        verified=outcomes["verified"],
        missing_proof=outcomes["missing_proof"],
        failed=outcomes["failed"],
        pending=outcomes["pending"],
    )
    known = round(math.fsum(unit.known_cost_usd for unit in units), 6)
    total = known if units and all(unit.cost_usd is not None for unit in units) else None
    return VerifiedDeliverySnapshot(
        cutoff_ts, observation_window_seconds, tuple(units), report.unresolved, counts, known, total,
    )
