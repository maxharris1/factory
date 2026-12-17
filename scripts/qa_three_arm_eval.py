import argparse
import math
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from statistics import NormalDist

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.qa_lane_diagnosis import _percentile, parse_utc
from lib.qa_mixed_policy import canonical_provider
from lib.qa_provider_eval import (
    AnalysisCriteria, AssignmentYield, ClusterInterval, Effect, QA_RUNNERS, _canonical_digest,
    _effect, _input_text, _interval, _load_json, _nonempty_str, _record, format_criteria_digest,
    prospective_sample_budget, render,
)

ARMS = ("claude", "cursor", "gemini")
STREAMS = ("control", "live")
PRIMARY_OUTCOMES = ("verified_correct",)
SECONDARY_OUTCOMES = (
    "clean_false_findings",
    "correctness",
    "cost_per_correct_eligible",
    "detection",
    "first_return",
    "time_to_verified_resolution",
)
ATTEMPT_DISPOSITIONS = (
    "returned", "cancelled", "active", "launch-failed", "setup-fault", "timeout", "missing-observation",
)
OUTCOMES = ("no-run", *ATTEMPT_DISPOSITIONS)
INCOMPLETE_OUTCOMES = ("active", "missing-observation")
SERVICE_DISPOSITIONS = ("returned", "timeout")
MAX_ENUMERATED_TICKETS = 50_000
MAX_EXACT_VERIFIED_TICKETS = 5_000
CLOSE_CALL_MARGIN = 1e-7
COVERAGE_ASSUMPTIONS = (
    "independent-assignment-at-target-shares",
    "every-assignment-counts-toward-its-arm",
    "fixed-live-ticket-volume",
)
COVERAGE_DISTINCT_FROM = ("statistical-power", "actual-service", "grading", "authorization")


def _fraction(value: object, field: str) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError(f"{field} must be in [0, 1]")
    return float(value) or 0.0


def _open_fraction(value: object, field: str) -> float:
    if type(value) not in (int, float) or not 0 < value < 1:
        raise ValueError(f"{field} must be in (0, 1)")
    return float(value)


def _arm(value: object, field: str) -> str:
    if value not in ARMS:
        raise ValueError(f"{field} must be one of {', '.join(ARMS)}")
    return value


def _provider_identity(label: str) -> str:
    return canonical_provider(label) or label.strip().casefold()


def _budget_carrier(
    frozen_at: str, family_alpha: float, comparisons: int, power: float,
    min_useful_effect: float, baseline_correct_rate: float, icc: float, mean_cluster_size: float,
) -> AnalysisCriteria:
    return AnalysisCriteria(
        frozen_at=frozen_at,
        baseline=QA_RUNNERS[0],
        exploration=QA_RUNNERS[1],
        min_reliability=baseline_correct_rate,
        min_accuracy=baseline_correct_rate,
        noninferiority_margin=min_useful_effect,
        min_useful_effect=min_useful_effect,
        alpha=family_alpha / comparisons,
        power=power,
        icc=icc,
        mean_cluster_size=mean_cluster_size,
        baseline_reliability=baseline_correct_rate,
        baseline_accuracy=baseline_correct_rate,
    )


