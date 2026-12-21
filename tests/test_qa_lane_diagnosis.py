from __future__ import annotations

import ast
import copy
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib import eval_lane_health
from lib.qa_attribution import Check, LaneChecks, ScenarioResult
from lib.qa_lane_diagnosis import (
    ALL_INTERVALS,
    DEFAULT_REQUIRED_CHECKS,
    SPACING_OUTCOMES,
    AttemptStart,
    AttemptStopReply,
    ObservedStart,
    RecoveryCase,
    SpacingOutcomes,
    _iso_utc_epoch,
    _parse_progress_record,
    build_diagnosis,
    canonical_recovery_cases,
    load_heartbeats,
    load_observations_from_db,
    load_progress,
    render_text,
    replay_recovery,
    report_to_dict,
)
from lib.qa_lane_progress import (
    CONFIRMED_STOP_REPLY_CLASSES,
    LEGACY_SERIALIZED_KEYS,
    SERIALIZED_KEYS,
    STOP_KEYS,
    STOP_REPLY_CLASSES,
    Attempt,
    LaneProgress,
    Milestone,
    ProgressRecorder,
    StopReply,
    StopReplyClass,
)
from lib.qa_recovery import QaFailure
from lib.qa_run_detail import read_qa_run_detail
from scripts import qa_lane_health
from tests.test_qa_cloud import (
    HEAD_A,
    REPO as CLOUD_REPO,
    Lab,
    LaneRow,
    _heartbeat_body,
    _heartbeat_key,
    _heartbeat_lab,
    _private_poll,
    _time_out,
    replay_root,
)
from tests.test_qa_lane_progress import (
    REPO as LAB_REPO,
    _CrashOnStopReplyRecorder,
    _WorkerCrash,
    _silent_claude_cli_lab,
)

REPO = "acme/app"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
UNSUPPORTED_KIND = "sentinel-unsupported-kind-7f3a"
SINCE = datetime(2026, 12, 14, tzinfo=timezone.utc)
UNTIL = SINCE + timedelta(days=1)
T = SINCE.timestamp()
SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "qa_lane_health.py"
LIB_FILE = Path(__file__).resolve().parent.parent / "lib" / "qa_lane_diagnosis.py"


def _obs(
    lane_id: str,
    at: float | None,
    state: str,
    *,
    reason: str | None = None,
    started: float | None = 0,
    finished: float | None = None,
    runner: str = "cursor-cloud",
    kind: str = "head",
    head: str = HEAD,
    slice: int = 0,
    pr: int = 7,
    repo: str = REPO,
    extra: dict | None = None,
) -> dict:
    row = {
        "lane_id": lane_id,
        "repo": repo,
        "pr": pr,
        "kind": kind,
        "slice": slice,
        "head": head,
        "runner": runner,
        "started_at": None if started is None else T + started,
        "state": state,
        "reason": reason,
        "at": None if at is None else T + at,
    }
    if finished is not None:
        row["finished_at"] = T + finished
    if extra:
        row.update(extra)
    return row


def _attempt_obs(
    lane_id: str,
    start: float,
    end: float,
    state: str,
    reason: str | None = None,
    **kwargs,
) -> list[dict]:
    return [
        _obs(lane_id, start, "running", started=start, **kwargs),
        _obs(lane_id, end, state, reason=reason, started=start, finished=end, **kwargs),
    ]


def _progress_record(
    lane_id: str,
    *,
    runner: str = "cursor-cloud",
    run_id: str = "run-1",
    attempt: int = 1,
    milestones: dict[str, float],
    observer: str | None = "available",
    legacy: bool = False,
) -> dict:
    observed = {name: T + offset for name, offset in milestones.items()}
    order = [m.name for m in Milestone]
    reached = max(observed, key=order.index) if observed else None
    record: dict[str, object] = {
        "lane_id": lane_id,
        "run_id": run_id,
        "attempt": attempt,
        "runner": runner,
        "reached": reached,
        "observed": observed,
    }
    if not legacy:
        record["observer"] = observer
    return record


def test_late_checkpoint_preserves_legacy_diagnosis(tmp_path: Path) -> None:
    recorder = ProgressRecorder(tmp_path)
    attempt = Attempt("private-lane", "run-1", 1, "cursor-cloud")
    main = recorder.path_for(attempt)
    legacy = _progress_record(
        attempt.lane_id, legacy=True, milestones={"RUNNER_ACCEPTED": 0, "APP_READY": 30, "DOCTOR_PASSED": 40},
    )
    original = json.dumps(legacy).encode()
    main.write_bytes(original)
    rows = _attempt_obs(attempt.lane_id, 0, 300, "timed-out", "no-result-in-time")
    before = build_diagnosis(rows, load_progress(tmp_path), repo=REPO, since=SINCE, until=UNTIL)
    assert before.runners[attempt.runner].intervals["doctor"].total_seconds == 10

    recorder.record_late(attempt, Milestone.DOCTOR_PASSED, T + 350, "unrecorded")
    recorder.record_late(attempt, Milestone.CHECKPOINT, T + 360, "absent")
    recorder.record_late(attempt, Milestone.CHECKPOINT, T + 420, "unrecorded")
    late = ProgressRecorder(tmp_path).load_late(attempt)
    assert set(late) == {Milestone.CHECKPOINT}
    assert (late[Milestone.CHECKPOINT].first_seen_at, late[Milestone.CHECKPOINT].closing) == (T + 360, "absent")
    assert main.read_bytes() == original
    assert load_progress(tmp_path) == [legacy]
    assert build_diagnosis(rows, load_progress(tmp_path), repo=REPO, since=SINCE, until=UNTIL) == before


