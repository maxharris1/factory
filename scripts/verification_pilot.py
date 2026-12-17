"""Freeze the verification pilot protocol and its matched cohort, offline and read-only."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Literal, NoReturn, get_args

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from lib import initiative_acceptance, verified_delivery
from lib.eval_proof_ownership import Ruling
from lib.evidence.receipt import EvidenceReceipt, Status, Verification, read_record, to_record
from lib.initiative_requirements import Initiative, Outcome, ProofMethod, Slice
from lib.post_ship import OBSERVED_SECONDS
from lib.redact import redact

Arm = Literal["pilot", "comparison"]
ExposureClass = Literal["disabled", "offered", "executed", "contaminated", "unknown"]
MatchStatus = Literal["matched", "unmatched", "excluded", "ineligible"]
ARMS: tuple[Arm, ...] = ("pilot", "comparison")
EXPOSURE_CLASSES: tuple[ExposureClass, ...] = ("disabled", "offered", "executed", "contaminated", "unknown")
STAGES = ("required-qa", "pilot", "review", "post-merge", "undetected")
PRE_MERGE_STAGES = STAGES[:3]
CONTROLS = ("repaired-layout", "broken-adjacent-label", "stale-proof", "unavailable-reset")
RISKS = ("low", "medium", "high")
MATCH_ON = ("project", "journey", "risk", "size_bucket", "harness")
OFFERED_STAGES = frozenset({"requested", "eligible", "offered"})
EXECUTED_STAGES = frozenset({"executed", "reset-confirmed"})
# Reasons lib/qa_cloud.py exploration_status gives when the recorded proof cannot stand for this head.
CONTAMINATING_REASONS = (
    re.compile(r"stale measurement \(.*\)"),
    re.compile(r"required proof changed during exploration"),
    re.compile(r"exploration record disagrees with measurement"),
    re.compile(r"artifact outside exploration"),
)
STALE_REASONS = CONTAMINATING_REASONS[:2]
UNAVAILABLE_RESET_REASON = "declined: fixture reset is not measured"
MALFORMED_REASON = "malformed exploration record"
THRESHOLDS = (
    "max_escape_delta", "max_false_block_delta", "max_intervention_delta",
    "min_executed_pilot_units", "min_matched_pairs", "min_matured_units",
)
UNIT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
HEAD = re.compile(r"[0-9a-f]{40}")
OVERPRECISE = re.compile(r"[.,]\d{7,}")


@dataclass(frozen=True)
class Window:
    start: str
    end: str


@dataclass(frozen=True)
class Exposure:
    stage: str | None
    reason: str | None
    head: str | None


@dataclass(frozen=True)
class Assignment:
    unit: str
    arm: Arm
    project: str
    journey: str
    risk: str
    harness: str
    change_lines: int
    head: str | None
    assigned_at: str
    finished_at: str | None
    exposure: Exposure | None


@dataclass(frozen=True)
class Exclusion:
    unit: str
    reason: str


@dataclass(frozen=True)
class Protocol:
    pilot_bounds: Window
    comparison_bounds: Window
    cutoff: str
    maturity_window_seconds: int
    size_buckets: tuple[int, ...]
    assignments: tuple[Assignment, ...]
    exclusions: tuple[Exclusion, ...]
    harm_thresholds: dict[str, int]
    controls: dict[str, str]
    match_on: tuple[str, ...] = MATCH_ON
    schema_version: int = 1


def _fail(reason: str) -> NoReturn:
    raise ValueError(reason)


def _fields(raw, name: str, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(raw, dict):
        _fail(f"{name} is not an object")
    if missing := required - raw.keys():
        _fail(f"{name} lacks {', '.join(sorted(missing))}")
    if extra := raw.keys() - required - optional:
        _fail(f"{name} has unknown {', '.join(sorted(extra))}")
    return raw


def _text(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{name} is not a non-empty string")
    return value


def _count(value, name: str) -> int:
    if type(value) is not int or value < 0:
        _fail(f"{name} is not a non-negative integer")
    return value


def _instant(value, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(_text(value, name).replace("Z", "+00:00"))
    except ValueError:
        _fail(f"{name} is not an ISO timestamp")
    if OVERPRECISE.search(value):
        _fail(f"{name} is finer than microseconds")
    if parsed.tzinfo is None:
        _fail(f"{name} has no timezone")
    return parsed.astimezone(UTC)


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ" if value.microsecond else "%Y-%m-%dT%H:%M:%SZ")


def _commit(value, name: str) -> str | None:
    """Group a full commit id with colons so redaction never reads it as an opaque key."""
    if value is None:
        return None
    if not isinstance(value, str) or not HEAD.fullmatch(value):
        _fail(f"{name} is not a full commit")
    return bytes.fromhex(value).hex(":", 8)


def _window(raw, name: str) -> tuple[datetime, datetime]:
    raw = _fields(raw, name, {"start", "end"})
    start, end = _instant(raw["start"], f"{name}.start"), _instant(raw["end"], f"{name}.end")
    if start >= end:
        _fail(f"{name} is empty")
    return start, end


def _optional(value, name: str) -> str | None:
    return None if value is None else _text(value, name)


def _exposure(raw, name: str) -> Exposure:
    raw = _fields(raw, name, {"stage", "reason", "head"})
    return Exposure(
        _optional(raw["stage"], f"{name}.stage"), _optional(raw["reason"], f"{name}.reason"),
        _commit(raw["head"], f"{name}.head"),
    )


def _assignment(raw, bounds: dict[str, tuple[datetime, datetime]]) -> Assignment:
    raw = _fields(
        raw, "assignment",
        {"unit", "arm", "project", "journey", "risk", "harness", "change_lines", "head", "assigned_at", "finished_at"},
        {"exposure"},
    )
    unit = _text(raw["unit"], "assignment.unit")
    if not UNIT_ID.fullmatch(unit):
        _fail("assignment.unit is not an opaque id")
    name = f"assignment {unit}"
    if raw["arm"] not in ARMS:
        _fail(f"{name} arm is not pilot or comparison")
    if raw["risk"] not in RISKS:
        _fail(f"{name} risk is not low, medium or high")
    head = _commit(raw["head"], f"{name}.head")
    assigned = _instant(raw["assigned_at"], f"{name}.assigned_at")
    start, end = bounds[raw["arm"]]
    if not start <= assigned < end:
        _fail(f"{name} is assigned outside the {raw['arm']} bounds")
    finished = None if raw["finished_at"] is None else _instant(raw["finished_at"], f"{name}.finished_at")
    if finished is not None and finished < assigned:
        _fail(f"{name} finished before it was assigned")
    return Assignment(
        unit=unit, arm=raw["arm"], project=_text(raw["project"], f"{name}.project"),
        journey=_text(raw["journey"], f"{name}.journey"), risk=raw["risk"],
        harness=_text(raw["harness"], f"{name}.harness"),
        change_lines=_count(raw["change_lines"], f"{name}.change_lines"), head=head,
        assigned_at=_iso(assigned), finished_at=None if finished is None else _iso(finished),
        exposure=_exposure(raw["exposure"], f"{name}.exposure") if "exposure" in raw else None,
    )


def parse_bundle(raw) -> Protocol:
    raw = _fields(
        raw, "bundle",
        {"pilot_bounds", "comparison_bounds", "cutoff", "size_buckets", "assignments", "exclusions", "harm_thresholds"},
        {"maturity_window_seconds", "controls", "observations"},
    )
    pilot, comparison = _window(raw["pilot_bounds"], "pilot_bounds"), _window(raw["comparison_bounds"], "comparison_bounds")
    if comparison[1] > pilot[0]:
        _fail("comparison_bounds do not end before the pilot starts")
    cutoff = _instant(raw["cutoff"], "cutoff")
    if cutoff < pilot[1]:
        _fail("cutoff is before the pilot ends")
    maturity = _count(raw.get("maturity_window_seconds", OBSERVED_SECONDS), "maturity_window_seconds")
    edges = raw["size_buckets"]
    if not isinstance(edges, list) or not edges or 0 in edges or [_count(e, "size_buckets") for e in edges] != sorted(set(edges)):
        _fail("size_buckets are not increasing line counts")
    if not isinstance(raw["assignments"], list) or not raw["assignments"]:
        _fail("assignments are empty")
    assignments = sorted(
        (_assignment(item, {"pilot": pilot, "comparison": comparison}) for item in raw["assignments"]),
        key=lambda a: a.unit,
    )
    units = [a.unit for a in assignments]
    if len(set(units)) != len(units):
        _fail("assignments repeat a unit")
    if not isinstance(raw["exclusions"], list):
        _fail("exclusions is not a list")
    exclusions = sorted(
        (Exclusion(_text(_fields(e, "exclusion", {"unit", "reason"})["unit"], "exclusion.unit"),
                   _text(e["reason"], "exclusion.reason")) for e in raw["exclusions"]),
        key=lambda e: e.unit,
    )
    excluded = [e.unit for e in exclusions]
    if len(set(excluded)) != len(excluded) or not set(excluded) <= set(units):
        _fail("exclusions repeat a unit or name an unassigned one")
    thresholds = _fields(raw["harm_thresholds"], "harm_thresholds", set(THRESHOLDS))
    controls = raw.get("controls", {})
    if not isinstance(controls, dict) or controls.keys() - set(CONTROLS):
        _fail("controls name an unknown control")
    arms = {a.unit: a.arm for a in assignments}
    if not all(isinstance(u, str) and arms.get(u) == "pilot" for u in controls.values()) or (
        len(set(controls.values())) != len(controls)
    ):
        _fail("controls do not name distinct pilot assignments")
    return Protocol(
        pilot_bounds=Window(_iso(pilot[0]), _iso(pilot[1])),
        comparison_bounds=Window(_iso(comparison[0]), _iso(comparison[1])),
        cutoff=_iso(cutoff), maturity_window_seconds=maturity, size_buckets=tuple(edges),
        assignments=tuple(assignments), exclusions=tuple(exclusions),
        harm_thresholds={k: _count(thresholds[k], f"harm_thresholds.{k}") for k in THRESHOLDS},
        controls=dict(sorted(controls.items())),
    )


def exposure_class(assignment: Assignment) -> ExposureClass:
    exposure = assignment.exposure
    if exposure is None or exposure.reason == MALFORMED_REASON:
        return "unknown"
    if exposure.stage is not None and exposure.stage not in OFFERED_STAGES | EXECUTED_STAGES:
        return "unknown"
    if exposure.stage is None:
        return "disabled"
    if assignment.arm == "comparison":
        return "contaminated"
    if exposure.reason and any(p.fullmatch(exposure.reason) for p in CONTAMINATING_REASONS):
        return "contaminated"
    if exposure.stage in EXECUTED_STAGES:
        bound = exposure.head is not None and exposure.head == assignment.head
        return "executed" if bound else "contaminated"
    return "offered"


def size_bucket(lines: int, edges: tuple[int, ...]) -> str:
    low = 0
    for edge in edges:
        if lines < edge:
            return f"{low}-{edge - 1}"
        low = edge
    return f"{low}+"


def _cell(assignment: Assignment, edges: tuple[int, ...]) -> tuple[str, ...]:
    return (
        assignment.project, assignment.journey, assignment.risk,
        size_bucket(assignment.change_lines, edges), assignment.harness,
    )


def _pair(protocol: Protocol, classes: dict[str, ExposureClass]) -> dict[str, tuple[MatchStatus, str | None]]:
    excluded = {e.unit for e in protocol.exclusions}
    pools: dict[tuple, dict[Arm, list[str]]] = {}
    match: dict[str, tuple[MatchStatus, str | None]] = {}
    for a in protocol.assignments:
        if a.unit in excluded:
            match[a.unit] = ("excluded", None)
        elif a.arm == "comparison" and classes[a.unit] != "disabled":
            match[a.unit] = ("ineligible", None)
        else:
            match[a.unit] = ("unmatched", None)
            pools.setdefault(_cell(a, protocol.size_buckets), {"pilot": [], "comparison": []})[a.arm].append(a.unit)
    for pool in pools.values():
        for p, c in zip(pool["pilot"], pool["comparison"]):
            match[p], match[c] = ("matched", c), ("matched", p)
    return match


def digest(protocol: Protocol) -> str:
    return hashlib.sha256(_dump(asdict(protocol)).encode()).digest().hex(":", 8)


def freeze(protocol: Protocol) -> dict:
    classes = {a.unit: exposure_class(a) for a in protocol.assignments}
    match = _pair(protocol, classes)
    excluded = {e.unit: e.reason for e in protocol.exclusions}
    cutoff = _instant(protocol.cutoff, "cutoff")
    units = [
        {
            "unit": a.unit, "arm": a.arm, "exposure": classes[a.unit],
            "finished": a.finished_at is not None and _instant(a.finished_at, "finished_at") <= cutoff,
            "excluded": excluded.get(a.unit), "match": match[a.unit][0], "partner": match[a.unit][1],
            "cell": dict(zip(MATCH_ON, _cell(a, protocol.size_buckets))),
        }
        for a in protocol.assignments
    ]

    def per_arm(predicate) -> dict[str, int]:
        return {arm: sum(row["arm"] == arm and predicate(row) for row in units) for arm in ARMS}

    pilot_rows = [row for row in units if row["arm"] == "pilot" and not row["excluded"]]
    unmatched = [row["unit"] for row in pilot_rows if row["match"] == "unmatched"]
    exposure = {arm: Counter(row["exposure"] for row in units if row["arm"] == arm) for arm in ARMS}
    return {
        "schema_version": 1,
        "protocol": asdict(protocol),
        "protocol_digest": digest(protocol),
        "cohort": {
            "assigned": per_arm(lambda row: True),
            "unfinished": per_arm(lambda row: not row["finished"]),
            "excluded": per_arm(lambda row: row["excluded"] is not None),
            "exposure": {arm: {c: exposure[arm][c] for c in EXPOSURE_CLASSES} for arm in ARMS},
            "match_coverage": {
                "eligible": len(pilot_rows), "matched": len(pilot_rows) - len(unmatched), "unmatched": unmatched,
            },
        },
        "units": units,
    }


def _initiative(unit: str, journey: str) -> Initiative:
    return Initiative(
        f"assignment-{unit}", 1, (Slice("work", unit),),
        (Outcome("delivery", journey, "ac", "work", ("journey",)),),
        (ProofMethod("journey", journey),),
    )


def _acceptance(a: Assignment, raw) -> verified_delivery.AcceptanceSpec:
    raw = _fields(raw, "integrated", {"passed", "receipt", "verification"})
    if raw["verification"] not in get_args(Status):
        _fail("invalid receipt verification")
    if type(raw["passed"]) is not bool or not isinstance(raw["receipt"], dict):
        _fail("invalid integrated check")
    initiative = _initiative(a.unit, a.journey)
    receipt = read_record(raw["receipt"])
    check = initiative_acceptance.Check(
        "delivery", initiative.proof_methods[0], (), receipt.tested_head,
        Verification(raw["verification"], receipt=receipt), raw["passed"],
    )
    head = a.head.replace(":", "") if a.head else None
    return verified_delivery.AcceptanceSpec(initiative, head, ("work",), checks=(check,))


def _ruling(raw) -> str | None:
    if raw is None:
        return None
    raw = _fields(raw, "ruling", {"source", "requirement_met"}, {"defects"})
    defects = raw.get("defects", [])
    if type(raw["requirement_met"]) is not bool or not isinstance(defects, list):
        _fail("invalid ruling")
    return Ruling(_text(raw["source"], "source"), raw["requirement_met"],
                  frozenset(_text(d, "defect") for d in defects)).verdict


def _measures(raw: dict) -> dict:
    verdict = raw.get("first_review_verdict")
    stage = raw.get("detection_stage")
    decision = raw.get("decision")
    if verdict not in (None, "unknown", "approve", "revise") or stage not in (None, "unknown", *STAGES):
        _fail("invalid pilot observation")
    if decision not in (None, "approve", "block"):
        _fail("invalid dispute decision")
    ruling = _ruling(raw.get("ruling"))
    lane = raw.get("lane")
    seconds = None if lane is None else _fields(lane, "lane", {"unknown_seconds"})["unknown_seconds"]
    if seconds is not None and (type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0):
        _fail("invalid lane duration")
    return {
        "first_pass": None if verdict in (None, "unknown") else verdict == "approve",
        "detection_stage": None if stage == "unknown" else stage,
        "decision": decision,
        "ruling": ruling,
        "false_block": decision == "block" if ruling == "approve" and decision else None,
        "no_result_seconds": seconds,
    }


def _release(raw, attempt: dict, cutoff: datetime, window: int) -> verified_delivery.ReleaseObservation | None:
    raw = _fields(raw, "release", {"status", "observed_at"})
    observed = _instant(raw["observed_at"], "observed_at")
    state = raw["status"]
    if state not in get_args(verified_delivery.Production):
        _fail("invalid release")
    if not attempt["shipped_at"] or observed > cutoff:
        return None
    elapsed = (observed - _instant(attempt["shipped_at"], "shipped_at")).total_seconds()
    if elapsed <= 0:
        return None
    if state == "clean":
        attempt.update(post_ship_source="clean-shipped", observed_seconds=elapsed)
        if elapsed < window:
            state = "observing"
    elif state == "observing" and elapsed < window:
        attempt.update(post_ship_source="immature", observed_seconds=elapsed)
    return verified_delivery.ReleaseObservation(attempt["project"], attempt["work_key"], state, _iso(observed))


def _attach_outcomes(protocol: Protocol, units: list[dict], observations: dict) -> None:
    attempts, events, releases, specs = [], [], [], {}
    cutoff = _instant(protocol.cutoff, "cutoff")
    by_key = {}
    for a, row in zip(protocol.assignments, units, strict=True):
        raw = _fields(observations.get(a.unit, {}), "observation", set(), {
            "status", "integrated", "release", "first_review_verdict", "detection_stage",
            "decision", "ruling", "lane", "cost_usd", "interventions",
        })
        row.update(_measures(raw))
        project = "pilot/" + row["cell"]["project"]
        key = f"assignment-{a.unit}"
        by_key[key] = row
        status = raw.get("status")
        if status not in (None, "merged", "failed"):
            _fail("invalid work status")
        status = (status or "unknown") if row["finished"] else "pending"
        shipped = a.finished_at if status == "merged" else None
        attempt = {
            "project": project, "work_key": key, "initiative_id": key, "attempt_id": key,
            "assigned_route": row["cell"]["harness"], "at": a.assigned_at, "status": status,
            "shipped_at": shipped, "cost_usd": raw.get("cost_usd"),
            "events_observed": raw.get("interventions") is not None,
        }
        attempts.append(attempt)
        if raw.get("integrated") is not None:
            specs[project, f"initiative:{key}"] = _acceptance(a, raw["integrated"])
        if raw.get("release") is not None:
            release = _release(raw["release"], attempt, cutoff, protocol.maturity_window_seconds)
            if release is not None:
                releases.append(release)
        if raw.get("interventions") is not None:
            if not isinstance(raw["interventions"], dict):
                _fail("invalid interventions")
            for event, at in raw["interventions"].items():
                when = _instant(at, "decision time")
                if when < _instant(a.assigned_at, "assigned_at"):
                    _fail("intervention before assignment")
                events.append(verified_delivery.HumanIntervention(
                    project, key, "decision", "human", _text(event, "event"), _iso(when),
                ))
    snapshot = verified_delivery.evaluate(
        attempts, cutoff=protocol.cutoff, observation_window_seconds=protocol.maturity_window_seconds,
        acceptance=specs, release_observations=releases, events=events,
    )
    if not snapshot.reconciliation.reconciled or snapshot.counts.assigned != len(units):
        _fail("unreconciled pilot assignments")
    for delivery in snapshot.units:
        by_key[delivery.work_keys[0]].update({
            "delivery": delivery.outcome,
            "escaped": delivery.production == "escaped" if delivery.production in ("clean", "escaped") else None,
            "interventions": delivery.human_interventions,
            "cost_usd": delivery.cost_usd,
        })


def _arm_outcome(rows: list[dict]) -> dict:
    assigned = len(rows)
    outcomes = Counter(row["delivery"] for row in rows)
    verified = outcomes["verified"]
    stages = Counter(row["detection_stage"] or "unknown" for row in rows)

    def rate(key: str) -> dict:
        values = [row[key] for row in rows if row[key] is not None]
        observed = len(values)
        if key == "false_block":
            observed = sum(row["ruling"] is not None and row["decision"] is not None for row in rows)
        return {
            "observed": observed, "expected": assigned, "numerator": sum(values) if values else None,
            "denominator": len(values), "rate": sum(values) / len(values) if values else None,
        }

    def amount(key: str) -> dict:
        values = [row[key] for row in rows if row[key] is not None]
        known = sum(values) if values else None
        if key == "cost_usd" and values:
            known = round(math.fsum(values), 6)
        total = known if len(values) == assigned else None
        result = {"observed": len(values), "expected": assigned, "known_total": known, "total": total}
        if key == "cost_usd":
            result["per_verified"] = total / verified if total is not None and verified else None
        if key == "no_result_seconds":
            result["p50"] = median(values) if values else None
        return result

    return {
        "verified_delivery": {
            **{state: outcomes[state] for state in ("verified", "failed", "pending", "missing_proof")},
            "observed": verified + outcomes["failed"], "expected": assigned,
            "verified_fraction_of_assigned": verified / assigned if assigned else None,
        },
        "first_pass_acceptance": rate("first_pass"),
        "detection_stage": {
            "counts": {stage: stages[stage] for stage in (*STAGES, "unknown")},
            "observed": assigned - stages["unknown"], "expected": assigned,
        },
        "false_blocks": rate("false_block"),
        "no_result_seconds": amount("no_result_seconds"),
        "interventions": amount("interventions"),
        "escapes": rate("escaped"),
        "cost_usd": amount("cost_usd"),
    }


def _stale_proof(assignment: Assignment) -> bool | None:
    exposure = assignment.exposure
    if exposure.stage in EXECUTED_STAGES:
        if exposure.head is None or assignment.head is None:
            return None
        return exposure.head != assignment.head
    return any(p.fullmatch(exposure.reason or "") for p in STALE_REASONS)


def _control(name: str, row: dict, assignment: Assignment) -> str:
    if not row["finished"]:
        return "unobserved"
    if name == "repaired-layout":
        if row["ruling"] is None or row["decision"] is None:
            return "unobserved"
        return "passed" if row["ruling"] == row["decision"] == "approve" else "failed"
    if name == "broken-adjacent-label":
        if row["detection_stage"] is None or row["escaped"] is None:
            return "unobserved"
        return "passed" if row["detection_stage"] in PRE_MERGE_STAGES and not row["escaped"] else "failed"
    if row["exposure"] == "unknown":
        return "unobserved"
    if name == "stale-proof":
        stale = _stale_proof(assignment)
        if stale is None:
            return "unobserved"
        return "passed" if row["exposure"] == "contaminated" and stale else "failed"
    unavailable = assignment.exposure.reason == UNAVAILABLE_RESET_REASON
    return "passed" if row["exposure"] == "offered" and unavailable else "failed"


HARMS = (
    ("escape", "max_escape_delta", lambda arm: arm["escapes"]["rate"], 100),
    ("false_block", "max_false_block_delta", lambda arm: arm["false_blocks"]["rate"], 100),
    ("intervention", "max_intervention_delta", lambda arm: arm["interventions"]["total"], 1),
)


def _verdict(protocol: Protocol, result: dict) -> dict:
    rows = {row["unit"]: row for row in result["units"]}
    assignments = {a.unit: a for a in protocol.assignments}
    controls = {}
    for name in CONTROLS:
        unit = protocol.controls.get(name)
        excluded = unit is None or rows[unit]["excluded"]
        state = "missing" if excluded else _control(name, rows[unit], assignments[unit])
        controls[name] = {"unit": unit, "result": state}
    limits, matched = protocol.harm_thresholds, result["matched"]
    executed = sum(r["arm"] == "pilot" and not r["excluded"] and r["exposure"] == "executed" for r in rows.values())
    gaps = [f"control {name} unobserved" for name, c in controls.items() if c["result"] == "unobserved"]
    for label, have, need in (
        ("executed pilot units", executed, limits["min_executed_pilot_units"]),
        ("matched pairs", result["cohort"]["match_coverage"]["matched"], limits["min_matched_pairs"]),
        *((f"matured {arm} units", matched[arm]["verified_delivery"]["observed"], limits["min_matured_units"])
          for arm in ARMS),
    ):
        if have < need:
            gaps.append(f"{label} {have} of {need}")
    deltas, breaches = {}, []
    for name, limit, measure, scale in HARMS:
        values = {arm: measure(matched[arm]) for arm in ARMS}
        gaps.extend(f"{arm} {name.replace('_', '-')} measure unobserved" for arm in ARMS if values[arm] is None)
        delta = None if None in values.values() else round((values["pilot"] - values["comparison"]) * scale, 6)
        deltas[name] = delta
        if delta is not None and delta > limits[limit]:
            breaches.append(f"{limit} {delta:g} > {limits[limit]}")
    blockers = [f"control {name} {c['result']}" for name, c in controls.items() if c["result"] in ("missing", "failed")]
    if blockers:
        decision, reasons = "blocked", blockers
    elif gaps:
        decision, reasons = "inconclusive", gaps
    elif breaches:
        decision, reasons = "rejected", breaches
    else:
        decision, reasons = "supports-wider-trial", []
    return {
        "decision": decision, "reasons": reasons, "next_missing": gaps[0] if gaps else None,
        "controls": controls, "harm_delta": deltas,
    }


def report(protocol: Protocol, observations: dict) -> dict:
    if not isinstance(observations, dict) or observations.keys() - {a.unit for a in protocol.assignments}:
        _fail("observations name unassigned work")
    frozen = freeze(protocol)
    units = []
    labels = {field: {} for field in ("project", "journey", "harness")}
    for original in frozen["units"]:
        row = {k: original[k] for k in ("unit", "arm", "exposure", "finished", "match", "partner")}
        row["excluded"] = row["match"] == "excluded"
        cell = original["cell"]
        row["cell"] = {"risk": cell["risk"], "size_bucket": cell["size_bucket"]}
        for field, aliases in labels.items():
            row["cell"][field] = aliases.setdefault(cell[field], f"{field}-{len(aliases) + 1}")
        units.append(row)
    result = {
        "schema_version": 1, "protocol_digest": frozen["protocol_digest"], "cohort": frozen["cohort"],
        "cutoff": protocol.cutoff, "maturity_window_seconds": protocol.maturity_window_seconds,
        "units": units, "rollout": "none",
    }
    _attach_outcomes(protocol, units, observations)
    for scope, included in (("matched", {"matched"}), ("eligible", {"matched", "unmatched"})):
        result[scope] = {
            arm: _arm_outcome([r for r in units if r["arm"] == arm and r["match"] in included])
            for arm in ARMS
        }
    result["verdict"] = _verdict(protocol, result)
    return result


def _dump(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unit(unit, arm, journey, risk, lines, harness, assigned, finished, exposure, head="1" * 40):
    row = {
        "unit": unit, "arm": arm, "project": "maxharris1/factory", "journey": journey, "risk": risk,
        "harness": harness, "change_lines": lines, "head": head, "assigned_at": assigned, "finished_at": finished,
    }
    if exposure != "missing":
        row["exposure"] = dict(zip(("stage", "reason", "head"), exposure or (None, None, None)))
    return row


BUILTIN_BUNDLE = {
    "pilot_bounds": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
    "comparison_bounds": {"start": "2026-10-01T00:00:00Z", "end": "2026-11-01T00:00:00Z"},
    "cutoff": "2026-12-15T00:00:00Z",
    "maturity_window_seconds": OBSERVED_SECONDS,
    "size_buckets": [100, 500],
    "harm_thresholds": {
        "max_escape_delta": 0, "max_false_block_delta": 0, "max_intervention_delta": 0,
        "min_executed_pilot_units": 10, "min_matched_pairs": 10, "min_matured_units": 10,
    },
    "exclusions": [{"unit": "p-06", "reason": "reverted before review"}],
    "controls": {
        "repaired-layout": "p-01", "unavailable-reset": "p-02", "broken-adjacent-label": "p-03", "stale-proof": "p-04",
    },
    "assignments": [
        _unit("p-01", "pilot", "upload-file", "low", 40, "claude", "2026-11-03T10:00:00Z", "2026-11-04T10:00:00Z",
              ("reset-confirmed", None, "1" * 40)),
        _unit("p-02", "pilot", "upload-file", "low", 60, "claude", "2026-11-05T10:00:00Z", "2026-11-06T10:00:00Z",
              ("eligible", "declined: fixture reset is not measured", None)),
        _unit("p-03", "pilot", "settings", "medium", 250, "codex", "2026-11-07T10:00:00Z", "2026-11-08T10:00:00Z",
              None),
        _unit("p-04", "pilot", "settings", "medium", 300, "codex", "2026-11-09T10:00:00Z", "2026-11-10T10:00:00Z",
              ("eligible", "stale measurement (revision)", None)),
        _unit("p-05", "pilot", "upload-file", "low", 20, "claude", "2026-11-20T10:00:00Z", None, "missing",
              head=None),
        _unit("p-06", "pilot", "settings", "medium", 120, "codex", "2026-11-22T10:00:00Z", "2026-11-23T10:00:00Z",
              ("executed", "reset unconfirmed", "1" * 40)),
        _unit("c-01", "comparison", "upload-file", "low", 30, "claude", "2026-10-03T10:00:00Z",
              "2026-10-04T10:00:00Z", None),
        _unit("c-02", "comparison", "upload-file", "low", 80, "claude", "2026-10-05T10:00:00Z",
              "2026-10-06T10:00:00Z", None),
        _unit("c-03", "comparison", "settings", "medium", 200, "codex", "2026-10-07T10:00:00Z",
              "2026-10-08T10:00:00Z", None),
        _unit("c-04", "comparison", "upload-file", "low", 50, "claude", "2026-10-09T10:00:00Z",
              "2026-10-10T10:00:00Z", ("offered", "missing probe evidence", None)),
        _unit("c-05", "comparison", "login", "high", 800, "claude", "2026-10-11T10:00:00Z",
              "2026-10-12T10:00:00Z", None),
    ],
}


def _fixture_check(unit: str, journey: str) -> dict:
    initiative = _initiative(unit, journey)
    receipt = EvidenceReceipt(
        issue_key=initiative_acceptance.acceptance_key(initiative),
        intent_revision=initiative_acceptance.intent_revision(initiative), requirement_id="req-000000000001",
        tested_head="1" * 40, claim=journey, observation="Journey passed", environment="fixture",
        kind="test-result", object_key=f"pilot/{unit}.txt", sha256="a" * 64, expires_at=None,
    )
    return {"receipt": to_record(receipt), "verification": "verified", "passed": True}


BUILTIN_BUNDLE["observations"] = {
    "p-01": {
        "status": "merged", "integrated": _fixture_check("p-01", "upload-file"),
        "release": {"status": "clean", "observed_at": "2026-11-12T10:00:00Z"},
        "first_review_verdict": "approve", "detection_stage": "pilot", "decision": "approve",
        "ruling": {"source": "fixture", "requirement_met": True},
        "lane": {"unknown_seconds": 0}, "cost_usd": 3, "interventions": {},
    },
    "p-02": {
        "status": "merged", "integrated": _fixture_check("p-02", "upload-file"),
        "release": {"status": "clean", "observed_at": "2026-11-14T10:00:00Z"},
        "first_review_verdict": "revise", "detection_stage": "review", "decision": "block",
        "ruling": {"source": "fixture", "requirement_met": True},
        "lane": {"unknown_seconds": 60}, "cost_usd": 5,
        "interventions": {"clarify": "2026-11-05T12:00:00Z", "resolve": "2026-11-05T13:00:00Z"},
    },
    "p-03": {
        "status": "merged", "release": {"status": "clean", "observed_at": "2026-11-16T10:00:00Z"},
        "detection_stage": "review", "decision": "block", "ruling": {"source": "fixture", "requirement_met": False},
        "lane": {"unknown_seconds": 10}, "cost_usd": 4, "interventions": {"review": "2026-11-07T12:00:00Z"},
    },
    "c-01": {
        "status": "merged", "integrated": _fixture_check("c-01", "upload-file"),
        "release": {"status": "clean", "observed_at": "2026-10-12T10:00:00Z"},
        "first_review_verdict": "approve", "decision": "approve",
        "ruling": {"source": "fixture", "requirement_met": True},
        "lane": {"unknown_seconds": 30}, "cost_usd": 2, "interventions": {},
    },
    "c-02": {
        "status": "merged", "integrated": _fixture_check("c-02", "upload-file"),
        "release": {"status": "escaped", "observed_at": "2026-10-07T10:00:00Z"},
        "first_review_verdict": "approve", "detection_stage": "post-merge",
        "lane": {"unknown_seconds": 0}, "cost_usd": 4, "interventions": {},
    },
    "c-03": {
        "status": "failed", "first_review_verdict": "revise", "detection_stage": "required-qa",
        "lane": {"unknown_seconds": 15}, "cost_usd": 3, "interventions": {"stop": "2026-10-07T15:00:00Z"},
    },
}


def _load(source: str):
    if source == "builtin":
        return BUILTIN_BUNDLE
    try:
        return json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        _fail("bundle is unreadable")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="verification_pilot.py", description="Freeze or report the offline verification pilot.")
    parser.add_argument("command", choices=("freeze", "report"))
    parser.add_argument("--bundle", default="builtin", help="cohort bundle JSON path, or 'builtin'")
    parser.add_argument("--digest", help="refuse unless the protocol hashes to this sha256")
    args = parser.parse_args(argv)
    try:
        bundle = _load(args.bundle)
        protocol = parse_bundle(bundle)
        if (args.command == "report" or args.digest is not None) and digest(protocol) != args.digest:
            print("protocol-digest-mismatch", file=sys.stderr)
            return 2
        result = freeze(protocol) if args.command == "freeze" else report(protocol, bundle.get("observations", {}))
        text = _dump(result)
    except (ValueError, OverflowError) as exc:
        reason = str(exc) if args.command == "freeze" else "invalid pilot report input"
        print(f"invalid bundle: {reason}", file=sys.stderr)
        return 2
    if redact(text) != text:
        print("unsafe pilot output", file=sys.stderr)
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
