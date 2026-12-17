from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast, get_args

from lib import epoch, handoff_check
from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.findings import blocking_ids, brief_owned_ids
from lib.evidence.receipt import EvidenceReceipt, read_record
from lib.handoff import HandoffError, format_header, matching_head, parse_comment, repeat_id
from lib.handoff_check import DeltaValidation, HandoffDelta, ReceiptLookup, ReusedReceiptRef
from lib.intent_snapshot import IntentSnapshot, freeze

Outcome = Literal["next_approval", "explicit_repeat", "other_return"]


@dataclass(frozen=True)
class HandoffRecord:
    project: str
    pr: int
    comment_id: str
    created_at: float | str
    body: str
    eligible: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "project", self.project.strip().lower())


@dataclass(frozen=True)
class LinkedReturn:
    revise: HandoffRecord
    ready: HandoffRecord
    review: HandoffRecord
    reviewed_head: str


@dataclass(frozen=True)
class VerifierInput:
    snapshot: IntentSnapshot | None = None
    fetch: Callable[[str], bytes | None] | None = None
    known_receipts: ReceiptLookup | None = None
    now: int | None = None


EvidenceCategory = Literal[
    "absent", "unusable", "present_without_verified_pass", "verified_current_revision", "unknown",
]
WorkKind = Literal["code_fix", "brief_only"]


@dataclass(frozen=True)
class EvidenceClassification:
    category: EvidenceCategory
    work_kind: WorkKind
    posted_pass: bool = False
    has_receipt_ref: bool = False
    verified_result: bool = False


@dataclass(frozen=True)
class LinkResult:
    linked: tuple[LinkedReturn, ...]
    cutoff: float
    total_returns: int
    total_prs: int
    unmatched: int
    superseded: int
    ambiguous: int
    right_censored: int

    @property
    def eligible_returns(self) -> int:
        return len(self.linked)


@dataclass(frozen=True)
class _Event:
    record: HandoffRecord
    at: float
    head: str
    verdict: str | None
    round: int | None

    def order(self) -> tuple[float, int, int | str, str]:
        key = self.record.comment_id
        if key.isascii() and key.isdecimal():
            return self.at, 0, int(key), key
        return self.at, 1, key, key


def _utc(value: float | str) -> float:
    if isinstance(value, str):
        moment = datetime.fromisoformat(value)
        if moment.utcoffset() == timedelta(0):
            return moment.timestamp()
    elif isinstance(value, (int, float)):
        seconds = epoch.cell(value)
        if seconds is not None:
            return seconds
    raise ValueError("expected a UTC timestamp or finite Unix seconds")


def _histories(records: Iterable[HandoffRecord], cutoff: float) -> Iterable[list[_Event]]:
    seen: dict[tuple[str, int, str], HandoffRecord] = {}
    histories: dict[tuple[str, int], list[_Event]] = defaultdict(list)
    for record in records:
        at = _utc(record.created_at)
        if at >= cutoff:
            continue
        key = record.project, record.pr, record.comment_id
        if key in seen:
            if seen[key] != record:
                raise ValueError("conflicting snapshots of the same handoff comment")
            continue
        seen[key] = record
        if not record.eligible:
            continue
        try:
            fields = parse_comment(record.body).as_dict()
        except HandoffError:
            continue
        if fields.get("check") == "qa-evidence":
            continue
        if (fields["kind"], fields.get("role")) not in {("ready", "builder"), ("verdict", "reviewer")}:
            continue
        number = int(fields["round"].partition("/")[0]) if "round" in fields else None
        histories[record.project, record.pr].append(
            _Event(record, at, fields.get("head", ""), fields.get("verdict"), number)
        )
    for pr in sorted(histories):
        yield sorted(histories[pr], key=_Event.order)


_Exclusion = Literal["unmatched", "superseded", "ambiguous", "right_censored"]


