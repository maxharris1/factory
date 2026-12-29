from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from lib.feeder.template import parse_intake
from lib.initiative_requirements import Initiative

_TAG_AT = re.compile(r"(?P<kind>req|proof)\s*:(?=[\s,;)]|$)", re.IGNORECASE)
_TAG_KEYWORD = re.compile(r"(?:\(\s*)?(?:req|proof)\s*:(?=[\s,;)]|$)", re.IGNORECASE)
_COMPACT_REQ_TOKEN = re.compile(r"req\s*:", re.IGNORECASE)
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


def _code_span_end(text: str, pos: int) -> tuple[int, int, int] | None:
    ticks = 0
    while pos + ticks < len(text) and text[pos + ticks] == "`":
        ticks += 1
    content_start = pos + ticks
    i = content_start
    while i < len(text):
        if text[i] in "\n\r":
            return None
        if text[i] == "`":
            run_start = i
            while i < len(text) and text[i] == "`":
                i += 1
            if i - run_start == ticks:
                return content_start, run_start, i
        else:
            i += 1
    return None


def _find_next_tag(text: str, pos: int) -> re.Match[str] | None:
    i = pos
    while i < len(text):
        if text[i] == "`":
            span = _code_span_end(text, i)
            if span is not None:
                i = span[2]
                continue
            while i < len(text) and text[i] == "`":
                i += 1
            continue
        if (i == 0 or text[i - 1].isspace() or text[i - 1] in "(;,") and text[i] in "rRpP":
            match = _TAG_AT.match(text, i)
            if match is not None:
                return match
        i += 1
    return None


def _read_id_token(text: str, pos: int) -> tuple[str | None, int, bool]:
    if pos >= len(text) or text[pos] in ",;)":
        return None, pos, False
    if text[pos] == "`":
        span = _code_span_end(text, pos)
        if span is not None:
            content_start, content_end, after = span
            if after == len(text) or text[after].isspace() or text[after] in ",;)":
                token = text[content_start:content_end].strip()
                return (token or None), after, True
            if text[after] == "." and (
                after + 1 == len(text) or text[after + 1].isspace() or text[after + 1] in ";)"
            ):
                token = text[content_start:content_end].strip()
                return (token or None), after + 1, True
            return None, _scan_unquoted_end(text, after), True
    if _TAG_KEYWORD.match(text, pos) or _LABEL_PREFIX.match(text, pos):
        return None, pos, False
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


def _is_proof_group_gap(gap: str) -> bool:
    return all(ch.isspace() or ch in ",;()" for ch in gap)


def _scan_tags(text: str) -> tuple[tuple[str, ...], tuple[str, ...], bool, bool]:
    req_ids: list[str] = []
    proof_ids: list[str] = []
    has_req = False
    pure_proof = True
    cursor = 0
    while True:
        match = _find_next_tag(text, cursor)
        if match is None:
            break
        if not _is_proof_group_gap(text[cursor : match.start()]):
            pure_proof = False
        kind = match.group("kind").lower()
        if kind == "req":
            has_req = True
            pure_proof = False
        target = req_ids if kind == "req" else proof_ids
        pos = _skip_ws(text, match.end())
        token, pos, consumed = _read_id_token(text, pos)
        if consumed:
            if token:
                target.append(token)
            else:
                pure_proof = False
            while True:
                comma_pos = _skip_ws(text, pos)
                if comma_pos >= len(text) or text[comma_pos] != ",":
                    break
                next_pos = _skip_ws(text, comma_pos + 1)
                token, after_token, next_consumed = _read_id_token(text, next_pos)
                if not next_consumed:
                    break
                if token:
                    if (
                        kind == "proof"
                        and text[next_pos] != "`"
                        and (token.startswith("(") or _COMPACT_REQ_TOKEN.match(token))
                    ):
                        pure_proof = False
                    target.append(token)
                else:
                    pure_proof = False
                pos = after_token
        else:
            pure_proof = False
        cursor = pos
    if not proof_ids or not _is_proof_group_gap(text[cursor:]):
        pure_proof = False
    return tuple(dict.fromkeys(req_ids)), tuple(dict.fromkeys(proof_ids)), has_req, pure_proof


def _extract_span_remainder(
    criterion: str,
    start: int,
    end: int,
    inner: list[tuple[int, int, list[tuple[tuple[str, ...], tuple[str, ...]]]]],
) -> tuple[str, list[tuple[tuple[str, ...], tuple[str, ...]]]]:
    inner.sort(key=lambda item: item[0])
    parts: list[str] = []
    last = start + 1
    inner_tags: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for s_start, s_end, s_tags in inner:
        parts.append(criterion[last:s_start])
        parts.append(" ")
        last = s_end
        inner_tags.extend(s_tags)
    parts.append(criterion[last:end])
    return "".join(parts), inner_tags