@dataclass(frozen=True)
class TrialCriteria:
    frozen_at: str
    target_shares: dict[str, float]
    max_share_drift: float
    control: str = "claude"
    treatments: tuple[str, ...] = ("cursor", "gemini")
    family_alpha: float = 0.05
    power: float = 0.8
    min_useful_effect: float = 0.1
    baseline_correct_rate: float = 0.8
    icc: float = 0.0
    mean_cluster_size: float = 1.0
    primary_outcome: str = "verified_correct"
    secondary_outcomes: tuple[str, ...] = SECONDARY_OUTCOMES
    ticket_budget_per_arm: int | None = None

    def __post_init__(self) -> None:
        frozen = parse_utc(_nonempty_str(self.frozen_at, "frozen_at"))
        frozen_text = frozen.isoformat().replace("+00:00", "Z")
        object.__setattr__(self, "frozen_at", frozen_text)
        if not isinstance(self.target_shares, dict) or set(self.target_shares) != set(ARMS):
            raise ValueError("target_shares must name every arm")
        shares = {arm: _fraction(self.target_shares[arm], f"target_shares.{arm}") for arm in ARMS}
        if not all(shares.values()) or not math.isclose(math.fsum(shares.values()), 1):
            raise ValueError("target_shares must be positive and sum to one")
        object.__setattr__(self, "target_shares", shares)
        object.__setattr__(self, "max_share_drift", _fraction(self.max_share_drift, "max_share_drift"))

        control = _arm(self.control, "control")
        object.__setattr__(self, "control", control)
        if isinstance(self.treatments, (str, bytes)) or not isinstance(self.treatments, Sequence):
            raise ValueError("treatments must be a sequence of two distinct non-control arms")
        treatments = tuple(sorted(_arm(arm, "treatments") for arm in self.treatments))
        if len(treatments) != 2 or len(set(treatments)) != 2 or set(treatments) != set(ARMS) - {control}:
            raise ValueError("treatments must name both non-control arms without duplicates")
        object.__setattr__(self, "treatments", treatments)

        family_alpha = _open_fraction(self.family_alpha, "family_alpha")
        power = _open_fraction(self.power, "power")
        baseline = _open_fraction(self.baseline_correct_rate, "baseline_correct_rate")
        effect = _open_fraction(self.min_useful_effect, "min_useful_effect")
        if effect > max(baseline, 1 - baseline):
            raise ValueError("min_useful_effect is unreachable from baseline_correct_rate")
        icc = _fraction(self.icc, "icc")
        if type(self.mean_cluster_size) not in (int, float) or not 1 <= self.mean_cluster_size < math.inf:
            raise ValueError("mean_cluster_size must be a finite number >= 1")
        cluster_size = float(self.mean_cluster_size)
        object.__setattr__(self, "family_alpha", family_alpha)
        object.__setattr__(self, "power", power)
        object.__setattr__(self, "baseline_correct_rate", baseline)
        object.__setattr__(self, "min_useful_effect", effect)
        object.__setattr__(self, "icc", icc)
        object.__setattr__(self, "mean_cluster_size", cluster_size)

        if self.primary_outcome not in PRIMARY_OUTCOMES:
            raise ValueError(f"primary_outcome must be one of {', '.join(PRIMARY_OUTCOMES)}")
        if isinstance(self.secondary_outcomes, (str, bytes)) or not isinstance(self.secondary_outcomes, Sequence):
            raise ValueError("secondary_outcomes must be a sequence of supported outcomes")
        secondary = tuple(sorted(dict.fromkeys(self.secondary_outcomes)))
        if len(secondary) != len(self.secondary_outcomes) or any(o not in SECONDARY_OUTCOMES for o in secondary):
            raise ValueError("secondary_outcomes must contain unique supported outcomes")
        object.__setattr__(self, "secondary_outcomes", secondary)

        planned = prospective_sample_budget(_budget_carrier(
            frozen_text, family_alpha, len(treatments), power, effect, baseline, icc, cluster_size,
        ))
        if self.ticket_budget_per_arm is not None:
            if type(self.ticket_budget_per_arm) is not int or self.ticket_budget_per_arm < 1:
                raise ValueError("ticket_budget_per_arm must be a positive integer or null")
            if self.ticket_budget_per_arm < planned.prs_per_arm:
                raise ValueError("ticket_budget_per_arm is below the prospective sample budget")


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

    def __post_init__(self) -> None:
        previous_start = previous_event = None
        for attempt in self.attempts:
            if attempt.created_at is not None:
                if attempt.created_at == previous_start:
                    raise ValueError("ambiguous attempt order: identical start times")
                previous_start = attempt.created_at
            for event in (attempt.created_at, attempt.returned_at):
                if event is None:
                    continue
                if previous_event is not None and event < previous_event:
                    raise ValueError("attempt order contradicts timestamps")
                previous_event = event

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
        if not (self.grade and self.grade.blinded):
            return None
        grader = _provider_identity(self.grade.graded_by)
        if all(a.served is None or grader != _provider_identity(a.served) for a in self.attempts):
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


def criteria_from_mapping(raw: object) -> TrialCriteria:
    return TrialCriteria(**_record(raw, TrialCriteria, optional=("ticket_budget_per_arm",)))


def load_criteria(path: Path) -> TrialCriteria:
    return criteria_from_mapping(_load_json(path))


def criteria_digest(criteria: TrialCriteria) -> str:
    return _canonical_digest(asdict(criteria))


