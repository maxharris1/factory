import json
import math
import re
import sqlite3
from typing import NamedTuple

from lib.feeder_gates import github_refs

OBSERVED_SECONDS = 7 * 86400
MAIN_BREAK_SECONDS = 86400
UNKNOWN = "unknown"

Key = tuple[str, str]
Schema = dict[str, set[str]]

_LINEAR_KEY = re.compile(r"(?<![\w-])[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}(?![\w-])", re.IGNORECASE)
_HEX = re.compile(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])", re.IGNORECASE)
_FEEDER_COLUMNS = {"repo", "issue", "title", "issue_created_at"}
_MAIN_FIX_COLUMNS = {"repo", "last_head", "filed_at", "title", "body"}


class Outcome(NamedTuple):
    key: Key
    settled_at: float
    regressed: bool
    revert: bool
    main_break: bool
    undated: bool = False


class Hit(NamedTuple):
    at: float
    revert: bool
    main_break: bool
    known: bool = True


class MainFix(NamedTuple):
    repo: str
    at: float
    references: set[str]
    filed_heads: set[str]
    heads: set[str]


class FollowUp(NamedTuple):
    repo: str
    issue: str
    ticket_id: str | None
    title: str
    bug: bool
    at: float
    pr_number: str | None
    touches: frozenset[str]
    seen_at: float | None


def outcomes(
    connection: sqlite3.Connection,
    schema: Schema,
    ship_times: dict[Key, float],
    *,
    heads: dict[Key, str] | None = None,
    until: float = math.inf,
) -> list[Outcome]:
    items = _feeder_items(connection, schema)
    tickets = {(item.repo, item.ticket_id): item for item in items if item.ticket_id}
    follow_ups = [item for item in items if item.at <= until and (_kind(item) is not None or not _known(until, item))]
    overlap = _overlap_hits(follow_ups, tickets, ship_times, until)
    main_fixes = [fix for fix in _main_fixes(connection, schema) if fix.at <= until]
    if heads is None:
        heads = merged_heads(connection, schema)
    recorded = _recorded(connection, schema)
    bounded = math.isfinite(until)
    result = []
    for key, ship_at in ship_times.items():
        repo = key[0]
        own = own_refs(key, tickets.get(key))
        head = heads.get(key, "").lower()
        hits = [
            Hit(item.at, _kind(item) == "revert", False, _known(until, item))
            for item in follow_ups
            if item.repo == repo
            and ship_at < item.at <= ship_at + OBSERVED_SECONDS
            and item.ticket_id not in own
            and item.issue not in own
            and (not _known(until, item) or own & _references(item.title, item.repo))
        ]
        hits += overlap.get(key, [])
        hits += [
            Hit(fix.at, False, True, not bounded or bool(own & fix.references) or _names(head, fix.filed_heads))
            for fix in main_fixes
            if fix.repo == repo
            and ship_at < fix.at <= ship_at + MAIN_BREAK_SECONDS
            and (own & fix.references or _names(head, fix.heads))
        ]
        for at, revert in recorded.get(key, []):
            if not bounded:
                hits.append(Hit(ship_at, revert, False))
            elif at is None:
                hits.append(Hit(ship_at, revert, False, False))
            elif at <= until:
                hits.append(Hit(max(at, ship_at), revert, False))
        settled = [hit for hit in hits if hit.known]
        if settled:
            result.append(
                Outcome(
                    key,
                    min(hit.at for hit in settled),
                    True,
                    any(hit.revert for hit in settled),
                    any(hit.main_break for hit in settled),
                )
            )
        else:
            result.append(Outcome(key, ship_at + OBSERVED_SECONDS, False, False, False, bool(hits)))
    return result


def _known(until: float, *rows: FollowUp) -> bool:
    return not math.isfinite(until) or all(row.seen_at is not None and row.seen_at <= until for row in rows)


def _names(head: str, heads: set[str]) -> bool:
    return any(head.startswith(h) for h in heads)


def own_refs(key: Key, row: FollowUp | None) -> set[str]:
    return {key[1]} | ({row.issue, row.pr_number} - {None} if row else set())


def feeder_tickets(connection: sqlite3.Connection, schema: Schema) -> dict[Key, FollowUp]:
    return {(item.repo, item.ticket_id): item for item in _feeder_items(connection, schema) if item.ticket_id}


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
        "main_breaks": sum(outcome.main_break for outcome in settled),
        "excluded": len({key for key, at in untimed if since <= at <= now}),
    }


