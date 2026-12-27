"""Diagnostics for draft PRs. These checks never authorize a transition."""
from __future__ import annotations

import re
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from lib.dispatch.types import CIResult

DRAFT_WAIT = "draft-no-runnable-ci"


def draft_wait_cause(result: CIResult, required: tuple[str, ...]) -> str | None:
    if (result.status != "pending" or not result.reported or not result.observation_complete
            or result.workflow_runs_error or result.unsettled or result.failed):
        return None
    rows = result.gate_checks + result.statuses
    if not rows or any(
        row.status != "completed" or row.run_status not in (None, "completed")
        or row.conclusion not in ("skipped", "neutral", "success")
        for row in rows
    ):
        return None
    if not required:
        if not result.pending and all(row.conclusion != "success" for row in rows):
            return "all checks skipped or neutral"
        return None
    for pattern in required:
        matches = [row for row in result.gate_checks if fnmatchcase(row.name, pattern)]
        if not matches:
            return f"required check {pattern} not reported"
        if all(row.conclusion != "success" for row in matches):
            return f"required check {pattern} skipped or neutral"
    return None


def _draft_guard(condition: object) -> bool:
    # Recognize a small set of exact guards. Never evaluate repository expressions.
    if not isinstance(condition, str):
        return False
    expr = re.sub(r"\s+", "", condition).removeprefix("${{").removesuffix("}}")
    terms = expr.split("||")
    guards = {"!github.event.pull_request.draft", "github.event.pull_request.draft==false",
              "github.event.pull_request.draft!=true"}
    return bool(guards.intersection(terms)) and all(
        term in guards or term == "github.event_name=='push'" for term in terms
    )


def skips_draft_prs(source: str) -> bool:
    """Find workflows whose jobs are all draft-guarded or skipped by needs."""
    try:
        doc = yaml.safe_load(source)
    except (yaml.YAMLError, RecursionError):
        return False
    if not isinstance(doc, dict):
        return False
    trigger = doc.get("on", doc.get(True))  # PyYAML reads unquoted on as True
    if trigger != "pull_request" and not (
        isinstance(trigger, (list, dict)) and "pull_request" in trigger
    ):
        return False
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict) or not jobs or not all(isinstance(j, dict) for j in jobs.values()):
        return False
    skipped = {name for name, job in jobs.items() if _draft_guard(job.get("if"))}
    while skipped:
        previous = len(skipped)
        for name, job in jobs.items():
            needs = job.get("needs", [])
            if isinstance(needs, str):
                needs = [needs]
            if "if" not in job and isinstance(needs, list) and any(
                isinstance(dep, str) and dep in skipped for dep in needs
            ):
                skipped.add(name)
        if len(skipped) == previous:
            break
    return len(skipped) == len(jobs)
