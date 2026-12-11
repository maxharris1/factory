"""Source issues of merged GitHub PRs, waiting for the feeder to settle them.

GitHub closes a `Closes #N` issue only when its PR merges into the default
branch. Each merge the factory sees records (repo, PR, source issue) here,
in the transaction that records the merge. The feeder then reads the PR's
real base: for a merge into the project's base branch it removes the intake
label and closes the issue. Only merges recorded after this table exists are
settled, so an upgrade closes nothing from history.
"""

from __future__ import annotations

import re
import sqlite3

from lib.queue import _has_table

TABLE = "merged_sources"
_ISSUE = re.compile(r"#([1-9][0-9]{0,9})")


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
            repo TEXT NOT NULL,
            pr_number TEXT NOT NULL,
            issue INTEGER NOT NULL,
            recorded_at REAL NOT NULL,
            settled_at REAL,
            PRIMARY KEY (repo, pr_number)
        )
        """
    )


def record(
    connection: sqlite3.Connection,
    repo: str,
    pr_number: str | None,
    source: str | None,
    at: float,
) -> None:
    """Queue source (`#<issue>`) of repo's merged PR; a Linear key or no source is skipped."""
    match = _ISSUE.fullmatch(source or "")
    if pr_number is None or match is None or match[1] == str(pr_number):
        return
    ensure_table(connection)
    connection.execute(
        f"INSERT OR IGNORE INTO {TABLE} (repo, pr_number, issue, recorded_at) VALUES (?, ?, ?, ?)",
        (repo.lower(), str(pr_number), int(match[1]), at),
    )


def pending(connection: sqlite3.Connection, repo: str) -> list[tuple[int, int]]:
    """(PR, issue) of each of repo's merged PRs whose source is not settled yet."""
    if not _has_table(connection, TABLE):
        return []
    rows = connection.execute(
        f"SELECT pr_number, issue FROM {TABLE} WHERE repo = ? AND settled_at IS NULL",
        (repo.lower(),),
    ).fetchall()
    return sorted((int(pr), int(issue)) for pr, issue in rows)


def settle(connection: sqlite3.Connection, repo: str, prs: list[int], at: float) -> None:
    connection.executemany(
        f"UPDATE {TABLE} SET settled_at = ? WHERE repo = ? AND pr_number = ?",
        [(at, repo.lower(), str(pr)) for pr in prs],
    )
