import argparse
import math
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.qa_lane_diagnosis import _percentile, parse_utc
from lib.qa_provider_eval import (
    AssignmentYield, ClusterInterval, _canonical_digest, _input_text, _interval, _load_json,
    _nonempty_str, _record, render,
)

ARMS = ("claude", "cursor", "gemini")
STREAMS = ("control", "live")
ATTEMPT_DISPOSITIONS = (
    "returned", "cancelled", "active", "launch-failed", "setup-fault", "timeout", "missing-observation",
)
OUTCOMES = ("no-run", *ATTEMPT_DISPOSITIONS)


def _fraction(value: object, field: str) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError(f"{field} must be in [0, 1]")
    return float(value)


def _arm(value: object, field: str) -> str:
    if value not in ARMS:
        raise ValueError(f"{field} must be one of {', '.join(ARMS)}")
    return value


@dataclass(frozen=True)
class TrialCriteria:
    frozen_at: str
    target_shares: dict[str, float]
    max_share_drift: float

    def __post_init__(self) -> None:
        frozen = parse_utc(_nonempty_str(self.frozen_at, "frozen_at"))
        object.__setattr__(self, "frozen_at", frozen.isoformat().replace("+00:00", "Z"))
        if not isinstance(self.target_shares, dict) or set(self.target_shares) != set(ARMS):
            raise ValueError("target_shares must name every arm")
        shares = {arm: _fraction(self.target_shares[arm], f"target_shares.{arm}") for arm in ARMS}
        if not all(shares.values()) or not math.isclose(math.fsum(shares.values()), 1):
            raise ValueError("target_shares must be positive and sum to one")
        object.__setattr__(self, "target_shares", shares)
        object.__setattr__(self, "max_share_drift", _fraction(self.max_share_drift, "max_share_drift"))


@dataclass(frozen=True)
class Attempt:
    served: str | None
    disposition: str
    cost_usd: float | None
    result: str | None = None
    created_at: datetime | None = None
    returned_at: datetime | None = None
    evidence_ok: bool | None = None


@dataclass(frozen=True)
class Grade:
    graded_by: str
    blinded: bool
    correct: bool
    evidence_ok: bool
    detected: bool
    false_findings: bool
    resolved_at: datetime | None = None


@dataclass(frozen=True)
class Ticket:
    ticket: str
    stream: str
    requested: str
    assigned: str
    attempts: tuple[Attempt, ...]
    defect_present: bool | None = None
    grade: Grade | None = None

    @property
    def outcome(self) -> str:
        return self.attempts[-1].disposition if self.attempts else "no-run"

    @property
    def served(self) -> str | None:
        return next((a.served for a in reversed(self.attempts) if a.served is not None), None)

    @property
    def first_return(self) -> Attempt | None:
        if self.attempts and self.attempts[0].disposition == "returned":
            return self.attempts[0]
        return None

    @property
    def independent_grade(self) -> Grade | None:
        if self.grade and self.grade.blinded and all(
            self.grade.graded_by.casefold() != a.served for a in self.attempts
        ):
            return self.grade
        return None


@dataclass(frozen=True)
class Cohort:
    criteria: TrialCriteria
    tickets: tuple[Ticket, ...]


def _timestamp(value: object) -> datetime | None:
    return None if value is None else parse_utc(_nonempty_str(value, "timestamp"))


def _grade(raw: object) -> Grade:
    row = _record(raw, Grade, optional=("resolved_at",))
    flags = ("blinded", "correct", "evidence_ok", "detected", "false_findings")
    if any(type(row[key]) is not bool for key in flags):
        raise ValueError("grade flags must be boolean")
    return Grade(_input_text(row["graded_by"], "graded_by"), row["blinded"], row["correct"],
                 row["evidence_ok"], row["detected"], row["false_findings"], _timestamp(row.get("resolved_at")))


