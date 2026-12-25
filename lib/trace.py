from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from lib import epoch, job_detail
from lib.device_pool import SLOTS_TABLE
from lib.dispatch.helpers import (
    _REGISTERING_ACTIONS,
    _REJECTED_OUTCOMES,
    _UPDATE_NO_HANDOFF_OUTCOMES,
)
from lib.job_state import RELEASED_UNSTARTED, RUN_DIED, RUN_EXITED
from lib.queue import CHECK_PASSED_EVENTS, CHECK_UNAVAILABLE_EVENTS, INVALID_HANDOFF_EVENTS
from lib.role_router import KNOWN_HARNESSES

HANDOFF_EVENTS = (*INVALID_HANDOFF_EVENTS, *CHECK_PASSED_EVENTS, *CHECK_UNAVAILABLE_EVENTS)
UNREGISTERED = "rejected-unregistered-"

_HANDOFF = re.compile(r"handoff (?P<comment>\S+): (?P<reason>.*)", re.S)
_HOST = re.compile(r" on (?P<host>[^\s:]+)")
_EXIT_CODE = re.compile(r"\bexit (?P<code>-?\d+)")
_WAIT_EVENTS = ("queue-decision", "queue-decision-last")
_CATEGORY = (
    "(?:quota-or-account-limit|placement-capacity|routing-exclusion"
    "|writer-independence|available|chosen|unknown)"
)
_HARNESS = f"(?:{'|'.join(KNOWN_HARNESSES)})"
_ELIGIBLE = "eligible source=available"
_WAIT = re.compile(rf"wait source={_CATEGORY}(?: {_HARNESS}={_CATEGORY})*")
_REROUTE = re.compile(
    rf"reroute source={_CATEGORY}(?: {_HARNESS}={_CATEGORY})*"
    r" basis=(?P<basis>fresh-headroom|mixed|no-fresh-reading|unknown)"
)
_MOVE = re.compile(
    rf"retargeted queued (?:plan|build|fix|update-from-main|review)"
    rf" from (?P<moved_from>{_HARNESS}) to (?P<moved_to>{_HARNESS})"
    r"(?: reason=(?P<reason>routing-exclusion|quota-or-account-limit|unknown))?"
)


@dataclass(frozen=True)
class Move:
    """A queued job the dispatcher moved to another harness in place. reason is
    "unknown" when none was recorded; both harnesses are None, never raw text,
    when the recorded detail is outside the dispatcher's move grammar."""

    at: float
    moved_from: str | None
    moved_to: str | None
    reason: str


@dataclass(frozen=True)
class QueueWait:
    """What the dispatcher recorded while this job, or the job it failed over
    from, waited for pickup. Each None means not observed, never zero.
    origin_row and successor_row index the same `attempts` list instead of
    naming job ids. first_wait and last_wait read "unknown", never raw text,
    when the recorded detail is outside the dispatcher's wait grammar.
    source_check is "eligible-observed" when the dispatcher found the source
    placeable at eligible_at before a later decision, else "none-observed".
    It never implies a pickup, an idle worker or a skipped poll.
    reroute_basis is the quota basis the dispatcher recorded when it chose a
    failover successor in the chain, "unknown" for a failover with none
    recorded, and None when nothing in the chain failed over."""

    origin_row: int | None
    enqueued_at: float | None
    wait_record: str
    first_wait_at: float | None
    last_wait_at: float | None
    first_wait: str | None
    last_wait: str | None
    source_check: str
    eligible_at: float | None
    reroute_basis: str | None
    disposition: str
    successor_row: int | None
    picked_up_at: float | None
    wait_seconds: float | None
    moves: tuple[Move, ...]


@dataclass(frozen=True)
class Attempt:
    job_id: str
    action: str
    recipient: str
    attempt: int
    state: str
    created_at: float
    host: str | None
    exit: str | None
    exit_code: int | None
    earlier_exits: tuple[str, ...]
    comment_id: str | None
    comment_url: str | None
    linked_by: str | None
    result: str
    reason: str
    queue: QueueWait
    venue: str | None = None
    venue_reason: str | None = None