def cohort_from_mapping(raw: object) -> Cohort:
    row = _record(raw, Cohort)
    criteria = criteria_from_mapping(row["criteria"])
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
        "control": "claude",
        "treatments": ["cursor", "gemini"],
        "target_shares": {"cursor": 0.4, "claude": 0.3, "gemini": 0.3},
        "max_share_drift": 0.05,
        "family_alpha": 0.05,
        "power": 0.8,
        "min_useful_effect": 0.1,
        "baseline_correct_rate": 0.8,
        "icc": 0.0,
        "mean_cluster_size": 1.0,
        "primary_outcome": "verified_correct",
        "secondary_outcomes": list(SECONDARY_OUTCOMES),
        "ticket_budget_per_arm": 356,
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
        served_intended = first is not None and first.served == ticket.assigned
        raw_grade = ticket.independent_grade if result else None
        valid = False
        if first:
            audited = raw_grade.evidence_ok if raw_grade else first.evidence_ok is True
            valid = result is not None and audited and first.evidence_ok is not False
            evidence.append((cluster, valid))
        if result:
            passes.append((cluster, result == "PASS"))
        grade = raw_grade if served_intended else None
        consistent = ticket.defect_present is None or ticket.defect_present == (result == "FAIL")
        supported = served_intended and valid and consistent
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


@dataclass(frozen=True)
class TrialBudget:
    criteria_digest: str
    alpha_per_comparison: float
    design_effect: float
    assignments_per_arm: int
    planned_tickets_per_arm: int
    tickets_per_arm: int
    limiting_arm_share: float
    limiting_arms: tuple[str, ...]
    total_tickets: int


@dataclass(frozen=True)
class Exposure:
    assigned: int
    intended_service: int
    usable_evidence: int
    unknown_evidence: int
    invalid_evidence: int


@dataclass(frozen=True)
class ComparisonResult:
    treatment: str
    control: str
    outcome: str
    alpha: float
    verdict: str
    favors: str | None
    reasons: tuple[str, ...]
    confirmed_effect: Effect | None
    possible_effect: Effect | None
    exposure: dict[str, Exposure]


@dataclass(frozen=True)
class Conclusion:
    status: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Report:
    criteria: TrialCriteria
    criteria_digest: str
    budget: TrialBudget
    live: StreamReconciliation
    control: StreamReconciliation
    comparisons: dict[str, ComparisonResult]
    conclusion: Conclusion


def reconcile(cohort: Cohort) -> Reconciliation:
    criteria = cohort.criteria
    streams = {
        stream: [ticket for ticket in cohort.tickets if ticket.stream == stream] for stream in STREAMS
    }
    return Reconciliation(
        criteria_digest(criteria),
        live=_reconcile_stream(streams["live"], criteria.target_shares, criteria.max_share_drift),
        control=_reconcile_stream(streams["control"], None, criteria.max_share_drift),
    )


def sample_budget(criteria: TrialCriteria) -> TrialBudget:
    alpha = criteria.family_alpha / len(criteria.treatments)
    carrier = _budget_carrier(
        criteria.frozen_at, criteria.family_alpha, len(criteria.treatments), criteria.power,
        criteria.min_useful_effect, criteria.baseline_correct_rate, criteria.icc, criteria.mean_cluster_size,
    )
    pair = prospective_sample_budget(carrier)
    per_arm = max(pair.prs_per_arm, criteria.ticket_budget_per_arm or 0)
    limiting_share = min(criteria.target_shares.values())
    limiting_arms = tuple(arm for arm in ARMS if math.isclose(criteria.target_shares[arm], limiting_share))
    return TrialBudget(
        criteria_digest=criteria_digest(criteria),
        alpha_per_comparison=alpha,
        design_effect=pair.design_effect,
        assignments_per_arm=pair.assignments_per_arm,
        planned_tickets_per_arm=pair.prs_per_arm,
        tickets_per_arm=per_arm,
        limiting_arm_share=limiting_share,
        limiting_arms=limiting_arms,
        total_tickets=math.ceil(per_arm / limiting_share),
    )


@dataclass(frozen=True)
class AssignmentCoverage:
    target_shares: dict[str, float]
    tickets_per_arm: int
    nominal_total_tickets: int
    nominal_joint_coverage: float | None
    coverage_target: float | None
    total_tickets_for_coverage_target: int | None
    unavailable: str | None
    estimate: str = "conditional-forecast"
    method: str = "exact-multinomial"
    assumptions: tuple[str, ...] = COVERAGE_ASSUMPTIONS
    distinct_from: tuple[str, ...] = COVERAGE_DISTINCT_FROM


