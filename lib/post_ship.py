import re
import sqlite3
from typing import NamedTuple

from lib.feeder_gates import github_refs

OBSERVED_SECONDS = 7 * 86400
UNKNOWN = "unknown"

Key = tuple[str, str]
Schema = dict[str, set[str]]

_LINEAR_KEY = re.compile(r"(?<![\w-])[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}(?![\w-])", re.IGNORECASE)
_FEEDER_COLUMNS = {"repo", "issue", "title", "issue_created_at"}


class Outcome(NamedTuple):
    key: Key
    settled_at: float
    regressed: bool
    revert: bool


class FollowUp(NamedTuple):
    repo: str
    issue: str
    ticket_id: str | None
    title: str
    bug: bool
    at: float


def outcomes(
    connection: sqlite3.Connection, schema: Schema, ship_times: dict[Key, float]
) -> list[Outcome]:
    items = _feeder_items(connection, schema)
    sources = {(item.repo, item.ticket_id): item.issue for item in items if item.ticket_id}
    follow_ups = [item for item in items if _kind(item) is not None]
    result = []
    for key, ship_at in ship_times.items():
        repo, ticket_id = key
        own = {ticket_id, sources.get(key)} - {None}
        hits = sorted(
            (item.at, _kind(item) == "revert")
            for item in follow_ups
            if item.repo == repo
            and ship_at < item.at <= ship_at + OBSERVED_SECONDS
            and item.ticket_id not in own
            and item.issue not in own
            and own & _references(item)
        )
        if hits:
            result.append(Outcome(key, hits[0][0], True, any(revert for _, revert in hits)))
        else:
            result.append(Outcome(key, ship_at + OBSERVED_SECONDS, False, False))
    return result


def hold_window(
    outcomes: list[Outcome], untimed: list[tuple[Key, float]], since: float, now: float
) -> dict[str, object]:
    settled = [outcome for outcome in outcomes if since <= outcome.settled_at <= now]
    regressions = sum(outcome.regressed for outcome in settled)
    return {
        "since": since,
        "tickets": len(settled),
        "held_share": round((len(settled) - regressions) / len(settled), 4) if settled else UNKNOWN,
        "regressions": regressions,
        "reverts": sum(outcome.revert for outcome in settled),
        "main_breaks": 0,
        "excluded": len({key for key, at in untimed if since <= at <= now}),
    }


def _feeder_items(connection: sqlite3.Connection, schema: Schema) -> list[FollowUp]:
    columns = schema.get("feeder_items", set())
    if not _FEEDER_COLUMNS <= columns:
        return []
    bug = "bug" if "bug" in columns else "0"
    ticket_id = "ticket_id" if "ticket_id" in columns else "NULL"
    return [
        FollowUp(repo, str(issue), None if ticket is None else str(ticket), title or "", bool(flag), at)
        for repo, issue, ticket, title, flag, at in connection.execute(
            f"SELECT lower(repo), issue, {ticket_id}, title, {bug}, epoch(issue_created_at) AS instant "
            "FROM feeder_items WHERE instant IS NOT NULL"
        )
    ]


def _references(item: FollowUp) -> set[str]:
    found = {ref.key for ref in github_refs(item.title, item.repo) if ref.repo == item.repo}
    return found | {key.upper() for key in _LINEAR_KEY.findall(item.title)}


def _kind(item: FollowUp) -> str | None:
    title = item.title.strip().lower()
    if title.startswith("revert"):
        return "revert"
    if title.startswith(("fix(", "fix:")) or item.bug:
        return "fix"
    return None