def _seed_qa_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE qa_runs (
                run_id TEXT PRIMARY KEY,
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                head TEXT NOT NULL,
                runner TEXT NOT NULL,
                state TEXT NOT NULL,
                started_at REAL NOT NULL
            );
            CREATE TABLE qa_lanes (
                lane_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                slice INTEGER NOT NULL,
                kind TEXT NOT NULL,
                lane_no INTEGER NOT NULL,
                scenarios TEXT NOT NULL,
                commit_sha TEXT NOT NULL,
                base_commit TEXT NOT NULL,
                runner TEXT NOT NULL,
                agent_id TEXT,
                agent_url TEXT,
                state TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                reason TEXT,
                result TEXT,
                started_at REAL NOT NULL,
                finished_at REAL,
                launch_called_at REAL,
                activity_polls INTEGER
            );
            """
        )
        conn.execute(
            "INSERT INTO qa_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("run-1", REPO, "7", HEAD, "cursor-cloud", "reported", T + 10.0),
        )
        conn.execute(
            "INSERT INTO qa_lanes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "db-lane-1", "run-1", "job-1", 0, "head", 1, '["s1"]', HEAD, OTHER_HEAD,
                "cursor-cloud", "agent-1", None, "reported", 1, None, "PASS",
                T + 10.0, T + 110.0, T + 0.0, 2,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_reconciles_totals_to_census_and_reports_per_runner_distributions():
    observations = [
        *_attempt_obs("c1", 10, 310, "reported", runner="cursor-cloud", slice=0),
        *_attempt_obs("c2", 20, 620, "timed-out", "no-result-in-time", runner="cursor-cloud", slice=0),
        *_attempt_obs("c3", 30, 180, "reported", runner="cursor-cloud", slice=1),
        *_attempt_obs("k1", 15, 215, "reported", runner="claude-cloud", slice=0),
        *_attempt_obs("k2", 25, 425, "timed-out", "handover-timeout", runner="claude-cloud", slice=1),
        _obs("k3", 50, "running", started=50, runner="claude-cloud", slice=2),
        *_attempt_obs("other-repo", 0, 100, "reported", repo="acme/other"),
        *_attempt_obs("after-cutoff", 86400 + 10, 86400 + 200, "reported", slice=9),
    ]
    progress = [
        _progress_record(
            "c1",
            runner="cursor-cloud",
            milestones={
                "LAUNCH_CALLED": 0,
                "RUNNER_ACCEPTED": 10,
                "FIRST_ACTIVITY": 30,
                "CHECKPOINT": 250,
                "BUNDLE": 310,
            },
        ),
        _progress_record(
            "c2",
            runner="cursor-cloud",
            milestones={
                "LAUNCH_CALLED": 10,
                "RUNNER_ACCEPTED": 20,
                "FIRST_ACTIVITY": 50,
            },
        ),
        _progress_record(
            "k1",
            runner="claude-cloud",
            milestones={
                "LAUNCH_CALLED": 5,
                "RUNNER_ACCEPTED": 15,
                "CHECKPOINT": 175,
                "BUNDLE": 215,
            },
        ),
        _progress_record(
            "k2",
            runner="claude-cloud",
            milestones={
                "LAUNCH_CALLED": 15,
                "RUNNER_ACCEPTED": 25,
                "CHECKPOINT": 125,
                "BUNDLE": 86400 + 50,
            },
        ),
    ]
    obs_before = copy.deepcopy(observations)
    prog_before = copy.deepcopy(progress)

    census = eval_lane_health.build(observations, repo=REPO, since=SINCE, until=UNTIL)
    report = build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL)

    assert observations == obs_before
    assert progress == prog_before
    assert report.census == census
    assert report.reconciliation.reconciled is True
    assert report.reconciliation.mismatches == ()
    assert report.reconciliation.lanes == sum(t.lanes for t in census.groups.values())
    assert report.reconciliation.attempts == sum(t.attempts for t in census.groups.values())
    assert report.reconciliation.retries == sum(t.retries for t in census.groups.values())
    assert report.reconciliation.lost_attempt_seconds == pytest.approx(600.0 + 400.0)
    assert report.reconciliation.untimed_attempts == 1

    cursor = report.runners["cursor-cloud"]
    assert cursor.attempts == 3
    assert cursor.observed_attempts == 2
    assert cursor.unobserved_attempts == 1
    assert cursor.stage_counts["handover-complete"] == 1
    assert cursor.stage_counts["activity-without-checkpoint"] == 1
    assert cursor.stage_counts["unobserved"] == 1
    assert cursor.attempt_duration.sample_size == 3
    assert cursor.attempt_duration.total_attempts == 3
    assert cursor.attempt_duration.min_seconds == pytest.approx(150.0)
    assert cursor.attempt_duration.p50_seconds == pytest.approx(300.0)
    assert cursor.attempt_duration.max_seconds == pytest.approx(600.0)
    assert cursor.time_to_first_evidence.sample_size == 1
    assert cursor.time_to_first_evidence.total_attempts == 3
    assert cursor.time_to_first_evidence.p50_seconds == pytest.approx(250.0)
    assert cursor.intervals["accept→activity"].sample_size == 2
    assert cursor.intervals["accept→activity"].unknown_counts == {"unknown:no-progress": 1}
    assert cursor.intervals["boot"].sample_size == 0
    assert cursor.intervals["boot"].unknown_counts == {"unknown:not-reported": 2, "unknown:no-progress": 1}
    assert cursor.intervals["doctor"].sample_size == 0
    assert cursor.intervals["doctor"].unknown_counts == {"unknown:not-reported": 2, "unknown:no-progress": 1}
    assert sum(cursor.within_attempt_measured_seconds.values()) + cursor.unknown_attempt_seconds == pytest.approx(1050.0)
    assert cursor.unknown_attempt_seconds == pytest.approx(570.0 + 150.0)

    claude = report.runners["claude-cloud"]
    assert claude.attempts == 3
    assert claude.observed_attempts == 2
    assert claude.unobserved_attempts == 1
    assert claude.stage_counts["handover-complete"] == 1
    assert claude.stage_counts["checkpoint-without-bundle"] == 1
    assert claude.stage_counts["unobserved"] == 1
    assert claude.intervals["accept→activity"].sample_size == 0
    assert claude.intervals["accept→activity"].unknown_counts == {
        "unknown:not-observable": 2,
        "unknown:no-progress": 1,
    }
    assert claude.intervals["checkpoint→bundle"].sample_size == 1
    assert claude.intervals["checkpoint→bundle"].unknown_counts == {
        "unknown:not-reached": 1,
        "unknown:no-progress": 1,
    }
    assert sum(claude.within_attempt_measured_seconds.values()) + claude.unknown_attempt_seconds == pytest.approx(600.0)
    assert claude.unknown_attempt_seconds == pytest.approx(160.0 + 400.0)
    assert claude.time_to_first_evidence.sample_size == 2
    assert claude.time_to_first_evidence.min_seconds == pytest.approx(110.0)
    assert claude.time_to_first_evidence.max_seconds == pytest.approx(170.0)

    text = render_text(report)
    assert "Census reconciliation: OK" in text
    assert "cursor-cloud" in text and "claude-cloud" in text
    assert "time to first evidence" in text.lower()
    for interval in ALL_INTERVALS:
        assert interval in text


def test_recovery_replay_covers_all_seven_scenarios_and_preserves_boundaries():
    cases = canonical_recovery_cases()
    replays = {entry.case_id: entry for entry in replay_recovery(cases)}

    expected_ids = {
        "setup-failure-with-doctor",
        "repeated-setup-failure",
        "silent-timeout",
        "missing-upload",
        "moved-head",
        "exhausted-budget",
        "measured-regression",
    }
    assert set(replays) == expected_ids

    setup = replays["setup-failure-with-doctor"]
    assert (setup.action, setup.owner, setup.repeats, setup.doctor_status) == (
        "repeat", "lane-operator", 1, "passed",
    )
    assert setup.health_check and setup.evidence

    repeated = replays["repeated-setup-failure"]
    assert (repeated.action, repeated.owner, repeated.repeats) == ("stop", "lane-operator", 0)
    assert repeated.evidence

    silent = replays["silent-timeout"]
    assert (silent.action, silent.owner, silent.repeats) == ("review", "qa", 0)
    assert silent.action != "product-repair"
    assert silent.evidence

    missing = replays["missing-upload"]
    assert (missing.action, missing.owner, missing.repeats) == ("review", "qa", 0)
    assert missing.evidence

    moved = replays["moved-head"]
    assert (moved.action, moved.owner, moved.repeats) == ("review", "qa", 0)
    assert "head" in moved.reason.lower()

    exhausted = replays["exhausted-budget"]
    assert (exhausted.action, exhausted.owner, exhausted.repeats) == ("review", "qa", 0)
    assert "budget" in exhausted.reason.lower()

    regression = replays["measured-regression"]
    assert (regression.action, regression.owner, regression.repeats) == ("product-repair", "builder", 0)
    assert regression.cause == "product-defect"
    assert regression.evidence

    for entry in replays.values():
        assert entry.required == DEFAULT_REQUIRED_CHECKS
        assert entry.repeats in (0, 1)


def test_recovery_never_advises_product_rewrite_from_silence_or_unverified_doctor():
    required = frozenset({"ci", "qa-evidence", "review", "visual-qa"})
    cases = (
        RecoveryCase(
            case_id="silent-mislabeled",
            label="Silent timeout mistakenly labeled product-defect",
            head=HEAD,
            current=QaFailure("run-silent", HEAD, "product-defect"),
            proof=True,
            attempts_left=2,
            required=required,
            stage="activity-without-checkpoint",
            outcome="no-result",
            evidence="timed out after activity with no checkpoint or bundle",
        ),
        RecoveryCase(
            case_id="doctor-failed",
            label="Setup failure with failed doctor",
            head=HEAD,
            current=QaFailure("run-doc-fail", HEAD, "setup-failure", "Lane doctor: Chrome did not start"),
            proof=True,
            attempts_left=2,
            required=required,
            doctor_ok=False,
            doctor_detail="Chrome exited 1 on fresh lane",
            evidence="setup failure with failed doctor",
        ),
        RecoveryCase(
            case_id="doctor-unverified",
            label="Setup failure without doctor run",
            head=HEAD,
            current=QaFailure("run-doc-none", HEAD, "setup-failure", "Lane doctor: Chrome did not start"),
            proof=True,
            attempts_left=2,
            required=required,
            doctor_ok=None,
            evidence="setup failure before doctor ran",
        ),
    )
    replays = {entry.case_id: entry for entry in replay_recovery(cases)}

    assert replays["silent-mislabeled"].action == "review"
    assert replays["silent-mislabeled"].action != "product-repair"
    assert replays["silent-mislabeled"].owner == "qa"
    assert replays["silent-mislabeled"].required == required

    assert replays["doctor-failed"].action == "stop"
    assert replays["doctor-failed"].repeats == 0
    assert replays["doctor-failed"].doctor_status == "failed"
    assert replays["doctor-failed"].required == required

    assert replays["doctor-unverified"].action == "review"
    assert replays["doctor-unverified"].repeats == 0
    assert replays["doctor-unverified"].doctor_status == "unverified"
    assert replays["doctor-unverified"].required == required


def test_concentrated_measured_stage_delay_identifies_stage_and_cost():
    observations = []
    progress = []
    for i in range(4):
        lane_id = f"slow-bundle-{i}"
        base = i * 1000
        observations.extend(
            _attempt_obs(lane_id, base + 5, base + 425, "reported", runner="cursor-cloud", slice=i)
        )
        progress.append(
            _progress_record(
                lane_id,
                runner="cursor-cloud",
                milestones={
                    "LAUNCH_CALLED": base,
                    "RUNNER_ACCEPTED": base + 5,
                    "FIRST_ACTIVITY": base + 15,
                    "CHECKPOINT": base + 25,
                    "BUNDLE": base + 425,
                },
            )
        )

    report = build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL)

    finding = report.delay_finding
    assert finding.status == "concentrated"
    assert finding.kind == "measured-interval"
    assert finding.stage == "checkpoint→bundle"
    assert finding.measured_cost_seconds == pytest.approx(1600.0)
    assert finding.sample_size == 4
    assert finding.share is not None and finding.share > 0.9

    runner_finding = report.runners["cursor-cloud"].delay_finding
    assert runner_finding.status == "concentrated"
    assert runner_finding.stage == "checkpoint→bundle"
    assert runner_finding.measured_cost_seconds == pytest.approx(1600.0)


def test_concentrated_stall_stage_identifies_stage_and_measured_lost_cost():
    observations = []
    progress = []
    for i in range(4):
        lane_id = f"stall-cp-{i}"
        base = i * 1000
        observations.extend(
            _attempt_obs(
                lane_id,
                base + 10,
                base + 610,
                "timed-out",
                "handover-timeout",
                runner="cursor-cloud",
                slice=i,
            )
        )
        progress.append(
            _progress_record(
                lane_id,
                runner="cursor-cloud",
                milestones={
                    "LAUNCH_CALLED": base,
                    "RUNNER_ACCEPTED": base + 10,
                    "FIRST_ACTIVITY": base + 20,
                    "CHECKPOINT": base + 40,
                },
            )
        )

    report = build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL)

    finding = report.delay_finding
    assert finding.status == "concentrated"
    assert finding.kind == "stall-stage"
    assert finding.stage == "checkpoint-without-bundle"
    assert finding.measured_cost_seconds == pytest.approx(2400.0)
    assert finding.sample_size == 4
    assert report.runners["cursor-cloud"].intervals["checkpoint→bundle"].sample_size == 0
    assert report.runners["cursor-cloud"].intervals["checkpoint→bundle"].unknown_counts == {
        "unknown:not-reached": 4
    }


def test_sparse_observations_explicitly_withhold_a_cause():
    sparse_obs = [
        *_attempt_obs("s1", 10, 410, "reported", runner="cursor-cloud", slice=0),
        *_attempt_obs("s2", 20, 420, "reported", runner="cursor-cloud", slice=1),
    ]
    sparse_progress = [
        _progress_record(
            "s1",
            runner="cursor-cloud",
            milestones={
                "LAUNCH_CALLED": 0,
                "RUNNER_ACCEPTED": 10,
                "FIRST_ACTIVITY": 20,
                "CHECKPOINT": 30,
                "BUNDLE": 410,
            },
        ),
        _progress_record(
            "s2",
            runner="cursor-cloud",
            milestones={
                "LAUNCH_CALLED": 10,
                "RUNNER_ACCEPTED": 20,
                "FIRST_ACTIVITY": 30,
                "CHECKPOINT": 40,
                "BUNDLE": 420,
            },
        ),
    ]
    report = build_diagnosis(sparse_obs, sparse_progress, repo=REPO, since=SINCE, until=UNTIL)
    assert report.delay_finding.status == "withheld"
    assert report.delay_finding.stage is None
    assert "sparse" in report.delay_finding.reason.lower()
    assert "withheld" in render_text(report).lower()

    mostly_unobserved = [
        obs
        for i in range(5)
        for obs in _attempt_obs(f"u{i}", i * 100, i * 100 + 50, "timed-out", "no-result-in-time", slice=i)
    ]
    report_unobserved = build_diagnosis(mostly_unobserved, (), repo=REPO, since=SINCE, until=UNTIL)
    assert report_unobserved.delay_finding.status == "withheld"
    assert report_unobserved.delay_finding.stage is None
    assert report_unobserved.runners["cursor-cloud"].unknown_attempt_seconds == pytest.approx(250.0)


def test_cli_invocation_is_read_only_and_reproducible(tmp_path: Path):
    obs_file = tmp_path / "observations.jsonl"
    progress_dir = tmp_path / "qa-progress"
    progress_dir.mkdir()
    db_file = tmp_path / "snapshot.db"
    _seed_qa_db(db_file)

    observations = [
        *_attempt_obs("a1", 10, 310, "reported", runner="cursor-cloud", slice=0),
        *_attempt_obs("a2", 20, 620, "timed-out", "no-result-in-time", runner="cursor-cloud", slice=1),
    ]
    obs_file.write_text("\n".join(json.dumps(row) for row in observations) + "\n", encoding="utf-8")

    recorder = ProgressRecorder(progress_dir)
    attempt = Attempt("a1", "run-1", 1, "cursor-cloud")
    recorder.record(attempt, Milestone.LAUNCH_CALLED, T + 0)
    recorder.record(attempt, Milestone.RUNNER_ACCEPTED, T + 10)
    recorder.record(attempt, Milestone.FIRST_ACTIVITY, T + 25)
    recorder.record(attempt, Milestone.CHECKPOINT, T + 110)
    recorder.record(attempt, Milestone.BUNDLE, T + 310)

    db_recorder = ProgressRecorder(progress_dir)
    db_attempt = Attempt("db-lane-1", "run-1", 1, "cursor-cloud")
    db_recorder.record(db_attempt, Milestone.LAUNCH_CALLED, T + 0)
    db_recorder.record(db_attempt, Milestone.RUNNER_ACCEPTED, T + 10)
    db_recorder.record(db_attempt, Milestone.FIRST_ACTIVITY, T + 20)
    db_recorder.record(db_attempt, Milestone.CHECKPOINT, T + 50)
    db_recorder.record(db_attempt, Milestone.BUNDLE, T + 110)

    def _snapshot_tree(root: Path) -> dict[str, bytes]:
        return {
            str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    before_tree = _snapshot_tree(tmp_path)

    all_paths = [tmp_path, progress_dir, *tmp_path.rglob("*")]
    for p in reversed(all_paths):
        os.chmod(p, 0o555 if p.is_dir() else 0o444)
    try:
        cmd_obs = [
            sys.executable,
            str(SCRIPT),
            "--project", REPO,
            "--since", "2026-12-14T00:00:00Z",
            "--until", "2026-12-15T00:00:00Z",
            "--observations", str(obs_file),
            "--progress", str(progress_dir),
        ]
        res1 = subprocess.run(cmd_obs, capture_output=True, text=True, check=False)
        res2 = subprocess.run(cmd_obs, capture_output=True, text=True, check=False)
        assert res1.returncode == 0, res1.stderr
        assert res1.stdout == res2.stdout
        assert "Census reconciliation: OK" in res1.stdout
        assert "setup-failure-with-doctor" in res1.stdout
        assert "measured-regression" in res1.stdout

        res_json = subprocess.run(
            [*cmd_obs, "--format", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_json.returncode == 0, res_json.stderr
        payload = json.loads(res_json.stdout)
        assert payload["reconciliation"]["reconciled"] is True
        assert len(payload["recovery_replays"]) == 7

        cmd_db = [
            sys.executable,
            str(SCRIPT),
            "--project", REPO,
            "--since", "2026-12-14T00:00:00Z",
            "--until", "2026-12-15T00:00:00Z",
            "--db", str(db_file),
            "--progress", str(progress_dir),
            "--format", "json",
        ]
        res_db = subprocess.run(cmd_db, capture_output=True, text=True, check=False)
        assert res_db.returncode == 0, res_db.stderr
        db_payload = json.loads(res_db.stdout)
        assert db_payload["reconciliation"]["attempts"] == 1
        assert db_payload["reconciliation"]["reconciled"] is True
    finally:
        for p in all_paths:
            os.chmod(p, 0o755 if p.is_dir() else 0o644)

    assert _snapshot_tree(tmp_path) == before_tree


def test_diagnosis_and_cli_cannot_retry_deliver_or_mutate():
    allowed_lib = {
        "__future__",
        "collections",
        "collections.abc",
        "dataclasses",
        "datetime",
        "json",
        "math",
        "pathlib",
        "shutil",
        "sqlite3",
        "tempfile",
        "typing",
        "lib.eval_lane_health",
        "lib.qa_attribution",
        "lib.qa_lane_progress",
        "lib.qa_recovery",
    }
    allowed_script = {
        "__future__",
        "argparse",
        "datetime",
        "json",
        "math",
        "pathlib",
        "sys",
        "lib.eval_lane_health",
        "lib.qa_lane_diagnosis",
    }
    for path, allowed in ((LIB_FILE, allowed_lib), (SCRIPT, allowed_script)):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = {
            name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for name in ([node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names])
        }
        assert imported <= allowed, f"unexpected imports in {path.name}: {imported - allowed}"


def test_launch_redirect_joins_only_runner_at_cutoff_and_replay_is_order_independent():
    observations = [
        _obs("r1", 0, "launching", started=0, runner="claude-cloud"),
        _obs("r1", 2, "launching", started=0, runner="cursor-cloud"),
        _obs("r1", 20, "running", started=15, runner="cursor-cloud"),
        _obs("r1", 120, "reported", started=15, finished=115, runner="cursor-cloud"),
    ]
    progress = [
        _progress_record("r1", runner="claude-cloud", milestones={"LAUNCH_CALLED": 0}),
        _progress_record(
            "r1",
            runner="cursor-cloud",
            milestones={
                "LAUNCH_CALLED": 2,
                "RUNNER_ACCEPTED": 15,
                "FIRST_ACTIVITY": 35,
                "CHECKPOINT": 85,
                "BUNDLE": 115,
            },
        ),
    ]
    expected = build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL)
    assert list(expected.runners) == ["cursor-cloud"]
    cursor = expected.runners["cursor-cloud"]
    assert cursor.stage_counts == {"handover-complete": 1}
    assert cursor.intervals["launch→accept"].p50_seconds == pytest.approx(13.0)
    assert cursor.intervals["checkpoint→bundle"].p50_seconds == pytest.approx(30.0)
    assert expected.reconciliation.reconciled is True

    for seed in range(5):
        obs_shuffled = list(observations) + observations[:2]
        prog_shuffled = list(progress) + progress[:1]
        random.Random(seed).shuffle(obs_shuffled)
        random.Random(seed + 100).shuffle(prog_shuffled)
        actual = build_diagnosis(obs_shuffled, prog_shuffled, repo=REPO, since=SINCE, until=UNTIL)
        assert actual == expected
        assert render_text(actual) == render_text(expected)


def test_cli_documents_read_only_invocation_and_rejects_non_utc_cutoff(tmp_path: Path):
    help_res = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_res.returncode == 0
    assert "--project" in help_res.stdout
    assert "--until" in help_res.stdout
    assert "read-only" in help_res.stdout.lower()

    obs_file = tmp_path / "obs.jsonl"
    obs_file.write_text("", encoding="utf-8")
    bad = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--project", REPO,
            "--until", "2026-12-15T00:00:00-05:00",
            "--observations", str(obs_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert "UTC" in bad.stderr


def test_db_groups_regression_and_base_check_lanes_by_pr_head(tmp_path: Path):
    db_path = tmp_path / "input.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE qa_runs (
                run_id TEXT PRIMARY KEY,
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                head TEXT NOT NULL,
                runner TEXT NOT NULL,
                state TEXT NOT NULL,
                started_at REAL NOT NULL
            );
            CREATE TABLE qa_lanes (
                lane_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                slice INTEGER NOT NULL,
                kind TEXT NOT NULL,
                lane_no INTEGER NOT NULL,
                scenarios TEXT NOT NULL,
                commit_sha TEXT NOT NULL,
                base_commit TEXT NOT NULL,
                runner TEXT NOT NULL,
                agent_id TEXT,
                agent_url TEXT,
                state TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                reason TEXT,
                result TEXT,
                started_at REAL NOT NULL,
                finished_at REAL,
                launch_called_at REAL,
                activity_polls INTEGER
            );
            """
        )
        conn.executemany(
            "INSERT INTO qa_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("run-1", "a/b", "8", "head-1", "cursor-cloud", "reported", 10.0),
                ("run-2", "a/b", "8", "head-2", "cursor-cloud", "reported", 120.0),
            ],
        )
        conn.executemany(
            "INSERT INTO qa_lanes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "reg-1", "run-1", "job-1", 0, "regression", 1, '["s1"]', "base-sha", "base-sha",
                    "cursor-cloud", "agent-1", None, "reported", 1, None, "PASS",
                    10.0, 110.0, 0.0, 1,
                ),
                (
                    "reg-2", "run-2", "job-2", 0, "regression", 1, '["s1"]', "base-sha", "base-sha",
                    "cursor-cloud", "agent-2", None, "reported", 1, None, "PASS",
                    120.0, 220.0, 115.0, 1,
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--project", "a/b",
            "--since", "1970-01-01T00:00:00Z",
            "--until", "1970-01-01T00:16:40Z",
            "--db", str(db_path),
            "--format", "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    rec = payload["reconciliation"]
    assert rec["reconciled"] is True
    assert rec["lanes"] == 2
    assert rec["attempts"] == 2
    assert rec["retries"] == 0
    assert rec["lane_seconds"] == pytest.approx(200.0)

    # Same PR head retries on base-check still group as 1 lane with 1 retry,
    # while distinct PR heads stay separate lanes.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO qa_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("run-3", "a/b", "8", "head-3", "cursor-cloud", "reported", 300.0),
        )
        conn.executemany(
            "INSERT INTO qa_lanes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "bc-1", "run-3", "job-3", 0, "base-check", 1, '["s1"]', "base-sha", "base-sha",
                    "cursor-cloud", "agent-3", None, "timed-out", 1, "no-result-in-time", None,
                    300.0, 350.0, 295.0, 0,
                ),
                (
                    "bc-2", "run-3", "job-3", 0, "base-check", 2, '["s1"]', "base-sha", "base-sha",
                    "cursor-cloud", "agent-4", None, "reported", 2, None, "PASS",
                    360.0, 410.0, 355.0, 1,
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    res2 = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--project", "a/b",
            "--since", "1970-01-01T00:00:00Z",
            "--until", "1970-01-01T00:16:40Z",
            "--db", str(db_path),
            "--format", "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    rec2 = json.loads(res2.stdout)["reconciliation"]
    assert rec2["reconciled"] is True
    assert rec2["lanes"] == 3
    assert rec2["attempts"] == 4
    assert rec2["retries"] == 1
    assert rec2["lane_seconds"] == pytest.approx(310.0)


def test_recovery_requires_explicit_boolean_proof(tmp_path: Path):
    empty_obs = tmp_path / "empty.jsonl"
    empty_obs.write_text("", encoding="utf-8")
    cases_file = tmp_path / "cases.json"
    cases_file.write_text(
        json.dumps(
            [
                {
                    "case_id": "prod-omitted",
                    "head": "h",
                    "current": {"id": "r1", "head": "h", "cause": "product-defect"},
                },
                {
                    "case_id": "prod-string-false",
                    "head": "h",
                    "proof": "false",
                    "current": {"id": "r2", "head": "h", "cause": "product-defect"},
                },
                {
                    "case_id": "prod-string-true",
                    "head": "h",
                    "proof": "true",
                    "current": {"id": "r3", "head": "h", "cause": "product-defect"},
                },
                {
                    "case_id": "prod-bool-false",
                    "head": "h",
                    "proof": False,
                    "current": {"id": "r4", "head": "h", "cause": "product-defect"},
                },
                {
                    "case_id": "setup-omitted-proof",
                    "head": "h",
                    "doctor_ok": True,
                    "current": {
                        "id": "r5",
                        "head": "h",
                        "cause": "setup-failure",
                        "setup": "Lane doctor: Chrome did not start",
                    },
                },
                {
                    "case_id": "setup-explicit-proof",
                    "head": "h",
                    "proof": True,
                    "doctor_ok": True,
                    "current": {
                        "id": "r6",
                        "head": "h",
                        "cause": "setup-failure",
                        "setup": "Lane doctor: Chrome did not start",
                    },
                },
                {
                    "case_id": "checks-string-ok",
                    "head": "h",
                    "proof": True,
                    "head_checks": {
                        "boot": {"ok": "false", "detail": "booted"},
                        "fixture": {"ok": True, "detail": "ready"},
                        "app": {"id": "checkout", "result": "failed", "observed": "500", "cause": "product"},
                        "artifact": {"ok": True, "detail": "bundle"},
                    },
                    "base_checks": {
                        "boot": {"ok": True, "detail": "booted"},
                        "fixture": {"ok": True, "detail": "ready"},
                        "app": {"id": "checkout", "result": "verified", "observed": "200"},
                        "artifact": {"ok": True, "detail": "bundle"},
                    },
                },
            ]
        ),
        encoding="utf-8",
    )

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--project", "a/b",
            "--since", "1970-01-01T00:00:00Z",
            "--until", "1970-01-01T00:16:40Z",
            "--observations", str(empty_obs),
            "--recovery-cases", str(cases_file),
            "--format", "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    replays = {entry["case_id"]: entry for entry in json.loads(res.stdout)["recovery_replays"]}

    for cid in (
        "prod-omitted",
        "prod-string-false",
        "prod-string-true",
        "prod-bool-false",
        "setup-omitted-proof",
        "checks-string-ok",
    ):
        assert replays[cid]["action"] == "review", cid
        assert replays[cid]["owner"] == "qa", cid
        assert replays[cid]["repeats"] == 0, cid

    assert replays["setup-explicit-proof"]["action"] == "repeat"
    assert replays["setup-explicit-proof"]["repeats"] == 1
    assert replays["setup-explicit-proof"]["doctor_status"] == "passed"

    # Direct Python API must also fail closed when proof is omitted or non-boolean.
    py_replays = {
        entry.case_id: entry
        for entry in replay_recovery(
            (
                RecoveryCase(
                    case_id="py-default-proof",
                    label="omitted proof",
                    head=HEAD,
                    current=QaFailure("r-py-1", HEAD, "product-defect"),
                ),
                RecoveryCase(
                    case_id="py-string-proof",
                    label="string proof",
                    head=HEAD,
                    current=QaFailure("r-py-2", HEAD, "product-defect"),
                    proof="false",  # type: ignore[arg-type]
                ),
            )
        )
    }
    assert py_replays["py-default-proof"].action == "review"
    assert py_replays["py-string-proof"].action == "review"


def test_delay_concentration_counts_only_attempts_contributing_measured_cost(tmp_path: Path):
    obs_file = tmp_path / "rows.jsonl"
    progress_dir = tmp_path / "qa-progress"
    progress_dir.mkdir()
    rows = [
        {
            "lane_id": "s0", "repo": "a/b", "pr": 1, "kind": "head", "slice": 0, "head": "h",
            "runner": "cursor-cloud", "started_at": 100.0, "state": "running", "reason": None, "at": 100.0,
        },
        {
            "lane_id": "s0", "repo": "a/b", "pr": 1, "kind": "head", "slice": 0, "head": "h",
            "runner": "cursor-cloud", "started_at": 100.0, "finished_at": 700.0,
            "state": "timed-out", "reason": "no-result-in-time", "at": 700.0,
        },
        {
            "lane_id": "s1", "repo": "a/b", "pr": 1, "kind": "head", "slice": 1, "head": "h",
            "runner": "cursor-cloud", "started_at": 100.0, "state": "running", "reason": None, "at": 700.0,
        },
        {
            "lane_id": "s2", "repo": "a/b", "pr": 1, "kind": "head", "slice": 2, "head": "h",
            "runner": "cursor-cloud", "started_at": 100.0, "state": "running", "reason": None, "at": 700.0,
        },
    ]
    obs_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    for lane_id in ("s0", "s1", "s2"):
        (progress_dir / f"{lane_id}-1.json").write_text(
            json.dumps(
                {
                    "lane_id": lane_id,
                    "run_id": "run-1",
                    "attempt": 1,
                    "runner": "cursor-cloud",
                    "reached": "RUNNER_ACCEPTED",
                    "observed": {"RUNNER_ACCEPTED": 100.0},
                }
            ),
            encoding="utf-8",
        )

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--project", "a/b",
            "--since", "1970-01-01T00:00:00Z",
            "--until", "1970-01-01T00:16:40Z",
            "--observations", str(obs_file),
            "--progress", str(progress_dir),
            "--format", "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["delay_finding"]["status"] == "withheld"
    assert payload["delay_finding"]["stage"] is None
    assert payload["delay_finding"]["measured_cost_seconds"] is None
    runner_diag = payload["runners"]["cursor-cloud"]
    assert runner_diag["delay_finding"]["status"] == "withheld"
    assert runner_diag["delay_finding"]["stage"] is None
    assert runner_diag["stage_counts"] == {"accepted-observer-unknown": 3}
    assert runner_diag["unknown_attempt_seconds"] == pytest.approx(600.0)

    # Non-lost (product) attempts and zero-cost interval samples must not inflate concentration counts.
    mixed_obs = [
        *_attempt_obs("m0", 10, 610, "timed-out", "handover-timeout", slice=0),
        *_attempt_obs("m1", 20, 120, "reported", slice=1),
        *_attempt_obs("m2", 30, 130, "reported", slice=2),
    ]
    mixed_prog = [
        _progress_record("m0", milestones={"RUNNER_ACCEPTED": 10, "CHECKPOINT": 20}),
        _progress_record("m1", milestones={"RUNNER_ACCEPTED": 20, "CHECKPOINT": 30}),
        _progress_record("m2", milestones={"RUNNER_ACCEPTED": 30, "CHECKPOINT": 40}),
    ]
    mixed_report = build_diagnosis(mixed_obs, mixed_prog, repo=REPO, since=SINCE, until=UNTIL)
    assert mixed_report.delay_finding.status == "withheld"
    assert mixed_report.runners["cursor-cloud"].delay_finding.status == "withheld"

    zero_interval_obs = [
        *_attempt_obs("z0", 0, 600, "reported", slice=0),
        *_attempt_obs("z1", 1000, 1010, "reported", slice=1),
        *_attempt_obs("z2", 2000, 2010, "reported", slice=2),
    ]
    zero_interval_prog = [
        _progress_record(
            "z0",
            milestones={
                "LAUNCH_CALLED": 0, "RUNNER_ACCEPTED": 0, "FIRST_ACTIVITY": 0,
                "CHECKPOINT": 0, "BUNDLE": 600,
            },
        ),
        _progress_record(
            "z1",
            milestones={
                "LAUNCH_CALLED": 1000, "RUNNER_ACCEPTED": 1002, "FIRST_ACTIVITY": 1005,
                "CHECKPOINT": 1010, "BUNDLE": 1010,
            },
        ),
        _progress_record(
            "z2",
            milestones={
                "LAUNCH_CALLED": 2000, "RUNNER_ACCEPTED": 2002, "FIRST_ACTIVITY": 2005,
                "CHECKPOINT": 2010, "BUNDLE": 2010,
            },
        ),
    ]
    zero_report = build_diagnosis(zero_interval_obs, zero_interval_prog, repo=REPO, since=SINCE, until=UNTIL)
    assert zero_report.delay_finding.status == "withheld"
    assert zero_report.runners["cursor-cloud"].delay_finding.status == "withheld"


def test_wal_snapshot_read_leaves_frozen_inputs_unchanged(tmp_path: Path):
    live_dir = tmp_path / "live"
    snap_dir = tmp_path / "writable-snap"
    ro_snap_dir = tmp_path / "readonly-snap"
    shm_snap_dir = tmp_path / "shm-snap"
    for d in (live_dir, snap_dir, ro_snap_dir, shm_snap_dir):
        d.mkdir()

    live_db = live_dir / "input.db"
    writer = sqlite3.connect(live_db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.executescript(
            """
            CREATE TABLE qa_runs (
                run_id TEXT PRIMARY KEY,
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                head TEXT NOT NULL,
                runner TEXT NOT NULL,
                state TEXT NOT NULL,
                started_at REAL NOT NULL
            );
            CREATE TABLE qa_lanes (
                lane_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                slice INTEGER NOT NULL,
                kind TEXT NOT NULL,
                lane_no INTEGER NOT NULL,
                scenarios TEXT NOT NULL,
                commit_sha TEXT NOT NULL,
                base_commit TEXT NOT NULL,
                runner TEXT NOT NULL,
                agent_id TEXT,
                agent_url TEXT,
                state TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                reason TEXT,
                result TEXT,
                started_at REAL NOT NULL,
                finished_at REAL,
                launch_called_at REAL,
                activity_polls INTEGER
            );
            """
        )
        writer.execute(
            "INSERT INTO qa_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("run-wal-1", "a/b", "8", "head-1", "cursor-cloud", "reported", 10.0),
        )
        writer.execute(
            "INSERT INTO qa_lanes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "wal-lane-1", "run-wal-1", "job-1", 0, "head", 1, '["s1"]', "head-1", "base-1",
                "cursor-cloud", "agent-1", None, "reported", 1, None, "PASS",
                10.0, 110.0, 0.0, 1,
            ),
        )
        writer.commit()
        wal_file = Path(f"{live_db}-wal")
        assert wal_file.exists() and wal_file.stat().st_size > 0
        for target_dir in (snap_dir, ro_snap_dir, shm_snap_dir):
            shutil.copyfile(live_db, target_dir / "input.db")
            shutil.copyfile(wal_file, target_dir / "input.db-wal")
        (shm_snap_dir / "input.db-shm").write_bytes(b"frozen-shm-sentinel")
    finally:
        writer.close()

    def _dir_snapshot(directory: Path) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if p.is_file()}

    # 1. Writable snapshot directory without -shm must not have input.db-shm created.
    before_writable = _dir_snapshot(snap_dir)
    assert sorted(before_writable) == ["input.db", "input.db-wal"]
    res_w = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--project", "a/b",
            "--since", "1970-01-01T00:00:00Z",
            "--until", "1970-01-01T00:16:40Z",
            "--db", str(snap_dir / "input.db"),
            "--format", "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_w.returncode == 0, res_w.stderr
    assert json.loads(res_w.stdout)["reconciliation"]["attempts"] == 1
    assert _dir_snapshot(snap_dir) == before_writable
    assert not (snap_dir / "input.db-shm").exists()

    # 2. Writable snapshot directory with an existing -shm must leave -shm untouched.
    before_shm = _dir_snapshot(shm_snap_dir)
    res_shm = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--project", "a/b",
            "--since", "1970-01-01T00:00:00Z",
            "--until", "1970-01-01T00:16:40Z",
            "--db", str(shm_snap_dir / "input.db"),
            "--format", "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_shm.returncode == 0, res_shm.stderr
    assert json.loads(res_shm.stdout)["reconciliation"]["attempts"] == 1
    assert _dir_snapshot(shm_snap_dir) == before_shm

    # 3. Read-only snapshot directory with -wal and no -shm must still succeed cleanly.
    before_ro = _dir_snapshot(ro_snap_dir)
    for child in ro_snap_dir.iterdir():
        os.chmod(child, 0o444)
    os.chmod(ro_snap_dir, 0o555)
    try:
        res_ro = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--project", "a/b",
                "--since", "1970-01-01T00:00:00Z",
                "--until", "1970-01-01T00:16:40Z",
                "--db", str(ro_snap_dir / "input.db"),
                "--format", "json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_ro.returncode == 0, res_ro.stderr
        assert json.loads(res_ro.stdout)["reconciliation"]["attempts"] == 1
    finally:
        os.chmod(ro_snap_dir, 0o755)
        for child in ro_snap_dir.iterdir():
            os.chmod(child, 0o644)
    assert _dir_snapshot(ro_snap_dir) == before_ro


