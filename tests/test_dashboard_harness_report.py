from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

from lib.dashboard import HARNESS_REPORT_WINDOW, collect_snapshot
from lib.role_router import Sample, sample_json
from lib.routing_settings import ensure_table
from tests.test_dashboard import NOW, add_job, seeded
from tests.test_harness_report import _draw

DAY = 86400.0
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
SAVED_AT = NOW - 2 * DAY
SETTINGS = json.dumps({"claude": {"difficulty": "any", "build": 100, "review": 100}})


def _detail(role: str, harness: str, version: int, **models: str) -> str:
    draw = replace(_draw(role, harness, True), shares_version=version)
    sample = Sample(build=draw) if role == "build" else Sample(review=draw)
    return json.dumps({"routing": {**models, "sample": sample_json(sample)}})


def _snapshot(tmp_path: Path) -> dict:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        ensure_table(connection)
        for n, at in enumerate((NOW - 5 * DAY, SAVED_AT)):
            connection.execute(
                "INSERT INTO routing_audit (at, actor, action, request_id, result, error, previous, new)"
                " VALUES (?, 'max', 'save', ?, 'applied', NULL, 'defaults', ?)",
                (at, f"req-{n}", SETTINGS),
            )
        add_job(connection, "v2-build", recipient="gemini", state="done", ticket_id="40",
                created_at=NOW - DAY, detail=_detail("build", "gemini", 2, builder_model=f"gemini-{TOKEN}"))
        add_job(connection, "v2-review", action="review", recipient="claude", state="done",
                ticket_id="40", created_at=NOW - DAY, detail=_detail("review", "claude", 2))
        add_job(connection, "v1-build", recipient="codex", state="done", ticket_id="41",
                created_at=NOW - DAY, detail=_detail("build", "codex", 1))
        add_job(connection, "old-build", recipient="cursor", state="done", ticket_id="42",
                created_at=NOW - 8 * DAY, detail=_detail("build", "cursor", 2))
    connection.close()
    return collect_snapshot(db, log, now=NOW)


def _jobs(window: dict) -> dict[tuple[str, str], int]:
    counts: dict[tuple[str, str], int] = {}
    for row in window["rows"]:
        key = (row["role"], row["harness"])
        counts[key] = counts.get(key, 0) + row["jobs"]
    return counts


def test_status_json_publishes_the_harness_report_for_the_week_and_the_current_mix(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)

    assert snapshot["mix"] == {"name": None, "version": 2, "saved_at": SAVED_AT}
    report = snapshot["harness_report"]
    assert report["last_7_days"]["since"] == NOW - HARNESS_REPORT_WINDOW == NOW - 7 * DAY
    assert report["since_mix"]["version"] == 2
    assert report["since_mix"]["since"] == SAVED_AT
    for window in report.values():
        assert isinstance(window["rows"], list) and window["rows"]
        for row in window["rows"]:
            assert {"role", "harness", "model", "risk"} <= set(row)
            assert "members" not in row
    json.dumps(snapshot)


def test_the_mix_window_counts_only_jobs_drawn_under_the_current_version(tmp_path: Path) -> None:
    report = _snapshot(tmp_path)["harness_report"]

    week = _jobs(report["last_7_days"])
    assert week[("build", "codex")] == 1
    assert ("build", "cursor") not in week
    assert _jobs(report["since_mix"]) == {("build", "gemini"): 1, ("review", "claude"): 1}


def test_a_token_in_a_model_name_is_redacted_in_the_published_rows(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)

    (gemini,) = [row for row in snapshot["harness_report"]["since_mix"]["rows"] if row["harness"] == "gemini"]
    assert gemini["model"] is not None and gemini["model"].startswith("gemini-")
    dumped = json.dumps(snapshot)
    assert TOKEN not in dumped and TOKEN[4:] not in dumped


def test_a_verdict_heads_table_from_before_posted_at_still_publishes_the_report(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE IF EXISTS verdict_heads")
        connection.execute(
            "CREATE TABLE verdict_heads (repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL,"
            " head TEXT NOT NULL, review_round INTEGER, PRIMARY KEY (repo, ticket_id, comment_id))"
        )
        connection.execute("INSERT INTO verdict_heads VALUES ('maxharris1/cleffy', '40', '9001', 'abc', 1)")
        add_job(connection, "old-review", action="review", recipient="cursor", state="done",
                ticket_id="40", created_at=NOW - DAY, detail=_detail("review", "cursor", 2))
    connection.close()

    report = collect_snapshot(db, log, now=NOW)["harness_report"]

    assert _jobs(report["last_7_days"])[("review", "cursor")] == 1


def test_an_odd_telemetry_table_still_publishes_the_report(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE IF EXISTS job_telemetry")
        connection.execute("CREATE TABLE job_telemetry (job_id TEXT, updated_at REAL)")
        add_job(connection, "odd-build", recipient="gemini", state="done", ticket_id="40",
                created_at=NOW - DAY, detail=_detail("build", "gemini", 2))
        connection.execute("INSERT INTO job_telemetry VALUES ('odd-build', ?)", (NOW,))
    connection.close()

    report = collect_snapshot(db, log, now=NOW)["harness_report"]

    assert _jobs(report["last_7_days"])[("build", "gemini")] == 1