def _attempt(raw: object) -> Attempt:
    row = _record(raw, Attempt, optional=("result", "created_at", "returned_at", "evidence_ok"))
    served = None if row["served"] is None else _arm(row["served"], "served")
    if row["disposition"] not in ATTEMPT_DISPOSITIONS:
        raise ValueError("unknown attempt disposition")
    if row["disposition"] == "returned" and served is None:
        raise ValueError("a returned attempt names the profile that served it")
    cost = row["cost_usd"]
    if cost is not None and (type(cost) not in (int, float) or not 0 <= cost < math.inf):
        raise ValueError("cost_usd must be a finite nonnegative number or null")
    result = row.get("result")
    if result is not None and (result not in ("PASS", "FAIL") or row["disposition"] != "returned"):
        raise ValueError("only a returned attempt can have a PASS or FAIL result")
    evidence = row.get("evidence_ok")
    if evidence is not None and type(evidence) is not bool:
        raise ValueError("evidence_ok must be boolean")
    created, returned = _timestamp(row.get("created_at")), _timestamp(row.get("returned_at"))
    if created and returned and returned < created:
        raise ValueError("return precedes assignment")
    return Attempt(served, row["disposition"], None if cost is None else float(cost),
                   result, created, returned, evidence)


def _ticket(raw: object) -> Ticket:
    row = _record(raw, Ticket, optional=("defect_present", "grade"))
    if row["stream"] not in STREAMS:
        raise ValueError("stream must be live or control")
    if not isinstance(row["attempts"], list):
        raise ValueError("attempts must be a list")
    defect = row.get("defect_present")
    if defect is not None and type(defect) is not bool:
        raise ValueError("defect_present must be boolean")
    return Ticket(
        _input_text(row["ticket"], "ticket"), row["stream"], _arm(row["requested"], "requested"),
        _arm(row["assigned"], "assigned"), tuple(_attempt(attempt) for attempt in row["attempts"]),
        defect, _grade(row["grade"]) if row.get("grade") is not None else None,
    )


def cohort_from_mapping(raw: object) -> Cohort:
    row = _record(raw, Cohort)
    criteria = TrialCriteria(**_record(row["criteria"], TrialCriteria))
    if not isinstance(row["tickets"], list):
        raise ValueError("tickets must be a list")
    tickets = tuple(_ticket(ticket) for ticket in row["tickets"])
    if len({ticket.ticket for ticket in tickets}) != len(tickets):
        raise ValueError("duplicate ticket: record repeat attempts on the original ticket")
    return Cohort(criteria, tickets)


def load_cohort(path: Path) -> Cohort:
    return cohort_from_mapping(_load_json(path))


def synthetic_cohort() -> dict:
    criteria = {
        "frozen_at": "2026-12-01T00:00:00Z",
        "target_shares": {"cursor": 0.4, "claude": 0.3, "gemini": 0.3},
        "max_share_drift": 0.05,
    }
    prices = {"cursor": 0.5, "claude": 0.8, "gemini": 0.3}
    special = {
        "cursor-01": ("gemini", [("claude", "returned", 0.8)]),
        "cursor-02": ("cursor", []),
        "cursor-03": ("cursor", [("cursor", "cancelled", 0.1)]),
        "claude-01": ("claude", [("claude", "timeout", 0.8), (None, "launch-failed", 0.0),
                                 ("claude", "returned", 0.8)]),
        "claude-02": ("claude", [("claude", "active", None)]),
        "claude-03": ("claude", [("claude", "setup-fault", 0.2)]),
        "gemini-01": ("cursor", [("gemini", "timeout", 0.3)]),
        "gemini-02": ("gemini", [("gemini", "missing-observation", None)]),
        "gemini-03": ("gemini", [(None, "launch-failed", 0.0)]),
    }
    tickets = []
    for arm, count in (("cursor", 40), ("claude", 30), ("gemini", 30)):
        for n in range(1, count + 1):
            ticket = f"{arm}-{n:02d}"
            requested, attempts = special.get(ticket, (arm, [(arm, "returned", prices[arm])]))
            row = {
                "ticket": ticket, "stream": "live", "requested": requested, "assigned": arm,
                "attempts": [{"served": s, "disposition": d, "cost_usd": c} for s, d, c in attempts],
            }
            if ticket not in special:
                defect = n % 2 == 0
                row["defect_present"] = defect
                row["attempts"][0].update(result="FAIL" if defect else "PASS", evidence_ok=True,
                                          created_at="2026-12-02T00:00:00Z", returned_at="2026-12-02T00:01:00Z")
                if n != 4:
                    row["grade"] = {
                        "graded_by": "auditor", "blinded": True, "correct": True, "evidence_ok": True,
                        "detected": defect, "false_findings": False, "resolved_at": "2026-12-02T00:02:00Z",
                    }
            tickets.append(row)
    for arm in ARMS:
        tickets.append({
            "ticket": f"control-{arm}", "stream": "control", "requested": arm, "assigned": arm,
            "attempts": [{"served": arm, "disposition": "returned", "cost_usd": prices[arm]}],
        })
    return {"criteria": criteria, "tickets": tickets}


