"""Dispatcher state DB schema: initialize and migrations."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from lib import (
    attention,
    change_classifier,
    item_owner,
    knowledge_store,
    project_rules,
    security_scan,
    wait_brief,
)
from lib.dispatch.helpers import _matching_head, preserve_finished_own_closes
from lib.intake_risk import INTAKE_RISK_SCHEMA
from lib.queue import ensure_finished_index
from lib.pr_title import SOURCES_TABLE
from lib.queue import (
    ensure_job_events_index,
    ensure_ticket_index,
    ensure_ticket_state_table,
    ensure_verify_upkeep_tables,
)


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
            connection.execute("BEGIN IMMEDIATE")
            ensure_ticket_state_table(connection)
            ensure_verify_upkeep_tables(connection)
            connection.commit()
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
                    changed_at REAL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            _add_missing_columns(connection, "ship_holds", {"changed_at": "REAL"})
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
            connection.execute("BEGIN IMMEDIATE")
            handoff_approvals_existed = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'handoff_approvals'"
            ).fetchone()
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS handoff_approvals (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    approved_head TEXT NOT NULL,
                    review_round INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            if handoff_approvals_existed is None:
                _backfill_handoff_approvals(connection)
            connection.commit()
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
            _add_missing_columns(
                connection,
                "review_events",
                {
                    "stop": "TEXT",
                    "finding_ids": "TEXT",
                    "qa_report_id": "TEXT",
                    "qa_head": "TEXT",
                    "qa_run_id": "TEXT",
                    "qa_report_revision": "TEXT",
                },
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS qa_evidence_approvals (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    report_id TEXT NOT NULL,
                    PRIMARY KEY (repo, ticket_id, comment_id)
                )
                """
            )
            ensure_followup_filings(connection)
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
                    notice_status TEXT,
                    head TEXT,
                    prior_blocking_count INTEGER,
                    current_blocking_count INTEGER,
                    PRIMARY KEY (repo, ticket_id, site, subject)
                )
                """
            )
            _add_missing_columns(
                connection,
                "engine_decisions",
                {
                    "notice_status": "TEXT",
                    "head": "TEXT",
                    "prior_blocking_count": "INTEGER",
                    "current_blocking_count": "INTEGER",
                },
            )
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
                CREATE TABLE IF NOT EXISTS merge_queue_observations (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    approval TEXT,
                    approved TEXT NOT NULL,
                    state TEXT NOT NULL,
                    head TEXT,
                    ci TEXT NOT NULL,
                    base TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    since REAL NOT NULL,
                    observed_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id)
                )
                """
            )
            _add_missing_columns(connection, "merge_queue_observations", {"detail": "TEXT"})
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
                    first_seen_at REAL,
                    check_id TEXT,
                    PRIMARY KEY (repo, ticket_id, head, workflow, check_name)
                )
                """
            )
            _add_missing_columns(connection, "ci_jobs", {"first_seen_at": "REAL", "check_id": "TEXT"})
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
            wait_brief.ensure_table(connection)
            security_scan.ensure_table(connection)
            change_classifier.ensure_table(connection)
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
                CREATE TABLE IF NOT EXISTS ci_head_restart (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    at REAL NOT NULL,
                    pull TEXT,
                    landed INTEGER,
                    post_reopen_state TEXT,
                    PRIMARY KEY (repo, ticket_id, head)
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            present = set(_column_names(connection, "ci_head_restart"))
            for name, declaration in (("pull", "TEXT"), ("landed", "INTEGER"), ("post_reopen_state", "TEXT")):
                if name not in present:
                    connection.execute(
                        f"ALTER TABLE ci_head_restart ADD COLUMN {name} {declaration}"
                    )
            preserve_finished_own_closes(connection, time.time())
            connection.execute(
                """
                UPDATE ci_head_restart SET post_reopen_state = CASE
                    WHEN pull IS NOT NULL AND length(head) = 40
                      AND head NOT GLOB '*[^0-9a-f]*'
                      AND EXISTS (
                          SELECT 1 FROM ci_silence
                          WHERE ci_silence.repo = ci_head_restart.repo
                            AND ci_silence.ticket_id = ci_head_restart.ticket_id
                            AND ci_silence.head = ci_head_restart.head
                            AND ci_silence.since < ci_head_restart.at
                      )
                    THEN 'waiting' ELSE 'resolved' END
                WHERE phase = 'reopened' AND post_reopen_state IS NULL
                """
            )
            connection.commit()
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
            ensure_job_events_index(connection)
            # `orch poll` opens an existing queue without making its indexes.
            ensure_ticket_index(connection)
            connection.execute(_qa_runs_table("qa_runs"))
            _add_missing_columns(
                connection,
                "qa_runs",
                {
                    "ruling": "TEXT CHECK (ruling IS NULL OR ruling IN ('right', 'wrong'))",
                    "ruled_by": "TEXT",
                    "ruled_at": "REAL",
                    "ruling_reason": "TEXT",
                    "ruling_request": "TEXT",
                    "evidence_dir": "TEXT",
                    "visual": "INTEGER NOT NULL DEFAULT 0",
                    "cause": "TEXT CHECK (cause IS NULL OR cause IN ('product', 'drift'))",
                    "bucket_deleted_at": "REAL",
                },
            )
            _widen_qa_runs_results(connection)
            # `orch poll` opens an existing queue without making its indexes.
            ensure_finished_index(connection)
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
                CREATE TABLE IF NOT EXISTS qa_waivers (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    author TEXT NOT NULL,
                    waived_at REAL NOT NULL,
                    reason TEXT,
                    PRIMARY KEY (repo, ticket_id, head)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS qa_overrules (
                    repo TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    head TEXT NOT NULL,
                    qa_run_id TEXT NOT NULL,
                    report_id TEXT NOT NULL,
                    report_revision TEXT NOT NULL,
                    scenario_id TEXT NOT NULL,
                    verdict_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    author TEXT NOT NULL,
                    overruled_at REAL NOT NULL,
                    PRIMARY KEY (repo, ticket_id, head, qa_run_id, report_id, report_revision, scenario_id)
                )
                """
            )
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
        with self.connect() as connection:
            knowledge_store.upgrade(connection)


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


