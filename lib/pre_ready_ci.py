"""Whether required CI already proved the head a `review.pre_ready` is due at."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from lib.dispatch.types import required_ci_proven
from lib.github_actions import GitHubReviewActions, PullHead
from lib.handoff_check import GH_TIMEOUT_SECONDS, Read, ReadyAt
from lib.hold import held_paths
from lib.pre_ready import HeadCheck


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