def test_offline_observer_states():
    observations = [
        *_attempt_obs("obs-legacy", 10, 310, "timed-out", "no-result-in-time", slice=0),
        *_attempt_obs("obs-unavail", 20, 320, "timed-out", "no-result-in-time", slice=1),
        *_attempt_obs("obs-avail", 30, 330, "timed-out", "no-result-in-time", slice=2),
        *_attempt_obs("obs-bundle", 40, 240, "reported", slice=3),
    ]
    progress = [
        _progress_record("obs-legacy", milestones={"RUNNER_ACCEPTED": 10}, legacy=True),
        _progress_record("obs-unavail", milestones={"RUNNER_ACCEPTED": 20}, observer="unavailable"),
        _progress_record("obs-avail", milestones={"RUNNER_ACCEPTED": 30}, observer="available"),
        _progress_record(
            "obs-bundle",
            milestones={"LAUNCH_CALLED": 35, "RUNNER_ACCEPTED": 40, "CHECKPOINT": 140, "BUNDLE": 240},
            observer="unavailable",
        ),
    ]

    report = build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL)
    cursor = report.runners["cursor-cloud"]
    assert cursor.stage_counts == {
        "accepted-observer-unknown": 1,
        "accepted-observer-unavailable": 1,
        "accepted-without-activity": 1,
        "handover-complete": 1,
    }

    replays = {
        entry.case_id: entry
        for entry in replay_recovery(
            (
                RecoveryCase(
                    case_id="unavail-no-product",
                    label="Unavailable observer cannot invent product-defect",
                    head=HEAD,
                    current=QaFailure("r-unavail", HEAD, "product-defect"),
                    proof=True,
                    attempts_left=1,
                    stage="accepted-observer-unavailable",
                    outcome="missing-handover",
                ),
                RecoveryCase(
                    case_id="unknown-no-product",
                    label="Unknown observer cannot invent product-defect",
                    head=HEAD,
                    current=QaFailure("r-unknown", HEAD, "product-defect"),
                    proof=True,
                    attempts_left=1,
                    stage="accepted-observer-unknown",
                    outcome="missing-handover",
                ),
            )
        )
    }
    for case_id in ("unavail-no-product", "unknown-no-product"):
        assert replays[case_id].cause != "product-defect"
        assert replays[case_id].cause == "unknown"
        assert replays[case_id].action == "review"
        assert replays[case_id].owner == "qa"

    cutoff = SINCE + timedelta(seconds=90)
    truncated = build_diagnosis(
        [_obs("obs-bundle", 40, "running", started=40, slice=3)],
        [progress[-1]],
        repo=REPO,
        since=SINCE,
        until=cutoff,
    )
    truncated_cursor = truncated.runners["cursor-cloud"]
    assert truncated_cursor.stage_counts == {"accepted-observer-unavailable": 1}
    assert truncated_cursor.intervals["accept→activity"].unknown_counts == {"unknown:not-observable": 1}


def _slow_warning(observations, progress, *, cutoff: float, threshold: float = 420.0):
    return build_diagnosis(
        observations,
        progress,
        repo=REPO,
        since=SINCE,
        until=SINCE + timedelta(seconds=cutoff),
        slow_warning_seconds=threshold,
    ).slow_warning


def test_slow_warning_flags_an_active_accepted_attempt_once_at_the_threshold():
    running = [_obs("w1", 5, "running", started=0)]
    accepted = _progress_record("w1", milestones={"LAUNCH_CALLED": 0, "RUNNER_ACCEPTED": 10})

    pending = _slow_warning(running, [accepted], cutoff=10 + 419)
    assert pending.status_counts["pending"] == 1
    assert pending.status_counts["flagged"] == 0
    assert pending.stages_by_status == {"pending": {"accepted-without-activity": 1}}

    flagged = _slow_warning(running * 3, [accepted] * 3, cutoff=10 + 420)
    assert flagged.attempts == 1
    assert flagged.status_counts["flagged"] == 1
    assert flagged.outcomes_by_status == {"flagged": {"active": 1}}
    assert flagged.stages_by_status == {"flagged": {"accepted-without-activity": 1}}

    bundled = _progress_record(
        "w1", milestones={"LAUNCH_CALLED": 0, "RUNNER_ACCEPTED": 10, "CHECKPOINT": 200, "BUNDLE": 430}
    )
    assert _slow_warning(running, [bundled], cutoff=430).status_counts["cleared"] == 1
    finished = [*running, _obs("w1", 430, "reported", started=0, finished=430)]
    assert _slow_warning(finished, [accepted], cutoff=430).status_counts["cleared"] == 1
    cancelled = [*running, _obs("w1", 430, "cancelled", started=0, finished=430)]
    assert _slow_warning(cancelled, [accepted], cutoff=430).status_counts["censored"] == 1

    late_bundle = _progress_record(
        "w1", milestones={"LAUNCH_CALLED": 0, "RUNNER_ACCEPTED": 10, "BUNDLE": 431}
    )
    late_read = [*running, _obs("w1", 431, "reported", started=0, finished=425)]
    leaked = _slow_warning(late_read, [late_bundle], cutoff=430)
    assert leaked.status_counts["flagged"] == 1
    assert leaked.stages_by_status == {"flagged": {"accepted-without-activity": 1}}

    unavailable = _progress_record("w1", milestones={"RUNNER_ACCEPTED": 10}, observer="unavailable")
    blind = _slow_warning(running, [unavailable], cutoff=430)
    assert blind.stages_by_status == {"flagged": {"accepted-observer-unavailable": 1}}

    no_progress = _slow_warning(running, [], cutoff=430)
    assert no_progress.status_counts["unavailable"] == 1
    assert no_progress.status_counts["flagged"] == 0


def test_slow_warning_replay_after_completion_separates_outcomes_and_keeps_gaps_visible():
    def accepted(lane: str, **extra: float) -> dict:
        return _progress_record(lane, milestones={"LAUNCH_CALLED": 0, "RUNNER_ACCEPTED": 10, **extra})

    observations = [
        *_attempt_obs("late", 0, 700, "reported", slice=0),
        *_attempt_obs("timeout-1", 0, 1800, "timed-out", "no-result-in-time", slice=1),
        *_attempt_obs("timeout-2", 1900, 3700, "timed-out", "no-result-in-time", slice=1),
        *_attempt_obs("cancel-late", 0, 600, "cancelled", slice=2),
        *_attempt_obs("cancel-early", 0, 200, "cancelled", slice=3),
        *_attempt_obs("fast", 0, 100, "reported", slice=4),
        _obs("still-running", 86000, "running", started=86000, slice=5),
        *_attempt_obs("unaccepted", 0, 1800, "timed-out", "no-result-in-time", slice=6),
        *_attempt_obs("no-accept-time", 0, 1800, "timed-out", "no-result-in-time", slice=7),
        *_attempt_obs("no-progress", 0, 1800, "timed-out", "no-result-in-time", slice=8),
        *_attempt_obs("conflict", 0, 1800, "timed-out", "no-result-in-time", slice=9),
    ]
    progress = [
        accepted("late", CHECKPOINT=200, BUNDLE=700),
        accepted("timeout-1"),
        _progress_record("timeout-2", milestones={"LAUNCH_CALLED": 1900, "RUNNER_ACCEPTED": 1910}),
        accepted("cancel-late", FIRST_ACTIVITY=30),
        accepted("cancel-early"),
        accepted("fast", CHECKPOINT=60, BUNDLE=100),
        _progress_record("still-running", milestones={"RUNNER_ACCEPTED": 86200}),
        _progress_record("unaccepted", milestones={"LAUNCH_CALLED": 0}),
        _progress_record("no-accept-time", milestones={"LAUNCH_CALLED": 0, "FIRST_ACTIVITY": 30}),
        accepted("conflict"),
        accepted("conflict", FIRST_ACTIVITY=30),
    ]

    expected = _slow_warning(observations, progress, cutoff=86400)
    assert expected.attempts == 11
    assert expected.status_counts == {
        "flagged": 4,
        "pending": 1,
        "cleared": 1,
        "censored": 1,
        "unaccepted": 1,
        "missing-acceptance-time": 1,
        "unavailable": 1,
        "ambiguous": 1,
    }
    assert expected.outcomes_by_status == {
        "flagged": {"product": 1, "no-result": 2, "cancelled": 1},
        "pending": {"active": 1},
        "cleared": {"product": 1},
        "censored": {"cancelled": 1},
        "unaccepted": {"no-result": 1},
        "missing-acceptance-time": {"no-result": 1},
        "unavailable": {"no-result": 1},
        "ambiguous": {"no-result": 1},
    }
    assert expected.stages_by_status["flagged"] == {
        "accepted-without-activity": 2,
        "activity-without-checkpoint": 1,
        "checkpoint-without-bundle": 1,
    }

    repeated = observations + observations[:4]
    random.Random(7).shuffle(repeated)
    assert _slow_warning(repeated, progress + progress[:3], cutoff=86400) == expected

    text = render_text(build_diagnosis(
        observations, progress, repo=REPO, since=SINCE, until=UNTIL, slow_warning_seconds=420
    ))
    assert (
        "  flagged 4/11: no-result-timeout=2, late-product-report=1, censored-cancellation=1"
    ) in text


def test_slow_warning_cli_is_opt_in_offline_deterministic_and_redacted(tmp_path: Path):
    obs_file = tmp_path / "observations.jsonl"
    progress_file = tmp_path / "progress.jsonl"
    observations = [
        *_attempt_obs("lane-secret-late", 0, 400, "reported", slice=0),
        *_attempt_obs("lane-secret-fast", 0, 100, "reported", slice=1),
        _obs("lane-secret-live", 85000, "running", started=85000, slice=2),
    ]
    progress = [
        _progress_record("lane-secret-late", milestones={"RUNNER_ACCEPTED": 10, "CHECKPOINT": 50, "BUNDLE": 400}),
        _progress_record("lane-secret-fast", milestones={"RUNNER_ACCEPTED": 10, "BUNDLE": 100}),
        _progress_record("lane-secret-live", milestones={"RUNNER_ACCEPTED": 86200}),
    ]
    obs_file.write_text("\n".join(json.dumps(r) for r in observations) + "\n", encoding="utf-8")
    progress_file.write_text("\n".join(json.dumps(r) for r in progress) + "\n", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    base = [
        sys.executable, str(SCRIPT),
        "--project", REPO,
        "--since", "2026-12-14T00:00:00Z",
        "--until", "2026-12-15T00:00:00Z",
        "--observations", str(obs_file),
        "--progress", str(progress_file),
    ]
    paths = [tmp_path, *tmp_path.iterdir()]
    for p in reversed(paths):
        os.chmod(p, 0o555 if p.is_dir() else 0o444)
    try:
        def run(*extra: str) -> str:
            res = subprocess.run([*base, *extra], capture_output=True, text=True, check=False)
            assert res.returncode == 0, res.stderr
            return res.stdout

        plain_text, plain_json = run(), run("--format", "json")
        warned = [run("--slow-warning-seconds", "300") for _ in range(2)]
        warned_json = [run("--slow-warning-seconds", "300", "--format", "json") for _ in range(2)]
        rejected = [
            subprocess.run([*base, "--slow-warning-seconds", bad], capture_output=True, text=True, check=False)
            for bad in ("0", "-5", "nan", "inf")
        ]
    finally:
        for p in paths:
            os.chmod(p, 0o755 if p.is_dir() else 0o644)

    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    reference = build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL)
    assert plain_text == render_text(reference)
    assert "Slow attempt warning" not in plain_text
    assert "slow_warning" not in json.loads(plain_json)

    assert warned[0] == warned[1]
    assert warned_json[0] == warned_json[1]
    assert warned[0].startswith(plain_text.rstrip("\n"))
    assert "Slow attempt warning (opt-in): alert 300s after acceptance" in warned[0]
    assert "  flagged 1/3: late-product-report=1 | stages: checkpoint-without-bundle=1" in warned[0]
    assert "  pending 1/3: active=1 | stages: accepted-without-activity=1" in warned[0]
    assert "lane-secret" not in warned[0] + warned_json[0]

    payload = json.loads(warned_json[0])
    assert {k: v for k, v in payload.items() if k != "slow_warning"} == json.loads(plain_json)
    assert payload["slow_warning"]["threshold_seconds"] == 300
    assert payload["slow_warning"]["cutoff"] == "2026-12-15T00:00:00Z"
    assert payload["slow_warning"]["status_counts"]["flagged"] == 1
    assert payload["slow_warning"]["status_counts"]["cleared"] == 1
    assert payload["slow_warning"]["outcomes_by_status"]["flagged"] == {"product": 1}

    for res in rejected:
        assert res.returncode == 2
        assert "--slow-warning-seconds" in res.stderr


def test_slow_warning_ignores_progress_differences_after_the_cutoff():
    running = [_obs("a", 1, "running")]
    snapshot = _progress_record("a", milestones={"RUNNER_ACCEPTED": 0})
    later = _progress_record("a", milestones={"RUNNER_ACCEPTED": 0, "BUNDLE": 421})
    alone = _slow_warning(running, [snapshot], cutoff=420)
    assert alone.status_counts["flagged"] == 1
    assert _slow_warning(running, [later], cutoff=420) == alone
    assert _slow_warning(running, [snapshot, later], cutoff=420) == alone
    assert _slow_warning(running, [later, snapshot], cutoff=420) == alone

    disagree = _progress_record("a", milestones={"RUNNER_ACCEPTED": 0, "FIRST_ACTIVITY": 30})
    assert _slow_warning(running, [snapshot, disagree], cutoff=420).status_counts["ambiguous"] == 1


@pytest.mark.parametrize(
    ("state", "reason", "outcome"),
    [
        ("reported", None, "product"),
        ("cancelled", None, "cancelled"),
        ("timed-out", "no-result-in-time", "no-result"),
    ],
)
def test_slow_warning_resolves_the_attempt_with_events_at_the_cutoff(state, reason, outcome):
    accepted = _progress_record("a", milestones={"RUNNER_ACCEPTED": 0})
    seen_at_cutoff = _slow_warning([_obs("a", 420, "running")], [accepted], cutoff=420)
    assert seen_at_cutoff.status_counts["flagged"] == 1
    assert seen_at_cutoff.outcomes_by_status == {"flagged": {"active": 1}}

    finished = _attempt_obs("a", 0, 500, state, reason)
    at_finish = _slow_warning(finished, [accepted], cutoff=500)
    assert at_finish.outcomes_by_status == {"flagged": {outcome: 1}}
    after_finish = _slow_warning(finished, [accepted], cutoff=501)
    assert replace(after_finish, cutoff=at_finish.cutoff) == at_finish

    preempted = _slow_warning(_attempt_obs("a", 0, 420, state, reason), [accepted], cutoff=420)
    assert preempted.status_counts["censored" if state == "cancelled" else "cleared"] == 1


def test_slow_warning_cli_snapshot_honors_a_finish_at_the_cutoff(tmp_path: Path):
    db_file = tmp_path / "snapshot.db"
    _seed_qa_db(db_file)
    progress_file = tmp_path / "progress.jsonl"
    progress_file.write_text(
        json.dumps(_progress_record("db-lane-1", milestones={"RUNNER_ACCEPTED": 10})) + "\n", encoding="utf-8"
    )

    def warning_at(until: str) -> dict:
        res = subprocess.run(
            [
                sys.executable, str(SCRIPT),
                "--project", REPO,
                "--db", str(db_file),
                "--progress", str(progress_file),
                "--until", until,
                "--slow-warning-seconds", "100",
                "--format", "json",
            ],
            capture_output=True, text=True, check=False,
        )
        assert res.returncode == 0, res.stderr
        warning = json.loads(res.stdout)["slow_warning"]
        return {k: warning[k] for k in ("status_counts", "outcomes_by_status")}

    at_finish = warning_at("2026-12-14T00:01:50Z")
    assert at_finish["outcomes_by_status"] == {"cleared": {"product": 1}}
    assert warning_at("2026-12-14T00:01:51Z") == at_finish