def _handoff_origin_source(
    transitions: Sequence[sqlite3.Row],
    *,
    skip_leading_rebase: bool,
) -> str | None:
    seeking_rebase_start = skip_leading_rebase
    for row in transitions:
        from_state = row["from_state"]
        to_state = row["to_state"]
        source = str(row["source"])
        if seeking_rebase_start:
            if from_state == "handed-off" and source == "rebase-queued":
                seeking_rebase_start = False
            elif to_state == "handed-off":
                return None
            continue
        if to_state != "handed-off":
            return None
        if source in ("retarget-carry", "rebase-noop"):
            seeking_rebase_start = True
            continue
        return source
    return None


def _heads_carry(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    approved_head: str,
    target_head: str,
) -> bool:
    if _matching_head(approved_head, target_head) is not None:
        return True
    rows = connection.execute(
        "SELECT from_head, to_head FROM approval_carries WHERE repo = ? AND ticket_id = ?",
        (repo.lower(), ticket_id),
    ).fetchall()
    frontier = [target_head]
    seen = {target_head}
    while frontier:
        reached = frontier.pop()
        for row in rows:
            from_head = str(row["from_head"])
            if from_head in seen or _matching_head(reached, str(row["to_head"])) is None:
                continue
            if _matching_head(approved_head, from_head) is not None:
                return True
            seen.add(from_head)
            frontier.append(from_head)
    return False


def _comment_id_key(comment_id: str) -> tuple[int, int | str]:
    if re.fullmatch(r"[0-9]+", comment_id):
        return 0, int(comment_id)
    return 1, comment_id


def _is_newer_verdict(candidate: sqlite3.Row, target: sqlite3.Row) -> bool:
    if candidate["posted_at"] is not None and target["posted_at"] is not None:
        return (
            float(candidate["posted_at"]),
            _comment_id_key(str(candidate["comment_id"])),
        ) > (
            float(target["posted_at"]),
            _comment_id_key(str(target["comment_id"])),
        )
    return int(candidate["rowid"]) > int(target["rowid"])


