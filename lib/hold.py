"""Per-PR human hold before a ship: merge or handoff (issues #86, #183, T4H).

factory.md's optional hold: names a label (default factory:hold), an
approver (default max, a GitHub login that may approve, below) and
paths (globs). On a ship: merge or handoff repo, a covered APPROVE
with green CI does not ship while the PR is held:

- label: the PR carries the hold label, or the label has a labeled /
  unlabeled event and the latest is not a removal by the approver (a
  removal the approver did not make never clears the hold, nor does a
  label list that lacks a label its events say is on);
- paths: the PR's diff against base touches a hold.paths glob, read at
  the current head on every poll, so a PR that grows into those files
  gets held. A matched repo-root factory.md holds only when its
  factory_md.TRUST_KEYS front matter differs from base (issue #564).
  A matched repo-root orch.yml holds on changes to trust settings
  or an unknown schema (issue #4601). A diff that lists no file at all
  holds too: that is no proof that no held path is touched.

The hold clears on a comment from the approver, either kind=ok
head=<40-char sha> or a first line of /ok <40-char sha>, whose
head covers the current head by the ship rule (the same commit, or an
equal git patch-id --verbatim), or, for a label-only hold, by the
approver removing the label. An ok also covers a head whose every later
commit merges base in, when the PR owns no new file and no merge changes a
hold-path file from git's own merge (ok_carries, issue #574); with
factory.md rule_engine: on, an ok covers only its own commit, and the
five-check moved-head-lands rule in lib/rule_engine.py replaces both the
patch-id rule and ok_carries for any other head (issue #1311). An ok does not
clear a label hold whose label was labeled at or after the latest
covering ok: a label put back after the ok holds the PR again, and
still holds it once someone other than the approver removes it. Neither
clears unless the approver may approve: a login in orch.yml's
approver_logins, or, with none set, a trusted_logins key (#122).
"The approver" is any login of hold.approver and hold.approvers that passes
that test on this host (Approvals.hold_approvers); the caller passes the set.
Anything unread fails closed.

Globs are matched against repo-relative paths: ``*`` and ``?`` never
cross ``/``; ``**`` matches any number of whole directories (``a/**``
is everything under ``a/``, ``a/**/b`` includes ``a/b``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from lib.factory_md import HoldConfig
from lib.handoff import HandoffError, parse_comment

if TYPE_CHECKING:
    from lib.dispatch.types import Comment, OwnerStop

FACTORY_MD = "factory.md"
ORCH_YML = "orch.yml"
VISUAL_QA_REASON = "visual-qa-review"
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_SLASH_OK = re.compile(r"/ok[ \t]+([0-9a-f]{40})")


_GLOB_REGEX = {"**/": "(?:[^/]+/)*", "**": ".*", "*": "[^/]*", "?": "[^/]"}
_REPEATS = frozenset({"**/", "**", "*"})


@lru_cache(maxsize=256)
def _glob_tokens(pattern: str) -> tuple[str, ...]:
    tokens: list[str] = []
    index = 0
    while index < len(pattern):
        token = next(
            (wild for wild in _GLOB_REGEX if pattern.startswith(wild, index)), pattern[index]
        )
        tokens.append(token)
        index += len(token)
    return tuple(tokens)


@lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(
        "".join(_GLOB_REGEX.get(token, re.escape(token)) for token in _glob_tokens(pattern)),
        re.DOTALL,
    )


def glob_matches(pattern: str, path: str) -> bool:
    return _glob_regex(pattern).fullmatch(path) is not None


def glob_can_match_under(pattern: str, prefix: str) -> bool:
    tokens = _glob_tokens(pattern)
    states = _skip_repeats(tokens, {(0, False)})
    for char in prefix:
        states = _skip_repeats(
            tokens, {after for state in states for after in _glob_step(tokens, state, char)}
        )
    return bool(states)


def _glob_step(
    tokens: tuple[str, ...], state: tuple[int, bool], char: str
) -> Iterator[tuple[int, bool]]:
    index, in_segment = state
    if in_segment:
        yield (index, char != "/")
        return
    if index == len(tokens):
        return
    token = tokens[index]
    if token == "**" or (token == "*" and char != "/"):
        yield (index, False)
    elif token == "**/" and char != "/":
        yield (index, True)
    elif token == "?" and char != "/" or token == char:
        yield (index + 1, False)


def _skip_repeats(
    tokens: tuple[str, ...], states: set[tuple[int, bool]]
) -> set[tuple[int, bool]]:
    pending = list(states)
    while pending:
        index, in_segment = pending.pop()
        if not in_segment and index < len(tokens) and tokens[index] in _REPEATS:
            skipped = (index + 1, False)
            if skipped not in states:
                states.add(skipped)
                pending.append(skipped)
    return states


def held_paths(patterns: Sequence[str], files: Iterable[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                path
                for path in files
                if any(glob_matches(pattern, path) for pattern in patterns)
            }
        )
    )


@dataclass(frozen=True)
class MergeStep:
    commit: str
    parents: tuple[str, ...]
    other_parents_on_base: bool
    hand_merged: frozenset[str]


@dataclass(frozen=True)
class MergeUpdate:
    approved_head: str
    steps: tuple[MergeStep, ...]
    approved_own_files: frozenset[str]
    current_own_files: frozenset[str]


def ok_carries(update: MergeUpdate, patterns: Sequence[str]) -> bool:
    if not update.steps:
        return False
    previous = update.approved_head
    for step in update.steps:
        if (
            len(step.parents) != 2
            or step.parents[0] != previous
            or not step.other_parents_on_base
        ):
            return False
        previous = step.commit
    if not update.current_own_files <= update.approved_own_files:
        return False
    return not any(held_paths(patterns, step.hand_merged) for step in update.steps)


@dataclass(frozen=True)
class LabelEvent:
    """One labeled / unlabeled event on the PR (GitHub issue events)."""

    id: str
    action: str
    label: str
    actor: str
    created_at: float


@dataclass(frozen=True)
class HoldDecision:
    """reasons is empty when nothing holds the PR. unread names the input
    that could not be read (the caller retries next poll). cleared names
    how a hold was released: ok or label-removed. objection is the late
    REVISE or BLOCKED, and stop the approver's stop, that the merge queue adds."""

    reasons: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    unread: str | None = None
    cleared: str | None = None
    objection: Comment | None = None
    stop: OwnerStop | None = None

    @property
    def blocks(self) -> bool:
        return self.unread is not None or (bool(self.reasons) and self.cleared is None)


