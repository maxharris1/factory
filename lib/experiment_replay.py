from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any

from lib.eval_prompt_cost import ByteCounts, measure_prompt
from lib.experiment_spec import ARMS, ExperimentSpec, VersionedArtifact
from lib.post_ship import UNKNOWN

AS_OF_FIELDS = (
    "id", "project", "ticket_id", "work_type", "risk",
    "factory_revision", "skills_lock_sha", "brief_template_hash",
)
PROVIDER_UNKNOWN = {"tokens_in": UNKNOWN, "tokens_cached": UNKNOWN, "tokens_out": UNKNOWN}
INTERPRETATION = "structural replay of rendered prompts; not evidence of causal impact"


class ReplayError(ValueError):
    pass


@dataclass(frozen=True)
class Obligation:
    name: str
    text: str


@dataclass(frozen=True)
class WorkItem:
    id: str
    recorded_at: str
    ticket: str
    criteria: tuple[str, ...]


@dataclass(frozen=True)
class AsOfInput:
    record: Mapping[str, object]
    ticket: str
    criteria: tuple[str, ...]

    def sha256(self) -> str:
        return _sha256({"record": dict(self.record), "ticket": self.ticket, "criteria": list(self.criteria)})


Renderer = Callable[[AsOfInput, Mapping[str, str]], str]


@dataclass(frozen=True)
class Variant:
    artifact: VersionedArtifact
    render: Renderer
    sources: Mapping[str, str] = field(default_factory=dict)


