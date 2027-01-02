"""The feeder's SQLite tables and item states, and the reads and writes on them."""

from __future__ import annotations

import sqlite3

from lib import attention, epoch
from lib.dispatch.constants import TERMINAL_STATES
from lib.main_fix import MAIN_FIX_TABLE
from lib.pr_title import SOURCES_TABLE
from lib.queue import _has_table, ensure_priority_table, rank

FEEDER_TABLE = "feeder_items"
POLL_TABLE = "feeder_poll"  # one row: when the feeder last read intake
IDLE_TABLE = "feeder_idle_stalls"  # one row per project in an idle-blocked-ready stall
SPLIT_CURSOR_TABLE = "feeder_split_cursor"
SPLIT_UNSETTLED_TABLE = "feeder_split_unsettled"
STACK_RECOVERY_TABLE = "feeder_stack_recovery"  # one row per recovery tried

# eligible: seen this poll, not fed yet; waiting-capacity: no room for its
# harness this poll; feeding: some steps done; error: a step failed (retried
# next poll); fed: brief and go posted; done: fed and its job is queued;
# closed: its recorded PR was closed or merged before the feed finished;
# abandoned: its ticket was abandoned or its PR labelled orch:state/abandoned;
# it holds nothing and is never fed again;
# waiting-blocked: a blocker is not done or an in-flight ticket holds one of
# its paths or a conflicts-with edge (waiting_reason says which);
# refused-intake: its body fails the intake template (waiting_reason says how).
STATES = (
    "eligible",
    "waiting-capacity",
    "waiting-blocked",
    "refused-intake",
    "split-parent",
    "feeding",
    "error",
    "fed",
    "done",
    "closed",
    "abandoned",
)
FEED_NOT_BEGUN = "branch IS NULL"
UNSTARTED = ("eligible", "waiting-capacity", "waiting-blocked", "refused-intake", "split-parent")
NEVER_BEGUN = f"state IN ({', '.join(repr(state) for state in UNSTARTED)}) AND {FEED_NOT_BEGUN}"
IN_FLIGHT = ("feeding", "error")
FED = ("fed", "done")
FINAL = (*FED, "closed", "abandoned")
_FINAL_SQL = ",".join(f"'{state}'" for state in FINAL)
HOLDING = (*IN_FLIGHT, *FED)
_COLUMNS = (
    ("waiting_reason", "TEXT"),
    ("touches", "TEXT"),
    ("conflicts", "TEXT"),
    ("released", "INTEGER NOT NULL DEFAULT 0"),
    ("capped_release", "INTEGER NOT NULL DEFAULT 0"),
    ("tier", "INTEGER"),
    ("unblocks", "INTEGER NOT NULL DEFAULT 0"),
    ("base_branch", "TEXT"),
    ("own_tier", "INTEGER"),
    ("split_noted", "INTEGER NOT NULL DEFAULT 0"),
    ("target_source", "TEXT"),
    ("stack_parent_pr", "INTEGER"),
    ("stack_parent_branch", "TEXT"),
    ("stack_parent_head_at_feed", "TEXT"),
    ("pending_retarget", "TEXT"),
    ("retarget_at", "REAL"),
    ("depends_on", "TEXT"),
    ("split_parent", "TEXT"),
    ("split_origin", "TEXT"),
    ("split_origin_at", "REAL"),
    ("ticket_type", "TEXT"),
    ("verified_feed", "INTEGER NOT NULL DEFAULT 0"),
)


def _key_order(key: str) -> tuple[int, int, str]:
    """A ticket number sorts as a number (9 before 10), an identifier as text."""
    return (0, int(key), "") if key.isdigit() else (1, 0, key)


