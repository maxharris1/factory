"""Offline reviewer-pilot decision report for one project, role, risk tier and work type (#5326).

Joins intake, route outcomes (`eval_route_outcomes`), independent judgments and paired shadow cases
(`experiment_score`) under a pinned spec. Identical-case shadow evidence can only warrant testing a
route as primary; only independent, matured assignment evidence can propose a mix. Reads its inputs
and prints; it never writes configuration or touches live work.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import eval_route_outcomes, experiment_score
from lib.experiment_spec import ExperimentSpec, parse_experiment_spec
from lib.review_calibration import VERDICTS
from lib.role_router import KNOWN_HARNESSES, family_for

CONFIDENCE = 0.95
_Z = statistics.NormalDist().inv_cdf(0.5 + CONFIDENCE / 2)
TIERS = ("incumbent", "established", "new")
STAGES = ("intake", "first_review", "independent_judgment", "mature_delivery")
_MATURE_DELIVERY = frozenset({"verified", "escaped", "lost"})
_IMMATURE_DELIVERY = frozenset({"immature", "pending"})
_MODEL_FAMILIES = frozenset({"anthropic", "openai", "google", "xai"})
INTERPRETATION = (
    "offline recommendation for an operator; generating it never writes configuration, "
    "never changes live routing and never promotes a route"
)


class TrialReportError(ValueError):
    pass


def model_family(value: object) -> str | None:
    """Model family of a family name, `harness[/model]` route or model name, as the role router resolves it."""
    text = str(value or "").strip().lower()
    if text in _MODEL_FAMILIES:
        return text
    harness, _, model = text.partition("/")
    if harness in KNOWN_HARNESSES:
        return family_for(harness, model or None)[0]
    return family_for("cursor", text)[0] if text else None


@dataclass(frozen=True)
class Route:
    route: str
    tier: str
    model_version: str
    prompt_version: str
    pinned_since: date

    @property
    def family(self) -> str | None:
        return model_family(self.route)

    @property
    def comparison(self) -> str:
        return f"{self.route}|{self.model_version}|{self.prompt_version}"


@dataclass(frozen=True)
class TrialSpec:
    project: str
    role: str
    risk: str
    work_type: str
    decision_date: date
    minimum_gain: float
    independent_units: int
    maturity_days: float
    max_interval_width: float
    min_version_age_days: int
    max_drift: float
    max_escape_rate: float
    max_material_misses: int
    rollback: dict[str, str]
    routes: tuple[Route, ...]
    mix: dict[str, float]
    salt: str
    simulation_units: int
    shadow: ExperimentSpec | None
    raw: Mapping[str, Any]

    @property
    def incumbent(self) -> Route:
        return next(r for r in self.routes if r.tier == "incumbent")

    def tier(self, tier: str) -> list[Route]:
        return [r for r in self.routes if r.tier == tier]

    @property
    def cutoff(self) -> float:
        return datetime(*self.decision_date.timetuple()[:3], tzinfo=timezone.utc).timestamp()

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.raw, sort_keys=True, default=str).encode()).hexdigest()


def _date(value: object, field: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise TrialReportError(f"{field} must be an ISO date") from exc


def _number(raw: Mapping[str, Any], key: str, default: float | None, low: float, high: float) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise TrialReportError(f"{key} must be a number in [{low}, {high}]")
    return float(value)


def _text(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TrialReportError(f"{key} is required")
    return value.strip()


def _route(raw: object, tier: str) -> Route:
    if not isinstance(raw, Mapping):
        raise TrialReportError(f"{tier} route must be a mapping")
    return Route(
        route=_text(raw, "route"),
        tier=tier,
        model_version=_text(raw, "model_version"),
        prompt_version=_text(raw, "prompt_version"),
        pinned_since=_date(raw.get("pinned_since"), "pinned_since"),
    )


def parse_spec(raw: Mapping[str, Any]) -> TrialSpec:
    challengers = raw.get("challengers") or []
    if not isinstance(challengers, list):
        raise TrialReportError("challengers must be a list")
    routes = [_route(raw.get("incumbent"), "incumbent")]
    for item in challengers:
        tier = item.get("tier") if isinstance(item, Mapping) else None
        if tier not in ("established", "new"):
            raise TrialReportError("each challenger needs tier established or new")
        routes.append(_route(item, tier))
    if len({r.route for r in routes}) != len(routes):
        raise TrialReportError("each route appears once")
    if any(r.family is None for r in routes):
        raise TrialReportError("each route needs a known model family")
    mix_raw = raw.get("mix") or {"incumbent": 0.80, "established": 0.15, "new": 0.05}
    mix = {tier: _number(mix_raw, tier, 0.0, 0.0, 1.0) for tier in TIERS}
    if not math.isclose(sum(mix.values()), 1.0, abs_tol=1e-9):
        raise TrialReportError("mix shares must sum to 1")
    rollback = raw.get("rollback")
    if not isinstance(rollback, Mapping):
        raise TrialReportError("rollback is required")
    safety = raw.get("safety") or {}
    shadow = raw.get("shadow_experiment")
    return TrialSpec(
        project=_text(raw, "project").lower(),
        role=_text(raw, "role"),
        risk=_text(raw, "risk").lower(),
        work_type=_text(raw, "work_type").lower(),
        decision_date=_date(raw.get("decision_date"), "decision_date"),
        minimum_gain=_number(raw, "minimum_gain", None, 0.0, 1.0),
        independent_units=int(_number(raw, "independent_units", None, 1, 1e9)),
        maturity_days=_number(raw, "maturity_days", None, 1 / 86400, 3650),
        max_interval_width=_number(raw, "max_interval_width", 0.5, 0.0, 2.0),
        min_version_age_days=int(_number(raw, "min_version_age_days", 14, 0, 3650)),
        max_drift=_number(raw, "max_drift", 0.02, 0.0, 1.0),
        max_escape_rate=_number(safety, "max_escape_rate", 0.0, 0.0, 1.0),
        max_material_misses=int(_number(safety, "max_material_misses", 0, 0, 1e9)),
        rollback={"target": _text(rollback, "target"), "procedure": _text(rollback, "procedure")},
        routes=tuple(routes),
        mix=mix,
        salt=str(raw.get("salt", "")),
        simulation_units=int(_number(raw, "simulation_units", 1000, 1, 1e6)),
        shadow=parse_experiment_spec(shadow) if isinstance(shadow, Mapping) else None,
        raw=raw,
    )


def _in_scope(spec: TrialSpec, record: Mapping[str, Any]) -> bool:
    return (
        str(record.get("project", "")).lower() == spec.project
        and record.get("role") == spec.role
        and str(record.get("risk", "")).lower() == spec.risk
        and str(record.get("task_class", record.get("work_type", ""))).lower() == spec.work_type
    )


def _key(record: Mapping[str, Any]) -> tuple[str, str]:
    return str(record.get("project", "")).lower(), str(record.get("work_key", ""))


def _version(record: Mapping[str, Any]) -> str:
    return f"{record.get('route', '')}|{record.get('model_version')}|{record.get('prompt_version')}"


def _independent(judgment: Mapping[str, Any], conflicted: set[str | None]) -> bool:
    verdict = judgment.get("verdict")
    return (
        isinstance(verdict, str)
        and verdict in VERDICTS
        and isinstance(judgment.get("material_miss"), bool)
        and model_family(judgment.get("family")) not in (None, *conflicted)
    )


def _hash(*parts: str) -> float:
    digest = hashlib.sha256("\x1f".join(parts).encode()).digest()
    return int.from_bytes(digest[:8], "big") / (1 << 64)


def _wilson(successes: int, trials: int) -> tuple[float, float]:
    if not trials:
        return 0.0, 1.0
    p = successes / trials
    denom = 1 + _Z**2 / trials
    center = (p + _Z**2 / (2 * trials)) / denom
    half = _Z * math.sqrt(p * (1 - p) / trials + _Z**2 / (4 * trials**2)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def _difference(challenger: tuple[int, int], incumbent: tuple[int, int]) -> dict[str, Any]:
    """Newcombe hybrid-score interval for challenger minus incumbent rate on independent units."""
    (x1, n1), (x2, n2) = challenger, incumbent
    if not n1 or not n2:
        return {"effect": None, "ci": None, "width": None}
    p1, p2 = x1 / n1, x2 / n2
    l1, u1 = _wilson(x1, n1)
    l2, u2 = _wilson(x2, n2)
    effect = p1 - p2
    low = effect - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2)
    high = effect + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)
    return {"effect": round(effect, 6), "ci": [round(low, 6), round(high, 6)], "width": round(high - low, 6)}


def _summary(units: Sequence[dict[str, Any]]) -> dict[str, Any]:
    mature = [u for u in units if u["delivery_status"] in _MATURE_DELIVERY]
    complete = [u for u in mature if all(u["stages"].values())]
    costs = [u["cost_usd"] for u in units]
    verified = sum(u["verified"] for u in complete)
    approvals = [u["first_review"] == "approve" for u in units if u["first_review"] != "unknown"]
    walls = [u["wall_seconds"] for u in units if u["wall_seconds"] is not None]
    return {
        "units": len(units),
        "mature_units": len(mature),
        "complete_mature_units": len(complete),
        "immature_units": sum(u["delivery_status"] in _IMMATURE_DELIVERY for u in units),
        "verified_deliveries": verified,
        "verified_rate": round(verified / len(complete), 6) if complete else None,
        "mature_escapes": sum(u["escape"] for u in mature),
        "material_misses": sum(u["material_miss"] for u in units),
        "fallback_units": sum(u["fell_back"] for u in units),
        "retries": sum(u["retries"] for u in units),
        "attempts": sum(u["attempts"] for u in units),
        "cost_usd": round(math.fsum(u["known_cost_usd"] for u in units), 6),
        "cost_complete": all(c is not None for c in costs),
        "not_decisive": {
            "first_approval_rate": round(sum(approvals) / len(approvals), 6) if approvals else None,
            "p50_wall_seconds": statistics.median(walls) if walls else None,
        },
    }


def _units(spec: TrialSpec, evidence: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str], int]:
    intake = [r for r in evidence.get("intake", ()) if _in_scope(spec, r)]
    rows = [r for r in evidence.get("rows", ()) if _in_scope(spec, r)]
    judgments = [r for r in evidence.get("judgments", ()) if str(r.get("project", "")).lower() == spec.project]
    excluded = (
        len(evidence.get("intake", ())) - len(intake) + len(evidence.get("rows", ())) - len(rows)
    )
    maturity_seconds = max(1, round(spec.maturity_days * 86400))
    post_ship = evidence.get("post_ship")
    if isinstance(post_ship, Mapping):
        post_ship = {**post_ship, "maturity_seconds": maturity_seconds}
    outcomes = eval_route_outcomes.build(
        rows, post_ship_records=post_ship, cutoff=spec.cutoff, maturity_seconds=maturity_seconds
    )
    by_work = {(u.project, wk): u for u in outcomes.units for wk in u.work_keys}
    judged: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for judgment in judgments:
        judged[_key(judgment)].append(judgment)
    intake_keys = {_key(r) for r in intake}
    orphans = sorted(
        f"{p}#{wk}" for p, wk in (set(by_work) | set(judged)) - intake_keys
    )
    groups: dict[tuple[str, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for record in intake:
        outcome = by_work.get(_key(record))
        groups[("unit", outcome.unit_id) if outcome is not None else ("work", *_key(record))].append(record)
    pinned = {r.route: r for r in spec.routes}
    pin_of = {r.comparison: r.route for r in spec.routes}
    units: list[dict[str, Any]] = []
    for records in groups.values():
        keys = sorted(_key(r) for r in records)
        outcome = by_work.get(keys[0])
        unit_judgments = [j for key in keys for j in judged.get(key, ())]
        reviewed = judged.get((outcome.project, outcome.first_review_work_key), ()) if outcome is not None else ()
        assigned = sorted({str(r.get("route", "")) for r in records})
        versions = sorted({_version(r) for r in records})
        route = assigned[0]
        comparison = versions[0] if len(versions) == 1 else "mixed:" + ",".join(versions)
        pin = pinned.get(route) if len(versions) == 1 else None
        builders = {model_family(r.get("builder_family")) for r in records}
        executed = set(assigned) | set(outcome.executed_routes if outcome is not None else ())
        reviewers = {model_family(r) for r in executed}
        conflicted = builders | reviewers
        for key, record in zip(keys, sorted(records, key=_key)):
            if outcome is not None and outcome.assigned_route not in (None, record.get("route")):
                orphans.append(f"{key[0]}#{key[1]}:assigned-{outcome.assigned_route}")
        independent = None not in conflicted and any(_independent(j, conflicted) for j in reviewed)
        delivery = outcome.delivery_status if outcome is not None else "unadjudicated"
        units.append(
            {
                "unit": outcome.unit_id if outcome is not None else f"{keys[0][0]}#{keys[0][1]}",
                "work_keys": [wk for _, wk in keys],
                "route": route,
                "comparison": comparison,
                "pinned": pin is not None and pin.comparison == comparison,
                "tier": pin.tier if pin is not None else "other",
                "builder_families": sorted(f or "unknown" for f in builders),
                "cross_family": None not in conflicted and not builders & reviewers,
                "stages": {
                    "intake": True,
                    "first_review": outcome is not None and outcome.first_review_verdict != "unknown",
                    "independent_judgment": independent,
                    "mature_delivery": delivery in _MATURE_DELIVERY,
                },
                "first_review": outcome.first_review_verdict if outcome is not None else "unknown",
                "delivery_status": delivery,
                "verified": bool(outcome and outcome.verified_delivery),
                "escape": bool(outcome and outcome.mature_confirmed_escape),
                "material_miss": any(j.get("material_miss") is True for j in unit_judgments),
                "pinned_routes": sorted({pin_of[_version(r)] for r in records if _version(r) in pin_of}),
                "pinned_misses": sorted({
                    pin_of[_version(r)] for r in records
                    if _version(r) in pin_of and any(j.get("material_miss") is True for j in judged.get(_key(r), ()))
                }),
                "fell_back": bool(outcome and outcome.fell_back),
                "retries": outcome.retries if outcome is not None else 0,
                "attempts": outcome.distinct_attempts if outcome is not None else 0,
                "known_cost_usd": outcome.known_cost_usd if outcome is not None else 0.0,
                "cost_usd": outcome.cost_usd if outcome is not None else None,
                "wall_seconds": outcome.wall_seconds if outcome is not None else None,
            }
        )
    units.sort(key=lambda u: u["unit"])
    return units, sorted(orphans), excluded


def _shares(tiers: Sequence[str], fallback: int, spec: TrialSpec, planned: Mapping[str, float]) -> dict[str, Any]:
    counts = Counter(tiers)
    total = len(tiers)
    realized = {tier: round(counts[tier] / total, 6) if total else 0.0 for tier in (*TIERS, "unassigned", "other")}
    drift = {tier: round(realized[tier] - planned.get(tier, 0.0), 6) for tier in realized}
    return {
        "units": total,
        "planned": dict(planned),
        "realized": realized,
        "fallback": fallback,
        "drift": drift,
        "drift_exceeds": sorted(t for t, d in drift.items() if abs(d) > spec.max_drift),
    }


def simulate_mix(
    spec: TrialSpec, established: Sequence[Route], builder_families: Sequence[str], *, units: int | None = None
) -> dict[str, Any]:
    tiers = {"incumbent": [spec.incumbent], "established": list(established), "new": spec.tier("new")}
    families = sorted(model_family(f) or "" for f in builder_families) or [""]
    total = spec.simulation_units if units is None else units
    placed: list[str] = []
    routes: Counter[str] = Counter()
    fallback = violations = 0
    for i in range(total):
        key = f"{spec.project}:{spec.role}:{spec.risk}:{spec.work_type}:{i}"
        builder = families[i % len(families)]
        bucket = _hash(spec.salt, "tier", key)
        edge = 0.0
        tier = TIERS[-1]
        for name in TIERS:
            edge += spec.mix[name]
            if bucket < edge:
                tier = name
                break
        order = [tier, *(t for t in TIERS if t != tier)]
        chosen: Route | None = None
        for candidate_tier in order:
            eligible = [r for r in tiers[candidate_tier] if builder and r.family != builder]
            if eligible:
                chosen = eligible[int(_hash(spec.salt, "route", key) * len(eligible))]
                break
        if chosen is None:
            placed.append("unassigned")
            continue
        fallback += chosen.tier != tier
        violations += chosen.family == builder
        placed.append(chosen.tier)
        routes[chosen.route] += 1
    return {
        **_shares(placed, fallback, spec, spec.mix),
        "routes": dict(sorted(routes.items())),
        "cross_family_violations": violations,
        "deterministic_key": "sha256(salt, tier|route, project:role:risk:work_type:index)",
    }


def _shadow(spec: TrialSpec, evidence: Mapping[str, Any]) -> dict[str, Any] | None:
    if spec.shadow is None:
        return None
    scored = experiment_score.score(spec.shadow, evidence.get("shadow_pairs", ()))
    return {
        "kind": "identical-case",
        "verdict": scored["verdict"],
        "reasons": scored["reasons"],
        "effect": scored["primary_outcome"]["effect"],
        "ci": scored["primary_outcome"]["ci"],
        "pairs": scored["sample_sizes"]["scored"],
        "warrants": "test-primary-route" if scored["verdict"] == "retain" else None,
        "changes_mix": False,
    }


def _safety(spec: TrialSpec, units: Sequence[dict[str, Any]]) -> list[str]:
    """Breaches on pinned work, including pinned work inside units that mix versions."""
    breaches: list[str] = []
    for route in spec.routes:
        covered = [u for u in units if route.route in u["pinned_routes"]]
        mature = [u for u in covered if u["delivery_status"] in _MATURE_DELIVERY]
        if sum(route.route in u["pinned_misses"] for u in covered) > spec.max_material_misses:
            breaches.append(f"material-miss:{route.route}")
        if mature and sum(u["escape"] for u in mature) / len(mature) > spec.max_escape_rate:
            breaches.append(f"mature-escape:{route.route}")
    return breaches


def build(spec_raw: Mapping[str, Any], evidence: Mapping[str, Any]) -> dict[str, Any]:
    spec = parse_spec(spec_raw)
    units, orphans, excluded = _units(spec, evidence)
    pinned_units = [u for u in units if u["pinned"]]
    by_route: dict[str, list[dict[str, Any]]] = defaultdict(list)
    separate: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for unit in units:
        (by_route[unit["route"]] if unit["pinned"] else separate[unit["comparison"]]).append(unit)
    comparisons = {
        r.route: {"tier": r.tier, "comparison": r.comparison, **_summary(by_route[r.route])} for r in spec.routes
    }
    incumbent = comparisons[spec.incumbent.route]
    established = spec.tier("established")
    challengers = {
        r.route: _difference(
            (comparisons[r.route]["verified_deliveries"], comparisons[r.route]["complete_mature_units"]),
            (incumbent["verified_deliveries"], incumbent["complete_mature_units"]),
        )
        for r in established
    }

    reasons: list[str] = []
    recommendation = "rollback"
    breaches = _safety(spec, units)
    if breaches:
        reasons = breaches
    else:
        stage_counts = {stage: sum(u["stages"][stage] for u in pinned_units) for stage in STAGES}
        if not pinned_units:
            reasons.append("missing-evidence:intake")
        reasons += [f"missing-evidence:{s}" for s in STAGES if stage_counts[s] < len(pinned_units)]
        if orphans:
            reasons.append("disjoint-evidence")
        reasons += [f"mixed-version-unit:{u['unit']}" for u in units if u["comparison"].startswith("mixed:")]
        if any(not u["cross_family"] for u in pinned_units):
            reasons.append("same-family-review")
        if not established:
            reasons.append("no-established-challenger")
        for route in (spec.incumbent, *established):
            summary = comparisons[route.route]
            if (spec.decision_date - route.pinned_since).days < spec.min_version_age_days:
                reasons.append(f"fresh-model-version:{route.route}")
            if summary["immature_units"]:
                reasons.append(f"immature-follow-up:{route.route}")
            if summary["complete_mature_units"] < spec.independent_units:
                reasons.append(f"insufficient-independent-units:{route.route}")
        for route, diff in challengers.items():
            if diff["width"] is None or diff["width"] > spec.max_interval_width:
                reasons.append(f"wide-interval:{route}")
        favorable = [
            r for r in established
            if not reasons
            and challengers[r.route]["ci"][0] > 0
            and challengers[r.route]["effect"] >= spec.minimum_gain
        ]
        if reasons:
            recommendation = "withhold"
        elif favorable:
            recommendation = "propose-mix"
        elif all(challengers[r.route]["ci"][1] < spec.minimum_gain for r in established):
            recommendation, reasons = "keep-incumbent", ["no-useful-gain"]
        else:
            recommendation = "withhold"
            reasons = [f"effect-uncertain:{r}" for r in challengers]

    builder_families = [f for u in pinned_units for f in u["builder_families"]]
    report = {
        "scope": {"project": spec.project, "role": spec.role, "risk": spec.risk, "work_type": spec.work_type},
        "decision_date": spec.decision_date.isoformat(),
        "spec_sha256": spec.digest(),
        "interpretation": INTERPRETATION,
        "applied": False,
        "recommendation": recommendation,
        "reasons": reasons,
        "rollback": spec.rollback,
        "rehearsal": {
            "units": len(pinned_units),
            "stages": {s: sum(u["stages"][s] for u in pinned_units) for s in STAGES},
            "complete": sum(all(u["stages"].values()) for u in pinned_units),
            "orphans": orphans,
            "excluded_out_of_scope": excluded,
        },
        "assigned": {"kind": "assigned-production", "routes": comparisons, "challengers": challengers},
        "separate_comparisons": {k: _summary(v) for k, v in sorted(separate.items())},
        "identical_case": _shadow(spec, evidence),
        "observed_mix": {
            **_shares([u["tier"] for u in pinned_units], sum(u["fell_back"] for u in pinned_units), spec, spec.mix),
            "cross_family_violations": sum(not u["cross_family"] for u in pinned_units),
        },
        "simulation": None,
        "units": units,
    }
    if recommendation == "propose-mix":
        report["simulation"] = simulate_mix(spec, favorable, builder_families)
    return report


def render(report: Mapping[str, Any]) -> str:
    scope, rehearsal = report["scope"], report["rehearsal"]
    lines = [
        f"Route trial report {scope['project']} {scope['role']} {scope['risk']} {scope['work_type']}"
        f" as of {report['decision_date']}",
        f"Recommendation: {report['recommendation']} ({', '.join(report['reasons']) or 'no reasons'})",
        f"Rollback: {report['rollback']['target']}: {report['rollback']['procedure']}",
        "Rehearsal: " + ", ".join(f"{k} {v}/{rehearsal['units']}" for k, v in rehearsal["stages"].items()),
    ]
    for route, s in report["assigned"]["routes"].items():
        lines.append(
            f"  {s['tier']:<11} {route}: {s['verified_deliveries']}/{s['complete_mature_units']} verified,"
            f" {s['mature_escapes']} escapes, {s['retries']} retries, ${s['cost_usd']:.2f}"
        )
    for route, d in report["assigned"]["challengers"].items():
        lines.append(f"  {route} minus incumbent: {d['effect']} CI {d['ci']}")
    if report["identical_case"]:
        shadow = report["identical_case"]
        lines.append(f"Identical-case shadow: {shadow['verdict']} warrants {shadow['warrants'] or 'nothing'}")
    for label in ("observed_mix", "simulation"):
        mix = report[label]
        if mix:
            lines.append(f"{label}: realized {mix['realized']} planned {mix['planned']} fallback {mix['fallback']}")
    lines.append(report["interpretation"])
    return "\n".join(lines)


def _load(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = build(_load(args.spec), _load(args.evidence))
    except (TrialReportError, eval_route_outcomes.EvalRouteOutcomesError) as exc:
        print(f"route_trial_report: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