def _legacy_handoff_approval(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    origin_source: str | None,
    fallback_round: int,
) -> tuple[str, str, int] | None:
    if origin_source not in ("ship-state", "handoff-reconcile"):
        return None
    key = (repo.lower(), ticket_id)
    intent = connection.execute(
        """
        SELECT comment_id, head
        FROM ship_intents
        WHERE repo = ? AND ticket_id = ? AND policy = 'handoff' AND status = 'completed'
        ORDER BY rowid DESC LIMIT 1
        """,
        key,
    ).fetchone()
    if intent is None:
        return None
    comment_id = str(intent["comment_id"])
    shipped_head = str(intent["head"])
    handled = connection.execute(
        """
        SELECT outcome
        FROM handled_comments
        WHERE repo = ? AND ticket_id = ? AND comment_id = ?
        """,
        (*key, comment_id),
    ).fetchone()
    if handled is not None and str(handled["outcome"]).startswith(("rejected-", "superseded-")):
        return None
    verdict_row = connection.execute(
        """
        SELECT rowid, comment_id, head, review_round, posted_at, verdict
        FROM verdict_heads
        WHERE repo = ? AND ticket_id = ? AND comment_id = ?
        """,
        (*key, comment_id),
    ).fetchone()
    if origin_source == "ship-state":
        if verdict_row is not None:
            review_round = (
                int(verdict_row["review_round"]) if verdict_row["review_round"] is not None else 0
            )
        else:
            review_round = fallback_round
        return comment_id, shipped_head, review_round
    if (
        verdict_row is None
        or verdict_row["verdict"] != "APPROVE"
        or not verdict_row["head"]
        or not _heads_carry(connection, repo, ticket_id, str(verdict_row["head"]), shipped_head)
    ):
        return None
    all_verdicts = connection.execute(
        """
        SELECT rowid, comment_id, posted_at
        FROM verdict_heads
        WHERE repo = ? AND ticket_id = ?
        """,
        key,
    ).fetchall()
    if any(
        str(row["comment_id"]) != comment_id and _is_newer_verdict(row, verdict_row)
        for row in all_verdicts
    ):
        return None
    review_round = (
        int(verdict_row["review_round"]) if verdict_row["review_round"] is not None else 0
    )
    return comment_id, shipped_head, review_round