def attempts(db: Path, repo: str, ticket_id: str) -> list[Attempt]:
    uri = db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        tables = {
            name
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }

        def rows(table: str, sql: str) -> list[sqlite3.Row]:
            if table not in tables:
                return []
            return connection.execute(sql, (repo.lower(), ticket_id)).fetchall()

        on_ticket = "lower(repo) = ? AND ticket_id = ?"
        jobs = rows(
            "jobs",
            "SELECT id, action, recipient, attempt, state, created_at, handoff_comment_id, detail "
            f"FROM jobs WHERE {on_ticket} ORDER BY created_at, id",
        )
        if not jobs:
            return []
        ticket_jobs = f"job_id IN (SELECT id FROM jobs WHERE {on_ticket})"
        events = rows(
            "job_events",
            f"SELECT job_id, event, detail, recorded_at FROM job_events WHERE {ticket_jobs} "
            "ORDER BY recorded_at, id",
        )
        slots = {
            job_id: (device, epoch.cell(placed_at))
            for job_id, device, placed_at in rows(
                SLOTS_TABLE,
                f"SELECT job_id, device, placed_at FROM {SLOTS_TABLE} WHERE {ticket_jobs}",
            )
        }

        def by_comment(table: str, column: str) -> dict[str, object]:
            return dict(rows(table, f"SELECT comment_id, {column} FROM {table} WHERE {on_ticket}"))

        outcomes = by_comment("handled_comments", "outcome")
        times = by_comment("handled_times", "handled_at")
        links = by_comment("comment_links", "link")

    ended: dict[str, str] = {}
    earlier: dict[str, list[str]] = {}
    handed: dict[str, str] = {}
    failed: dict[str, str] = {}
    for job_id, event, detail, _ in events:
        if event in (RUN_EXITED, RUN_DIED):
            ended[job_id] = detail
        elif (event == RELEASED_UNSTARTED or "requeued" in event) and job_id in ended:
            earlier.setdefault(job_id, []).append(ended.pop(job_id))
        handoff = _HANDOFF.fullmatch(detail) if event in HANDOFF_EVENTS else None
        if handoff is not None:
            handed[job_id] = handoff["comment"]
            if event in INVALID_HANDOFF_EVENTS:
                failed[handoff["comment"]] = f"{event}: {handoff['reason']}"

    linked: dict[str, tuple[str, str]] = {}
    for job in jobs:
        if job["handoff_comment_id"] is not None:
            linked[job["id"]] = (str(job["handoff_comment_id"]), "job")
        elif job["id"] in handed:
            linked[job["id"]] = (handed[job["id"]], "event")
    claimed = {comment for comment, _ in linked.values()}
    unregistered = sorted(
        (times[comment], comment)
        for comment, outcome in outcomes.items()
        if outcome.startswith(UNREGISTERED) and comment not in claimed and comment in times
    )
    for at, comment in unregistered:
        actions = _REGISTERING_ACTIONS.get(outcomes[comment].removeprefix(UNREGISTERED), ())
        producer = next(
            (job for job in reversed(jobs) if job["action"] in actions and job["created_at"] <= at),
            None,
        )
        if producer is not None and producer["id"] not in linked:
            linked[producer["id"]] = (comment, "time")

    waits = _queue_waits(jobs, events, {job_id: at for job_id, (_, at) in slots.items()})
    result = []
    for job in jobs:
        job_id = job["id"]
        detail = ended.get(job_id, "")
        host = _HOST.search(detail)
        ran = (detail.partition(": ")[2] or detail) or None
        code = _EXIT_CODE.search(detail)
        comment, linked_by = linked.get(job_id, (None, None))
        verdict, reason = _verdict(outcomes.get(comment), failed.get(comment), comment, job["state"])
        venue_name, venue_why = _venue_fields(job["detail"])
        result.append(
            Attempt(
                job_id=job_id,
                action=job["action"],
                recipient=job["recipient"],
                attempt=job["attempt"],
                state=job["state"],
                created_at=job["created_at"],
                host=host["host"] if host else slots.get(job_id, (None,))[0],
                exit=ran,
                exit_code=int(code["code"]) if code else None,
                earlier_exits=tuple(earlier.get(job_id, ())),
                comment_id=comment,
                comment_url=links.get(comment),
                linked_by=linked_by,
                result=verdict,
                reason=reason,
                queue=waits[job_id],
                venue=venue_name,
                venue_reason=venue_why,
            )
        )
    return result


