from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

from lib import epoch, eval_route_outcomes, eval_route_units, initiative_acceptance, post_ship
from lib.evidence.receipt import Verification
from lib.initiative_acceptance import AcceptanceRun, Check
from lib.initiative_evidence import Proof
from lib.initiative_requirements import Initiative

DeliveryOutcome = Literal["verified", "missing_proof", "failed", "pending"]
Production = Literal["clean", "escaped", "observing", "unknown"]
_PRODUCTION_VALUES = frozenset({"clean", "escaped", "observing", "unknown"})
_PRODUCTION_TIE_ORDER: dict[Production, int] = {
    "clean": 0,
    "observing": 1,
    "unknown": 2,
    "escaped": 3,
}


@dataclass(frozen=True)
class ReleaseObservation:
    project: str
    work_key: str
    status: Production
    observed_at: float | str
    occurred_at: float | str | None = None
    confirmed: bool = True
    independent: bool = True
    relevant: bool = True
    head: str | None = None

    def __post_init__(self) -> None:
        if self.status not in _PRODUCTION_VALUES:
            raise ValueError(f"unknown production status: {self.status!r}")


@dataclass(frozen=True)
class AcceptanceSpec:
    initiative: Initiative
    integrated_head: str | None
    merged_slices: tuple[str, ...]
    slice_evidence: tuple[Proof, ...] = ()
    checks: tuple[Check, ...] = ()
    history: tuple[AcceptanceRun, ...] = ()


@dataclass(frozen=True)
class HumanIntervention:
    project: str
    work_key: str
    kind: str
    actor: str
    subject: str
    at: float | str
    minutes: float | None = None
    is_escalation: bool = False
    event_id: str | None = None

    @property
    def is_decision(self) -> bool:
        return self.actor == "human" and self.kind != "wake"


@dataclass(frozen=True)
class UnitDelivery:
    project: str
    allocation_key: str
    work_keys: tuple[str, ...]
    distinct_attempts: int
    cost_usd: float | None
    known_cost_usd: float | None
    tokens: int | None
    known_tokens: int | None
    elapsed_seconds: float | None
    active_seconds: float | None
    known_active_seconds: float | None
    human_interventions: int | None
    known_human_interventions: int | None
    escalations: int | None
    known_escalations: int | None
    human_minutes: float | None
    known_human_minutes: float | None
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
class MetricCoverage:
    observed: int
    expected: int
    missing: int
    coverage: float | None
    known_total: float | None
    total: float | None
    per_verified: float | None
    status: Literal["measured", "unavailable"]


@dataclass(frozen=True)
class DeliveryMetrics:
    human_interventions: MetricCoverage
    escalations: MetricCoverage
    human_minutes: MetricCoverage
    elapsed_seconds: MetricCoverage
    active_seconds: MetricCoverage
    tokens: MetricCoverage
    cost_usd: MetricCoverage


@dataclass(frozen=True)
class Reconciliation:
    route: eval_route_outcomes.Reconciliation
    discrepancies: tuple[str, ...]

    @property
    def reconciled(self) -> bool:
        return self.route.reconciled and not self.discrepancies


@dataclass(frozen=True)
class VerifiedDeliverySnapshot:
    cutoff: float
    observation_window_seconds: int
    units: tuple[UnitDelivery, ...]
    unresolved: tuple[eval_route_units.UnresolvedRow, ...]
    counts: DeliveryCounts
    metrics: DeliveryMetrics
    reconciliation: Reconciliation

    @property
    def known_cost_usd(self) -> float | None:
        return self.metrics.cost_usd.known_total

    @property
    def total_cost_usd(self) -> float | None:
        return self.metrics.cost_usd.total

    @property
    def verified_fraction(self) -> float | None:
        return self.counts.verified / self.counts.assigned if self.counts.assigned else None


def _row_after_cutoff(row: Mapping[str, Any], cutoff: float) -> bool:
    started = epoch.cell(eval_route_outcomes._first_present(row, "started_at", "created_at"))
    finished = epoch.cell(eval_route_outcomes._first_present(row, "finished_at", "completed_at"))
    at = epoch.cell(row.get("at"))
    return eval_route_outcomes._is_after_cutoff(started, finished, at, cutoff)


