"""Execute bounded journey challenge arms behind an explicitly selected local adapter (#7039, #7040).

Offline shadow rehearsal only: rejects foreign subjects, changed intent,
unisolated or unknown adapters, missing resets, same-author verification and
disallowed effects before calling the adapter, binds every attempt with
readback-verified receipts and state snapshots, preserves failed attempts across
bounded retries and releases every opened session.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, Protocol

from lib import intent_snapshot
from lib.evidence import receipt as evidence_receipt
from lib.evidence.receipt import EvidenceReceipt
from lib.intent_snapshot import IntentSnapshot
from lib.journey_case import Environment, JourneyCase, Obligation, Subject, Task, VerifierView
from lib.journey_challenge import Arm, Plan
from lib.project_identity import ProjectIdentityError, ProjectIdentityRegistry, normalize_repo, project_id
from lib.redact import redact

SAFE_EFFECTS: frozenset[str] = frozenset({"read", "local-write"})
ATTEMPTS_PER_ARM = 2
_UNSET = object()
_QUERY_PARAM = re.compile(r"[?&]\S*=")
_RAW_PATH = re.compile(
    r"(?<=([\"'`]))(?i:/(?:Users|home|root|tmp|var|private|etc|srv|opt|mnt|Volumes)/|~/|[A-Za-z]:[\\/])[^\r\n\"'`]*(?=\1)"
    r"|(?i:/(?:Users|home|root|tmp|var|private|etc|srv|opt|mnt|Volumes)(?:/[^\s'\"`<>)\],;]*|(?=$|[\s'\"`<>)\],;])))"
    r"|(?<![A-Za-z0-9_.:/])/(?:[A-Za-z0-9._-]+/)+[^\s'\"`<>)\],;]*"
    r"|~/[^\s'\"`<>)\],;]*"
    r"|(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'\"`<>)\],;]*"
)

AttemptStatus = Literal["passed", "reset-unconfirmed", "unsafe-effect", "timeout", "unavailable"]
AttemptRole = Literal["subject", "base"]
AttemptPhase = Literal["control", "challenge", "reproduction", "base"]
PersistedStatus = Literal["held", "broken", "unproven"]
RejectionReason = Literal[
    "unknown-adapter",
    "foreign-subject",
    "intent-changed",
    "missing-isolation",
    "missing-reset",
    "same-author",
    "unsafe-effect",
]


class Unavailable(Exception):
    def __init__(self, dependency: str, detail: str = "") -> None:
        if not isinstance(dependency, str) or not dependency.strip():
            raise ValueError("unavailable dependency must be a nonempty string")
        self.dependency = dependency.strip()
        super().__init__(detail or self.dependency)


@dataclass(frozen=True)
class Effect:
    kind: str
    observed: str
    artifact: bytes | None = None
    failed: bool = False


class ArtifactStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...

    def fetch(self, key: str) -> bytes | None: ...


@dataclass(frozen=True)
class Artifact:
    receipt: EvidenceReceipt
    status: evidence_receipt.Status


@dataclass(frozen=True)
class RunEnvironment:
    adapter: str
    permitted: tuple[str, ...]
    simulated: tuple[str, ...] = ()
    fixtures: tuple[str, ...] = ()


@dataclass(frozen=True)
class Target:
    repo: str
    revision: str


@dataclass(frozen=True)
class BlindedArm:
    ref: str
    steps: tuple[str, ...]
    oracle: tuple[str, ...]


@dataclass(frozen=True)
class VerifierBrief:
    case_ref: str
    purpose: str
    task: Task
    environment: Environment
    obligations: tuple[Obligation, ...]
    safety: tuple[str, ...]
    arm: BlindedArm


def _build_verifier_brief(view: VerifierView, arm: Arm, session_seq: int) -> VerifierBrief:
    return VerifierBrief(
        case_ref=view.case_ref,
        purpose=view.purpose,
        task=view.task,
        environment=view.environment,
        obligations=view.obligations,
        safety=view.safety,
        arm=BlindedArm(f"arm-{session_seq}", arm.steps, arm.oracle),
    )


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

    def open(self, target: Target, fixtures: frozenset[str], brief: VerifierBrief) -> Session: ...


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
    snapshot: IntentSnapshot
    store: ArtifactStore
    now: Callable[[], int]


@dataclass(frozen=True)
class Attempt:
    arm: str
    index: int
    steps: tuple[str, ...]
    effects: tuple[Effect, ...]
    elapsed_seconds: float
    status: AttemptStatus
    revision: str
    intent_revision: str
    environment: RunEnvironment
    before: Mapping[str, object] | None
    after: Mapping[str, object] | None
    artifacts: tuple[Artifact, ...] = ()
    unavailable: tuple[str, ...] = ()
    persisted: PersistedStatus | None = None
    role: AttemptRole = "subject"
    phase: AttemptPhase = "challenge"
    material_failure: bool = False


@dataclass(frozen=True)
class RunResult:
    attempts: tuple[Attempt, ...]
    complete: bool
    rejected: RejectionReason | None = None
    first_failure: Attempt | None = None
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


def _freeze_value(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_freeze_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_freeze_value(v) for v in value)
    return value


def _snapshot_state(value: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError("session state must be a mapping")
    return {k: _snapshot(v) for k, v in value.items()}


def _is_allowed_effect(effect: object, allowed: frozenset[str]) -> bool:
    return isinstance(effect, Effect) and isinstance(effect.kind, str) and effect.kind in allowed


def _snapshot_complete(snapshot: IntentSnapshot) -> bool:
    try:
        return intent_snapshot.read_record(intent_snapshot.to_record(snapshot)).revision == snapshot.revision
    except (KeyError, TypeError, ValueError):
        return False


def _is_valid_summary(value: str) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and value.isprintable()
        and "//" not in value
        and _QUERY_PARAM.search(value) is None
        and redact(value) == value
    )


def _mask_observation(observed: str) -> str:
    if not isinstance(observed, str):
        return "[masked]"
    cleaned = _RAW_PATH.sub("[redacted-path]", redact(observed))
    cleaned = " ".join(cleaned.splitlines()).strip()
    return cleaned if _is_valid_summary(cleaned) else "[masked]"


def _capture_artifact(
    *,
    request: RunRequest,
    subject: Subject,
    adapter_name: str,
    arm_index: int,
    attempt_index: int,
    step_index: int,
    observed: str,
    data: bytes,
) -> Artifact:
    if not isinstance(data, bytes):
        raise TypeError("effect artifact must be bytes")
    sha256 = hashlib.sha256(data).hexdigest()
    key_seed = json.dumps(
        [request.case.case_id, subject.head, arm_index, attempt_index, step_index, sha256],
        separators=(",", ":"),
    ).encode("utf-8")
    object_key = f"journey-run/{hashlib.sha256(key_seed).hexdigest()[:32]}"
    receipt = EvidenceReceipt(
        issue_key=request.case.parent,
        intent_revision=request.case.revision,
        requirement_id=request.case.requirement,
        tested_head=subject.head,
        claim=f"attempt {attempt_index} step {step_index}",
        observation=_mask_observation(observed),
        environment=adapter_name if _is_valid_summary(adapter_name) else _mask_observation(adapter_name),
        kind="test-result",
        object_key=object_key,
        sha256=sha256,
        expires_at=None,
    )
    request.store.put(object_key, data)
    verification = evidence_receipt.verify(
        receipt,
        snapshot=request.snapshot,
        head=subject.head,
        fetch=request.store.fetch,
        now=request.now(),
    )
    return Artifact(receipt=receipt, status=verification.status)


def _grade_persisted(
    *,
    plan: Plan,
    status: AttemptStatus,
    before: Mapping[str, object] | None,
    after: Mapping[str, object] | None,
    simulated: bool,
    artifacts: tuple[Artifact, ...],
) -> PersistedStatus | None:
    if not plan.challenge.writes or plan.transition.adds is None:
        return None
    if status != "passed" or before is None or after is None:
        return "unproven"
    before_count = before.get("persisted_count")
    after_count = after.get("persisted_count")
    if type(before_count) is not int or type(after_count) is not int:
        return "unproven"
    if after_count != before_count + plan.transition.adds:
        return "broken"
    if simulated or any(artifact.status != "verified" for artifact in artifacts):
        return "unproven"
    return "held"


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

    if (
        not isinstance(request.snapshot, IntentSnapshot)
        or (request.snapshot.issue_key, request.snapshot.revision) != (request.case.parent, request.case.revision)
        or not _snapshot_complete(request.snapshot)
    ):
        return "intent-changed"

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


@dataclass
class _SessionOutcome:
    status: AttemptStatus
    steps: tuple[str, ...]
    effects: tuple[Effect, ...]
    artifacts: tuple[Artifact, ...]
    unavailable: tuple[str, ...]
    before: Mapping[str, object] | None
    after: Mapping[str, object] | None
    baseline: object
    aborted: bool


def _execute_session(
    *,
    session: Session,
    steps: tuple[str, ...],
    allowed: frozenset[str],
    request: RunRequest,
    subject: Subject,
    adapter_name: str,
    arm_index: int,
    attempt_index: int,
    deadline: float,
    baseline: object,
) -> _SessionOutcome:
    clock = request.clock
    status: AttemptStatus = "passed"
    steps_done: list[str] = []
    effects_done: list[Effect] = []
    artifacts_done: list[Artifact] = []
    unavailable_deps: list[str] = []
    before: Mapping[str, object] | None = None
    after: Mapping[str, object] | None = None

    def outcome(final_status: AttemptStatus, *, aborted: bool) -> _SessionOutcome:
        return _SessionOutcome(
            status=final_status,
            steps=tuple(steps_done),
            effects=tuple(effects_done),
            artifacts=tuple(artifacts_done),
            unavailable=tuple(unavailable_deps),
            before=None if before is None else MappingProxyType({k: _freeze_value(v) for k, v in before.items()}),
            after=None if after is None else MappingProxyType({k: _freeze_value(v) for k, v in after.items()}),
            baseline=baseline,
            aborted=aborted,
        )

    try:
        if not (clock() < deadline):
            return outcome("timeout", aborted=True)
        try:
            session.reset()
        except Unavailable as exc:
            unavailable_deps.append(exc.dependency)
            return outcome("unavailable", aborted=False)
        if not (clock() < deadline):
            return outcome("timeout", aborted=True)
        try:
            before = _snapshot_state(session.read_state())
        except Unavailable as exc:
            unavailable_deps.append(exc.dependency)
            return outcome("unavailable", aborted=False)
        if not (clock() <= deadline):
            return outcome("timeout", aborted=True)
        if baseline is _UNSET:
            baseline = before
        elif before != baseline:
            return outcome("reset-unconfirmed", aborted=False)

        for step_index, step in enumerate(steps, start=1):
            if not (clock() < deadline):
                return outcome("timeout", aborted=True)
            try:
                effect = session.perform(step)
            except Unavailable as exc:
                unavailable_deps.append(exc.dependency)
                status = "unavailable"
                break
            steps_done.append(step)
            if isinstance(effect, Effect):
                effects_done.append(Effect(effect.kind, effect.observed, failed=effect.failed))
            if not _is_allowed_effect(effect, allowed):
                return outcome("unsafe-effect", aborted=True)
            if effect.artifact is not None:
                artifacts_done.append(
                    _capture_artifact(
                        request=request,
                        subject=subject,
                        adapter_name=adapter_name,
                        arm_index=arm_index,
                        attempt_index=attempt_index,
                        step_index=step_index,
                        observed=effect.observed,
                        data=effect.artifact,
                    )
                )

        if not (clock() < deadline):
            return outcome("timeout" if status == "passed" else status, aborted=True)
        try:
            after = _snapshot_state(session.read_state())
        except Unavailable as exc:
            if exc.dependency not in unavailable_deps:
                unavailable_deps.append(exc.dependency)
            return outcome("unavailable", aborted=False)
        if not (clock() <= deadline):
            return outcome("timeout" if status == "passed" else status, aborted=True)
        return outcome(status, aborted=False)
    except TimeoutError:
        return outcome("timeout" if status == "passed" else status, aborted=True)


def _ordered_arms(arms: tuple[Arm, ...]) -> list[Arm]:
    return sorted(arms, key=lambda arm: arm.role != "control")


def run(request: RunRequest, registry: Registry) -> RunResult:
    allowed = _allowed_effects(request.plan)
    checked = _preflight(request, registry, allowed)
    if isinstance(checked, str):
        return RunResult(attempts=(), complete=False, rejected=checked)

    adapter, subject = checked
    target = Target(subject.repo, subject.head)
    arms = _ordered_arms(request.plan.challenge.arms)
    if not arms:
        return RunResult(attempts=(), complete=False)

    env = RunEnvironment(
        adapter=adapter.name,
        permitted=request.view.environment.permitted,
        simulated=request.view.environment.simulated,
        fixtures=request.view.environment.fixtures,
    )
    run_start = request.clock()
    deadline = run_start + request.plan.challenge.minutes * 60.0
    attempts: list[Attempt] = []
    baseline: object = _UNSET
    complete = True
    aborted = False

    def record_attempt(
        *,
        arm_id: str,
        phase: AttemptPhase,
        attempt_index: int,
        attempt_start: float,
        end_now: float,
        status: AttemptStatus,
        steps: tuple[str, ...] = (),
        effects: tuple[Effect, ...] = (),
        artifacts: tuple[Artifact, ...] = (),
        unavailable: tuple[str, ...] = (),
        before: Mapping[str, object] | None = None,
        after: Mapping[str, object] | None = None,
    ) -> Attempt:
        persisted = _grade_persisted(
            plan=request.plan,
            status=status,
            before=before,
            after=after,
            simulated=bool(env.simulated),
            artifacts=artifacts,
        )
        attempt = Attempt(
            arm=arm_id,
            role="subject",
            phase=phase,
            index=attempt_index,
            steps=steps,
            effects=effects,
            elapsed_seconds=max(0.0, end_now - attempt_start),
            status=status,
            revision=subject.head,
            intent_revision=request.case.revision,
            environment=env,
            before=before,
            after=after,
            artifacts=artifacts,
            unavailable=unavailable,
            persisted=persisted,
            material_failure=status == "passed" and (persisted == "broken" or any(effect.failed for effect in effects)),
        )
        attempts.append(attempt)
        return attempt

    for arm_index, arm in enumerate(arms, start=1):
        phase: AttemptPhase = "control" if arm.role == "control" else "challenge"
        for attempt_index in range(1, ATTEMPTS_PER_ARM + 1):
            attempt_start = run_start if arm_index == 1 and attempt_index == 1 else request.clock()
            if not (attempt_start < deadline):
                complete = False
                aborted = True
                break

            brief = _build_verifier_brief(request.view, arm, len(attempts) + 1)
            try:
                session = adapter.open(target, request.plan.challenge.fixtures, brief)
            except TimeoutError:
                record_attempt(
                    arm_id=arm.id,
                    phase=phase,
                    attempt_index=attempt_index,
                    attempt_start=attempt_start,
                    end_now=request.clock(),
                    status="timeout",
                )
                complete = False
                aborted = True
                break
            except Unavailable as exc:
                end_now = request.clock()
                record_attempt(
                    arm_id=arm.id,
                    phase=phase,
                    attempt_index=attempt_index,
                    attempt_start=attempt_start,
                    end_now=end_now,
                    status="unavailable",
                    unavailable=(exc.dependency,),
                )
                complete = False
                if not (end_now <= deadline):
                    aborted = True
                    break
                if attempt_index >= ATTEMPTS_PER_ARM:
                    break
                continue

            release_timed_out = False
            try:
                outcome = _execute_session(
                    session=session,
                    steps=brief.arm.steps,
                    allowed=allowed,
                    request=request,
                    subject=subject,
                    adapter_name=adapter.name,
                    arm_index=arm_index,
                    attempt_index=attempt_index,
                    deadline=deadline,
                    baseline=baseline,
                )
                baseline = outcome.baseline
            finally:
                try:
                    session.release()
                except TimeoutError:
                    release_timed_out = True

            arm_status = outcome.status
            aborted = outcome.aborted
            end_now = request.clock()
            if release_timed_out or not (end_now <= deadline):
                aborted = True
                if arm_status == "passed":
                    arm_status = "timeout"
            if arm_status != "passed" or aborted:
                complete = False

            attempt = record_attempt(
                arm_id=arm.id,
                phase=phase,
                attempt_index=attempt_index,
                attempt_start=attempt_start,
                end_now=end_now,
                status=arm_status,
                steps=outcome.steps,
                effects=outcome.effects,
                artifacts=outcome.artifacts,
                unavailable=outcome.unavailable,
                before=outcome.before,
                after=outcome.after,
            )

            if aborted:
                break
            if attempt.material_failure:
                phase = "reproduction"
            elif arm_status != "unavailable":
                break

        if aborted:
            break

    first_failure = next(
        (attempt for attempt in attempts if attempt.role == "subject" and attempt.material_failure),
        None,
    )
    return RunResult(attempts=tuple(attempts), complete=complete, first_failure=first_failure)
