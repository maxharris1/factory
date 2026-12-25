"""Which tickets of a shared repo belong to this Factory (docs/architecture/ownership.md).

Several people's Factories can work in one repo (`shared_repo: true` in orch.yml). There a
Factory acts only on tickets in its own `owned_tickets` table. A row is written by the feeder
when it takes a ticket, by `orch ownership seed` and `orch ownership takeover`, and once per
repo by `activate`, for the tickets that were already open when the repo became shared.
Discovery never writes one: `ticket_state` and `tracked_tickets` say what was seen, not whose
it is.

A pull request also names its Factory in its body: `<!-- factory-owner: alice -->`, or
`<!-- factory-owner: none; from: alice -->` once alice's Factory has let it go. Another
Factory's marker outranks a row here.

The table belongs to one installation. A copy of the database on another machine owns nothing
until `orch ownership adopt-database`.

This module reads and writes only the database. Callers own the transaction.
"""

from __future__ import annotations

import functools
import os
import re
import socket
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from dataclasses import astuple, dataclass, fields
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal

OWNER_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
NO_OWNER = "none"  # in a marker: let go, and not taken over yet

TABLE = "owned_tickets"
REPOS_TABLE = "ownership_repos"
INSTANCE_TABLE = "ownership_instance"
INSTALLATION_ENV = "FACTORY_INSTALLATION_ID"
_MACHINE_ID_FILES = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))

State = Literal["owned", "unconfirmed", "handing-off", "released"]
Source = Literal["feeder", "seed", "takeover", "activation"]
OWNED: Final = "owned"
UNCONFIRMED: Final = "unconfirmed"  # open when the repo became shared; `seed` settles it
HANDING_OFF: Final = "handing-off"  # reassigned; a running job may finish, nothing new starts
RELEASED: Final = "released"
ACTIVE = (OWNED, UNCONFIRMED)

_MARKER = re.compile(r"<!--\s*factory-owner:(?P<value>[^>]*?)-->", re.IGNORECASE)
_MARKER_VALUE = re.compile(r"(?P<owner>[a-z0-9-]+)(?:\s*;\s*from:\s*(?P<source>[a-z0-9-]+))?", re.ASCII)
_FENCE = re.compile(r" {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)")
_CODE_SPAN = re.compile(r"((?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`))")
_BRANCH_KEY = re.compile(r"(?<![a-z0-9])[a-z][a-z0-9]{0,9}-[1-9][0-9]*(?![a-z0-9])")
UNREADABLE = "?"
HELD = "held"  # note of an active row whose pull request needs a person; nothing new starts
TAKING = "takeover under way"  # note of a row until its takeover is complete
SET_ASIDE = "before-takeover"  # handled_comments outcome: said before this Factory took the ticket


@dataclass(frozen=True)
class Marker:
    owner: str  # a slug, NO_OWNER after a handoff, or UNREADABLE
    source: str | None = None  # who let it go


def _lines(body: str) -> tuple[list[tuple[str, bool]], bool]:
    """(line, whether it is shown as code or a quote) of a Markdown text, and whether a code
    fence is still open at its end."""
    found, fence = [], ""
    for line in body.splitlines(keepends=True):
        match = _FENCE.fullmatch(line.rstrip("\r\n"))
        if fence:
            found.append((line, True))
            if match is not None and match["fence"].startswith(fence) and not match["info"].strip():
                fence = ""
        elif match is not None and not (match["fence"][0] == "`" and "`" in match["info"]):
            fence = match["fence"]
            found.append((line, True))
        else:
            found.append((line, line.lstrip(" ").startswith(">")))
    return found, bool(fence)


def markers(body: str | None) -> frozenset[Marker]:
    """The distinct owner markers in a pull request's body: each on a line of its own. One in a
    code block, a quote or a sentence is an example."""
    found = set()
    for line, shown in _lines(body or "")[0]:
        match = None if shown else _MARKER.fullmatch(line.strip())
        if match is not None:
            value = _MARKER_VALUE.fullmatch(match["value"].strip())
            found.add(Marker(UNREADABLE) if value is None else Marker(value["owner"], value["source"]))
    return frozenset(found)


def marker_line(slug: str) -> str:
    return f"<!-- factory-owner: {slug} -->"


