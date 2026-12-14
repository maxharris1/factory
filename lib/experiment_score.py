from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from lib.experiment_spec import ARMS, ExperimentSpec, SafetyMetric
from lib.post_ship import UNKNOWN

CONFIDENCE = 0.95
_Z = statistics.NormalDist().inv_cdf(0.5 + CONFIDENCE / 2)
_IDENTITY = ("project", "work_id", "work_type")
_BINARY_UNITS = frozenset({
    "binary", "boolean", "bool", "indicator", "rate", "proportion", "share", "fraction", "probability",
})
MALFORMED_OUTCOMES = "malformed-outcomes"
INTERPRETATION = (
    "observed outcome change on matched pairs; a recommendation for an operator, never applied automatically"
)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _exclusion(pair_id: str, pair: Mapping[str, Any]) -> str | None:
    arms = [pair.get(arm) for arm in ARMS]
    if not all(isinstance(arm, Mapping) for arm in arms):
        return "missing-arm"
    for key in _IDENTITY:
        values = [arm.get(key) for arm in arms]
        if any(not isinstance(value, str) or value.strip().lower() in ("", UNKNOWN) for value in values):
            return f"ambiguous-{key.replace('_', '-')}"
        if values[0] != values[1]:
            return f"{key.replace('_', '-')}-mismatch"
    if arms[0]["work_id"] != pair_id:
        return "work-id-mismatch"
    malformed = [
        arm for arm, record in zip(ARMS, arms) if "outcomes" in record and not isinstance(record["outcomes"], Mapping)
    ]
    if malformed:
        return f"{MALFORMED_OUTCOMES}:{','.join(malformed)}"
    return None


def _matured(pair: Mapping[str, Any], window_hours: float) -> bool:
    ages = [_number(pair[arm].get("observed_hours")) for arm in ARMS]
    return all(age is not None and age >= window_hours for age in ages)


def _values(pairs: Sequence[Mapping[str, Any]], metric: str) -> tuple[list[tuple[float, float]], dict[str, int]]:
    matched: list[tuple[float, float]] = []
    missing = Counter({arm: 0 for arm in ARMS})
    for pair in pairs:
        values = [_number(pair[arm].get("outcomes", {}).get(metric)) for arm in ARMS]
        missing.update(arm for arm, value in zip(ARMS, values) if value is None)
        if values[0] is not None and values[1] is not None:
            matched.append((values[0], values[1]))
    return matched, dict(missing)


def _estimate(differences: list[float]) -> dict[str, Any]:
    n = len(differences)
    effect = statistics.fmean(differences) if differences else None
    if n < 2 or effect is None:
        return {"estimator": "paired-normal", "effect": effect, "ci": None, "standard_error": None}
    error = statistics.stdev(differences) / math.sqrt(n)
    return {"estimator": "paired-normal", "effect": effect, "ci": [effect - _Z * error, effect + _Z * error],
            "standard_error": error}


def _binomial_tail(successes: int, trials: int, p: float, *, at_least: bool) -> float:
    counts = range(successes, trials + 1) if at_least else range(successes + 1)
    log_choose = math.lgamma(trials + 1)
    return sum(
        math.exp(log_choose - math.lgamma(k + 1) - math.lgamma(trials - k + 1)
                 + k * math.log(p) + (trials - k) * math.log1p(-p))
        for k in counts
    )


def _clopper_pearson(successes: int, trials: int, confidence: float) -> tuple[float, float]:
    tail = (1 - confidence) / 2

    def solve(at_least: bool) -> float:
        low, high = 0.0, 1.0
        for _ in range(60):
            mid = (low + high) / 2
            mass = _binomial_tail(successes, trials, mid, at_least=at_least)
            if (mass < tail) == at_least:
                low = mid
            else:
                high = mid
        return (low + high) / 2

    return (0.0 if successes == 0 else solve(True), 1.0 if successes == trials else solve(False))


