"""Whether recovery saves work or shifts failure into another queue (#4922, P08-05).

Each event carries a unique `id`, `kind`, `repo`, `ticket`, `cause` and `at`
(seconds). Events at the same second keep the numeric order of their ids.
An event replayed under the same id counts once; a replay that
differs from the first copy is an error.

- attempt: also `job`, `head` and `status`. A job's latest event is its state,
  so an attempt that went from active to failed counts once, as failed.
  Cancelled and active attempts are counted apart and never recover anything.
  A finished attempt at a head an earlier finished attempt of the ticket
  already ran is an unchanged attempt. The first failure of a cause opens an
  incident on the ticket for that cause; the next pass under the same cause
  closes it as recovered, and the time between them is that cause's recovery
  time. An incident still open is unrecovered.
- question: a repeat of the same ticket and subject is a repeated question.
- bot-reply, human-decision and sign-off (a protected human sign-off) are
  each counted on their own.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, fields

STATUSES = frozenset({"passed", "failed", "cancelled", "active"})
KINDS = frozenset({"attempt", "question", "bot-reply", "human-decision", "sign-off"})
_INTERVENTIONS = {"bot-reply": "bot_replies", "human-decision": "human_decisions", "sign-off": "sign_offs"}


class EvalRecoveryError(ValueError):
    pass


@dataclass(frozen=True)
class Tally:
    unchanged_attempts: int = 0
    recovered: int = 0
    unrecovered: int = 0
    recovery_seconds: float = 0
    cancelled: int = 0
    active: int = 0
    repeated_questions: int = 0
    bot_replies: int = 0
    human_decisions: int = 0
    sign_offs: int = 0


@dataclass(frozen=True)
class Recovery:
    causes: dict[str, Tally]

    @property
    def total(self) -> Tally:
        return Tally(**{f.name: sum(getattr(t, f.name) for t in self.causes.values()) for f in fields(Tally)})


def _unique(events: Iterable[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    for event in events:
        kind = event["kind"]
        if kind not in KINDS:
            raise EvalRecoveryError(f"unknown kind: {kind!r}")
        if kind == "attempt" and event["status"] not in STATUSES:
            raise EvalRecoveryError(f"unknown status: {event['status']!r}")
        first = seen.setdefault(str(event["id"]), event)
        if first != event:
            raise EvalRecoveryError(f"replayed event {event['id']} differs from its first copy")
    return sorted(seen.values(), key=lambda event: (event["at"], _id_order(event["id"])))


def _id_order(id: object) -> tuple:
    return tuple((0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", str(id)))


def build(events: Iterable[dict]) -> Recovery:
    ordered = _unique(events)
    jobs = {(str(e["repo"]).lower(), str(e["job"])): str(e["id"]) for e in ordered if e["kind"] == "attempt"}
    latest = set(jobs.values())
    causes: dict[str, Counter[str]] = {}
    heads: set[tuple[str, str, str]] = set()
    incidents: dict[tuple[str, str, str], dict] = {}
    questions: set[tuple[str, str, str]] = set()

    for event in ordered:
        kind = event["kind"]
        if kind == "attempt" and str(event["id"]) not in latest:
            continue
        ticket = (str(event["repo"]).lower(), str(event["ticket"]))
        cause = str(event["cause"])
        tally = causes.setdefault(cause, Counter())
        if kind == "attempt":
            status = event["status"]
            if status in ("cancelled", "active"):
                tally[status] += 1
                continue
            head = (*ticket, str(event["head"]))
            if head in heads:
                tally["unchanged_attempts"] += 1
            heads.add(head)
            chain = (*ticket, cause)
            if status == "failed":
                incidents.setdefault(chain, event)
            elif chain in incidents:
                tally["recovered"] += 1
                tally["recovery_seconds"] += event["at"] - incidents.pop(chain)["at"]
        elif kind == "question":
            subject = (*ticket, str(event["subject"]))
            if subject in questions:
                tally["repeated_questions"] += 1
            questions.add(subject)
        else:
            tally[_INTERVENTIONS[kind]] += 1

    for _, _, cause in incidents:
        causes[cause]["unrecovered"] += 1
    return Recovery({cause: Tally(**counts) for cause, counts in causes.items()})


_COLUMNS = (
    ("unchanged", "unchanged_attempts"),
    ("recovered", "recovered"),
    ("unrecovered", "unrecovered"),
    ("recovery", "recovery_seconds"),
    ("cancelled", "cancelled"),
    ("active", "active"),
    ("repeated questions", "repeated_questions"),
    ("bot replies", "bot_replies"),
    ("human decisions", "human_decisions"),
    ("sign-offs", "sign_offs"),
)


def _row(name: str, tally: Tally) -> str:
    cells = [f"{getattr(tally, key):g}s" if key == "recovery_seconds" else str(getattr(tally, key))
             for _, key in _COLUMNS]
    return " | ".join([name, *cells])


def render(recovery: Recovery) -> str:
    lines = [" | ".join(["cause", *(label for label, _ in _COLUMNS)])]
    lines += [_row(cause, recovery.causes[cause]) for cause in sorted(recovery.causes)]
    lines.append(_row("total", recovery.total))
    return "\n".join(lines) + "\n"
