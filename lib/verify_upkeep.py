from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from lib import followups
from lib.orch_yml import Project
from lib.queue import JobRequest, SQLiteJobQueue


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


def _find_or_join_pass(db: sqlite3.Connection, repo: str, occurrence: str) -> MaintenancePass | None:
    replay = db.execute(
        "SELECT pass_id FROM verify_upkeep_occurrences WHERE repo = ? AND occurrence = ?",
        (repo, occurrence),
    ).fetchone()
    if replay is not None:
        return _by_id(db, replay["pass_id"])
    row = db.execute("SELECT * FROM verify_upkeep WHERE repo = ? AND closed = 0", (repo,)).fetchone()
    return _associate(db, occurrence, _pass(row)) if row is not None else None


def request_pass(
    queue: SQLiteJobQueue, project: Project, occurrence: str,
    resolve_scope: Callable[[], tuple[str, str]], *, timeout_seconds: int,
) -> MaintenancePass:
    if not occurrence.strip():
        raise ValueError("maintenance occurrence must not be empty")
    repo = project.repo.lower()
    with queue.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if item := _find_or_join_pass(db, repo, occurrence):
            return item

    if not project.factory_ref:
        raise ValueError("maintenance requires a trusted project factory_ref")
    revision, skill_dir = resolve_scope()
    with queue.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if item := _find_or_join_pass(db, repo, occurrence):
            return item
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
        return _associate(db, occurrence, item)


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
