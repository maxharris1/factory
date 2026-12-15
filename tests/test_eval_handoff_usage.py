import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from lib import eval_handoff_usage

PROJECT = "acme/widgets"
FIRST = "2026-12-01T00:00:00Z"
LAST = "2026-12-03T00:00:00Z"
REV_A = "a" * 40
REV_B = "b" * 40
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "handoff_usage.py"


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
            CREATE TABLE job_exposure (job_id TEXT PRIMARY KEY, harness, model, effort, recorded_at);
            CREATE TABLE feeder_items (repo, ticket_id, issue, state, bug, risk, seen_at);
            INSERT INTO feeder_items VALUES ('acme/widgets', '7', 7, 'merged', 0, 'low', 0);
        """)
        for job, action, state, created, size, estimate, form in (
            ("first", "build", "failed", FIRST, 39, 10, "legacy"),
            ("retry", "build", "done", "2026-12-02T00:00:00Z", 80, 20, "compact"),
            ("review", "review", "failed", LAST, 118, 30, "compact"),
        ):
            prompt = {
                "job_id": job, "rendered": {"total_bytes": size}, "estimated_tokens": estimate,
                "handoff_format": form, "factory_revision": REV_A,
            }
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
        db.executemany("INSERT INTO job_exposure VALUES (?, ?, ?, 'high', 1)", [
            ("first", "codex", "gpt-5.5"), ("retry", "codex", "gpt-5.5"), ("review", "claude", "claude-opus-5-5"),
        ])
    return path


def _add_build(path, job, ticket, created, form, revision=REV_A):
    detail = {"prompt_cost": {"job_id": job, "handoff_format": form, "factory_revision": revision}}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO jobs VALUES (?, ?, ?, 'build', 'done', ?, 1, ?)",
                   (job, PROJECT, ticket, created, json.dumps(detail)))
        db.execute("INSERT INTO job_exposure VALUES (?, 'codex', 'gpt-5.5', 'high', 1)", (job,))


def _cells(result):
    return {
        (g["format"], g["role"], g["attempt"], g["revision"]): (g["attempts"], g["independent_work"])
        for g in result["groups"]
    }


def test_reconciles_failed_retry_secondary_and_cached_usage_once(snapshot):
    failed = eval_handoff_usage.collect(snapshot, PROJECT, FIRST, FIRST)["totals"]
    assert failed == {
        "attempts": 1, "independent_work": 1,
        "tokens_in_uncached": 80, "tokens_cached": 120, "tokens_out": 15,
        "cost_usd_measured": 1.25, "cost_usd_estimated": pytest.approx(0.0001),
        "estimated_tokens": 10, "rendered_bytes": 39,
    }
    total = eval_handoff_usage.collect(snapshot, PROJECT, FIRST, LAST)["totals"]
    assert total == {
        "attempts": 3, "independent_work": 1,
        "tokens_in_uncached": 315, "tokens_cached": 225, "tokens_out": 52,
        "cost_usd_measured": 1.75, "cost_usd_estimated": pytest.approx(0.7501),
        "estimated_tokens": 60, "rendered_bytes": 237,
    }


def test_counts_work_that_only_failed(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE jobs SET ticket_id = '8' WHERE id = 'review'")
    total = eval_handoff_usage.collect(snapshot, PROJECT)["totals"]
    assert (total["attempts"], total["independent_work"]) == (3, 2)
    assert total["cost_usd_measured"] == 1.75


def test_unknown_secondary_counters_preserve_reported_cost_and_prompt(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE job_telemetry SET tokens_unknown = 1, cost_usd = 0.25 WHERE job_id = 'secondary'")
    total = eval_handoff_usage.collect(snapshot, PROJECT)["totals"]
    assert total["tokens_in_uncached"] is total["tokens_cached"] is total["tokens_out"] is None
    assert (total["cost_usd_measured"], total["cost_usd_estimated"]) == (2.0, 0.75)
    assert (total["estimated_tokens"], total["rendered_bytes"]) == (60, 237)


def test_missing_telemetry_does_not_drop_the_attempt_or_count_as_zero(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("DELETE FROM job_telemetry WHERE job_id = 'retry'")
    total = eval_handoff_usage.collect(snapshot, PROJECT)["totals"]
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
    total = eval_handoff_usage.collect(path, PROJECT)["totals"]
    assert (total["tokens_in_uncached"], total["tokens_cached"], total["tokens_out"]) == (40, 10, 5)
    assert (total["cost_usd_measured"], total["cost_usd_estimated"]) == (0.3, 0.0)
    assert total["estimated_tokens"] is total["rendered_bytes"] is None


def test_groups_by_format_role_and_attempt_within_stratum(snapshot):
    _add_build(snapshot, "peer", "8", FIRST, "compact")
    _add_build(snapshot, "next-rev", "9", FIRST, "legacy", REV_B)
    _add_build(snapshot, "late", "10", "2026-12-04T00:00:00Z", "compact")
    result = eval_handoff_usage.collect(snapshot, PROJECT, FIRST, LAST)
    assert _cells(result) == {
        ("legacy", "build", "initial", REV_A): (1, 1),
        ("compact", "build", "initial", REV_A): (1, 1),
        ("compact", "build", "later", REV_A): (1, 1),
        ("compact", "review", "initial", REV_A): (1, 1),
        ("legacy", "build", "initial", REV_B): (1, 1),
    }
    peer = next(g for g in result["groups"] if g["format"] == "compact" and g["attempt"] == "initial"
                and g["role"] == "build")
    assert {k: peer[k] for k in ("harness", "model", "effort", "risk", "task_type")} == {
        "harness": "codex", "model": "gpt-5.5", "effort": "high", "risk": "unknown", "task_type": "unknown",
    }
    review = next(g for g in result["groups"] if g["role"] == "review")
    assert (review["harness"], review["risk"], review["task_type"]) == ("claude", "low", "feature")
    assert result["matched_strata"] == 0


def test_later_attempt_counts_jobs_before_the_bounds(snapshot):
    result = eval_handoff_usage.collect(snapshot, PROJECT, "2026-12-02T00:00:00Z", LAST)
    assert _cells(result) == {
        ("compact", "build", "later", REV_A): (1, 1),
        ("compact", "review", "initial", REV_A): (1, 1),
    }


def test_unrecorded_format_is_never_assigned_by_date(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("INSERT INTO jobs VALUES ('bare', ?, '7', 'fix', 'done', ?, 1, NULL)", (PROJECT, LAST))
        db.execute("UPDATE jobs SET detail = json_remove(detail, '$.prompt_cost.handoff_format') WHERE id = 'retry'")
    result = eval_handoff_usage.collect(snapshot, PROJECT, FIRST, LAST)
    formats = {(g["role"], g["attempt"]): g["format"] for g in result["groups"]}
    assert formats[("fix", "initial")] == formats[("build", "later")] == "unrecorded"
    assert (result["coverage"]["attempts"], result["coverage"]["format"]) == (4, 2)


def test_mixed_and_unmatched_work_are_reported(snapshot):
    _add_build(snapshot, "peer", "8", FIRST, "compact")
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("INSERT INTO feeder_items VALUES ('acme/widgets', '8', 8, 'merged', 0, 'low', 0)")
    result = eval_handoff_usage.collect(snapshot, PROJECT, FIRST, LAST)
    assert result["mixed_work"] == 1
    assert result["matched_strata"] == 1
    assert [(u["role"], u["attempt"], u["formats"]) for u in result["unmatched"]] == [
        ("review", "initial", ["compact"]), ("build", "later", ["compact"]),
    ]
    assert result["coverage"] == {
        "attempts": 4, "format": 4, "exposure": 4, "tokens": 3, "cost": 3, "rendered_bytes": 3,
    }


def test_script_output_is_byte_identical_across_runs(snapshot, tmp_path):
    command = [sys.executable, str(SCRIPT), "--db", str(snapshot), "--project", PROJECT,
               "--since", FIRST, "--until", LAST]
    runs = [subprocess.run(command, capture_output=True, check=True).stdout for _ in range(2)]
    assert runs[0] == runs[1]
    assert json.loads(runs[0]) == eval_handoff_usage.collect(snapshot, PROJECT, FIRST, LAST)
    out = tmp_path / "usage.json"
    subprocess.run([*command, "--out", str(out)], capture_output=True, check=True)
    assert out.read_bytes() == runs[0]


def test_preserves_distinct_known_actions_and_leaves_unknown_roles_uncounted(tmp_path):
    path = tmp_path / "actions.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo, ticket_id, action, state, created_at, attempt, detail);
            CREATE TABLE job_telemetry (
                job_id TEXT PRIMARY KEY, parent_job_id, harness, tokens_in, tokens_cached, tokens_out,
                tokens_unknown, cost_usd, cost_estimated
            );
            CREATE TABLE job_exposure (job_id TEXT PRIMARY KEY, harness, model, effort, recorded_at);
            CREATE TABLE feeder_items (repo, ticket_id, issue, state, bug, risk, seen_at);
            INSERT INTO jobs VALUES ('j1', 'acme/widgets', '7', 'qa', 'done', 1, 1, NULL);
            INSERT INTO jobs VALUES ('j2', 'acme/widgets', '7', 'update-from-main', 'done', 2, 1, NULL);
            INSERT INTO jobs VALUES ('j3', 'acme/widgets', '7', 'update-from-main', 'done', 3, 2, NULL);
            INSERT INTO jobs VALUES ('j4', 'acme/widgets', '8', NULL, 'done', 1, 1, NULL);
            INSERT INTO jobs VALUES ('j5', 'acme/widgets', '8', 'not-a-role', 'done', 2, 1, NULL);
        """)
    first = eval_handoff_usage.collect(path, PROJECT, "1970-01-01T00:00:02Z", "1970-01-01T00:00:02Z")
    assert [(g["role"], g["attempt"], g["attempts"]) for g in first["groups"]] == [
        ("unknown", "unknown", 1),
        ("update-from-main", "initial", 1),
    ]
    both = eval_handoff_usage.collect(path, PROJECT, "1970-01-01T00:00:02Z", "1970-01-01T00:00:03Z")
    assert [(g["role"], g["attempt"], g["attempts"]) for g in both["groups"]] == [
        ("unknown", "unknown", 1),
        ("update-from-main", "initial", 1),
        ("update-from-main", "later", 1),
    ]