def _ticket_transitions(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT from_state, to_state, source
        FROM ticket_transitions
        WHERE repo = ? AND ticket_id = ?
        ORDER BY id DESC
        """,
        (repo.lower(), ticket_id),
    ).fetchall()


def _backfill_handoff_approvals(connection: sqlite3.Connection) -> None:
    handed_off = connection.execute(
        """
        SELECT repo, ticket_id, review_round
        FROM ticket_state
        WHERE workflow_state = 'handed-off'
        """
    ).fetchall()
    for row in handed_off:
        repo = str(row["repo"])
        ticket_id = str(row["ticket_id"])
        origin = _handoff_origin_source(
            _ticket_transitions(connection, repo, ticket_id),
            skip_leading_rebase=False,
        )
        recovered = _legacy_handoff_approval(
            connection,
            repo,
            ticket_id,
            origin,
            max(int(row["review_round"] or 0) + 1, 0),
        )
        if recovered is not None:
            comment_id, approved_head, review_round = recovered
            connection.execute(
                """
                INSERT OR IGNORE INTO handoff_approvals (
                    repo, ticket_id, comment_id, approved_head, review_round
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (repo.lower(), ticket_id, comment_id, approved_head, review_round),
            )
    jobs_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
    ).fetchone()
    if jobs_exists is None:
        return
    in_flight = connection.execute(
        """
        SELECT repo, ticket_id, workflow_state, review_round
        FROM ticket_state
        WHERE workflow_state IN ('fixing', 'waiting-max', 'questions')
        """
    ).fetchall()
    for row in in_flight:
        repo = str(row["repo"])
        ticket_id = str(row["ticket_id"])
        job = connection.execute(
            """
            SELECT id, action, detail
            FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ?
              AND recipient NOT IN ('grok', 'qa')
            ORDER BY rowid DESC LIMIT 1
            """,
            (repo.lower(), ticket_id),
        ).fetchone()
        if job is None or job["action"] != "fix" or not job["detail"]:
            continue
        try:
            detail = json.loads(str(job["detail"]))
        except ValueError:
            continue
        if not isinstance(detail, dict) or detail.get("kind") != "rebase":
            continue
        rebase = detail.get("rebase")
        if (
            not isinstance(rebase, dict)
            or rebase.get("from_state") != "handed-off"
            or rebase.get("handoff_approved_head") is not None
            or rebase.get("handoff_approve_comment_id") is not None
        ):
            continue
        origin = _handoff_origin_source(
            _ticket_transitions(connection, repo, ticket_id),
            skip_leading_rebase=True,
        )
        base_round = rebase.get("round")
        fallback_round = (
            max(base_round + 1, 0)
            if isinstance(base_round, int) and not isinstance(base_round, bool)
            else max(int(row["review_round"] or 0) + 1, 0)
        )
        recovered = _legacy_handoff_approval(
            connection, repo, ticket_id, origin, fallback_round
        )
        if recovered is None:
            continue
        comment_id, approved_head, review_round = recovered
        rebase["handoff_approve_comment_id"] = comment_id
        rebase["handoff_approved_head"] = approved_head
        rebase["handoff_review_round"] = review_round
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps(detail, separators=(",", ":"), sort_keys=True), str(job["id"])),
        )


QA_LANE_STATES = ("launching", "running", "reported", "dropped", "gap", "cancelled", "timed-out")


def _qa_runs_table(name: str) -> str:
    return f"""
        CREATE TABLE IF NOT EXISTS {name} (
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
            result TEXT CHECK (result IS NULL OR result IN ('PASS', 'PARTIAL', 'FAIL', 'BLOCKED')),
            cause TEXT CHECK (cause IS NULL OR cause IN ('product', 'drift')),
            reason TEXT,
            comment_id TEXT,
            started_at REAL NOT NULL,
            finished_at REAL,
            ruling TEXT CHECK (ruling IS NULL OR ruling IN ('right', 'wrong')),
            ruled_by TEXT,
            ruled_at REAL,
            ruling_reason TEXT,
            ruling_request TEXT,
            evidence_dir TEXT,
            visual INTEGER NOT NULL DEFAULT 0,
            bucket_deleted_at REAL,
            CHECK ((scope = 'none') = (job_id IS NULL))
        )
        """


def _qa_runs_lacks_partial(connection: sqlite3.Connection) -> bool:
    row = connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'qa_runs'").fetchone()
    return "'PARTIAL'" not in row[0]


def _widen_qa_runs_results(connection: sqlite3.Connection) -> None:
    # SQLite cannot widen a CHECK in place.
    if not _qa_runs_lacks_partial(connection):
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        if _qa_runs_lacks_partial(connection):
            columns = ", ".join(_column_names(connection, "qa_runs"))
            connection.execute("DROP TABLE IF EXISTS qa_runs_next")
            connection.execute(_qa_runs_table("qa_runs_next"))
            connection.execute(f"INSERT INTO qa_runs_next ({columns}) SELECT {columns} FROM qa_runs")
            connection.execute("DROP TABLE qa_runs")
            connection.execute("ALTER TABLE qa_runs_next RENAME TO qa_runs")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _followup_filings_table(name: str) -> str:
    return f"""
        CREATE TABLE IF NOT EXISTS {name} (
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            comment_id TEXT NOT NULL,
            round INTEGER NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            labels TEXT NOT NULL,
            status TEXT NOT NULL
                CHECK (status IN ('pending', 'filed', 'commented', 'auto_closed')),
            issue_number INTEGER,
            created_at REAL NOT NULL,
            addition TEXT,
            source_issue INTEGER,
            followup_depth INTEGER,
            split_depth INTEGER,
            PRIMARY KEY (repo, ticket_id, comment_id)
        )
        """