def decide(
    hold: HoldConfig,
    *,
    labels: Sequence[str] | None,
    changed_files: Sequence[str] | None,
    label_events: Sequence[LabelEvent] | None,
    comments: Iterable[object],
    approver_allowed: bool,
    covers: Callable[[str], bool],
    factory_md_trust_changed: bool | None,
    orch_yml_trust_changed: bool | None = None,
    check_configured_hold: bool = True,
    visual_qa_hold: bool = False,
    approvers: Collection[str] | None = None,
) -> HoldDecision:
    """Whether the hold blocks a merge of the current head.

    comments are dispatcher Comments; an edited one never clears. covers(head) says
    whether an ok naming head covers the current head by the ship rule.
    """
    allowed_approvers = (
        frozenset(item.casefold() for item in approvers)
        if approvers is not None
        else frozenset({hold.approver.casefold()})
    )
    if not check_configured_hold:
        if not visual_qa_hold:
            return HoldDecision()
        reasons: tuple[str, ...] = (VISUAL_QA_REASON,)
        ok_at = _approver_ok(comments, allowed_approvers, covers) if approver_allowed else None
        if ok_at is not None:
            return HoldDecision(reasons=reasons, cleared="ok")
        return HoldDecision(reasons=reasons)
    if labels is None:
        return HoldDecision(unread="labels")
    if changed_files is None:
        return HoldDecision(unread="changed files")
    if label_events is None:
        return HoldDecision(unread="label events")
    wanted = hold.label.casefold()
    on_pr = any(label.casefold() == wanted for label in labels)
    latest = _latest_label_event(label_events, wanted)
    removed_by_approver = (
        approver_allowed
        and latest is not None
        and latest.action == "unlabeled"
        and latest.actor.casefold() in allowed_approvers
    )
    label_hold = on_pr or (latest is not None and not removed_by_approver)
    paths = held_paths(hold.paths, changed_files)
    for config, changed in ((FACTORY_MD, factory_md_trust_changed), (ORCH_YML, orch_yml_trust_changed)):
        if config not in paths:
            continue
        if changed is None:
            return HoldDecision(unread=f"{config} trust sections")
        if not changed:
            paths = tuple(path for path in paths if path != config)
    reasons = tuple(
        name
        for name, active in (
            ("label", label_hold),
            ("paths", bool(paths) or bool(hold.paths) and not changed_files),
            (VISUAL_QA_REASON, visual_qa_hold),
        )
        if active
    )
    if not reasons:
        cleared = "label-removed" if removed_by_approver and not on_pr else None
        return HoldDecision(cleared=cleared)
    ok_at = _approver_ok(comments, allowed_approvers, covers) if approver_allowed else None
    relabeled = ok_at is not None and label_hold and any(
        event.action == "labeled"
        and event.label.casefold() == wanted
        and event.created_at >= ok_at
        for event in label_events
    )
    if ok_at is not None and not relabeled:
        return HoldDecision(reasons=reasons, paths=paths, cleared="ok")
    return HoldDecision(reasons=reasons, paths=paths)


def _approver_ok(
    comments: Iterable[object],
    approver: str | Collection[str],
    covers: Callable[[str], bool],
) -> float | None:
    allowed = (
        frozenset({approver.casefold()})
        if isinstance(approver, str)
        else frozenset(item.casefold() for item in approver)
    )
    newest_first = sorted(
        comments, key=lambda item: float(getattr(item, "created_at", 0)), reverse=True
    )
    for item in newest_first:
        if str(getattr(item, "author", "")).casefold() not in allowed:
            continue
        if getattr(item, "edited_at", None) is not None:
            continue
        head = _ok_head(str(getattr(item, "body", "")))
        if head is not None and _FULL_SHA.fullmatch(head) and covers(head):
            return float(getattr(item, "created_at", 0))
    return None


def _ok_head(body: str) -> str | None:
    lines = body.strip().splitlines()
    slash = _SLASH_OK.fullmatch(lines[0].strip()) if lines else None
    if slash is not None:
        return slash.group(1)
    try:
        fields = parse_comment(body).as_dict()
    except HandoffError:
        return None
    return fields.get("head") if fields["kind"] == "ok" else None


def _latest_label_event(
    events: Sequence[LabelEvent],
    label: str,
) -> LabelEvent | None:
    relevant = [
        event
        for event in events
        if event.action in ("labeled", "unlabeled") and event.label.casefold() == label
    ]
    if not relevant:
        return None
    return max(relevant, key=_event_order)


def _event_order(event: LabelEvent) -> tuple[float, int, int | str]:
    if event.id.isdigit():
        return event.created_at, 0, int(event.id)
    return event.created_at, 1, event.id
