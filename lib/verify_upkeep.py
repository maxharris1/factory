from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from lib import followups
from lib.brief_comment import before_factory_md
from lib.dispatch.types import TrackedTicket
from lib.handoff import parse_comment
from lib.orch_yml import Project
from lib.queue import JobRequest, SQLiteJobQueue

CADENCE_SECONDS = 7 * 24 * 60 * 60


@dataclass(frozen=True)
class PullEvent:
    repo: str
    pr_number: int
    head: str
    base_sha: str | None
    merged: bool
    changed_files_count: int | None
    brief_text: str | None
    brief_unread: bool
    timeout_seconds: int

    @property
    def occurrence(self) -> str:
        return f"pr:{self.pr_number}:{self.head}"


def capture_event(
    db: sqlite3.Connection, ticket: TrackedTicket, head: str, *, merged: bool,
) -> None:
    if ticket.pr_number is None:
        return
    brief = ticket.brief_comment
    at_head = ticket.current_head == head
    db.execute(
        """INSERT INTO verify_upkeep_events (
            repo, pr_number, head, base_sha, merged, changed_files_count,
            brief_text, brief_unread, timeout_seconds
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(repo, pr_number, head, merged) DO NOTHING""",
        (
            ticket.repo.lower(), int(ticket.pr_number), head, ticket.pr_base_sha if at_head else None,
            merged, ticket.changed_files_count if at_head else None,
            before_factory_md(parse_comment(brief.body).body) if brief is not None else None,
            ticket.brief_unread, ticket.job_timeout_minutes * 60,
        ),
    )


def pending_events(queue: SQLiteJobQueue) -> list[PullEvent]:
    with queue.connect() as db:
        return [
            PullEvent(**(dict(row) | {
                "merged": bool(row["merged"]), "brief_unread": bool(row["brief_unread"]),
            }))
            for row in db.execute(
                """SELECT repo, pr_number, head, base_sha, merged, changed_files_count,
                          brief_text, brief_unread, timeout_seconds
                   FROM verify_upkeep_events WHERE settled = 0 ORDER BY rowid"""
            )
        ]


def settle_event(queue: SQLiteJobQueue, event: PullEvent) -> None:
    with queue.connect() as db:
        db.execute(
            """UPDATE verify_upkeep_events SET settled = 1, brief_text = NULL
               WHERE repo = ? AND pr_number = ? AND head = ? AND merged = ?""",
            (event.repo, event.pr_number, event.head, event.merged),
        )


@dataclass(frozen=True)
class MaintenancePass:
    id: str
    repo: str
    base: str
    revision: str
    skill_dir: str
    brief: str
    result: str | None = None
    report: str | None = None
    correction_pr: int | None = None
    closed: bool = False


def _pass(row: sqlite3.Row) -> MaintenancePass:
    return MaintenancePass(**(dict(row) | {"closed": bool(row["closed"])}))


def _by_id(db: sqlite3.Connection, pass_id: str) -> MaintenancePass:
    row = db.execute("SELECT * FROM verify_upkeep WHERE id = ?", (pass_id,)).fetchone()
    if row is None:
        raise ValueError(f"unknown maintenance pass {pass_id}")
    return _pass(row)


def get_pass(queue: SQLiteJobQueue, pass_id: str) -> MaintenancePass:
    with queue.connect() as db:
        return _by_id(db, pass_id)


def _associate(db: sqlite3.Connection, occurrence: str, item: MaintenancePass) -> MaintenancePass:
    db.execute(
        "INSERT INTO verify_upkeep_occurrences(repo, occurrence, pass_id) VALUES (?, ?, ?)",
        (item.repo, occurrence, item.id),
    )
    return item


def _prior_pass(
    db: sqlite3.Connection, repo: str, occurrence: str, pr_number: int | None,
) -> sqlite3.Row | None:
    return db.execute(
        """SELECT pass_id FROM verify_upkeep_occurrences WHERE repo = ? AND occurrence = ?
           UNION ALL
           SELECT id FROM verify_upkeep WHERE repo = ? AND correction_pr = ?
           LIMIT 1""",
        (repo, occurrence, repo, pr_number),
    ).fetchone()


def already_requested(queue: SQLiteJobQueue, event: PullEvent) -> bool:
    with queue.connect() as db:
        return _prior_pass(db, event.repo, event.occurrence, event.pr_number) is not None


def _find_or_join_pass(
    db: sqlite3.Connection, repo: str, occurrence: str, pr_number: int | None,
) -> MaintenancePass | None:
    replay = _prior_pass(db, repo, occurrence, pr_number)
    if replay is not None:
        return _by_id(db, replay["pass_id"])
    row = db.execute("SELECT * FROM verify_upkeep WHERE repo = ? AND closed = 0", (repo,)).fetchone()
    return _associate(db, occurrence, _pass(row)) if row is not None else None