def _link(events: list[_Event], index: int, times: Counter[float], full_heads: set[str]) -> LinkedReturn | _Exclusion:
    revise = events[index]
    if not revise.head:
        return "unmatched"
    if times[revise.at] > 1:
        return "ambiguous"

    ready = None
    mismatched = False
    following = (events[i] for i in range(index + 1, len(events)))
    for event in following:
        if times[event.at] > 1:
            return "ambiguous"
        if event.verdict is None:
            if ready is not None:
                return "superseded"
            ready = event
            continue
        if revise.round is not None and event.round == revise.round:
            return "superseded"
        if ready is None:
            return "unmatched"
        earlier_round = revise.round is not None and event.round is not None and event.round < revise.round
        if earlier_round or not matching_head(event.head, ready.head):
            if event.verdict == "REVISE":
                return "unmatched"
            mismatched = True
            continue

        for head in (revise.head, ready.head, event.head):
            if len(head) < 40 and sum(sha.startswith(head) for sha in full_heads) > 1:
                return "ambiguous"
        for other in following:
            if other.verdict is None:
                break
            if other.round == event.round and matching_head(other.head, ready.head):
                return "ambiguous"
        return LinkedReturn(revise.record, ready.record, event.record, max(ready.head, event.head, key=len))
    return "unmatched" if mismatched else "right_censored"


def link_review_returns(records: Iterable[HandoffRecord], *, cutoff: float | str) -> LinkResult:
    linked = []
    excluded: Counter[_Exclusion] = Counter()
    total_returns = total_prs = 0
    cutoff_seconds = _utc(cutoff)
    for events in _histories(records, cutoff_seconds):
        revise_indices = [i for i, event in enumerate(events) if event.verdict == "REVISE"]
        if not revise_indices:
            continue
        total_prs += 1
        total_returns += len(revise_indices)
        times = Counter(event.at for event in events)
        full_heads = {event.head for event in events if len(event.head) == 40}
        for index in revise_indices:
            outcome = _link(events, index, times, full_heads)
            if isinstance(outcome, LinkedReturn):
                linked.append(outcome)
            else:
                excluded[outcome] += 1
    return LinkResult(
        linked=tuple(linked),
        cutoff=cutoff_seconds,
        total_returns=total_returns,
        total_prs=total_prs,
        unmatched=excluded["unmatched"],
        superseded=excluded["superseded"],
        ambiguous=excluded["ambiguous"],
        right_censored=excluded["right_censored"],
    )


_SCHEMA_ERRORS = {"malformed", "duplicate-section", "duplicate-receipt", "missing-field", "invalid-field"}


def _posted_delta(body: str, checked: DeltaValidation) -> HandoffDelta | None:
    if checked.delta is not None:
        return checked.delta
    if any(d.code in _SCHEMA_ERRORS for d in checked.diagnostics):
        return None
    tokens, _ = handoff_check._extract_delta_section(parse_comment(body).body)
    if tokens is None:
        return None
    payload, _ = handoff_check._parse_delta_payload(tokens)
    if payload is None:
        return None
    fixes = []
    for item in cast(list, payload["fixes"]):
        fix, _ = handoff_check._parse_fix_entry(item, "fixes")
        if fix is None:
            return None
        fixes.append(fix)
    return HandoffDelta(
        fixes=tuple(fixes),
        receipts=tuple(read_record(item) for item in cast(list, payload.get("receipts", []))),
        reused_receipts=tuple(ReusedReceiptRef(**ref) for ref in cast(list, payload.get("reused_receipts", []))),
    )


def _only_missing_inputs(checked: DeltaValidation, verifier: VerifierInput, delta: HandoffDelta) -> bool:
    missing = verifier.snapshot is None or verifier.fetch is None
    for diagnostic in checked.diagnostics:
        if diagnostic.code == "unverified-pass":
            continue
        if diagnostic.code == "expired-receipt" and verifier.now is None:
            missing = True
        elif (
            diagnostic.code == "unresolved-receipt"
            and diagnostic.field.startswith("reused_receipts[")
            and verifier.known_receipts is None
        ):
            missing = True
        else:
            return False
    snapshot = verifier.snapshot
    if not missing or snapshot is None:
        return missing
    requirements = {req.id for req in snapshot.requirements}
    return all(
        item.intent_revision in (None, snapshot.revision)
        and item.issue_key in (None, snapshot.issue_key)
        and item.requirement_id in requirements
        for item in (*delta.receipts, *delta.reused_receipts)
    )


