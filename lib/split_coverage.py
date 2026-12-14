from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from lib.feeder.template import parse_intake
from lib.initiative_requirements import Initiative

_TAG_START = re.compile(r"(?:^|(?<=[\s(;,]))(?P<kind>req|proof)\s*:", re.IGNORECASE)
_TAG_KEYWORD = re.compile(r"(?:\(\s*)?(?:req|proof)\s*:", re.IGNORECASE)
_LABEL_PREFIX = re.compile(r"[^\s,;():]+\s*:(?=[\s,;)]|$)")
_AC_PREFIX = re.compile(r"^(?:\*\*|__|`)?(ac-\d+)(?:\*\*|__|`)?\s*:\s*", re.IGNORECASE)


@dataclass(frozen=True)
class Claim:
    slice_id: str
    outcome_id: str
    proof_ids: tuple[str, ...] = ()
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "proof_ids", tuple(sorted(set(self.proof_ids))))


@dataclass(frozen=True)
class Deferral:
    outcome_id: str
    decision: str
    destination: str


@dataclass(frozen=True)
class CoverageReport:
    missing: tuple[str, ...] = ()
    downgraded: tuple[tuple[str, tuple[str, ...]], ...] = ()
    unassigned: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()
    invalid_deferrals: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not (
            self.missing
            or self.downgraded
            or self.unassigned
            or self.unknown
            or self.invalid_deferrals
        )


