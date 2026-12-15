"""Pure Tree view ticket and chain model.

Contract: docs/design/mission-control/tree-view/README.md ("Data", "Chains").
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from lib import epoch
from lib.pr_title import CONVENTIONAL_TYPES

NEW_YORK = ZoneInfo("America/New_York")
TITLE_LIMIT = 120
DONE_WINDOW_DAYS = 14

_ACTIVE_STATES = frozenset({"progress", "waiting", "needs-you"})
_EXCLUDED_FEEDER_STATES = frozenset({"abandoned", "closed"})
_WAITING_FEEDER_STATES = frozenset({"eligible", "waiting-capacity", "waiting-blocked"})
_TICKET_TYPE_MAP = {
    "feature": "feature",
    "bug-fix": "bug fix",
    "refactoring": "refactor",
    "perf-issue": "perf",
}
_PREFIX_TYPE_MAP = {
    "feat": "feature",
    "fix": "bug fix",
    "refactor": "refactor",
    "perf": "perf",
    "docs": "docs",
}
_TITLE_PREFIX = re.compile(
    r"^(?P<kind>" + "|".join(CONVENTIONAL_TYPES) + r")(?:\([^)]+\))?!?:[ \t]*(?P<rest>\S.*)$",
    re.IGNORECASE,
)


def _row_issue(row: Mapping[str, Any]) -> str:
    source = row.get("source")
    if isinstance(source, str) and source:
        return source.removeprefix("#")
    return str(row["ticket_id"])


def _row_priority(row: Mapping[str, Any]) -> tuple[int, int, str]:
    if row.get("state") == "abandoned":
        rank = 0
    elif row.get("shipped_how"):
        rank = 2
    else:
        rank = 1
    tid = str(row.get("ticket_id") or "")
    return (rank, int(tid) if tid.isdigit() else 0, tid)


def _ny_date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(NEW_YORK).date()
    seconds = epoch.cell(value)
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, tz=NEW_YORK).date()


def _parse_title_and_type(raw_title: object, ticket_type: object) -> tuple[str, str | None]:
    text = str(raw_title).strip() if raw_title is not None else ""
    prefix_kind: str | None = None
    match = _TITLE_PREFIX.match(text)
    if match is not None:
        prefix_kind = match.group("kind").lower()
        text = match.group("rest").strip()
    if len(text) > TITLE_LIMIT:
        text = text[: TITLE_LIMIT - 1] + "…"

    resolved_type: str | None = None
    if isinstance(ticket_type, str):
        resolved_type = _TICKET_TYPE_MAP.get(ticket_type.strip().lower())
    if resolved_type is None and prefix_kind is not None:
        resolved_type = _PREFIX_TYPE_MAP.get(prefix_kind)
    return text, resolved_type


def _ticket_state(
    item: Mapping[str, Any] | None, row: Mapping[str, Any] | None
) -> str | None:
    if row is not None and row.get("state") == "abandoned":
        return None
    shipped = bool(row is not None and row.get("shipped_how"))
    if item is not None and item.get("state") in _EXCLUDED_FEEDER_STATES and not shipped:
        return None
    if shipped:
        return "done"
    if (row is not None and row.get("wait")) or (
        item is not None and item.get("state") == "refused-intake"
    ):
        return "needs-you"
    if row is None and item is not None and item.get("state") in _WAITING_FEEDER_STATES:
        return "waiting"
    return "progress"


def _done_days_ago(state: str, row: Mapping[str, Any] | None, now_date: date | None) -> int | None:
    if state != "done" or row is None or now_date is None:
        return None
    shipped_date = _ny_date(row.get("shipped_at"))
    if shipped_date is None:
        return None
    return max(0, (now_date - shipped_date).days)


def _issue_number(issue: str) -> tuple[int, str]:
    return (int(issue) if issue.isdigit() else 0, issue)


def _split_parent_of(item: Mapping[str, Any] | None) -> str | None:
    if item is None:
        return None
    raw = item.get("split_parent")
    if raw is None:
        return None
    cleaned = str(raw).removeprefix("#").strip()
    return cleaned or None


def _top_of(join_key: tuple[str, str], parents: Mapping[tuple[str, str], str]) -> tuple[str, str]:
    seen = {join_key}
    while (parent := parents.get(join_key)) is not None:
        nxt = (join_key[0], parent)
        if nxt in seen:
            break
        seen.add(nxt)
        join_key = nxt
    return join_key


def _rolled_up_state(states: list[str]) -> str:
    if all(state == "done" for state in states):
        return "done"
    for state in ("needs-you", "progress"):
        if state in states:
            return state
    return "waiting"


def tree_tickets(
    items: Iterable[Mapping[str, Any]],
    rows: Iterable[Mapping[str, Any]],
    filings: Iterable[Mapping[str, Any]],
    *,
    now: float | int | datetime,
) -> list[dict[str, Any]]:
    items_by_id: dict[tuple[str, str], Mapping[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for item in items:
        join_key = (str(item["repo"]).casefold(), str(item["issue"]).removeprefix("#"))
        if join_key not in items_by_id:
            order.append(join_key)
        items_by_id[join_key] = item

    rows_by_id: dict[tuple[str, str], Mapping[str, Any]] = {}
    rows_for_id: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    issue_of_ticket_id: dict[tuple[str, str], str] = {}
    for row in rows:
        repo_cf = str(row["repo"]).casefold()
        join_key = (repo_cf, _row_issue(row))
        issue_of_ticket_id[(repo_cf, str(row["ticket_id"]).strip().removeprefix("#"))] = join_key[1]
        rows_for_id.setdefault(join_key, []).append(row)
        existing = rows_by_id.get(join_key)
        if existing is None:
            if join_key not in items_by_id:
                order.append(join_key)
            rows_by_id[join_key] = row
        elif _row_priority(row) >= _row_priority(existing):
            rows_by_id[join_key] = row

    leftover_repo: dict[tuple[str, str], str] = {}
    leftover_source: dict[tuple[str, str], str] = {}
    for filing in filings:
        number = filing.get("issue_number")
        if number is None or filing.get("status") not in ("filed", "commented"):
            continue
        repo = str(filing["repo"])
        join_key = (repo.casefold(), str(number).removeprefix("#"))
        if join_key in leftover_source:
            continue
        leftover_repo[join_key] = repo
        leftover_source[join_key] = str(filing["ticket_id"]).strip().removeprefix("#")
        if join_key not in items_by_id and join_key not in rows_by_id:
            order.append(join_key)

    parents: dict[tuple[str, str], str] = {}
    for join_key, item in items_by_id.items():
        parent = _split_parent_of(item)
        if parent is not None:
            parents[join_key] = parent

    now_date = _ny_date(now)
    tiles: dict[tuple[str, str], dict[str, Any]] = {}
    for join_key in order:
        item = items_by_id.get(join_key)
        row = rows_by_id.get(join_key)
        if item is None and row is None:
            repo = leftover_repo[join_key]
            issue = join_key[1]
            tiles[join_key] = {
                "key": f"{repo}#{issue}",
                "address": f"{repo}#{issue}",
                "label": f"{repo.rsplit('/', 1)[-1]}#{issue}",
                "title": "",
                "type": None,
                "state": "not-started",
                "done_days_ago": None,
                "shipped": None,
            }
            continue
        state = _ticket_state(item, row)
        if state is None:
            continue
        issue = join_key[1]
        primary = row if row is not None else item
        repo = str(primary["repo"])
        tracker = (row.get("tracker") if row is not None else None) or (
            item.get("tracker") if item is not None else None
        )
        raw_title = (item.get("title") if item is not None else None) or (
            row.get("title") if row is not None else None
        )
        title, resolved_type = _parse_title_and_type(
            raw_title, item.get("ticket_type") if item is not None else None
        )
        tiles[join_key] = {
            "key": f"{repo}#{issue}",
            "address": f"{row['repo']}#{row['ticket_id']}" if row is not None else f"{repo}#{issue}",
            "label": issue if tracker == "linear" else f"{repo.rsplit('/', 1)[-1]}#{issue}",
            "title": title,
            "type": resolved_type,
            "state": state,
            "done_days_ago": _done_days_ago(state, row, now_date),
            "shipped": epoch.cell(row.get("shipped_at")) if state == "done" and row is not None else None,
            "tracker": tracker,
        }

    split_again = {(join_key[0], parent) for join_key, parent in parents.items()}
    tops: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for join_key in order:
        top = _top_of(join_key, parents)
        members = tops.setdefault(top, [])
        if top != join_key and (join_key in tiles or join_key in split_again):
            members.append(join_key)

    built: list[tuple[tuple[str, str], dict[str, Any], list[Mapping[str, Any]]]] = []
    fold_to: dict[tuple[str, str], str] = {}
    for top, slices in tops.items():
        own = tiles.get(top)
        own_item = items_by_id.get(top)
        slices.sort(key=lambda join_key: _issue_number(join_key[1]))
        slice_tiles = [tiles[k] for k in slices if k in tiles and k not in split_again] or [
            tiles[k] for k in slices if k in tiles
        ]
        if slice_tiles:
            state = _rolled_up_state([tile["state"] for tile in slice_tiles])
            pending = [tile for tile in slice_tiles if tile["state"] != "done"]
            if pending:
                address = pending[0]["address"]
                done_days_ago = None
            else:
                last = max(slice_tiles, key=lambda tile: tile["shipped"] or 0)
                address = last["address"]
                days = [tile["done_days_ago"] for tile in slice_tiles if tile["done_days_ago"] is not None]
                done_days_ago = min(days) if days else None
            base = own or slice_tiles[0]
            repo = base["key"].rsplit("#", 1)[0]
            first = next(k for k in slices if k in tiles or k in items_by_id)
            meta_item = own_item or (None if first in tiles else items_by_id[first])
            if meta_item is not None:
                title, resolved_type = _parse_title_and_type(
                    meta_item.get("title"), meta_item.get("ticket_type")
                )
            else:
                title, resolved_type = tiles[first]["title"], tiles[first]["type"]
            tile = {
                "key": f"{repo}#{top[1]}",
                "address": address,
                "label": f"{repo.rsplit('/', 1)[-1]}#{top[1]}",
                "title": title,
                "type": resolved_type,
                "state": state,
                "done_days_ago": done_days_ago,
                "tracker": base.get("tracker"),
            }
        elif own is not None:
            tile = own
        else:
            continue
        members = [top, *slices]
        for join_key in members:
            fold_to[join_key] = tile["key"]
        built.append((top, tile, [items_by_id[k] for k in members if k in items_by_id]))

    by_issue: dict[tuple[str, str], str] = {}
    by_pr: dict[tuple[str, str], str] = {}
    linear_by_key: dict[str, str | None] = {}
    for join_key, key in fold_to.items():
        repo_cf, issue = join_key
        by_issue[join_key] = key
        tile = tiles.get(join_key)
        tracker = tile.get("tracker") if tile is not None else None
        if tracker == "linear":
            linear_by_key[issue] = None if issue in linear_by_key else key
        for tracked_row in rows_for_id.get(join_key, ()):
            if tracked_row.get("state") == "abandoned":
                continue
            pr = tracked_row.get("pr")
            if pr is not None:
                pr_text = str(pr).strip().removeprefix("#").strip()
                if pr_text:
                    by_pr.setdefault((repo_cf, pr_text), key)
            row_tracker = tracked_row.get("tracker") or tracker
            if row_tracker != "linear":
                tid_text = str(tracked_row["ticket_id"]).strip().removeprefix("#").strip()
                if tid_text:
                    by_pr.setdefault((repo_cf, tid_text), key)

    def resolve(ref_repo: object, ref_key: object, ref_tracker: object = None) -> str | None:
        ref_repo_cf = str(ref_repo).casefold()
        norm_key = str(ref_key).strip().removeprefix("#").strip()
        target = by_issue.get((ref_repo_cf, norm_key)) or by_pr.get((ref_repo_cf, norm_key))
        if target is None and ref_tracker == "linear":
            target = linear_by_key.get(norm_key)
        return target

    result: list[dict[str, Any]] = []
    for top, tile, member_items in built:
        ticket_key = tile["key"]
        source_tid = leftover_source.get(top)
        refs = [] if source_tid is None else [resolve(top[0], source_tid)]
        orphaned = refs == [None]
        for item in () if orphaned else member_items:
            for ref in item.get("depends_on") or ():
                if isinstance(ref, (list, tuple)) and len(ref) == 3:
                    refs.append(resolve(ref[1], ref[2], ref[0]))
        depends_on: list[str] = []
        for target in refs:
            if target is not None and target != ticket_key and target not in depends_on:
                depends_on.append(target)
        if source_tid is not None:
            source_issue = issue_of_ticket_id.get((top[0], source_tid), source_tid)
            title = f"Fixes left by the review of #{source_issue}"
        else:
            title = tile["title"]
        result.append(
            {
                "key": ticket_key,
                "address": tile["address"],
                "label": tile["label"],
                "title": title,
                "type": tile["type"],
                "state": tile["state"],
                "leftover": source_tid is not None,
                "depends_on": depends_on,
                "done_days_ago": tile["done_days_ago"],
            }
        )
    return result


def _key_sort_key(key: str) -> tuple[int, int, str, str, str]:
    repo, sep, issue = key.rpartition("#")
    if not sep:
        repo, issue = "", key
    if issue.isascii() and issue.isdigit():
        return (0, int(issue), "", repo.casefold(), key)
    return (1, 0, issue, repo.casefold(), key)


def _is_older_done(ticket: Mapping[str, Any]) -> bool:
    if ticket["state"] != "done":
        return False
    days_ago = ticket.get("done_days_ago")
    return days_ago is None or days_ago >= DONE_WINDOW_DAYS


def _chain_group(members: Iterable[Mapping[str, Any]]) -> int:
    states = {ticket["state"] for ticket in members}
    if states & _ACTIVE_STATES:
        return 0
    if any(state != "done" for state in states):
        return 1
    return 2


def _public_ticket(ticket: Mapping[str, Any], listed_keys: set[str]) -> dict[str, Any]:
    key = str(ticket["key"])
    depends_on: list[str] = []
    for dep in ticket.get("depends_on") or ():
        if dep in listed_keys and dep != key and dep not in depends_on:
            depends_on.append(dep)
    return {
        "key": key,
        "address": ticket["address"],
        "label": ticket["label"],
        "title": ticket["title"],
        "type": ticket["type"],
        "state": ticket["state"],
        "leftover": ticket["leftover"],
        "depends_on": depends_on,
        "done_days_ago": ticket["done_days_ago"],
    }


def tree_chains(tickets: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    by_key: dict[str, Mapping[str, Any]] = {}
    for ticket in tickets:
        key = str(ticket["key"])
        if key not in by_key:
            by_key[key] = ticket
    if not by_key:
        return {"days": 0, "chains": []}

    neighbors: dict[str, list[str]] = {key: [] for key in by_key}
    for key, ticket in by_key.items():
        for dep in ticket.get("depends_on") or ():
            if dep in by_key and dep != key:
                neighbors[key].append(dep)
                neighbors[dep].append(key)

    visited: set[str] = set()
    entries: list[tuple[int, int | None, dict[str, Any]]] = []
    for start in by_key:
        if start in visited:
            continue
        component: set[str] = set()
        stack = [start]
        visited.add(start)
        while stack:
            current = stack.pop()
            component.add(current)
            for nxt in neighbors[current]:
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)

        roots = sorted(
            (
                key
                for key in component
                if not any(
                    dep in component and dep != key
                    for dep in (by_key[key].get("depends_on") or ())
                )
            ),
            key=_key_sort_key,
        )
        if roots:
            root_key = roots[0]
            more = len(roots) - 1
        else:
            root_key = min(component, key=_key_sort_key)
            more = 0
        root = by_key[root_key]

        listed_keys = {key for key in component if not _is_older_done(by_key[key])}
        older_done = len(component) - len(listed_keys)
        published_tickets = [
            _public_ticket(by_key[key], listed_keys)
            for key in sorted(listed_keys, key=_key_sort_key)
        ]
        group = _chain_group(by_key[key] for key in component)
        last_shipped: int | None = None
        if group == 2:
            done_days = [
                by_key[key]["done_days_ago"]
                for key in component
                if by_key[key].get("done_days_ago") is not None
            ]
            last_shipped = min(done_days) if done_days else None

        entries.append(
            (
                group,
                last_shipped,
                {
                    "id": root_key,
                    "name": root["title"],
                    "more": more,
                    "type": root["type"],
                    "older_done": older_done,
                    "tickets": published_tickets,
                },
            )
        )

    unfinished_done_days = [
        ticket["done_days_ago"]
        for group, _, chain in entries
        if group < 2
        for ticket in chain["tickets"]
        if ticket["state"] == "done" and ticket["done_days_ago"] is not None
    ]
    finished_cutoff = max(unfinished_done_days, default=0)

    published = [
        (group, chain)
        for group, last_shipped, chain in entries
        if group < 2 or (last_shipped is not None and last_shipped <= finished_cutoff)
    ]
    published.sort(key=lambda item: (item[0], _key_sort_key(item[1]["id"])))
    chains = [chain for _, chain in published]

    listed_done_days = [
        ticket["done_days_ago"]
        for chain in chains
        for ticket in chain["tickets"]
        if ticket["state"] == "done" and ticket["done_days_ago"] is not None
    ]
    days = max(listed_done_days) + 1 if listed_done_days else 0
    return {"days": days, "chains": chains}