def classify_fix_evidence(
    linked: LinkedReturn, *, verifier_inputs: Mapping[tuple[str, int, str], VerifierInput] | None = None,
) -> EvidenceClassification:
    revise = parse_comment(linked.revise.body)
    brief = brief_owned_ids(revise.body)
    if unsat := revise.as_dict().get("unsat"):
        brief = brief | {unsat}
    blockers = blocking_ids(revise.body) - brief
    work_kind: WorkKind = "brief_only" if brief and not blockers else "code_fix"
    code = frozenset(item for item in blockers if item.startswith("f-"))

    ready = linked.ready
    verifier = (verifier_inputs or {}).get((ready.project, ready.pr, ready.comment_id), VerifierInput())
    checked = handoff_check.validate_handoff_delta(
        ready.body, head=linked.reviewed_head, snapshot=verifier.snapshot, fetch=verifier.fetch,
        known_receipts=verifier.known_receipts, now=verifier.now, require_fix=True, expected_findings=code,
    )
    if not checked.present:
        return EvidenceClassification("absent", work_kind)
    delta = _posted_delta(ready.body, checked)
    if delta is None:
        return EvidenceClassification("unusable", work_kind)

    declarations = (*delta.receipts, *delta.reused_receipts)
    declared = {item.object_key for item in declarations}
    verified = {(v.receipt.object_key, v.receipt.tested_head) for v in checked.verified_receipts if v.receipt}
    passes = [fix for fix in delta.fixes if fix.result == "pass"]
    refs = {key for fix in delta.fixes for key in fix.receipts}
    verified_passes = [
        fix for fix in passes
        if fix.receipts and all((key, fix.evidence_revision) in verified for key in fix.receipts)
    ]
    category: EvidenceCategory = "present_without_verified_pass"
    code_fixes = [fix for fix in delta.fixes if fix.finding.casefold() in code]
    revisions = {fix.evidence_revision for fix in passes}
    revisions.update(item.tested_head for item in declarations if item.tested_head)
    if code_fixes and all(fix.result == "pass" for fix in code_fixes) and len(revisions) == 1:
        if _only_missing_inputs(checked, verifier, delta):
            category = "unknown"
        elif checked.ok and len(verified_passes) == len(passes):
            category = "verified_current_revision"
    return EvidenceClassification(category, work_kind, bool(passes), bool(refs & declared), bool(verified_passes))



@dataclass(frozen=True)
class OutcomeCounts:
    """reused_id is the part of other_return citing a blocking id the REVISE
    cited, without repeat=: a reused id alone cannot establish the same defect."""

    rounds: int = 0
    prs: int = 0
    next_approval: int = 0
    explicit_repeat: int = 0
    other_return: int = 0
    reused_id: int = 0

    def as_dict(self) -> dict[str, object]:
        counts = {
            name: {"count": getattr(self, name), "denominator": self.rounds}
            for name in ("next_approval", "explicit_repeat", "other_return", "reused_id")
        }
        return {"rounds": self.rounds, "prs": self.prs, **counts}


@dataclass(frozen=True)
class FixOutcomesReport:
    links: LinkResult
    code_fix: Mapping[EvidenceCategory, OutcomeCounts]
    brief_only: OutcomeCounts

    def as_dict(self) -> dict[str, object]:
        links = self.links
        exclusions = {name: getattr(links, name) for name in get_args(_Exclusion)}
        excluded = sum(exclusions.values())
        rounds = self.brief_only.rounds + sum(row.rounds for row in self.code_fix.values())
        return {
            "cutoff_utc": datetime.fromtimestamp(links.cutoff, UTC).isoformat().replace("+00:00", "Z"),
            "reconciliation": {
                "total_returns": links.total_returns,
                "total_prs": links.total_prs,
                "eligible_returns": links.eligible_returns,
                "eligible_prs": len({(link.revise.project, link.revise.pr) for link in links.linked}),
                "excluded_returns": excluded,
                "exclusions": exclusions,
                "reconciled": rounds == links.eligible_returns and rounds + excluded == links.total_returns,
            },
            "code_fix": {category: row.as_dict() for category, row in self.code_fix.items()},
            "brief_only": self.brief_only.as_dict(),
            "selection_limits": [
                "Only returns linked to a ready and matching review before the cutoff enter outcome denominators.",
                "Slow or abandoned fixes may be excluded. Reviewers may mark repeats inconsistently.",
                "Rounds on the same PR are correlated. A PR can appear in several evidence categories.",
                "Work difficulty and verifier availability can differ by group. Comparisons cannot show causal benefit.",
            ],
        }


def _outcome(linked: LinkedReturn) -> Outcome | Literal["reused_id"]:
    review = parse_comment(linked.review.body)
    if review.as_dict().get("verdict") == "APPROVE":
        return "next_approval"
    if repeat_id(review) is not None:
        return "explicit_repeat"
    if blocking_ids(review.body) & blocking_ids(parse_comment(linked.revise.body).body):
        return "reused_id"
    return "other_return"


