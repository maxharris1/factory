from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from lib.experiment_score import CONFIDENCE, _estimate, _paired_binary
from lib.review_calibration import APPROVE, BLOCK
from lib.review_disposition import MAY_DEFER, MUST_BLOCK

NOT_A_DEFECT = "not-a-defect"
JUDGMENT_RULES = frozenset({MUST_BLOCK, MAY_DEFER, NOT_A_DEFECT})
PACKET_KEYS = frozenset({"packet_id", "project", "intent", "base", "head", "evidence", "findings"})
_JUDGMENT_KEYS = frozenset({"packet_id", "packet_digest", "judge", "findings"})
_RULING_KEYS = frozenset({"rule", "reproduction", "duplicate_of"})
_JUDGE = re.compile(r"[a-zA-Z0-9._-]+")
_HISTORY = re.compile(
    r"(?<![a-z0-9])(?:approv(?:e|ed|es|al)|revise[ds]?|blocked|rejected|verdicts?|request[ _-]?changes"
    r"|changes[ _-]?requested|re[\s_-]?review(?:ed|s|ing)?|(?:un)?merged|merge[ _-]?(?:state|status))(?![a-z0-9])"
    r"|(?<![a-z0-9])rounds?[\"']?\s*(?:[=:#]|\d)"
    r"|(?<![a-z0-9])(?:first|second|third|prior|previous|earlier|last|next|final|\d+(?:st|nd|rd|th)?"
    r"|one|two|three|four|five|several|multiple|many)[\s_-]+rounds?(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:review|verdict)[\s_-]*rounds?(?![a-z0-9])"
    r"|(?<![a-z0-9])rounds?[\s_-]*(?:of[\s_-]+review|count|number|history|total)"
)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
QUALITY_MEASURES = (
    "catches",
    "clean_approvals",
    "false_blocks",
    "unnecessary_rounds",
    "material_misses",
    "justified_deferrals",
    "unjudged",
    "parents",
)
_DECISIONS = {"approve": APPROVE, "revise": BLOCK, "request_changes": BLOCK, "block": BLOCK}
PAIRED_MEASURES = ("catches", "material_misses", "false_blocks", "unnecessary_rounds")
_HIGHER_IS_BETTER = {"catches": True, "material_misses": False, "false_blocks": False, "unnecessary_rounds": False}
SPEND_FIELDS = ("queue_seconds", "active_seconds", "cost_usd")


class MatchError(ValueError):
    pass


@dataclass(frozen=True)
class Work:
    project: str
    parent: str
    intent: str
    base: str
    head: str


@dataclass(frozen=True)
class MatchedCase:
    case_id: str
    work: Work
    writer: str
    evidence: str


@dataclass(frozen=True)
class ArmReview:
    case_id: str
    arm: str
    reviewer: str
    work: Work
    verdict: str
    findings: tuple[str, ...]
    rounds: int
    merged: bool | None
    served_model: str | None = None
    queue_seconds: float | None = None
    active_seconds: float | None = None
    cost_usd: float | None = None


@dataclass(frozen=True)
class Manifest:
    payload: bytes
    digest: str


@dataclass(frozen=True)
class Locked:
    payload: bytes
    digest: str