def _feeder_items(connection: sqlite3.Connection, schema: Schema) -> list[FollowUp]:
    columns = schema.get("feeder_items", set())
    if not _FEEDER_COLUMNS <= columns:
        return []
    bug = "bug" if "bug" in columns else "0"
    ticket_id = "ticket_id" if "ticket_id" in columns else "NULL"
    pr_number = "pr_number" if "pr_number" in columns else "NULL"
    touches = "touches" if "touches" in columns else "NULL"
    seen_at = "epoch(seen_at)" if "seen_at" in columns else "NULL"
    return [
        FollowUp(
            repo,
            str(issue),
            None if ticket is None else str(ticket),
            title or "",
            bool(flag),
            at,
            None if pr is None else str(pr),
            frozenset(json.loads(paths or "[]")),
            seen,
        )
        for repo, issue, ticket, title, flag, at, pr, paths, seen in connection.execute(
            f"SELECT lower(repo), issue, {ticket_id}, title, {bug}, epoch(issue_created_at) AS instant, "
            f"{pr_number}, {touches}, {seen_at} FROM feeder_items WHERE instant IS NOT NULL"
        )
    ]


def _overlap_hits(
    follow_ups: list[FollowUp], tickets: dict[Key, FollowUp], ship_times: dict[Key, float], until: float
) -> dict[Key, list[Hit]]:
    hits: dict[Key, list[Hit]] = {}
    for item in follow_ups:
        sources = {path for path in item.touches if _is_source(path)}
        item_known = _known(until, item)
        if item_known and not sources:
            continue
        candidates = sorted(
            (
                (ship_at, key)
                for key, ship_at in ship_times.items()
                if key[0] == item.repo
                and item.at - OBSERVED_SECONDS <= ship_at < item.at
                and key[1] != item.ticket_id
                and key in tickets
                and tickets[key].issue != item.issue
            ),
            reverse=True,
        )
        attributed = True
        for _, key in candidates:
            known = item_known and _known(until, tickets[key])
            if known and not sources & tickets[key].touches:
                continue
            hits.setdefault(key, []).append(Hit(item.at, _kind(item) == "revert", False, known and attributed))
            if known:
                break
            attributed = False
    return hits


def _is_source(path: str) -> bool:
    return not path.startswith(("tests/", "docs/")) and not path.endswith(".md")


def _main_fixes(connection: sqlite3.Connection, schema: Schema) -> list[MainFix]:
    if not _MAIN_FIX_COLUMNS <= schema.get("feeder_main_fix", set()):
        return []
    return [
        MainFix(
            repo,
            at,
            _references(f"{title or ''}\n{body or ''}", repo),
            filed := {head.lower() for head in _HEX.findall(body or "")},
            filed | {head.lower() for head in _HEX.findall(last_head or "")},
        )
        for repo, last_head, at, title, body in connection.execute(
            "SELECT lower(repo), last_head, epoch(filed_at) AS instant, title, body "
            "FROM feeder_main_fix WHERE instant IS NOT NULL"
        )
    ]


def merged_heads(connection: sqlite3.Connection, schema: Schema) -> dict[Key, str]:
    if not {"repo", "ticket_id", "merged_head"} <= schema.get("ticket_state", set()):
        return {}
    return {
        (repo, str(ticket_id)): head
        for repo, ticket_id, head in connection.execute(
            "SELECT lower(repo), ticket_id, merged_head FROM ticket_state WHERE length(merged_head) >= 7"
        )
    }


def _recorded(connection: sqlite3.Connection, schema: Schema) -> dict[Key, list[tuple[float | None, bool]]]:
    columns = schema.get("shipped_outcomes", set())
    if not {"repo", "ticket_id"} <= columns:
        return {}
    revert = "revert" if "revert" in columns else "0"
    recorded_at = "epoch(recorded_at)" if "recorded_at" in columns else "NULL"
    recorded: dict[Key, list[tuple[float | None, bool]]] = {}
    for repo, ticket_id, flag, at in connection.execute(
        f"SELECT lower(repo), ticket_id, {revert}, {recorded_at} FROM shipped_outcomes"
    ):
        recorded.setdefault((repo, str(ticket_id)), []).append((at, bool(flag)))
    return recorded


def _references(text: str, repo: str) -> set[str]:
    found = {ref.key for ref in github_refs(text, repo) if ref.repo == repo}
    return found | {key.upper() for key in _LINEAR_KEY.findall(text)}


def _kind(item: FollowUp) -> str | None:
    title = item.title.strip().lower()
    if title.startswith("revert"):
        return "revert"
    if title.startswith(("fix(", "fix:")) or item.bug:
        return "fix"
    return None