def _extract_req_tags(criterion: str) -> tuple[list[tuple[tuple[str, ...], tuple[str, ...]]], str]:
    stack: list[int] = []
    spans: list[tuple[int, int, list[tuple[tuple[str, ...], tuple[str, ...]]]]] = []
    i = 0
    while i < len(criterion):
        ch = criterion[i]
        if ch == "`":
            span = _code_span_end(criterion, i)
            if span is not None:
                i = span[2]
                continue
            while i < len(criterion) and criterion[i] == "`":
                i += 1
            continue
        if ch == "(":
            stack.append(i)
        elif ch == ")" and stack:
            start = stack.pop()
            inner = [item for item in spans if start < item[0] and item[1] < i + 1]
            if inner:
                remainder, inner_tags = _extract_span_remainder(criterion, start, i, inner)
                outer_reqs, outer_proofs, outer_has_req, outer_pure_proof = _scan_tags(remainder)
                if outer_proofs or outer_has_req:
                    spans = [item for item in spans if not (start < item[0] and item[1] < i + 1)]
                    if outer_has_req or outer_pure_proof:
                        scoped_tags: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
                            (req_ids, (*local_proofs, *outer_proofs))
                            for req_ids, local_proofs in inner_tags
                        ]
                        if outer_reqs:
                            scoped_tags.append((outer_reqs, outer_proofs))
                    else:
                        scoped_tags = inner_tags
                    spans.append((start, i + 1, scoped_tags))
            else:
                req_ids, local_proofs, has_req, pure_proof = _scan_tags(criterion[start + 1 : i])
                if has_req:
                    spans.append((start, i + 1, [(req_ids, local_proofs)] if req_ids else []))
                elif local_proofs and not pure_proof:
                    spans.append((start, i + 1, []))
        i += 1
    if stack:
        for unclosed_start in reversed(stack):
            inner = [item for item in spans if unclosed_start < item[0]]
            remainder, inner_tags = _extract_span_remainder(
                criterion, unclosed_start, len(criterion), inner
            )
            _, unclosed_proofs, unclosed_has_req, _ = _scan_tags(remainder)
            if unclosed_has_req or unclosed_proofs:
                spans = [item for item in spans if not (unclosed_start < item[0])]
                spans.append((unclosed_start, len(criterion), inner_tags))
    spans.sort(key=lambda item: item[0])
    parts: list[str] = []
    last = 0
    tags: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for start, end, span_tags in spans:
        parts.append(criterion[last:start])
        parts.append(" ")
        last = end
        tags.extend(span_tags)
    parts.append(criterion[last:])
    return tags, "".join(parts)


def claims_from_criteria(slice_id: str, criteria: Iterable[str]) -> tuple[Claim, ...]:
    """Parse explicit `(req: <id>[, <id>])` and optional `proof: <id>` tags from acceptance criteria."""
    claims: list[Claim] = []
    for position, criterion in enumerate(criteria, start=1):
        tags, outside = _extract_req_tags(criterion)
        if not tags:
            continue
        _, shared_proofs, _, _ = _scan_tags(outside)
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


def claims_from_child(slice_id: str, body: str) -> tuple[Claim, ...]:
    return claims_from_criteria(slice_id, parse_intake(body, ()).criteria)


def _partition_deferrals(
    known_outcomes: Collection[str], deferrals: Iterable[Deferral]
) -> tuple[set[str], set[str]]:
    valid: set[str] = set()
    invalid: set[str] = set()
    for deferral in deferrals:
        if (
            deferral.outcome_id in known_outcomes
            and _nonempty(deferral.decision)
            and _nonempty(deferral.destination)
        ):
            valid.add(deferral.outcome_id)
        else:
            invalid.add(deferral.outcome_id)
    return valid - invalid, invalid


def check_coverage(
    initiative: Initiative,
    claims: Iterable[Claim],
    deferrals: Iterable[Deferral] = (),
) -> CoverageReport:
    slices = {item.id for item in initiative.slices}
    outcomes = {item.id: item for item in initiative.outcomes}

    deferred, invalid_deferrals = _partition_deferrals(outcomes, deferrals)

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


def _proofs_by_outcome(claims: Iterable[Claim]) -> dict[str, set[str]]:
    proofs: dict[str, set[str]] = {}
    for claim in claims:
        proofs.setdefault(claim.outcome_id, set()).update(claim.proof_ids)
    return proofs


def check_split_claims(
    required: Iterable[Claim],
    carried: Iterable[Claim],
    deferrals: Iterable[Deferral] = (),
) -> CoverageReport:
    required_proofs = _proofs_by_outcome(required)
    carried_proofs = _proofs_by_outcome(carried)
    deferred, invalid_deferrals = _partition_deferrals(required_proofs, deferrals)

    missing: list[str] = []
    downgraded: list[tuple[str, tuple[str, ...]]] = []
    for outcome_id in sorted(required_proofs.keys() - deferred):
        if outcome_id not in carried_proofs:
            missing.append(outcome_id)
        elif dropped := required_proofs[outcome_id] - carried_proofs[outcome_id]:
            downgraded.append((outcome_id, tuple(sorted(dropped))))

    return CoverageReport(
        missing=tuple(missing),
        downgraded=tuple(downgraded),
        unknown=tuple(sorted(carried_proofs.keys() - required_proofs.keys())),
        invalid_deferrals=tuple(sorted(invalid_deferrals)),
        deferred=tuple(sorted(deferred)),
    )
