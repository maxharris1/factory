"""The Backlog gate model (#2442): one row per blocker, what it starts, and who can clear it.

Who can clear a gate follows SPEC section 7, one resolver per row of its table.
"""

from __future__ import annotations

import re
from typing import Callable, NamedTuple

from lib.dashboard_pages.cockpit import inbox_tickets

_LINEAR = re.compile(r"[A-Z][A-Z0-9]*-[1-9][0-9]*")
_WAITING = ("waiting-blocked", "waiting-capacity")


class Who(NamedTuple):
    kind: str
    text: str
    detail: str | None
    href: str | None
    bot: str | None


class Gate(NamedTuple):
    key: str
    blocker: dict | None
    who: Who
    starts: list[dict]
    then: list[dict]


class _Context(NamedTuple):
    you: frozenset[str]
    driver: frozenset[str]
    running: dict[str, str]
    tickets: dict[str, str | None]
    waiting: frozenset[str]
    repos: frozenset[str]


def ticket_key(repo: str, ticket_id: str) -> str:
    if _LINEAR.fullmatch(ticket_id):
        return ticket_id
    return f"{repo.casefold()}#{ticket_id}"


def _row_key(row: dict) -> str:
    source = row.get("source")
    return ticket_key(row["repo"], source.removeprefix("#") if source else row["ticket_id"])


def _item_key(item: dict) -> str:
    return ticket_key(item["repo"], item["issue"])


def _blocker_key(entry: dict) -> str:
    ref = entry["ref"]
    if _LINEAR.fullmatch(ref):
        return ref
    repo, _, number = ref.rpartition("#")
    return ticket_key(repo, number)


def _context(snapshot: dict, items: list[dict]) -> _Context:
    tickets = snapshot.get("tickets") or []
    return _Context(
        you=frozenset(_row_key(row) for row in inbox_tickets(snapshot)),
        driver=frozenset(_row_key(row) for row in snapshot.get("driver_inbox") or []),
        running={_row_key(row): row.get("recipient") for row in snapshot.get("running") or []},
        tickets={_row_key(row): row.get("state") for row in tickets},
        waiting=frozenset(_item_key(item) for item in items if item.get("state") in _WAITING),
        repos=frozenset(
            str(row.get("repo") or "").casefold()
            for row in [*(snapshot.get("projects") or []), *items, *tickets]
        ),
    )


_UNKNOWN = Who("unknown", "unknown", None, None, None)


def _unknown(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    return _UNKNOWN if blocker is None or blocker.get("note") in ("status unreadable", "not found") else None


def _holder(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    return Who("holder", blocker["ref"], blocker["path"], None, None) if blocker["kind"] == "file" else None


def _you(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    return Who("you", "you", None, "inbox.html", None) if key in ctx.you else None


def _driver(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    return Who("driver", "the driver", None, None, None) if key in ctx.driver else None


def _bot(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    if key not in ctx.running:
        return None
    recipient = ctx.running[key]
    return Who("bot", f"{recipient} working on it", None, None, recipient)


def _factory(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    if key in ctx.tickets:
        return Who("factory", "the factory", ctx.tickets[key], None, None)
    return Who("factory", "the factory", "its own gate", None, None) if key in ctx.waiting else None


def _nobody(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    if _LINEAR.fullmatch(key) or key.rpartition("#")[0] in ctx.repos:
        return Who("nobody", "nobody yet", None, None, None)
    return None


_WHO: tuple[Callable[[_Context, str, dict | None], Who | None], ...] = (
    _unknown, _holder, _you, _driver, _bot, _factory, _nobody,
)


def gates(snapshot: dict) -> list[Gate]:
    items = (snapshot.get("feeder") or {}).get("items") or []
    blocked = [item for item in items if item.get("state") == "waiting-blocked"]
    ctx = _context(snapshot, items)
    rows: dict[tuple | None, tuple[str, dict | None, list[dict]]] = {}
    for item in blocked:
        for entry in item["blocked_by"] or [None]:
            key = _blocker_key(entry) if entry else ""
            identity = (entry["kind"], key, entry["path"]) if entry else None
            rows.setdefault(identity, (key, entry, []))[2].append(item)

    def then(starts: list[dict]) -> list[dict]:
        released = {_item_key(item) for item in starts}
        return [
            item for item in blocked
            if item not in starts and any(_blocker_key(entry) in released for entry in item["blocked_by"])
        ]

    out = [
        Gate(key, entry, next(filter(None, (resolve(ctx, key, entry) for resolve in _WHO)), _UNKNOWN),
             starts, then(starts))
        for key, entry, starts in rows.values()
    ]
    return sorted(out, key=lambda gate: (-len(gate.starts), gate.key))