def _identity(name: str) -> str:
    return name.strip().casefold()


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value: object) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def pin(cases: Iterable[MatchedCase], reviews: Iterable[ArmReview], *, calibration_ids: Iterable[str]) -> Manifest:
    """Return a Manifest of cases that each have at least two clean arms on identical work.

    Raises MatchError otherwise. `calibration_ids` may hold case ids or parents.
    """
    calibration = set(calibration_ids)
    by_id: dict[str, MatchedCase] = {}
    for case in cases:
        if case.case_id in by_id:
            raise MatchError(f"{case.case_id}: duplicate case")
        if case.case_id in calibration or case.work.parent in calibration:
            raise MatchError(f"{case.case_id}: reused calibration case or parent")
        by_id[case.case_id] = case

    arms: dict[str, dict[str, ArmReview]] = {case_id: {} for case_id in by_id}
    for review in reviews:
        case = by_id.get(review.case_id)
        if case is None:
            raise MatchError(f"{review.case_id}: unknown case")
        case_arms = arms[case.case_id]
        if review.arm in case_arms:
            raise MatchError(f"{case.case_id}: duplicate arm {review.arm}")
        if review.work != case.work:
            raise MatchError(f"{case.case_id}: changed input in arm {review.arm}")
        if review.verdict.casefold() not in _DECISIONS:
            raise MatchError(f"{case.case_id}: unknown verdict in arm {review.arm}")
        if review.rounds < 1:
            raise MatchError(f"{case.case_id}: invalid rounds in arm {review.arm}")
        for value in (review.queue_seconds, review.active_seconds, review.cost_usd):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
            ):
                raise MatchError(f"{case.case_id}: invalid time or cost in arm {review.arm}")
        reviewer = _identity(review.reviewer)
        if reviewer == _identity(case.writer):
            raise MatchError(f"{case.case_id}: reviewer is the writer in arm {review.arm}")
        if any(_identity(other.reviewer) == reviewer for other in case_arms.values()):
            raise MatchError(f"{case.case_id}: reviewer in two arms")
        case_arms[review.arm] = review

    for case_id, case_arms in arms.items():
        if len(case_arms) < 2:
            raise MatchError(f"{case_id}: fewer than two arms")

    payload = _canonical(
        {
            "cases": [
                {**asdict(by_id[case_id]), "arms": [asdict(arms[case_id][arm]) for arm in sorted(arms[case_id])]}
                for case_id in sorted(by_id)
            ]
        }
    )
    return Manifest(payload=payload, digest=hashlib.sha256(payload).hexdigest())


def _token(salt: str, *parts: str) -> str:
    return hmac.new(salt.encode(), "\x1f".join(parts).encode(), hashlib.sha256).hexdigest()[:24]


def _cases(manifest: Manifest) -> list[dict]:
    if hashlib.sha256(manifest.payload).hexdigest() != manifest.digest:
        raise MatchError("manifest changed")
    return json.loads(manifest.payload)["cases"]


def packets(manifest: Manifest, *, salt: str) -> tuple[dict, list[dict]]:
    """Return (ledger, packets): one blind packet per case pooling every arm's findings.

    Keep the ledger and salt private until `score`; the judge sees only packets.
    """
    if not salt:
        raise MatchError("salt required")
    cases = _cases(manifest)
    identities = sorted(
        {
            _identity(name)
            for case in cases
            for arm in case["arms"]
            for name in (case["writer"], arm["arm"], arm["reviewer"], arm["served_model"] or "", arm["verdict"])
        }
        - {""}
    )
    entries: dict[str, dict] = {}
    sent = []
    for case in cases:
        case_id = case["case_id"]
        refs = {
            _token(salt, "finding", case_id, arm["arm"], str(index)): (arm["arm"], index, text)
            for arm in case["arms"]
            for index, text in enumerate(arm["findings"])
        }
        work = case["work"]
        packet = {
            "packet_id": _token(salt, "packet", case_id),
            "project": work["project"],
            "intent": work["intent"],
            "base": work["base"],
            "head": work["head"],
            "evidence": case["evidence"],
            "findings": [{"finding_id": ref, "text": refs[ref][2]} for ref in sorted(refs)],
        }
        fields = [packet[key] for key in sorted(PACKET_KEYS - {"packet_id", "findings"})]
        fields += [finding["text"] for finding in packet["findings"]]
        if any(identity in field.casefold() for field in fields for identity in identities):
            raise MatchError(f"{case_id}: packet reveals identity")
        if any(_HISTORY.search(text.casefold()) for field in fields for text in (field, _CAMEL.sub(" ", field))):
            raise MatchError(f"{case_id}: packet reveals review history or merge state")
        entries[packet["packet_id"]] = {
            "case_id": case_id,
            "packet_digest": digest(packet),
            "findings": {ref: [arm, index] for ref, (arm, index, _) in refs.items()},
        }
        sent.append(packet)
    ledger = {"manifest_digest": manifest.digest, "salt": salt, "identities": identities, "entries": entries}
    return ledger, sorted(sent, key=lambda packet: packet["packet_id"])