def released_line(slug: str) -> str:
    return f"<!-- factory-owner: {NO_OWNER}; from: {slug} -->"


def without_markers(text: str) -> str:
    """text with no owner marker, except those shown as code or a quote."""
    while (cleaned := "".join(line if shown else _unmarked(line) for line, shown in _lines(text)[0])) != text:
        text = cleaned
    return text


def _unmarked(line: str) -> str:
    if _MARKER.fullmatch(line.strip()):
        return ""
    at, kept = 0, []
    for span in _CODE_SPAN.finditer(line):
        kept += [_MARKER.sub("", line[at:span.start()]), span[0]]
        at = span.end()
    return "".join((*kept, _MARKER.sub("", line[at:])))


def with_marker(body: str, line: str) -> str:
    """body with `line` as its only owner marker: last, or first when a code block never ends."""
    text = without_markers(body).rstrip()
    parts = (line, text) if _lines(text)[1] else (text, line)
    return "\n\n".join(filter(None, parts)) + "\n"


def foreign_marker(body: str | None, slug: str) -> str | None:
    """Why the body says the pull request is not slug's, or None. No marker is None."""
    found = markers(body)
    if not found or found == {Marker(slug)}:
        return None
    if len(found) > 1:
        return "its pull request carries several factory-owner markers"
    (only,) = found
    if only.owner == NO_OWNER:
        return f"its pull request was let go by {only.source or 'its Factory'}"
    if only.owner == UNREADABLE:
        return "its pull request carries a factory-owner marker that cannot be read"
    return f"its pull request belongs to {only.owner}'s Factory"


# -- this installation ---------------------------------------------------------------


@functools.cache
def _machine_id() -> str:
    for path in _MACHINE_ID_FILES:
        try:
            if value := path.read_text(encoding="ascii").strip():
                return value
        except (OSError, UnicodeError):
            continue
    return f"host:{socket.gethostname()}"


def installation_id() -> str:
    """This machine's id for the database's binding. A hash: the machine id itself is private.

    It comes from the machine and not from a file of ours, because people copy the settings
    folder and the database between machines. FACTORY_INSTALLATION_ID overrides it."""
    return sha256(f"factory:{os.environ.get(INSTALLATION_ENV) or _machine_id()}".encode()).hexdigest()[:32]


# -- tables --------------------------------------------------------------------------


@dataclass(frozen=True)
class Owned:
    repo: str
    issue: str  # GitHub issue number, Linear identifier, or `pr:<n>` when no issue is known
    ticket_id: str | None  # the dispatcher's key: the Linear identifier, or the PR number
    slug: str
    state: State
    source: Source
    pr_number: str | None
    branch: str | None
    linear_id: str | None
    start_sha: str | None  # the tip this Factory gave the branch before its PR was open
    claimed_at: float
    changed_at: float
    note: str | None
    settled_at: float | None = None  # when its build was over: from then on an assignee is a reviewer

    @property
    def active(self) -> bool:
        return self.state in ACTIVE


_COLUMNS = tuple(field.name for field in fields(Owned))


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def ensure_tables(connection: sqlite3.Connection) -> None:
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
            repo TEXT NOT NULL,
            issue TEXT NOT NULL,
            ticket_id TEXT,
            slug TEXT NOT NULL,
            state TEXT NOT NULL,
            source TEXT NOT NULL,
            pr_number TEXT,
            branch TEXT,
            linear_id TEXT,
            start_sha TEXT,
            claimed_at REAL NOT NULL,
            changed_at REAL NOT NULL,
            note TEXT,
            settled_at REAL,
            PRIMARY KEY (repo, issue)
        )
        """
    )
    connection.execute(f"CREATE INDEX IF NOT EXISTS {TABLE}_ticket ON {TABLE} (repo, ticket_id)")
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {REPOS_TABLE} "
        "(repo TEXT PRIMARY KEY, activated_at REAL NOT NULL, seeded_at REAL)"
    )
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {INSTANCE_TABLE} (id INTEGER PRIMARY KEY CHECK (id = 1), "
        "instance_id TEXT NOT NULL, slug TEXT NOT NULL, bound_at REAL NOT NULL)"
    )


def binding_fault(connection: sqlite3.Connection, slug: str | None = None) -> str | None:
    """Why this installation may not act for the database's tickets, or None."""
    if not _has_table(connection, INSTANCE_TABLE):
        return None
    row = connection.execute(f"SELECT instance_id, slug FROM {INSTANCE_TABLE}").fetchone()
    if row is None:
        return None
    if row[0] != installation_id():
        return (
            "this database belongs to a Factory on another machine; stop that one for good, "
            "then run orch ownership adopt-database here"
        )
    if slug is not None and row[1] != slug:
        return f"this database belongs to {row[1]}, but factory_owner is {slug}; set factory_owner back"
    return None


