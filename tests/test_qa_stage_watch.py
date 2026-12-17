from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from lib.qa_lane_progress import (
    Attempt,
    LaneProgress,
    LaunchFailureClass,
    Milestone,
    ObservationRecord,
    ProgressRecorder,
    ProviderState,
    ReadTally,
    StopReply,
    fold_read,
    observe,
)
from lib.qa_stage_budget import parse_policy
from lib.qa_stage_watch import classify, load_watch_inputs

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


def write_attempt(root, attempt, milestones, reads=None, failed=(), **extra):
    recorder = ProgressRecorder(root)
    progress = LaneProgress(attempt)
    for offset, milestone in milestones:
        progress = observe(progress, attempt, milestone, T0 + offset)
    recorder.save(replace(progress, **extra))
    if reads is None:
        return
    record = ObservationRecord(attempt)
    tallies = [(offset, True) for offset in reads] + [(offset, False) for offset in failed]
    for offset, listed in sorted(tallies):
        record = fold_read(record, T0 + offset, ReadTally(listed=listed))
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


def load(tmp_path, lanes, *, snapshot=CUTOFF, cutoff=CUTOFF, source="export", policy=POLICY):
    if source == "export":
        kwargs = {"observations": write_export(tmp_path / "lanes.jsonl", lanes)}
    else:
        kwargs = {"db": write_db(tmp_path / "snapshot.db", lanes)}
    return load_watch_inputs(
        project=PROJECT, progress=tmp_path / "progress", cutoff=cutoff, snapshot_at=snapshot, policy=policy,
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



STALE_AFTER = 60.0
READS = range(0, 601, 20)


def shadow(stage, seconds, *, provider="claude-cloud", stratum="first"):
    return {"project": PROJECT, "provider": provider, "stage": stage, "lane_role": "head", "stratum": stratum,
            "shadow_seconds": seconds}


WATCH_POLICY = parse_policy({"name": "experimental", "version": 1, "entries": [
    shadow(["CHECKOUT_DONE", "BOOT_STARTED"], 120),
    shadow(["BOOT_STARTED", "APP_READY"], 300),
    shadow(["DOCTOR_PASSED", "CHECKPOINT"], 300),
    shadow(["CHECKOUT_DONE", "BOOT_STARTED"], 120, stratum="retry"),
    shadow(["CHECKOUT_DONE", "BOOT_STARTED"], 120, provider="codex-cloud", stratum="retry"),
]})
NO_BOOT_POLICY = parse_policy({"name": "experimental", "version": 1, "entries": [
    shadow(["CHECKOUT_DONE", "BOOT_STARTED"], 120),
    shadow(["DOCTOR_PASSED", "CHECKPOINT"], 300),
]})


def watch(tmp_path, lanes, *, policy=WATCH_POLICY, source="export"):
    return classify(load(tmp_path, lanes, policy=policy, source=source), stale_after=STALE_AFTER)


def verdicts(result):
    return [
        (row["attempt"], row["runner"], row["boundary"], row["observed_age"], row["status"], row["reason"])
        for row in result.report()["rows"]
    ]


def test_paired_checkout_and_doctor_waits(tmp_path):
    root = tmp_path / "progress"
    claude = lambda lane_id: Attempt(lane_id, "run-1", 1, "claude-cloud")
    write_attempt(root, claude("checkout"), [(0, M.RUNNER_ACCEPTED), (220, M.CHECKOUT_DONE)], reads=READS)
    write_attempt(root, claude("doctor"), [(0, M.RUNNER_ACCEPTED), (556, M.DOCTOR_PASSED)], reads=READS)
    write_attempt(root, claude("gap"), [(0, M.RUNNER_ACCEPTED), (220, M.CHECKOUT_DONE)],
                  reads=range(0, 401, 20), failed=range(420, 601, 20))
    write_attempt(root, claude("boot"), [(0, M.RUNNER_ACCEPTED), (300, M.BOOT_STARTED)], reads=READS)
    write_attempt(root, claude("refused"), [(0, M.LAUNCH_CALLED)], launch_failure=LaunchFailureClass.WORKSPACE_REFUSED)
    write_attempt(root, claude("boot-refused"), [(0, M.RUNNER_ACCEPTED), (100, M.CHECKOUT_DONE),
                                                 (200, M.BOOT_REFUSED)], reads=READS)
    write_attempt(root, claude("doctor-failed"), [(0, M.RUNNER_ACCEPTED), (100, M.DOCTOR_FAILED)], reads=READS)
    write_attempt(root, claude("silent"), [(0, M.RUNNER_ACCEPTED), (0, M.CHECKOUT_DONE)])
    names = ["checkout", "doctor", "gap", "boot", "refused", "boot-refused", "doctor-failed", "silent"]
    lanes = [lane(name, started=index) for index, name in enumerate(names)]

    export = watch(tmp_path, lanes, policy=NO_BOOT_POLICY)
    snapshot = watch(tmp_path, lanes, policy=NO_BOOT_POLICY, source="db")

    assert export.report() == snapshot.report()
    assert verdicts(export) == [
        (1, "claude-cloud", "CHECKOUT_DONE", 380.0, "overdue", "observed-wait-over-budget"),
        (1, "claude-cloud", "DOCTOR_PASSED", 44.0, "within-budget", "observed-wait-under-budget"),
        (1, "claude-cloud", "CHECKOUT_DONE", 200.0, "unobserved", "observer-gap"),
        (1, "claude-cloud", "BOOT_STARTED", 300.0, "uncalibrated", "no-entry"),
        (1, "claude-cloud", "LAUNCH_CALLED", None, "ended", "launch-refused"),
        (1, "claude-cloud", "BOOT_REFUSED", None, "ended", "boot-refused"),
        (1, "claude-cloud", "DOCTOR_FAILED", None, "ended", "doctor-failed"),
        (1, "claude-cloud", "CHECKOUT_DONE", None, "unknown", "missing"),
    ]
    rows = export.report()["rows"]
    assert [(row["budget_source"], row["budget_seconds"]) for row in rows[:2]] == [("shadow", 120.0), ("shadow", 300.0)]
    assert rows[2]["visibility"] == "unobserved" and rows[2]["budget_source"] is None
    assert export.report()["counts"] == {
        "rows": 8, "overdue": 1, "within-budget": 1, "unobserved": 1, "uncalibrated": 1, "unknown": 1, "ended": 3,
        "handed-over": 0, "missing-input": 0, "incompatible-input": 0,
    }


CUTOFF_CASES = [
    ("visible at the boundary", [(0, M.RUNNER_ACCEPTED), (480, M.CHECKOUT_DONE)], {},
     ("CHECKOUT_DONE", 120.0, "visible", "overdue", "observed-wait-over-budget")),
    ("visible a second before", [(0, M.RUNNER_ACCEPTED), (481, M.CHECKOUT_DONE)], {},
     ("CHECKOUT_DONE", 119.0, "visible", "within-budget", "observed-wait-under-budget")),
    ("advances at the boundary", [(0, M.RUNNER_ACCEPTED), (480, M.CHECKOUT_DONE), (600, M.BOOT_STARTED)], {},
     ("BOOT_STARTED", 0.0, "visible", "within-budget", "observed-wait-under-budget")),
    ("bundles at the boundary", [(0, M.RUNNER_ACCEPTED), (480, M.CHECKOUT_DONE), (600, M.BUNDLE)], {},
     ("BUNDLE", None, None, "handed-over", "bundled")),
    ("finishes at the boundary", [(0, M.RUNNER_ACCEPTED), (480, M.CHECKOUT_DONE)],
     {"extra": {"provider": ProviderState("finished", T0 + 600)}},
     ("CHECKOUT_DONE", None, None, "ended", "provider-finished")),
    ("stale reads", [(0, M.RUNNER_ACCEPTED), (480, M.CHECKOUT_DONE)], {"reads": range(0, 521, 20)},
     ("CHECKOUT_DONE", 40.0, "unobserved", "unobserved", "stale-reads")),
    ("observer recovers under budget", [(0, M.RUNNER_ACCEPTED), (400, M.CHECKOUT_DONE)],
     {"reads": [*range(0, 401, 20), *range(560, 601, 20)], "failed": range(420, 541, 20)},
     ("CHECKOUT_DONE", 60.0, "recovered", "within-budget", "observed-wait-under-budget")),
    ("observer recovers over budget", [(0, M.RUNNER_ACCEPTED), (300, M.CHECKOUT_DONE)],
     {"reads": [*range(0, 401, 20), *range(560, 601, 20)], "failed": range(420, 541, 20)},
     ("CHECKOUT_DONE", 160.0, "recovered", "overdue", "observed-wait-over-budget")),
    ("conflicting evidence", [(0, M.RUNNER_ACCEPTED), (100, M.BOOT_REFUSED), (200, M.APP_READY)], {},
     ("APP_READY", 400.0, "visible", "unknown", "conflicting-evidence")),
    ("cancelled", [(0, M.RUNNER_ACCEPTED), (220, M.CHECKOUT_DONE)],
     {"extra": {"stop": StopReply("acknowledged", T0 + 550)}},
     ("CHECKOUT_DONE", None, None, "ended", "stopped")),
    ("refused before acceptance", [(0, M.LAUNCH_CALLED)],
     {"extra": {"launch_failure": LaunchFailureClass.CLI_REJECTED}},
     ("LAUNCH_CALLED", None, None, "ended", "launch-refused")),
]


@pytest.mark.parametrize(("milestones", "options", "expected"), [case[1:] for case in CUTOFF_CASES],
                         ids=[case[0] for case in CUTOFF_CASES])
def test_cutoffs(tmp_path, milestones, options, expected):
    attempt = Attempt("lane-a", "run-1", 1, "claude-cloud")
    write_attempt(tmp_path / "progress", attempt, milestones, reads=options.get("reads", READS),
                  failed=options.get("failed", ()), **options.get("extra", {}))

    [row] = watch(tmp_path, [lane("lane-a")]).report()["rows"]

    assert (row["boundary"], row["observed_age"], row["visibility"], row["status"], row["reason"]) == expected


def test_fallback_and_retry_keep_their_own_clock(tmp_path):
    root = tmp_path / "progress"
    write_attempt(root, Attempt("lane-a", "run-1", 1, "claude-cloud"), [(0, M.LAUNCH_CALLED)],
                  launch_failure=LaunchFailureClass.WORKSPACE_REFUSED)
    write_attempt(root, Attempt("lane-a", "run-1", 2, "codex-cloud"), [(10, M.RUNNER_ACCEPTED), (500, M.CHECKOUT_DONE)],
                  reads=READS)
    write_attempt(root, Attempt("lane-b", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED), (100, M.CHECKOUT_DONE)],
                  reads=READS, provider=ProviderState("failed", T0 + 300))
    write_attempt(root, Attempt("lane-b", "run-1", 2, "claude-cloud"),
                  [(320, M.RUNNER_ACCEPTED), (560, M.CHECKOUT_DONE)], reads=READS)

    result = watch(tmp_path, [
        lane("lane-a"), lane("lane-a", attempt=2, runner="codex-cloud", started=10),
        lane("lane-b", started=20), lane("lane-b", attempt=2, started=320),
    ])

    assert verdicts(result) == [
        (1, "claude-cloud", "LAUNCH_CALLED", None, "ended", "launch-refused"),
        (2, "codex-cloud", "CHECKOUT_DONE", 100.0, "within-budget", "observed-wait-under-budget"),
        (1, "claude-cloud", "CHECKOUT_DONE", None, "ended", "provider-failed"),
        (2, "claude-cloud", "CHECKOUT_DONE", 40.0, "within-budget", "observed-wait-under-budget"),
    ]


