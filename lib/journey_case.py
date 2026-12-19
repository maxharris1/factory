"""Freeze a user's original journey into a versioned case an independent verifier can run blind.

A case binds one project, the parent intent revision and one journey on an
exact integrated subject. Every journey field quotes the approved intent or an
accepted clarification, so a silent source yields no case. The verifier view
keeps only the task, environment, fixtures, obligations, safety limits and an
opaque reference; builder, review and QA claims stay in the provenance.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Literal

from lib import intent_snapshot
from lib.intent_snapshot import IntentSnapshot, Requirement
from lib.project_identity import ProjectIdentityError, ProjectIdentityRegistry, normalize_repo, project_id

VERSION = 1
PURPOSE = "independent-journey-verification"
SAFETY = (
    "Outbound network is blocked.",
    "Use only synthetic or explicitly supplied local fixtures.",
    "No live job, tracker, provider, payment, mail, secret or production data.",
    "A rehearsal earns no production credit.",
    "A simulated dependency can support acceptance, never actual delivery.",
)

Claim = Literal["accepted", "delivered"]
_SHA = re.compile(r"[0-9a-f]{40}")
_STEPS = ("actor", "start", "end", "effect")
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)|;")
_CLAUSE_END = re.compile(r",|\b(?:and|then)\b")
_LEAD = frozenset({"a", "an", "the", "is", "are", "was", "were", "gets", "get"})
_NEGATION = re.compile(
    r"\b(?:no|not|never|none|nothing|nobody|neither|nor|without|cannot|false|untrue|wrong|incorrect|\w+n[’']t)\b"
)
_QUOTE_MARK = re.compile(r"[\"“”«»‘]|[’'](?!\w)")


class CaseError(ValueError):
    pass


@dataclass(frozen=True)
class Node:
    project: str
    intent: IntentSnapshot
    parent: str | None = None
    parent_revision: str | None = None


@dataclass(frozen=True)
class Journey:
    requirement: str
    actor: str
    start: str
    end: str
    effect: str
    dependencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class Subject:
    repo: str
    base: str
    head: str


@dataclass(frozen=True)
class Binding:
    text: str
    source: str


@dataclass(frozen=True)
class Carrier:
    issue_key: str
    ac: str


@dataclass(frozen=True)
class JourneyCase:
    case_id: str
    project: str
    parent: str
    revision: str
    requirement: str
    outcome: str
    actor: Binding
    start: Binding
    end: Binding
    effect: Binding
    exclusions: tuple[str, ...]
    dependencies: tuple[str, ...]
    subject: Subject
    carriers: tuple[Carrier, ...]


@dataclass(frozen=True)
class Environment:
    permitted: tuple[str, ...]
    simulated: tuple[str, ...] = ()
    fixtures: tuple[str, ...] = ()


@dataclass(frozen=True)
class Obligation:
    id: str
    observe: str
    dependency: str | None = None
    simulated: bool = False


@dataclass(frozen=True)
class Task:
    outcome: str
    actor: str
    start: str
    end: str
    effect: str
    exclusions: tuple[str, ...]


@dataclass(frozen=True)
class VerifierView:
    case_ref: str
    task: Task
    environment: Environment
    obligations: tuple[Obligation, ...]
    safety: tuple[str, ...] = SAFETY
    purpose: str = PURPOSE
    version: int = VERSION


@dataclass(frozen=True)
class Claims:
    builder_answers: tuple[str, ...] = ()
    diff_commentary: tuple[str, ...] = ()
    review_verdicts: tuple[str, ...] = ()
    prior_qa: tuple[str, ...] = ()
    model: str | None = None
    expected_fault: str | None = None


@dataclass(frozen=True)
class Provenance:
    case_id: str
    view_digest: str
    claims: Claims = field(default_factory=Claims)


@dataclass(frozen=True)
class Evidence:
    obligation: str
    simulated: bool
    claim: Claim


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _fold(text: str) -> str:
    return " ".join(text.split()).casefold()


def _root(nodes: Sequence[Node]) -> Node:
    if not nodes:
        raise CaseError("missing intent")
    by_key: dict[str, Node] = {}
    for node in nodes:
        if node.intent.issue_key in by_key:
            raise CaseError(f"ambiguous parent: {node.intent.issue_key} appears twice")
        by_key[node.intent.issue_key] = node
    roots = [node for node in nodes if node.parent is None]
    if len(roots) != 1:
        raise CaseError(f"ambiguous parent: {len(roots)} roots")
    projects = {project_id(node.project) for node in nodes}
    if len(projects) > 1:
        raise CaseError(f"mixed project: {sorted(projects)}")
    for node in nodes:
        if not _complete(node.intent):
            raise CaseError(f"partial revision: {node.intent.issue_key} does not carry its full revision")
    for node in nodes:
        if node.parent is None:
            continue
        parent = by_key.get(node.parent)
        if parent is None:
            raise CaseError(f"ambiguous parent: {node.intent.issue_key} names unknown {node.parent}")
        if node.parent_revision != parent.intent.revision:
            raise CaseError(f"partial revision: {node.intent.issue_key} split from {node.parent_revision}")
    reached = {roots[0].intent.issue_key}
    pending = [node for node in nodes if node.parent is not None]
    while pending:
        linked = [node for node in pending if node.parent in reached]
        if not linked:
            raise CaseError("ambiguous parent: children do not descend from the root")
        reached.update(node.intent.issue_key for node in linked)
        pending = [node for node in pending if node not in linked]
    return roots[0]


def _complete(intent: IntentSnapshot) -> bool:
    return intent_snapshot.read_record(intent_snapshot.to_record(intent)).revision == intent.revision


def _subject(subject: Subject) -> Subject:
    if not (_SHA.fullmatch(subject.base) and _SHA.fullmatch(subject.head)) or subject.base == subject.head:
        raise CaseError("subject needs an exact head and its immediate base")
    return Subject(normalize_repo(subject.repo), subject.base, subject.head)


def _phrase(quote: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(_fold(quote))}(?!\w)")


def _quote(step: str, quotes: Mapping[str, str], sources: Sequence[tuple[str, str]]) -> Binding:
    quote = quotes[step]
    pattern = _phrase(quote)
    others = [_phrase(q) for s, q in quotes.items() if s != step and q.strip()]
    bound = None
    for key, text in sources:
        for sentence in _SENTENCE_END.split(_fold(text)) if quote.strip() else ():
            spans = [m.span() for other in others for m in other.finditer(sentence)]
            for match in pattern.finditer(sentence):
                start, end = match.span()
                if any(s <= start and end <= e and e - s > end - start for s, e in spans):
                    continue
                if _NEGATION.search(f"{sentence[:start]} {sentence[end:]}"):
                    raise CaseError(f"ambiguous binding for {step}: {key} negates {quote.strip()!r}")
                lead = _CLAUSE_END.split(sentence[:start])[-1]
                if _QUOTE_MARK.search(f"{lead}{sentence[end : end + 2]}"):
                    raise CaseError(f"ambiguous binding for {step}: {key} quotes {quote.strip()!r} without asserting it")
                for other in others:
                    lead = other.sub(" ", lead)
                if set(re.findall(r"\w+", lead)) - _LEAD:
                    raise CaseError(f"ambiguous binding for {step}: {key} wraps {quote.strip()!r} in {lead.strip()!r}")
                bound = bound or Binding(quote.strip(), key)
    if bound is None:
        raise CaseError(f"source is silent on {step}")
    return bound


def _bind(
    intent: IntentSnapshot, requirement_id: str, quotes: Mapping[str, str]
) -> tuple[Requirement, dict[str, Binding]]:
    if any(ruling.status == "conflict" for ruling in intent.decisions):
        raise CaseError("intent has conflicting decisions")
    requirement = next((r for r in intent.requirements if r.id == requirement_id), None)
    if requirement is None:
        raise CaseError(f"intent does not state {requirement_id}")
    sources = [(requirement.id, requirement.outcome)] + [
        (ruling.decision.id, ruling.decision.answer) for ruling in intent.decisions if ruling.status == "accepted"
    ]
    return requirement, {step: _quote(step, quotes, sources) for step in _STEPS}


def freeze_case(
    nodes: Sequence[Node], journey: Journey, subject: Subject, projects: ProjectIdentityRegistry
) -> JourneyCase:
    root = _root(nodes)
    intent = root.intent
    subject = _subject(subject)
    _owned(subject, root.project, projects)
    requirement, steps = _bind(intent, journey.requirement, {step: getattr(journey, step) for step in _STEPS})
    carriers = sorted(
        (node.intent.issue_key, r.ac)
        for node in nodes
        if node is not root
        for r in node.intent.requirements
        if r.id == requirement.id
    )
    case = JourneyCase(
        case_id="",
        project=root.project,
        parent=intent.issue_key,
        revision=intent.revision,
        requirement=requirement.id,
        outcome=requirement.outcome,
        **steps,
        exclusions=tuple(intent.exclusions),
        dependencies=tuple(sorted(set(journey.dependencies))),
        subject=subject,
        carriers=tuple(Carrier(*c) for c in carriers),
    )
    return replace(case, case_id=_case_id(case))


def _owned(subject: Subject, project: str, projects: ProjectIdentityRegistry) -> None:
    try:
        owner = projects.resolve_project_id(subject.repo)
    except ProjectIdentityError as exc:
        raise CaseError(f"mixed project: {exc}") from exc
    if owner != project_id(project):
        raise CaseError(f"mixed project: {subject.repo} belongs to {owner}, not {project}")


def _case_id(case: JourneyCase) -> str:
    record = asdict(case)
    del record["case_id"]
    return "jc-" + _digest(record)[:24]


def to_record(case: JourneyCase) -> dict[str, object]:
    return {"version": VERSION, **asdict(case)}


def read_record(
    record: Mapping[str, object], *, intent: IntentSnapshot, subject: Subject, projects: ProjectIdentityRegistry
) -> JourneyCase:
    if record.get("version") != VERSION:
        raise CaseError(f"journey case record has version {record.get('version')}; this reader knows {VERSION}")
    case = JourneyCase(
        case_id=str(record["case_id"]),
        project=str(record["project"]),
        parent=str(record["parent"]),
        revision=str(record["revision"]),
        requirement=str(record["requirement"]),
        outcome=str(record["outcome"]),
        **{step: Binding(**record[step]) for step in _STEPS},
        exclusions=tuple(record["exclusions"]),
        dependencies=tuple(record["dependencies"]),
        subject=Subject(**record["subject"]),
        carriers=tuple(Carrier(**c) for c in record["carriers"]),
    )
    if case.case_id != _case_id(case):
        raise CaseError("journey case record changed")
    if (intent.issue_key, intent.revision) != (case.parent, case.revision) or not _complete(intent):
        raise CaseError(f"intent changed: case binds {case.parent}@{case.revision}")
    if _subject(subject) != case.subject:
        raise CaseError("subject changed")
    _owned(case.subject, case.project, projects)
    bound = {step: getattr(case, step) for step in _STEPS}
    try:
        requirement, steps = _bind(intent, case.requirement, {step: b.text for step, b in bound.items()})
    except CaseError as exc:
        raise CaseError(f"intent changed: {exc}") from exc
    if (requirement.outcome, tuple(intent.exclusions), steps) != (case.outcome, case.exclusions, bound):
        raise CaseError(f"intent changed: {case.parent}@{case.revision} no longer states this journey")
    return case


def blind(case: JourneyCase, environment: Environment, claims: Claims) -> tuple[VerifierView, Provenance]:
    simulated = set(environment.simulated)
    if unrunnable := set(case.dependencies) - set(environment.permitted) - simulated:
        raise CaseError(f"environment lacks dependencies {sorted(unrunnable)}")
    rehearsed = bool(simulated) or not case.dependencies
    obligations = (
        Obligation("end", case.end.text, simulated=rehearsed),
        Obligation("effect", case.effect.text, simulated=rehearsed),
        Obligation("base", "No adverse outcome the base does not also show.", simulated=rehearsed),
        *(Obligation(f"dependency:{dep}", dep, dep, dep in simulated) for dep in case.dependencies),
    )
    view = VerifierView(
        case_ref=case.case_id,
        task=Task(
            case.outcome, case.actor.text, case.start.text, case.end.text, case.effect.text, case.exclusions
        ),
        environment=Environment(
            tuple(sorted(environment.permitted)), tuple(sorted(simulated)), tuple(sorted(environment.fixtures))
        ),
        obligations=obligations,
    )
    return view, Provenance(case.case_id, _digest(asdict(view)), claims)


def credits(view: VerifierView, evidence: Evidence) -> bool:
    obligation = next((o for o in view.obligations if o.id == evidence.obligation), None)
    if obligation is None:
        return False
    return evidence.claim == "accepted" or not (evidence.simulated or obligation.simulated)