def _slow_lane_db(
    path: Path,
    *,
    runner: str = "cursor-cloud",
    state: str = "running",
    reason: str | None = None,
    finished: float | None = None,
    started: float = 10.0,
    agent_id: str | None = "agent-1",
    launch: float = 2.0,
) -> Path:
    _seed_qa_db(path)
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            UPDATE qa_lanes SET runner = ?, state = ?, reason = ?, result = NULL, started_at = ?,
                finished_at = ?, launch_called_at = ?, agent_id = ?, activity_polls = ?
            """,
            (
                runner, state, reason, T + started,
                None if finished is None else T + finished, T + launch, agent_id,
                0 if runner == "cursor-cloud" else None,
            ),
        )
    return path


def _slow_db_warning(db: Path, progress: list[dict], *, cutoff: float) -> dict:
    until = SINCE + timedelta(seconds=cutoff)
    warning = build_diagnosis(
        load_observations_from_db(db, repo=REPO, until=until),
        progress,
        repo=REPO,
        since=SINCE,
        until=until,
        slow_warning_seconds=420,
    ).slow_warning
    assert warning is not None
    return {k: getattr(warning, k) for k in ("status_counts", "outcomes_by_status", "stages_by_status")}


def _db_accepted(runner: str = "cursor-cloud", **extra: float) -> dict:
    return _progress_record(
        "db-lane-1", runner=runner, milestones={"LAUNCH_CALLED": 2, "RUNNER_ACCEPTED": 10, **extra}
    )


@pytest.mark.parametrize("runner", ["cursor-cloud", "claude-cloud"])
def test_slow_warning_replays_a_later_db_snapshot_as_the_operator_saw_it(tmp_path: Path, runner: str):
    progress = [_db_accepted(runner)]
    active = _slow_lane_db(tmp_path / "active.db", runner=runner)
    seen = {cutoff: _slow_db_warning(active, progress, cutoff=cutoff) for cutoff in (429, 430)}
    assert seen[429]["outcomes_by_status"] == {"pending": {"active": 1}}
    assert seen[430]["outcomes_by_status"] == {"flagged": {"active": 1}}
    stage = seen[430]["stages_by_status"]["flagged"]

    endings = {
        "product": ("reported", None, 630),
        "no-result": ("timed-out", "no-result-in-time", 1810),
        "cancelled": ("cancelled", None, 630),
    }
    for outcome, (state, reason, finished) in endings.items():
        later = _slow_lane_db(
            tmp_path / f"{outcome}.db", runner=runner, state=state, reason=reason, finished=finished
        )
        for cutoff, expected in seen.items():
            assert _slow_db_warning(later, progress, cutoff=cutoff) == expected, (outcome, cutoff)
        eventual = _slow_db_warning(later, progress, cutoff=finished + 1)
        assert eventual["outcomes_by_status"] == {"flagged": {outcome: 1}}
        assert eventual["stages_by_status"] == {"flagged": stage}


def test_slow_warning_db_replay_ends_at_the_threshold_only_on_evidence_by_then(tmp_path: Path):
    def at_threshold(name: str, progress: dict, **row) -> dict:
        return _slow_db_warning(_slow_lane_db(tmp_path / f"{name}.db", **row), [progress], cutoff=430)

    reported = {"state": "reported", "finished": 470}
    assert at_threshold("bundle-430", _db_accepted(BUNDLE=430), **reported)["status_counts"]["cleared"] == 1
    finish = at_threshold("finish-430", _db_accepted(), state="reported", finished=430)
    assert finish["outcomes_by_status"] == {"cleared": {"product": 1}}
    cancel = at_threshold("cancel-430", _db_accepted(), state="cancelled", finished=430)
    assert cancel["outcomes_by_status"] == {"censored": {"cancelled": 1}}
    late = at_threshold("bundle-431", _db_accepted(BUNDLE=431), **reported)
    assert late["outcomes_by_status"] == {"flagged": {"active": 1}}


@pytest.mark.parametrize(
    ("progress", "row"),
    [
        pytest.param([_db_accepted()], {"agent_id": None}, id="no-agent-id"),
        pytest.param([_db_accepted()], {"finished": None}, id="undated-finish"),
        pytest.param([_db_accepted()], {"state": "timed-out", "reason": "unrecognised"}, id="unknown-result"),
        pytest.param([_db_accepted()], {"started": 12.0}, id="acceptance-mismatch"),
        pytest.param([_db_accepted(runner="claude-cloud")], {}, id="other-runner"),
        pytest.param([_db_accepted(), _db_accepted(FIRST_ACTIVITY=30)], {}, id="conflicting-progress"),
        pytest.param([], {}, id="no-progress"),
        pytest.param([_db_accepted()], {"finished": 300.0}, id="finished-before-cutoff"),
        pytest.param(
            [_progress_record("db-lane-1", run_id="run-2", milestones={"LAUNCH_CALLED": 2, "RUNNER_ACCEPTED": 10})],
            {}, id="other-run",
        ),
        pytest.param(
            [_progress_record("db-lane-1", attempt=2, milestones={"LAUNCH_CALLED": 2, "RUNNER_ACCEPTED": 10})],
            {}, id="other-attempt",
        ),
        pytest.param([_db_accepted(LAUNCH_CALLED=12)], {}, id="progress-launch-after-acceptance"),
        pytest.param([_db_accepted()], {"launch": 12.0}, id="row-launch-after-acceptance"),
        pytest.param([_db_accepted(LAUNCH_CALLED=3)], {}, id="launch-mismatch"),
        pytest.param(
            [_db_accepted("claude-cloud", LAUNCH_CALLED=3)], {"runner": "claude-cloud"}, id="launch-mismatch-claude"
        ),
        pytest.param([_db_accepted(BUNDLE=8)], {}, id="bundle-before-acceptance"),
    ],
)
def test_slow_warning_db_replay_assumes_no_running_interval_without_corroboration(
    tmp_path: Path, progress: list[dict], row: dict
):
    kwargs = {"state": "reported", "finished": 630.0, **row}
    db = _slow_lane_db(tmp_path / "later.db", **kwargs)
    warning = _slow_db_warning(db, progress, cutoff=430)
    assert warning["status_counts"]["flagged"] == 0
    assert "active" not in {o for by in warning["outcomes_by_status"].values() for o in by}


@pytest.mark.parametrize("runner", ["cursor-cloud", "claude-cloud"])
@pytest.mark.parametrize(
    ("identity", "milestones", "status"),
    [
        pytest.param({"run_id": "run-2"}, {"BUNDLE": 420}, "ambiguous", id="other-run"),
        pytest.param({"attempt": 2}, {"BUNDLE": 420}, "ambiguous", id="other-attempt"),
        pytest.param({}, {"BUNDLE": 8}, "ambiguous", id="bundle-before-acceptance"),
        pytest.param({}, {}, "flagged", id="no-bundle"),
        pytest.param({}, {"BUNDLE": 420}, "cleared", id="bundle-420"),
        pytest.param({}, {"BUNDLE": 430}, "cleared", id="bundle-430"),
        pytest.param({}, {"BUNDLE": 431}, "flagged", id="bundle-431"),
        pytest.param({}, {"CHECKPOINT": 431, "BUNDLE": 420}, "cleared", id="future-checkpoint"),
    ],
)
def test_slow_warning_cli_matches_frozen_active_and_reported_snapshots(
    tmp_path: Path, capsys, runner: str, identity: dict, milestones: dict, status: str
):
    active = _slow_lane_db(tmp_path / "active.db", runner=runner)
    later = _slow_lane_db(tmp_path / "later.db", runner=runner, state="reported", finished=650)
    progress_file = tmp_path / "progress.jsonl"
    progress = {**_db_accepted(runner, **milestones), **identity}
    progress_file.write_text(json.dumps(progress) + "\n", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    def run(db: Path, *extra: str) -> dict:
        args = [
            "--project", REPO, "--db", str(db), "--progress", str(progress_file),
            "--until", "2026-12-14T00:07:10Z", "--format", "json", "--launch-spacing-seconds", "30", *extra,
        ]
        assert qa_lane_health.main(args) == 0
        return json.loads(capsys.readouterr().out)

    def warning(db: Path) -> dict:
        plain = run(db)
        warned = run(db, "--slow-warning-seconds", "420")
        result = warned.pop("slow_warning")
        assert "slow_warning" not in plain
        assert warned == plain
        return result

    live = warning(active)
    replay = warning(later)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    outcome = "unknown" if status == "ambiguous" else "active"
    assert replay["outcomes_by_status"] == {status: {outcome: 1}}
    assert live == replay
    assert {key: n for key, n in live["status_counts"].items() if n} == {status: 1}
    if status == "flagged":
        assert "handover-complete" not in live["stages_by_status"][status]


def test_slow_warning_cli_reads_a_later_frozen_db_without_changing_it(tmp_path: Path):
    db = _slow_lane_db(tmp_path / "later.db", state="reported", finished=630)
    progress_file = tmp_path / "progress.jsonl"
    progress_file.write_text(json.dumps(_db_accepted()) + "\n", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    def run(*extra: str) -> dict:
        res = subprocess.run(
            [
                sys.executable, str(SCRIPT), "--project", REPO, "--db", str(db), "--progress", str(progress_file),
                "--until", "2026-12-14T00:07:10Z", "--format", "json", *extra,
            ],
            capture_output=True, text=True, check=False,
        )
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout)

    plain = run()
    warned = run("--slow-warning-seconds", "420")
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert "slow_warning" not in plain
    assert {k: v for k, v in warned.items() if k != "slow_warning"} == plain
    assert warned["slow_warning"]["outcomes_by_status"] == {"flagged": {"active": 1}}


def _spacing(observations, progress=(), *, seconds=30, until=1000):
    return build_diagnosis(
        observations, progress, repo=REPO, since=SINCE, until=SINCE + timedelta(seconds=until),
        launch_spacing_seconds=seconds,
    ).launch_spacing


def _membership(report):
    return {
        runner: (
            provider.in_window_attempts,
            provider.accepted_attempts,
            provider.unobserved_launch_time_peers,
            provider.status_counts,
            {(k, status): b.attempts for k, buckets in provider.strata.items() for status, b in buckets.items()},
        )
        for runner, provider in report.providers.items()
    }


@pytest.mark.parametrize(
    ("launches", "expected"),
    [
        ([100, 129], {"first-in-group": 1, "later-in-group": 1}),
        ([100, 130], {"first-in-group": 1, "later-in-group": 1}),
        ([100, 131], {"isolated": 2}),
        ([100, 100], {"tied": 2}),
        ([100, 125, 150], {"first-in-group": 1, "later-in-group": 2}),
        ([100, 120, 120], {"first-in-group": 1, "tied": 2}),
        pytest.param([100, 500], {"isolated": 2}, id="long-running-peer"),
        ([30, 969], {"isolated": 2}),
        ([29, 970], {"incomplete-window": 2}),
        ([10, 40], {"incomplete-window": 1, "later-in-group": 1}),
        ([950, 980], {"first-in-group": 1, "later-in-group": 1}),
    ],
)
def test_launch_spacing_clock_counts_each_accepted_attempt_once(launches, expected):
    observations, progress = [], []
    for i, launch in enumerate(launches):
        lane = str(i)
        accepted = launch + (40 if i == 0 else 1)
        observations.append(_obs(lane, accepted, "running", started=accepted))
        progress.append(_progress_record(lane, milestones={"LAUNCH_CALLED": launch, "RUNNER_ACCEPTED": accepted}))

    report = _spacing(observations, progress)
    assert report.spacing_seconds == 30
    provider = report.providers["cursor-cloud"]
    assert provider.accepted_attempts == sum(provider.status_counts.values()) == len(launches)
    assert {k: v for k, v in provider.status_counts.items() if v} == expected
    assert _spacing(observations[::-1] * 2, progress[::-1] * 2) == report


def test_launch_spacing_clock_uses_only_observed_same_provider_launches():
    observations = [
        _obs("before", -5, "running", started=-5, extra={"launch_called_at": T - 10}),
        _obs("early", 12, "running", started=12, extra={"launch_called_at": T + 10, "has_agent_id": True}),
        _obs("slow", 180, "running", started=180, extra={"launch_called_at": T + 100, "agent_id": "private"}),
        _obs("peer", 130, "launching", started=130, kind="base-check", extra={"launch_called_at": T + 130}),
        _obs("other", 140, "running", started=140, runner="claude-cloud",
             extra={"launch_called_at": T + 100, "has_agent_id": True}),
        _obs("local", 140, "running", started=140, runner="local-docker", extra={"has_agent_id": True}),
    ]
    report = _spacing(observations)
    assert set(report.providers) == {"cursor-cloud", "claude-cloud"}
    cursor = report.providers["cursor-cloud"]
    assert cursor.in_window_attempts == 3
    assert cursor.accepted_attempts == 2
    assert cursor.status_counts["later-in-group"] == cursor.status_counts["first-in-group"] == 1
    assert report.providers["claude-cloud"].status_counts["isolated"] == 1
    assert _spacing(observations, seconds=29).providers["cursor-cloud"].status_counts["isolated"] == 1
    assert "private" not in repr(report)


def test_launch_spacing_clock_separates_missing_conflicting_and_censored_times():
    observations = [_obs(lane, 180, "running", started=180) for lane in ("missing", "conflict", "known", "edge")]
    progress = [
        _progress_record("missing", milestones={"RUNNER_ACCEPTED": 180}),
        _progress_record("conflict", milestones={"LAUNCH_CALLED": 50, "RUNNER_ACCEPTED": 180}),
        _progress_record("conflict", milestones={"LAUNCH_CALLED": 51, "RUNNER_ACCEPTED": 180}),
        _progress_record("known", milestones={"LAUNCH_CALLED": 100, "RUNNER_ACCEPTED": 180}),
        _progress_record("edge", milestones={"LAUNCH_CALLED": 170, "RUNNER_ACCEPTED": 180}),
    ]
    provider = _spacing(observations, progress, until=200).providers["cursor-cloud"]
    assert provider.unobserved_launch_time_peers == 2
    assert provider.status_counts == {
        "first-in-group": 0, "later-in-group": 0, "tied": 0, "isolated": 1,
        "missing-launch-time": 2, "incomplete-window": 1, "uncertain-isolation": 0,
    }
    assert _spacing(observations, progress, until=200.5).providers["cursor-cloud"].status_counts["isolated"] == 2


def test_launch_spacing_conflicting_peer_prevents_confirmed_isolation():
    observations = [
        *_launched("known", 100, "reported", end=150),
        _obs("peer", 120, "running", started=120),
    ]
    progress = [
        _progress_record("peer", milestones={"LAUNCH_CALLED": launch, "RUNNER_ACCEPTED": 120})
        for launch in (110, 111)
    ]
    report = _spacing(observations, progress)
    provider = report.providers["cursor-cloud"]
    assert provider.status_counts["isolated"] == 0
    assert provider.accepted_attempts == sum(provider.status_counts.values()) == 2
    assert provider.unobserved_launch_time_peers == 1
    assert provider.status_counts["uncertain-isolation"] == provider.status_counts["missing-launch-time"] == 1
    head = provider.strata["head"]
    assert head["uncertain-isolation"] == _no_timeouts(1, reported=1)
    assert head["missing-launch-time"] == _no_timeouts(1, active=1)
    assert _spacing(observations[::-1] * 2, progress[::-1] * 2) == report


@pytest.mark.parametrize(
    ("known", "candidates", "runner", "expected"),
    [
        ([100], [130, 131], "cursor-cloud", {"uncertain-isolation": 1}),
        ([100], [69, 70], "cursor-cloud", {"uncertain-isolation": 1}),
        ([100], [69, 131], "cursor-cloud", {"isolated": 1}),
        ([50, 100, 150, 200], [45, 151], "cursor-cloud", {"uncertain-isolation": 2, "isolated": 2}),
        ([100], [100, 110], "cursor-cloud", {"uncertain-isolation": 1}),
        ([100], [110, 111], "claude-cloud", {"isolated": 1}),
        ([100, 100], [100, 110], "cursor-cloud", {"tied": 2}),
        ([100, 130], [110, 111], "cursor-cloud", {"first-in-group": 1, "later-in-group": 1}),
    ],
)
def test_launch_spacing_conflicting_unaccepted_peer(known, candidates, runner, expected):
    observations = [_launched(str(i), launch)[0] for i, launch in enumerate(known)]
    observations.extend(
        _obs("peer", 180, "launching", started=180, runner=runner, extra={"launch_called_at": T + launch})
        for launch in candidates
    )
    provider = _spacing(observations).providers["cursor-cloud"]
    assert provider.accepted_attempts == len(known)
    assert {k: v for k, v in provider.status_counts.items() if v} == expected


def test_launch_spacing_conflict_first_seen_after_cutoff():
    observations = [
        *_launched("known", 100),
        _obs("peer", 180, "launching", started=180, extra={"launch_called_at": T + 131}),
        _obs("peer", 201, "launching", started=180, extra={"launch_called_at": T + 110}),
    ]
    before = _spacing(observations, until=200).providers["cursor-cloud"]
    after = _spacing(observations, until=202).providers["cursor-cloud"]
    assert before.status_counts["isolated"] == after.status_counts["uncertain-isolation"] == 1
    assert before.unobserved_launch_time_peers == 0
    assert after.unobserved_launch_time_peers == 1


def test_launch_spacing_clock_short_window_preserves_observed_ties():
    rows = [
        _obs(str(i), 15, "running", started=15, extra={"launch_called_at": T + launch, "has_agent_id": True})
        for i, launch in enumerate([1, 10, 10])
    ]
    counts = _spacing(rows, until=20).providers["cursor-cloud"].status_counts
    assert counts["incomplete-window"] == 1
    assert counts["tied"] == 2
    assert counts["isolated"] == 0


def test_launch_spacing_clock_ignores_outcomes_and_evidence_at_or_after_cutoff():
    observations = [_obs("a", 120, "running", started=120), _obs("b", 125, "launching", started=125)]
    progress = [
        _progress_record("a", milestones={"LAUNCH_CALLED": 100, "RUNNER_ACCEPTED": 120}),
        _progress_record("b", milestones={"LAUNCH_CALLED": 125, "RUNNER_ACCEPTED": 200}),
    ]
    report = _spacing(observations, progress, until=200)
    assert report.providers["cursor-cloud"].accepted_attempts == 1
    assert report.providers["cursor-cloud"].status_counts["first-in-group"] == 1
    progress.extend([
        _progress_record("a", milestones={"LAUNCH_CALLED": 100, "RUNNER_ACCEPTED": 120, "BUNDLE": 190}),
        _progress_record("a", milestones={"LAUNCH_CALLED": 200, "RUNNER_ACCEPTED": 201}),
    ])
    observations.extend([
        _obs("a", 190, "reported", finished=190, started=120),
        _obs("a", 200, "reported", started=120, extra={"launch_called_at": T + 90}),
        _obs("b", 200, "running", started=150, extra={"has_agent_id": True}),
    ])
    after = _spacing(observations, progress, until=200)
    assert _membership(after) == _membership(report)
    assert after.providers["cursor-cloud"].strata["head"]["first-in-group"].outcomes["reported"] == 1


def test_launch_spacing_clock_reads_redacted_timing_from_frozen_db(tmp_path):
    db = tmp_path / "lanes.db"
    _seed_qa_db(db)
    before = db.read_bytes()
    observations = load_observations_from_db(db, repo=REPO, until=UNTIL)
    assert "agent-1" not in repr(observations)
    report = _spacing(observations)
    assert report.providers["cursor-cloud"].status_counts["incomplete-window"] == 1
    assert _membership(_spacing(observations, until=100)) == _membership(report)
    conflicting = _progress_record("db-lane-1", milestones={"LAUNCH_CALLED": 1})
    counts = _spacing(observations, [conflicting]).providers["cursor-cloud"].status_counts
    assert counts["missing-launch-time"] == 1
    assert db.read_bytes() == before


def test_launch_spacing_clock_requires_opt_in_and_positive_finite_seconds():
    assert build_diagnosis([], repo=REPO, since=SINCE, until=UNTIL).launch_spacing is None
    for invalid in (0, -1, True, float("nan"), float("inf")):
        with pytest.raises(eval_lane_health.EvalLaneHealthError, match="spacing"):
            _spacing([], seconds=invalid)


def _launched(lane, launch, state="running", reason=None, *, end=None, slice=None, **kwargs):
    extra = {"launch_called_at": T + launch, "has_agent_id": True}
    start = launch + 1
    slice = launch if slice is None else slice
    if end is None:
        return [_obs(lane, start, state, reason=reason, started=start, slice=slice, extra=extra, **kwargs)]
    return _attempt_obs(lane, start, end, state, reason, slice=slice, extra=extra, **kwargs)


@pytest.mark.parametrize("source", ["--observations", "--db"])
@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("pool_args", [(), ("--pool-breakdown",)])
def test_launch_spacing_cli_refuses_unsupported_kind(tmp_path, source, fmt, pool_args):
    if source == "--db":
        path = tmp_path / "snapshot.db"
        _seed_qa_db(path)
        with sqlite3.connect(path) as conn:
            conn.execute("UPDATE qa_lanes SET kind = ?", (UNSUPPORTED_KIND,))
    else:
        path = tmp_path / "observations.jsonl"
        row = _launched("accepted", 100, kind=UNSUPPORTED_KIND)[0]
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    res = subprocess.run(
        [
            sys.executable, str(SCRIPT), "--project", REPO, "--until", "2026-12-15T00:00:00Z",
            source, str(path), "--format", fmt, "--launch-spacing-seconds", "30", *pool_args,
        ],
        capture_output=True, text=True,
    )
    assert UNSUPPORTED_KIND not in res.stdout + res.stderr
    assert res.returncode == 2
    assert res.stdout == ""
    assert "unsupported lane kind in launch spacing input" in res.stderr


@pytest.mark.parametrize("invalid", [
    *_launched("accepted", 100, kind=UNSUPPORTED_KIND),
    _obs("unaccepted", 100, "launching", kind=UNSUPPORTED_KIND),
    _obs("local", 100, "running", runner="local", kind=UNSUPPORTED_KIND),
    *_launched("earlier-peer", -10, kind=UNSUPPORTED_KIND),
    *(_obs("malformed", 100, "running", kind=kind)
      for kind in (None, "", "HEAD", "head ", "head-first-attempt", [UNSUPPORTED_KIND])),
])
def test_launch_spacing_refuses_unsupported_kind(invalid):
    with pytest.raises(eval_lane_health.EvalLaneHealthError, match="unsupported lane kind") as exc:
        _spacing([*_launched("valid", 10), invalid])
    assert UNSUPPORTED_KIND not in str(exc.value) + repr(exc.value)


def test_launch_spacing_preserves_valid_kinds_duplicates_cutoff_and_default_reports():
    kinds = ("head", "base-check", "regression")
    rows = [_launched(kind, i * 100, kind=kind)[0] for i, kind in enumerate(kinds, 1)]
    report = _pool_report(rows, [], REPO)
    ignored = [
        *_launched("future", 1000, kind=UNSUPPORTED_KIND),
        *_launched("other", 100, kind=UNSUPPORTED_KIND, repo=OTHER_REPO),
        _obs("old", -100, "running", started=-100, kind=UNSUPPORTED_KIND),
    ]
    assert _pool_report(rows + rows + ignored, [], REPO) == report
    spacing = report.launch_spacing.providers["cursor-cloud"]
    assert spacing.in_window_attempts == spacing.accepted_attempts == 3
    for kind in (*kinds, "head-first-attempt"):
        assert spacing.strata[kind]["isolated"].attempts == 1
    pool = report.pool_breakdown.providers["cursor-cloud"]
    for stratum in ("head-first-assignment", "base-check", "regression"):
        assert pool.strata[stratum]["unknown"].accepted.active == 1

    plain = build_diagnosis(rows, repo=REPO, since=SINCE, until=SINCE + timedelta(seconds=1000))
    assert replace(report, launch_spacing=None, pool_breakdown=None) == plain
    assert _spacing(_launched("legacy", 100, kind=UNSUPPORTED_KIND), seconds=None) is None


def _no_timeouts(attempts, **outcomes):
    return SpacingOutcomes(
        attempts=attempts,
        outcomes={o: outcomes.get(o, 0) for o in SPACING_OUTCOMES},
        timeouts={"before-checkpoint": 0, "after-checkpoint": 0, "observer-gap": 0},
        timeout_stages={},
    )


def test_launch_spacing_counts_outcomes_and_timeout_split_by_provider():
    accepted = {"LAUNCH_CALLED": 200, "RUNNER_ACCEPTED": 202}
    observations = [
        *_launched("reported", 100, "reported", end=150),
        *_launched("before", 200, "timed-out", "no-result-in-time", end=250),
        *_launched("after", 300, "timed-out", "handover-timeout", end=350),
        *_launched("blind", 400, "timed-out", "no-result-in-time", end=450),
        *_launched("silent", 500, "timed-out", "no-result-in-time", end=550),
        *_launched("conflict", 600, "timed-out", "no-result-in-time", end=650),
        *_launched("active", 700),
        *_launched("cancelled", 750, "cancelled", end=760),
        *_launched("unknown", 800, "timed-out", "mystery", end=850),
        *_launched("failed", 900, "dropped", end=910),
        *_launched("claude", 100, "timed-out", "no-result-in-time", end=150, runner="claude-cloud"),
        *_launched("claude-ok", 300, "reported", end=350, runner="claude-cloud"),
    ]
    progress = [
        _progress_record("before", milestones=accepted),
        _progress_record("after", milestones={"LAUNCH_CALLED": 300, "RUNNER_ACCEPTED": 302, "CHECKPOINT": 320}),
        _progress_record("blind", milestones={"LAUNCH_CALLED": 400, "RUNNER_ACCEPTED": 402}, observer="unavailable"),
        _progress_record("conflict", milestones={"LAUNCH_CALLED": 600, "RUNNER_ACCEPTED": 602}),
        _progress_record("conflict", milestones={"LAUNCH_CALLED": 600, "RUNNER_ACCEPTED": 602, "CHECKPOINT": 620}),
    ]

    report = _spacing(observations, progress)
    cursor = report.providers["cursor-cloud"]
    assert cursor.accepted_attempts == cursor.status_counts["isolated"] == 10
    assert cursor.strata["head"]["isolated"] == SpacingOutcomes(
        attempts=10,
        outcomes={"reported": 1, "timed-out": 5, "failed": 1, "cancelled": 1, "active": 1, "unknown": 1},
        timeouts={"before-checkpoint": 1, "after-checkpoint": 1, "observer-gap": 3},
        timeout_stages={
            "accepted-without-activity": 1,
            "checkpoint-without-bundle": 1,
            "accepted-observer-unavailable": 1,
            "unobserved": 1,
            "conflicting-progress": 1,
        },
    )
    claude = report.providers["claude-cloud"].strata["head"]["isolated"]
    assert claude.attempts == 2
    assert claude.outcomes["reported"] == claude.outcomes["timed-out"] == 1
    assert claude.timeouts == {"before-checkpoint": 0, "after-checkpoint": 0, "observer-gap": 1}
    for provider in report.providers.values():
        assert provider.strata["head-first-attempt"] == provider.strata["head"]
    assert _spacing(observations[::-1], progress[::-1]) == report


def test_launch_spacing_counts_separate_base_checks_and_first_head_attempts():
    observations = [
        *_launched("old", -100, "timed-out", "no-result-in-time", end=-50, slice=1),
        *_launched("retry", 100, "reported", end=150, slice=1),
        *_launched("first", 200, "timed-out", "no-result-in-time", end=250, slice=2),
        *_launched("second", 300, "reported", end=350, slice=2),
        *_launched("numbered", 400, "reported", end=450, slice=3),
        *_launched("only", 500, "reported", end=550, slice=4),
        *_launched("base", 600, "reported", end=650, slice=2, kind="base-check"),
        *_launched("regression", 700, "cancelled", end=750, slice=2, kind="regression"),
    ]
    progress = [_progress_record("numbered", attempt=2, milestones={"LAUNCH_CALLED": 400, "RUNNER_ACCEPTED": 401})]

    strata = _spacing(observations, progress).providers["cursor-cloud"].strata
    assert list(strata) == ["head", "head-first-attempt", "base-check", "regression"]
    assert strata["head"]["isolated"].attempts == 5
    first = strata["head-first-attempt"]["isolated"]
    assert first.attempts == 2
    assert first.outcomes["timed-out"] == first.outcomes["reported"] == 1
    assert strata["base-check"]["isolated"] == _no_timeouts(1, reported=1)
    assert strata["regression"]["isolated"] == _no_timeouts(1, cancelled=1)


def test_launch_spacing_counts_first_attempts_ignore_post_acceptance_progress():
    observations = [
        *_launched("retry", 100, "timed-out", "no-result-in-time", end=150, slice=1),
        *_launched("mixed", 200, "timed-out", "no-result-in-time", end=250, slice=2),
        *_launched("first", 300, "timed-out", "no-result-in-time", end=350, slice=3),
    ]
    accepted = {"LAUNCH_CALLED": 0, "RUNNER_ACCEPTED": 1}

    def progress(lane, launch, attempts):
        milestones = {k: launch + v for k, v in accepted.items()}
        return [
            _progress_record(lane, attempt=attempts[0], milestones=milestones),
            _progress_record(lane, attempt=attempts[1], milestones={**milestones, "CHECKPOINT": launch + 2}),
        ]

    records = [*progress("retry", 100, (2, 2)), *progress("mixed", 200, (1, 2)), *progress("first", 300, (1, 1))]
    strata = _spacing(observations, records).providers["cursor-cloud"].strata
    assert strata["head"]["isolated"].attempts == 3
    assert strata["head-first-attempt"]["isolated"].attempts == 1


def _first_attempt_count(provider):
    return sum(cell.attempts for cell in provider.strata["head-first-attempt"].values())


def _without_first_attempts(report):
    payload = report_to_dict(report)
    for provider in payload["launch_spacing"]["providers"].values():
        provider["strata"].pop("head-first-attempt")
    return payload


@pytest.mark.parametrize("runner", ["cursor-cloud", "claude-cloud"])
def test_launch_spacing_first_attempts_exclude_a_stored_retry_without_progress(tmp_path, runner):
    reports = {}
    for stored in (1, 2):
        db = tmp_path / f"attempt-{stored}.db"
        _seed_qa_db(db)
        conn = sqlite3.connect(db)
        conn.execute("UPDATE qa_lanes SET attempt = ?, runner = ?", (stored, runner))
        conn.commit()
        conn.close()
        before = db.read_bytes()
        reports[stored] = build_diagnosis(
            load_observations_from_db(db, repo=REPO, until=UNTIL), repo=REPO, since=SINCE,
            until=SINCE + timedelta(seconds=1000), launch_spacing_seconds=30,
        )
        assert db.read_bytes() == before

    providers = {stored: report.launch_spacing.providers[runner] for stored, report in reports.items()}
    assert [provider.accepted_attempts for provider in providers.values()] == [1, 1]
    assert [_first_attempt_count(provider) for provider in providers.values()] == [1, 0]
    assert providers[2].strata["head"]["incomplete-window"] == _no_timeouts(1, reported=1)
    assert _without_first_attempts(reports[1]) == _without_first_attempts(reports[2])


def test_launch_spacing_first_attempts_exclude_known_retries_whatever_the_progress(tmp_path):
    accepted = {"LAUNCH_CALLED": 0, "RUNNER_ACCEPTED": 1}

    def retry(lane, launch, attempt, **kwargs):
        return [{**row, "attempt": attempt} for row in _launched(lane, launch, "reported", end=launch + 50, **kwargs)]

    observations = [
        *retry("bare", 100, 2, slice=1),
        *retry("claimed-first", 200, 2, slice=2),
        *retry("original", 300, 1, slice=3),
        *retry("rerun", 400, 2, slice=3),
        *retry("claude-rerun", 300, 2, slice=3, runner="claude-cloud"),
        *retry("base-rerun", 500, 2, slice=3, kind="base-check"),
        *retry("stored-first", 600, 1, slice=4),
    ]
    progress = [
        _progress_record("claimed-first", milestones={k: 200 + v for k, v in accepted.items()}),
        _progress_record("stored-first", attempt=2, milestones={k: 600 + v for k, v in accepted.items()}),
    ]

    report = _spacing(observations, progress)
    cursor, claude = report.providers["cursor-cloud"], report.providers["claude-cloud"]
    assert cursor.strata["head"]["isolated"].attempts == 5
    assert _first_attempt_count(cursor) == 1
    assert cursor.strata["base-check"]["isolated"] == _no_timeouts(1, reported=1)
    assert claude.strata["head"]["isolated"].attempts == 1
    assert _first_attempt_count(claude) == 0
    assert _spacing(observations[::-1], progress[::-1]) == report

    legacy = tmp_path / "legacy.db"
    _seed_qa_db(legacy)
    conn = sqlite3.connect(legacy)
    conn.execute("ALTER TABLE qa_lanes DROP COLUMN attempt")
    conn.execute("UPDATE qa_runs SET ticket_id = '987654', head = ?", ("feedface" * 5,))
    conn.commit()
    conn.close()
    before = legacy.read_bytes()
    legacy_report = build_diagnosis(
        load_observations_from_db(legacy, repo=REPO, until=UNTIL), repo=REPO, since=SINCE,
        until=SINCE + timedelta(seconds=1000), launch_spacing_seconds=30,
    )
    assert legacy.read_bytes() == before
    assert _first_attempt_count(legacy_report.launch_spacing.providers["cursor-cloud"]) == 1
    rendered = render_text(legacy_report) + json.dumps(report_to_dict(legacy_report))
    for private in ("db-lane-1", "run-1", "job-1", "agent-1", "987654", "feedface"):
        assert private not in rendered


def test_db_loader_requires_the_lane_schema_only_when_asked(tmp_path):
    missing = {}
    for name, script in [
        ("zero-byte", None),
        ("unrelated", "CREATE TABLE notes (body TEXT);"),
        ("runs-only", "CREATE TABLE qa_runs (run_id TEXT, repo TEXT, ticket_id TEXT, head TEXT);"),
    ]:
        db = tmp_path / f"{name}.db"
        if script is None:
            db.write_bytes(b"")
        else:
            conn = sqlite3.connect(db)
            conn.executescript(script)
            conn.close()
        missing[name] = (db, db.read_bytes())
    empty = tmp_path / "empty.db"
    _seed_qa_db(empty)
    conn = sqlite3.connect(empty)
    conn.executescript("DELETE FROM qa_lanes; DELETE FROM qa_runs;")
    conn.close()
    legacy = tmp_path / "legacy.db"
    _seed_qa_db(legacy)
    conn = sqlite3.connect(legacy)
    conn.execute("ALTER TABLE qa_lanes DROP COLUMN attempt")
    conn.commit()
    conn.close()
    kept = {path: path.read_bytes() for path in (empty, legacy)}

    for db, _ in missing.values():
        assert load_observations_from_db(db, repo=REPO, until=UNTIL) == []
        with pytest.raises(sqlite3.Error):
            load_observations_from_db(db, repo=REPO, until=UNTIL, require_schema=True)
    assert load_observations_from_db(empty, repo=REPO, until=UNTIL, require_schema=True) == []
    assert [row["lane_id"] for row in load_observations_from_db(legacy, repo=REPO, until=UNTIL, require_schema=True)] == [
        "db-lane-1",
    ]
    assert all(db.read_bytes() == raw for db, raw in missing.values())
    assert all(path.read_bytes() == raw for path, raw in kept.items())


@pytest.mark.parametrize("runner", ["cursor-cloud", "claude-cloud"])
def test_launch_spacing_first_attempts_skip_a_lane_whose_earliest_attempt_is_a_stored_retry(tmp_path, runner):
    db = tmp_path / "rerun.db"
    _seed_qa_db(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE qa_lanes SET attempt = 2, runner = ?, state = 'timed-out', reason = 'no-result-in-time',"
        " result = NULL, started_at = ?, finished_at = ?, launch_called_at = ?",
        (runner, T + 101.0, T + 150.0, T + 100.0),
    )
    conn.execute("UPDATE qa_runs SET runner = ?", (runner,))
    conn.execute("INSERT INTO qa_runs SELECT 'run-2', repo, ticket_id, head, runner, state, ? FROM qa_runs", (T + 200.0,))
    conn.execute(
        "INSERT INTO qa_lanes SELECT 'db-lane-2', 'run-2', job_id, slice, kind, lane_no, scenarios, commit_sha,"
        " base_commit, runner, agent_id, agent_url, 'reported', 1, NULL, 'PASS', ?, ?, ?, activity_polls"
        " FROM qa_lanes",
        (T + 201.0, T + 250.0, T + 200.0),
    )
    conn.commit()
    conn.close()
    before = db.read_bytes()
    observations = load_observations_from_db(db, repo=REPO, until=UNTIL)
    accepted = {"LAUNCH_CALLED": 100, "RUNNER_ACCEPTED": 101}
    progress = [_progress_record("db-lane-1", runner=runner, attempt=2, milestones=accepted)]

    for order in (1, -1):
        report = build_diagnosis(
            observations[::order], progress, repo=REPO, since=SINCE,
            until=SINCE + timedelta(seconds=1000), launch_spacing_seconds=15,
        )
        provider = report.launch_spacing.providers[runner]
        assert report.runners[runner].lanes == 1
        assert report.runners[runner].retries == 1
        assert sum(cell.attempts for cell in provider.strata["head"].values()) == 2
        assert _first_attempt_count(provider) == 0
    assert db.read_bytes() == before


def test_launch_spacing_counts_membership_ignores_outcomes():
    launches = [100, 110, 120, 300, 300, 500, 990]
    endings = [
        ("running", None, None),
        ("reported", None, 60),
        ("cancelled", None, 60),
        ("timed-out", "no-result-in-time", 60),
        ("timed-out", "handover-timeout", 60),
        ("dropped", None, 5),
    ]

    def run(seed):
        rng = random.Random(seed)
        observations, progress = [], []
        for i, launch in enumerate(launches):
            state, reason, after = rng.choice(endings)
            end = None if after is None else min(launch + after, 999)
            observations += _launched(str(i), launch, state, reason, end=end, slice=i % 3)
            milestones = {"LAUNCH_CALLED": launch, "RUNNER_ACCEPTED": launch + 1}
            if rng.random() < 0.5:
                milestones["CHECKPOINT"] = launch + 2
            progress.append(_progress_record(str(i), milestones=milestones))
        report = _spacing(observations, progress)
        provider = report.providers["cursor-cloud"]
        for buckets in provider.strata.values():
            for bucket in buckets.values():
                assert sum(bucket.outcomes.values()) == bucket.attempts
                assert sum(bucket.timeouts.values()) == bucket.outcomes["timed-out"]
                assert sum(bucket.timeout_stages.values()) == bucket.outcomes["timed-out"]
        return provider.status_counts, _membership(report)["cursor-cloud"][4], provider

    baseline = run(0)
    assert baseline[0] == {
        "first-in-group": 1, "later-in-group": 2, "tied": 2, "isolated": 1,
        "missing-launch-time": 0, "incomplete-window": 1, "uncertain-isolation": 0,
    }
    assert baseline[1][("head-first-attempt", "first-in-group")] == 1
    assert baseline[1][("head-first-attempt", "later-in-group")] == 2
    assert baseline[1][("head-first-attempt", "tied")] == 0
    assert baseline[1][("head", "tied")] == 2
    variants = [run(seed) for seed in range(1, 20)]
    assert all(variant[:2] == baseline[:2] for variant in variants)
    assert len({repr(variant[2]) for variant in variants}) > 1


def _stall_then_success(first, second):
    observations = [
        *_launched("first", 100, *first, end=160),
        *_launched("second", 120, *second, end=170),
        *_launched("long", 400, "reported", end=900),
        *_launched("overlapped", 700, "reported", end=750),
    ]
    progress = [
        _progress_record(lane, milestones={"LAUNCH_CALLED": launch, "RUNNER_ACCEPTED": launch + 1})
        for lane, launch in (("first", 100), ("second", 120), ("long", 400), ("overlapped", 700))
    ]
    return observations, progress


def _spacing_payload(observations, progress):
    report = build_diagnosis(
        observations, progress, repo=REPO, since=SINCE, until=SINCE + timedelta(seconds=1000),
        launch_spacing_seconds=30,
    )
    return report_to_dict(report)["launch_spacing"]


def test_launch_spacing_replay_first_stall_second_success_and_unrelated_long_pair():
    stall, success = ("timed-out", "no-result-in-time"), ("reported", None)
    observations, progress = _stall_then_success(stall, success)
    report = _spacing(observations, progress)
    head = report.providers["cursor-cloud"].strata["head"]
    assert head["first-in-group"] == SpacingOutcomes(
        attempts=1,
        outcomes={**_no_timeouts(0).outcomes, "timed-out": 1},
        timeouts={"before-checkpoint": 1, "after-checkpoint": 0, "observer-gap": 0},
        timeout_stages={"accepted-without-activity": 1},
    )
    assert head["later-in-group"] == _no_timeouts(1, reported=1)
    assert head["isolated"] == _no_timeouts(2, reported=2)

    expected = _spacing_payload(observations, progress)
    assert expected["providers"]["cursor-cloud"]["strata"]["head"]["isolated"]["attempts"] == 2
    shuffled_obs, shuffled_progress = observations * 2, progress * 2
    random.Random(11).shuffle(shuffled_obs)
    random.Random(11).shuffle(shuffled_progress)
    for rows, records in ((observations[::-1], progress[::-1]), (shuffled_obs, shuffled_progress)):
        assert [_spacing_payload(rows, records) for _ in range(2)] == [expected, expected]

    swapped = _spacing(*_stall_then_success(success, stall))
    assert _membership(swapped) == _membership(report)
    swapped_head = swapped.providers["cursor-cloud"].strata["head"]
    assert swapped_head["first-in-group"] == _no_timeouts(1, reported=1)
    assert swapped_head["later-in-group"].outcomes["timed-out"] == 1


def test_launch_spacing_conflict_reports_agree_and_are_opt_in():
    observations = [*_launched("known", 100), *_launched("peer", 111)]
    progress = [_progress_record("peer", milestones={"LAUNCH_CALLED": 110})]
    plain = build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL)
    spaced = build_diagnosis(
        observations, progress, repo=REPO, since=SINCE, until=UNTIL, launch_spacing_seconds=30,
    )
    text = render_text(spaced)
    assert "Launch spacing" not in render_text(plain)
    assert text.startswith(render_text(plain))
    assert "cursor-cloud: 2 in window, 2 accepted, 1 without a unique launch time" in text
    assert "status: missing-launch-time=1, uncertain-isolation=1" in text
    assert "head/uncertain-isolation 1: active=1" in text
    payload = report_to_dict(spaced)
    provider = payload.pop("launch_spacing")["providers"]["cursor-cloud"]
    assert payload == report_to_dict(plain)
    assert provider["in_window_attempts"] == provider["accepted_attempts"] == 2
    assert sum(provider["status_counts"].values()) == 2
    assert provider["unobserved_launch_time_peers"] == provider["status_counts"]["missing-launch-time"] == 1
    assert provider["status_counts"]["uncertain-isolation"] == 1
    assert provider["strata"]["head"]["uncertain-isolation"]["outcomes"]["active"] == 1


def test_launch_spacing_cli_is_opt_in_offline_deterministic_and_redacted(tmp_path: Path):
    secret_pr, secret_head = 987654, "feedface" * 5
    observations, progress = _stall_then_success(("timed-out", "no-result-in-time"), ("dropped", "secret-reason-text"))
    for row in observations:
        row.update(lane_id=f"lane-secret-{row['lane_id']}", pr=secret_pr, head=secret_head, agent_id="agent-secret")
        row.pop("has_agent_id")
    for record in progress:
        record["lane_id"] = f"lane-secret-{record['lane_id']}"
    obs_file = tmp_path / "observations.jsonl"
    progress_file = tmp_path / "progress.jsonl"
    db_file = tmp_path / "snapshot.db"
    obs_file.write_text("\n".join(json.dumps(r) for r in observations) + "\n", encoding="utf-8")
    progress_file.write_text("\n".join(json.dumps(r) for r in progress) + "\n", encoding="utf-8")
    _seed_qa_db(db_file)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    window = [sys.executable, str(SCRIPT), "--project", REPO, "--until", "2026-12-15T00:00:00Z"]
    base = [*window, "--since", "2026-12-14T00:00:00Z", "--observations", str(obs_file), "--progress", str(progress_file)]
    paths = [tmp_path, *tmp_path.iterdir()]
    for p in reversed(paths):
        os.chmod(p, 0o555 if p.is_dir() else 0o444)
    try:
        def run(*args: str) -> str:
            res = subprocess.run(list(args), capture_output=True, text=True, check=False)
            assert res.returncode == 0, res.stderr
            return res.stdout

        plain_text, plain_json = run(*base), run(*base, "--format", "json")
        spaced = [run(*base, "--launch-spacing-seconds", "30") for _ in range(2)]
        spaced_json = [run(*base, "--launch-spacing-seconds", "30", "--format", "json") for _ in range(2)]
        db_json = run(*window, "--db", str(db_file), "--launch-spacing-seconds", "30", "--format", "json")
        pooled_db = run(*window, "--db", str(db_file), "--launch-spacing-seconds", "30", "--pool-breakdown")
        rejected = [
            subprocess.run([*base, "--launch-spacing-seconds", bad], capture_output=True, text=True, check=False)
            for bad in ("0", "-5", "nan", "inf")
        ]
    finally:
        for p in paths:
            os.chmod(p, 0o755 if p.is_dir() else 0o644)

    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert "Launch spacing" not in plain_text
    assert "launch_spacing" not in json.loads(plain_json)

    assert spaced[0] == spaced[1]
    assert spaced_json[0] == spaced_json[1]
    assert spaced[0].startswith(plain_text.rstrip("\n"))
    section = spaced[0][len(plain_text.rstrip("\n")):]
    assert "Launch spacing (opt-in): launches within 30s, window [2026-12-14T00:00:00Z, 2026-12-15T00:00:00Z)" in section
    assert "  cursor-cloud: 4 in window, 4 accepted, 0 without a unique launch time" in section
    assert "    head/first-in-group 1: timed-out=1 | timeouts: before-checkpoint=1" in section
    assert "    head/later-in-group 1: failed=1" in section
    assert "    head/isolated 2: reported=2" in section
    for secret in ("lane-secret", "agent-secret", str(secret_pr), secret_head, "secret-reason-text", "agent-1"):
        assert secret not in spaced[0] + spaced_json[0] + db_json + pooled_db

    payload = json.loads(spaced_json[0])
    assert {k: v for k, v in payload.items() if k != "launch_spacing"} == json.loads(plain_json)
    spacing = payload["launch_spacing"]
    assert spacing == _spacing_payload(observations, progress) | {
        "since": "2026-12-14T00:00:00Z", "until": "2026-12-15T00:00:00Z",
    }
    cursor = spacing["providers"]["cursor-cloud"]
    assert set(cursor) == {
        "in_window_attempts", "accepted_attempts", "unobserved_launch_time_peers", "status_counts", "strata",
    }
    assert cursor["strata"]["head"]["later-in-group"]["outcomes"]["failed"] == 1
    assert json.loads(db_json)["launch_spacing"]["providers"]["cursor-cloud"]["status_counts"]["isolated"] == 1

    for res in rejected:
        assert res.returncode == 2
        assert "--launch-spacing-seconds" in res.stderr


OTHER_REPO = "acme/other"


def _nine_launches():
    claude = {"runner": "claude-cloud"}
    accepted = {"LAUNCH_CALLED": 0, "RUNNER_ACCEPTED": 2}
    refused = {"launch_called_at": T + 400, "has_agent_id": False}
    app = [
        *_launched("a-reported", 100, "reported", end=150, slice=1, **claude),
        *_launched("a-timeout", 200, "timed-out", "no-result-in-time", end=250, slice=2, **claude),
        *[{**row, "attempt": 2} for row in _launched("a-recovery", 300, "reported", end=350, slice=2, **claude)],
        _obs("a-refused", 401, "launching", started=401, slice=4, extra=refused, **claude),
        _obs("a-refused", 405, "gap", reason="launch-failed: refused", started=401, finished=405, slice=4,
             extra=refused, **claude),
        *_launched("a-superseded", 500, "cancelled", end=510, slice=5, **claude),
    ]
    other = [
        *_launched("b-reported", 100, "reported", end=150, slice=1, repo=OTHER_REPO, **claude),
        *_launched("b-timeout", 200, "timed-out", "handover-timeout", end=250, slice=2, repo=OTHER_REPO, **claude),
        *_launched("b-base", 300, "reported", end=350, slice=2, kind="base-check", repo=OTHER_REPO, **claude),
        *_launched("b-active", 100, slice=4, repo=OTHER_REPO, **claude),
    ]
    progress = [
        _progress_record("a-timeout", milestones={k: 200 + v for k, v in accepted.items()}, **claude),
        _progress_record(
            "b-timeout", milestones={"LAUNCH_CALLED": 200, "RUNNER_ACCEPTED": 202, "CHECKPOINT": 220},
            observer="unavailable", **claude,
        ),
    ]
    return app + other, progress


def _pool_report(observations, progress, repo):
    return build_diagnosis(
        observations, progress, repo=repo, since=SINCE, until=SINCE + timedelta(seconds=1000),
        launch_spacing_seconds=30, pool_breakdown=True,
    )


def _member_replay():
    observations, progress = _nine_launches()
    observations.extend(_launched("a-cursor", 100, "reported", end=150))
    for row in observations:
        row["head"] = "feedface" * 5
    claude = {"runner": "claude-cloud"}
    progress.extend([
        _progress_record("a-reported", milestones={"RUNNER_ACCEPTED": 102}, **claude),
        _progress_record("a-recovery", milestones={"RUNNER_ACCEPTED": 302}, attempt=2, **claude),
        _progress_record("a-cursor", milestones={"RUNNER_ACCEPTED": 102}),
        _progress_record("b-reported", milestones={"RUNNER_ACCEPTED": 102}, **claude),
        _progress_record("b-base", milestones={"RUNNER_ACCEPTED": 302}, **claude),
    ])
    labels = {
        "a-reported": "b012345678.1111111111", "a-recovery": "b012345678.1111111111",
        "a-timeout": "b012345678.2222222222", "a-cursor": "0000000000.3333333333",
        "b-reported": "a012345678.2222222222", "b-base": "c012345678.2222222222",
        "b-timeout": "0000000000.4444444444",
    }
    for record in progress:
        record.update(activity_observable=True, pool_member=labels[record["lane_id"]])
    return observations, progress


def _summed(tables, field):
    keys = ("settled", "reported", "timed_out", "failed", "cancelled", "active", "unknown")
    return {k: sum(getattr(getattr(t, field), k) for t in tables) for k in keys}


def _assert_pool_totals(provider, spacing):
    tables = [table for buckets in provider.strata.values() for table in buckets.values()]
    assert {t.provider_confirmed_start for t in [provider.totals, *tables]} == {"unknown"}
    for field, count in (("launches", spacing.in_window_attempts), ("accepted", spacing.accepted_attempts)):
        total = getattr(provider.totals, field)
        assert total.settled + total.cancelled + total.active + total.unknown == count
        assert _summed(tables, field) == _summed([provider.totals], field)
        for split, expected in total.timeouts.items():
            assert sum(getattr(t, field).timeouts[split] for t in tables) == expected
    cells = [cell for kind in ("head", "base-check") for cell in spacing.strata[kind].values()]
    accepted = provider.totals.accepted
    for outcome in SPACING_OUTCOMES:
        assert sum(c.outcomes[outcome] for c in cells) == getattr(accepted, outcome.replace("-", "_"))
    for split, count in accepted.timeouts.items():
        assert sum(c.timeouts[split] for c in cells) == count


def test_pool_breakdown_reconciles_launches_and_acceptances_across_projects():
    observations, progress = _nine_launches()
    reports = {repo: _pool_report(observations, progress, repo) for repo in (REPO, OTHER_REPO)}
    providers = {repo: r.pool_breakdown.providers["claude-cloud"] for repo, r in reports.items()}
    totals = [p.totals for p in providers.values()]

    assert _summed(totals, "launches") == {
        "settled": 7, "reported": 4, "timed_out": 2, "failed": 1, "cancelled": 1, "active": 1, "unknown": 0,
    }
    assert _summed(totals, "accepted") == {
        "settled": 6, "reported": 4, "timed_out": 2, "failed": 0, "cancelled": 1, "active": 1, "unknown": 0,
    }
    app, other = providers[REPO].totals, providers[OTHER_REPO].totals
    assert (app.launches.reported, app.launches.settled, app.launches.rate) == (2, 4, 0.5)
    assert (app.accepted.reported, app.accepted.settled) == (2, 3)
    assert app.launches.timeouts == {"before-checkpoint": 1, "after-checkpoint": 0, "observer-gap": 0}
    assert other.launches.timeouts == {"before-checkpoint": 0, "after-checkpoint": 1, "observer-gap": 0}
    assert (other.launches.reported, other.launches.settled, other.launches.active) == (2, 3, 1)

    for repo, report in reports.items():
        provider = providers[repo]
        _assert_pool_totals(provider, report.launch_spacing.providers["claude-cloud"])
        assert all(set(buckets) == {"unknown"} for buckets in provider.strata.values())

    strata = providers[REPO].strata
    assert list(strata)[:4] == ["head-first-assignment", "head-environment-retry", "head-retry-unknown", "base-check"]
    first = strata["head-first-assignment"]["unknown"].launches
    assert (first.reported, first.settled, first.timed_out, first.failed, first.cancelled) == (1, 3, 1, 1, 1)
    retry = strata["head-environment-retry"]["unknown"]
    assert (retry.launches.reported, retry.launches.settled, retry.accepted.rate) == (1, 1, 1.0)
    for empty in ("head-retry-unknown", "base-check"):
        assert strata[empty]["unknown"].launches.settled == 0
        assert strata[empty]["unknown"].launches.rate is None
        assert strata[empty]["unknown"].accepted.rate is None
    base = providers[OTHER_REPO].strata["base-check"]["unknown"].launches
    assert (base.reported, base.settled) == (1, 1)

    text = render_text(reports[REPO])
    assert "Pool breakdown (opt-in)" in text
    assert "  claude-cloud total: provider-confirmed starts unknown" in text
    assert (
        "    launches 2/4 settled reported (50.0%); timed-out 1 (before-checkpoint=1), failed 1; "
        "cancelled 1, active 0, unknown 0"
    ) in text
    assert "    head-retry-unknown/unknown launches 0/0 settled reported (n/a)" in text
    payload = report_to_dict(reports[REPO])["pool_breakdown"]
    retry_unknown = payload["providers"]["claude-cloud"]["strata"]["head-retry-unknown"]["unknown"]
    assert retry_unknown["launches"]["rate"] is None
    assert retry_unknown["provider_confirmed_start"] == "unknown"
    assert OTHER_REPO not in text + json.dumps(payload)

    shuffled = observations[::-1], progress[::-1]
    assert _pool_report(*shuffled, REPO).pool_breakdown == reports[REPO].pool_breakdown


def test_pool_breakdown_puts_an_unnumbered_later_attempt_in_retry_unknown():
    observations = [
        *_launched("first", 100, "timed-out", "no-result-in-time", end=150, slice=1, runner="claude-cloud"),
        *_launched("later", 200, "reported", end=250, slice=1, runner="claude-cloud"),
    ]
    strata = _pool_report(observations, (), REPO).pool_breakdown.providers["claude-cloud"].strata
    assert strata["head-first-assignment"]["unknown"].launches.timed_out == 1
    assert strata["head-retry-unknown"]["unknown"].launches.reported == 1
    assert strata["head-environment-retry"]["unknown"].launches.rate is None


def test_pool_breakdown_second_project_cannot_change_or_reveal_the_first():
    observations, progress = _member_replay()
    app = [row for row in observations if row["repo"] == REPO]
    alone = _pool_report(app, [p for p in progress if p["lane_id"].startswith("a-")], REPO)
    report = _pool_report(observations, iter(progress), REPO)
    assert report_to_dict(report) == report_to_dict(alone)
    assert render_text(report) == render_text(alone)
    providers = report.pool_breakdown.providers
    strata = providers["claude-cloud"].strata
    first = strata["head-first-assignment"]
    assert first["pool-1/member-1"].accepted.reported == 1
    assert first["pool-1/member-2"].accepted.timeouts["before-checkpoint"] == 1
    assert first["unknown"].launches.failed == 1
    assert first["unknown"].accepted.failed == 0
    assert strata["head-environment-retry"]["pool-1/member-1"].accepted.reported == 1
    assert providers["cursor-cloud"].strata["head-first-assignment"]["unknown"].accepted.reported == 1
    output = render_text(report) + json.dumps(report_to_dict(report))
    assert "head-first-assignment/pool-1/member-2 accepted" in output
    private_values = {OTHER_REPO, app[0]["head"], "run-1", "pool-2", "launch-failed", "winner", "ranking"}
    private_values.update(row["lane_id"] for row in observations)
    private_values.update(part for p in progress for part in p["pool_member"].split("."))
    for private in private_values:
        assert private not in output
    assert "refused" not in render_text(report) + json.dumps(report_to_dict(report)["pool_breakdown"])


def test_pool_breakdown_replay_groups_reconcile_with_ungrouped_spacing():
    observations, progress = _member_replay()
    for repo in (REPO, OTHER_REPO):
        report = _pool_report(observations, progress, repo)
        reverse = _pool_report(observations[::-1], progress[::-1], repo)
        assert report_to_dict(report) == report_to_dict(reverse)
        assert render_text(report) == render_text(reverse)
        spacing = report.launch_spacing.providers
        assert report.pool_breakdown.providers.keys() == spacing.keys()
        for runner, provider in report.pool_breakdown.providers.items():
            _assert_pool_totals(provider, spacing[runner])
        claude = spacing["claude-cloud"]
        if repo == REPO:
            assert claude.strata["head"]["isolated"].timeouts["before-checkpoint"] == 1
        else:
            assert claude.status_counts["tied"] == 2
            strata = report.pool_breakdown.providers["claude-cloud"].strata
            first = strata["head-first-assignment"]
            assert first["pool-1/member-1"].accepted.reported == 1
            assert first["unknown"].accepted.timeouts["after-checkpoint"] == 1
            assert strata["base-check"]["pool-2/member-1"].accepted.reported == 1


def test_pool_breakdown_requires_agreed_linkage_without_changing_timeout_evidence():
    observations, progress = _member_replay()
    timeout = next(p for p in progress if p["lane_id"] == "a-timeout")
    typed = LaneProgress(
        Attempt("a-timeout", "run-1", 1, "claude-cloud"), Milestone.RUNNER_ACCEPTED,
        {Milestone.LAUNCH_CALLED: T + 200, Milestone.RUNNER_ACCEPTED: T + 202}, pool_member=timeout["pool_member"],
    )

    def first(records):
        report = _pool_report(observations, records, REPO)
        return report.pool_breakdown.providers["claude-cloud"].strata["head-first-assignment"]

    assert first([typed, timeout])["pool-1/member-1"].accepted.timed_out == 1
    invalid = dict(timeout, pool_member="private-value")
    assert first([invalid])["unknown"].accepted.timed_out == 1
    for variant in (replace(typed, pool_member=None), invalid, dict(timeout, pool_member="b012345678.1111111111")):
        for records in ([typed, variant], [variant, typed]):
            assert first(records)["unknown"].accepted.timeouts["before-checkpoint"] == 1
    future = replace(typed, observed={Milestone.RUNNER_ACCEPTED: T + 1000})
    assert first([future])["unknown"].accepted.timed_out == 1
    assert first([typed, dict(timeout, run_id="another-run")])["unknown"].accepted.timed_out == 1
    for row in observations:
        if row["lane_id"] == "a-timeout":
            row["run_id"] = "another-run"
    assert first([typed])["unknown"].accepted.timed_out == 1


def test_pool_breakdown_is_opt_in_and_needs_launch_spacing(tmp_path: Path):
    observations, progress = _member_replay()
    assert build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL).pool_breakdown is None
    with pytest.raises(eval_lane_health.EvalLaneHealthError, match="launch spacing"):
        build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL, pool_breakdown=True)

    obs_file, progress_file = tmp_path / "observations.jsonl", tmp_path / "progress.jsonl"
    obs_file.write_text("\n".join(json.dumps(r) for r in observations) + "\n", encoding="utf-8")
    progress_file.write_text("\n".join(json.dumps(r) for r in progress) + "\n", encoding="utf-8")
    base = [
        sys.executable, str(SCRIPT), "--project", REPO, "--since", "2026-12-14T00:00:00Z",
        "--until", "2026-12-15T00:00:00Z", "--observations", str(obs_file), "--progress", str(progress_file),
    ]

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([*base, *args], capture_output=True, text=True, check=False)

    spaced = run("--launch-spacing-seconds", "30", "--format", "json")
    pooled = run("--launch-spacing-seconds", "30", "--pool-breakdown", "--format", "json")
    pooled_text = run("--launch-spacing-seconds", "30", "--pool-breakdown")
    rejected = run("--pool-breakdown")
    assert spaced.returncode == pooled.returncode == pooled_text.returncode == 0
    assert "pool_breakdown" not in json.loads(spaced.stdout)
    payload = json.loads(pooled.stdout)
    assert {k: v for k, v in payload.items() if k != "pool_breakdown"} == json.loads(spaced.stdout)
    claude = payload["pool_breakdown"]["providers"]["claude-cloud"]
    assert claude["totals"]["accepted"]["settled"] == 3
    assert "pool-1/member-2" in claude["strata"]["head-first-assignment"]
    assert "Pool breakdown (opt-in)" in pooled_text.stdout
    assert "pool-1/member-2" in pooled_text.stdout
    assert rejected.returncode == 2
    assert "--pool-breakdown requires --launch-spacing-seconds" in rejected.stderr

    def default_outputs():
        return [
            subprocess.check_output([*base, *args, "--format", fmt])
            for args in ((), ("--launch-spacing-seconds", "30"))
            for fmt in ("text", "json")
        ]

    defaults = default_outputs()
    for record in progress:
        del record["pool_member"]
    progress_file.write_text(json.dumps(progress), encoding="utf-8")
    assert default_outputs() == defaults


def _diagnose_silent_lab(
    lab,
    *,
    until_epoch: float | None = None,
    slow_warning_seconds: float | None = None,
    launch_spacing_seconds: float | None = None,
    strip_stop: bool = False,
):
    db_path = lab.run.queue.path
    before = db_path.read_bytes()
    [(started,)] = lab.run.rows("SELECT MIN(started_at) FROM qa_lanes")
    since = datetime.fromtimestamp(started - 3600, timezone.utc)
    end_epoch = max(lab.run.now[0], started) + 10.0 if until_epoch is None else until_epoch
    until = datetime.fromtimestamp(end_epoch, timezone.utc)
    lanes = lab.run.rows(
        "SELECT lane_id, kind, slice, commit_sha, runner, launch_called_at, started_at, finished_at, "
        "state, reason, activity_polls, agent_id FROM qa_lanes"
    )
    observations = [
        {
            "lane_id": lane_id,
            "repo": LAB_REPO,
            "pr": 1,
            "kind": kind,
            "slice": lane_slice,
            "head": head,
            "runner": runner,
            "launch_called_at": launch_called_at,
            "has_agent_id": bool(agent_id),
            "started_at": started_at,
            "finished_at": finished_at,
            "at": finished_at if finished_at is not None else max(started_at, end_epoch - 1e-6),
            "state": state,
            "reason": reason,
            "activity_polls": polls,
        }
        for lane_id, kind, lane_slice, head, runner, launch_called_at, started_at, finished_at, state, reason, polls, agent_id in lanes
    ]
    progress = load_progress(db_path.parent / "qa-progress")
    if strip_stop:
        progress = [{k: v for k, v in rec.items() if k not in STOP_KEYS} for rec in progress]
    report = build_diagnosis(
        observations,
        progress,
        repo=LAB_REPO,
        since=since,
        until=until,
        slow_warning_seconds=slow_warning_seconds,
        launch_spacing_seconds=launch_spacing_seconds,
    )
    assert db_path.read_bytes() == before
    return report


@pytest.mark.parametrize("reply_class", ["acknowledged", "already-ended", "missing-session"])
def test_stop_survival_replay_continuous_and_reconstructed(tmp_path: Path, reply_class: str) -> None:
    lab, adapter = _silent_claude_cli_lab(tmp_path / "continuous", adapter_clock=[9000.0])
    lab.tick()
    [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")
    adapter.set_stop_reply(agent_id, reply_class)

    lab.run.now[0] += 300
    stop_tick = float(lab.run.now[0])
    lab.tick()
    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")

    report = _diagnose_silent_lab(lab)
    claude = report.runners["claude-cloud"]
    expected_counts = {cls: (1 if cls == reply_class else 0) for cls in STOP_REPLY_CLASSES}
    expected_iso = _iso_utc_epoch(stop_tick)
    assert claude.stop_reply_counts == expected_counts
    assert len(claude.attempt_stop_replies) == 1
    row = claude.attempt_stop_replies[0]
    assert row == AttemptStopReply(
        attempt=1,
        outcome="no-result",
        stage=row.stage,
        reply_class=reply_class,
        observed_at=expected_iso,
    )

    text = render_text(report)
    assert f"    stop replies: {reply_class}=1/1" in text
    assert (
        f"    stop reply: attempt=1 class={reply_class} observed_at={expected_iso} "
        f"stage={row.stage} outcome=no-result"
    ) in text
    for other_class in ("acknowledged", "already-ended", "missing-session"):
        if other_class != reply_class:
            assert f"class={other_class}" not in text

    payload = report_to_dict(report)["runners"]["claude-cloud"]
    assert payload["stop_reply_counts"] == expected_counts
    assert payload["attempt_stop_replies"] == [asdict(row)]

    lab.worker = lab.new_worker()
    lab.run.now[0] += 45
    lab.tick(2)
    after_repeat = _diagnose_silent_lab(lab)
    assert after_repeat.runners["claude-cloud"].stop_reply_counts == expected_counts
    assert after_repeat.runners["claude-cloud"].attempt_stop_replies == (row,)

    runner_time = 7777.5
    lab_b, adapter_b = _silent_claude_cli_lab(tmp_path / "crash-recover", adapter_clock=[runner_time])
    lab_b.tick()
    [(agent_id_b,)] = lab_b.run.rows("SELECT agent_id FROM qa_lanes")
    adapter_b.set_stop_reply(agent_id_b, reply_class)

    lab_b.run.now[0] += 300
    lab_b.worker = replace(
        lab_b.worker,
        progress=_CrashOnStopReplyRecorder(lab_b.run.queue.path.parent / "qa-progress"),
    )
    with pytest.raises(_WorkerCrash):
        lab_b.tick()

    lab_b.run.now[0] += 90
    rebuilt_now = float(lab_b.run.now[0])
    assert rebuilt_now != runner_time
    lab_b.worker = lab_b.new_worker()
    lab_b.tick()
    assert lab_b.lanes()[0][3:5] == ("timed-out", "no-result-in-time")

    recovered = _diagnose_silent_lab(lab_b, until_epoch=max(lab_b.run.now[0], runner_time) + 10.0)
    recovered_claude = recovered.runners["claude-cloud"]
    provider_iso = _iso_utc_epoch(runner_time)
    assert recovered_claude.stop_reply_counts == expected_counts
    assert len(recovered_claude.attempt_stop_replies) == 1
    assert recovered_claude.attempt_stop_replies[0].reply_class == reply_class
    assert recovered_claude.attempt_stop_replies[0].observed_at == provider_iso
    assert recovered_claude.attempt_stop_replies[0].observed_at != _iso_utc_epoch(rebuilt_now)
    assert f"class={reply_class} observed_at={provider_iso}" in render_text(recovered)
    assert report_to_dict(recovered)["runners"]["claude-cloud"]["attempt_stop_replies"][0]["observed_at"] == provider_iso


def test_stop_survival_local_marker_alone_is_unknown(tmp_path: Path) -> None:
    lab, adapter = _silent_claude_cli_lab(tmp_path, adapter_clock=[6000.0])
    lab.tick()
    [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")

    adapter.end(agent_id)
    lab.run.now[0] += 300
    lab.tick()
    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")

    report = _diagnose_silent_lab(lab)
    claude = report.runners["claude-cloud"]
    expected_counts = {cls: (1 if cls == "unknown" else 0) for cls in STOP_REPLY_CLASSES}
    assert claude.stop_reply_counts == expected_counts
    assert len(claude.attempt_stop_replies) == 1
    row = claude.attempt_stop_replies[0]
    assert row.attempt == 1
    assert row.outcome == "no-result"
    assert row.reply_class == "unknown"
    assert row.observed_at is None
    text = render_text(report)
    assert "    stop replies: unknown=1/1" in text
    assert f"    stop reply: attempt=1 class=unknown observed_at=unknown stage={row.stage} outcome=no-result" in text
    assert report_to_dict(report)["runners"]["claude-cloud"]["attempt_stop_replies"][0]["observed_at"] is None


def test_stop_survival_older_records_unknown() -> None:
    claude = {"runner": "claude-cloud"}
    observations = [
        *_attempt_obs("legacy-6", 10, 310, "timed-out", "no-result-in-time", slice=0, **claude),
        *_attempt_obs("observer-7", 20, 320, "timed-out", "no-result-in-time", slice=1, **claude),
        *_attempt_obs("current-8", 30, 330, "timed-out", "no-result-in-time", slice=2, **claude),
        *_attempt_obs("unobserved", 40, 340, "timed-out", "no-result-in-time", slice=3, **claude),
        *_attempt_obs("malformed-stop", 50, 350, "timed-out", "no-result-in-time", slice=4, **claude),
    ]
    rec_6 = _progress_record("legacy-6", milestones={"RUNNER_ACCEPTED": 10}, legacy=True, **claude)
    rec_7 = _progress_record("observer-7", milestones={"RUNNER_ACCEPTED": 20}, observer="unavailable", **claude)
    rec_8 = {
        **_progress_record("current-8", milestones={"RUNNER_ACCEPTED": 30}, observer="unavailable", **claude),
        "activity_observable": False,
    }
    assert set(rec_6.keys()) == LEGACY_SERIALIZED_KEYS
    assert len(rec_7.keys()) == 7
    assert set(rec_8.keys()) == SERIALIZED_KEYS

    malformed_base = {
        **_progress_record("malformed-stop", milestones={"RUNNER_ACCEPTED": 50}, observer="unavailable", **claude),
        "activity_observable": False,
    }
    malformed_records = [
        {**malformed_base, "stop_reply": "acknowledged"},
        {**malformed_base, "stop_observed_at": T + 350},
        {**malformed_base, "stop_reply": "bogus", "stop_observed_at": T + 350},
        {**malformed_base, "stop_reply": "acknowledged", "stop_observed_at": True},
        {**malformed_base, "stop_reply": "acknowledged", "stop_observed_at": float("nan")},
    ]
    for bad in malformed_records:
        assert _parse_progress_record(bad) is None

    report = build_diagnosis(
        observations,
        [rec_6, rec_7, rec_8, *malformed_records],
        repo=REPO,
        since=SINCE,
        until=UNTIL,
    )
    runner = report.runners["claude-cloud"]
    assert runner.stop_reply_counts == {cls: (5 if cls == "unknown" else 0) for cls in STOP_REPLY_CLASSES}
    assert len(runner.attempt_stop_replies) == 5
    assert all(entry.reply_class == "unknown" and entry.observed_at is None for entry in runner.attempt_stop_replies)
    unobserved_rows = [entry for entry in runner.attempt_stop_replies if entry.stage == "unobserved"]
    assert len(unobserved_rows) == 2
    assert all(entry.attempt is None for entry in unobserved_rows)
    text = render_text(report)
    assert "    stop replies: unknown=5/5" in text
    assert "    stop reply: attempt=? class=unknown observed_at=unknown stage=unobserved outcome=no-result" in text


def test_stop_survival_cutoff_masks_without_false_conflict() -> None:
    observations = _launched(
        "cutoff-lane", 10, "timed-out", "no-result-in-time", end=310, slice=1, runner="claude-cloud"
    )
    pre_stop = {
        **_progress_record(
            "cutoff-lane",
            runner="claude-cloud",
            milestones={"LAUNCH_CALLED": 10, "RUNNER_ACCEPTED": 11},
            observer="unavailable",
        ),
        "activity_observable": False,
    }
    post_stop = {
        **pre_stop,
        "stop_reply": "already-ended",
        "stop_observed_at": T + 310,
    }

    for records in ([pre_stop, post_stop], [post_stop, pre_stop]):
        before = build_diagnosis(
            observations,
            records,
            repo=REPO,
            since=SINCE,
            until=SINCE + timedelta(seconds=200),
            slow_warning_seconds=60,
            launch_spacing_seconds=30,
        )
        claude_before = before.runners["claude-cloud"]
        assert claude_before.stop_reply_counts["unknown"] == 1
        assert claude_before.stop_reply_counts["already-ended"] == 0
        assert claude_before.attempt_stop_replies[0].reply_class == "unknown"
        assert claude_before.attempt_stop_replies[0].observed_at is None
        assert before.slow_warning is not None
        assert before.slow_warning.status_counts["ambiguous"] == 0
        assert before.launch_spacing is not None
        for stratum in before.launch_spacing.providers["claude-cloud"].strata.values():
            for cell in stratum.values():
                assert "conflicting-progress" not in cell.timeout_stages

        exact = build_diagnosis(
            observations,
            records,
            repo=REPO,
            since=SINCE,
            until=SINCE + timedelta(seconds=310),
        )
        assert exact.runners["claude-cloud"].attempt_stop_replies[0].reply_class == "unknown"
        assert exact.runners["claude-cloud"].attempt_stop_replies[0].observed_at is None

        after = build_diagnosis(
            observations,
            records,
            repo=REPO,
            since=SINCE,
            until=SINCE + timedelta(seconds=400),
            slow_warning_seconds=60,
            launch_spacing_seconds=30,
        )
        claude_after = after.runners["claude-cloud"]
        assert claude_after.stop_reply_counts["already-ended"] == 1
        assert claude_after.stop_reply_counts["unknown"] == 0
        assert claude_after.attempt_stop_replies[0].reply_class == "already-ended"
        assert claude_after.attempt_stop_replies[0].observed_at == _iso_utc_epoch(T + 310)
        assert after.slow_warning is not None
        assert after.slow_warning.status_counts["ambiguous"] == 0
        assert after.launch_spacing is not None
        for stratum in after.launch_spacing.providers["claude-cloud"].strata.values():
            for cell in stratum.values():
                assert "conflicting-progress" not in cell.timeout_stages

    refused_early = {**pre_stop, "stop_reply": "refused", "stop_observed_at": T + 150}
    mid = build_diagnosis(
        observations,
        [refused_early, post_stop],
        repo=REPO,
        since=SINCE,
        until=SINCE + timedelta(seconds=200),
    )
    assert mid.runners["claude-cloud"].attempt_stop_replies[0].reply_class == "refused"
    assert mid.runners["claude-cloud"].attempt_stop_replies[0].observed_at == _iso_utc_epoch(T + 150)


def test_stop_survival_multi_attempt_order_independent() -> None:
    observations = [
        *_launched("lane-a1", 10, "timed-out", "no-result-in-time", end=310, slice=1, runner="claude-cloud"),
        *[
            {**row, "attempt": 2}
            for row in _launched("lane-a2", 320, "timed-out", "no-result-in-time", end=620, slice=1, runner="claude-cloud")
        ],
        *_launched("lane-disagree", 100, "timed-out", "no-result-in-time", end=400, slice=2, runner="claude-cloud"),
    ]
    base_disagree = {
        **_progress_record(
            "lane-disagree",
            runner="claude-cloud",
            attempt=1,
            milestones={"LAUNCH_CALLED": 100, "RUNNER_ACCEPTED": 101},
            observer="unavailable",
        ),
        "activity_observable": False,
    }
    progress = [
        {
            **_progress_record(
                "lane-a1",
                runner="claude-cloud",
                attempt=1,
                milestones={"LAUNCH_CALLED": 10, "RUNNER_ACCEPTED": 11},
                observer="unavailable",
            ),
            "activity_observable": False,
            "stop_reply": "acknowledged",
            "stop_observed_at": T + 310,
        },
        {
            **_progress_record(
                "lane-a2",
                runner="claude-cloud",
                attempt=2,
                milestones={"LAUNCH_CALLED": 320, "RUNNER_ACCEPTED": 321},
                observer="unavailable",
            ),
            "activity_observable": False,
            "stop_reply": "missing-session",
            "stop_observed_at": T + 620,
        },
        {**base_disagree, "stop_reply": "acknowledged", "stop_observed_at": T + 400},
        {**base_disagree, "stop_reply": "already-ended", "stop_observed_at": T + 400},
    ]

    expected = build_diagnosis(
        observations,
        progress,
        repo=REPO,
        since=SINCE,
        until=UNTIL,
        slow_warning_seconds=60,
        launch_spacing_seconds=30,
    )
    claude = expected.runners["claude-cloud"]
    assert claude.stop_reply_counts == {
        "acknowledged": 1,
        "already-ended": 0,
        "missing-session": 1,
        "refused": 0,
        "unknown": 1,
    }
    assert claude.attempt_stop_replies == (
        AttemptStopReply(
            attempt=1,
            outcome="no-result",
            stage="accepted-observer-unavailable",
            reply_class="acknowledged",
            observed_at=_iso_utc_epoch(T + 310),
        ),
        AttemptStopReply(
            attempt=2,
            outcome="no-result",
            stage="accepted-observer-unavailable",
            reply_class="missing-session",
            observed_at=_iso_utc_epoch(T + 620),
        ),
        AttemptStopReply(
            attempt=1,
            outcome="no-result",
            stage="accepted-observer-unavailable",
            reply_class="unknown",
            observed_at=None,
        ),
    )
    assert expected.slow_warning is not None
    assert expected.slow_warning.status_counts["ambiguous"] == 0
    assert expected.launch_spacing is not None
    for stratum in expected.launch_spacing.providers["claude-cloud"].strata.values():
        for cell in stratum.values():
            assert "conflicting-progress" not in cell.timeout_stages

    expected_text = render_text(expected)
    expected_json = json.dumps(report_to_dict(expected), sort_keys=True)
    for seed in range(8):
        obs_copy = list(observations)
        prog_copy = list(progress)
        random.Random(seed).shuffle(obs_copy)
        random.Random(seed + 100).shuffle(prog_copy)
        actual = build_diagnosis(
            obs_copy,
            prog_copy,
            repo=REPO,
            since=SINCE,
            until=UNTIL,
            slow_warning_seconds=60,
            launch_spacing_seconds=30,
        )
        assert actual == expected
        assert render_text(actual) == expected_text
        assert json.dumps(report_to_dict(actual), sort_keys=True) == expected_json


@pytest.mark.parametrize("reply_class", STOP_REPLY_CLASSES)
def test_stop_reply_leaves_pre_deadline_report_unchanged(
    tmp_path: Path, reply_class: StopReplyClass
) -> None:
    lab, adapter = _silent_claude_cli_lab(tmp_path / reply_class, adapter_clock=[9000.0])
    lab.tick()
    [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")
    adapter.set_stop_reply(agent_id, reply_class)

    lab.run.now[0] += 300
    stop_tick = float(lab.run.now[0])
    lab.tick()

    with_stop = _diagnose_silent_lab(lab, slow_warning_seconds=60, launch_spacing_seconds=30)
    without_stop = _diagnose_silent_lab(
        lab, slow_warning_seconds=60, launch_spacing_seconds=30, strip_stop=True
    )

    assert with_stop.slow_warning is not None
    assert with_stop.slow_warning == without_stop.slow_warning
    assert with_stop.delay_finding == without_stop.delay_finding
    assert with_stop.recovery_replays == without_stop.recovery_replays
    assert with_stop.launch_spacing is not None
    assert with_stop.launch_spacing == without_stop.launch_spacing
    assert with_stop.census == without_stop.census
    assert with_stop.reconciliation == without_stop.reconciliation
    assert with_stop.pool_breakdown == without_stop.pool_breakdown

    runner_with = with_stop.runners["claude-cloud"]
    runner_without = without_stop.runners["claude-cloud"]
    assert runner_with.delay_finding == runner_without.delay_finding
    assert (
        replace(
            runner_with,
            stop_reply_counts=runner_without.stop_reply_counts,
            attempt_stop_replies=runner_without.attempt_stop_replies,
        )
        == runner_without
    )

    expected_outcome = "no-result" if reply_class in CONFIRMED_STOP_REPLY_CLASSES else "active"
    expected_counts = {cls: (1 if cls == reply_class else 0) for cls in STOP_REPLY_CLASSES}
    expected_iso = _iso_utc_epoch(stop_tick)
    assert runner_with.stop_reply_counts == expected_counts
    assert len(runner_with.attempt_stop_replies) == 1
    row_with = runner_with.attempt_stop_replies[0]
    row_without = runner_without.attempt_stop_replies[0]
    assert row_with.stage == row_without.stage == "accepted-observer-unavailable"
    assert row_with.outcome == row_without.outcome == expected_outcome
    assert row_with.reply_class == reply_class
    assert row_with.observed_at == expected_iso
    assert row_without.reply_class == "unknown"
    assert row_without.observed_at is None

    text_with = render_text(with_stop)
    text_without = render_text(without_stop)
    non_stop_with = [
        line for line in text_with.splitlines() if not line.strip().startswith(("stop replies:", "stop reply:"))
    ]
    non_stop_without = [
        line for line in text_without.splitlines() if not line.strip().startswith(("stop replies:", "stop reply:"))
    ]
    assert non_stop_with == non_stop_without

    stop_lines = [line.strip() for line in text_with.splitlines() if line.strip().startswith("stop reply:")]
    assert stop_lines == [
        f"stop reply: attempt=1 class={reply_class} observed_at={expected_iso} "
        f"stage={row_with.stage} outcome={expected_outcome}"
    ]
    tokens = stop_lines[0].removeprefix("stop reply: ").split()
    assert [token.split("=", 1)[0] for token in tokens] == [
        "attempt",
        "class",
        "observed_at",
        "stage",
        "outcome",
    ]
    lower_without_class = stop_lines[0].replace(f"class={reply_class}", "").lower()
    for forbidden_claim in ("started", "ended", "cause=", "reason="):
        assert forbidden_claim not in lower_without_class


@pytest.mark.parametrize("reply_class", STOP_REPLY_CLASSES)
def test_stop_survival_output_redacted(tmp_path: Path, reply_class: StopReplyClass) -> None:
    lab, adapter = _silent_claude_cli_lab(tmp_path / "lab", adapter_clock=[9000.0])
    lab.tick()
    [(lab_lane_id, lab_run_id, lab_agent_id, lab_head)] = lab.run.rows(
        "SELECT lane_id, run_id, agent_id, commit_sha FROM qa_lanes"
    )
    stderr_canary = "stderr-canary-raw-msg-7741"
    cred_canary = "sk-ant-api03-canary-secret-9182"
    link_canary = "https://private.invalid/session/secret-99"
    adapter.set_stop_reply(
        lab_agent_id,
        reply_class,
        extra=f"{lab_agent_id} {stderr_canary} token={cred_canary} {link_canary}",
    )
    lab.run.now[0] += 300
    lab.tick()

    lab_report = _diagnose_silent_lab(lab)
    assert lab_report.runners["claude-cloud"].stop_reply_counts[reply_class] == 1
    lab_dict = report_to_dict(lab_report)
    lab_surfaces = (
        repr(lab_report),
        render_text(lab_report),
        json.dumps(lab_dict, sort_keys=True),
    )
    for canary in (
        lab_lane_id,
        lab_run_id,
        lab_agent_id,
        stderr_canary,
        cred_canary,
        "sk-ant-",
        link_canary,
        "private.invalid",
    ):
        for surface in lab_surfaces:
            assert canary not in surface
    assert lab_head not in json.dumps(lab_dict["runners"], sort_keys=True)

    canary_lane = "lane-canary-secret-99"
    canary_run = "run-canary-secret"
    canary_agent = "session-canary-secret-42"
    canary_head = "deadbeef" * 5
    canary_pr = 987654
    observations = _attempt_obs(
        canary_lane,
        10,
        310,
        "timed-out",
        "no-result-in-time",
        runner="claude-cloud",
        head=canary_head,
        pr=canary_pr,
        extra={"agent_id": canary_agent},
    )
    progress = [
        LaneProgress(
            attempt=Attempt(lane_id=canary_lane, run_id=canary_run, attempt=1, runner="claude-cloud"),
            reached=Milestone.RUNNER_ACCEPTED,
            observed={Milestone.LAUNCH_CALLED: T + 10, Milestone.RUNNER_ACCEPTED: T + 11},
            activity_observable=False,
            observer="unavailable",
            stop=StopReply(reply_class, T + 310),
        )
    ]
    report = build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL)
    assert report.runners["claude-cloud"].stop_reply_counts[reply_class] == 1
    surfaces = (
        repr(report),
        render_text(report),
        json.dumps(report_to_dict(report), sort_keys=True),
    )
    for canary in (
        canary_lane,
        canary_run,
        canary_agent,
        canary_head,
        str(canary_pr),
        stderr_canary,
        cred_canary,
        "sk-ant-",
        link_canary,
        "private.invalid",
    ):
        for surface in surfaces:
            assert canary not in surface


def test_launch_failure_breakdown_by_phase_and_class():
    runner = "claude-cloud"
    reason = "launch-failed:LaunchFailed"
    observations = []
    progress = []
    for index, case in enumerate((
        "config", "retry", "legacy", "missing", "conflict", "accepted", "wrong-run", "wrong-attempt",
        "invalid", "foreign", "brief", "outage", "limit", "agent",
    )):
        start = 10 * index
        attempt = 2 if case == "retry" else 1
        observations.append(_obs(
            case, start + 5, "gap", started=start, runner=runner, slice=0 if case == "retry" else index,
            reason={"brief": "launch-failed:BriefTooLarge", "outage": "launch-failed:RunnerOutage",
                    "limit": "launch-failed:UsageLimit"}.get(case, reason),
            repo="acme/other" if case == "foreign" else REPO,
            extra={"run_id": "run-1", "attempt": attempt, "has_agent_id": case == "agent"},
        ))
        if case == "missing":
            continue
        milestones = {"LAUNCH_CALLED": start}
        if case == "accepted":
            milestones["RUNNER_ACCEPTED"] = start + 1
        record = _progress_record(
            case, runner=runner, milestones=milestones, legacy=case == "legacy",
            run_id="wrong" if case == "wrong-run" else "run-1", attempt=2 if case == "wrong-attempt" else attempt,
        )
        if case != "legacy":
            record["activity_observable"] = False
            if case not in ("limit", "outage"):
                record["launch_failure"] = {
                    "retry": "no-reply", "foreign": "checkout", "invalid": "arbitrary-private-text",
                }.get(case, "config")
        progress.append(record)
        if case == "conflict":
            progress.append(dict(record, launch_failure="no-reply"))

    report = build_diagnosis(observations, progress, repo=REPO, since=SINCE, until=UNTIL)
    assert report.reconciliation.reconciled and report.reconciliation.retries == 1
    assert report.runners[runner].attempts == 13
    counts = report_to_dict(report)["runners"][runner]["launch_failures"]
    assert counts == {
        "total": 12, "reconciled": True,
        "by_phase": {"pre-invocation": 1, "possibly-submitted": 1, "unknown": 10},
        "by_class": {"config": 1, "checkout": 0, "workspace-refused": 0,
                     "signin-refused": 0, "cli-rejected": 0, "no-reply": 1, "unknown": 10},
    }
    assert "possibly-submitted=1" in render_text(report)
    assert "arbitrary-private-text" not in render_text(report) + json.dumps(report_to_dict(report))
    assert report == build_diagnosis(reversed(observations), reversed(progress), repo=REPO, since=SINCE, until=UNTIL)


def _stalled_claude_cloud_lane(
    tmp_path: Path, replay_root: Path, beats: tuple[tuple[int, str], ...] = (), provider: str | None = None,
    *, later: tuple[tuple[int, str], ...] = (),
) -> tuple[Lab, LaneRow]:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root, provider=provider)
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at)"
            " VALUES (?, ?, '784', ?, 1, 'full', ?, 'primary', ?, 'running', ?)",
            (row.run_id, CLOUD_REPO, HEAD_A, row.runner, row.job_id, row.started_at),
        )
    t = int(row.started_at)
    if beats:
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, *(f"{t + at} {entry}" for at, entry in beats))
    if later:
        _private_poll(lab, row.started_at + 60)
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, *(f"{t + at} {entry}" for at, entry in later))
    _time_out(lab, row)
    return lab, row


def _lab_report(lab: Lab, row: LaneRow, until: float | None = None):
    db = lab.run.queue.path
    cutoff = datetime.fromtimestamp(lab.run.now[0] if until is None else until, timezone.utc)
    return build_diagnosis(
        load_observations_from_db(db, repo=CLOUD_REPO, until=cutoff), load_progress(db.parent / "qa-progress"),
        repo=CLOUD_REPO, since=datetime.fromtimestamp(row.started_at - 60, timezone.utc), until=cutoff,
    )


_STALLED_STARTS = {
    "start-unconfirmed": ((), None),
    "started-then-stalled": (((5, "started"), (6, "checkout-start denied")), None),
    "never-started": ((), "not-started"),
}


@pytest.mark.parametrize("expected", list(_STALLED_STARTS))
def test_stall_line_and_offline_attempt_show_start_class(tmp_path: Path, replay_root: Path, expected: str) -> None:
    beats, provider = _STALLED_STARTS[expected]
    lab, row = _stalled_claude_cloud_lane(tmp_path, replay_root, beats, provider)
    last = _iso_utc_epoch(int(row.started_at) + 6) if beats else None
    shown = last or "unknown"

    stalls = [line for line in lab.logs if "stalled at" in line]
    assert stalls and all(
        line.startswith(f"qa lane 1 of {row.run_id} attempt 1: stalled at accepted-without-checkpoint; ")
        and f" start={expected} last_evidence={shown}" in line
        for line in stalls
    )

    report = _lab_report(lab, row)
    claude = report.runners["claude-cloud"]
    assert claude.attempt_starts == (AttemptStart(1, "accepted-without-checkpoint", expected, last),)
    assert (
        f"    start: attempt=1 class={expected} last_evidence_at={shown} stage=accepted-without-checkpoint"
    ) in render_text(report).splitlines()
    assert report_to_dict(report)["runners"]["claude-cloud"]["attempt_starts"] == [
        {"attempt": 1, "stage": "accepted-without-checkpoint", "start_class": expected, "last_evidence_at": last}
    ]


@pytest.mark.parametrize("cut,expected,last", [
    (5, "start-unconfirmed", None),
    (7, "started-then-stalled", 6),
])
def test_offline_start_ignores_facts_after_the_cutoff(
    tmp_path: Path, replay_root: Path, cut: int, expected: str, last: int | None,
) -> None:
    beats = ((5, "started"), (6, "checkout-start denied"))
    lab, row = _stalled_claude_cloud_lane(tmp_path, replay_root, beats, "not-started")
    t = int(row.started_at)

    [start] = _lab_report(lab, row, until=t + cut).runners["claude-cloud"].attempt_starts

    assert (start.start_class, start.last_evidence_at) == (
        expected, None if last is None else _iso_utc_epoch(t + last)
    )


def test_start_facts_stay_out_of_records_logs_diagnosis_and_dashboard(tmp_path: Path, replay_root: Path) -> None:
    session, token = "session_qa_canary_77", "sk-ant-canary-token-77"
    link, path, text = "https://private.invalid/canary-77", "/home/qa/canary-77/session.json", "free-session-text-77"
    later = (
        (70, "started"), (71, f"boot ok {token}"), (72, f"{link} ok"), (73, f"{session} started"),
        (74, f"checkout {path}"), (75, text), (76, "checkout-start denied"),
    )
    beats = ((5, "started"), (6, "checkout-start denied"))
    lab, row = _stalled_claude_cloud_lane(tmp_path, replay_root, beats, f"not-started {session}", later=later)

    assert any(" start=started-then-stalled last_evidence=" in line for line in lab.logs)
    report = _lab_report(lab, row)
    db = lab.run.queue.path
    dashboard_run = "0123456789abcdef" * 2
    with sqlite3.connect(db) as connection:
        for table in ("qa_runs", "qa_lanes"):
            connection.execute(f"UPDATE {table} SET run_id = ? WHERE run_id = ?", (dashboard_run, row.run_id))
        connection.row_factory = sqlite3.Row
        detail = read_qa_run_detail(connection, dashboard_run, evidence_root=lab.root)
    assert detail is not None and len(detail["lanes"]) == 1
    records = [
        item.read_text(errors="replace")
        for root in (db.parent / "qa-progress", replay_root)
        for item in sorted(root.rglob("*"))
        if item.is_file()
    ]
    assert records
    surfaces = {
        "records": "\n".join(records),
        "logs": "\n".join(lab.logs),
        "text": render_text(report),
        "json": json.dumps(report_to_dict(report)),
        "dashboard": json.dumps(detail, default=str),
    }
    for name, surface in surfaces.items():
        for canary in (session, token, link, "private.invalid", path, "canary-77", text):
            assert canary not in surface, f"{canary!r} leaked into {name}"


def test_gemini_trial_rows_replay_from_db_without_moving_legacy_figures(tmp_path):
    attempt = "gemini-trial-" + "0123456789abcdef01234567"
    legacy_lane = (
        "db-lane-2", "run-2", "job-2", 0, "head", 1, '["s1"]', HEAD, OTHER_HEAD,
        "claude-cloud", "session-2", None, "reported", 1, None, "PASS", T + 20.0, T + 140.0, T + 5.0, 3,
    )
    gemini_lanes = [
        (lane, run, f"job-{run}", 0, "head", 1, '["s1"]', HEAD, OTHER_HEAD, "gemini-trial", agent_id,
         agent_id and f"local-trial://{agent_id}", state, 1, reason, None, T + start, end, T + start - 1, None)
        for lane, run, agent_id, state, reason, start, end in (
            ("gemini-running", "g1", attempt, "running", None, 30.0, None),
            ("gemini-refused", "g2", None, "gap", "trial-refused:lane-shape", 40.0, T + 41.0),
            ("gemini-outage", "g3", None, "gap", "launch-failed:RunnerOutage", 50.0, T + 51.0),
            ("gemini-timed-out", "g4", attempt, "timed-out", "no-result-in-time", 60.0, T + 660.0),
        )
    ]
    reports = {}
    for name, extra in (("legacy", []), ("mixed", gemini_lanes)):
        db = tmp_path / f"{name}.db"
        _seed_qa_db(db)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "INSERT INTO qa_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("run-2", REPO, "8", HEAD, "claude-cloud", "reported", T + 20.0),
            )
            for row in [legacy_lane, *extra]:
                if row[1] != "run-2":
                    conn.execute(
                        "INSERT INTO qa_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (row[1], REPO, f"9{row[1]}", HEAD, "gemini-trial", "running", row[16]),
                    )
                conn.execute(f"INSERT INTO qa_lanes VALUES ({', '.join('?' * 20)})", row)
        before = db.read_bytes()
        reports[name] = build_diagnosis(
            load_observations_from_db(db, repo=REPO, until=UNTIL), repo=REPO, since=SINCE,
            until=SINCE + timedelta(seconds=1000), launch_spacing_seconds=30, pool_breakdown=True,
        )
        assert db.read_bytes() == before

    legacy, mixed = (report_to_dict(reports[name]) for name in ("legacy", "mixed"))
    assert mixed["reconciliation"]["reconciled"] is True
    assert (mixed["reconciliation"]["lanes"], legacy["reconciliation"]["lanes"]) == (6, 2)
    assert sorted(mixed["runners"]) == ["claude-cloud", "cursor-cloud", "gemini-trial"]
    assert mixed["runners"]["gemini-trial"]["lanes"] == 4
    for runner in ("claude-cloud", "cursor-cloud"):
        assert mixed["runners"][runner] == legacy["runners"][runner]
    for section in ("launch_spacing", "pool_breakdown"):
        assert sorted(mixed[section]["providers"]) == ["claude-cloud", "cursor-cloud"]
        assert mixed[section]["providers"] == legacy[section]["providers"]
    rendered = render_text(reports["mixed"]) + json.dumps(mixed)
    assert "gemini-trial:" in rendered
    for private in (attempt, "0123456789abcdef01234567", "local-trial://"):
        assert private not in rendered


_LATE = ((34, None), (140, ((30, "started"),)))
_ON_TIME = ((34, ((5, "started"),)), (140, None))
_UNAVAILABLE = ObservedStart(1, "unknown", "unavailable", None, "unavailable", None, None)


def _delivered_lane(
    tmp_path: Path, replay_root: Path, deliveries: tuple[tuple[int, tuple[tuple[int, str], ...] | None], ...],
) -> tuple[Lab, LaneRow]:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root)
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at)"
            " VALUES (?, ?, '784', ?, 1, 'full', ?, 'primary', ?, 'running', ?)",
            (row.run_id, CLOUD_REPO, HEAD_A, row.runner, row.job_id, row.started_at),
        )
    t = int(row.started_at)
    for read_at, entries in deliveries:
        if entries is None:
            lab.storage.objects.pop(_heartbeat_key(row), None)
        else:
            lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, *(f"{t + at} {e}" for at, e in entries))
        _private_poll(lab, row.started_at + read_at)
    _time_out(lab, row)
    return lab, row


def _health(capsys, lab: Lab, row: LaneRow, cut: int, *extra: str, progress: Path | None = None) -> str:
    db = lab.run.queue.path
    assert qa_lane_health.main([
        "--project", CLOUD_REPO,
        "--since", _iso_utc_epoch(row.started_at - 60),
        "--until", _iso_utc_epoch(int(row.started_at) + cut),
        "--db", str(db),
        "--progress", str(progress or db.parent / "qa-progress"),
        *extra,
    ]) == 0
    return capsys.readouterr().out


def _observed_line(t: int, channel: str, seen: int | None, execution: str, cls: str | None, last: int | None) -> str:
    return (
        f"    observed: attempt=1 offer=requested channel={channel} "
        f"first_seen_at={'none' if seen is None else _iso_utc_epoch(t + seen)} execution={execution} "
        f"class={cls or 'unknown'} last_evidence_at={'unknown' if last is None else _iso_utc_epoch(t + last)}"
    )


def _observed_dict(t: int, channel: str, seen: int | None, execution: str, cls: str | None, last: int | None) -> dict:
    return {
        "attempt": 1, "offer": "requested", "channel": channel,
        "first_seen_at": None if seen is None else _iso_utc_epoch(t + seen), "execution": execution,
        "start_class": cls, "last_evidence_at": None if last is None else _iso_utc_epoch(t + last),
    }


def _assert_observed(capsys, lab: Lab, row: LaneRow, cut: int, expected: tuple) -> str:
    t = int(row.started_at)
    text = _health(capsys, lab, row, cut, "--observed-view")
    payload = json.loads(_health(capsys, lab, row, cut, "--observed-view", "--format", "json"))
    assert [line for line in text.splitlines() if line.startswith("    observed: ")] == [_observed_line(t, *expected)]
    assert payload["runners"]["claude-cloud"]["observed_starts"] == [_observed_dict(t, *expected)]
    return text


@pytest.mark.parametrize("cut", [60, 140])
def test_observed_view_hides_a_start_the_worker_learned_late(
    tmp_path: Path, replay_root: Path, capsys, cut: int,
) -> None:
    lab, row = _delivered_lane(tmp_path, replay_root, _LATE)
    t = int(row.started_at)

    text = _assert_observed(capsys, lab, row, cut, ("absent", None, "not-observed", None, None))

    assert f"class=started-then-stalled last_evidence_at={_iso_utc_epoch(t + 30)}" in text


@pytest.mark.parametrize("deliveries,cut,expected", [
    (_ON_TIME, 60, ("valid", 34, "observed", "started-then-stalled", 5)),
    (_LATE, 400, ("valid", 140, "observed", "started-then-stalled", 30)),
])
def test_observed_view_shows_a_start_once_the_worker_read_it(
    tmp_path: Path, replay_root: Path, capsys, deliveries, cut: int, expected: tuple,
) -> None:
    lab, row = _delivered_lane(tmp_path, replay_root, deliveries)

    _assert_observed(capsys, lab, row, cut, expected)


_STARTED = ((5, "started"),)


@pytest.mark.parametrize("deliveries,cut,expected", [
    pytest.param(((34, _STARTED), (100, _STARTED), (140, _STARTED)), 120,
                 ("valid", 34, "uncertain", None, None), id="reread-three-times"),
    pytest.param(((140, ((30, "started"),)), (230, ((210, "started"),))), 160,
                 ("valid", 140, "uncertain", None, None), id="replaced-by-newer-fact"),
    pytest.param(((34, ()), (140, ((30, "started"),))), 60,
                 ("valid", 34, "uncertain", None, None), id="header-only-then-content"),
    pytest.param(((34, ()),), 400,
                 ("valid", 34, "observed", "start-unconfirmed", None), id="header-only-read-is-no-start"),
    pytest.param(((34, None), (100, ((20, "checkout-start ok"),))), 60,
                 ("absent", None, "not-observed", None, None), id="delayed-upload"),
])
def test_observed_view_reports_uncertainty_after_replacement(
    tmp_path: Path, replay_root: Path, capsys, deliveries, cut: int, expected: tuple,
) -> None:
    lab, row = _delivered_lane(tmp_path, replay_root, deliveries)
    t = int(row.started_at)

    text = _assert_observed(capsys, lab, row, cut, expected)

    observed = "\n".join(line for line in text.splitlines() if line.startswith("    observed: "))
    assert "never-started" not in observed
    assert _iso_utc_epoch(t + 210) not in observed and _iso_utc_epoch(t + 20) not in observed


def _claude_lane(lane_id: str = "hb", **kwargs) -> tuple[list[dict], dict]:
    return (
        _attempt_obs(lane_id, 0, 600, "timed-out", "no-result-in-time", runner="claude-cloud", **kwargs),
        _progress_record(lane_id, runner="claude-cloud", milestones={"LAUNCH_CALLED": 0, "RUNNER_ACCEPTED": 0}),
    )


def _heartbeats(
    root: Path, *, lane_id: str = "hb", run_id: str = "run-1", attempt: int = 1, offer: str = "requested",
    reads: tuple[tuple[int, str], ...] = (),
) -> list[dict]:
    recorder = ProgressRecorder(root)
    target = Attempt(lane_id, run_id, attempt, "claude-cloud")
    recorder.record_heartbeat_offer(target, offer)
    for at, outcome in reads:
        recorder.record_heartbeat_read(target, T + at, outcome)
    return load_heartbeats(root)


def _observed_starts(observations, progress, heartbeats, *, cut: float | None = None, runner: str = "claude-cloud"):
    until = UNTIL if cut is None else SINCE + timedelta(seconds=cut)
    report = build_diagnosis(
        observations, progress, repo=REPO, since=SINCE, until=until, heartbeat_records=heartbeats,
    )
    return report.runners[runner].observed_starts


@pytest.mark.parametrize("offer,shown", [
    ("requested", "requested"), ("omitted:brief-size", "omitted"), ("not-offered", "not-offered"),
    ("unknown", "unknown"),
])
@pytest.mark.parametrize("reads,channel", [
    ((), "no-read"),
    (((10, "absent"),), "absent"),
    (((10, "read-failed"),), "read-failed"),
    (((10, "rejected"),), "rejected"),
    (((10, "valid"),), "valid"),
])
def test_observed_view_channel_matrix(tmp_path: Path, offer: str, shown: str, reads, channel: str) -> None:
    observations, progress = _claude_lane()

    [seen] = _observed_starts(observations, [progress], _heartbeats(tmp_path, offer=offer, reads=reads))

    valid = channel == "valid"
    assert seen == ObservedStart(
        1, shown, channel, _iso_utc_epoch(T + 10) if valid else None,
        "observed" if valid else "not-observed", "start-unconfirmed" if valid else None, None,
    )


@pytest.mark.parametrize("reads,cut,expected", [
    (((10, "absent"), (50, "valid"), (200, "valid")), 5, ("no-read", None, "not-observed")),
    (((10, "absent"), (50, "valid"), (200, "valid")), 30, ("absent", None, "not-observed")),
    (((10, "absent"), (50, "valid"), (200, "valid")), 50, ("absent", None, "not-observed")),
    (((10, "absent"), (50, "valid"), (200, "valid")), 100, ("valid", 50, "uncertain")),
    (((10, "absent"), (50, "valid"), (200, "valid")), 300, ("valid", 50, "observed")),
    (((10, "absent"), (20, "absent"), (50, "rejected")), 30, ("unavailable", None, "not-observed")),
    (((10, "absent"), (50, "rejected")), 100, ("rejected", None, "not-observed")),
    (((10, "valid"), (50, "absent")), 30, ("valid", 10, "observed")),
    (((10, "valid"), (50, "absent")), 100, ("absent", 10, "observed")),
])
def test_observed_view_never_projects_later_reads_into_an_earlier_window(
    tmp_path: Path, reads, cut: int, expected: tuple,
) -> None:
    observations, progress = _claude_lane()
    channel, seen, execution = expected

    [observed] = _observed_starts(observations, [progress], _heartbeats(tmp_path, reads=reads), cut=cut)

    assert (observed.channel, observed.first_seen_at, observed.execution) == (
        channel, None if seen is None else _iso_utc_epoch(T + seen), execution,
    )
    assert observed.start_class == ("start-unconfirmed" if execution == "observed" else None)


def _malformed(records: list[dict]) -> list[dict]:
    return [dict(records[0], schema=2)]


def _conflicting(records: list[dict]) -> list[dict]:
    return [records[0], dict(records[0], offer="not-offered")]


@pytest.mark.parametrize("variant", [
    pytest.param(lambda root: [], id="missing"),
    pytest.param(lambda root: _malformed(_heartbeats(root, reads=((10, "valid"),))), id="malformed"),
    pytest.param(lambda root: [dict(_heartbeats(root, reads=((10, "valid"),))[0], counts={"valid": -1})],
                 id="bad-counts"),
    pytest.param(lambda root: _conflicting(_heartbeats(root, reads=((10, "valid"),))), id="conflicting"),
    pytest.param(lambda root: _heartbeats(root, run_id="run-2", reads=((10, "valid"),)), id="foreign-run"),
    pytest.param(lambda root: _heartbeats(root, attempt=2, reads=((10, "valid"),)), id="foreign-attempt"),
    pytest.param(lambda root: _heartbeats(root, lane_id="other", reads=((10, "valid"),)), id="foreign-lane"),
])
def test_observed_view_marks_unjoinable_records_unavailable(tmp_path: Path, variant) -> None:
    observations, progress = _claude_lane()

    assert _observed_starts(observations, [progress], variant(tmp_path)) == (_UNAVAILABLE,)


def test_observed_view_keeps_a_cursor_control_and_legacy_input_unavailable(tmp_path: Path, capsys) -> None:
    claude_obs, claude_progress = _claude_lane()
    cursor_obs = _attempt_obs("cc", 5, 300, "reported", runner="cursor-cloud")
    cursor_progress = _progress_record("cc", milestones={"LAUNCH_CALLED": 5, "RUNNER_ACCEPTED": 5})
    heartbeats = _heartbeats(tmp_path / "qa-progress", reads=((10, "valid"),))

    alone = _observed_starts(claude_obs, [claude_progress], heartbeats)
    both = build_diagnosis(
        [*claude_obs, *cursor_obs], [claude_progress, cursor_progress],
        repo=REPO, since=SINCE, until=UNTIL, heartbeat_records=heartbeats,
    )

    assert both.runners["claude-cloud"].observed_starts == alone
    assert alone[0].execution == "observed"
    assert both.runners["cursor-cloud"].observed_starts == (_UNAVAILABLE,)

    obs_file = tmp_path / "observations.jsonl"
    obs_file.write_text("\n".join(json.dumps(r) for r in [*claude_obs, *cursor_obs]) + "\n", encoding="utf-8")
    legacy_file = tmp_path / "progress.jsonl"
    legacy_file.write_text("\n".join(json.dumps(r) for r in (claude_progress, cursor_progress)) + "\n")
    legacy_dir = tmp_path / "legacy-progress"
    legacy_dir.mkdir()
    for record in (claude_progress, cursor_progress):
        (legacy_dir / f"{record['lane_id']}-1.json").write_text(json.dumps(record))
    base = ["--project", REPO, "--until", "2026-12-15T00:00:00Z", "--observations", str(obs_file), "--format", "json"]
    for progress in (legacy_file, legacy_dir):
        assert qa_lane_health.main([*base, "--progress", str(progress), "--observed-view"]) == 0
        runners = json.loads(capsys.readouterr().out)["runners"]
        assert {name: r["observed_starts"] for name, r in runners.items()} == {
            name: [asdict(_UNAVAILABLE)] for name in ("claude-cloud", "cursor-cloud")
        }
    with pytest.raises(SystemExit) as refused:
        qa_lane_health.main([*base, "--observed-view"])
    assert refused.value.code == 2
    assert "--observed-view requires --progress" in capsys.readouterr().err


def _without_observed(text: str) -> str:
    return "".join(line for line in text.splitlines(keepends=True) if not line.startswith("    observed: "))


def test_observed_view_golden_and_default_unchanged(tmp_path: Path, replay_root: Path, capsys) -> None:
    lab, row = _delivered_lane(tmp_path, replay_root, _LATE)
    progress = lab.run.queue.path.parent / "qa-progress"
    legacy = tmp_path / "legacy-progress"
    shutil.copytree(progress, legacy)
    shutil.rmtree(legacy / "heartbeat")

    for fmt in ("text", "json"):
        default = _health(capsys, lab, row, 60, "--format", fmt)
        assert default == _health(capsys, lab, row, 60, "--format", fmt, progress=legacy)
        observed = _health(capsys, lab, row, 60, "--format", fmt, "--observed-view")
        if fmt == "text":
            assert "observed:" not in default and _without_observed(observed) == default
        else:
            payload = json.loads(observed)
            assert [r.pop("observed_starts") for r in payload["runners"].values()]
            assert payload == json.loads(default)
            assert "observed_starts" not in default

    run_canary, lane_canary = "run-canary-6722", "lane-canary-6722"
    observations, record = _claude_lane(lane_canary)
    record["run_id"] = run_canary
    cursor_obs = _attempt_obs("cc", 5, 300, "reported", runner="cursor-cloud")
    progress_records = [record, _progress_record("cc", milestones={"LAUNCH_CALLED": 5, "RUNNER_ACCEPTED": 5})]
    heartbeats = _heartbeats(
        tmp_path / "canary", lane_id=lane_canary, run_id=run_canary, offer="omitted:brief-size",
        reads=((10, "absent"), (50, "valid"), (200, "valid")),
    )
    heartbeats.append(dict(heartbeats[0], run_id="run-foreign-6722"))
    kwargs = dict(repo=REPO, since=SINCE, until=SINCE + timedelta(seconds=100))
    report = build_diagnosis(
        [*observations, *cursor_obs], progress_records, heartbeat_records=heartbeats, **kwargs,
    )
    assert report == build_diagnosis(
        list(reversed([*observations, *cursor_obs])), list(reversed(progress_records)),
        heartbeat_records=list(reversed(heartbeats)), **kwargs,
    )
    plain = build_diagnosis([*observations, *cursor_obs], progress_records, **kwargs)
    assert {name: replace(r, observed_starts=None) for name, r in report.runners.items()} == plain.runners
    assert (report.reconciliation, report.recovery_replays) == (plain.reconciliation, plain.recovery_replays)
    text = render_text(report)
    assert [line for line in text.splitlines() if line.startswith("    observed: ")] == [
        "    observed: attempt=1 offer=omitted channel=valid first_seen_at=2026-12-14T00:00:50Z "
        "execution=uncertain class=unknown last_evidence_at=unknown",
        "    observed: attempt=1 offer=unknown channel=unavailable first_seen_at=none "
        "execution=unavailable class=unknown last_evidence_at=unknown",
    ]
    rendered = text + json.dumps(report_to_dict(report))
    for canary in (run_canary, lane_canary, "run-foreign-6722", "brief-size", str(tmp_path)):
        assert canary not in rendered


def test_gemini_trial_timeout_splits_before_and_after_checkpoint():
    claude = [
        *_launched("claude-a", 0, "reported", end=200, runner="claude-cloud"),
        *_launched("claude-b", 40, "timed-out", "no-result-in-time", end=341, runner="claude-cloud"),
    ]
    claude_progress = [
        _progress_record("claude-a", runner="claude-cloud", milestones={"RUNNER_ACCEPTED": 1, "CHECKPOINT": 90}),
        _progress_record("claude-b", runner="claude-cloud", milestones={"RUNNER_ACCEPTED": 41}),
    ]
    trial = {
        "gemini-accepted": ({"RUNNER_ACCEPTED": 101}, "available"),
        "gemini-checkpoint": ({"RUNNER_ACCEPTED": 131, "CHECKPOINT": 190}, "available"),
        "gemini-unobserved": ({"RUNNER_ACCEPTED": 161}, "unavailable"),
    }
    gemini = [
        row for n, lane in enumerate(trial)
        for row in _launched(
            lane, 100 + 30 * n, "timed-out", "no-result-in-time", end=401 + 30 * n, runner="gemini-trial",
        )
    ]
    gemini_progress = [
        _progress_record(lane, runner="gemini-trial", milestones=milestones, observer=observer)
        for lane, (milestones, observer) in trial.items()
    ]

    def report(rows, progress):
        return build_diagnosis(
            rows, progress, repo=REPO, since=SINCE, until=UNTIL, launch_spacing_seconds=30, pool_breakdown=True,
        )

    mixed = report([*claude, *gemini], [*claude_progress, *gemini_progress])
    legacy = report(claude, claude_progress)

    assert mixed.runners["gemini-trial"].stage_counts == {
        "accepted-without-checkpoint": 1, "checkpoint-without-bundle": 1, "accepted-observer-unavailable": 1,
    }
    assert mixed.runners["gemini-trial"].attempt_outcomes == {"no-result": 3}
    rendered = render_text(mixed)
    as_dict = report_to_dict(mixed)
    for stage in ("accepted-without-checkpoint", "checkpoint-without-bundle", "accepted-observer-unavailable"):
        assert stage in rendered
        assert as_dict["runners"]["gemini-trial"]["stage_counts"][stage] == 1
    assert as_dict["runners"]["claude-cloud"] == report_to_dict(legacy)["runners"]["claude-cloud"]
    for section in ("launch_spacing", "pool_breakdown"):
        assert as_dict[section]["providers"] == report_to_dict(legacy)[section]["providers"]
        assert sorted(as_dict[section]["providers"]) == ["claude-cloud"]