def ensure_tables(connection: sqlite3.Connection) -> None:
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {FEEDER_TABLE} (
            repo TEXT NOT NULL,
            issue TEXT NOT NULL,
            tracker TEXT NOT NULL,
            title TEXT NOT NULL,
            harness TEXT NOT NULL,
            state TEXT NOT NULL,
            urgent INTEGER NOT NULL DEFAULT 0,
            bug INTEGER NOT NULL DEFAULT 0,
            risk TEXT NOT NULL,
            issue_created_at REAL NOT NULL,
            branch TEXT,
            pr_number TEXT,
            ticket_id TEXT,
            brief_comment_id TEXT,
            go_comment_id TEXT,
            first_seen_at REAL NOT NULL,
            seen_at REAL NOT NULL,
            fed_at REAL,
            error TEXT,
            waiting_reason TEXT,
            touches TEXT,
            conflicts TEXT,
            released INTEGER NOT NULL DEFAULT 0,
            capped_release INTEGER NOT NULL DEFAULT 0,
            tier INTEGER,
            unblocks INTEGER NOT NULL DEFAULT 0,
            own_tier INTEGER,
            PRIMARY KEY (repo, issue)
        )
        """
    )
    present = {row[1] for row in connection.execute(f"PRAGMA table_info({FEEDER_TABLE})")}
    for name, kind in _COLUMNS:
        if name not in present:
            connection.execute(f"ALTER TABLE {FEEDER_TABLE} ADD COLUMN {name} {kind}")
    if "split_origin_at" not in present:
        connection.execute(
            f"UPDATE {FEEDER_TABLE} SET split_origin = COALESCE(split_origin, split_parent), split_origin_at = seen_at "
            "WHERE COALESCE(split_origin, split_parent) IS NOT NULL"
        )
    if "split_noted" not in present and _has_merge_states(connection):
        connection.execute(
            f"""
            UPDATE {FEEDER_TABLE} SET split_noted = 1
            WHERE tracker = 'github' AND EXISTS (
                SELECT 1 FROM ticket_state AS ticket
                WHERE lower(ticket.repo) = {FEEDER_TABLE}.repo
                  AND ticket.ticket_id = {FEEDER_TABLE}.ticket_id
                  AND ticket.workflow_state = 'merged'
            )
            """
        )
    attention.ensure_table(connection)
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {POLL_TABLE} "
        "(id INTEGER PRIMARY KEY CHECK (id = 1), at REAL NOT NULL)"
    )
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {SPLIT_CURSOR_TABLE} (repo TEXT PRIMARY KEY, at REAL NOT NULL)"
    )
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {SPLIT_UNSETTLED_TABLE} "
        "(repo TEXT NOT NULL, parent INTEGER NOT NULL, checked_at REAL NOT NULL, "
        "PRIMARY KEY (repo, parent))"
    )
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {STACK_RECOVERY_TABLE} "
        "(repo TEXT NOT NULL, ticket_id TEXT NOT NULL, blockers TEXT NOT NULL, head TEXT NOT NULL, "
        "queued INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (repo, ticket_id, blockers))"
    )
    ensure_priority_table(connection)
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {IDLE_TABLE} (repo TEXT PRIMARY KEY, since REAL NOT NULL, seen REAL NOT NULL)"
    )
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {MAIN_FIX_TABLE} (
            marker TEXT PRIMARY KEY,
            repo TEXT NOT NULL,
            base TEXT NOT NULL,
            state TEXT NOT NULL,
            issue INTEGER,
            last_head TEXT NOT NULL,
            filed_at REAL NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            claimed_by TEXT,
            claimed_at REAL
        )
        """
    )
    connection.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {MAIN_FIX_TABLE}_active ON {MAIN_FIX_TABLE} "
        "(repo, base) WHERE state IN ('filing', 'open')"
    )


def feeder_counts(connection: sqlite3.Connection) -> dict[str, int]:
    """eligible, fed, waiting_capacity and waiting_blocked among tickets
    eligible at the last poll."""
    counts = {"eligible": 0, "fed": 0, "waiting_capacity": 0, "waiting_blocked": 0}
    for row in feeder_items(connection):
        counts["eligible"] += 1
        if row["state"] in FED:
            counts["fed"] += 1
        elif row["state"] == "waiting-capacity":
            counts["waiting_capacity"] += 1
        elif row["state"] == "waiting-blocked":
            counts["waiting_blocked"] += 1
    return counts


def last_feeder_poll(connection: sqlite3.Connection) -> float | None:
    """When the feeder last read intake, or None when no feeder has run here."""
    if not _has_table(connection, POLL_TABLE):
        return None
    row = connection.execute(f"SELECT at FROM {POLL_TABLE}").fetchone()
    return None if row is None else epoch.read(row[0])


def _has_merge_states(connection: sqlite3.Connection) -> bool:
    if not _has_table(connection, "ticket_state"):
        return False
    columns = {row[1] for row in connection.execute("PRAGMA table_info(ticket_state)")}
    return {"repo", "ticket_id", "workflow_state"} <= columns


def _merged_issues(
    connection: sqlite3.Connection, repo: str, *, unnoted: bool = False
) -> frozenset[int]:
    if not _has_merge_states(connection):
        return frozenset()
    rows = connection.execute(
        f"""
        SELECT feed.issue FROM {FEEDER_TABLE} AS feed
        JOIN ticket_state AS ticket
          ON lower(ticket.repo) = feed.repo AND ticket.ticket_id = feed.ticket_id
        WHERE feed.repo = ? AND feed.tracker = 'github'
          AND ticket.workflow_state = 'merged'
        """ + (" AND feed.split_noted = 0" if unnoted else ""),
        (repo.lower(),),
    ).fetchall()
    return frozenset(int(issue) for (issue,) in rows if str(issue).isdigit())


