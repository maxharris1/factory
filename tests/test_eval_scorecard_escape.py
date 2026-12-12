import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from lib import feeder
from lib.eval_report import build_metrics, render_metrics, render_metrics_json
from lib.queue import JobRequest
from tests.test_dispatcher import setup

SINCE = "2026-11-01T00:00:00Z"
UNTIL = "2026-11-30T00:00:00Z"
REPO = "Owner/Repo"


def _at(day: int) -> float:
    return datetime(2026, 11, day, tzinfo=timezone.utc).timestamp()


OLD_KEYS = [
    "role", "harness", "model", "effort", "jobs", "tickets", "r1_approve_pct", "avg_review_rounds",
    "fail_pct", "median_elapsed_seconds", "shadow_usd_per_ticket", "avg_total_tokens", "exit0_fail_pct",
]

JOBS = [
    ("j1", "1", "build", "claude"),
    ("j1-retry", "1", "fix", "claude"),
    ("r1", "1", "review", "codex"),
    ("r2", "2", "review", "codex"),
    ("j2", "2", "build", "gemini"),
    ("j3", "3", "build", "gemini"),
    ("j5", "5", "build", "gemini"),
    ("j4", "4", "build", "cursor"),
]
SHIPPED = {"1": 5, "2": 6, "3": 27, "5": 10}


def _snapshot(tmp_path: Path, *, transitions: bool = True) -> Path:
    _dispatcher, queue = setup(tmp_path)
    for job_id, ticket, action, harness in JOBS:
        queue.enqueue(
            JobRequest(repo=REPO, ticket_id=ticket, action=action, recipient=harness,
                       source_comment_id=job_id, timeout_seconds=3600),
            dedupe_key=job_id,
        )
    with sqlite3.connect(queue.path) as connection:
        connection.execute("UPDATE jobs SET state = 'done', created_at = ?", (_at(2),))
        feeder.ensure_tables(connection)
        connection.execute(
            f"INSERT INTO {feeder.FEEDER_TABLE} (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, first_seen_at, seen_at) "
            "VALUES (?, '901', 'github', 'fix: regression from #1', 'claude', 'fed', 'low', ?, 0, 0)",
            (REPO, _at(7)),
        )
        connection.execute("CREATE TABLE shipped_outcomes (repo TEXT, ticket_id TEXT, revert INTEGER)")
        connection.execute("INSERT INTO shipped_outcomes VALUES (?, '5', 1)", (REPO,))
        if transitions:
            for ticket, day in SHIPPED.items():
                connection.executemany(
                    "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                    "VALUES (?, ?, NULL, ?, ?, 'test')",
                    [(REPO, ticket, "building", _at(1)), (REPO, ticket, "merged", _at(day))],
                )
        else:
            connection.execute("DROP TABLE ticket_transitions")
    return queue.path


def _escape(path: Path) -> dict[tuple[str, str], float | None]:
    metrics = build_metrics(path, since=SINCE, until=UNTIL)
    return {(row.role, row.harness): row.escape_pct for row in metrics.model_scorecard}


def test_escape_pct_counts_each_buckets_settled_shipped_tickets_once(tmp_path: Path) -> None:
    assert _escape(_snapshot(tmp_path)) == {
        ("build", "claude"): 100.0,
        ("build", "cursor"): None,
        ("build", "gemini"): 50.0,
        ("review", "codex"): 50.0,
    }


def test_escape_pct_is_none_without_ticket_transitions(tmp_path: Path) -> None:
    escape = _escape(_snapshot(tmp_path, transitions=False))
    assert len(escape) == 4
    assert set(escape.values()) == {None}


def test_escape_pct_renders_in_text_and_json(tmp_path: Path) -> None:
    metrics = build_metrics(_snapshot(tmp_path), since=SINCE, until=UNTIL)

    assert render_metrics(metrics).endswith(
        "merged PRs with follow-ups\nnone\n"
        "model scorecard escape_pct\n"
        "build claude unknown unknown 100.0\n"
        "build cursor unknown unknown -\n"
        "build gemini unknown unknown 50.0\n"
        "review codex unknown unknown 50.0\n"
    )
    rows = json.loads(render_metrics_json(metrics))["model_scorecard"]
    assert [list(row) for row in rows] == [OLD_KEYS + ["escape_pct"]] * 4
    assert [(row["harness"], row["jobs"], row["tickets"], row["escape_pct"]) for row in rows] == [
        ("claude", 2, 1, 100.0), ("cursor", 1, 1, None), ("gemini", 3, 3, 50.0), ("codex", 2, 2, 50.0),
    ]
