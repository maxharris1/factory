"""Deferred review findings bound to an initiative outcome.

Pure and read-only: no I/O, no tracker writes. A consuming change that
explicitly links a material finding (an Exposure with the same key) requires rechecking
its counterexample on that assembled head. Similar prose never links a
finding; only an exact key match does.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Literal, NamedTuple, TypeVar

from lib.evidence.receipt import Verification
from lib.followups import followup_marker
from lib.initiative_acceptance import intent_revision
from lib.initiative_requirements import Initiative, Outcome, ProofMethod
from lib.project_identity import normalize_repo

Status = Literal[
    "deferred", "recheck-required", "unresolved", "already-satisfied", "reproduced", "conflict", "advisory"
]
_FINDING_ID = re.compile(r"f-[1-9][0-9]*")
_HEAD = re.compile(r"[0-9a-f]{40}")


def _nonempty(**fields: str) -> None:
    for name, value in fields.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be nonempty")


@dataclass(frozen=True, order=True)
class FindingSource:
    repo: str
    pr: int
    verdict_comment_id: str
    finding_id: str

    def __post_init__(self) -> None:
        _nonempty(repo=self.repo, verdict_comment_id=self.verdict_comment_id)
        normalize_repo(self.repo)
        if type(self.pr) is not int or self.pr < 1:
            raise ValueError("pr must be a positive integer")
        if not _FINDING_ID.fullmatch(self.finding_id):
            raise ValueError(f"finding_id {self.finding_id!r} must look like f-<n>")

    @property
    def marker(self) -> str:
        return followup_marker(self.verdict_comment_id)

    @property
    def identity(self) -> tuple[str, int, str, str]:
        return (normalize_repo(self.repo), self.pr, self.verdict_comment_id, self.finding_id)


@dataclass(frozen=True)
class DeferredFinding:
    source: FindingSource
    project_id: str
    initiative_id: str
    intent_revision: str
    outcome_id: str
    owner_id: str
    proof_id: str
    counterexample: str
    kind: Literal["material", "polish"] = "material"

    def __post_init__(self) -> None:
        _nonempty(project_id=self.project_id, counterexample=self.counterexample)
        if self.kind not in ("material", "polish"):
            raise ValueError(f"unknown finding kind {self.kind!r}")

    @property
    def key(self) -> tuple:
        return (self.project_id, self.initiative_id, self.intent_revision, self.source.identity)


@dataclass(frozen=True)
class _Event:
    event_id: str
    project_id: str
    initiative_id: str
    intent_revision: str
    source: FindingSource
    change: str
    head: str

    def __post_init__(self) -> None:
        _nonempty(event_id=self.event_id, change=self.change)
        if not _HEAD.fullmatch(self.head):
            raise ValueError(f"head {self.head!r} must be a full commit sha")

    @property
    def key(self) -> tuple:
        return (self.project_id, self.initiative_id, self.intent_revision, self.source.identity)


@dataclass(frozen=True)
class Exposure(_Event):
    pass


@dataclass(frozen=True)
class Recheck(_Event):
    verification: Verification
    passed: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        if type(self.passed) is not bool:
            raise ValueError("passed must be a boolean")


@dataclass(frozen=True, order=True)
class Observation:
    event_id: str
    reason: str
    result: Literal["", "pass", "fail"] = ""


class EvidenceLink(NamedTuple):
    event_id: str
    head: str
    issue_key: str
    object_key: str
    sha256: str


@dataclass(frozen=True)
class Assessment:
    finding: DeferredFinding
    outcome: Outcome | None
    proof: ProofMethod | None
    status: Status
    exposures: tuple[Exposure, ...]
    missing: tuple[str, ...] = ()
    observations: tuple[Observation, ...] = ()
    counted: tuple[Recheck, ...] = ()

    @property
    def recheck_heads(self) -> tuple[str, ...]:
        if self.status == "advisory":
            return ()
        return tuple(sorted({exposure.head for exposure in self.exposures}))

    @property
    def evidence(self) -> tuple[EvidenceLink, ...]:
        return tuple(
            EvidenceLink(check.event_id, check.head, receipt.issue_key, receipt.object_key, receipt.sha256)
            for check in self.counted
            if check.passed and (receipt := check.verification.receipt) is not None
        )

    def to_record(self) -> dict:
        source = self.finding.source
        return {
            "counted": [
                {"event_id": item.event_id, "head": item.head, "passed": item.passed} for item in self.counted
            ],
            "counterexample": self.finding.counterexample,
            "evidence": [link._asdict() for link in self.evidence],
            "exposures": [
                {"change": item.change, "event_id": item.event_id, "head": item.head} for item in self.exposures
            ],
            "initiative_id": self.finding.initiative_id,
            "intent_revision": self.finding.intent_revision,
            "kind": self.finding.kind,
            "missing": list(self.missing),
            "observations": [asdict(item) for item in self.observations],
            "outcome": None if self.outcome is None else {"id": self.outcome.id, "text": self.outcome.text},
            "owner_id": self.finding.owner_id,
            "project_id": self.finding.project_id,
            "proof": None if self.proof is None else {"id": self.proof.id, "method": self.proof.method},
            "recheck_heads": list(self.recheck_heads),
            "source": {
                "finding_id": source.finding_id,
                "marker": source.marker,
                "pr": source.pr,
                "repo": source.repo,
                "verdict_comment_id": source.verdict_comment_id,
            },
            "status": self.status,
        }


def _bind(
    initiative: Initiative, project_id: str, finding: DeferredFinding, revision: str
) -> tuple[Outcome | None, ProofMethod | None, tuple[str, ...]]:
    if finding.project_id != project_id:
        raise ValueError(f"project_id {finding.project_id!r} does not match {project_id!r}")
    if finding.initiative_id != initiative.id:
        raise ValueError(f"initiative_id {finding.initiative_id!r} does not match {initiative.id!r}")
    outcome = next((item for item in initiative.outcomes if item.id == finding.outcome_id), None)
    proof = None
    missing = []
    if outcome is None:
        missing.append("outcome_id")
    if not finding.proof_id or (outcome and finding.proof_id not in outcome.proof_ids):
        missing.append("proof_id")
    elif outcome:
        proof = next(item for item in initiative.proof_methods if item.id == finding.proof_id)
    if not finding.owner_id or (outcome and finding.owner_id != outcome.owner_id):
        missing.append("owner_id")
    if finding.intent_revision != revision:
        missing.append("intent_revision")
    return outcome, proof, tuple(missing)


_EventT = TypeVar("_EventT", bound=_Event)


def _by_source(events: Iterable[_EventT]) -> dict[tuple, list[tuple[_EventT, bool]]]:
    by_id: dict[str, set[_EventT]] = {}
    for event in events:
        by_id.setdefault(event.event_id, set()).add(event)
    grouped: dict[tuple, list[tuple[_EventT, bool]]] = {}
    for variants in by_id.values():
        for event in variants:
            grouped.setdefault(event.source.identity, []).append((event, len(variants) > 1))
    return grouped


def _mismatch(event: _Event, finding: DeferredFinding, revision: str, divergent: bool) -> str | None:
    if divergent:
        return "divergent-replay"
    if event.project_id != finding.project_id:
        return "other-project"
    if event.initiative_id != finding.initiative_id:
        return "other-intent"
    if event.intent_revision != revision or event.intent_revision != finding.intent_revision:
        return "stale-revision"
    return None


def _evidence_gap(check: Recheck, changes_by_head: dict[str, set[str]], slice_tickets: set[str]) -> str | None:
    receipt = check.verification.receipt
    if receipt and receipt.intent_revision != check.intent_revision:
        return "stale-revision"
    if check.verification.status != "verified" or receipt is None:
        return "unverified"
    if check.head not in changes_by_head or receipt.tested_head != check.head:
        return "wrong-head"
    issuer = receipt.issue_key
    if issuer == check.change or issuer in changes_by_head[check.head] or issuer in slice_tickets:
        return "not-independent"
    return None


def assess(
    initiative: Initiative,
    project_id: str,
    findings: Iterable[DeferredFinding],
    exposures: Iterable[Exposure],
    rechecks: Iterable[Recheck] = (),
) -> tuple[Assessment, ...]:
    linked = _by_source(exposures)
    checks = _by_source(rechecks)
    revision = intent_revision(initiative)
    slice_tickets = {item.ticket for item in initiative.slices}
    seen: set[tuple] = set()
    assessments = []
    for finding in sorted(findings, key=lambda item: item.key):
        if finding.key in seen:
            raise ValueError(f"duplicate finding {finding.source}")
        seen.add(finding.key)
        outcome, proof, missing = _bind(initiative, project_id, finding, revision)
        source = finding.source.identity
        observations = []
        matched = []
        changes_by_head: dict[str, set[str]] = {}
        for exposure, divergent in linked.get(source, ()):
            if reason := _mismatch(exposure, finding, revision, divergent):
                observations.append(Observation(exposure.event_id, reason))
            else:
                matched.append(exposure)
                changes_by_head.setdefault(exposure.head, set()).add(exposure.change)

        counted = []
        candidates = checks.get(source, ())
        for check, divergent in candidates:
            reason = _mismatch(check, finding, revision, divergent) or _evidence_gap(
                check, changes_by_head, slice_tickets
            )
            if reason:
                observations.append(Observation(check.event_id, reason, "pass" if check.passed else "fail"))
            elif not missing:
                counted.append(check)

        if not missing and any(item.reason == "divergent-replay" for item in observations):
            missing = ("replay",)
        if not missing and matched and candidates and not counted:
            missing = ("independent-evidence",)
        status: Status
        if finding.kind == "polish":
            status = "advisory"
        elif missing:
            status = "unresolved"
        elif not matched:
            status = "deferred"
        elif any(not check.passed for check in counted):
            status = "conflict" if any(check.passed for check in counted) else "reproduced"
        elif {check.head for check in counted} == changes_by_head.keys():
            status = "already-satisfied"
        else:
            status = "recheck-required"
        matched.sort(key=lambda item: (item.head, item.change, item.event_id))
        counted.sort(key=lambda item: item.event_id)
        assessments.append(
            Assessment(
                finding,
                outcome,
                proof,
                status,
                tuple(matched),
                missing=missing,
                observations=tuple(sorted(observations)),
                counted=tuple(counted),
            )
        )
    return tuple(assessments)
