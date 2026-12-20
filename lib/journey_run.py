"""Execute bounded journey challenge arms behind an explicitly selected local adapter (#7039).

Offline shadow rehearsal only: rejects foreign subjects, unisolated or unknown
adapters, missing resets, same-author verification and disallowed effects before
calling the adapter, enforces the challenge clock budget and releases every
opened session.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, Protocol

from lib.journey_case import JourneyCase, Subject, VerifierView
from lib.journey_challenge import Plan
from lib.project_identity import ProjectIdentityError, ProjectIdentityRegistry, normalize_repo, project_id

SAFE_EFFECTS: frozenset[str] = frozenset({"read", "local-write"})
_UNSET = object()

AttemptStatus = Literal["passed", "reset-unconfirmed", "unsafe-effect", "timeout"]
RejectionReason = Literal[
    "unknown-adapter",
    "foreign-subject",
    "missing-isolation",
    "missing-reset",
    "same-author",
    "unsafe-effect",
]


@dataclass(frozen=True)
class Effect:
    kind: str
    observed: str


class Session(Protocol):
    def reset(self) -> None: ...

    def read_state(self) -> Mapping[str, object]: ...

    def perform(self, step: str) -> Effect: ...

    def release(self) -> None: ...


class Adapter(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def isolated(self) -> bool: ...

    @property
    def effects(self) -> frozenset[str]: ...

    def open(self, subject: Subject, fixtures: frozenset[str]) -> Session: ...


@dataclass(frozen=True)
class Registry:
    _adapters: Mapping[str, Adapter] = field(repr=False)

    def __post_init__(self) -> None:
        entries: dict[str, Adapter] = {}
        for name, adapter in self._adapters.items():
            if not isinstance(name, str) or not name or name != name.strip():
                raise ValueError(f"invalid adapter name: {name!r}")
            if adapter.name != name:
                raise ValueError(f"adapter name {adapter.name!r} does not match key {name!r}")
            entries[name] = adapter
        object.__setattr__(self, "_adapters", MappingProxyType(entries))

    @classmethod
    def from_adapters(cls, adapters: Iterable[Adapter]) -> Registry:
        entries: dict[str, Adapter] = {}
        for adapter in adapters:
            name = adapter.name
            if not isinstance(name, str) or not name or name != name.strip():
                raise ValueError(f"invalid adapter name: {name!r}")
            if name in entries:
                raise ValueError(f"duplicate adapter name: {name!r}")
            entries[name] = adapter
        return cls(MappingProxyType(entries))

    def get(self, name: str) -> Adapter | None:
        if not isinstance(name, str) or not name:
            return None
        return self._adapters.get(name)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._adapters

    def __len__(self) -> int:
        return len(self._adapters)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))


@dataclass(frozen=True)
class RunRequest:
    case: JourneyCase
    view: VerifierView
    plan: Plan
    subject: Subject
    projects: ProjectIdentityRegistry
    adapter: str
    verifier: str
    author: str
    clock: Callable[[], float]


@dataclass(frozen=True)
class Attempt:
    arm: str
    steps: tuple[str, ...]
    effects: tuple[Effect, ...]
    elapsed_seconds: float
    status: AttemptStatus


@dataclass(frozen=True)
class RunResult:
    attempts: tuple[Attempt, ...]
    complete: bool
    rejected: RejectionReason | None = None
    rehearsal: Literal[True] = field(default=True, init=False)


def _allowed_effects(plan: Plan) -> frozenset[str]:
    return SAFE_EFFECTS if plan.challenge.writes else frozenset({"read"})


def _normalize_subject(subject: Subject) -> Subject | None:
    if not subject.base or not subject.head or subject.base == subject.head:
        return None
    try:
        repo = normalize_repo(subject.repo)
    except ProjectIdentityError:
        return None
    return Subject(repo, subject.base, subject.head)


def _snapshot(value: object) -> object:
    if isinstance(value, Mapping):
        return {k: _snapshot(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_snapshot(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_snapshot(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_snapshot(v) for v in value)
    return copy.deepcopy(value)


def _is_allowed_effect(effect: object, allowed: frozenset[str]) -> bool:
    return isinstance(effect, Effect) and isinstance(effect.kind, str) and effect.kind in allowed


def _preflight(
    request: RunRequest, registry: Registry, allowed: frozenset[str]
) -> tuple[Adapter, Subject] | RejectionReason:
    adapter = registry.get(request.adapter)
    if adapter is None:
        return "unknown-adapter"

    normalized_subject = _normalize_subject(request.subject)
    normalized_case_subject = _normalize_subject(request.case.subject)
    if (
        normalized_subject is None
        or normalized_case_subject is None
        or normalized_subject != normalized_case_subject
        or not request.case.case_id
        or request.view.case_ref != request.case.case_id
    ):
        return "foreign-subject"

    try:
        expected_project = project_id(request.case.project)
        owner = request.projects.resolve_project_id(normalized_subject.repo)
    except ProjectIdentityError:
        return "foreign-subject"
    if owner != expected_project:
        return "foreign-subject"

    if adapter.isolated is not True:
        return "missing-isolation"

    if not isinstance(request.plan.reset, str) or not request.plan.reset.strip():
        return "missing-reset"

    verifier = request.verifier.strip() if isinstance(request.verifier, str) else ""
    author = request.author.strip() if isinstance(request.author, str) else ""
    if not verifier or not author or verifier.casefold() == author.casefold():
        return "same-author"

    declared = adapter.effects
    if not isinstance(declared, frozenset) or any(
        not isinstance(kind, str) or kind not in allowed for kind in declared
    ):
        return "unsafe-effect"

    return adapter, normalized_case_subject


def _execute_session(
    session: Session,
    steps: tuple[str, ...],
    allowed: frozenset[str],
    clock: Callable[[], float],
    deadline: float,
    baseline: object,
) -> tuple[AttemptStatus, list[str], list[Effect], object, bool]:
    steps_done: list[str] = []
    effects_done: list[Effect] = []
    try:
        if not (clock() < deadline):
            return "timeout", steps_done, effects_done, baseline, True
        session.reset()
        if not (clock() < deadline):
            return "timeout", steps_done, effects_done, baseline, True
        state = _snapshot(session.read_state())
        now = clock()
        if now > deadline:
            return "timeout", steps_done, effects_done, baseline, True
        if baseline is _UNSET:
            baseline = state
        elif state != baseline:
            return "reset-unconfirmed", steps_done, effects_done, baseline, False

        for step_index, step in enumerate(steps):
            step_now = now if step_index == 0 else clock()
            if not (step_now < deadline):
                return "timeout", steps_done, effects_done, baseline, True
            effect = session.perform(step)
            steps_done.append(step)
            if isinstance(effect, Effect):
                effects_done.append(effect)
            if not _is_allowed_effect(effect, allowed):
                return "unsafe-effect", steps_done, effects_done, baseline, True
        return "passed", steps_done, effects_done, baseline, False
    except TimeoutError:
        return "timeout", steps_done, effects_done, baseline, True


def run(request: RunRequest, registry: Registry) -> RunResult:
    allowed = _allowed_effects(request.plan)
    checked = _preflight(request, registry, allowed)
    if isinstance(checked, str):
        return RunResult(attempts=(), complete=False, rejected=checked)

    adapter, subject = checked
    arms = request.plan.challenge.arms
    if not arms:
        return RunResult(attempts=(), complete=False)

    run_start = request.clock()
    deadline = run_start + request.plan.challenge.minutes * 60.0
    attempts: list[Attempt] = []
    baseline: object = _UNSET
    complete = True

    for index, arm in enumerate(arms):
        arm_start = run_start if index == 0 else request.clock()
        if not (arm_start < deadline):
            complete = False
            break

        try:
            session = adapter.open(subject, request.plan.challenge.fixtures)
        except TimeoutError:
            attempts.append(
                Attempt(
                    arm=arm.id,
                    steps=(),
                    effects=(),
                    elapsed_seconds=max(0.0, request.clock() - arm_start),
                    status="timeout",
                )
            )
            complete = False
            break

        release_timed_out = False
        try:
            arm_status, steps_done, effects_done, baseline, aborted = _execute_session(
                session, arm.steps, allowed, request.clock, deadline, baseline
            )
        finally:
            try:
                session.release()
            except TimeoutError:
                release_timed_out = True

        end_now = request.clock()
        if release_timed_out or end_now > deadline:
            aborted = True
            if arm_status == "passed":
                arm_status = "timeout"
        if arm_status != "passed" or aborted:
            complete = False

        attempts.append(
            Attempt(
                arm=arm.id,
                steps=tuple(steps_done),
                effects=tuple(effects_done),
                elapsed_seconds=max(0.0, end_now - arm_start),
                status=arm_status,
            )
        )

        if aborted:
            break

    return RunResult(attempts=tuple(attempts), complete=complete)
