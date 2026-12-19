"""Time between a builder's ready, its registration and independent review (#6936).

Input is redacted frozen events. Each carries an `id` unique in its `repo`,
a `kind`, `ticket`, full `head` revision and `at` (seconds); events at the
same second keep the numeric order of their ids. An event replayed under the
same project and id counts once, and a replay that differs from the first
copy is an error.
Revisions are keyed by project, ticket and head, so two projects with the
same ticket number never share one.

- ready: a builder's ready post.
- dispatch: the dispatcher handling the ready named by `ready`, with the
  `outcome` string `lib/dispatch/ready.py` returned. A `rejected-*` outcome
  rejects the ready.
- registration: the builder job's handoff for the ready named by `ready`
  registered.
- review: one `phase` (`queued`, `started`, `verdict`) of the review `job`.
  A verdict also carries `verdict` and `inputs`, a mapping of each input in
  `INPUTS` to a digest, or null when unobserved.

A ready is pending until it registers or is rejected, rejected when the
dispatcher rejected it, and a late registration when its registration came
after that rejection. Wait to registration, review queue (queued to started)
and active review (started to verdict) stay unknown unless both ends were seen.

An approval of a revision whose previous approval had the same observed
inputs is a candidate duplicate, never more. A changed input, or a new head,
makes the review mandatory, and an approval missing an input on either side
is unclassified. Candidate repeated minutes add only the measured queue and
active time of candidate duplicates; a gap between the approvals is never
counted.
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


class EvalReadyRegistrationError(ValueError):
    pass


@dataclass(frozen=True)
class Ready:
    id: str
    outcome: str
    wait: float | None


@dataclass(frozen=True)
class Review:
    job: str
    verdict: str | None
    queue: float | None
    active: float | None
    classification: str | None = None
    changed: tuple[str, ...] = ()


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


def _last_seen(phases: dict[str, dict]) -> tuple:
    return max((event["at"], _id_order(event["id"])) for event in phases.values())


def _ready(event: dict, rejected: dict | None, registered: dict | None) -> Ready:
    if rejected is not None and registered is not None and rejected["at"] <= registered["at"]:
        outcome = "late-registration"
    elif rejected is not None:
        outcome = "rejected"
    elif registered is not None:
        outcome = "registered"
    else:
        outcome = "pending"
    return Ready(str(event["id"]), outcome, _span(event, registered))


def _classify(reviews: list[tuple[Review, dict | None]]) -> list[Review]:
    classified: list[Review] = []
    previous: dict | None = None
    for review, verdict in reviews:
        if review.verdict != "APPROVE" or verdict is None:
            classified.append(review)
            continue
        inputs = {name: verdict.get("inputs", {}).get(name) for name in INPUTS}
        if previous is None:
            classification, changed = "first", ()
        elif None in inputs.values() or None in previous.values():
            classification, changed = "unclassified", ()
        else:
            changed = tuple(name for name in INPUTS if inputs[name] != previous[name])
            classification = "mandatory" if changed else "candidate-duplicate"
        classified.append(Review(review.job, review.verdict, review.queue, review.active, classification, changed))
        previous = inputs
    return classified


def build(events: Iterable[dict]) -> tuple[Revision, ...]:
    ordered = _unique(events)
    readies: dict[tuple[str, str], dict] = {}
    rejected: dict[tuple[str, str], dict] = {}
    registered: dict[tuple[str, str], dict] = {}
    phases: dict[tuple[str, str], dict[str, dict]] = {}
    for event in ordered:
        repo = str(event["repo"]).lower()
        kind = event["kind"]
        if kind == "ready":
            readies[(repo, str(event["id"]))] = event
        elif kind == "dispatch" and str(event["outcome"]).startswith("rejected-"):
            rejected.setdefault((repo, str(event["ready"])), event)
        elif kind == "registration":
            registered.setdefault((repo, str(event["ready"])), event)
        elif kind == "review":
            job = phases.setdefault((repo, str(event["job"])), {})
            if any(_key(other) != _key(event) for other in job.values()):
                raise EvalReadyRegistrationError(f"review {event['job']} spans more than one revision")
            job.setdefault(event["phase"], event)

    revisions: dict[tuple[str, str, str], tuple[list[Ready], list[tuple[Review, dict | None]]]] = {}
    for ref, event in readies.items():
        revisions.setdefault(_key(event), ([], []))[0].append(_ready(event, rejected.get(ref), registered.get(ref)))
    for (_, job), seen in sorted(phases.items(), key=lambda item: _last_seen(item[1])):
        verdict = seen.get("verdict")
        review = Review(job, verdict["verdict"] if verdict else None,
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
        "wait to registration": sum(r.wait is None and r.outcome in ("registered", "late-registration")
                                    for r in readies),
        "review queue": sum(review.queue is None for review in reviews),
        "active review": sum(review.active is None for review in reviews),
        "approval inputs": sum(review.classification == "unclassified" for review in approvals),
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
        lines += [f"  ready {ready.id}: {ready.outcome}, wait to registration {_minutes(ready.wait)}"
                  for ready in revision.readies]
        for review in revision.reviews:
            classified = review.classification or "-"
            if review.changed:
                classified += f" ({', '.join(review.changed)} changed)"
            lines.append(f"  review {review.job} {review.verdict or 'no verdict'}: queue {_minutes(review.queue)}, "
                          f"active {_minutes(review.active)}, {classified}")
    totals = summary(revisions)
    lines.append(" | ".join(f"{name} {count}" for name, count in totals["denominators"].items()))
    lines.append(f"candidate duplicates {totals['candidate_duplicates']}, "
                 f"candidate repeated minutes {totals['candidate_repeated_minutes']:g}")
    missing = totals["missing_telemetry"]
    lines.append("missing telemetry: " + (", ".join(f"{name} {count}" for name, count in missing.items()) or "none"))
    return "\n".join(lines) + "\n"
