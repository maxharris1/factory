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

from lib.intent_snapshot import IntentSnapshot
from lib.project_identity import normalize_repo, project_id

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


def _subject(subject: Subject) -> Subject:
    if not (_SHA.fullmatch(subject.base) and _SHA.fullmatch(subject.head)) or subject.base == subject.head:
        raise CaseError("subject needs an exact head and its immediate base")
    return Subject(normalize_repo(subject.repo), subject.base, subject.head)


def freeze_case(nodes: Sequence[Node], journey: Journey, subject: Subject) -> JourneyCase:
    root = _root(nodes)
    intent = root.intent
    if any(ruling.status == "conflict" for ruling in intent.decisions):
        raise CaseError("intent has conflicting decisions")
    requirement = next((r for r in intent.requirements if r.id == journey.requirement), None)
    if requirement is None:
        raise CaseError(f"intent does not state {journey.requirement}")
    sources = [(requirement.id, requirement.outcome)] + [
        (ruling.decision.id, ruling.decision.answer) for ruling in intent.decisions if ruling.status == "accepted"
    ]
    steps = {}
    for step in _STEPS:
        quote = getattr(journey, step)
        source = next((key for key, text in sources if quote.strip() and _fold(quote) in _fold(text)), None)
        if source is None:
            raise CaseError(f"source is silent on {step}")
        steps[step] = Binding(quote.strip(), source)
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
        subject=_subject(subject),
        carriers=tuple(Carrier(*c) for c in carriers),
    )
    return replace(case, case_id=_case_id(case))


def _case_id(case: JourneyCase) -> str:
    record = asdict(case)
    del record["case_id"]
    return "jc-" + _digest(record)[:24]


def to_record(case: JourneyCase) -> dict[str, object]:
    return {"version": VERSION, **asdict(case)}


def read_record(record: Mapping[str, object], *, intent: IntentSnapshot, subject: Subject) -> JourneyCase:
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
    if (intent.issue_key, intent.revision) != (case.parent, case.revision):
        raise CaseError(f"intent changed: case binds {case.parent}@{case.revision}")
    if _subject(subject) != case.subject:
        raise CaseError("subject changed")
    return case


def blind(case: JourneyCase, environment: Environment, claims: Claims) -> tuple[VerifierView, Provenance]:
    simulated = set(environment.simulated)
    if unrunnable := set(case.dependencies) - set(environment.permitted) - simulated:
        raise CaseError(f"environment lacks dependencies {sorted(unrunnable)}")
    obligations = (
        Obligation("end", case.end.text),
        Obligation("effect", case.effect.text),
        Obligation("base", "No adverse outcome the base does not also show."),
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
