"""Dispatcher state DB schema: initialize and migrations."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from lib import attention, item_owner, project_rules
from lib.intake_risk import INTAKE_RISK_SCHEMA
from lib.pr_title import SOURCES_TABLE


class StateSchema:
    def __init__(
        self,
        *,
        state_path: Path,
        connect: Callable[[], sqlite3.Connection],
    ) -> None:
        self.state_path = state_path
        self.connect = connect

    def _migrate_ship_intent_redrive(self) -> None:
        """Add ship_intents.redrive. Once, mark legacy handoff failures eligible.

        Before issue #47 every handoff failure was recorded by class name
        only. None had a confirmed write: draft -> ready went to a REST
        route GitHub does not have, so it never succeeded, and an
        unconfirmed Linear move confirmed nothing. Those rows get the one
        re-drive. The column add and the backfill share one transaction.
        """
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(ship_intents)"
                ).fetchall()
            }
            if "redrive" not in columns:
                connection.execute("ALTER TABLE ship_intents ADD COLUMN redrive TEXT")
                connection.execute(
                    """
                    UPDATE ship_intents SET redrive = 'eligible'
                    WHERE policy = 'handoff' AND status = 'failed'
                      AND error IN ('GitHubAdapterError', 'HeadMismatchError')
                    """
                )
            connection.commit()

    def _migrate_review_qa_failed(self) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'review_events'"
            ).fetchone()
            if exists is not None and "qa_failed" not in _column_names(connection, "review_events"):
                connection.execute("ALTER TABLE review_events ADD COLUMN qa_failed TEXT")
                connection.execute(
                    """
                    UPDATE review_events SET qa_failed = (
                        SELECT json_extract(jobs.detail, '$.qa_findings.failed') FROM jobs
                        WHERE jobs.dedupe_key = 't3:' || review_events.repo || char(31)
                              || review_events.ticket_id || ':' || review_events.comment_id
                          AND json_valid(jobs.detail)
                    )
                    """
                )
            connection.commit()

    def initialize(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS handled_comments (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ticket_state (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    gate_count INTEGER NOT NULL DEFAULT 0,
                    stuck INTEGER NOT NULL DEFAULT 0,
                    workflow_state TEXT,
                    review_round INTEGER NOT NULL DEFAULT 0,
                    plan_gap_count INTEGER NOT NULL DEFAULT 0,
                    plan_check_comment_id TEXT,
                    paused_action TEXT,
                    paused_recipient TEXT,
                    paused_head TEXT,
                    paused_generation INTEGER,
                    paused_question_id TEXT,
                    paused_question_text TEXT,
                    paused_plan_text TEXT,
                    stuck_reason TEXT,
                    stuck_source_comment_id TEXT,
                    stuck_wake_job_id TEXT,
                    stuck_since REAL,
                    timeout_seconds INTEGER,
                    generation INTEGER NOT NULL DEFAULT 1,
                    cap_extra INTEGER NOT NULL DEFAULT 0,
                    approved_head TEXT,
                    approved_at REAL,
                    approve_comment_id TEXT,
                    update_failures INTEGER NOT NULL DEFAULT 0,
                    update_from_head TEXT,
                    update_failed_job TEXT,
                    closed_at REAL,
                    queue_hold_head TEXT,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS comment_links (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    link TEXT,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            verdict_heads_existed = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'verdict_heads'"
            ).fetchone()
            connection.execute(
                "CREATE TABLE IF NOT EXISTS verdict_heads_floor (handled_rowid INTEGER NOT NULL)"
            )
            if verdict_heads_existed is None or connection.execute(
                "SELECT 1 FROM verdict_heads_floor"
            ).fetchone() is None:
                connection.execute(
                    """
                    INSERT INTO verdict_heads_floor
                    SELECT COALESCE(MAX(rowid), 0) FROM handled_comments
                    """
                )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS approve_rule_floor (since REAL NOT NULL)"
            )
            if connection.execute("SELECT 1 FROM approve_rule_floor").fetchone() is None:
                in_use = connection.execute("SELECT 1 FROM handled_comments LIMIT 1").fetchone()
                connection.execute(
                    "INSERT INTO approve_rule_floor VALUES (?)",
                    (time.time() if in_use else 0.0,),
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS verdict_heads (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    review_round INTEGER,
                    posted_at REAL,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS handled_times (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    handled_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            connection.commit()
            _add_missing_columns(
                connection,
                "verdict_heads",
                {"posted_at": "REAL", "changed_lines": "INTEGER", "verdict": "TEXT"},
            )
            _add_missing_columns(
                connection,
                "ticket_state",
                {
                    "stuck_wake_job_id": "TEXT",
                    "stuck_since": "REAL",
                    "workflow_state": "TEXT",
                    "review_round": "INTEGER NOT NULL DEFAULT 0",
                    "plan_gap_count": "INTEGER NOT NULL DEFAULT 0",
                    "plan_check_comment_id": "TEXT",
                    "plan_estimate": "INTEGER",
                    "paused_action": "TEXT",
                    "paused_recipient": "TEXT",
                    "paused_head": "TEXT",
                    "paused_generation": "INTEGER",
                    "paused_question_id": "TEXT",
                    "paused_question_text": "TEXT",
                    "paused_plan_text": "TEXT",
                    "cap_extra": "INTEGER NOT NULL DEFAULT 0",
                    "approved_head": "TEXT",
                    "approved_at": "REAL",
                    "approve_comment_id": "TEXT",
                    "update_failures": "INTEGER NOT NULL DEFAULT 0",
                    "update_from_head": "TEXT",
                    "update_failed_job": "TEXT",
                    "external_from_state": "TEXT",
                    "external_from_stuck": "INTEGER",
                    "external_at": "REAL",
                    "closed_at": "REAL",
                    "reopen_hold": "TEXT",
                    "own_close_head": "TEXT",
                    "own_close_step": "TEXT",
                    "own_close_at": "REAL",
                    "queue_hold_head": "TEXT",
                },
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS linear_states (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    state_name TEXT,
                    state_type TEXT,
                    read_at REAL,
                    read_error TEXT,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ticket_transitions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    at REAL NOT NULL,
                    source TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS ticket_transitions_ticket
                ON ticket_transitions (repo, ticket_id, at, id)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_events (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    status TEXT NOT NULL,
                    gate_count_after INTEGER NOT NULL,
                    PRIMARY KEY (repo, ticket_id, head)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tracked_tickets (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    tracker TEXT NOT NULL,
                    tracked_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            project_rules.ensure_table(connection)
            connection.execute(INTAKE_RISK_SCHEMA)
            connection.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {SOURCES_TABLE} (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    pr_number TEXT,
                    titled_at REAL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ship_holds (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    approver TEXT NOT NULL,
                    reasons TEXT NOT NULL,
                    approve_comment_id TEXT NOT NULL,
                    held_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS approval_carries (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    from_head TEXT NOT NULL,
                    to_head TEXT NOT NULL,
                    carried_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id, from_head, to_head)
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            verdict_acceptances_existed = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'verdict_acceptances'"
            ).fetchone()
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS verdict_acceptances (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    accepted_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            if verdict_acceptances_existed is None:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO verdict_acceptances
                    SELECT repo, ticket_id, approve_comment_id, held_at FROM ship_holds
                    """
                )
            connection.commit()
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ship_intents (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    policy TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error TEXT,
                    redrive TEXT,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS external_ship_intents (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    source_comment_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error TEXT,
                    settled INTEGER NOT NULL DEFAULT 0,
                    settle_failures INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (repo, ticket_id, source_comment_id)
                )
                """
            )
            _add_missing_columns(
                connection,
                "external_ship_intents",
                {
                    "settled": "INTEGER NOT NULL DEFAULT 0",
                    "settle_failures": "INTEGER NOT NULL DEFAULT 0",
                },
            )
        self._migrate_ship_intent_redrive()
        self._migrate_review_qa_failed()
        with self.connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS plan_events (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS review_events (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    qa_failed TEXT,
                    stop TEXT,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            _add_missing_columns(connection, "review_events", {"stop": "TEXT", "finding_ids": "TEXT"})
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS followup_filings (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    round INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    labels TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN ('pending', 'filed', 'commented')),
                    issue_number INTEGER,
                    created_at REAL NOT NULL,
                    addition TEXT,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            _add_missing_columns(connection, "followup_filings", {"addition": "TEXT"})
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS decisions (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    answer_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    question_id TEXT,
                    question TEXT NOT NULL,
                    options TEXT NOT NULL,
                    choice TEXT NOT NULL,
                    answerer TEXT NOT NULL,
                    answered_at REAL NOT NULL,
                    url TEXT,
                    PRIMARY KEY (repo, ticket_id, answer_id, position)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS followup_wakes (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    source_comment_id TEXT NOT NULL,
                    head TEXT,
                    timeout_seconds INTEGER NOT NULL,
                    detail TEXT NOT NULL,
                    PRIMARY KEY (repo, ticket_id, source_comment_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS skipped_wakes (
                    dedupe_key TEXT PRIMARY KEY,
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    once_key TEXT NOT NULL,
                    body TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'posted')),
                    skipped_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS driver_inbox (
                    job_id TEXT PRIMARY KEY,
                    inbox_repo TEXT NOT NULL,
                    inbox_number INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'sending', 'posted')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at REAL NOT NULL,
                    posted_at REAL
                )
                """
            )
            from lib.orchestrator_pull import ensure_inbox_columns

            ensure_inbox_columns(connection)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS auto_extra_comments (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    body TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'posted')),
                    created_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS engine_decisions (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    site TEXT NOT NULL CHECK (site IN ('cap', 'repeat', 'moved-head')),
                    subject TEXT NOT NULL,
                    rule TEXT NOT NULL,
                    outcome TEXT NOT NULL
                        CHECK (outcome IN ('granted', 'landed', 'waiting', 'escalated')),
                    reason TEXT,
                    checks TEXT NOT NULL,
                    finding_ids TEXT NOT NULL,
                    header TEXT,
                    decided_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id, site, subject)
                )
                """
            )
            _add_missing_columns(connection, "engine_decisions", {"notice_status": "TEXT"})
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ticket_retries (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    stuck_reason TEXT,
                    resumed_action TEXT,
                    job_id TEXT,
                    outcome TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS poll_errors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    error TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    detail TEXT
                )
                """
            )
            if "detail" not in {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(poll_errors)").fetchall()
            }:
                connection.execute("ALTER TABLE poll_errors ADD COLUMN detail TEXT")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS poll_errors_recorded_at "
                "ON poll_errors (recorded_at)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ticket_reads (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    read_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS poll_error_streaks (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS poll_deferrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    detail TEXT NOT NULL,
                    recorded_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_waits (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    checks TEXT NOT NULL,
                    since REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            _add_missing_columns(connection, "ci_waits", {"next_round": "INTEGER"})
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_jobs (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    workflow TEXT NOT NULL,
                    check_name TEXT NOT NULL,
                    pr TEXT,
                    run_id TEXT,
                    job_id TEXT,
                    log_url TEXT,
                    status TEXT NOT NULL,
                    conclusion TEXT,
                    created_at REAL,
                    started_at REAL,
                    completed_at REAL,
                    runner_name TEXT,
                    runner_kind TEXT,
                    failing_tests TEXT,
                    seen_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id, head, workflow, check_name)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_job_history (
                    repo TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    run_id TEXT,
                    queued_at REAL,
                    started_at REAL,
                    completed_at REAL,
                    conclusion TEXT,
                    seen_at REAL NOT NULL,
                    PRIMARY KEY (repo, job_id)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS ci_job_history_seen_at ON ci_job_history (seen_at)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_runners (
                    repo TEXT NOT NULL,
                    name TEXT NOT NULL,
                    os TEXT NOT NULL,
                    status TEXT NOT NULL,
                    busy INTEGER NOT NULL,
                    labels TEXT NOT NULL,
                    seen_at REAL NOT NULL,
                    PRIMARY KEY (repo, name)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_pool_reads (
                    repo TEXT PRIMARY KEY,
                    read_at REAL NOT NULL,
                    ok INTEGER NOT NULL,
                    error TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_pool_backoff (
                    repo TEXT PRIMARY KEY,
                    retry_at REAL NOT NULL,
                    failures INTEGER NOT NULL
                )
                """
            )
            # #83/#84: tickets that need a person (a ship that failed and
            # will not be retried, a job dedupe dropped). Shown by orch
            # status and the dashboard; cleared when the ticket moves on.
            attention.ensure_table(connection)
            item_owner.ensure_table(connection)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_silence (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    since REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_stale (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    head TEXT NOT NULL,
                    since REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_reruns (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    job_ids TEXT NOT NULL,
                    requested_at REAL NOT NULL,
                    detail TEXT,
                    PRIMARY KEY (repo, ticket_id, head)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ci_fresh_runs (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    run_ids TEXT NOT NULL,
                    requested_at REAL NOT NULL,
                    detail TEXT,
                    PRIMARY KEY (repo, ticket_id, head, trigger)
                )
                """
            )
            # #615: tracked tickets whose PR base gets no CI (factory.md
            # ci.branches), for the dashboard's no-CI chip.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS no_ci_bases (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    base TEXT NOT NULL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            # #75: what the poller did to a job because of its state
            # (released-claimed, dead; #94 requeued-unstarted from orch job run), one row each, for the log and audit.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS job_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    event TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    recorded_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS qa_runs (
                    run_id TEXT PRIMARY KEY,
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    patch_id TEXT,
                    round INTEGER NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    scope TEXT NOT NULL
                        CHECK (scope IN ('full', 'targeted', 'smoke', 'none')),
                    runner TEXT NOT NULL,
                    arm TEXT NOT NULL CHECK (arm IN ('primary', 'shootout')),
                    job_id TEXT,
                    state TEXT NOT NULL CHECK (
                        state IN ('queued', 'running', 'reported', 'cancelled', 'stale')
                    ),
                    result TEXT CHECK (result IS NULL OR result IN ('PASS', 'FAIL', 'BLOCKED')),
                    cause TEXT CHECK (cause IS NULL OR cause IN ('product', 'drift')),
                    reason TEXT,
                    comment_id TEXT,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    ruling TEXT CHECK (ruling IS NULL OR ruling IN ('right', 'wrong')),
                    ruled_by TEXT,
                    ruled_at REAL,
                    ruling_reason TEXT,
                    CHECK ((scope = 'none') = (job_id IS NULL))
                )
                """
            )
            _add_missing_columns(
                connection,
                "qa_runs",
                {
                    "ruling": "TEXT CHECK (ruling IS NULL OR ruling IN ('right', 'wrong'))",
                    "ruled_by": "TEXT",
                    "ruled_at": "REAL",
                    "ruling_reason": "TEXT",
                    "evidence_dir": "TEXT",
                    "visual": "INTEGER NOT NULL DEFAULT 0",
                    "cause": "TEXT CHECK (cause IS NULL OR cause IN ('product', 'drift'))",
                    "bucket_deleted_at": "REAL",
                },
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS qa_runs_live
                ON qa_runs (repo, ticket_id, head, runner, arm)
                WHERE state IN ('queued', 'running', 'reported')
                """
            )
            ensure_qa_lanes(connection)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS eval_log_cursor (
                    source TEXT PRIMARY KEY,
                    last INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS eval_log_pending (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    offset INTEGER NOT NULL,
                    text TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS eval_log_repos (
                    repo_key TEXT PRIMARY KEY,
                    repo TEXT NOT NULL
                )
                """
            )
            # #545: an existing database starts dispatcher.log at its current
            # rows rather than dumping its whole history into one cycle.
            for source in ("ticket_transitions", "jobs", "handled_times"):
                connection.execute(
                    f"""
                    INSERT OR IGNORE INTO eval_log_cursor (source, last)
                    SELECT '{source}', COALESCE(MAX(rowid), 0) FROM {source}
                    """
                )


def _add_missing_columns(
    connection: sqlite3.Connection,
    table: str,
    columns: Mapping[str, str],
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    present = set(_column_names(connection, table))
    for name, declaration in columns.items():
        if name not in present:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
    connection.commit()


def _column_names(connection: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()]


QA_LANE_STATES = ("launching", "running", "reported", "dropped", "gap", "cancelled", "timed-out")


def _qa_lanes_table(name: str) -> str:
    states = ", ".join(f"'{state}'" for state in QA_LANE_STATES)
    return f"""
        CREATE TABLE IF NOT EXISTS {name} (
            lane_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            job_id TEXT NOT NULL,
            slice INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('head', 'regression', 'base-check')),
            lane_no INTEGER NOT NULL CHECK (lane_no BETWEEN 1 AND 8),
            scenarios TEXT NOT NULL,
            commit_sha TEXT NOT NULL,
            base_commit TEXT NOT NULL,
            runner TEXT NOT NULL,
            agent_id TEXT,
            agent_url TEXT,
            state TEXT NOT NULL CHECK (state IN ({states})),
            attempt INTEGER NOT NULL CHECK (attempt IN (1, 2)),
            reason TEXT,
            result TEXT,
            started_at REAL NOT NULL,
            finished_at REAL,
            launch_called_at REAL,
            pack_keys TEXT,
            UNIQUE (run_id, slice, attempt)
        )
        """


def _qa_lanes_capped_at_three(connection: sqlite3.Connection) -> bool:
    row = connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'qa_lanes'").fetchone()
    return "lane_no BETWEEN 1 AND 3" in row[0]


def ensure_qa_lanes(connection: sqlite3.Connection) -> None:
    connection.execute(_qa_lanes_table("qa_lanes"))
    # SQLite cannot widen a CHECK in place.
    if _qa_lanes_capped_at_three(connection):
        connection.execute("BEGIN IMMEDIATE")
        if _qa_lanes_capped_at_three(connection):
            columns = ", ".join(_column_names(connection, "qa_lanes"))
            connection.execute("DROP TABLE IF EXISTS qa_lanes_next")
            connection.execute(_qa_lanes_table("qa_lanes_next"))
            connection.execute(f"INSERT INTO qa_lanes_next ({columns}) SELECT {columns} FROM qa_lanes")
            connection.execute("DROP TABLE qa_lanes")
            connection.execute("ALTER TABLE qa_lanes_next RENAME TO qa_lanes")
        connection.commit()
    _add_missing_columns(connection, "qa_lanes", {"pack_keys": "TEXT"})
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS qa_lanes_open ON qa_lanes (runner)
        WHERE state IN ('launching', 'running')
        """
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS qa_runner_backoff (runner TEXT PRIMARY KEY, until REAL NOT NULL)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS qa_linear (
            run_id TEXT PRIMARY KEY,
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('pending', 'posted', 'skipped', 'failed')),
            reason TEXT,
            comment_id TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        )
        """
    )