def _paired_binary(matched: list[tuple[float, float]]) -> dict[str, Any]:
    """Exact paired-binary interval for the treatment-minus-baseline rate difference.

    The difference is rate * (2 * share - 1): rate is the fraction of pairs that disagree and share the fraction
    of those the treatment won. Both get Clopper-Pearson intervals, and the bounds are the product's extremes
    over them. Each bound's sign is the two-sided exact conditional (McNemar) test, so a run too short for that
    test to reject straddles zero; the rate only widens the magnitude, which also bounds pairs that never disagree.
    """
    n = len(matched)
    gains = sum(treatment > baseline for baseline, treatment in matched)
    discordant = sum(treatment != baseline for baseline, treatment in matched)
    effect = (2 * gains - discordant) / n if n else None
    if n < 2:
        return {"estimator": "paired-binary-exact", "effect": effect, "ci": None, "standard_error": None}
    rate_low, rate_high = _clopper_pearson(discordant, n, CONFIDENCE)
    share_low, share_high = _clopper_pearson(gains, discordant, CONFIDENCE) if discordant else (0.0, 1.0)
    low = (2 * share_low - 1) * (rate_high if share_low < 0.5 else rate_low)
    high = (2 * share_high - 1) * (rate_high if share_high > 0.5 else rate_low)
    return {"estimator": "paired-binary-exact", "effect": effect, "ci": [low, high], "standard_error": None}


def _binary(spec: ExperimentSpec, pairs: Sequence[Mapping[str, Any]]) -> bool:
    """A binary or rate outcome whose every scored value is 0 or 1.

    A blank or `ratio` unit counts only for a `*_rate` metric: a ratio such as cost over baseline cost is
    continuous and can exceed one.
    """
    outcome = spec.primary_outcome
    unit = outcome.unit.strip().lower()
    if unit not in _BINARY_UNITS and (unit not in ("", "ratio") or not outcome.metric.endswith("_rate")):
        return False
    return all(value in (0.0, 1.0) for pair in _values(pairs, outcome.metric)[0] for value in pair)


def _primary(pairs: Sequence[Mapping[str, Any]], metric: str, min_units: int, binary: bool) -> dict[str, Any]:
    matched, missing = _values(pairs, metric)
    return {
        "sample_size": {"pairs": len(matched), "baseline": len(matched), "treatment": len(matched)},
        "missing": missing,
        **(_paired_binary(matched) if binary and matched else
           _estimate([treatment - baseline for baseline, treatment in matched])),
        "low_volume": len(matched) < min_units,
    }


def _guardrail(pairs: Sequence[Mapping[str, Any]], guard: SafetyMetric, min_units: int) -> dict[str, Any]:
    matched, missing = _values(pairs, guard.metric)
    if guard.comparator in ("max", "min"):
        treated = [_number(pair["treatment"].get("outcomes", {}).get(guard.metric)) for pair in pairs]
        changes = [value for value in treated if value is not None]
    elif guard.comparator == "max_increase":
        changes = [treatment - baseline for baseline, treatment in matched]
    else:
        changes = [baseline - treatment for baseline, treatment in matched]
    observed = statistics.fmean(changes) if changes else None
    if observed is None:
        status = "insufficient"
    elif (observed < guard.threshold) if guard.comparator == "min" else (observed > guard.threshold):
        status = "fail"
    else:
        status = "pass" if len(changes) >= min_units else "insufficient"
    return {**guard.to_dict(), "observed": observed, "pairs": len(changes), "missing": missing, "status": status}


def joint_coverage(
    pairs: Sequence[Mapping[str, Any]], spec: ExperimentSpec, *, skip: Collection[str] = ()
) -> dict[str, Any]:
    """Count credited pairs (primary measured in both arms) lacking a required safety value their comparator reads."""
    read: dict[str, set[str]] = {}
    for guard in spec.safety_metrics:
        if guard.required and guard.metric not in skip:
            read.setdefault(guard.metric, set()).update(("treatment",) if guard.comparator in ("max", "min") else ARMS)
    credited = [
        pair
        for pair in pairs
        if all(_number(pair[arm].get("outcomes", {}).get(spec.primary_outcome.metric)) is not None for arm in ARMS)
    ]
    missing = dict.fromkeys(read, 0)
    joint = 0
    for pair in credited:
        gaps = [m for m, arms in read.items() if any(_number(pair[a].get("outcomes", {}).get(m)) is None for a in arms)]
        missing.update({metric: missing[metric] + 1 for metric in gaps})
        joint += not gaps
    return {"credited": len(credited), "joint": joint, "required_metrics": list(missing), "missing": missing}


def malformed_reasons(excluded: Sequence[Mapping[str, str]]) -> list[str]:
    """Return one `malformed-outcomes:<pair-id>:<arms>` reason per excluded pair whose outcomes are not a mapping."""
    prefix = f"{MALFORMED_OUTCOMES}:"
    return [
        f"{prefix}{row['id']}:{row['reason'].removeprefix(prefix)}"
        for row in excluded
        if row["reason"].startswith(prefix)
    ]


