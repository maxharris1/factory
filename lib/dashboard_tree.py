"""The snapshot's `tree` block: feeder links and filed leftovers joined into ticket chains.

Contract: docs/design/mission-control/tree-view/README.md ("Data").
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from lib.feeder import FEEDER_TABLE, last_feeder_poll
from lib.redact import _strip_control, redact
from lib.ticket_chains import TITLE_LIMIT, tree_chains, tree_tickets

LINK_COLUMNS = frozenset({"depends_on", "split_parent", "ticket_type"})
REF_LIMIT = 39 + 1 + 100 + 1 + 64


def _depends_on(cell: object) -> list[list[object]]:
    try:
        refs = json.loads(cell) if isinstance(cell, str) else None
    except ValueError:
        return []
    if isinstance(refs, list) and all(isinstance(ref, list) and len(ref) == 3 for ref in refs):
        return refs
    return []


def _items(connection: sqlite3.Connection) -> list[dict[str, Any]] | None:
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({FEEDER_TABLE})")}
    if not LINK_COLUMNS <= columns:
        return None
    rows = connection.execute(
        "SELECT repo, issue, tracker, title, state, depends_on, split_parent, ticket_type"
        f" FROM {FEEDER_TABLE}"
    )
    return [
        {**dict(zip(("repo", "issue", "tracker", "title", "state"), row[:5])),
         "depends_on": _depends_on(row[5]), "split_parent": row[6], "ticket_type": row[7]}
        for row in rows
    ]


def _redacted_titles(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {**row, "title": None if row.get("title") is None else redact(_strip_control(str(row["title"])))}
        for row in rows
    ]


def _filings(connection: sqlite3.Connection, tables: Collection[str]) -> list[dict[str, Any]]:
    if "followup_filings" not in tables:
        return []
    rows = connection.execute("SELECT repo, ticket_id, issue_number, status FROM followup_filings")
    return [dict(zip(("repo", "ticket_id", "issue_number", "status"), row)) for row in rows]


def tree(
    connection: sqlite3.Connection,
    tables: Collection[str],
    tickets: Iterable[Mapping[str, Any]],
    *,
    now: float,
) -> dict[str, Any] | None:
    """None before the feeder's first poll or while feeder_items lacks depends_on, split_parent or ticket_type."""
    from lib.dashboard import _clean

    if last_feeder_poll(connection) is None:
        return None
    items = _items(connection)
    if items is None:
        return None
    block = tree_chains(
        tree_tickets(
            _redacted_titles(items), _redacted_titles(tickets), _filings(connection, tables), now=now
        )
    )
    for chain in block["chains"]:
        chain["id"] = _clean(chain["id"], REF_LIMIT)
        chain["name"] = _clean(chain["name"], TITLE_LIMIT)
        for ticket in chain["tickets"]:
            for field in ("key", "address", "label"):
                ticket[field] = _clean(ticket[field], REF_LIMIT)
            ticket["title"] = _clean(ticket["title"], TITLE_LIMIT)
            ticket["depends_on"] = [_clean(key, REF_LIMIT) for key in ticket["depends_on"]]
    return block
