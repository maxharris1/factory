"""Freeze approved criteria, exclusions and author decisions into a versioned record.

Requirement IDs follow outcomes across ticket renumbering. The revision also
covers owners, exclusions and active decisions. Superseded and unauthorized
decisions remain available for provenance.

Simple prose permits emphasis, sentence capitalization and code fences around
words. A single separator may have paired padding inside its fences (#5042).
Other expressions use the entire source text as their key.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from lib.evidence.criteria import CriteriaEvidence

VERSION = 1

Owner = Literal["review", "qa"]
Status = Literal["accepted", "superseded", "conflict", "missing-authority"]

_Key = tuple[str, ...]
_SIMPLE_WORD = re.compile(
    r"(?:"
    r"(?P<fence>`+)(?:(?P<code>\w+|[^\w\s`])| (?P<separator>[^\w\s`]) )(?P=fence)"
    r"|(?P<em>\*\*?|__?)(?P<emphasized>\w+)(?P=em)"
    r"|(?P<plain>\w+)"
    r")(?:\s+|[.!?]?\Z)"
)


@dataclass(frozen=True)
class Requirement:
    id: str
    ac: str
    outcome: str
    owner: Owner


@dataclass(frozen=True)
class Decision:
    id: str
    question: str
    answer: str
    author: str | None
    url: str | None
    supersedes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Ruling:
    decision: Decision
    status: Status
    superseded_by: str | None = None


@dataclass(frozen=True)
class IntentSnapshot:
    issue_key: str
    issue_url: str | None
    source: str
    source_url: str | None
    requirements: tuple[Requirement, ...]
    exclusions: tuple[str, ...]
    decisions: tuple[Ruling, ...]
    revision: str


def freeze(
    evidence: CriteriaEvidence,
    *,
    exclusions: Sequence[str] = (),
    decisions: Sequence[Decision] = (),
    authorities: Collection[str] = frozenset(),
) -> IntentSnapshot:
    qa = frozenset(evidence.qa_criteria or ())
    return _snapshot(
        evidence.issue_key,
        evidence.issue_url,
        evidence.source,
        evidence.source_url,
        _requirements((c.id, c.text, "qa" if c.id in qa else "review") for c in evidence.criteria),
        tuple(exclusions),
        _rule(decisions, frozenset(authorities)),
    )


def to_record(snapshot: IntentSnapshot) -> dict[str, object]:
    return {"version": VERSION, **asdict(snapshot)}


def read_record(record: Mapping[str, object]) -> IntentSnapshot:
    version = record.get("version")
    if version is None:
        qa = frozenset(record.get("qa_criteria") or ())
        return _snapshot(
            str(record["issue_key"]),
            record.get("issue_url"),
            str(record["source"]),
            record.get("source_url"),
            _requirements(
                (c["id"], c["text"], "qa" if c["id"] in qa else "review") for c in record["criteria"]
            ),
            (),
            (),
        )
    if version != VERSION:
        raise ValueError(f"intent snapshot record has version {version}; this reader knows {VERSION}")
    return _snapshot(
        str(record["issue_key"]),
        record.get("issue_url"),
        str(record["source"]),
        record.get("source_url"),
        tuple(Requirement(**req) for req in record["requirements"]),
        tuple(record["exclusions"]),
        tuple(
            Ruling(
                Decision(**{**r["decision"], "supersedes": tuple(r["decision"]["supersedes"])}),
                r["status"],
                r["superseded_by"],
            )
            for r in record["decisions"]
        ),
    )


def _key(text: str) -> _Key:
    words = []
    prose = text.strip()
    pos = 0
    while pos < len(prose):
        match = _SIMPLE_WORD.match(prose, pos)
        if match is None:
            return ("raw", text)
        if match["fence"]:
            words.append(match["code"] or match["separator"])
        else:
            word = match["emphasized"] or match["plain"]
            if not words and word.isalpha() and word.istitle():
                word = word.lower()
            words.append(word)
        pos = match.end()
    return ("words", *words)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def _requirements(criteria: Iterable[tuple[str, str, Owner]]) -> tuple[Requirement, ...]:
    seen: Counter[str] = Counter()
    requirements = []
    for ac, text, owner in criteria:
        digest = _digest(_key(text))[:12]
        seen[digest] += 1
        suffix = f"-{seen[digest]}" if seen[digest] > 1 else ""
        requirements.append(Requirement(f"req-{digest}{suffix}", ac, text.strip(), owner))
    return tuple(requirements)


def _rule(decisions: Sequence[Decision], authorities: frozenset[str]) -> tuple[Ruling, ...]:
    authorised = [d for d in decisions if d.author in authorities]
    superseded_by = {old: d.id for d in reversed(authorised) for old in d.supersedes}
    answers: defaultdict[_Key, set[_Key]] = defaultdict(set)
    for d in authorised:
        if d.id not in superseded_by:
            answers[_key(d.question)].add(_key(d.answer))
    rulings = []
    for d in decisions:
        if d.author not in authorities:
            rulings.append(Ruling(d, "missing-authority"))
        elif d.id in superseded_by:
            rulings.append(Ruling(d, "superseded", superseded_by[d.id]))
        else:
            rulings.append(Ruling(d, "conflict" if len(answers[_key(d.question)]) > 1 else "accepted"))
    return tuple(rulings)


def _snapshot(
    issue_key: str,
    issue_url: str | None,
    source: str,
    source_url: str | None,
    requirements: tuple[Requirement, ...],
    exclusions: tuple[str, ...],
    rulings: tuple[Ruling, ...],
) -> IntentSnapshot:
    intent = {
        "requirements": sorted((r.id, r.owner) for r in requirements),
        "exclusions": sorted(_key(text) for text in exclusions),
        "answers": sorted(
            (_key(r.decision.question), _key(r.decision.answer), r.status)
            for r in rulings
            if r.status in ("accepted", "conflict")
        ),
    }
    revision = _digest(intent)[:16]
    return IntentSnapshot(issue_key, issue_url, source, source_url, requirements, exclusions, rulings, revision)
