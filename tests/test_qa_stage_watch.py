from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from lib.qa_lane_progress import (
    Attempt,
    LaneProgress,
    Milestone,
    ObservationRecord,
    ProgressRecorder,
    ReadTally,
    fold_read,
    observe,
)
from lib.qa_stage_budget import parse_policy
from lib.qa_stage_watch import load_watch_inputs

M = Milestone
PROJECT = "Owner/Project"
CUTOFF = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
T0 = CUTOFF.timestamp() - 600
POLICY = parse_policy({
    "name": "experimental",
    "version": 1,
    "entries": [{
        "project": PROJECT,
        "provider": "claude-cloud",
        "stage": ["CHECKOUT_DONE", "BOOT_STARTED"],
        "lane_role": "head",
        "stratum": "first",
        "shadow_seconds": 120,
    }],
})


def lane(lane_id, *, attempt=1, runner="claude-cloud", run_id="run-1", repo=PROJECT, kind="head", started=0):
    return {
        "lane_id": lane_id, "run_id": run_id, "repo": repo, "pr": 7, "kind": kind, "slice": None,
        "head": "abc", "runner": runner, "attempt": attempt, "started_at": T0 + started,
        "state": "running", "reason": None,
    }


def write_attempt(root, attempt, milestones, reads=None):
    recorder = ProgressRecorder(root)
    progress = LaneProgress(attempt)
    for offset, milestone in milestones:
        progress = observe(progress, attempt, milestone, T0 + offset)
    recorder.save(progress)
    if reads is None:
        return
    record = ObservationRecord(attempt)
    for offset in reads:
        record = fold_read(record, T0 + offset, ReadTally(listed=True))
    recorder._save_observation(record)


def write_export(path, lanes):
    path.write_text("".join(json.dumps(row) + "\n" for row in lanes), encoding="utf-8")
    return path


def write_db(path, lanes):
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE qa_runs (run_id TEXT, repo TEXT, ticket_id INTEGER, head TEXT);"
        "CREATE TABLE qa_lanes (lane_id TEXT, run_id TEXT, kind TEXT, slice TEXT, runner TEXT, attempt INTEGER,"
        " started_at REAL, finished_at REAL, state TEXT, reason TEXT);"
    )
    for run_id, repo in {(row["run_id"], row["repo"]) for row in lanes}:
        conn.execute("INSERT INTO qa_runs VALUES (?, ?, 7, 'abc')", (run_id, repo))
    for row in lanes:
        conn.execute(
            "INSERT INTO qa_lanes VALUES (?, ?, ?, NULL, ?, ?, ?, NULL, 'running', NULL)",
            (row["lane_id"], row["run_id"], row["kind"], row["runner"], row["attempt"], row["started_at"]),
        )
    conn.commit()
    conn.close()
    return path


def load(tmp_path, lanes, *, snapshot=CUTOFF, cutoff=CUTOFF, source="export"):
    if source == "export":
        kwargs = {"observations": write_export(tmp_path / "lanes.jsonl", lanes)}
    else:
        kwargs = {"db": write_db(tmp_path / "snapshot.db", lanes)}
    return load_watch_inputs(
        project=PROJECT, progress=tmp_path / "progress", cutoff=cutoff, snapshot_at=snapshot, policy=POLICY,
        **kwargs,
    )


def rows(inputs):
    return [(row["attempt"], row["runner"], row["status"], row["reason"]) for row in inputs.report()["rows"]]


