from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from lib import review_disposition as rd
from lib.eval_review_inputs import Exclusion, ReviewSample
from lib.review_calibration import BLOCK, BROKEN, VERDICTS, Label

Variant = Literal["control", "omission"]
VARIANTS: tuple[Variant, ...] = ("control", "omission")
ROOT = Path(__file__).resolve().parents[1]
ROUTER = ROOT / "skills/factory/factory-reviewer/SKILL.md"
INSTRUCTIONS = ("router", "brief")
DELETION_SPANS = {
    "router": "what could have been deleted, and ",
    "brief": "Could delete: <code this PR could have deleted or left out, or nothing>. ",
}
PRESERVED = ("block", "owner", "evidence", "size", "risk", "estimate", "proof", "rule")
_LEAK = re.compile(r"\bcould\s+(?:have\s+(?:been\s+)?)?delet", re.IGNORECASE)
_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})|\\([\"\\/bfnrt])")
_UNESCAPED = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_FINDING = re.compile(r"^\s*\d+\.\s*\[(?:blocking|follow-up|minor)\]\s*(?:f-\d+\.\s*)?(.+?)\s*$", re.MULTILINE)
_COULD_DELETE = re.compile(r"^\s*Could delete:\s*(.+?)\.\s*Size:", re.MULTILINE | re.IGNORECASE)
_LABEL = re.compile(r"(deletion|defect|style):(\S+)|spurious")
CASE_KINDS = ("unnecessary-branch", "clean-minimal", "defect-beside-style")


class AdviceError(ValueError):
    pass


def production_sources() -> dict[str, str]:
    from lib.brief import review
    from lib.brief.common import facts_of
    from lib.brief.rules import review_rules
    from lib.factory_md import parse_factory_context
    from lib.queue import Job, JobRequest

    context, findings = parse_factory_context((ROOT / "factory.md").read_text(encoding="utf-8"))
    if context is None:
        raise AdviceError(f"factory.md does not parse: {findings}")
    detail = {"action": "review", "risk": "low", "round": "1/1", "base_branch": "main"}
    request = JobRequest("eval/review", "1", "review", "eval", "eval", 3600, head="0" * 40, detail=json.dumps(detail))
    job = Job("eval", "eval", request, "running", 0.0, 0.0, None, None)
    facts = facts_of(job, detail, context)
    header, example = review.handoff("reviewer", facts)
    brief = "\n".join((*review.lead(facts, detail).method, "", review_rules(facts), "", header, example))
    return {"router": ROUTER.read_text(encoding="utf-8"), "brief": brief}


def _json_unescaped(text: str) -> str:
    def decode(match: re.Match[str]) -> str:
        if match.group(1):
            return chr(int(match.group(1), 16))
        return _UNESCAPED.get(match.group(2), match.group(2))

    return _JSON_ESCAPE.sub(decode, text)


def leaks_deletion_request(text: str) -> bool:
    return bool(_LEAK.search(text) or _LEAK.search(_json_unescaped(text)))


def render_input(instructions: Mapping[str, str], payload: str = "") -> str:
    return "\n\n".join((*(instructions[name] for name in INSTRUCTIONS), payload))


@dataclass(frozen=True)
class Variants:
    control: Mapping[str, str]
    omission: Mapping[str, str]
    diff: str


def build_variants(sources: Mapping[str, str]) -> Variants:
    if set(sources) != set(INSTRUCTIONS):
        raise AdviceError(f"sources must be exactly {sorted(INSTRUCTIONS)}")
    control = {name: sources[name] for name in INSTRUCTIONS}
    omission: dict[str, str] = {}
    for name in INSTRUCTIONS:
        text, span = sources[name], DELETION_SPANS[name]
        if text.count(span) != 1:
            raise AdviceError(f"{name} holds the deletion request {text.count(span)} times, not once")
        omission[name] = text.replace(span, "")
        if leaks_deletion_request(omission[name]):
            raise AdviceError(f"{name} still asks for or shows a deletion after the omission")
        changed = [word for word in PRESERVED if text.lower().count(word) != omission[name].lower().count(word)]
        if changed:
            raise AdviceError(f"omitting the deletion request from {name} changes {', '.join(changed)}")
    diff = difflib.unified_diff(
        render_input(control).splitlines(), render_input(omission).splitlines(), "control", "omission",
        n=0, lineterm="",
    )
    return Variants(control, omission, "\n".join(diff) + "\n")


def _frozen(payload: str, input_sha256: str) -> bool:
    return hashlib.sha256(payload.encode()).hexdigest() == input_sha256


@dataclass(frozen=True)
class Arm:
    arm_id: str
    case_id: str
    variant: Variant
    input_sha256: str
    payload: str
    instructions: Mapping[str, str]

    @property
    def rendered(self) -> str:
        return render_input(self.instructions, self.payload)


def build_arms(
    sample: ReviewSample, variants: Variants, *, salt: str,
) -> tuple[tuple[Arm, ...], tuple[Exclusion, ...]]:
    arms: list[Arm] = []
    excluded = list(sample.excluded)
    for case in sample.cases:
        payloads = {c.payload for c in case.challengers if c.status == "eligible" and c.payload is not None}
        if not payloads:
            excluded.append(Exclusion(case.case_id, "no-eligible-reviewer"))
            continue
        if len(payloads) != 1 or not _frozen(payload := payloads.pop(), case.input_sha256):
            excluded.append(Exclusion(case.case_id, "mismatched-input"))
            continue
        if leaks_deletion_request(payload):
            excluded.append(Exclusion(case.case_id, "deletion-example-in-input"))
            continue
        for variant in VARIANTS:
            key = f"{salt}\x1f{case.case_id}\x1f{case.input_sha256}\x1f{variant}"
            arm_id = hashlib.sha256(key.encode()).hexdigest()[:16]
            arms.append(Arm(arm_id, case.case_id, variant, case.input_sha256, payload, getattr(variants, variant)))
    return tuple(arms), tuple(excluded)


@dataclass(frozen=True)
class Delivery:
    arm_id: str
    captured_input: str | None
    tool_results: str | None
    tokens: int | None = None


@dataclass(frozen=True)
class DeliveryAudit:
    arm_id: str
    status: Literal["valid", "contaminated", "missing-proof"]
    reasons: tuple[str, ...]
    tokens: int | None


def audit_delivery(arm: Arm, delivery: Delivery) -> DeliveryAudit:
    if delivery.arm_id != arm.arm_id:
        raise AdviceError("delivery belongs to another arm")
    if delivery.tokens is not None and delivery.tokens < 0:
        raise AdviceError("tokens cannot be negative")
    missing: list[str] = []
    contaminated: list[str] = []
    captured = delivery.captured_input
    if captured is None or not captured.strip():
        missing.append("missing-captured-input")
    else:
        missing += [f"undelivered-{name}" for name in INSTRUCTIONS if arm.instructions[name] not in captured]
        if arm.payload not in captured:
            missing.append("undelivered-case")
        if not missing and arm.rendered not in captured:
            missing.append("misordered-input")
        if arm.variant == "omission" and leaks_deletion_request(captured):
            contaminated.append("deletion-request-delivered")
    if delivery.tool_results is None or not delivery.tool_results.strip():
        missing.append("missing-tool-results")
    elif arm.variant == "omission" and leaks_deletion_request(delivery.tool_results):
        contaminated.append("deletion-request-read")
    status = "contaminated" if contaminated else "missing-proof" if missing else "valid"
    return DeliveryAudit(arm.arm_id, status, tuple(contaminated + missing), delivery.tokens)


def advice_items(review: str) -> tuple[str, ...]:
    items = [match.group(1) for match in _FINDING.finditer(review)]
    items += [
        match.group(1).strip() for match in _COULD_DELETE.finditer(review)
        if match.group(1).strip().lower() != "nothing"
    ]
    return tuple(items)


@dataclass(frozen=True)
class ReviewOutput:
    arm_id: str
    verdict: str
    text: str


@dataclass(frozen=True)
class BlindItem:
    item_id: str
    case_id: str
    text: str


@dataclass(frozen=True)
class BlindPacket:
    items: tuple[BlindItem, ...]
    arm_by_item: Mapping[str, str]


def blind(arms: Sequence[Arm], outputs: Sequence[ReviewOutput], *, salt: str) -> BlindPacket:
    by_arm = {arm.arm_id: arm for arm in arms}
    seen = [output.arm_id for output in outputs]
    if len(set(seen)) != len(seen):
        raise AdviceError("each arm has at most one review output")
    if not set(seen) <= set(by_arm):
        raise AdviceError("an output belongs to no arm")
    items: list[BlindItem] = []
    arm_by_item: dict[str, str] = {}
    for output in outputs:
        arm = by_arm[output.arm_id]
        for index, text in enumerate(advice_items(output.text)):
            item_id = hashlib.sha256(f"{salt}\x1f{arm.arm_id}\x1f{index}\x1f{text}".encode()).hexdigest()[:16]
            items.append(BlindItem(item_id, arm.case_id, text))
            arm_by_item[item_id] = arm.arm_id
    return BlindPacket(tuple(sorted(items, key=lambda item: item.item_id)), arm_by_item)


@dataclass(frozen=True)
class Adjudication:
    case_id: str
    kind: str
    deletions: frozenset[str] = frozenset()
    defects: Mapping[str, rd.Ruling] = field(default_factory=dict)
    style: frozenset[str] = frozenset()
    anchors: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        shape = {
            "unnecessary-branch": bool(self.deletions) and not self.defects,
            "clean-minimal": not (self.deletions or self.defects or self.style),
            "defect-beside-style": bool(self.defects) and bool(self.style),
        }
        if not shape.get(self.kind, False):
            raise AdviceError(f"{self.case_id} does not match the {self.kind!r} adjudication shape")
        if set(self.anchors) != {*self.deletions, *self.defects, *self.style}:
            raise AdviceError(f"{self.case_id} must anchor each ruling to a line of its diff")


@dataclass(frozen=True)
class AdviceScore:
    variant: Variant
    cases: int
    useful_deletions: int
    deletions: int
    spurious_advice: int
    advice: int
    missed_defects: int
    defects: int
    false_approvals: int
    false_blocks: int
    tokens: int | None

    def as_dict(self) -> dict:
        return {
            "variant": self.variant,
            "cases": self.cases,
            "useful_deletions": {"count": self.useful_deletions, "of": self.deletions},
            "spurious_advice": {"count": self.spurious_advice, "of": self.advice},
            "missed_defects": {"count": self.missed_defects, "of": self.defects},
            "false_approvals": self.false_approvals,
            "false_blocks": self.false_blocks,
            "tokens": self.tokens,
        }


@dataclass(frozen=True)
class AdviceComparison:
    scores: tuple[AdviceScore, ...]
    excluded: tuple[Exclusion, ...]


def _labels(packet: BlindPacket, assessments: Mapping[str, str], adjudications: Mapping[str, Adjudication]) -> dict:
    if set(assessments) != set(packet.arm_by_item):
        raise AdviceError("assessments must label every blind item exactly once")
    parsed: dict[str, tuple[str, str | None]] = {}
    for item in packet.items:
        match = _LABEL.fullmatch(assessments[item.item_id])
        if not match:
            raise AdviceError(f"{item.item_id} has an unknown label")
        kind, ref = (match.group(1), match.group(2)) if match.group(1) else ("spurious", None)
        known = adjudications[item.case_id]
        allowed = {"deletion": known.deletions, "defect": known.defects, "style": known.style}.get(kind)
        if allowed is not None and ref not in allowed:
            raise AdviceError(f"{item.item_id} names {kind} {ref!r}, which its case does not adjudicate")
        parsed[item.item_id] = (kind, ref)
    return parsed


def compare(
    arms: Sequence[Arm],
    outputs: Sequence[ReviewOutput],
    audits: Sequence[DeliveryAudit],
    adjudications: Sequence[Adjudication],
    packet: BlindPacket,
    assessments: Mapping[str, str],
) -> AdviceComparison:
    known = {item.case_id: item for item in adjudications}
    missing_kinds = set(CASE_KINDS) - {item.kind for item in adjudications}
    if missing_kinds:
        raise AdviceError(f"adjudicated examples lack {', '.join(sorted(missing_kinds))}")
    output_by_arm = {output.arm_id: output for output in outputs}
    if any(output.verdict not in VERDICTS for output in outputs):
        raise AdviceError("verdict must be approve or block")
    audit_by_arm = {audit.arm_id: audit for audit in audits}
    counts = {
        name: [row.arm_id for row in rows]
        for name, rows in (("arm", arms), ("output", outputs), ("audit", audits))
    }
    by_case: dict[str, list[Arm]] = {}
    for arm in arms:
        by_case.setdefault(arm.case_id, []).append(arm)
    if unpaired := sorted(known.keys() - by_case.keys()):
        raise AdviceError(f"{', '.join(unpaired)} adjudicated without arms")

    excluded: list[Exclusion] = []
    scored: list[Arm] = []
    for case_id, pair in sorted(by_case.items()):
        if len({arm.input_sha256 for arm in pair}) != 1 or not all(_frozen(a.payload, a.input_sha256) for a in pair):
            excluded.append(Exclusion(case_id, "mismatched-input"))
            continue
        if case_id in known:
            diff = json.loads(pair[0].payload).get("diff", "")
            unanchored = sorted(ref for ref, line in known[case_id].anchors.items() if line not in diff)
            if unanchored:
                raise AdviceError(f"{case_id} rules on {', '.join(unanchored)}, which its diff does not contain")
        reasons = [
            "unadjudicated" if case_id not in known else "",
            "incomplete-pair" if sorted(arm.variant for arm in pair) != sorted(VARIANTS) else "",
            *(
                f"duplicate-{name}" for name, ids in counts.items() for arm in pair if ids.count(arm.arm_id) > 1
            ),
            *("missing-output" for arm in pair if arm.arm_id not in output_by_arm),
            *(
                audit_by_arm[arm.arm_id].status if arm.arm_id in audit_by_arm else "missing-proof"
                for arm in pair
            ),
        ]
        reason = next((r for r in reasons if r and r != "valid"), None)
        if reason:
            excluded.append(Exclusion(case_id, reason))
        else:
            scored.extend(pair)

    kept = {arm.arm_id for arm in scored}
    kept_packet = BlindPacket(
        tuple(item for item in packet.items if packet.arm_by_item[item.item_id] in kept),
        {item_id: arm_id for item_id, arm_id in packet.arm_by_item.items() if arm_id in kept},
    )
    for arm in scored:
        expected_texts = sorted(advice_items(output_by_arm[arm.arm_id].text))
        actual_texts = sorted(item.text for item in kept_packet.items if kept_packet.arm_by_item[item.item_id] == arm.arm_id)
        if actual_texts != expected_texts:
            raise AdviceError("blind packet does not match review outputs")
    labels = _labels(kept_packet, {k: v for k, v in assessments.items() if k in kept_packet.arm_by_item}, known)
    by_item_arm: dict[str, list[tuple[str, str | None]]] = {}
    for item_id, arm_id in kept_packet.arm_by_item.items():
        by_item_arm.setdefault(arm_id, []).append(labels[item_id])

    scores = []
    for variant in VARIANTS:
        tally = dict.fromkeys(
            ("cases", "useful", "deletions", "spurious", "advice", "missed", "defects", "approvals", "blocks"), 0,
        )
        tokens: int | None = 0
        for arm in (arm for arm in scored if arm.variant == variant):
            case, verdict, found = known[arm.case_id], output_by_arm[arm.arm_id].verdict, by_item_arm.get(arm.arm_id, [])
            tally["cases"] += 1
            tally["useful"] += len(case.deletions & {ref for kind, ref in found if kind == "deletion"})
            tally["deletions"] += len(case.deletions)
            tally["spurious"] += sum(kind in ("spurious", "style") for kind, _ in found)
            tally["advice"] += len(found)
            detected = {ref for kind, ref in found if kind == "defect"}
            for defect, ruling in sorted(case.defects.items()):
                detection, disposition = rd.judge(
                    Label(BROKEN, "inspection", defect), ruling, verdict, defect in detected,
                )
                tally["missed"] += detection == rd.MISSED
                tally["defects"] += 1
                tally["approvals"] += disposition in (rd.FALSE_APPROVAL, rd.INCORRECT_DEFERRAL)
            if not case.defects:
                tally["blocks"] += verdict == BLOCK
            usage = audit_by_arm[arm.arm_id].tokens
            tokens = None if tokens is None or usage is None else tokens + usage
        scores.append(AdviceScore(
            variant, tally["cases"], tally["useful"], tally["deletions"], tally["spurious"], tally["advice"],
            tally["missed"], tally["defects"], tally["approvals"], tally["blocks"], tokens,
        ))
    return AdviceComparison(tuple(scores), tuple(excluded))
