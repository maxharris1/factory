import json
import sqlite3
from contextlib import closing

import pytest

from lib import eval_handoff_usage

PROJECT = "acme/widgets"
FIRST = "2026-12-01T00:00:00Z"
LAST = "2026-12-03T00:00:00Z"


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / "snapshot.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo, ticket_id, action, state, created_at, attempt, detail);
            CREATE TABLE job_telemetry (
                job_id TEXT PRIMARY KEY, parent_job_id, harness, tokens_in, tokens_cached, tokens_out,
                tokens_unknown, cost_usd, cost_estimated
            );
        """)
        for job, action, state, created, size, estimate in (
            ("first", "build", "failed", FIRST, 39, 10),
            ("retry", "build", "done", "2026-12-02T00:00:00Z", 80, 20),
            ("review", "review", "failed", LAST, 118, 30),
        ):
            prompt = {"job_id": job, "rendered": {"total_bytes": size}, "estimated_tokens": estimate}
            detail = {"prompt_cost": prompt}
            if job == "retry":
                detail["retry_of"] = "first"
            db.execute("INSERT INTO jobs VALUES (?, ?, '7', ?, ?, ?, ?, ?)",
                       (job, PROJECT, action, state, created, 2 if job == "retry" else 1, json.dumps(detail)))
        db.execute("INSERT INTO jobs VALUES ('other', 'acme/other', '7', 'build', 'done', ?, 1, NULL)", (FIRST,))
        db.executemany("INSERT INTO job_telemetry VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            ("first", None, "codex", 100, 40, 10, 0, 1.25, 0),
            ("secondary", "first", "gemini", 20, 80, 5, None, None, None),
            ("retry", None, "codex", 300, 100, 30, 0, 0.75, 1),
            ("review", None, "claude", 40, 5, 7, 0, 0.50, 0),
            ("other", None, "codex", 900, 0, 40, 0, 9.00, 0),
        ])
    return path


def test_reconciles_failed_retry_secondary_and_cached_usage_once(snapshot):
    failed = eval_handoff_usage.collect(snapshot, PROJECT, FIRST, FIRST)
    assert failed == {
        "attempts": 1, "independent_work": 1,
        "tokens_in_uncached": 80, "tokens_cached": 120, "tokens_out": 15,
        "cost_usd_measured": 1.25, "cost_usd_estimated": pytest.approx(0.0001),
        "estimated_tokens": 10, "rendered_bytes": 39,
    }
    total = eval_handoff_usage.collect(snapshot, PROJECT, FIRST, LAST)
    assert total == {
        "attempts": 3, "independent_work": 1,
        "tokens_in_uncached": 315, "tokens_cached": 225, "tokens_out": 52,
        "cost_usd_measured": 1.75, "cost_usd_estimated": pytest.approx(0.7501),
        "estimated_tokens": 60, "rendered_bytes": 237,
    }


def test_counts_work_that_only_failed(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE jobs SET ticket_id = '8' WHERE id = 'review'")
    total = eval_handoff_usage.collect(snapshot, PROJECT)
    assert (total["attempts"], total["independent_work"]) == (3, 2)
    assert total["cost_usd_measured"] == 1.75


def test_unknown_secondary_counters_preserve_reported_cost_and_prompt(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE job_telemetry SET tokens_unknown = 1, cost_usd = 0.25 WHERE job_id = 'secondary'")
    total = eval_handoff_usage.collect(snapshot, PROJECT)
    assert total["tokens_in_uncached"] is total["tokens_cached"] is total["tokens_out"] is None
    assert (total["cost_usd_measured"], total["cost_usd_estimated"]) == (2.0, 0.75)
    assert (total["estimated_tokens"], total["rendered_bytes"]) == (60, 237)


def test_missing_telemetry_does_not_drop_the_attempt_or_count_as_zero(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("DELETE FROM job_telemetry WHERE job_id = 'retry'")
    total = eval_handoff_usage.collect(snapshot, PROJECT)
    assert (total["attempts"], total["rendered_bytes"]) == (3, 237)
    assert total["tokens_in_uncached"] is total["cost_usd_measured"] is total["cost_usd_estimated"] is None


def test_legacy_snapshot_without_prompt_or_parent_columns(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo, ticket_id, created_at);
            INSERT INTO jobs VALUES ('job', 'Acme/Widgets', '1', 0);
            CREATE TABLE job_telemetry (job_id, harness, tokens_in, tokens_cached, tokens_out, cost_usd);
            INSERT INTO job_telemetry VALUES ('job', 'codex', 50, 10, 5, 0.3);
        """)
    total = eval_handoff_usage.collect(path, PROJECT)
    assert (total["tokens_in_uncached"], total["tokens_cached"], total["tokens_out"]) == (40, 10, 5)
    assert (total["cost_usd_measured"], total["cost_usd_estimated"]) == (0.3, 0.0)
    assert total["estimated_tokens"] is total["rendered_bytes"] is None