def test_paired_export_and_sqlite_snapshot_match(tmp_path):
    root = tmp_path / "progress"
    write_attempt(root, Attempt("lane-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED), (60, M.CHECKOUT_DONE)],
                  reads=range(0, 600, 30))
    write_attempt(root, Attempt("lane-b", "run-1", 1, "codex-cloud"), [(10, M.RUNNER_ACCEPTED)])
    lanes = [
        lane("lane-a"), lane("lane-a"), lane("lane-b", runner="codex-cloud", started=10),
        lane("lane-c", started=20), lane("lane-z", run_id="run-9", repo="other/project"),
    ]

    export = load(tmp_path, lanes, source="export")
    snapshot = load(tmp_path, lanes, source="db")

    assert export.report() == snapshot.report()
    assert rows(export) == [
        (1, "claude-cloud", "bound", None),
        (1, "codex-cloud", "missing-input", "observation-missing"),
        (1, "claude-cloud", "missing-input", "progress-missing"),
    ]
    bound = export.rows[0]
    assert bound.progress.reached == M.CHECKOUT_DONE
    assert bound.record.last_healthy_at == T0 + 570
    assert export.report()["counts"] == {"rows": 3, "bound": 1, "missing-input": 2, "incompatible-input": 0}
    assert export.report()["policy"] == POLICY.identity()


def test_records_bind_to_attempt_and_actual_runner(tmp_path):
    root = tmp_path / "progress"
    write_attempt(root, Attempt("lane-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], reads=[30])
    write_attempt(root, Attempt("lane-b", "run-0", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], reads=[30])
    write_attempt(root, Attempt("lane-c", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], reads=[30])
    recorder = ProgressRecorder(root)
    recorder._save_observation(ObservationRecord(Attempt("lane-c", "run-1", 1, "cursor-cloud")))

    inputs = load(tmp_path, [
        lane("lane-a", runner="cursor-cloud"),
        lane("lane-a", attempt=2, started=5),
        lane("lane-b", started=10),
        lane("lane-c", started=20),
    ])

    assert rows(inputs) == [
        (1, "cursor-cloud", "incompatible-input", "progress-attempt-mismatch"),
        (2, "claude-cloud", "missing-input", "progress-missing"),
        (1, "claude-cloud", "incompatible-input", "progress-attempt-mismatch"),
        (1, "claude-cloud", "incompatible-input", "observation-attempt-mismatch"),
    ]
    assert all(row.progress is None and row.record is None for row in inputs.rows)


def test_future_snapshot_rejected(tmp_path):
    with pytest.raises(ValueError, match="snapshot is later than the cutoff"):
        load(tmp_path, [lane("lane-a")], snapshot=CUTOFF + timedelta(seconds=1))


def test_records_stamped_after_the_snapshot_are_incompatible(tmp_path):
    root = tmp_path / "progress"
    snapshot = CUTOFF - timedelta(seconds=300)
    write_attempt(root, Attempt("lane-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED), (400, M.CHECKOUT_DONE)],
                  reads=[30])
    write_attempt(root, Attempt("lane-b", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], reads=[30, 400])
    write_attempt(root, Attempt("lane-c", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], reads=[30, 299])

    inputs = load(tmp_path, [lane("lane-a"), lane("lane-b", started=1), lane("lane-c", started=2),
                             lane("lane-d", started=400)], snapshot=snapshot)

    assert rows(inputs) == [
        (1, "claude-cloud", "incompatible-input", "record-after-snapshot"),
        (1, "claude-cloud", "incompatible-input", "record-after-snapshot"),
        (1, "claude-cloud", "bound", None),
        (1, "claude-cloud", "incompatible-input", "lane-after-snapshot"),
    ]


def test_missing_and_incompatible_records_stay_visible(tmp_path):
    root = tmp_path / "progress"
    root.mkdir()
    (root / "lane-a-1.json").write_text("{not json", encoding="utf-8")
    write_attempt(root, Attempt("lane-b", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], reads=[30])
    stored = root / "observation" / "lane-b-1.json"
    stored.write_text(json.dumps({**json.loads(stored.read_text(encoding="utf-8")), "schema": 2}), encoding="utf-8")
    secret = "/private/path/token"
    inputs = load(tmp_path, [
        lane("lane-a"),
        lane("lane-b", started=1),
        {**lane("lane-c", started=2), "attempt": None},
        {**lane("lane-d", started=3), "runner": ""},
        {**lane(secret, started=4), "kind": "regression"},
        {**lane(secret, started=4), "kind": "head"},
    ])

    assert rows(inputs) == [
        (1, "claude-cloud", "incompatible-input", "progress-unreadable"),
        (1, "claude-cloud", "incompatible-input", "observation-unreadable"),
        (None, None, "incompatible-input", "lane-identity-unreadable"),
        (None, None, "incompatible-input", "lane-identity-unreadable"),
        (1, "claude-cloud", "incompatible-input", "lane-identity-conflict"),
    ]
    report = inputs.report()
    assert report["counts"] == {"rows": 5, "bound": 0, "missing-input": 0, "incompatible-input": 5}
    assert [row["ordinal"] for row in report["rows"]] == [1, 2, 3, 4, 5]
    text = json.dumps(report)
    assert not [leak for leak in (secret, "lane-a", "lane-b", "lane-c", "lane-d", "run-1", str(tmp_path)) if leak in text]

