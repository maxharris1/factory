from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import chain
from typing import Literal

from lib.handoff import HEAD_SHA


@dataclass(frozen=True)
class Attempt:
    head: str | None
    check: str | None
    attempt: int
    cause: str | None
    hypothesis: str | None = None


@dataclass(frozen=True)
class ReviewState:
    head: str
    workflow_state: str
    approved_head: str | None
    open_jobs: int


@dataclass(frozen=True)
class Diagnosis:
    kind: Literal[
        "identical-failure", "novel-hypothesis", "infrastructure-interruption",
        "missing-proof", "product-ambiguity", "stranded-approval", "unknown",
    ]
    owner: Literal["builder", "infrastructure", "product", "dispatcher"] | None
    next_observation: str


_UNKNOWN = Diagnosis("unknown", None, "Confirm the head, check, attempt number and observed cause in the job record.")
_NO_BASELINE = Diagnosis("unknown", None, "Find an earlier failure of this check at the same head with a known cause.")
_DIRECT = {
    "fixture-unavailable": Diagnosis(
        "infrastructure-interruption", "infrastructure", "Does the fixture health check pass outside the build?"
    ),
    "runner-lost": Diagnosis(
        "infrastructure-interruption", "infrastructure", "Did the runner lose contact before the check finished?"
    ),
    "qa-env-failed": Diagnosis(
        "infrastructure-interruption", "infrastructure", "Which QA setup step failed before the scenario ran?"
    ),
    "missing-proof": Diagnosis(
        "missing-proof", "builder", "Which criterion lacks command output or a QA artifact for this head?"
    ),
    "conflicting-requirements": Diagnosis(
        "product-ambiguity", "product", "Which expected behavior should take precedence in the conflicting criteria?"
    ),
}
_FAILURES = {
    "head-mismatch": (
        "Compare the head in the job record with the handoff head.",
        "Which of the job and handoff heads matches the checkout SHA?",
    ),
    "round-mismatch": (
        "Compare the round in the job record with the handoff round.",
        "Which round does the last accepted verdict imply for this job?",
    ),
    "assertion-failed": (
        "Compare the assertion's actual and expected values across the attempts.",
        "Does the assertion still fail with the suspected input isolated?",
    ),
}


def _label(value: str) -> str:
    return re.sub(r"[\W_]+", "-", value.casefold()).strip("-")


def diagnose_retry(current: Attempt, history: Iterable[Attempt], *, review: ReviewState | None = None) -> Diagnosis:
    """Compare one ticket's attempts at the same head and check, in any input order.

    Attempt numbers start at one. Cause and hypothesis are stable labels whose
    case and punctuation carry no meaning. Unrecognized causes stay unknown.
    """
    if current.head is None or not HEAD_SHA.fullmatch(current.head) or not (current.check or "").strip():
        return _UNKNOWN

    attempts: dict[int, tuple[str, str | None]] = {}
    for item in chain((current,), history):
        if item.head != current.head or item.check != current.check:
            continue
        if type(item.attempt) is not int or not 1 <= item.attempt <= current.attempt:
            return _UNKNOWN
        cause = _label(item.cause or "")
        hypothesis = None if item.hypothesis is None else _label(item.hypothesis)
        if not cause or hypothesis in ("", "unknown"):
            return _UNKNOWN
        evidence = (cause, hypothesis)
        if attempts.setdefault(item.attempt, evidence) != evidence:
            return _UNKNOWN

    cause, hypothesis = attempts.pop(current.attempt)
    if cause in _DIRECT:
        return _DIRECT[cause]
    if cause == "evidence-check-approved":
        if (
            current.check == "qa-evidence"
            and attempts
            and attempts[max(attempts)][0] == "waiting-max-unsat"
            and review == ReviewState(head=current.head, workflow_state="review", approved_head=None, open_jobs=0)
        ):
            return Diagnosis(
                "stranded-approval", "dispatcher",
                "Did the resumed evidence check restore approved_head and record a ship, job or wake?",
            )
        return _UNKNOWN

    if cause not in _FAILURES:
        return _UNKNOWN
    failures = {evidence for evidence in attempts.values() if evidence[0] in _FAILURES}
    if not failures:
        return _NO_BASELINE
    repeated, novel = _FAILURES[cause]
    if (cause, hypothesis) in failures:
        return Diagnosis("identical-failure", "builder", repeated)
    if any(key not in _FAILURES and key not in _DIRECT for key, _ in attempts.values()):
        return _UNKNOWN
    if hypothesis is None and any(key == cause for key, _ in failures):
        return _UNKNOWN
    return Diagnosis("novel-hypothesis", "builder", novel)
