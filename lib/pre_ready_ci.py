"""Whether required CI already proved the head a `review.pre_ready` is due at."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from fnmatch import fnmatchcase
from typing import Literal

from lib.dispatch.constants import UPDATE_CI_WAIT_SECONDS
from lib.dispatch.types import (
    ACTIONS_READ_MISSING,
    CheckRow,
    CIResult,
    ci_settled,
    required_ci_proven,
)
from lib.github_actions import WORKFLOW_RUNS_UNREAD, GitHubReviewActions, PullHead
from lib.handoff_check import GH_TIMEOUT_SECONDS, Read, ReadyAt
from lib.hold import held_paths
from lib.pre_ready import HeadCheck

DeferredCI = Literal["green", "pending", "failed", "fallback"]


def left_to_run(
    checks: tuple[HeadCheck, ...],
    repo: str,
    ready: ReadyAt,
    read: Read,
    skipped: Callable[[HeadCheck, str], None],
    log: Callable[[str], None],
) -> tuple[HeadCheck, ...]:
    """The checks that required CI has not proven at the ready's head. It is read
    once, never waited for, and any doubt or failed read leaves the check to run."""
    left: list[HeadCheck] = []
    for check in checks:
        try:
            proven = bool(check.required_ci) and _proven(check, repo, ready, read, log)
        except Exception as exc:
            why = getattr(exc, "safe_detail", None) or type(exc).__name__
            log(f"{check.name} runs: required CI not read ({why})")
            proven = False
        if not proven:
            left.append(check)
            continue
        reason = f"not run, required CI passed: {', '.join(check.required_ci)}"
        skipped(check, reason)
        log(f"{check.name} at {ready.head}: {reason}")
    return tuple(left)


def _proven(
    check: HeadCheck, repo: str, ready: ReadyAt, read: Read, log: Callable[[str], None]
) -> bool:
    if ready.number is None or ready.base is None:
        return False
    path = f"repos/{repo}/pulls/{ready.number}"
    raw = read(path)
    pull, changed = _open_at(raw, ready), raw.get("changed_files")
    if pull is None or type(changed) is not int or not changed:
        return False
    github = GitHubReviewActions(timeout_seconds=GH_TIMEOUT_SECONDS)
    ci = github.ci_status(
        repo, ready.head, required_checks=check.required_ci, pull=pull, settle=True
    )
    if ci.workflow_runs_error is not None:
        log(f"{check.name} runs: required CI not read ({ci.workflow_runs_error})")
        return False
    if not required_ci_proven(ci, check.required_ci):
        return False
    if not github.only_ran_into(repo, str(ready.number), ready.head, ready.base):
        return False
    if held_paths(check.trusted_paths, github.pull_files(repo, str(ready.number), changed)):
        return False
    # The files are those of the PR's head when they were listed.
    return _open_at(read(path), ready) == pull


def _open_at(pull: Mapping[str, object], ready: ReadyAt) -> PullHead | None:
    """The PR's branch while it is open at the ready's head and base."""
    head, base = pull.get("head"), pull.get("base")
    if not isinstance(head, Mapping) or not isinstance(base, Mapping):
        return None
    if (pull.get("state"), head.get("sha"), base.get("ref")) != ("open", ready.head, ready.base):
        return None
    repo = head.get("repo")
    branch, name = head.get("ref"), repo.get("full_name") if isinstance(repo, Mapping) else None
    if not isinstance(branch, str) or not isinstance(name, str):
        return None
    return PullHead(branch, name)


def deferred_ci_state(
    ci: CIResult | None,
    required: tuple[str, ...] = (),
    *,
    waited: float | None = None,
    wait_limit: float = UPDATE_CI_WAIT_SECONDS,
) -> DeferredCI:
    """What CI says about the head `ci` was read at, for a check left to CI.

    `ci` is a `settle=True` read. `green` needs a success in a finished run of
    this PR. `fallback` means CI cannot decide, so the check must run. `waited`
    is how long CI has had to report; with None, missing CI is a fallback.
    """
    if ci is None or _unread(ci) or ci.status == "not-run":
        return "fallback"
    if ci.status == "failure":
        return "fallback" if _only_cancelled(ci) else "failed"
    ci = ci_settled(ci, ci.unsettled)
    own = [row for row in ci.gate_checks if row.own_run]
    groups = [[row for row in own if fnmatchcase(row.name, glob)] for glob in required or ("*",)]
    if not ci.reported or not all(groups):
        return "pending" if waited is not None and waited < wait_limit else "fallback"
    if ci.wait_code == "ci-stuck":
        return "fallback"
    if any(row.conclusion is None for rows in groups for row in rows):
        return "pending"
    if required_ci_proven(ci, required) if required else _own_success(ci, own):
        return "green"
    return "pending" if all(_can_still_pass(rows, required) for rows in groups) else "fallback"


def _unread(ci: CIResult) -> bool:
    return (
        not ci.observation_complete
        or ci.workflow_runs_error is not None
        or ACTIONS_READ_MISSING in ci.unsettled
        or WORKFLOW_RUNS_UNREAD in ci.unsettled
    )


def _only_cancelled(ci: CIResult) -> bool:
    cancelled = sorted(row.name for row in ci.gate_checks if row.conclusion == "cancelled")
    return bool(cancelled) and cancelled == sorted(check.name for check in ci.failed)


def _own_success(ci: CIResult, own: list[CheckRow]) -> bool:
    return ci.status == "success" and any(
        row.conclusion == "success" and row.run_status == "completed" for row in own
    )


def _can_still_pass(ended: list[CheckRow], required: tuple[str, ...]) -> bool:
    enough = all if required else any
    return enough(row.conclusion == "success" for row in ended)