def bind(connection: sqlite3.Connection, slug: str, now: float, *, adopt: bool = False) -> str | None:
    """Tie an unbound database to this installation, or with `adopt` move it here."""
    ensure_tables(connection)
    connection.execute(
        f"INSERT OR IGNORE INTO {INSTANCE_TABLE} VALUES (1, ?, ?, ?)", (installation_id(), slug, now)
    )
    if adopt:
        connection.execute(
            f"UPDATE {INSTANCE_TABLE} SET instance_id = ?, bound_at = ?", (installation_id(), now)
        )
    return binding_fault(connection, slug)


def shared_repos(connection: sqlite3.Connection) -> frozenset[str]:
    """Repos (lowercased) the last poll had as shared."""
    if not _has_table(connection, REPOS_TABLE):
        return frozenset()
    return frozenset(str(row[0]) for row in connection.execute(f"SELECT repo FROM {REPOS_TABLE}"))


def _owned(row: Iterable[object]) -> Owned:
    return Owned(*row)  # type: ignore[arg-type]


def rows(connection: sqlite3.Connection, repo: str | None = None, *, states: Collection[str] = ()) -> list[Owned]:
    if not _has_table(connection, TABLE):
        return []
    where, args = ["1"], []
    if repo is not None:
        where.append("repo = ?")
        args.append(repo.lower())
    if states:
        where.append(f"state IN ({','.join('?' * len(states))})")
        args += states
    found = connection.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM {TABLE} WHERE {' AND '.join(where)} ORDER BY repo, claimed_at, issue", args
    ).fetchall()
    return [_owned(row) for row in found]


def _one(connection: sqlite3.Connection, repo: str, where: str, *args: object) -> Owned | None:
    if not _has_table(connection, TABLE):
        return None
    row = connection.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM {TABLE} WHERE repo = ? AND ({where}) "
        f"ORDER BY state = '{RELEASED}', changed_at DESC LIMIT 1", (repo.lower(), *args),
    ).fetchone()
    return None if row is None else _owned(row)


def by_issue(connection: sqlite3.Connection, repo: str, issue: str) -> Owned | None:
    return _one(connection, repo, "issue = ?", issue)


def by_ticket(connection: sqlite3.Connection, repo: str, ticket_id: str) -> Owned | None:
    return _one(connection, repo, "ticket_id = ?", ticket_id)


def by_number(connection: sqlite3.Connection, repo: str, number: str) -> Owned | None:
    """The row whose pull request or GitHub issue is `number`."""
    return _one(connection, repo, "pr_number = ? OR issue IN (?, ?)", number, number, f"pr:{number}")


def by_branch(connection: sqlite3.Connection, repo: str, branch: str) -> Owned | None:
    return _one(connection, repo, "branch = ?", branch)


def by_linear_id(connection: sqlite3.Connection, linear_id: str) -> Owned | None:
    if not _has_table(connection, TABLE):
        return None
    row = connection.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM {TABLE} WHERE linear_id = ? "
        f"ORDER BY state = '{RELEASED}', changed_at DESC LIMIT 1", (linear_id,),
    ).fetchone()
    return None if row is None else _owned(row)


def put(
    connection: sqlite3.Connection, repo: str, issue: str, *, slug: str, state: State, source: Source, now: float,
    ticket_id: str | None = None, pr_number: str | None = None, branch: str | None = None,
    linear_id: str | None = None, start_sha: str | None = None, note: str | None = None,
) -> None:
    """Write the whole row; whatever it said before is gone, and any other row of the pull request."""
    ensure_tables(connection)
    restore(connection, Owned(
        repo.lower(), issue, ticket_id, slug, state, source, pr_number, branch, linear_id, start_sha, now, now, note
    ))
    connection.execute(
        f"DELETE FROM {TABLE} WHERE repo = ? AND pr_number = ? AND issue != ?", (repo.lower(), pr_number, issue)
    )