def _queue_waits(
    jobs: list[sqlite3.Row], events: list[sqlite3.Row], placed: dict[str, float | None]
) -> dict[str, QueueWait]:
    by_id = {job["id"]: job for job in jobs}
    row_of = {job["id"]: row for row, job in enumerate(jobs)}
    previous: dict[str, object] = {}
    successor: dict[str, str] = {}
    for job in jobs:
        detail = job_detail.as_object(job["detail"])
        if job["detail"] and (detail is None or "failover_of" in detail):
            source = None if detail is None else detail["failover_of"]
            previous[job["id"]] = source
            if isinstance(source, str):
                successor[source] = job["id"]

    waited: dict[str, list[tuple[float, str]]] = {}
    eligible: dict[str, list[tuple[float, str]]] = {}
    rerouted: set[str] = set()
    bases: dict[str, str] = {}
    moved: dict[str, list[Move]] = {}
    released: dict[str, list[float]] = {}
    for job_id, event, detail, at in events:
        if event in _WAIT_EVENTS and detail.startswith("wait "):
            waited.setdefault(job_id, []).append(
                (at, detail if _WAIT.fullmatch(detail) else "unknown")
            )
        elif event == "queue-decision" and detail.startswith("eligible "):
            eligible.setdefault(job_id, []).append(
                (at, "eligible-observed" if detail == _ELIGIBLE else "unknown")
            )
        elif event == "queue-decision" and detail.startswith("reroute "):
            reroute = _REROUTE.fullmatch(detail)
            bases[job_id] = "unknown" if reroute is None else reroute["basis"]
        elif event == "cancelled" and detail.startswith("rerouted-"):
            rerouted.add(job_id)
        elif event == "rerouted":
            move = _MOVE.fullmatch(detail)
            moved.setdefault(job_id, []).append(
                Move(at, None, None, "unknown")
                if move is None
                else Move(at, move["moved_from"], move["moved_to"], move["reason"] or "unknown")
            )
        elif event.startswith("released") or "requeued" in event:
            released.setdefault(job_id, []).append(at)

    result = {}
    for job in jobs:
        chain = [job["id"]]
        origin: str | None = job["id"]
        while origin in previous:
            source = previous[origin]
            origin = source if isinstance(source, str) and source in by_id and source not in chain else None
            if origin is not None:
                chain.append(origin)
        enqueued = None if origin is None else by_id[origin]["created_at"]
        seen = sorted(wait for member in chain for wait in waited.get(member, ()))
        checks = sorted(check for member in chain for check in eligible.get(member, ()))
        failed_over = [member for member in chain if member in rerouted or member in bases]
        picked = placed.get(job["id"])
        requeued_first = picked is not None and any(
            at <= picked for member in chain for at in released.get(member, ())
        )
        result[job["id"]] = QueueWait(
            origin_row=None if origin is None else row_of[origin],
            enqueued_at=enqueued,
            wait_record="recorded" if seen else "none-observed",
            first_wait_at=seen[0][0] if seen else None,
            last_wait_at=seen[-1][0] if seen else None,
            first_wait=seen[0][1] if seen else None,
            last_wait=seen[-1][1] if seen else None,
            source_check=checks[-1][1] if checks else "none-observed",
            eligible_at=checks[-1][0] if checks else None,
            reroute_basis=bases.get(failed_over[0], "unknown") if failed_over else None,
            disposition="rerouted" if job["id"] in rerouted else job["state"],
            successor_row=row_of.get(successor.get(job["id"])),
            picked_up_at=picked,
            wait_seconds=(
                picked - enqueued
                if picked is not None and enqueued is not None and not requeued_first
                else None
            ),
            moves=tuple(sorted(
                (move for member in chain for move in moved.get(member, ())), key=lambda move: move.at
            )),
        )
    return result


def _venue_fields(raw_detail: object) -> tuple[str | None, str | None]:
    parsed = job_detail.as_object(raw_detail if isinstance(raw_detail, str) else None)
    if parsed is None:
        return None, None
    venue = parsed.get("venue")
    if isinstance(venue, dict):
        name = venue.get("venue")
        reason = venue.get("reason")
        return (
            name if name in ("local", "cloud") else None,
            reason if isinstance(reason, str) else None,
        )
    if venue in ("local", "cloud"):
        return venue, None
    return None, None


def _verdict(
    outcome: str | None, failed: str | None, comment: str | None, state: str
) -> tuple[str, str]:
    if outcome is not None and outcome.startswith(_REJECTED_OUTCOMES + _UPDATE_NO_HANDOFF_OUTCOMES):
        return "rejected", outcome
    if failed is not None:
        return "rejected", failed
    if outcome is not None:
        return "accepted", outcome
    if comment is not None:
        return "pending", "not-yet-handled"
    if state in ("queued", "running"):
        return state, state
    return "none", "no-handoff"