def test_repeated_inputs_one_row_per_attempt(tmp_path):
    write_attempt(tmp_path / "progress", Attempt("lane-a", "run-1", 1, "claude-cloud"),
                  [(0, M.RUNNER_ACCEPTED), (220, M.CHECKOUT_DONE)], reads=READS)
    lanes = [lane("lane-a"), lane("lane-a", started=5), lane("lane-a", started=9)]

    for source in ("export", "db"):
        result = watch(tmp_path, lanes, source=source)
        assert verdicts(result) == [(1, "claude-cloud", "CHECKOUT_DONE", 380.0, "overdue", "observed-wait-over-budget")]
        assert result.report()["counts"]["rows"] == 1


def test_two_budgets_from_one_boundary_stay_uncalibrated(tmp_path):
    policy = parse_policy({"name": "experimental", "version": 1, "entries": [
        shadow(["CHECKOUT_DONE", "BOOT_STARTED"], 120),
        shadow(["CHECKOUT_DONE", "APP_READY"], 300),
    ]})
    write_attempt(tmp_path / "progress", Attempt("lane-a", "run-1", 1, "claude-cloud"),
                  [(0, M.RUNNER_ACCEPTED), (220, M.CHECKOUT_DONE)], reads=READS)

    result = watch(tmp_path, [lane("lane-a")], policy=policy)

    assert verdicts(result) == [(1, "claude-cloud", "CHECKOUT_DONE", 380.0, "uncalibrated", "ambiguous-stage")]