def _sha256(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _at(value: object, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        raise ReplayError(f"{label} {value!r} is not an ISO timestamp") from None
    if parsed.tzinfo is None:
        raise ReplayError(f"{label} {value!r} has no timezone")
    return parsed


def as_of_input(record: Mapping[str, object], work: WorkItem) -> AsOfInput:
    return AsOfInput(
        MappingProxyType({name: record.get(name, UNKNOWN) for name in AS_OF_FIELDS}),
        work.ticket,
        tuple(work.criteria),
    )


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"(?m)^ {0,3}#{1,6}[ \t]+(.*?)[ \t]*#*[ \t]*$")


def _without_ticket(prompt: str, ticket: str) -> str:
    """prompt without the copy of the ticket that its Ticket section quotes; identical text elsewhere stays."""
    if not ticket.strip():
        return prompt
    for heading in _HEADING.finditer(prompt):
        if heading.group(1).lower() != "ticket":
            continue
        at = prompt.find(ticket, heading.end())
        following = _HEADING.search(prompt, heading.end())
        if at != -1 and (following is None or at <= following.start()):
            return prompt[:at] + prompt[at + len(ticket):]
    return prompt


def _instructions(prompt: str, ticket: str) -> list[tuple[str, str]]:
    """(section heading, line) for each line outside the quoted ticket and fenced blocks, which are data."""
    kept: list[tuple[str, str]] = []
    fence = section = ""
    for line in _without_ticket(prompt, ticket).splitlines():
        marker = _FENCE.match(line)
        if not fence:
            if marker:
                fence = marker.group(1)
            elif heading := _HEADING.match(line):
                section = heading.group(1)
            else:
                kept.append((section, line))
        elif marker and marker.group(1).startswith(fence) and not line[marker.end():].strip():
            fence = ""
    return kept


def _requests_proof(instructions: list[tuple[str, str]], criterion: str) -> bool:
    entry = re.compile(rf"\s*[-*]\s+{re.escape(criterion)}\s*(?:[:(]|$)")
    return any(
        re.match(r"proof\b", section, re.IGNORECASE) and entry.match(line) for section, line in instructions
    )


@dataclass(frozen=True)
class ArmResult:
    artifact: dict[str, object]
    source_sha256: dict[str, str]
    prompt_sha256: str | None
    prompt_bytes: ByteCounts | None
    section_bytes: dict[str, int] | None
    estimated_tokens: int | None
    proof_coverage: dict[str, object]
    obligations_kept: list[str]
    obligations_omitted: list[str]
    structural_failures: list[str]
    provider: dict[str, str] = field(default_factory=lambda: dict(PROVIDER_UNKNOWN))

    @property
    def total_bytes(self) -> int | None:
        return None if self.prompt_bytes is None else self.prompt_bytes.total_bytes


def _coverage(criteria: tuple[str, ...], missing: list[str]) -> dict[str, object]:
    return {
        "required": list(criteria),
        "covered": [c for c in criteria if c not in missing],
        "missing": missing,
        "ratio": (len(criteria) - len(missing)) / len(criteria) if criteria else None,
    }


def _run_arm(variant: Variant, inputs: AsOfInput, obligations: Sequence[Obligation]) -> ArmResult:
    sources = MappingProxyType(dict(variant.sources))
    artifact = variant.artifact.to_dict()
    hashes = {name: _sha256(text) for name, text in sorted(sources.items())}
    try:
        prompt = variant.render(inputs, sources)
    except Exception as error:
        return ArmResult(
            artifact, hashes, None, None, None, None, _coverage(inputs.criteria, list(inputs.criteria)),
            [], [o.name for o in obligations], [f"render-error:{type(error).__name__}"],
        )
    cost = measure_prompt(variant.artifact.name, prompt)
    instructions = _instructions(prompt, inputs.ticket)
    missing = [c for c in inputs.criteria if not _requests_proof(instructions, c)]
    text = "\n".join(line for _, line in instructions)
    omitted = [o.name for o in obligations if o.text not in text]
    return ArmResult(
        artifact,
        hashes,
        _sha256(prompt),
        cost.rendered,
        {name: counts.total_bytes for name, counts in sorted(cost.sections.items())},
        cost.estimated_tokens,
        _coverage(inputs.criteria, missing),
        [o.name for o in obligations if o.name not in omitted],
        omitted,
        (["empty-prompt"] if not prompt.strip() else [])
        + [f"missing-proof:{c}" for c in missing]
        + [f"omitted-obligation:{name}" for name in omitted],
    )


def _compare(baseline: ArmResult, treatment: ArmResult) -> dict[str, object]:
    before, after = baseline.total_bytes, treatment.total_bytes
    return {
        "prompt_bytes_delta": UNKNOWN if before is None or after is None else after - before,
        "provider_tokens_delta": UNKNOWN,
        "obligations_omitted_by_treatment": [
            name for name in treatment.obligations_omitted if name not in baseline.obligations_omitted
        ],
        "new_structural_failures": [
            failure for failure in treatment.structural_failures if failure not in baseline.structural_failures
        ],
    }


def replay(
    spec: ExperimentSpec,
    cohort: Mapping[str, Any],
    work: Mapping[str, WorkItem],
    baseline: Variant,
    treatment: Variant,
    obligations: Sequence[Obligation] = (),
) -> dict[str, object]:
    if spec.mode != "replay":
        raise ReplayError(f"experiment {spec.experiment_id} is in mode {spec.mode!r}, not 'replay'")
    for arm, variant, pinned in zip(ARMS, (baseline, treatment), (spec.baseline, spec.treatment)):
        if variant.artifact != pinned:
            raise ReplayError(f"{arm} variant {variant.artifact.to_dict()} is not the pinned {pinned.to_dict()}")
    if cohort.get("cutoff") is None:
        raise ReplayError("cohort has no cutoff; freeze it with an explicit or derived cutoff")
    cutoff = _at(cohort["cutoff"], "cohort cutoff")
    records = sorted(cohort.get("records", ()), key=lambda record: str(record["id"]))

    pairs: list[dict[str, object]] = []
    excluded: list[dict[str, str]] = []
    counts: Counter[str] = Counter(
        treatment_shorter=0, treatment_omits_obligation=0, treatment_shorter_and_omits_obligation=0
    )
    occurrences = Counter(str(record["id"]) for record in records)
    for record in records:
        record_id = str(record["id"])
        if occurrences[record_id] > 1:
            excluded.append({"id": record_id, "reason": "duplicate-record-id"})
            continue
        item = work.get(record_id)
        if item is None:
            excluded.append({"id": record_id, "reason": "no-as-of-input"})
            continue
        if item.id != record_id:
            excluded.append({"id": record_id, "reason": "work-id-mismatch", "work_id": item.id})
            continue
        as_of = min(cutoff, _at(record["shipped_at"], f"{record['id']} shipped_at"))
        if _at(item.recorded_at, f"{item.id} recorded_at") > as_of:
            excluded.append({"id": item.id, "reason": "input-after-as-of"})
            continue
        inputs = as_of_input(record, item)
        base, treat = (_run_arm(variant, inputs, obligations) for variant in (baseline, treatment))
        comparison = _compare(base, treat)
        pairs.append({
            "id": item.id,
            "as_of": record["shipped_at"],
            "input_sha256": inputs.sha256(),
            "baseline": asdict(base),
            "treatment": asdict(treat),
            "comparison": comparison,
        })
        delta = comparison["prompt_bytes_delta"]
        shorter = isinstance(delta, int) and delta < 0
        omits = bool(comparison["obligations_omitted_by_treatment"])
        counts.update(treatment_shorter=shorter, treatment_omits_obligation=omits,
                      treatment_shorter_and_omits_obligation=shorter and omits)

    return {
        "experiment_id": spec.experiment_id,
        "spec_sha256": spec.spec_digest(),
        "cohort": {
            "baseline_revision": cohort.get("baseline_revision"),
            "cutoff": cohort["cutoff"],
            "sha256": _sha256(cohort),
        },
        "obligations": [asdict(o) for o in obligations],
        "pairs": pairs,
        "excluded": excluded,
        "summary": {
            "pairs": len(pairs),
            "excluded": len(excluded),
            **counts,
        },
        "interpretation": INTERPRETATION,
    }
