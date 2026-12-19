"""Time between a builder's ready, its registration and independent review (#6936).

Input is redacted frozen events. Each carries an `id` unique in its `repo`,
a `kind`, `ticket`, full `head` revision and `at` (seconds); events at the
same second keep the numeric order of their ids. An event replayed under the
same project and id counts once, and a replay that differs from the first
copy is an error.

- ready: a builder's ready post.
- dispatch: the dispatcher handling the ready named by `ready`, with the
  `outcome` string `lib/dispatch/ready.py` returned. A `rejected-*` outcome
  rejects the ready. An outcome not in `BEFORE_REGISTRATION` passed the
  dispatcher's registration check, so it proves the ready had registered.
- registration: the builder job's handoff registered for the ready named by
  `ready`.
- review: one `phase` (`queued`, `started`, `verdict`) of the review `job`.
  A verdict also carries `verdict` and `inputs`, a mapping of each input in
  `INPUTS` to a digest, or null when unobserved.

A dispatch or registration must share its ready's project, ticket and head.

A ready is pending until it registers or is rejected, rejected when the
dispatcher rejected it, and a late registration when its registration came
after that rejection. Registration proven only by a dispatch is known to have
happened but its wait is unknown. Wait to registration, review queue (queued
to started) and active review (started to verdict) stay unknown unless both
ends were seen. Each ready and review keeps the time and id of its event (the
ready post, or the review's last seen phase), so the timeline orders both by
time, then numeric id.

An approval of a revision whose previous approval had the same observed
inputs is a candidate duplicate, never more. A changed input, or a new head,
makes the review mandatory, and an approval missing an input on either side
is unclassified. Missing inputs count once per approval that lacks them.
Candidate repeated minutes add only the measured queue and active time of
candidate duplicates; a gap between the approvals is never counted.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

KINDS = frozenset({"ready", "dispatch", "registration", "review"})
PHASES = ("queued", "started", "verdict")
INPUTS = ("base", "proof", "scope", "obligation")
_FULL_HEAD = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Outcomes `lib/dispatch/ready.py` returns before its registration check.
BEFORE_REGISTRATION = frozenset({
    "ready-route-rejected",
    "rejected-ready-without-builder-job",
    "rejected-ready-author",
    "rejected-ready-refused-harness",
    "rejected-unregistered-ready",
    "ready-awaiting-registration",
})


class EvalReadyRegistrationError(ValueError):
    pass


@dataclass(frozen=True)
class Ready:
    id: str
    at: float
    outcome: str
    wait: float | None
    registered: bool


@dataclass(frozen=True)
class Review:
    job: str
    at: float
    event: str
    verdict: str | None
    queue: float | None
    active: float | None
    classification: str | None = None
    changed: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class Revision:
    repo: str
    ticket: str
    head: str
    readies: tuple[Ready, ...]
    reviews: tuple[Review, ...]


def _unique(events: Iterable[dict]) -> list[dict]:
    seen: dict[tuple[str, str], dict] = {}
    for event in events:
        if event["kind"] not in KINDS:
            raise EvalReadyRegistrationError(f"unknown kind: {event['kind']!r}")
        if event["kind"] == "review" and event["phase"] not in PHASES:
            raise EvalReadyRegistrationError(f"unknown phase: {event['phase']!r}")
        if not _FULL_HEAD.fullmatch(str(event["head"])):
            raise EvalReadyRegistrationError(f"event {event['id']} has no full head revision")
        first = seen.setdefault((str(event["repo"]).lower(), str(event["id"])), event)
        if first != event:
            raise EvalReadyRegistrationError(f"replayed event {event['id']} differs from its first copy")
    return sorted(seen.values(), key=lambda event: (event["at"], _id_order(event["id"]), str(event["repo"]).lower()))


def _id_order(id: object) -> tuple:
    return tuple((0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", str(id)))


def _key(event: dict) -> tuple[str, str, str]:
    return str(event["repo"]).lower(), str(event["ticket"]), str(event["head"])


def _span(start: dict | None, end: dict | None) -> float | None:
    return None if start is None or end is None else end["at"] - start["at"]


def _order(event: dict) -> tuple:
    return event["at"], _id_order(event["id"])


def _last_seen(phases: dict[str, dict]) -> tuple:
    return max(_order(event) for event in phases.values())


def _ready(event: dict, linked: list[dict]) -> Ready:
    for other in linked:
        if _key(other) != _key(event):
            raise EvalReadyRegistrationError(f"event {other['id']} links ready {event['id']} from another revision")
    dispatches = [other for other in linked if other["kind"] == "dispatch"]
    rejected = next((d for d in dispatches if str(d["outcome"]).startswith("rejected-")), None)
    registration = next((other for other in linked if other["kind"] == "registration"), None)
    registered = registration or next((d for d in dispatches if d["outcome"] not in BEFORE_REGISTRATION), None)
    if rejected is not None and registered is not None and _order(rejected) < _order(registered):
        outcome = "late-registration"
    elif rejected is not None:
        outcome = "rejected"
    elif registered is not None:
        outcome = "registered"
    else:
        outcome = "pending"
    return Ready(str(event["id"]), event["at"], outcome, _span(event, registration), registered is not None)


def _classify(reviews: list[tuple[Review, dict | None]]) -> list[Review]:
    classified: list[Review] = []
    previous: dict | None = None
    for review, verdict in reviews:
        if review.verdict != "APPROVE" or verdict is None:
            classified.append(review)
            continue
        inputs = {name: verdict.get("inputs", {}).get(name) for name in INPUTS}
        missing = tuple(name for name in INPUTS if inputs[name] is None)
        if previous is None:
            classification, changed = "first", ()
        elif None in inputs.values() or None in previous.values():
            classification, changed = "unclassified", ()
        else:
            changed = tuple(name for name in INPUTS if inputs[name] != previous[name])
            classification = "mandatory" if changed else "candidate-duplicate"
        classified.append(Review(review.job, review.at, review.event, review.verdict, review.queue, review.active,
                                 classification, changed, missing))
        previous = inputs
    return classified


def build(events: Iterable[dict]) -> tuple[Revision, ...]:
    ordered = _unique(events)
    readies: dict[tuple[str, str], dict] = {}
    linked: dict[tuple[str, str], list[dict]] = {}
    phases: dict[tuple[str, str], dict[str, dict]] = {}
    for event in ordered:
        repo = str(event["repo"]).lower()
        kind = event["kind"]
        if kind == "ready":
            readies[(repo, str(event["id"]))] = event
        elif kind in ("dispatch", "registration"):
            linked.setdefault((repo, str(event["ready"])), []).append(event)
        elif kind == "review":
            job = phases.setdefault((repo, str(event["job"])), {})
            if any(_key(other) != _key(event) for other in job.values()):
                raise EvalReadyRegistrationError(f"review {event['job']} spans more than one revision")
            job.setdefault(event["phase"], event)

    revisions: dict[tuple[str, str, str], tuple[list[Ready], list[tuple[Review, dict | None]]]] = {}
    for ref, event in readies.items():
        revisions.setdefault(_key(event), ([], []))[0].append(_ready(event, linked.get(ref, [])))
    for (_, job), seen in sorted(phases.items(), key=lambda item: _last_seen(item[1])):
        verdict = seen.get("verdict")
        last = max(seen.values(), key=_order)
        review = Review(job, last["at"], str(last["id"]), verdict["verdict"] if verdict else None,
                        _span(seen.get("queued"), seen.get("started")), _span(seen.get("started"), verdict))
        revisions.setdefault(_key(next(iter(seen.values()))), ([], []))[1].append((review, verdict))
    return tuple(
        Revision(*key, tuple(found), tuple(_classify(reviews)))
        for key, (found, reviews) in sorted(revisions.items())
    )


def summary(revisions: Iterable[Revision]) -> dict:
    revisions = tuple(revisions)
    readies = [ready for revision in revisions for ready in revision.readies]
    reviews = [review for revision in revisions for review in revision.reviews]
    approvals = [review for review in reviews if review.verdict == "APPROVE"]
    candidates = [review for review in approvals if review.classification == "candidate-duplicate"]
    measured = [review for review in candidates if review.queue is not None and review.active is not None]
    missing = Counter({
        "wait to registration": sum(ready.wait is None and ready.registered for ready in readies),
        "review queue": sum(review.queue is None for review in reviews),
        "active review": sum(review.active is None for review in reviews),
        "approval inputs": sum(bool(review.missing) for review in approvals),
        "candidate minutes": len(candidates) - len(measured),
    })
    return {
        "denominators": {
            "projects": len({revision.repo for revision in revisions}),
            "tickets": len({(revision.repo, revision.ticket) for revision in revisions}),
            "revisions": len(revisions),
            "readies": len(readies),
            "reviews": len(reviews),
            "approvals": len(approvals),
        },
        "ready_outcomes": dict(Counter(ready.outcome for ready in readies)),
        "approval_classes": dict(Counter(review.classification for review in approvals)),
        "candidate_duplicates": len(candidates),
        "candidate_repeated_minutes": sum(review.queue + review.active for review in measured) / 60,
        "missing_telemetry": {name: count for name, count in missing.items() if count},
    }


def _minutes(seconds: float | None) -> str:
    return "unknown" if seconds is None else f"{seconds / 60:g}m"


def render(revisions: Iterable[Revision]) -> str:
    revisions = tuple(revisions)
    lines: list[str] = []
    for revision in revisions:
        lines.append(f"{revision.repo}#{revision.ticket} {revision.head}")
        timeline = [(ready.at, _id_order(ready.id), f"ready {ready.id}: {ready.outcome}, wait to registration {_minutes(ready.wait)}")
                    for ready in revision.readies]
        for review in revision.reviews:
            classified = review.classification or "-"
            if review.changed:
                classified += f" ({', '.join(review.changed)} changed)"
            timeline.append((review.at, _id_order(review.event), f"review {review.job} {review.verdict or 'no verdict'}: "
                                        f"queue {_minutes(review.queue)}, active {_minutes(review.active)}, {classified}"))
        lines += [f"  at {_minutes(at)} {line}" for at, _, line in sorted(timeline, key=lambda item: item[:2])]
    totals = summary(revisions)
    lines.append(" | ".join(f"{name} {count}" for name, count in totals["denominators"].items()))
    lines.append(f"candidate duplicates {totals['candidate_duplicates']}, "
                 f"candidate repeated minutes {totals['candidate_repeated_minutes']:g}")
    missing = totals["missing_telemetry"]
    lines.append("missing telemetry: " + (", ".join(f"{name} {count}" for name, count in missing.items()) or "none"))
    return "\n".join(lines) + "\n"