def _at_cutoff(row: Mapping[str, Any], cutoff: float) -> Mapping[str, Any]:
    shipped = epoch.cell(row.get("shipped_at"))
    observed = row.get("observed_seconds")
    started = epoch.cell(eval_route_outcomes._first_present(row, "started_at", "created_at"))
    finished = epoch.cell(eval_route_outcomes._first_present(row, "finished_at", "completed_at"))
    if started is not None and finished is not None and started <= cutoff < finished:
        return {**row, "status": "pending", "shipped_at": None, "post_ship_source": None, "observed_seconds": None}
    if shipped is None:
        if str(row.get("status")).strip().lower() in {"complete", "completed", "done", "passed", "succeeded"}:
            return {**row, "status": "pending"}
        if observed is None and row.get("post_ship_source"):
            return {**row, "post_ship_source": "undated"}
        return row
    if shipped > cutoff:
        return {**row, "status": "pending", "shipped_at": None, "post_ship_source": None, "observed_seconds": None}
    if isinstance(observed, (int, float)) and not isinstance(observed, bool) and observed > cutoff - shipped:
        return {**row, "observed_seconds": cutoff - shipped}
    return row


def _work_key(project: object, work_key: object) -> tuple[str | None, str | None]:
    return eval_route_outcomes._norm_project(project), eval_route_outcomes._norm_text(work_key)


def _is_escape_record(record: post_ship.Outcome) -> bool:
    return bool(record.regressed or record.revert or record.main_break)


def _filter_post_ship(
    records: Iterable[post_ship.Outcome],
    ships: Mapping[tuple[str | None, str | None], float],
    *,
    cutoff: float,
    window: int,
) -> list[post_ship.Outcome]:
    by_key: dict[tuple[str | None, str | None], list[post_ship.Outcome]] = {}
    for record in records:
        if record.settled_at > cutoff:
            continue
        key = _work_key(*record.key)
        ship = ships.get(key)
        if _is_escape_record(record):
            if ship is None or not (ship < record.settled_at <= ship + window):
                continue
        elif ship is not None and record.settled_at <= ship:
            continue
        by_key.setdefault(key, []).append(record)

    filtered: list[post_ship.Outcome] = []
    for group in by_key.values():
        escapes = [r for r in group if _is_escape_record(r)]
        if escapes:
            filtered.append(
                post_ship.Outcome(
                    escapes[0].key,
                    min(r.settled_at for r in escapes),
                    True,
                    any(r.revert for r in escapes),
                    any(r.main_break for r in escapes),
                    False,
                )
            )
        elif any(r.undated for r in group):
            filtered.append(min((r for r in group if r.undated), key=lambda r: r.settled_at))
        else:
            filtered.append(max(group, key=lambda r: r.settled_at))
    return filtered


def _unexpired(check: Check, cutoff: float) -> Check:
    receipt = check.verification.receipt
    if receipt is not None and receipt.expires_at is not None and receipt.expires_at <= cutoff:
        return replace(check, verification=Verification("expired"))
    return check


def _matching_spec(unit: eval_route_outcomes.UnitOutcome, spec: AcceptanceSpec | None) -> AcceptanceSpec | None:
    if spec is None or unit.allocation_key not in {
        f"initiative:{spec.initiative.id}",
        f"parent:{unit.project}:{spec.initiative.id}",
    }:
        return None
    return spec