@dataclass(frozen=True)
class BudgetPlan(TrialBudget):
    assignment_coverage: AssignmentCoverage


def _binomial_pmf(n: int, x: int, p: float) -> float:
    log_ways = math.lgamma(n + 1) - math.lgamma(x + 1) - math.lgamma(n - x + 1)
    return math.exp(log_ways + x * math.log(p) + (n - x) * math.log1p(-p))


def joint_assignment_coverage(total: int, per_arm: int, shares: Sequence[float]) -> float | None:
    """P(every arm gets >= per_arm of `total` independent draws at `shares`, normalized); None beyond the enumeration limit."""
    if total > MAX_ENUMERATED_TICKETS:
        return None
    if total < 3 * per_arm:
        return 0.0
    largest, second, third = sorted(shares, reverse=True)
    largest /= math.fsum(shares)
    q = second / (second + third)
    both_reach_by_draws = [0.0] * (2 * per_arm)
    for draws in range(2 * per_arm - 1, total - per_arm):
        both_reach_by_draws.append(
            both_reach_by_draws[-1]
            + q * _binomial_pmf(draws, per_arm - 1, q)
            + (1 - q) * _binomial_pmf(draws, draws + 1 - per_arm, q)
        )
    coverage = math.fsum(
        _binomial_pmf(total, first, largest) * both_reach_by_draws[total - first]
        for first in range(per_arm, total - 2 * per_arm + 1)
    )
    return min(1.0, coverage)


def exact_joint_assignment_coverage(total: int, per_arm: int, shares: Sequence[float]) -> Fraction:
    """The same probability in rational arithmetic, reading each share as its decimal value, normalized."""
    if total < 3 * per_arm:
        return Fraction(0)
    decimals = [Fraction(repr(share)) for share in shares]
    scale = math.lcm(*(share.denominator for share in decimals))
    largest, second, third = sorted(int(share * scale) for share in decimals)[::-1]
    pair = second + third
    both_reach = [0] * (2 * per_arm) + [math.comb(2 * per_arm, per_arm) * (second * third) ** per_arm]
    for draws in range(2 * per_arm, total - per_arm):
        entering = math.comb(draws, per_arm - 1) * (second * third) ** per_arm
        both_reach.append(
            pair * both_reach[-1] + entering * (third ** (draws - 2 * per_arm + 1) + second ** (draws - 2 * per_arm + 1))
        )
    ways = sum(
        math.comb(total, first) * largest**first * both_reach[total - first]
        for first in range(per_arm, total - 2 * per_arm + 1)
    )
    return Fraction(ways, (largest + pair) ** total)


def _reaches(total: int, per_arm: int, shares: Sequence[float], target: float) -> bool | None:
    """Whether coverage at `total` reaches `target`; close calls are settled exactly, or None when too large to."""
    coverage = joint_assignment_coverage(total, per_arm, shares)
    if coverage is None:
        return None
    if abs(coverage - target) > CLOSE_CALL_MARGIN:
        return coverage > target
    if total > MAX_EXACT_VERIFIED_TICKETS:
        return None
    return exact_joint_assignment_coverage(total, per_arm, shares) >= Fraction(repr(target))


def _tickets_for_coverage(per_arm: int, shares: Sequence[float], target: float, start: int) -> int | str:
    """The smallest volume reaching `target`, or the reason it is withheld."""
    low, high = 3 * per_arm - 1, max(start, 3 * per_arm)
    while not (reached := _reaches(high, per_arm, shares, target)):
        if reached is None:
            return "close-call-beyond-exact-verification-limit"
        if high >= MAX_ENUMERATED_TICKETS:
            return "beyond-exact-enumeration-limit"
        low, high = high, min(2 * high, MAX_ENUMERATED_TICKETS)
    while high - low > 1:
        middle = (low + high) // 2
        reached = _reaches(middle, per_arm, shares, target)
        if reached is None:
            return "close-call-beyond-exact-verification-limit"
        low, high = (low, middle) if reached else (middle, high)
    return high