@pytest.mark.parametrize("missing", ["exposure", "model", "effort", "feeder", "revision", "role"])
def test_incomplete_strata_stay_visible_but_never_count_as_matched(tmp_path, missing):
    path = tmp_path / f"{missing}.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo, ticket_id, action, state, created_at, attempt, detail);
            CREATE TABLE job_telemetry (
                job_id TEXT PRIMARY KEY, parent_job_id, harness, tokens_in, tokens_cached, tokens_out,
                tokens_unknown, cost_usd, cost_estimated
            );
            CREATE TABLE job_exposure (job_id TEXT PRIMARY KEY, harness, model, effort, recorded_at);
            CREATE TABLE feeder_items (repo, ticket_id, issue, state, bug, risk, seen_at);
        """)
        for idx, (job, ticket, form) in enumerate((("b1", "1", "compact"), ("b2", "2", "legacy")), start=1):
            prompt = {"job_id": job, "handoff_format": form}
            if missing != "revision":
                prompt["factory_revision"] = REV_A
            action = None if missing == "role" else "build"
            db.execute(
                "INSERT INTO jobs VALUES (?, ?, ?, ?, 'done', ?, 1, ?)",
                (job, PROJECT, ticket, action, FIRST, json.dumps({"prompt_cost": prompt})),
            )
            if missing != "feeder":
                db.execute("INSERT INTO feeder_items VALUES (?, ?, ?, 'merged', 0, 'low', 0)", (PROJECT, ticket, idx))
            if missing != "exposure":
                model = "unknown" if missing == "model" else "gpt-5.5"
                effort = "unknown" if missing == "effort" else "high"
                db.execute("INSERT INTO job_exposure VALUES (?, 'codex', ?, ?, 1)", (job, model, effort))
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(path), "--project", PROJECT, "--since", FIRST, "--until", LAST],
        capture_output=True, text=True, check=True,
    ).stdout
    result = json.loads(out)
    assert result["matched_strata"] == 0
    assert sorted(g["format"] for g in result["groups"]) == ["compact", "legacy"]
    assert len(result["unmatched"]) == 1
    assert result["unmatched"][0]["formats"] == ["compact", "legacy"]
    assert result["coverage"]["exposure"] == (0 if missing in ("exposure", "model", "effort") else 2)