def _duplicate(ruling: object) -> bool:
    return not isinstance(ruling, dict) or ruling.get("duplicate_of") is not None


def _validate(ledger: dict, judgments: object) -> None:
    if not isinstance(judgments, list):
        raise MatchError("judgments must be a list")
    seen: set[str] = set()
    for judgment in judgments:
        if not isinstance(judgment, dict) or set(judgment) != _JUDGMENT_KEYS:
            raise MatchError("invalid judgment")
        packet_id = judgment["packet_id"]
        entry = ledger["entries"].get(packet_id) if isinstance(packet_id, str) else None
        if entry is None or packet_id in seen:
            raise MatchError(f"{packet_id}: unknown or duplicate packet")
        seen.add(packet_id)
        if judgment["packet_digest"] != entry["packet_digest"]:
            raise MatchError(f"{packet_id}: packet digest mismatch")
        judge = judgment["judge"]
        if (
            not isinstance(judge, str)
            or not _JUDGE.fullmatch(judge)
            or any(identity in judge.casefold() for identity in ledger["identities"])
        ):
            raise MatchError(f"{packet_id}: independent judge required")
        rulings = judgment["findings"]
        if not isinstance(rulings, dict) or set(rulings) != set(entry["findings"]):
            raise MatchError(f"{packet_id}: findings do not match the packet")
        for finding_id, ruling in rulings.items():
            if (
                not isinstance(ruling, dict)
                or set(ruling) != _RULING_KEYS
                or not isinstance(ruling["rule"], str)
                or ruling["rule"] not in JUDGMENT_RULES
                or not isinstance(ruling["reproduction"], str)
                or ruling["duplicate_of"] not in [None, *(other for other in rulings if other != finding_id)]
                or (ruling["duplicate_of"] is not None and _duplicate(rulings[ruling["duplicate_of"]]))
            ):
                raise MatchError(f"{packet_id}: invalid finding {finding_id}")


def lock(ledger: dict, ledger_digest: str, judgments: list[dict]) -> Locked:
    """Freeze judgments against their ledger.

    A packet with no judgment is legal and `score` reports its case as unjudged.
    """
    if digest(ledger) != ledger_digest:
        raise MatchError("ledger changed")
    _validate(ledger, judgments)
    payload = _canonical({"ledger": ledger, "judgments": sorted(judgments, key=lambda j: j["packet_id"])})
    return Locked(payload=payload, digest=hashlib.sha256(payload).hexdigest())


def score(manifest: Manifest, locked_payload: bytes, locked_digest: str) -> dict:
    """Join locked judgments back to arms, refusing any edit to the manifest, ledger or lock."""
    if hashlib.sha256(locked_payload).hexdigest() != locked_digest:
        raise MatchError("judgment lock changed")
    locked = json.loads(locked_payload)
    rebuilt, _ = packets(manifest, salt=locked["ledger"]["salt"])
    if digest(rebuilt) != digest(locked["ledger"]):
        raise MatchError("ledger or inputs changed")
    _validate(rebuilt, locked["judgments"])
    parents = {case["case_id"]: case["work"]["parent"] for case in _cases(manifest)}
    judged = {judgment["packet_id"]: judgment["findings"] for judgment in locked["judgments"]}
    rows = []
    unjudged = []
    for packet_id, entry in rebuilt["entries"].items():
        case_id = entry["case_id"]
        rulings = judged.get(packet_id)
        if rulings is None:
            unjudged.append(case_id)
            continue
        for finding_id, (arm, index) in entry["findings"].items():
            ruling = rulings[finding_id]
            duplicate = ruling["duplicate_of"]
            if duplicate is not None:
                duplicate_arm, duplicate_index = entry["findings"][duplicate]
                duplicate = {"arm": duplicate_arm, "finding_index": duplicate_index}
            rows.append(
                {
                    "case_id": case_id,
                    "parent": parents[case_id],
                    "arm": arm,
                    "finding_index": index,
                    "rule": ruling["rule"],
                    "reproduction": ruling["reproduction"],
                    "duplicate_of": duplicate,
                }
            )
    rows.sort(key=lambda row: (row["case_id"], row["arm"], row["finding_index"]))
    return {
        "manifest_digest": manifest.digest,
        "locked_digest": locked_digest,
        "rows": rows,
        "unjudged": sorted(unjudged),
    }