def restore(connection: sqlite3.Connection, row: Owned) -> None:
    connection.execute(
        f"INSERT OR REPLACE INTO {TABLE} ({', '.join(_COLUMNS)}) VALUES ({','.join('?' * len(_COLUMNS))})",
        astuple(row),
    )


def remove(connection: sqlite3.Connection, row: Owned) -> None:
    connection.execute(f"DELETE FROM {TABLE} WHERE repo = ? AND issue = ?", (row.repo, row.issue))


def update(connection: sqlite3.Connection, row: Owned, now: float, **values: object) -> None:
    names = ", ".join(f"{name} = ?" for name in values)
    connection.execute(
        f"UPDATE {TABLE} SET {names}, changed_at = ? WHERE repo = ? AND issue = ?",
        (*values.values(), now, row.repo, row.issue),
    )


def forget(connection: sqlite3.Connection, repo: str, issue: str) -> None:
    """Drop a claim that never reached GitHub or Linear."""
    connection.execute(
        f"DELETE FROM {TABLE} WHERE repo = ? AND issue = ? AND source = 'feeder' AND pr_number IS NULL "
        "AND state = ?", (repo.lower(), issue, OWNED),
    )


def names_ticket(branch: str, issue: str) -> bool:
    """Whether a branch is some Factory's or person's for the ticket. Linear puts the identifier
    in the name it proposes, before the title: a later one is a ticket the title mentions."""
    if issue.isdigit():
        return re.fullmatch(rf"factory/(?:[a-z0-9-]+/)?issue-{issue}", branch) is not None
    key = issue.lower()
    team = key.rpartition("-")[0] + "-"  # a path's other parts may look like keys: sam-2/app-1-title
    named = [found[0] for part in branch.lower().split("/") if (found := _BRANCH_KEY.search(part))]
    return [name for name in named if name.rpartition("-")[0] + "-" == team][-1:] == [key]


def replaced_by(connection: sqlite3.Connection, repo: str, issue: str, pr_number: str | None) -> list[Owned]:
    """The rows that `put` for this ticket and pull request takes the place of."""
    return [
        row for row in rows(connection, repo)
        if row.issue == issue or (pr_number is not None and row.pr_number == pr_number)
    ]


def pulls_of_others(connection: sqlite3.Connection, repo: str, issue: str) -> frozenset[str]:
    """The pull requests recorded for other tickets. A `pr:<n>` row may be this ticket's."""
    return frozenset(
        row.pr_number for row in rows(connection, repo)
        if row.pr_number is not None and row.issue not in (issue, f"pr:{row.pr_number}")
    )


# -- what may run ----------------------------------------------------------------------


class Blocked:
    """What this Factory may not work on now: read once, asked per ticket.

    On a shared repo that is a ticket another Factory has, one being handed off, one that was
    seen but never taken, and everything while the database belongs to another installation.
    Work that is not a ticket's (an upkeep pass, a device notice) is blocked only by the last."""

    def __init__(self, connection: sqlite3.Connection):
        self.repos = shared_repos(connection)
        self.fault = binding_fault(connection) if self.repos else None
        self._states: dict[tuple[str, str], str] = {}
        self._held: set[tuple[str, str]] = set()
        self._tracked: frozenset[tuple[str, str]] = frozenset()
        if not self.repos:
            return
        for row in rows(connection):
            if row.ticket_id is None or row.repo not in self.repos:
                continue
            key = (row.repo, row.ticket_id)
            if self._states.get(key) not in ACTIVE:
                self._states[key] = row.state
            if row.active and row.note in (HELD, TAKING):
                self._held.add(key)
        if _has_table(connection, "tracked_tickets"):
            self._tracked = frozenset(
                (str(repo).lower(), str(ticket)) for repo, ticket in
                connection.execute("SELECT repo, ticket_id FROM tracked_tickets")
                if str(repo).lower() in self.repos
            )

    def __call__(self, repo: str, ticket_id: str) -> bool:
        """No new job, review, ship or post for this ticket."""
        key = (repo.lower(), ticket_id)
        if key[0] not in self.repos:
            return False
        return key in self._held or self._not_active(key)

    def _not_active(self, key: tuple[str, str]) -> bool:
        if self.fault is not None:
            return True
        state = self._states.get(key)
        return key in self._tracked if state is None else state not in ACTIVE

    def unread(self, repo: str, ticket_id: str) -> bool:
        """Not even read: another Factory's. One being handed off is still read."""
        key = (repo.lower(), ticket_id)
        return key[0] in self.repos and self._not_active(key) and (
            self.fault is not None or self._states.get(key) != HANDING_OFF
        )