def _followup_filings_needs_auto_closed(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'followup_filings'"
    ).fetchone()
    return row is not None and "'auto_closed'" not in str(row[0] or "")


def ensure_followup_depth_parks(connection: sqlite3.Connection) -> None:
    """Issues the feeder parked for follow_up.max_depth. label_applied_at is GitHub's time for
    the intake label seen at the park, so a later one is a release."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS followup_depth_parks (
            repo TEXT NOT NULL,
            issue INTEGER NOT NULL,
            parked_at REAL NOT NULL,
            label_applied_at REAL,
            released_at REAL,
            PRIMARY KEY (repo, issue)
        )
        """
    )


def ensure_followup_filings(connection: sqlite3.Connection) -> None:
    ensure_followup_depth_parks(connection)
    connection.execute(_followup_filings_table("followup_filings"))
    # SQLite cannot widen a CHECK constraint in place.
    if _followup_filings_needs_auto_closed(connection):
        connection.execute("BEGIN IMMEDIATE")
        try:
            if _followup_filings_needs_auto_closed(connection):
                columns = ", ".join(_column_names(connection, "followup_filings"))
                connection.execute("DROP TABLE IF EXISTS followup_filings_next")
                connection.execute(_followup_filings_table("followup_filings_next"))
                connection.execute(
                    f"INSERT INTO followup_filings_next ({columns}) "
                    f"SELECT {columns} FROM followup_filings"
                )
                connection.execute("DROP TABLE followup_filings")
                connection.execute(
                    "ALTER TABLE followup_filings_next RENAME TO followup_filings"
                )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
    _add_missing_columns(
        connection,
        "followup_filings",
        {
            "addition": "TEXT",
            "source_issue": "INTEGER",
            "followup_depth": "INTEGER",
            "split_depth": "INTEGER",
        },
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS followup_sweep_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_completed_at REAL,
            retry_at REAL,
            failures INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS followup_linear_inventory (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            project_ids TEXT NOT NULL,
            phase TEXT NOT NULL CHECK (phase IN ('scan', 'delta')),
            started_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            after_cursor TEXT,
            pages INTEGER NOT NULL DEFAULT 0,
            empty_pages INTEGER NOT NULL DEFAULT 0,
            delta_since REAL,
            delta_started_at REAL,
            delta_after TEXT,
            delta_resumed INTEGER NOT NULL DEFAULT 0,
            delta_rounds INTEGER NOT NULL DEFAULT 0,
            delta_pages INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    _add_missing_columns(
        connection,
        "followup_linear_inventory",
        {
            "delta_pages": "INTEGER NOT NULL DEFAULT 0",
        },
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS followup_linear_inventory_tickets (
            tracker TEXT NOT NULL,
            repo TEXT NOT NULL,
            ticket_key TEXT NOT NULL,
            body TEXT NOT NULL,
            delta_round INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (tracker, repo, ticket_key)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS followup_linear_inventory_cursors (
            phase TEXT NOT NULL CHECK (phase IN ('scan', 'delta')),
            cursor TEXT NOT NULL,
            PRIMARY KEY (phase, cursor)
        )
        """
    )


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
            activity_polls INTEGER,
            setup_failure TEXT,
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
    _add_missing_columns(connection, "qa_lanes", {
        "pack_keys": "TEXT", "activity_polls": "INTEGER", "setup_failure": "TEXT",
    })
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
        CREATE TABLE IF NOT EXISTS qa_runner_failures (
            repo TEXT NOT NULL,
            runner TEXT NOT NULL,
            failures INTEGER NOT NULL,
            last_error TEXT NOT NULL,
            setup_failure TEXT,
            paused_until REAL,
            PRIMARY KEY (repo, runner)
        )
        """
    )
    _add_missing_columns(connection, "qa_runner_failures", {"setup_failure": "TEXT", "paused_until": "REAL"})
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
