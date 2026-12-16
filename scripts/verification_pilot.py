"""Freeze the verification pilot protocol and its matched cohort, offline and read-only."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NoReturn

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from lib.post_ship import OBSERVED_SECONDS
from lib.redact import redact

Arm = Literal["pilot", "comparison"]
ExposureClass = Literal["disabled", "offered", "executed", "contaminated", "unknown"]
MatchStatus = Literal["matched", "unmatched", "excluded", "ineligible"]
ARMS: tuple[Arm, ...] = ("pilot", "comparison")
EXPOSURE_CLASSES: tuple[ExposureClass, ...] = ("disabled", "offered", "executed", "contaminated", "unknown")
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
        {"maturity_window_seconds"},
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
    return Protocol(
        pilot_bounds=Window(_iso(pilot[0]), _iso(pilot[1])),
        comparison_bounds=Window(_iso(comparison[0]), _iso(comparison[1])),
        cutoff=_iso(cutoff), maturity_window_seconds=maturity, size_buckets=tuple(edges),
        assignments=tuple(assignments), exclusions=tuple(exclusions),
        harm_thresholds={k: _count(thresholds[k], f"harm_thresholds.{k}") for k in THRESHOLDS},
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


def _load(source: str):
    if source == "builtin":
        return BUILTIN_BUNDLE
    try:
        return json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        _fail("bundle is unreadable")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="verification_pilot.py", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("freeze",))
    parser.add_argument("--bundle", default="builtin", help="cohort bundle JSON path, or 'builtin'")
    parser.add_argument("--digest", help="refuse unless the protocol hashes to this sha256")
    args = parser.parse_args(argv)
    try:
        protocol = parse_bundle(_load(args.bundle))
    except ValueError as exc:
        print(f"invalid bundle: {exc}", file=sys.stderr)
        return 2
    if args.digest is not None and digest(protocol) != args.digest:
        print("protocol-digest-mismatch", file=sys.stderr)
        return 2
    text = _dump(freeze(protocol))
    if redact(text) != text:
        print("unsafe pilot output", file=sys.stderr)
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