def plan_budget(criteria: TrialCriteria, coverage_target: float | None = None) -> BudgetPlan:
    budget = sample_budget(criteria)
    if coverage_target is not None:
        coverage_target = _open_fraction(coverage_target, "coverage_target")
    shares = tuple(criteria.target_shares[arm] for arm in ARMS)
    nominal = joint_assignment_coverage(budget.total_tickets, budget.tickets_per_arm, shares)
    planned = None if coverage_target is None else _tickets_for_coverage(
        budget.tickets_per_arm, shares, coverage_target, budget.total_tickets,
    )
    unavailable = "beyond-exact-enumeration-limit" if nominal is None else None
    if isinstance(planned, str):
        unavailable, planned = unavailable or planned, None
    return BudgetPlan(
        **{field.name: getattr(budget, field.name) for field in fields(TrialBudget)},
        assignment_coverage=AssignmentCoverage(
            target_shares=dict(criteria.target_shares),
            tickets_per_arm=budget.tickets_per_arm,
            nominal_total_tickets=budget.total_tickets,
            nominal_joint_coverage=nominal,
            coverage_target=coverage_target,
            total_tickets_for_coverage_target=planned,
            unavailable=unavailable,
        ),
    )


def _adjusted_interval(ci: ClusterInterval, alpha: float) -> ClusterInterval:
    if ci.rate is None:
        return ci
    z = -NormalDist().inv_cdf(alpha / 2)
    effective, rate = ci.effective_clusters, ci.rate
    center = (effective * rate + z**2 / 2) / (effective + z**2)
    radius = z * math.sqrt(effective * rate * (1 - rate) + z**2 / 4) / (effective + z**2)
    low, high = center - radius, center + radius
    if ci.standard_error is not None:
        low, high = min(low, rate - z * ci.standard_error), max(high, rate + z * ci.standard_error)
    return ClusterInterval(
        ci.successes, ci.total, rate, ci.n_clusters, effective, ci.standard_error,
        max(0.0, low), min(1.0, high),
    )


def _exposure(tickets: Sequence[Ticket]) -> Exposure:
    served = usable = unknown = invalid = 0
    for ticket in tickets:
        first = ticket.attempts[0] if ticket.attempts else None
        if first is None or first.served != ticket.assigned or first.disposition not in SERVICE_DISPOSITIONS:
            continue
        served += 1
        if first.disposition != "returned":
            continue
        grade = ticket.independent_grade
        if first.evidence_ok is False or (grade is not None and not grade.evidence_ok):
            invalid += 1
        elif first.result is not None and (first.evidence_ok or grade is not None):
            usable += 1
        else:
            unknown += 1
    return Exposure(len(tickets), served, usable, unknown, invalid)


def _upper_interval(base: ClusterInterval, extra_wins: int, alpha: float) -> ClusterInterval:
    if not extra_wins or base.total == 0:
        return _adjusted_interval(base, alpha)
    wins = min(base.total, base.successes + extra_wins)
    observations = [((0, index), index < wins) for index in range(base.total)]
    return _adjusted_interval(_interval(observations), alpha)


def _classify_pair(
    treatment_ci: ClusterInterval, control_ci: ClusterInterval,
    treatment: str, control: str, minimum: float,
) -> tuple[str, str | None]:
    if treatment_ci.rate is None or control_ci.rate is None:
        return "inconclusive", None
    eff = _effect("verified_correct", treatment, control, treatment_ci, control_ci, minimum)
    if eff.low >= minimum:
        return "difference", treatment
    if eff.high <= -minimum:
        return "difference", control
    if -minimum < eff.low and eff.high < minimum:
        return "no-difference", None
    return "inconclusive", None


def _unaudited_possible(arm: str, tickets: Sequence[Ticket]) -> int:
    count = 0
    for ticket in tickets:
        first = ticket.first_return
        if first is None or first.served != arm or first.evidence_ok is False:
            continue
        grade = ticket.independent_grade
        if grade is not None and not grade.evidence_ok:
            continue
        if first.result is None:
            count += 1
            continue
        if grade is not None or first.evidence_ok is True:
            continue
        if ticket.defect_present is None or ticket.defect_present == (first.result == "FAIL"):
            count += 1
    return count