def _outcomes(case: dict, rows: list[dict]) -> dict[str, tuple[str, int]]:
    by_finding = {(row["arm"], row["finding_index"]): row for row in rows}
    raised: dict[str, set[tuple[str, int]]] = {}
    for key, row in by_finding.items():
        original = row["duplicate_of"]
        source = key if original is None else (original["arm"], original["finding_index"])
        raised.setdefault(row["arm"], set()).add(source)
    blockers = {
        key
        for key, row in by_finding.items()
        if row["duplicate_of"] is None and row["rule"] == MUST_BLOCK and row["reproduction"].strip()
    }
    outcomes = {}
    for arm in case["arms"]:
        own = raised.get(arm["arm"], set())
        blocks = _DECISIONS[arm["verdict"].casefold()] == BLOCK
        if blockers:
            outcome = "catches" if blocks and own & blockers else "material_misses"
        elif blocks:
            outcome = "false_blocks"
        elif any(by_finding[key]["rule"] == MAY_DEFER for key in own):
            outcome = "justified_deferrals"
        else:
            outcome = "clean_approvals"
        outcomes[arm["arm"]] = (outcome, 0 if outcome == "catches" else arm["rounds"] - 1)
    return outcomes


def _parent(case: dict) -> tuple[str, str]:
    return case["work"]["project"], case["work"]["parent"]


def _known(value: object) -> bool:
    return isinstance(value, str) and value.strip().casefold() not in ("", "unknown")


def _rows_by_case(scored: dict) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for row in scored["rows"]:
        grouped.setdefault(row["case_id"], []).append(row)
    return grouped


def quality(manifest: Manifest, locked_payload: bytes, locked_digest: str) -> dict[str, dict[str, int]]:
    """Return per-arm defect measures, counting each project's parent once from its first judged case."""
    scored = score(manifest, locked_payload, locked_digest)
    rows_by_case = _rows_by_case(scored)
    measures: dict[str, dict[str, int]] = {}
    decided: set[tuple[str, tuple[str, str]]] = set()
    reviewed: set[tuple[str, tuple[str, str]]] = set()
    for case in _cases(manifest):
        parent = _parent(case)
        for arm in case["arms"]:
            reviewed.add((arm["arm"], parent))
            measures.setdefault(arm["arm"], dict.fromkeys(QUALITY_MEASURES, 0))
        if case["case_id"] in scored["unjudged"]:
            continue
        for name, (outcome, extra_rounds) in _outcomes(case, rows_by_case.get(case["case_id"], [])).items():
            if (name, parent) in decided:
                continue
            decided.add((name, parent))
            measures[name][outcome] += 1
            measures[name]["unnecessary_rounds"] += extra_rounds
    for name, parent in reviewed - decided:
        measures[name]["unjudged"] += 1
    for name, _ in reviewed:
        measures[name]["parents"] += 1
    return measures


def _spend(units: list[dict], arm: str, field: str) -> dict:
    values = [case_arms[arm].get(field) for case_arms in units]
    missing = sum(value is None for value in values)
    return {"total": None if missing else float(sum(values)), "missing": missing}