@dataclass(frozen=True)
class ResolutionTime:
    timed: int
    p50_seconds: float | None
    p90_seconds: float | None


@dataclass(frozen=True)
class ArmScore:
    pass_rate: ClusterInterval
    correctness: ClusterInterval
    evidence_valid: ClusterInterval
    detection: ClusterInterval
    clean_false_findings: ClusterInterval
    first_return: ClusterInterval
    verified_yield: AssignmentYield
    time_to_verified_resolution: ResolutionTime
    spend: str
    total_metered_cost: float | None
    cost_per_correct_eligible: float | None


@dataclass(frozen=True)
class ArmReconciliation:
    requested: int
    assigned: int
    served: int
    served_attempts: int
    target_share: float | None
    assigned_share: float | None
    share_drift: float | None
    within_drift: bool | None
    fallbacks: int
    attempts: int
    repeat_attempts: int
    cost_usd: float | None
    repeat_attempt_cost_usd: float | None
    outcomes: dict[str, int]
    score: ArmScore


@dataclass(frozen=True)
class Transition:
    requested: str
    assigned: str
    served: str | None
    tickets: int


@dataclass(frozen=True)
class StreamReconciliation:
    tickets: int
    unserved: int
    arms: dict[str, ArmReconciliation]
    transitions: tuple[Transition, ...]


@dataclass(frozen=True)
class Reconciliation:
    criteria_digest: str
    live: StreamReconciliation
    control: StreamReconciliation


def _cost(attempts: list[Attempt]) -> float | None:
    costs = [attempt.cost_usd for attempt in attempts]
    return None if None in costs else round(math.fsum(costs), 6)


def score_arm(tickets: Sequence[Ticket]) -> ArmScore:
    returns, passes, evidence, judgments = [], [], [], []
    detections, false_findings, confirmed, possible = [], [], [], []
    seconds = []
    for index, ticket in enumerate(tickets):
        cluster = (0, index)
        first = ticket.first_return
        returns.append((cluster, first is not None))
        result = first.result if first else None
        grade = ticket.independent_grade if result else None
        valid = False
        if first:
            audited = grade.evidence_ok if grade else first.evidence_ok is True
            valid = result is not None and audited and first.evidence_ok is not False
            evidence.append((cluster, valid))
        if result:
            passes.append((cluster, result == "PASS"))
        consistent = ticket.defect_present is None or ticket.defect_present == (result == "FAIL")
        supported = valid and consistent
        verified = supported and grade is not None and grade.correct
        if grade:
            judgments.append((cluster, verified))
            if verified and first.created_at and grade.resolved_at:
                if grade.resolved_at < (first.returned_at or first.created_at):
                    raise ValueError("resolution precedes the first assessment")
                seconds.append((grade.resolved_at - first.created_at).total_seconds())

        confirmed.append((cluster, verified))
        possible.append((cluster, verified or (supported and grade is None)))
        if ticket.defect_present is True:
            detections.append((cluster, verified and grade.detected))
        elif ticket.defect_present is False:
            false_findings.append((cluster, grade is not None and grade.false_findings))

    seconds.sort()
    first_return, evidence_valid = _interval(returns), _interval(evidence)
    lower, upper = _interval(confirmed), _interval(possible)
    cost = _cost([attempt for ticket in tickets for attempt in ticket.attempts])
    return ArmScore(
        pass_rate=_interval(passes), correctness=_interval(judgments), evidence_valid=evidence_valid,
        detection=_interval(detections), clean_false_findings=_interval(false_findings), first_return=first_return,
        verified_yield=AssignmentYield(
            len(tickets), first_return.successes, evidence_valid.successes, len(judgments),
            lower.successes, upper.successes - lower.successes, lower, upper,
        ),
        time_to_verified_resolution=ResolutionTime(
            len(seconds), _percentile(seconds, 0.5) if seconds else None, _percentile(seconds, 0.9) if seconds else None,
        ),
        spend="unknown" if cost is None else "metered", total_metered_cost=cost,
        cost_per_correct_eligible=cost / lower.successes if cost is not None and lower.successes else None,
    )


