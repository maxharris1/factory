from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal

from lib.experiment_replay import AsOfInput, WorkItem, _at, _sha256, as_of_input
from lib.experiment_spec import AssignmentSubject, allocation_key_for

_DISCOVERY = frozenset({"5550", "5549", "5554", "5555", "5552", "5553"})
_MASKED_START = _at("2026-12-12T00:30:00Z", "study start")
_MASKED_END = _at("2026-12-15T00:30:00Z", "study end")


@dataclass(frozen=True)
class DatedArtifact:
    recorded_at: str
    revision: str
    kind: str
    text: str


@dataclass(frozen=True)
class HoldoutCandidate:
    subject: AssignmentSubject
    work: WorkItem
    first_revision: str
    recorded_at: str
    artifacts: tuple[DatedArtifact, ...] = ()
    calibration: bool = False
    follow_up: bool = False


@dataclass(frozen=True)
class FrozenRules:
    pass_rule: str
    fail_rule: str
    abstention_rule: str

    def __post_init__(self) -> None:
        if any(not isinstance(rule, str) or not rule.strip() for rule in asdict(self).values()):
            raise ValueError("pass, fail and abstention rules are required")


@dataclass(frozen=True)
class PinnedCase:
    work_id: str
    initiative: str
    first_revision: str
    recorded_at: str
    inputs: AsOfInput
    artifacts: tuple[DatedArtifact, ...]

    def sha256(self) -> str:
        return _sha256({
            "initiative": self.initiative, "first_revision": self.first_revision,
            "recorded_at": self.recorded_at, "inputs": self.inputs.sha256(),
            "artifacts": [asdict(a) for a in self.artifacts],
        })


@dataclass(frozen=True)
class HoldoutExclusion:
    work_id: str
    reason: str


@dataclass(frozen=True)
class PinnedHoldout:
    calibration: tuple[PinnedCase, ...]
    evaluation: tuple[PinnedCase, ...]
    excluded: tuple[HoldoutExclusion, ...]
    rules: FrozenRules
    rules_sha256: str
    holdout_sha256: str


def _project(c: HoldoutCandidate, at: datetime, key: str) -> PinnedCase | HoldoutExclusion:
    subject, work = c.subject, c.work
    repo, ticket = subject.repo.strip().lower(), subject.ticket_id.strip()
    if work.id != f"{repo}#{ticket}":
        raise ValueError("work id mismatch")
    if ticket in _DISCOVERY:
        return HoldoutExclusion(work.id, "discovery")
    if c.follow_up:
        return HoldoutExclusion(work.id, "follow-up")
    if subject.round_number != 1 or subject.attempt != 1:
        return HoldoutExclusion(work.id, "non-first-revision")
    if _MASKED_START <= at <= _MASKED_END:
        return HoldoutExclusion(work.id, "masked-window")
    if not re.fullmatch(r"[0-9a-f]{40}", c.first_revision):
        return HoldoutExclusion(work.id, "invalid-revision")
    if _at(work.recorded_at, "requirements") > at:
        return HoldoutExclusion(work.id, "input-after-as-of")
    record = {
        "id": work.id, "project": repo, "ticket_id": ticket,
        "work_type": subject.ticket_type, "risk": subject.risk,
    }
    artifacts = tuple(
        a for a in c.artifacts
        if a.kind in ("diff", "proof", "check") and a.revision == c.first_revision
        and _at(a.recorded_at, "artifact") <= at
    )
    return PinnedCase(work.id, key, c.first_revision, c.recorded_at, as_of_input(record, work), artifacts)


def pin_holdout(
    candidates: Sequence[HoldoutCandidate],
    rules: FrozenRules,
    *,
    reveal_history: Callable[[PinnedHoldout], Mapping[tuple[str, str], Literal["approved", "revised"]]],
) -> PinnedHoldout:
    reserved: set[str] = set()
    exposed: set[str] = set()
    excluded: list[HoldoutExclusion] = []
    by_work: dict[str, PinnedCase] = {}
    eligible: list[tuple[datetime, bool, PinnedCase]] = []
    for c in candidates:
        at = _at(c.recorded_at, "handoff")
        key = allocation_key_for("initiative", c.subject)
        if c.calibration:
            reserved.add(key)
        case = _project(c, at, key)
        if isinstance(case, HoldoutExclusion):
            if case.reason in ("discovery", "masked-window"):
                exposed.add(key)
            excluded.append(case)
            continue
        if by_work.setdefault(case.work_id, case) != case:
            raise ValueError(f"conflicting first revision or initiative for {case.work_id}")
        eligible.append((at, c.calibration, case))

    seen: set[str] = set()
    calibration: list[PinnedCase] = []
    evaluation: list[PinnedCase] = []
    for _, calibrating, case in sorted(eligible, key=lambda row: (row[0], row[2].work_id)):
        key = case.initiative
        if key in exposed:
            excluded.append(HoldoutExclusion(case.work_id, "exposed-initiative"))
        elif not calibrating and key in reserved:
            excluded.append(HoldoutExclusion(case.work_id, "calibration-overlap"))
        elif key in seen:
            excluded.append(HoldoutExclusion(case.work_id, "repeated-sibling"))
        else:
            (calibration if calibrating else evaluation).append(case)
            seen.add(key)

    excluded.sort(key=lambda e: (e.work_id, e.reason))
    rules_sha256 = _sha256(asdict(rules))
    holdout_sha256 = _sha256({
        "rules_sha256": rules_sha256,
        "calibration": [case.sha256() for case in calibration],
        "evaluation": [case.sha256() for case in evaluation],
    })
    pinned = PinnedHoldout(tuple(calibration), tuple(evaluation), tuple(excluded), rules, rules_sha256, holdout_sha256)
    history = reveal_history(pinned)
    if {history.get((case.work_id, case.first_revision)) for case in evaluation} != {"approved", "revised"}:
        raise ValueError("evaluation requires approved and revised first revisions")
    return pinned