def compare(
    manifest: Manifest,
    locked_payload: bytes,
    locked_digest: str,
    *,
    baseline: str,
    treatment: str,
    min_units: int,
) -> dict:
    """Pair two arms on identical work, one unit per parent, and name a winner only when the data supports one.

    A parent's unit is its first judged case by case id that holds both arms. Effects are treatment minus baseline.
    Queue time, active time and cost are reported apart and never decide the winner.
    """
    scored = score(manifest, locked_payload, locked_digest)
    if baseline == treatment:
        raise MatchError("baseline and treatment must differ")
    if isinstance(min_units, bool) or not isinstance(min_units, int) or min_units < 1:
        raise MatchError("min_units must be an integer of at least 1")
    cases = _cases(manifest)
    compared = (baseline, treatment)
    reviews = [arm for case in cases for arm in case["arms"] if arm["arm"] in compared]
    for name in compared:
        if not any(arm["arm"] == name for arm in reviews):
            raise MatchError(f"{name}: no case holds this arm")

    rows_by_case = _rows_by_case(scored)
    touched: set[tuple[str, str]] = set()
    both: set[tuple[str, str]] = set()
    units: dict[tuple[str, str], tuple[dict[str, dict], dict[str, tuple[str, int]]]] = {}
    for case in cases:
        parent = _parent(case)
        case_arms = {arm["arm"]: arm for arm in case["arms"]}
        if case_arms.keys() & set(compared):
            touched.add(parent)
        if not set(compared) <= case_arms.keys():
            continue
        both.add(parent)
        if parent not in units and case["case_id"] not in scored["unjudged"]:
            units[parent] = (case_arms, _outcomes(case, rows_by_case.get(case["case_id"], [])))
    unmatched = [f"{project}/{parent}" for project, parent in sorted(touched - both)]
    unjudged = [f"{project}/{parent}" for project, parent in sorted(both - units.keys())]

    paired = {}
    for measure in PAIRED_MEASURES:
        if measure == "unnecessary_rounds":
            differences = [outcomes[treatment][1] - outcomes[baseline][1] for _, outcomes in units.values()]
            estimate = _estimate([float(difference) for difference in differences])
        else:
            estimate = _paired_binary(
                [
                    (float(outcomes[baseline][0] == measure), float(outcomes[treatment][0] == measure))
                    for _, outcomes in units.values()
                ]
            )
        paired[measure] = {"pairs": len(units), **estimate}

    reasons = [
        f"unknown served model: {name}"
        for name in sorted(compared)
        if any(arm["arm"] == name and not _known(arm.get("served_model")) for arm in reviews)
    ]
    reasons += [
        f"unknown spend: {name}"
        for name in sorted(compared)
        if any(arm["arm"] == name and arm.get("cost_usd") is None for arm in reviews)
    ]
    if len(units) < min_units:
        reasons.append(f"sparse: {len(units)} independent units < min_units {min_units}")
    if unmatched:
        reasons.append(f"unmatched arm: {', '.join(unmatched)}")
    if unjudged:
        reasons.append(f"unjudged parents: {', '.join(unjudged)}")

    winner = None
    if not reasons:
        favoured = set()
        for measure, estimate in paired.items():
            if estimate["ci"] is None:
                continue
            low, high = estimate["ci"]
            if low > 0 or high < 0:
                treatment_higher = low > 0
                favoured.add(treatment if treatment_higher == _HIGHER_IS_BETTER[measure] else baseline)
        if len(favoured) == 1:
            winner = favoured.pop()
        else:
            reasons.append("mixed effects" if favoured else "no significant difference")

    matched_arms = [case_arms for case_arms, _ in units.values()]
    report = {
        "manifest_digest": manifest.digest,
        "locked_digest": locked_digest,
        "baseline": baseline,
        "treatment": treatment,
        "difference": "treatment minus baseline",
        "confidence": CONFIDENCE,
        "independent_units": len(units),
        "paired": paired,
        "coverage": {"parents": len(touched), "matched": len(units), "unmatched": unmatched, "unjudged": unjudged},
    }
    for field in SPEND_FIELDS:
        report[field] = {name: _spend(matched_arms, name, field) for name in compared}
    return report | {"winner": winner, "reasons": reasons}