def _reconcile_stream(tickets: list[Ticket], target_shares: dict[str, float] | None,
                      max_share_drift: float) -> StreamReconciliation:
    requested = Counter(ticket.requested for ticket in tickets)
    served = Counter(ticket.served for ticket in tickets)
    served_attempts = Counter(attempt.served for ticket in tickets for attempt in ticket.attempts)
    arms = {}
    for arm in ARMS:
        assigned = [ticket for ticket in tickets if ticket.assigned == arm]
        repeats = [attempt for ticket in assigned for attempt in ticket.attempts[1:]]
        score = score_arm(assigned)
        outcomes = Counter(ticket.outcome for ticket in assigned)
        share = drift = within = target = None
        if target_shares is not None and tickets:
            target = target_shares[arm]
            share = len(assigned) / len(tickets)
            gap = abs(share - target)
            within = gap <= max_share_drift or math.isclose(gap, max_share_drift)
            drift = round(gap, 6)
        arms[arm] = ArmReconciliation(
            requested=requested[arm], assigned=len(assigned), served=served[arm],
            served_attempts=served_attempts[arm],
            target_share=target, assigned_share=share, share_drift=drift, within_drift=within,
            fallbacks=sum(any(a.served not in (None, arm) for a in ticket.attempts) for ticket in assigned),
            attempts=sum(len(ticket.attempts) for ticket in assigned), repeat_attempts=len(repeats),
            cost_usd=score.total_metered_cost, repeat_attempt_cost_usd=_cost(repeats),
            outcomes={outcome: outcomes[outcome] for outcome in OUTCOMES},
            score=score,
        )
    paths = Counter((ticket.requested, ticket.assigned, ticket.served) for ticket in tickets)
    transitions = tuple(
        Transition(*path, count)
        for path, count in sorted(paths.items(), key=lambda item: (item[0][:2], item[0][2] or ""))
    )
    return StreamReconciliation(len(tickets), served[None], arms, transitions)


def reconcile(cohort: Cohort) -> Reconciliation:
    criteria = cohort.criteria
    streams = {
        stream: [ticket for ticket in cohort.tickets if ticket.stream == stream] for stream in STREAMS
    }
    return Reconciliation(
        _canonical_digest(asdict(criteria)),
        live=_reconcile_stream(streams["live"], criteria.target_shares, criteria.max_share_drift),
        control=_reconcile_stream(streams["control"], None, criteria.max_share_drift),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reconcile and score a frozen three-arm QA cohort offline as JSON.")
    modes = parser.add_subparsers(dest="mode", required=True)
    report = modes.add_parser("report", help="Reconcile attempts and score assigned arms")
    source = report.add_mutually_exclusive_group(required=True)
    source.add_argument("--cohort", type=Path, help="Frozen cohort JSON with criteria and tickets")
    source.add_argument("--synthetic", action="store_true", help="Use the built-in synthetic 40/30/30 cohort")
    report.add_argument("--format", choices=("json",), default="json")
    args = parser.parse_args(argv)
    try:
        cohort = cohort_from_mapping(synthetic_cohort()) if args.synthetic else load_cohort(args.cohort)
        print(render(reconcile(cohort)))
    except OSError:
        parser.error("cannot read the cohort")
    except (ValueError, TypeError, KeyError):
        parser.error("invalid cohort")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