def _release_state(
    unit: eval_route_outcomes.UnitOutcome,
    spec: AcceptanceSpec | None,
    observations: Iterable[ReleaseObservation],
    ships: Mapping[tuple[str | None, str | None], float],
    repaired_targets: set[tuple[str | None, str | None]],
    *,
    cutoff: float,
    window: int,
) -> tuple[bool, Production]:
    matched_spec = _matching_spec(unit, spec)
    terminal_keys = [wk for wk in unit.work_keys if (unit.project, wk) not in repaired_targets] or list(unit.work_keys)
    terminal_set = set(terminal_keys)
    unit_keys = {unit.allocation_key}
    if matched_spec is not None:
        unit_keys.add(matched_spec.initiative.id)
    unit_ships = [ships[(unit.project, wk)] for wk in unit.work_keys if (unit.project, wk) in ships]
    unit_ship = max(unit_ships) if unit_ships else None

    unit_obs: list[tuple[float, int, Production]] = []
    key_obs: dict[str, list[tuple[float, int, Production]]] = {}
    escaped = False

    for obs in observations:
        if not (obs.confirmed and obs.independent and obs.relevant):
            continue
        proj, wk = _work_key(obs.project, obs.work_key)
        if proj != unit.project or wk is None:
            continue
        is_work = wk in terminal_set
        is_unit = wk == unit.allocation_key or (wk in unit_keys and not is_work)
        if not (is_work or is_unit):
            continue
        if obs.head is not None and (matched_spec is None or matched_spec.integrated_head != obs.head):
            continue
        obs_at = epoch.cell(obs.observed_at)
        if obs_at is None or obs_at > cutoff:
            continue
        occ_at = epoch.cell(obs.occurred_at) if obs.occurred_at is not None else obs_at
        if occ_at is None or occ_at > cutoff:
            continue
        ship = ships.get((unit.project, wk)) if is_work else unit_ship
        if ship is None or obs_at <= ship:
            continue
        if obs.status == "escaped":
            if ship < occ_at <= ship + window:
                escaped = True
            continue
        if obs.occurred_at is not None and occ_at <= ship:
            continue
        entry = (obs_at, _PRODUCTION_TIE_ORDER[obs.status], obs.status)
        if is_unit:
            unit_obs.append(entry)
        if is_work:
            key_obs.setdefault(wk, []).append(entry)

    if escaped:
        return True, "escaped"
    if unit_obs:
        return False, max(unit_obs)[2]
    if terminal_keys and all(wk in key_obs for wk in terminal_keys):
        latest = [max(key_obs[wk])[2] for wk in terminal_keys]
        if all(status == "clean" for status in latest):
            return False, "clean"
        if any(status == "unknown" for status in latest):
            return False, "unknown"
        return False, "observing"
    return False, "unknown"


