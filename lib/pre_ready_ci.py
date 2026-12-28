"""Whether CI already proved, or will decide, the head a `review.pre_ready` is due at."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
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
from lib.pre_ready import HeadCheck, checkout_clone
from lib.queue import JobRequest, SQLiteJobQueue
from lib.update_check import clean_merge

DeferredCI = Literal["green", "pending", "failed", "fallback"]


@dataclass(frozen=True)
class CleanUpdateTarget:
    """An update-from-main push that may leave its checks to GitHub CI.

    `clone` holds the approved and pushed heads, and `deferred` records a check
    left to CI: it did not run and has not passed.
    """

    approved_head: Callable[[], str | None]
    clone: Callable[[], AbstractContextManager[Path]]
    deferred: Callable[[HeadCheck, str], None]
    require_green: bool = False


def clean_update_target(
    queue: SQLiteJobQueue,
    request: JobRequest,
    checkout: Callable[[], AbstractContextManager[Path]],
    deferred: Callable[[HeadCheck, str], None],
    *,
    require_green: bool = False,
) -> CleanUpdateTarget | None:
    if request.action != "update-from-main":
        return None

    def approved_head() -> str | None:
        # A second update can start at an earlier job's unapproved push.
        with queue.connect() as connection:
            row = connection.execute(
                """SELECT approved_head FROM ticket_state
                   WHERE repo = ? AND ticket_id = ? AND generation = ? AND approved_head = ?""",
                (request.repo.lower(), request.ticket_id, request.generation, request.head),
            ).fetchone()
        return row["approved_head"] if row else None

    # Even without approval, keep updates out of the ordinary required-CI shortcut.
    return CleanUpdateTarget(approved_head, lambda: checkout_clone(checkout), deferred, require_green)


def left_to_run(
    checks: tuple[HeadCheck, ...],
    repo: str,
    ready: ReadyAt,
    read: Read,
    skipped: Callable[[HeadCheck, str], None],
    log: Callable[[str], None],
    *,
    clean_update: CleanUpdateTarget | None = None,
) -> tuple[HeadCheck, ...]:
    """The checks that required CI has not proven at the ready's head, less those
    a clean update defers to CI. CI is read once, never waited for, and any doubt
    or failed read leaves the check to run."""
    left: list[HeadCheck] = []
    for check in checks:
        if clean_update is not None and check.ci_base and check.deferred_event is not None:
            try:
                deferral = _deferral(check, repo, ready, read, clean_update, log)
            except Exception as exc:
                why = getattr(exc, "safe_detail", None) or type(exc).__name__
                log(f"{check.name} runs: clean-update deferral not read ({why})")
                deferral = None
            if deferral is None:
                left.append(check)
            else:
                clean_update.deferred(check, deferral)
                log(f"{check.name} at {ready.head}: {deferral}")
            continue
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


def _deferral(
    check: HeadCheck,
    repo: str,
    ready: ReadyAt,
    read: Read,
    update: CleanUpdateTarget,
    log: Callable[[str], None],
) -> str | None:
    """Why GitHub CI decides the check at a clean update's head; None when it must run."""
    approved = update.approved_head()
    if not approved or ready.number is None or ready.base is None:
        return None
    path = f"repos/{repo}/pulls/{ready.number}"
    raw = read(path)
    pull, changed = _open_at(raw, ready), raw.get("changed_files")
    if pull is None or type(changed) is not int or not changed:
        return None
    github = GitHubReviewActions(timeout_seconds=GH_TIMEOUT_SECONDS)
    if not github.only_ran_into(repo, str(ready.number), ready.head, ready.base):
        return None
    if held_paths(check.trusted_paths, github.pull_files(repo, str(ready.number), changed)):
        return None
    parents = _parents(read(f"repos/{repo}/commits/{ready.head}"))
    if len(parents) != 2 or parents[0] != approved:
        return None
    # The clone's own base ref is the builder's to move, so GitHub says what is on the base.
    merged_base = parents[1]
    if not github.contains_commit(repo, _base_sha(raw), merged_base):
        return None
    with update.clone() as clone:
        merged = clean_merge(clone, approved, ready.head, merged_base)
    if not merged.clean or held_paths(check.ci_defining_paths, merged.delta_paths):
        return None
    state = _own_ci(check, repo, ready.head, pull, github, log)
    if state is None or (update.require_green and state != "green"):
        return None
    if _open_at(read(path), ready) != pull:
        return None
    if update.require_green:
        return f"not run, CI green at {ready.head}"
    return f"deferred to GitHub CI on a clean update-from-main: CI {state} at {ready.head}"


def _base_sha(pull: Mapping[str, object]) -> str:
    base = pull.get("base")
    sha = base.get("sha") if isinstance(base, Mapping) else None
    return sha if isinstance(sha, str) else ""


def _parents(commit: Mapping[str, object]) -> list[object]:
    parents = commit.get("parents")
    if not isinstance(parents, list):
        return []
    return [parent.get("sha") if isinstance(parent, Mapping) else None for parent in parents]


def _own_ci(
    check: HeadCheck,
    repo: str,
    head: str,
    pull: PullHead,
    github: GitHubReviewActions,
    log: Callable[[str], None],
) -> Literal["green", "pending"] | None:
    ci = github.ci_status(repo, head, required_checks=check.required_ci, pull=pull, settle=True)
    if ci.workflow_runs_error is not None:
        log(f"{check.name} runs: CI not read ({ci.workflow_runs_error})")
        return None
    state = deferred_ci_state(ci, check.required_ci)
    if state == "green" or state == "pending":
        return state
    if _unread(ci) or ci.status not in ("success", "pending"):
        return None
    if check.required_ci and _all_reported(ci, check.required_ci):
        return None
    return "pending" if github.own_run_to_come(repo, head, pull) else None


def _all_reported(ci: CIResult, required: tuple[str, ...]) -> bool:
    own = [row.name for row in ci.gate_checks if row.own_run]
    return all(any(fnmatchcase(name, glob) for name in own) for glob in required)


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
