"""Deferred review findings bound to an initiative outcome.

Pure and read-only: no I/O, no tracker writes. A consuming change that
explicitly links a finding (an Exposure with the same key) requires rechecking
its counterexample on that assembled head. Similar prose never links a
finding; only an exact key match does.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from lib.followups import followup_marker
from lib.initiative_acceptance import intent_revision
from lib.initiative_requirements import Initiative, Outcome, ProofMethod
from lib.project_identity import normalize_repo

Status = Literal["deferred", "recheck-required"]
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

    def __post_init__(self) -> None:
        _nonempty(project_id=self.project_id, counterexample=self.counterexample)

    @property
    def key(self) -> tuple:
        return (self.project_id, self.initiative_id, self.intent_revision, self.source.identity)


@dataclass(frozen=True)
class Exposure:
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
class Assessment:
    finding: DeferredFinding
    outcome: Outcome
    proof: ProofMethod
    status: Status
    exposures: tuple[Exposure, ...]

    @property
    def recheck_heads(self) -> tuple[str, ...]:
        return tuple(sorted({exposure.head for exposure in self.exposures}))

    def to_record(self) -> dict:
        source = self.finding.source
        return {
            "counterexample": self.finding.counterexample,
            "exposures": [
                {"change": item.change, "event_id": item.event_id, "head": item.head} for item in self.exposures
            ],
            "initiative_id": self.finding.initiative_id,
            "intent_revision": self.finding.intent_revision,
            "outcome": {"id": self.outcome.id, "text": self.outcome.text},
            "owner_id": self.finding.owner_id,
            "project_id": self.finding.project_id,
            "proof": {"id": self.proof.id, "method": self.proof.method},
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


def _bind(initiative: Initiative, project_id: str, finding: DeferredFinding) -> tuple[Outcome, ProofMethod]:
    expected = {
        "project_id": project_id,
        "initiative_id": initiative.id,
        "intent_revision": intent_revision(initiative),
    }
    for name, value in expected.items():
        if getattr(finding, name) != value:
            raise ValueError(f"{name} {getattr(finding, name)!r} does not match {value!r}")
    outcome = next((item for item in initiative.outcomes if item.id == finding.outcome_id), None)
    if outcome is None:
        raise ValueError(f"outcome_id {finding.outcome_id!r} is not an outcome of {initiative.id}")
    if finding.proof_id not in outcome.proof_ids:
        raise ValueError(f"proof_id {finding.proof_id!r} does not prove {outcome.id}")
    if finding.owner_id != outcome.owner_id:
        raise ValueError(f"owner_id {finding.owner_id!r} does not own {outcome.id}")
    proof = next(item for item in initiative.proof_methods if item.id == finding.proof_id)
    return outcome, proof


def assess(
    initiative: Initiative,
    project_id: str,
    findings: Iterable[DeferredFinding],
    exposures: Iterable[Exposure],
) -> tuple[Assessment, ...]:
    linked: dict[tuple, set[Exposure]] = {}
    for exposure in exposures:
        linked.setdefault(exposure.key, set()).add(exposure)
    seen: set[tuple] = set()
    assessments = []
    for finding in sorted(findings, key=lambda item: item.key):
        if finding.key in seen:
            raise ValueError(f"duplicate finding {finding.source}")
        seen.add(finding.key)
        outcome, proof = _bind(initiative, project_id, finding)
        matched = tuple(sorted(linked.get(finding.key, ()), key=lambda item: (item.head, item.change, item.event_id)))
        status: Status = "recheck-required" if matched else "deferred"
        assessments.append(Assessment(finding, outcome, proof, status, matched))
    return tuple(assessments)