def decide(cohort: Cohort, *, frozen_digest: str | None = None) -> Report:
    criteria = cohort.criteria
    digest = criteria_digest(criteria)
    budget = sample_budget(criteria)
    reconciled = reconcile(cohort)
    live_tickets = [ticket for ticket in cohort.tickets if ticket.stream == "live"]
    live_by_arm = {arm: [ticket for ticket in live_tickets if ticket.assigned == arm] for arm in ARMS}

    shared_blockers: set[str] = set()
    if frozen_digest is not None and frozen_digest not in (digest, format_criteria_digest(digest)):
        shared_blockers.add("criteria-mismatch")
    frozen_at = parse_utc(criteria.frozen_at)
    live_times = [
        ts
        for ticket in live_tickets
        for ts in (
            *(attempt.created_at for attempt in ticket.attempts),
            *(attempt.returned_at for attempt in ticket.attempts),
            ticket.grade.resolved_at if ticket.grade else None,
        )
        if ts is not None
    ]
    if live_times and min(live_times) <= frozen_at:
        shared_blockers.add("criteria-after-collection")
    if any(not ticket.attempts or any(a.created_at is None for a in ticket.attempts) for ticket in live_tickets):
        shared_blockers.add("incomplete-timing")
    if any(arm.within_drift is not True for arm in reconciled.live.arms.values()):
        shared_blockers.add("drifted")

    unaudited_by_arm = {arm: _unaudited_possible(arm, live_by_arm[arm]) for arm in ARMS}
    exposure_by_arm = {arm: _exposure(live_by_arm[arm]) for arm in ARMS}
    unserved_by_arm = {arm: exp.assigned - exp.intended_service for arm, exp in exposure_by_arm.items()}
    alpha = budget.alpha_per_comparison
    control_arm = reconciled.live.arms[criteria.control]
    control_confirmed = _adjusted_interval(control_arm.score.verified_yield.confirmed, alpha)
    control_possible = _upper_interval(
        control_arm.score.verified_yield.possible, unaudited_by_arm[criteria.control], alpha,
    )
    control_exposed_upper = _upper_interval(
        control_arm.score.verified_yield.possible,
        unaudited_by_arm[criteria.control] + unserved_by_arm[criteria.control], alpha,
    )

    comparisons: dict[str, ComparisonResult] = {}
    for treatment in criteria.treatments:
        treatment_arm = reconciled.live.arms[treatment]
        treatment_confirmed = _adjusted_interval(treatment_arm.score.verified_yield.confirmed, alpha)
        treatment_possible = _upper_interval(
            treatment_arm.score.verified_yield.possible, unaudited_by_arm[treatment], alpha,
        )
        treatment_exposed_upper = _upper_interval(
            treatment_arm.score.verified_yield.possible,
            unaudited_by_arm[treatment] + unserved_by_arm[treatment], alpha,
        )

        confirmed_effect = (
            _effect(criteria.primary_outcome, treatment, criteria.control,
                    treatment_confirmed, control_confirmed, criteria.min_useful_effect)
            if treatment_confirmed.rate is not None and control_confirmed.rate is not None else None
        )
        possible_effect = (
            _effect(criteria.primary_outcome, treatment, criteria.control,
                    treatment_possible, control_possible, criteria.min_useful_effect)
            if treatment_possible.rate is not None and control_possible.rate is not None else None
        )

        blockers = set(shared_blockers)
        for arm_name, arm_rec in ((treatment, treatment_arm), (criteria.control, control_arm)):
            if exposure_by_arm[arm_name].intended_service < budget.tickets_per_arm:
                blockers.add("under-budget")
                if arm_rec.fallbacks > 0:
                    blockers.add("provider-swap")
            if any(arm_rec.outcomes[bucket] > 0 for bucket in INCOMPLETE_OUTCOMES):
                blockers.add("incomplete")
            if (arm_rec.score.first_return.successes > 0
                    and arm_rec.score.verified_yield.independently_graded == 0
                    and (arm_rec.score.verified_yield.ungraded_possible > 0 or unaudited_by_arm[arm_name] > 0)):
                blockers.add("unverified")

        base_verdict = _classify_pair(
            treatment_confirmed, control_confirmed, treatment, criteria.control, criteria.min_useful_effect,
        )
        grade_completions = {
            base_verdict,
            _classify_pair(treatment_possible, control_possible, treatment, criteria.control, criteria.min_useful_effect),
            _classify_pair(treatment_confirmed, control_possible, treatment, criteria.control, criteria.min_useful_effect),
            _classify_pair(treatment_possible, control_confirmed, treatment, criteria.control, criteria.min_useful_effect),
        }
        if len(grade_completions) > 1:
            blockers.add("unverified")
        if unserved_by_arm[treatment] or unserved_by_arm[criteria.control]:
            exposure_completions = {
                base_verdict,
                _classify_pair(treatment_exposed_upper, control_exposed_upper, treatment, criteria.control,
                               criteria.min_useful_effect),
                _classify_pair(treatment_confirmed, control_exposed_upper, treatment, criteria.control,
                               criteria.min_useful_effect),
                _classify_pair(treatment_exposed_upper, control_confirmed, treatment, criteria.control,
                               criteria.min_useful_effect),
            }
            if len(exposure_completions) > 1:
                blockers.add("unexposed")
                if treatment_arm.fallbacks or control_arm.fallbacks:
                    blockers.add("provider-swap")

        if blockers:
            verdict, favors, reasons = "inconclusive", None, tuple(sorted(blockers))
        else:
            verdict, favors = base_verdict
            reasons = ("imprecise",) if verdict == "inconclusive" else ()

        comparisons[treatment] = ComparisonResult(
            treatment=treatment,
            control=criteria.control,
            outcome=criteria.primary_outcome,
            alpha=alpha,
            verdict=verdict,
            favors=favors,
            reasons=reasons,
            confirmed_effect=confirmed_effect,
            possible_effect=possible_effect,
            exposure={arm: exposure_by_arm[arm] for arm in sorted((treatment, criteria.control))},
        )

    if any(comp.verdict == "inconclusive" for comp in comparisons.values()):
        conclusion = Conclusion(
            status="insufficient-evidence",
            reasons=tuple(sorted({reason for comp in comparisons.values() for reason in comp.reasons})),
        )
    elif any(comp.verdict == "difference" for comp in comparisons.values()):
        conclusion = Conclusion(status="difference", reasons=())
    else:
        conclusion = Conclusion(status="no-difference", reasons=())

    return Report(
        criteria=criteria,
        criteria_digest=digest,
        budget=budget,
        live=reconciled.live,
        control=reconciled.control,
        comparisons=comparisons,
        conclusion=conclusion,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan, reconcile and score a frozen three-arm QA cohort offline as JSON.")
    modes = parser.add_subparsers(dest="mode", required=True)

    budget_cmd = modes.add_parser("budget", help="Plan independent ticket budgets and criteria digest before collection")
    budget_src = budget_cmd.add_mutually_exclusive_group(required=True)
    budget_src.add_argument("--criteria", type=Path, help="Frozen trial criteria JSON")
    budget_src.add_argument("--cohort", type=Path, help="Frozen cohort JSON with criteria and tickets")
    budget_src.add_argument("--synthetic", action="store_true", help="Use the built-in synthetic 40/30/30 criteria")
    budget_cmd.add_argument(
        "--coverage-target", type=float,
        help="Forecast the live volume at which every arm reaches its minimum with this probability, in (0, 1)",
    )
    budget_cmd.add_argument("--format", choices=("json",), default="json")

    report = modes.add_parser("report", help="Reconcile attempts, score assigned arms and evaluate comparisons")
    source = report.add_mutually_exclusive_group(required=True)
    source.add_argument("--cohort", type=Path, help="Frozen cohort JSON with criteria and tickets")
    source.add_argument("--synthetic", action="store_true", help="Use the built-in synthetic 40/30/30 cohort")
    report.add_argument("--frozen-digest", help="Criteria SHA-256 from the pre-collection budget")
    report.add_argument("--format", choices=("json",), default="json")

    args = parser.parse_args(argv)
    try:
        if args.mode == "budget":
            if args.synthetic:
                criteria = criteria_from_mapping(synthetic_cohort()["criteria"])
            elif args.criteria:
                criteria = load_criteria(args.criteria)
            else:
                criteria = load_cohort(args.cohort).criteria
            print(render(plan_budget(criteria, args.coverage_target)))
        else:
            cohort = cohort_from_mapping(synthetic_cohort()) if args.synthetic else load_cohort(args.cohort)
            print(render(decide(cohort, frozen_digest=args.frozen_digest)))
    except OSError:
        parser.error("cannot read the cohort or criteria")
    except (ValueError, TypeError, KeyError, OverflowError):
        parser.error("invalid cohort or criteria")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