def request_pass(
    queue: SQLiteJobQueue, project: Project, occurrence: str,
    resolve_scope: Callable[[], tuple[str, str]], *, timeout_seconds: int, pr_number: int | None = None,
) -> MaintenancePass:
    if not occurrence.strip():
        raise ValueError("maintenance occurrence must not be empty")
    repo = project.repo.lower()
    with queue.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if item := _find_or_join_pass(db, repo, occurrence, pr_number):
            return item

    if not project.factory_ref:
        raise ValueError("maintenance requires a trusted project factory_ref")
    revision, skill_dir = resolve_scope()
    with queue.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if item := _find_or_join_pass(db, repo, occurrence, pr_number):
            return item
        return _associate(db, occurrence, _create_pass(db, queue, project, revision, skill_dir, timeout_seconds))


def _create_pass(
    db: sqlite3.Connection, queue: SQLiteJobQueue, project: Project,
    revision: str, skill_dir: str, timeout_seconds: int,
) -> MaintenancePass:
    repo = project.repo.lower()
    pass_id = uuid.uuid4().hex
    brief = followups.maintenance_brief(pass_id, repo, project.factory_ref, revision, skill_dir)
    item = MaintenancePass(pass_id, repo, project.factory_ref, revision, skill_dir, brief)
    db.execute(
        "INSERT INTO verify_upkeep(id, repo, base, revision, skill_dir, brief) VALUES (?, ?, ?, ?, ?, ?)",
        (item.id, item.repo, item.base, item.revision, item.skill_dir, item.brief),
    )
    key = f"verify-upkeep:{item.id}"
    wake = JobRequest(
        repo=repo, ticket_id=item.id, recipient="grok", action="verify-upkeep",
        source_comment_id=key, timeout_seconds=timeout_seconds,
        detail=json.dumps({"project_bot": project.grok_bot, "pass_id": item.id, "detail": brief}),
    )
    queue.enqueue_in_transaction(db, wake, dedupe_key=key)
    return item


def _cadence_due(db: sqlite3.Connection, repo: str, now: float) -> bool:
    row = db.execute("SELECT last_at FROM verify_upkeep_cadence WHERE repo = ?", (repo,)).fetchone()
    return row is None or now - row["last_at"] >= CADENCE_SECONDS


def _cadence_checkpoint(db: sqlite3.Connection, repo: str, now: float) -> None:
    db.execute(
        """INSERT INTO verify_upkeep_cadence(repo, last_at) VALUES (?, ?)
           ON CONFLICT(repo) DO UPDATE SET last_at = excluded.last_at""",
        (repo, now),
    )


def request_cadence_pass(
    queue: SQLiteJobQueue, project: Project, resolve_scope: Callable[[], tuple[str, str] | None],
    *, timeout_seconds: int,
) -> MaintenancePass | None:
    """Start or join the project's weekly pass once seven days have passed since the last one.

    The checkpoint records this run's time, not the old one plus a week, so
    a dispatcher that was down for weeks owes one pass, not a backlog.
    """
    repo = project.repo.lower()
    now = queue.now()
    occurrence = f"weekly:{int(now)}"
    with queue.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not _cadence_due(db, repo, now):
            return None
        if item := _find_or_join_pass(db, repo, occurrence, None):
            _cadence_checkpoint(db, repo, now)
            return item

    if not project.factory_ref:
        raise ValueError("maintenance requires a trusted project factory_ref")
    scope = resolve_scope()
    if scope is None:
        return None
    with queue.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not _cadence_due(db, repo, now):
            return None
        item = _find_or_join_pass(db, repo, occurrence, None) or _associate(
            db, occurrence, _create_pass(db, queue, project, *scope, timeout_seconds),
        )
        _cadence_checkpoint(db, repo, now)
        return item


def complete_pass(
    queue: SQLiteJobQueue, pass_id: str, result: str, report: str, correction_pr: int | None = None,
) -> MaintenancePass:
    if result not in ("clean", "blocked", "changed") or not report.strip():
        raise ValueError("maintenance completion needs a clean, blocked or changed result and report")
    if result == "changed":
        if type(correction_pr) is not int or not 1 <= correction_pr < 2**31:
            raise ValueError("a changed result needs a correction PR number between 1 and 2147483647")
    elif correction_pr is not None:
        raise ValueError("only a changed result accepts a correction PR")
    with queue.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        item = _by_id(db, pass_id)
        if item.result is not None:
            if (item.result, item.report, item.correction_pr) != (result, report, correction_pr):
                raise ValueError(f"maintenance pass {pass_id} already has a different result")
            return item
        db.execute(
            "UPDATE verify_upkeep SET result = ?, report = ?, correction_pr = ?, closed = ? WHERE id = ?",
            (result, report, correction_pr, result != "changed", pass_id),
        )
        return _by_id(db, pass_id)


def pending_corrections(queue: SQLiteJobQueue) -> list[tuple[str, str, int]]:
    with queue.connect() as db:
        return [(repo, pass_id, number) for repo, pass_id, number in db.execute(
            "SELECT repo, id, correction_pr FROM verify_upkeep WHERE closed = 0 AND correction_pr IS NOT NULL"
        )]


def close_correction(queue: SQLiteJobQueue, pass_id: str, correction_pr: int) -> bool:
    with queue.connect() as db:
        return db.execute(
            "UPDATE verify_upkeep SET closed = 1 WHERE id = ? AND correction_pr = ? AND closed = 0",
            (pass_id, correction_pr),
        ).rowcount == 1
