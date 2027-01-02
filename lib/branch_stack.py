from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from lib.feeder_gates import Wait, github_ref

ABANDONED_STACK_WAKE = "feeder-stack-abandoned:"


class IssueStatus(Protocol):
    @property
    def state(self) -> str: ...

    @property
    def reason(self) -> str | None: ...


@dataclass(frozen=True)
class Blocker:
    pr: int
    source_issues: tuple[int, ...] = ()
    abandoned: bool = False


def classify_blocker(
    pr: int,
    rows: Sequence[tuple[str, str]],
    read_issue: Callable[[int], IssueStatus],
    on_error: Callable[[int, Exception], None] | None = None,
) -> Blocker:
    numbers = set()
    for tracker, key in rows:
        if tracker != "github" or not key.isascii() or not key.isdecimal():
            return Blocker(pr)
        number = int(key)
        if not number:
            return Blocker(pr)
        numbers.add(number)
    issues = tuple(sorted(numbers))
    abandoned = bool(issues)
    for number in issues:
        try:
            issue = read_issue(number)
            if issue.state != "closed" or issue.reason != "not_planned":
                abandoned = False
        except Exception as exc:
            if on_error is not None:
                on_error(number, exc)
            abandoned = False
    return Blocker(pr, issues, abandoned)


def abandoned_stack_detail(
    held: str, wait: Wait, blockers: Sequence[Blocker], outcome: Literal["decision", "queued"] = "decision",
) -> str:
    abandoned = []
    active = []
    for blocker in blockers:
        if blocker.abandoned:
            issues = ", ".join(f"#{number}" for number in blocker.source_issues)
            label = "issue" if len(blocker.source_issues) == 1 else "issues"
            abandoned.append(f"#{blocker.pr} ({label} {issues})")
        else:
            active.append(f"#{blocker.pr}")
    pulls = "PR" if len(abandoned) == 1 else "PRs"
    message = (
        f"{held}. The branch is {wait.reason}. {pulls} {', '.join(abandoned)} will not merge"
        " because each source issue closed as not_planned."
    )
    if active:
        message += f" Still blocked by {', '.join(active)}."
    return message + (" Recovery was queued." if outcome == "queued" else " A decision is needed.")


@dataclass(frozen=True)
class OpenPull:
    commits: frozenset[str]
    complete: bool
    base: str
    head: str
    branch: str


class BranchReads(Protocol):
    def ahead_commits(self, repo: str, base: str, tip: str) -> Sequence[str]: ...

    def open_pull_commits(self, repo: str) -> Mapping[int, OpenPull]: ...

    def pull_commits(self, repo: str, base: str, head: str) -> Collection[str]: ...


def stacked_pulls(
    reads: BranchReads, repo: str, base: str, tip: str, own: int | None
) -> tuple[int, ...]:
    ahead = set(reads.ahead_commits(repo, base, tip))
    if not ahead:
        return ()
    return tuple(sorted(
        number for number, pull in reads.open_pull_commits(repo).items()
        if number != own and _carries(reads, repo, ahead, pull)
    ))


def _carries(reads: BranchReads, repo: str, ahead: set[str], pull: OpenPull) -> bool:
    if not ahead.isdisjoint(pull.commits):
        return True
    if pull.complete:
        return False
    return not ahead.isdisjoint(reads.pull_commits(repo, pull.base, pull.head))


def stack_wait(repo: str, where: str, pulls: Sequence[int]) -> Wait:
    labels = ", ".join(github_ref(repo, number).label(repo) for number in pulls)
    whose = "its" if len(pulls) == 1 else "their"
    return Wait(f"waiting on {labels} ({where} carries {whose} commits)")