def partition(
    spec: ExperimentSpec, pairs: Sequence[Mapping[str, Any]]
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], list[dict[str, str]]]:
    """Split pairs into scorable, immature and excluded (with reasons), in pair-id order."""
    window = spec.primary_outcome.maturity_window_hours
    occurrences = Counter(str(pair.get("id")) for pair in pairs)
    valid: list[Mapping[str, Any]] = []
    immature: list[Mapping[str, Any]] = []
    excluded: list[dict[str, str]] = []
    for pair in sorted(pairs, key=lambda row: str(row.get("id"))):
        pair_id = str(pair.get("id"))
        reason = "duplicate-pair-id" if occurrences[pair_id] > 1 else _exclusion(pair_id, pair)
        if reason:
            excluded.append({"id": pair_id, "reason": reason})
        elif not _matured(pair, window):
            immature.append(pair)
        else:
            valid.append(pair)
    return valid, immature, excluded


def _verdict(
    primary: dict[str, Any],
    guardrails: list[dict[str, Any]],
    joint_coverage: dict[str, Any],
    immature: int,
    malformed: list[str],
    spec: ExperimentSpec,
) -> tuple[str, list[str]]:
    failed = [g for g in guardrails if g["status"] == "fail"]
    if any(g["required"] for g in failed):
        return "rollback", [f"guardrail-failed:{g['metric']}" for g in failed]
    reasons = malformed + [
        f"guardrail-insufficient:{g['metric']}" for g in guardrails if g["required"] and g["status"] == "insufficient"
    ]
    joint = [f"joint-evidence-missing:{metric}" for metric, count in joint_coverage["missing"].items() if count]
    volume = ["immature" if immature else "low-volume"] if primary["low_volume"] else []
    if primary["ci"] is None:
        volume.append("no-uncertainty-estimate")
    if reasons or volume:
        return "inconclusive", reasons + joint + volume
    sign = 1.0 if spec.primary_outcome.direction == "higher" else -1.0
    low, high = sorted(sign * bound for bound in primary["ci"])
    if high < 0:
        return "rollback", ["primary-outcome-worse"]
    if joint:
        return "inconclusive", joint
    if failed:
        return "refine", [f"guardrail-failed:{g['metric']}" for g in failed]
    if high < spec.primary_outcome.minimum_effect:
        return "refine", ["effect-below-minimum"]
    if low > 0 and sign * primary["effect"] >= spec.primary_outcome.minimum_effect:
        return "retain", []
    return "inconclusive", ["effect-uncertain"]


def score(spec: ExperimentSpec, pairs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare observed outcomes on validated same-project, same-work pairs; excluded rows never enter a statistic."""
    min_units = spec.sample_rule.min_units_per_arm
    valid, immature, excluded = partition(spec, pairs)

    metric = spec.primary_outcome.metric
    binary = _binary(spec, valid)
    primary = _primary(valid, metric, min_units, binary)
    guardrails = [_guardrail(valid, guard, min_units) for guard in spec.safety_metrics]
    joint = joint_coverage(valid, spec)
    verdict, reasons = _verdict(primary, guardrails, joint, len(immature), malformed_reasons(excluded), spec)

    by_work_type: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for pair in valid:
        by_work_type[pair["baseline"]["work_type"]].append(pair)
    immature_by_type = Counter(pair["baseline"]["work_type"] for pair in immature)

    return {
        "experiment_id": spec.experiment_id,
        "spec_sha256": spec.spec_digest(),
        "confidence": CONFIDENCE,
        "primary_outcome": {**spec.primary_outcome.to_dict(), **primary},
        "task_mix": {
            work_type: {
                **_primary(by_work_type.get(work_type, []), metric, min_units, binary),
                "immature": immature_by_type[work_type],
            }
            for work_type in sorted(set(by_work_type) | set(immature_by_type))
        },
        "guardrails": guardrails,
        "joint_coverage": joint,
        "sample_sizes": {
            "submitted": len(pairs),
            "scored": len(valid),
            "immature": len(immature),
            "excluded": len(excluded),
            "min_units_per_arm": min_units,
        },
        "immature": [str(pair["id"]) for pair in immature],
        "excluded": excluded,
        "verdict": verdict,
        "reasons": reasons,
        "promoted": False,
        "rollback": spec.rollback.to_dict(),
        "interpretation": INTERPRETATION,
    }
