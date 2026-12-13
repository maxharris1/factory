"""Approved ticket intent, frozen as a versioned record (#4879).

A pure function of the criteria evidence (lib/evidence/criteria.py) and what
the caller read beside it: the ticket's exclusions and the author decisions
answered on it. The snapshot keeps which source drove it (issue, brief or
PR), so a later job knows whether a listed issue won over a quoted ticket.

Each requirement has a stable id, `req-<hash>` of its outcome text with the
prose's case, whitespace, emphasis and trailing punctuation dropped but each
code span's content (spaces included, as CommonMark reads it) and each
intraword `_` kept, beside the ticket-local `ac-<n>` the proof uses. Reordering or reformatting the criteria keeps every
id; editing an outcome gives it a new id. A repeated outcome gets `-2`, `-3`.
Its owner is `qa` when the evidence lists it under QA criteria, else `review`.

Decisions resolve without guessing from time order. A decision whose author is
not one of `authorities` is `missing-authority` and supersedes nothing. A
decision some authorised decision names in `supersedes` is `superseded`, kept
with its author, URL and `superseded_by`. Among the rest, a question with more
than one distinct answer marks each of them `conflict`; otherwise `accepted`.

The revision hashes the requirements' ids and owners, the exclusions, and the
accepted and conflicting answers, so it moves exactly when the intent does.

read_record reads a `to_record` dict, or a legacy record: the
`asdict(CriteriaEvidence)` a job's detail holds under evidence `criteria`.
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

_CODE = re.compile(r"(`+)(.+?)\1", re.DOTALL)
_EMPHASIS = re.compile(r"(?<!\w)[*_~`]+|[*_~`]+(?!\w)")
_SPACE = re.compile(r"\s+")
_TRAILING = re.compile(r"[\s.!?;:,]+$")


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


def _key(text: str) -> str:
    parts = []
    end = 0
    for code in _CODE.finditer(text):
        parts += [_prose(text[end : code.start()]), _code(code[2])]
        end = code.end()
    parts.append(_TRAILING.sub("", _prose(text[end:])))
    parts[0] = parts[0].lstrip()
    return "".join(parts)


def _code(content: str) -> str:
    content = content.replace("\r\n", " ").replace("\n", " ")
    if content.startswith(" ") and content.endswith(" ") and content.strip(" "):
        return content[1:-1]
    return content


def _prose(text: str) -> str:
    return _SPACE.sub(" ", _EMPHASIS.sub("", text)).casefold()


def _requirements(criteria: Iterable[tuple[str, str, Owner]]) -> tuple[Requirement, ...]:
    seen: Counter[str] = Counter()
    requirements = []
    for ac, text, owner in criteria:
        digest = hashlib.sha256(_key(text).encode()).hexdigest()[:12]
        seen[digest] += 1
        suffix = f"-{seen[digest]}" if seen[digest] > 1 else ""
        requirements.append(Requirement(f"req-{digest}{suffix}", ac, text.strip(), owner))
    return tuple(requirements)


def _rule(decisions: Sequence[Decision], authorities: frozenset[str]) -> tuple[Ruling, ...]:
    authorised = [d for d in decisions if d.author in authorities]
    superseded_by = {old: d.id for d in reversed(authorised) for old in d.supersedes}
    answers: defaultdict[str, set[str]] = defaultdict(set)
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
    revision = hashlib.sha256(json.dumps(intent, separators=(",", ":")).encode()).hexdigest()[:16]
    return IntentSnapshot(issue_key, issue_url, source, source_url, requirements, exclusions, rulings, revision)