def _nonempty(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos


def _scan_unquoted_end(text: str, pos: int) -> int:
    depth = 0
    i = pos
    while i < len(text):
        ch = text[i]
        if ch.isspace() or ch in ",;":
            break
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
        i += 1
    return i


def _read_id_token(text: str, pos: int) -> tuple[str | None, int, bool]:
    if pos >= len(text) or text[pos] in ",;)":
        return None, pos, False
    if _TAG_KEYWORD.match(text, pos) or _LABEL_PREFIX.match(text, pos):
        return None, pos, False
    if text[pos] == "`":
        end = text.find("`", pos + 1)
        if end != -1 and "\n" not in text[pos + 1 : end] and "\r" not in text[pos + 1 : end]:
            after = end + 1
            if after == len(text) or text[after].isspace() or text[after] in ",;)":
                token = text[pos + 1 : end].strip()
                return (token or None), after, True
            if text[after] == "." and (
                after + 1 == len(text) or text[after + 1].isspace() or text[after + 1] in ";)"
            ):
                token = text[pos + 1 : end].strip()
                return (token or None), after + 1, True
            return None, _scan_unquoted_end(text, after), True
    end = _scan_unquoted_end(text, pos)
    raw = text[pos:end]
    if not raw:
        return None, pos, False
    if (
        raw.endswith(".")
        and not raw.endswith("..")
        and (end == len(text) or text[end].isspace() or text[end] in ";)")
    ):
        raw = raw[:-1]
    return (raw or None), end, True


def _parse_tags(text: str) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    req_ids: list[str] = []
    proof_ids: list[str] = []
    has_req = False
    cursor = 0
    while True:
        match = _TAG_START.search(text, cursor)
        if match is None:
            break
        kind = match.group("kind").lower()
        if kind == "req":
            has_req = True
        target = req_ids if kind == "req" else proof_ids
        pos = _skip_ws(text, match.end())
        token, pos, consumed = _read_id_token(text, pos)
        if consumed:
            if token:
                target.append(token)
            while True:
                comma_pos = _skip_ws(text, pos)
                if comma_pos >= len(text) or text[comma_pos] != ",":
                    break
                next_pos = _skip_ws(text, comma_pos + 1)
                token, after_token, next_consumed = _read_id_token(text, next_pos)
                if not next_consumed:
                    break
                if token:
                    target.append(token)
                pos = after_token
        cursor = pos
    return tuple(dict.fromkeys(req_ids)), tuple(dict.fromkeys(proof_ids)), has_req


def _extract_req_tags(criterion: str) -> tuple[list[tuple[tuple[str, ...], tuple[str, ...]]], str]:
    stack: list[int] = []
    spans: list[tuple[int, int, tuple[str, ...], tuple[str, ...]]] = []
    i = 0
    while i < len(criterion):
        ch = criterion[i]
        if ch == "`":
            end = criterion.find("`", i + 1)
            if end != -1 and "\n" not in criterion[i + 1 : end] and "\r" not in criterion[i + 1 : end]:
                i = end + 1
                continue
        elif ch == "(":
            stack.append(i)
        elif ch == ")" and stack:
            start = stack.pop()
            if not any(start < s_start and s_end < i + 1 for s_start, s_end, _, _ in spans):
                req_ids, local_proofs, has_req = _parse_tags(criterion[start + 1 : i])
                if has_req:
                    spans.append((start, i + 1, req_ids, local_proofs))
        i += 1
    spans.sort(key=lambda item: item[0])
    parts: list[str] = []
    last = 0
    tags: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for start, end, req_ids, local_proofs in spans:
        parts.append(criterion[last:start])
        parts.append(" ")
        last = end
        if req_ids:
            tags.append((req_ids, local_proofs))
    parts.append(criterion[last:])
    return tags, "".join(parts)


def claims_from_child(slice_id: str, body: str) -> tuple[Claim, ...]:
    """Parse explicit `(req: <id>[, <id>])` and optional `proof: <id>` tags from a child ticket body."""
    intake = parse_intake(body, ())
    claims: list[Claim] = []
    for position, criterion in enumerate(intake.criteria, start=1):
        tags, outside = _extract_req_tags(criterion)
        if not tags:
            continue
        _, shared_proofs, _ = _parse_tags(outside)
        prefix = _AC_PREFIX.match(criterion)
        label = prefix.group(1).lower() if prefix else f"ac-{position}"
        proofs_by_outcome: dict[str, list[str]] = {}
        for req_ids, local_proofs in tags:
            combined_proofs = (*local_proofs, *shared_proofs)
            for outcome_id in req_ids:
                proofs_by_outcome.setdefault(outcome_id, []).extend(combined_proofs)
        for outcome_id, proof_ids in proofs_by_outcome.items():
            claims.append(Claim(slice_id=slice_id, outcome_id=outcome_id, proof_ids=tuple(proof_ids), label=label))
    return tuple(claims)


def check_coverage(
    initiative: Initiative,
    claims: Iterable[Claim],
    deferrals: Iterable[Deferral] = (),
) -> CoverageReport:
    slices = {item.id for item in initiative.slices}
    outcomes = {item.id: item for item in initiative.outcomes}

    invalid_deferrals: set[str] = set()
    valid_deferrals: set[str] = set()
    for deferral in deferrals:
        if (
            deferral.outcome_id in outcomes
            and _nonempty(deferral.decision)
            and _nonempty(deferral.destination)
        ):
            valid_deferrals.add(deferral.outcome_id)
        else:
            invalid_deferrals.add(deferral.outcome_id)
    deferred = valid_deferrals - invalid_deferrals

    unknown: set[str] = set()
    claiming_slices: dict[str, set[str]] = {}
    claimed_proofs: dict[str, set[str]] = {}
    for claim in claims:
        known_slice = claim.slice_id in slices
        known_outcome = claim.outcome_id in outcomes
        if not known_slice:
            unknown.add(claim.slice_id)
        if not known_outcome:
            unknown.add(claim.outcome_id)
        if known_slice and known_outcome:
            claiming_slices.setdefault(claim.outcome_id, set()).add(claim.slice_id)
            claimed_proofs.setdefault(claim.outcome_id, set()).update(claim.proof_ids)

    missing: list[str] = []
    downgraded: list[tuple[str, tuple[str, ...]]] = []
    unassigned: list[str] = []
    for outcome_id in sorted(outcomes):
        if outcome_id in deferred:
            continue
        claimants = claiming_slices.get(outcome_id)
        if not claimants:
            missing.append(outcome_id)
            continue
        outcome = outcomes[outcome_id]
        if outcome.owner_id not in claimants:
            unassigned.append(outcome_id)
        dropped = tuple(sorted(set(outcome.proof_ids) - claimed_proofs.get(outcome_id, set())))
        if dropped:
            downgraded.append((outcome_id, dropped))

    return CoverageReport(
        missing=tuple(missing),
        downgraded=tuple(downgraded),
        unassigned=tuple(unassigned),
        unknown=tuple(sorted(unknown)),
        invalid_deferrals=tuple(sorted(invalid_deferrals)),
        deferred=tuple(sorted(deferred)),
    )