def split_undecided(connection: sqlite3.Connection, repo: str, issue: int) -> bool:
    """Whether issue's PR is still live after its plan proposed a split.

    Until that PR ends, the parts found on GitHub may not be all of the work."""
    if not (_has_merge_states(connection) and _has_table(connection, "plan_events")):
        return False
    # A PR that names no source issue is its own split parent.
    pulls = (
        f"SELECT :key UNION SELECT ticket_id FROM {FEEDER_TABLE}"
        " WHERE repo = :repo AND issue = :key AND tracker = 'github'"
    )
    if _has_table(connection, SOURCES_TABLE):
        pulls += f" UNION SELECT ticket_id FROM {SOURCES_TABLE} WHERE repo = :repo AND source = '#' || :key"
    if _has_table(connection, "split_lineage"):
        pulls += (
            " UNION SELECT CAST(parent_pr AS TEXT) FROM split_lineage"
            " WHERE repo = :repo AND parent_issue = :issue"
        )
    states = connection.execute(
        f"""
        SELECT workflow_state FROM ticket_state AS ticket
        WHERE lower(ticket.repo) = :repo AND ticket.ticket_id IN ({pulls})
          AND EXISTS (
            SELECT 1 FROM plan_events AS plan
            WHERE lower(plan.repo) = :repo AND plan.ticket_id = ticket.ticket_id
              AND plan.outcome IN ('auto-split', 'waiting-max-size')
          )
        """,
        {"repo": repo.lower(), "key": str(issue), "issue": issue},
    ).fetchall()
    return any(state not in TERMINAL_STATES for (state,) in states)


def fed_untracked(
    connection: sqlite3.Connection, *, fed_before: float | None = None
) -> list[tuple[str, str, str, float]]:
    """(repo, ticket_id, tracker, fed_at) of each fed row the poll has not tracked yet."""
    if not (_has_table(connection, FEEDER_TABLE) and _has_table(connection, "tracked_tickets")):
        return []
    rows = connection.execute(
        f"""
        SELECT feed.repo, feed.ticket_id, feed.tracker, COALESCE(feed.fed_at, feed.seen_at) AS at
        FROM {FEEDER_TABLE} AS feed
        WHERE feed.state = 'fed' AND feed.ticket_id IS NOT NULL
          AND (? IS NULL OR COALESCE(feed.fed_at, feed.seen_at) < ?)
          AND NOT EXISTS (
            SELECT 1 FROM tracked_tickets AS tracked
            WHERE tracked.repo = feed.repo AND tracked.ticket_id = feed.ticket_id
          )
        ORDER BY at, feed.repo, feed.ticket_id
        """,
        (fed_before, fed_before),
    ).fetchall()
    return [(str(repo), str(ticket), str(tracker), float(at)) for repo, ticket, tracker, at in rows]


def interrupted_feeds(connection: sqlite3.Connection) -> list[tuple[str, str, str, int]]:
    """Unsettled rows that recorded a PR, except split parents, which settle with their parts."""
    rows = connection.execute(
        f"SELECT repo, issue, tracker, pr_number FROM {FEEDER_TABLE} "
        f"WHERE state NOT IN ({_FINAL_SQL}, 'split-parent') AND pr_number IS NOT NULL "
        "ORDER BY repo, issue"
    ).fetchall()
    return [(str(repo), str(issue), str(tracker), int(pr)) for repo, issue, tracker, pr in rows]


def close_fed(connection: sqlite3.Connection, repo: str, ticket_id: str, error: str) -> None:
    connection.execute(
        f"UPDATE {FEEDER_TABLE} SET state = 'closed', error = ? "
        "WHERE repo = ? AND ticket_id = ? AND state = 'fed'",
        (error, repo.lower(), ticket_id),
    )


def feeder_items(connection: sqlite3.Connection) -> list[dict[str, object]]:
    """Tickets eligible at the last poll, priority order, as plain rows."""
    last = last_feeder_poll(connection)
    if last is None or not _has_table(connection, FEEDER_TABLE):
        return []
    present = {row[1] for row in connection.execute(f"PRAGMA table_info({FEEDER_TABLE})")}
    defaults = {"waiting_reason": "NULL", "tier": "NULL", "own_tier": "NULL", "unblocks": "0", "fed_at": "NULL"}
    optional = ", ".join(name if name in present else f"{value} AS {name}" for name, value in defaults.items())
    epoch.register(connection)
    cursor = connection.execute(
        f"""
        SELECT repo, issue, tracker, title, harness, state, urgent, bug,
               pr_number, issue_created_at, error, {optional}
        FROM {FEEDER_TABLE} WHERE {epoch.sql('seen_at')} = ?
        """,
        (last,),
    )
    names = [column[0] for column in cursor.description]
    items = [dict(zip(names, tuple(row))) for row in cursor.fetchall()]
    items.sort(
        key=lambda row: (
            *rank(tier=row["tier"], urgent=bool(row["urgent"]), resume=False,
                  bug=bool(row["bug"]), unblocks=int(row["unblocks"])),
            epoch.read(row["issue_created_at"]),
            str(row["repo"]),
            _key_order(str(row["issue"])),
        )
    )
    return items