def _classify(
    unit: eval_route_outcomes.UnitOutcome,
    spec: AcceptanceSpec | None,
    cutoff: float,
    *,
    escaped: bool = False,
) -> tuple[bool, DeliveryOutcome, AcceptanceRun | None]:
    if unit.status == "lost":
        return False, "failed", None
    if unit.status == "pending":
        return False, "pending", None
    if unit.status != "complete":
        return False, "missing_proof", None
    matched_spec = _matching_spec(unit, spec)
    if matched_spec is not None and set(matched_spec.merged_slices) != {s.id for s in matched_spec.initiative.slices}:
        return False, "pending", None
    if escaped or unit.delivery_status == "escaped":
        return True, "failed", None
    if matched_spec is None:
        return True, "missing_proof", None
    if matched_spec.integrated_head is None or not matched_spec.initiative.outcomes:
        return True, "missing_proof", None

    run = initiative_acceptance.accept(
        matched_spec.initiative,
        matched_spec.slice_evidence,
        [_unexpired(check, cutoff) for check in matched_spec.checks],
        head=matched_spec.integrated_head,
        merged=matched_spec.merged_slices,
        history=matched_spec.history,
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


def _events_at_cutoff(
    events: Iterable[HumanIntervention | Mapping[str, Any]], cutoff: float
) -> dict[tuple[str, ...], HumanIntervention]:
    distinct: dict[tuple[str, ...], HumanIntervention] = {}
    for raw in events:
        key, event = eval_route_outcomes._normalize_event(asdict(raw) if isinstance(raw, HumanIntervention) else raw)
        at = epoch.cell(eval_route_outcomes._first_present(event, "answered_at", "decided_at", "at"))
        if at is not None and at > cutoff:
            continue
        if at is None or key is None:
            raise ValueError("an intervention requires project, work key and timestamp")
        actor, kind = event.get("actor"), event.get("kind")
        subject = eval_route_outcomes._norm_text(event.get("subject"))
        if not subject or not actor or not kind:
            raise ValueError("an intervention requires actor, kind and subject")
        escalation = eval_route_outcomes._opt_flag(event.get("is_escalation"), "is_escalation")
        minutes = eval_route_outcomes._opt_non_negative_float(event.get("minutes"), "minutes")
        event_id = eval_route_outcomes._norm_text(event.get("event_id"))
        identity = (*key, "id", event_id) if event_id else (*key, actor, kind, subject)
        normalized = HumanIntervention(
            *key, kind, actor, subject, at, minutes,
            is_escalation=bool(escalation or (kind == "wake" and subject.startswith("escalated:"))),
            event_id=event_id,
        )
        if distinct.setdefault(identity, normalized) != normalized:
            raise ValueError(f"conflicting intervention for {identity!r}")
    return distinct


def _metrics(units: list[UnitDelivery], counts: DeliveryCounts) -> DeliveryMetrics:
    def coverage(values: Iterable[float | None], known: Iterable[float | None] | None = None) -> MetricCoverage:
        measured = [v for v in values if v is not None]
        available = measured if known is None else [v for v in known if v is not None]
        observed = len(measured)
        missing = counts.assigned - observed
        known_total = round(math.fsum(available), 6) if available else None
        total = known_total if not missing else None
        per_verified = total / counts.verified if total is not None and counts.verified else None
        return MetricCoverage(
            observed=observed,
            expected=counts.assigned,
            missing=missing,
            coverage=observed / counts.assigned if counts.assigned else None,
            known_total=known_total,
            total=total,
            per_verified=per_verified,
            status="measured" if per_verified is not None else "unavailable",
        )

    return DeliveryMetrics(
        human_interventions=coverage(
            (u.human_interventions for u in units), (u.known_human_interventions for u in units)
        ),
        escalations=coverage((u.escalations for u in units), (u.known_escalations for u in units)),
        human_minutes=coverage((u.human_minutes for u in units), (u.known_human_minutes for u in units)),
        elapsed_seconds=coverage(u.elapsed_seconds for u in units),
        active_seconds=coverage((u.active_seconds for u in units), (u.known_active_seconds for u in units)),
        tokens=coverage((u.tokens for u in units), (u.known_tokens for u in units)),
        cost_usd=coverage((u.cost_usd for u in units), (u.known_cost_usd for u in units)),
    )


def _reconcile(
    report: eval_route_outcomes.RouteOutcomesReport,
    units: list[UnitDelivery],
    counts: DeliveryCounts,
    metrics: DeliveryMetrics,
    events: Iterable[HumanIntervention],
) -> Reconciliation:
    route = report.reconciliation
    excluded = [u for u in report.units if not u.assigned]
    keys = {(u.project, wk) for u in units for wk in u.work_keys}
    assigned_events = [e for e in events if (e.project, e.work_key) in keys]
    decisions = [e for e in assigned_events if e.is_decision]
    errors = []
    if route.unresolved_rows or route.events_unmatched or route.post_ship_unmatched:
        errors.append("unmatched-input")
    classified = counts.verified + counts.missing_proof + counts.failed + counts.pending
    if not (
        report.overall.counts.assigned == counts.assigned == classified
        and counts.verified <= counts.merged <= counts.assigned
    ):
        errors.append("assigned-partition")
    attempts = sum(u.distinct_attempts for u in units) + sum(u.distinct_attempts for u in excluded)
    if attempts != route.source_distinct_attempts:
        errors.append("attempt-count")
    expected = {
        "cost_usd": route.known_cost_usd - math.fsum(u.known_cost_usd for u in excluded),
        "tokens": route.known_tokens - sum(u.known_tokens for u in excluded),
        "active_seconds": route.known_active_seconds - math.fsum(u.known_active_seconds for u in excluded),
        "elapsed_seconds": report.overall.wall_time.known_seconds - math.fsum(u.wall_seconds or 0 for u in excluded),
        "human_interventions": len(decisions),
        "escalations": sum(e.is_escalation for e in assigned_events),
        "human_minutes": math.fsum(e.minutes for e in decisions if e.minutes is not None),
    }
    for name, value in expected.items():
        if abs((getattr(metrics, name).known_total or 0) - value) > 1e-6:
            errors.append(name)
    return Reconciliation(route, tuple(errors))


def evaluate(
    rows: Iterable[Mapping[str, Any]],
    *,
    cutoff: float | str,
    acceptance: Mapping[tuple[str, str], AcceptanceSpec] | None = None,
    post_ship_records: Iterable[post_ship.Outcome] = (),
    release_observations: Iterable[ReleaseObservation] = (),
    events: Iterable[HumanIntervention | Mapping[str, Any]] = (),
    events_observed: bool = False,
    observation_window_seconds: int = post_ship.OBSERVED_SECONDS,
) -> VerifiedDeliverySnapshot:
    cutoff_ts = epoch.cell(cutoff)
    if cutoff_ts is None:
        raise ValueError("a fixed cutoff is required")
    observed = [_at_cutoff(row, cutoff_ts) for row in rows if not _row_after_cutoff(row, cutoff_ts)]
    ships: dict[tuple[str | None, str | None], float] = {}
    repaired_targets: set[tuple[str | None, str | None]] = set()
    for row in observed:
        project = eval_route_outcomes._first_present(row, "project", "repo")
        if row.get("repair_of") is not None:
            repaired_targets.add(_work_key(project, row.get("repair_of")))
        if (shipped := epoch.cell(row.get("shipped_at"))) is not None:
            key = _work_key(
                project,
                eval_route_outcomes._first_present(row, "work_key", "ticket_id", "ticket", "work_id"),
            )
            ships[key] = min(shipped, ships.get(key, shipped))
    filtered_post_ship = _filter_post_ship(
        post_ship_records, ships, cutoff=cutoff_ts, window=observation_window_seconds
    )
    ledger = _events_at_cutoff(events, cutoff_ts)
    by_work: dict[tuple[str, str], list[HumanIntervention]] = defaultdict(list)
    for event in ledger.values():
        by_work[event.project, event.work_key].append(event)
    report = eval_route_outcomes.build(
        observed,
        cutoff=cutoff_ts,
        maturity_seconds=observation_window_seconds,
        post_ship_records=filtered_post_ship,
        events=(
            dict(repo=e.project, ticket=e.work_key, actor=e.actor, kind=e.kind, subject=str(identity), at=e.at)
            for identity, e in ledger.items()
        ),
        events_observed=bool(eval_route_outcomes._opt_flag(events_observed, "events_observed")),
        pricing={},
    )
    specs = acceptance or {}
    observations = tuple(release_observations)
    units = []
    for unit in report.units:
        if not unit.assigned:
            continue
        spec = specs.get((unit.project, unit.allocation_key))
        obs_escaped, obs_production = _release_state(
            unit,
            spec,
            observations,
            ships,
            repaired_targets,
            cutoff=cutoff_ts,
            window=observation_window_seconds,
        )
        merged, outcome, run = _classify(unit, spec, cutoff_ts, escaped=obs_escaped)
        if not merged:
            production: Production | None = None
        elif obs_escaped or unit.delivery_status == "escaped":
            production = "escaped"
        else:
            production = obs_production
        unit_events = [e for wk in unit.work_keys for e in by_work[unit.project, wk]]
        escalations = sum(e.is_escalation for e in unit_events)
        minutes = [e.minutes for e in unit_events if e.is_decision and e.minutes is not None]
        minutes_complete = unit.events_observed and len(minutes) == unit.human_decisions
        known_minutes = math.fsum(minutes) if minutes or minutes_complete else None
        expected_attempts = unit.distinct_attempts + unit.missing_execution_attempts
        has_cost = unit.cost_usd_missing < expected_attempts or unit.known_cost_usd > 0
        has_tokens = unit.tokens_missing < expected_attempts or unit.known_tokens > 0
        has_active = unit.active_seconds_missing < expected_attempts or unit.known_active_seconds > 0
        decisions = unit.human_decisions
        units.append(
            UnitDelivery(
                project=unit.project,
                allocation_key=unit.allocation_key,
                work_keys=unit.work_keys,
                distinct_attempts=unit.distinct_attempts,
                cost_usd=unit.cost_usd,
                known_cost_usd=unit.known_cost_usd if has_cost else None,
                tokens=unit.tokens,
                known_tokens=unit.known_tokens if has_tokens else None,
                elapsed_seconds=unit.wall_seconds,
                active_seconds=unit.active_seconds,
                known_active_seconds=unit.known_active_seconds if has_active else None,
                human_interventions=decisions if unit.events_observed else None,
                known_human_interventions=decisions if unit.events_observed or decisions else None,
                escalations=escalations if unit.events_observed else None,
                known_escalations=escalations if unit.events_observed or escalations else None,
                human_minutes=known_minutes if minutes_complete else None,
                known_human_minutes=known_minutes,
                merged=merged,
                outcome=outcome,
                acceptance_run=run,
                production=production,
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
    metrics = _metrics(units, counts)
    return VerifiedDeliverySnapshot(
        cutoff_ts, observation_window_seconds, tuple(units), report.unresolved, counts, metrics,
        _reconcile(report, units, counts, metrics, ledger.values()),
    )