# -- a repo becomes shared ---------------------------------------------------------------

_LANDED = ("merged", "done")


def activate(connection: sqlite3.Connection, slug: str, repos: Mapping[str, str], now: float) -> list[str]:
    """Make the shared repos exactly `repos` (lowercased repo -> tracker); the repos that are new.

    The open tickets of a new one are this Factory's work in progress, taken before anyone
    recorded whose they are. They keep running as `unconfirmed` until `orch ownership seed`.
    A merged one is `owned`: only its closing steps are left."""
    ensure_tables(connection)
    before = shared_repos(connection)
    for repo in before - repos.keys():
        connection.execute(f"DELETE FROM {REPOS_TABLE} WHERE repo = ?", (repo,))
    new = sorted(repos.keys() - before)
    for repo in new:
        connection.execute(f"INSERT INTO {REPOS_TABLE} (repo, activated_at) VALUES (?, ?)", (repo, now))
        states = _workflow_states(connection, repo)
        for issue, ticket_id, pr_number, branch in _open_tickets(connection, repo, repos[repo], states):
            if by_issue(connection, repo, issue) is None and (
                ticket_id is None or by_ticket(connection, repo, ticket_id) is None
            ):
                state = OWNED if states.get(ticket_id or "") in _LANDED else UNCONFIRMED
                put(connection, repo, issue, slug=slug, state=state, source="activation", now=now,
                    ticket_id=ticket_id, pr_number=pr_number, branch=branch)
    return new


def _workflow_states(connection: sqlite3.Connection, repo: str) -> dict[str, str]:
    if not _has_table(connection, "ticket_state"):
        return {}
    return {str(ticket): str(state) for ticket, state in connection.execute(
        "SELECT ticket_id, workflow_state FROM ticket_state WHERE repo = ?", (repo,)
    )}


def _open_tickets(
    connection: sqlite3.Connection, repo: str, tracker: str, states: Mapping[str, str]
) -> list[tuple[str, str | None, str | None, str | None]]:
    """(issue, ticket_id, pr_number, branch) of every ticket tracked or being fed in repo."""
    fed: dict[str, tuple[str, str | None, str | None, str | None]] = {}
    found: dict[str, tuple[str, str | None, str | None, str | None]] = {}
    if _has_table(connection, "feeder_items"):
        for issue, ticket_id, pr_number, branch, state in connection.execute(
            "SELECT issue, ticket_id, pr_number, branch, state FROM feeder_items "
            "WHERE repo = ? AND branch IS NOT NULL AND state NOT IN ('closed', 'abandoned')", (repo,),
        ):
            entry = (str(issue), ticket_id, pr_number, branch)
            if ticket_id is not None:
                fed[str(ticket_id)] = entry
            if state != "done" and states.get(str(ticket_id)) not in (*_LANDED, "abandoned"):
                found[str(issue)] = entry
    if _has_table(connection, "tracked_tickets"):
        sources: dict[str, str | None] = {}
        if _has_table(connection, "ticket_sources"):
            sources = dict(connection.execute(
                "SELECT ticket_id, pr_number FROM ticket_sources WHERE repo = ?", (repo,)
            ).fetchall())
        for (ticket,) in connection.execute(
            "SELECT ticket_id FROM tracked_tickets WHERE repo = ?", (repo,)
        ).fetchall():
            if states.get(ticket) == "abandoned":
                continue
            linear = tracker == "linear"
            pr_number = sources.get(ticket) if linear else ticket
            entry = fed.get(ticket, (ticket if linear else f"pr:{ticket}", ticket, pr_number, None))
            found[entry[0]] = entry
    return list(found.values())


def seeded(connection: sqlite3.Connection, repo: str, now: float) -> None:
    connection.execute(f"UPDATE {REPOS_TABLE} SET seeded_at = ? WHERE repo = ?", (now, repo.lower()))
