from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from lib import epoch
from lib.handoff import HandoffError, matching_head, parse_comment


@dataclass(frozen=True)
class HandoffRecord:
    project: str
    pr: int
    comment_id: str
    created_at: float | str
    body: str
    eligible: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "project", self.project.strip().lower())


@dataclass(frozen=True)
class LinkedReturn:
    revise: HandoffRecord
    ready: HandoffRecord
    review: HandoffRecord
    reviewed_head: str


@dataclass(frozen=True)
class LinkResult:
    linked: tuple[LinkedReturn, ...]
    unmatched: int
    superseded: int
    ambiguous: int
    right_censored: int

    @property
    def eligible_returns(self) -> int:
        return len(self.linked)

    @property
    def total_returns(self) -> int:
        return self.eligible_returns + self.unmatched + self.superseded + self.ambiguous + self.right_censored


@dataclass(frozen=True)
class _Event:
    record: HandoffRecord
    at: float
    head: str
    verdict: str | None
    round: int | None

    def order(self) -> tuple[float, int, int | str, str]:
        key = self.record.comment_id
        if key.isascii() and key.isdecimal():
            return self.at, 0, int(key), key
        return self.at, 1, key, key


def _utc(value: float | str) -> float:
    if isinstance(value, str):
        moment = datetime.fromisoformat(value)
        if moment.utcoffset() == timedelta(0):
            return moment.timestamp()
    elif isinstance(value, (int, float)):
        seconds = epoch.cell(value)
        if seconds is not None:
            return seconds
    raise ValueError("expected a UTC timestamp or finite Unix seconds")


def _histories(records: Iterable[HandoffRecord], cutoff: float) -> Iterable[list[_Event]]:
    seen: dict[tuple[str, int, str], HandoffRecord] = {}
    histories: dict[tuple[str, int], list[_Event]] = defaultdict(list)
    for record in records:
        at = _utc(record.created_at)
        if at >= cutoff:
            continue
        key = record.project, record.pr, record.comment_id
        if key in seen:
            if seen[key] != record:
                raise ValueError("conflicting snapshots of the same handoff comment")
            continue
        seen[key] = record
        if not record.eligible:
            continue
        try:
            fields = parse_comment(record.body).as_dict()
        except HandoffError:
            continue
        if fields.get("check") == "qa-evidence":
            continue
        if (fields["kind"], fields.get("role")) not in {("ready", "builder"), ("verdict", "reviewer")}:
            continue
        number = int(fields["round"].partition("/")[0]) if "round" in fields else None
        histories[record.project, record.pr].append(
            _Event(record, at, fields.get("head", ""), fields.get("verdict"), number)
        )
    for pr in sorted(histories):
        yield sorted(histories[pr], key=_Event.order)


_Exclusion = Literal["unmatched", "superseded", "ambiguous", "right_censored"]


def _link(events: list[_Event], index: int, times: Counter[float], full_heads: set[str]) -> LinkedReturn | _Exclusion:
    revise = events[index]
    if not revise.head:
        return "unmatched"
    if times[revise.at] > 1:
        return "ambiguous"

    ready = None
    mismatched = False
    following = (events[i] for i in range(index + 1, len(events)))
    for event in following:
        if times[event.at] > 1:
            return "ambiguous"
        if event.verdict is None:
            if ready is not None:
                return "superseded"
            ready = event
            continue
        if revise.round is not None and event.round == revise.round:
            return "superseded"
        if ready is None:
            return "unmatched"
        earlier_round = revise.round is not None and event.round is not None and event.round < revise.round
        if earlier_round or not matching_head(event.head, ready.head):
            if event.verdict == "REVISE":
                return "unmatched"
            mismatched = True
            continue

        for head in (revise.head, ready.head, event.head):
            if len(head) < 40 and sum(sha.startswith(head) for sha in full_heads) > 1:
                return "ambiguous"
        for other in following:
            if other.verdict is None:
                break
            if other.round == event.round and matching_head(other.head, ready.head):
                return "ambiguous"
        return LinkedReturn(revise.record, ready.record, event.record, max(ready.head, event.head, key=len))
    return "unmatched" if mismatched else "right_censored"


def link_review_returns(records: Iterable[HandoffRecord], *, cutoff: float | str) -> LinkResult:
    linked = []
    excluded: Counter[_Exclusion] = Counter()
    for events in _histories(records, _utc(cutoff)):
        times = Counter(event.at for event in events)
        full_heads = {event.head for event in events if len(event.head) == 40}
        for index, event in enumerate(events):
            if event.verdict != "REVISE":
                continue
            outcome = _link(events, index, times, full_heads)
            if isinstance(outcome, LinkedReturn):
                linked.append(outcome)
            else:
                excluded[outcome] += 1
    return LinkResult(
        linked=tuple(linked),
        unmatched=excluded["unmatched"],
        superseded=excluded["superseded"],
        ambiguous=excluded["ambiguous"],
        right_censored=excluded["right_censored"],
    )
