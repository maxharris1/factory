from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Literal, Protocol

from lib.followups import split_record

if TYPE_CHECKING:
    from lib.dispatcher import Comment
    from lib.feeder import IssueRecord

ABANDONED_LABEL = "orch:state/abandoned"


class SplitParentGitHub(Protocol):
    def issue_state(self, repo: str, number: int) -> str: ...

    def split_children(self, repo: str, parent: int) -> Sequence[IssueRecord]: ...

    def post_issue_comment_once(self, repo: str, number: int, body: str, marker: str) -> str: ...

    def remove_issue_label(self, repo: str, number: int, label: str) -> None: ...

    def close_issue(
        self, repo: str, number: int, comment: str | None, *, completed: bool = False
    ) -> None: ...


def _done(child: IssueRecord, merged: Collection[int]) -> bool:
    return (child.state == "closed" and child.reason == "completed") or child.number in merged


def _not_planned(child: IssueRecord) -> bool:
    return child.state == "closed" and child.reason == "not_planned"


def _finished_replacements(
    parent: int,
    siblings: Mapping[int, IssueRecord],
    merged: Collection[int],
    parts_of: Callable[[int], Sequence[IssueRecord]],
    undecided: Callable[[int], bool],
) -> dict[int, list[int]] | None:
    def unfinished(parts: Iterable[IssueRecord]) -> bool:
        return not all(_done(part, merged) or _not_planned(part) for part in parts)

    if unfinished(siblings.values()):
        return None
    seen = {parent, *siblings}
    replaced: dict[int, list[int]] = {}
    unread = [child for child in siblings.values() if not _done(child, merged)]
    while unread:
        child = unread.pop()
        parts = [part for part in parts_of(child.number) if part.number not in seen]
        if unfinished(parts):
            return None
        if not _done(child, merged):
            if not parts or undecided(child.number):
                return None
            replaced[child.number] = [part.number for part in parts]
        seen.update(part.number for part in parts)
        unread += parts
    return replaced


def split_evidence(
    body: str,
    comments: Iterable[Comment],
    trusted: Collection[str],
    children: Sequence[IssueRecord],
) -> str | None:
    if children:
        return "split into " + ", ".join(f"#{child.number}" for child in children)
    if record := split_record(body):
        return record
    trusted = {login.lower() for login in trusted}
    return next(
        (
            record
            for comment in comments
            if comment.author.lower() in trusted and (record := split_record(comment.body))
        ),
        None,
    )


def close_split_parent(
    github: SplitParentGitHub,
    repo: str,
    parent: int,
    triggers: Sequence[IssueRecord],
    merged: Collection[int],
    label: str,
    trusted_parts: Callable[[int, Iterable[IssueRecord]], Sequence[IssueRecord]],
    undecided: Callable[[int], bool],
) -> Literal["already-closed", "no-parts", "parts-open", "closed"]:
    if github.issue_state(repo, parent) == "closed":
        return "already-closed"
    # A trigger wins over a search hit: the search index can lag a close.
    children = trusted_parts(parent, github.split_children(repo, parent))
    siblings = {child.number: child for child in children}
    siblings.update((child.number, child) for child in triggers)
    if not siblings:
        return "no-parts"
    if undecided(parent):
        return "parts-open"
    replaced = _finished_replacements(
        parent, siblings, merged,
        lambda number: trusted_parts(number, github.split_children(repo, number)),
        undecided,
    )
    if replaced is None:
        return "parts-open"
    marker = f"<!-- orch-split-closed parent={parent} -->"
    by = {number: ", ".join(f"#{part}" for part in parts) for number, parts in replaced.items()}
    parts = ", ".join(
        f"#{number} (replaced by {by[number]})" if number in by else f"#{number}"
        for number in sorted({*siblings, *(part for parts in replaced.values() for part in parts)})
    )
    body = (
        f"{marker}\nAll parts of this split have merged (or closed completed): {parts}."
    )
    github.post_issue_comment_once(repo, parent, body, marker)
    github.remove_issue_label(repo, parent, label)
    github.remove_issue_label(repo, parent, ABANDONED_LABEL)
    github.close_issue(repo, parent, None, completed=True)
    return "closed"