def _tally(returns: list[LinkedReturn]) -> OutcomeCounts:
    outcomes = Counter(_outcome(linked) for linked in returns)
    return OutcomeCounts(
        rounds=len(returns),
        prs=len({(linked.revise.project, linked.revise.pr) for linked in returns}),
        next_approval=outcomes["next_approval"],
        explicit_repeat=outcomes["explicit_repeat"],
        other_return=outcomes["other_return"] + outcomes["reused_id"],
        reused_id=outcomes["reused_id"],
    )


def evaluate_fix_outcomes(
    records: Iterable[HandoffRecord], *, cutoff: float | str,
    verifier_inputs: Mapping[tuple[str, int, str], VerifierInput] | None = None,
) -> FixOutcomesReport:
    links = link_review_returns(records, cutoff=cutoff)
    buckets: defaultdict[str, list[LinkedReturn]] = defaultdict(list)
    for linked in links.linked:
        evidence = classify_fix_evidence(linked, verifier_inputs=verifier_inputs)
        buckets["brief_only" if evidence.work_kind == "brief_only" else evidence.category].append(linked)
    code_fix = {category: _tally(buckets[category]) for category in get_args(EvidenceCategory)}
    return FixOutcomesReport(links, code_fix, _tally(buckets["brief_only"]))


def run_synthetic_example() -> dict[str, object]:
    original, fixed, later = (letter * 40 for letter in "abc")
    snapshot = freeze(CriteriaEvidence("1", None, "issue", None, "", (Criterion("ac-1", "Retry once"),), None))
    artifact = b"test_retry_once passed"
    receipt = EvidenceReceipt(
        issue_key=snapshot.issue_key, intent_revision=snapshot.revision, requirement_id=snapshot.requirements[0].id,
        tested_head=fixed, claim="Retry once", observation="Passed", environment="local", kind="test-result",
        object_key="results/retry", sha256=hashlib.sha256(artifact).hexdigest(), expires_at=20,
    )
    fix = handoff_check.FixDelta("f-1", "Limit retries", "pass", fixed, (receipt.object_key,))
    delta = handoff_check.format_handoff_delta(HandoffDelta(fixes=(fix,), receipts=(receipt,)))
    verifier = VerifierInput(snapshot=snapshot, fetch={receipt.object_key: artifact}.get, now=10)

    def ready(head: str, body: str = "") -> str:
        return format_header({"kind": "ready", "from": "build-bot", "role": "builder", "head": head}) + "\n" + body

    def review(head: str, number: int, finding: str = "", **fields: str) -> str:
        return format_header({
            "kind": "verdict", "from": "review-bot", "role": "reviewer", "head": head, "round": str(number),
            "verdict": "REVISE" if finding else "APPROVE", **fields,
        }) + "\n" + finding

    blocker = "- [blocking] f-1: Retry loop"
    revise = review(original, 1, blocker)
    brief = review(original, 1, "- [blocking] f-1: Owner: brief. Specify retry limit")
    approve = review(fixed, 2)
    histories = {
        1: [revise, ready(fixed), review(fixed, 2, blocker, repeat="f-1"), ready(later), review(later, 3)],
        2: [
            revise, ready(fixed[:8], delta), review(fixed, 2, "- [blocking] f-1: Missing delay"),
            ready(later, delta), review(later, 3),
        ],
        3: [revise, ready(fixed, delta), approve],
        4: [revise, ready(fixed, "## Handoff delta\n```json\n{\n```"), approve],
        5: [brief, ready(fixed), approve],
        6: [revise, ready(fixed), review(later, 2)],
        7: [revise, ready(fixed), ready(later)],
        8: [revise, ready(fixed), approve, approve],
        9: [revise, ready(fixed)],
    }
    project = "synthetic/repo"
    records = [
        HandoffRecord(project, pr, str(at), at, body)
        for pr, history in histories.items() for at, body in enumerate(history, 1)
    ]
    report = evaluate_fix_outcomes(records, cutoff=10, verifier_inputs={
        (project, 2, "2"): verifier, (project, 2, "4"): verifier,
    })
    return {"synthetic": True, **report.as_dict()}


if __name__ == "__main__":
    print(json.dumps(run_synthetic_example(), indent=2, sort_keys=True))
