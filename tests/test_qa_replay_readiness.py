from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from lib import telemetry
from lib.qa_lane_progress import Attempt, ProgressRecorder
from lib.qa_storage import StorageError, lane_prefix
from lib.queue import QA_RECIPIENT
from scripts import qa_replay_readiness as readiness
from tests.qa_support import REPO
from tests.test_dashboard_http import (
    END,
    MAX_TOKEN,
    Client,
    FakeGitHub,
    _direct_env,
    _frames,
    actions_site,
    fake_github,
    serve_actions,
    server_module,
    site,
)
from tests.test_qa_cloud import Lab, replay_root
from tests.test_qa_cloud_checkpoints import note, png

__all__ = ["actions_site", "fake_github", "replay_root", "serve_actions", "site"]


def _create_db(db_path: Path, rows: list[tuple[str, str, str, str, str]]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS job_telemetry (
                job_id TEXT PRIMARY KEY,
                bot TEXT NOT NULL,
                harness TEXT NOT NULL,
                repo TEXT NOT NULL,
                replay_dir TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO job_telemetry (job_id, bot, harness, repo, replay_dir) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _write_stream(
    root: Path,
    lane_id: str,
    records: list[dict[str, object]],
    *,
    bot: str = QA_RECIPIENT,
    filename: str = "stream.jsonl",
) -> Path:
    lane_dir = root / bot / lane_id
    lane_dir.mkdir(parents=True, exist_ok=True)
    stream = lane_dir / filename
    stream.write_text(
        "".join(json.dumps(rec) + "\n" for rec in records),
        encoding="utf-8",
    )
    return lane_dir


@pytest.mark.parametrize(
    ("name", "caps", "expected"),
    [
        (
            "unset-worker",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="unset"),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, evidence_dir="set", signin=True
                ),
                roots_match=None,
            ),
            {
                "claude-cloud": ("unset", "worker-collection", "ok", "ok", "unset", "unset", "available"),
                "cursor-cloud": ("unset", "worker-collection", "ok", "ok", "unset", "unset", "available"),
            },
        ),
        (
            "refused-worker-root",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set", refused=True),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, evidence_dir="unset", signin=True
                ),
                roots_match=None,
            ),
            {
                "claude-cloud": ("refused", "publication-root", "ok", "unset", "refused", "refused", "available"),
                "cursor-cloud": ("refused", "publication-root", "ok", "unset", "refused", "refused", "available"),
            },
        ),
        (
            "service-default-progress-only",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set", progress_only=True),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=False, evidence_dir="unset", signin=True
                ),
                roots_match=None,
            ),
            {
                "claude-cloud": (
                    "progress-only", "worker-collection", "ok", "unset", "progress-only", "unset", "available"
                ),
                "cursor-cloud": (
                    "progress-only", "worker-collection", "ok", "unset", "progress-only", "unset", "available"
                ),
            },
        ),
        (
            "dashboard-pinned-to-progress-only-root-never-proven",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set", progress_only=True),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, replay_progress_only=True, evidence_dir="set", signin=True
                ),
                roots_match=True,
                observations={
                    "claude-cloud": readiness.ProviderObservation(lanes_seen=2, readable_scenario_lanes=2),
                    "cursor-cloud": readiness.ProviderObservation(lanes_seen=1, readable_scenario_lanes=1),
                },
            ),
            {
                "claude-cloud": (
                    "progress-only", "worker-collection", "ok", "ok", "progress-only", "progress-only", "available"
                ),
                "cursor-cloud": (
                    "progress-only", "worker-collection", "ok", "ok", "progress-only", "progress-only", "available"
                ),
            },
        ),
        (
            "dashboard-pin-is-diagnostic-store",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set"),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, replay_progress_only=True, evidence_dir="unset", signin=True
                ),
                roots_match=False,
            ),
            {
                "claude-cloud": ("progress-only", "dashboard-pin", "ok", "unset", "ok", "progress-only", "available"),
                "cursor-cloud": ("progress-only", "dashboard-pin", "ok", "unset", "ok", "progress-only", "available"),
            },
        ),
        (
            "snapshot-mode-no-direct",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set"),
                dashboard=readiness.DashboardCapabilities(
                    direct=False, replay_pinned=True, evidence_dir="unset", signin=True
                ),
                roots_match=True,
            ),
            {
                "claude-cloud": ("unset", "dashboard-pin", "unset", "unset", "ok", "unset", "available"),
                "cursor-cloud": ("unset", "dashboard-pin", "unset", "unset", "ok", "unset", "available"),
            },
        ),
        (
            "evidence-without-direct-refused",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set"),
                dashboard=readiness.DashboardCapabilities(
                    direct=False, replay_pinned=False, evidence_dir="set", signin=True
                ),
                roots_match=None,
            ),
            {
                "claude-cloud": ("unset", "dashboard-pin", "unset", "refused", "ok", "unset", "available"),
                "cursor-cloud": ("unset", "dashboard-pin", "unset", "refused", "ok", "unset", "available"),
            },
        ),
        (
            "dashboard-replay-refused",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set"),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, replay_refused=True, evidence_dir="unset", signin=True
                ),
                roots_match=None,
            ),
            {
                "claude-cloud": ("refused", "dashboard-pin", "ok", "unset", "ok", "refused", "available"),
                "cursor-cloud": ("refused", "dashboard-pin", "ok", "unset", "ok", "refused", "available"),
            },
        ),
        (
            "root-mismatch",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set"),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, evidence_dir="set", signin=True
                ),
                roots_match=False,
            ),
            {
                "claude-cloud": ("root-mismatch", "publication-root", "ok", "ok", "ok", "root-mismatch", "available"),
                "cursor-cloud": ("root-mismatch", "publication-root", "ok", "ok", "ok", "root-mismatch", "available"),
            },
        ),
        (
            "matched-roots-not-yet-observed",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set"),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, evidence_dir="set", signin=True
                ),
                roots_match=True,
                observations={
                    "claude-cloud": readiness.ProviderObservation(lanes_seen=0, readable_scenario_lanes=0),
                    "cursor-cloud": readiness.ProviderObservation(
                        lanes_seen=0, readable_scenario_lanes=0, observer_unavailable_records=2
                    ),
                },
            ),
            {
                "claude-cloud": (
                    "not-yet-observed", "observed-lane", "ok", "ok", "ok", "not-yet-observed", "available"
                ),
                "cursor-cloud": (
                    "not-yet-observed",
                    "observed-lane",
                    "ok",
                    "ok",
                    "ok",
                    "not-yet-observed",
                    "missing-measurement",
                ),
            },
        ),
        (
            "observed-without-signin",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set"),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, evidence_dir="set", signin=False
                ),
                roots_match=True,
                observations={
                    "claude-cloud": readiness.ProviderObservation(lanes_seen=1, readable_scenario_lanes=1),
                    "cursor-cloud": readiness.ProviderObservation(lanes_seen=1, readable_scenario_lanes=1),
                },
            ),
            {
                "claude-cloud": (
                    "unset", "authorized-read", "unauthorized", "ok", "ok", "unauthorized", "available"
                ),
                "cursor-cloud": (
                    "unset", "authorized-read", "unauthorized", "ok", "ok", "unauthorized", "available"
                ),
            },
        ),
        (
            "single-provider-proven",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set"),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, evidence_dir="unset", signin=True
                ),
                roots_match=True,
                observations={
                    "claude-cloud": readiness.ProviderObservation(lanes_seen=1, readable_scenario_lanes=1),
                    "cursor-cloud": readiness.ProviderObservation(lanes_seen=0, readable_scenario_lanes=0),
                },
            ),
            {
                "claude-cloud": ("proven", None, "ok", "unset", "ok", "ok", "available"),
                "cursor-cloud": (
                    "not-yet-observed", "observed-lane", "ok", "unset", "ok", "not-yet-observed", "available"
                ),
            },
        ),
        (
            "both-proven",
            readiness.Capabilities(
                worker=readiness.WorkerCapabilities(replay_root="set"),
                dashboard=readiness.DashboardCapabilities(
                    direct=True, replay_pinned=True, evidence_dir="set", signin=True
                ),
                roots_match=True,
                observations={
                    "claude-cloud": readiness.ProviderObservation(lanes_seen=1, readable_scenario_lanes=1),
                    "cursor-cloud": readiness.ProviderObservation(lanes_seen=2, readable_scenario_lanes=1),
                },
            ),
            {
                "claude-cloud": ("proven", None, "ok", "ok", "ok", "ok", "available"),
                "cursor-cloud": ("proven", None, "ok", "ok", "ok", "ok", "available"),
            },
        ),
    ],
)
def test_states_per_provider(
    name: str,
    caps: readiness.Capabilities,
    expected: dict[str, tuple[str, str | None, str, str, str, str, str]],
) -> None:
    rows = readiness.assess(caps)
    assert tuple(rows.keys()) == readiness.PROVIDERS
    for provider, exp in expected.items():
        row = rows[provider]
        assert (
            row.state,
            row.first_missing,
            row.detail,
            row.evidence,
            row.collection,
            row.replay,
            row.measurement,
        ) == exp, f"{name}:{provider}"


@pytest.mark.parametrize(("provider", "other"), [("claude-cloud", "cursor-cloud"), ("cursor-cloud", "claude-cloud")])
@pytest.mark.parametrize(
    ("worker", "roots_match", "state", "first_missing"),
    [
        (readiness.WorkerCapabilities(), None, "unset", "worker-collection"),
        (readiness.WorkerCapabilities("set", refused=True), None, "refused", "publication-root"),
        (readiness.WorkerCapabilities("set", progress_only=True), True, "progress-only", "worker-collection"),
        (readiness.WorkerCapabilities("set"), False, "root-mismatch", "publication-root"),
        (readiness.WorkerCapabilities("set"), True, "not-yet-observed", "observed-lane"),
    ],
)
def test_unavailable_observer_across_roots(
    provider: str,
    other: str,
    worker: readiness.WorkerCapabilities,
    roots_match: bool | None,
    state: str,
    first_missing: str,
) -> None:
    caps = readiness.Capabilities(
        worker=worker,
        dashboard=readiness.DashboardCapabilities(direct=True, replay_pinned=True, signin=True, evidence_dir="set"),
        roots_match=roots_match,
        observations={
            provider: readiness.ProviderObservation(lanes_seen=1, observer_unavailable_records=1),
            other: readiness.ProviderObservation(lanes_seen=1),
        },
    )
    rows = readiness.assess(caps)
    empty = rows[other]
    assert (empty.state, empty.first_missing, empty.measurement) == (state, first_missing, "available")
    assert rows[provider] == replace(
        empty, provider=provider, measurement="missing-measurement", observer_unavailable_records=1
    )
    report = readiness.report_to_dict(caps, rows)
    assert report["providers"][provider]["measurement"] == "missing-measurement"
    assert report["providers"][other]["measurement"] == "available"
    text = readiness.render_text(caps, rows)
    assert f"{provider}: state={state} (missing measurement)" in text
    assert text.count("(missing measurement)") == 1


def test_zero_observations_have_no_reported_gap() -> None:
    caps = readiness.Capabilities()
    rows = readiness.assess(caps)
    for row in rows.values():
        assert row.measurement == "available"
        assert (row.lanes_seen, row.readable_scenario_lanes, row.observer_unavailable_records) == (0, 0, 0)
    assert "measurement" not in readiness.render_text(caps, rows)


@pytest.mark.parametrize("signin", [True, False])
def test_partial_measurement_preserves_replay_proof(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], signin: bool
) -> None:
    path = tmp_path / "caps.json"
    payload = {
        "worker": {"replay_root": "set"},
        "dashboard": {"direct": True, "replay_pinned": True, "signin": signin},
        "roots_match": True,
        "observations": {
            provider: {"lanes_seen": 1, "readable_scenario_lanes": 1, "observer_unavailable_records": 2}
            for provider in readiness.PROVIDERS
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    args = ["--capabilities", str(path)]
    expected_exit = 0 if signin else 1
    assert readiness.main([*args, "--format", "json"]) == expected_exit
    report = json.loads(capsys.readouterr().out)
    assert report["all_proven"] is signin
    assert readiness.main(args) == expected_exit
    text = capsys.readouterr().out
    expected = ("proven", None, "ok") if signin else ("unset", "authorized-read", "unauthorized")
    for provider in readiness.PROVIDERS:
        row = report["providers"][provider]
        assert (row["state"], row["first_missing"], row["replay"]) == expected
        assert row["detail"] == ("ok" if signin else "unauthorized")
        assert row["evidence"] == "unset"
        assert row["measurement"] == "partial-measurement"
        assert (row["lanes_seen"], row["readable_scenario_lanes"], row["observer_unavailable_records"]) == (1, 1, 2)
        assert f"{provider}: state={row['state']} (partial measurement)" in text


@pytest.mark.parametrize("bad_kind", ["relative", "dotdot", "home", "home-parent", "holds-state"])
def test_host_check_refused_worker_roots(tmp_path: Path, bad_kind: str) -> None:
    home = tmp_path / "home" / "bot"
    home.mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    dash_root = tmp_path / "dash-replay"
    dash_root.mkdir()

    roots = {
        "relative": "relative/replay",
        "dotdot": f"{tmp_path}/a/../b",
        "home": str(home),
        "home-parent": str(home.parent),
        "holds-state": str(tmp_path),
    }
    env = {
        "HOME": str(home),
        "ORCH_STATE_DIR": str(state_dir),
        "ORCH_REPLAY_ROOT": roots[bad_kind],
        "DASHBOARD_REPLAY_ROOT": str(dash_root),
        "DASHBOARD_DIRECT": "1",
        "DASHBOARD_SIGNIN": "1",
    }
    caps = readiness.collect_host_capabilities(env=env)
    rows = readiness.assess(caps)
    for provider in readiness.PROVIDERS:
        assert rows[provider].state == "refused"
        assert rows[provider].collection == "refused"
        assert rows[provider].first_missing == "publication-root"


@pytest.mark.parametrize("mode", ["service-default", "remote"])
def test_model_private_worker_without_local_directory(
    tmp_path: Path, mode: str, capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    root = str(tmp_path / "remote" / "qa-replay")
    args = ["--service-default"] if mode == "service-default" else [
        "--worker-replay-root", root, "--worker-progress-root", root,
    ]
    assert readiness.main(["--state-dir", str(state), *args], env={}) == 1
    output = capsys.readouterr().out
    assert output.count("state=progress-only") == 2
    assert output.count("collection=progress-only") == 2
    assert output.count("first_missing=worker-collection") == 2
    assert not (state / "qa-replay").exists() and not Path(root).exists()


@pytest.mark.parametrize("case", ["missing", "writable-parent", "writable-qa", "symlink-qa"])
def test_host_check_refuses_unavailable_private_root(replay_root: Path, case: str) -> None:
    root = replay_root / "missing" if case == "missing" else replay_root
    if case == "writable-parent":
        replay_root.parent.chmod(0o777)
    elif case == "writable-qa":
        (root / "qa").chmod(0o770)
    elif case == "symlink-qa":
        (root / "qa").rmdir()
        (root / "qa").symlink_to(root.parent)
    env = {"ORCH_REPLAY_ROOT": str(root), "ORCH_QA_PROGRESS_ROOT": str(root)}
    rows = readiness.assess(readiness.collect_host_capabilities(env=env))
    for provider in readiness.PROVIDERS:
        assert rows[provider].collection == "refused"
        assert rows[provider].replay == "unset"
    assert list(replay_root.rglob("*")) == [replay_root / "qa"]


def test_host_check_distinguishes_progress_only_and_diagnostic_pin(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state_dir.chmod(0o775)
    progress_root = state_dir / "qa-replay"
    progress_root.mkdir(mode=0o750)
    (progress_root / "qa").mkdir(mode=0o750)

    db = state_dir / "orch.db"
    lane_dir = _write_stream(
        progress_root,
        "lane-claude-1",
        [{"seq": 1, "ts": 100.0, "kind": "scenario", "id": "s-1", "phase": "end"}],
    )
    _create_db(db, [("lane-claude-1", QA_RECIPIENT, "claude-cloud", "o/r", str(lane_dir))])

    env_default = {
        "HOME": str(home),
        "ORCH_STATE_DIR": str(state_dir),
        "DASHBOARD_DB_PATH": str(db),
        "DASHBOARD_SIGNIN": "1",
    }
    rows_default = readiness.assess(readiness.collect_host_capabilities(env=env_default))
    for provider in readiness.PROVIDERS:
        assert rows_default[provider].state == "progress-only"
        assert rows_default[provider].collection == "progress-only"
        assert rows_default[provider].replay == "unset"

    env_pinned = {
        **env_default,
        "ORCH_REPLAY_ROOT": str(progress_root),
        "ORCH_QA_PROGRESS_ROOT": str(progress_root),
        "DASHBOARD_REPLAY_ROOT": str(progress_root),
    }
    rows_pinned = readiness.assess(readiness.collect_host_capabilities(env=env_pinned))
    for provider in readiness.PROVIDERS:
        assert rows_pinned[provider].state == "progress-only"
        assert rows_pinned[provider].collection == "progress-only"
        assert rows_pinned[provider].replay == "progress-only"


def test_host_check_observation_boundaries(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    root = tmp_path / "replay"
    root.mkdir()
    other_root = tmp_path / "other-replay"
    other_root.mkdir()
    db = state_dir / "orch.db"

    ordinary_dir = _write_stream(
        root, "job-1", [{"seq": 1, "ts": 1.0, "kind": "scenario", "id": "s-1", "phase": "end"}], bot="claude-bot"
    )
    no_scenario_dir = _write_stream(
        root, "lane-no-scenario", [{"seq": 1, "ts": 1.0, "kind": "assistant", "text": "hello"}]
    )
    wrong_root_dir = _write_stream(
        other_root, "lane-wrong-root", [{"seq": 1, "ts": 1.0, "kind": "scenario", "id": "s-1", "phase": "end"}]
    )
    unreadable_dir = _write_stream(
        root, "lane-unreadable", [{"seq": 1, "ts": 1.0, "kind": "scenario", "id": "s-1", "phase": "end"}]
    )
    cursor_dir = _write_stream(
        root,
        "lane-cursor-ok",
        [{"seq": 1, "ts": 2.0, "kind": "scenario", "id": "s-1", "phase": "end"}],
        filename="stream.jsonl.1",
    )

    _create_db(
        db,
        [
            ("job-1", "claude-bot", "claude-cloud", "o/r", str(ordinary_dir)),
            ("lane-no-scenario", QA_RECIPIENT, "claude-cloud", "o/r", str(no_scenario_dir)),
            ("lane-wrong-root", QA_RECIPIENT, "claude-cloud", "o/r", str(wrong_root_dir)),
            ("lane-unreadable", QA_RECIPIENT, "claude-cloud", "o/r", str(unreadable_dir)),
            ("lane-cursor-ok", QA_RECIPIENT, "cursor-cloud", "o/r", str(cursor_dir)),
        ],
    )

    recorder = ProgressRecorder(state_dir / "qa-progress")
    recorder.mark_unavailable(
        Attempt(lane_id="lane-unreadable", run_id="run-1", attempt=1, runner="claude-cloud"),
        launch_called_at=1.0,
        started_at=2.0,
        agent_id="agent-1",
    )

    unreadable_dir.chmod(0o000)
    try:
        env = {
            "HOME": str(home),
            "ORCH_STATE_DIR": str(state_dir),
            "ORCH_REPLAY_ROOT": str(root),
            "DASHBOARD_DB_PATH": str(db),
            "DASHBOARD_REPLAY_ROOT": str(root),
            "DASHBOARD_SIGNIN": "1",
        }
        caps = readiness.collect_host_capabilities(env=env)
        rows = readiness.assess(caps)
        assert rows["claude-cloud"].state == "not-yet-observed"
        assert rows["claude-cloud"].measurement == "missing-measurement"
        assert rows["claude-cloud"].readable_scenario_lanes == 0
        assert rows["claude-cloud"].observer_unavailable_records == 1
        assert "not-yet-observed (missing measurement)" in readiness.render_text(caps, rows)

        assert rows["cursor-cloud"].state == "proven"
        assert rows["cursor-cloud"].replay == "ok"
        assert rows["cursor-cloud"].first_missing is None
        assert rows["cursor-cloud"].readable_scenario_lanes == 1
    finally:
        unreadable_dir.chmod(0o755)


def test_output_has_no_private_data(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    canaries = {
        "worker_path": "canary-worker-root-seg-991",
        "dash_path": "canary-dash-root-seg-992",
        "state_path": "canary-state-dir-seg-993",
        "evidence_path": "canary-evidence-dir-seg-994",
        "lane_id": "canary-lane-id-995",
        "run_id": "canary-run-id-996",
        "agent_id": "canary-agent-id-997",
        "agent_url": "https://private.example.internal/agents/canary-url-998",
        "raw_event": "canary-raw-event-secret-text-999",
        "login": "canary-approver-login-1000",
        "client_id": "canary-github-client-1001",
        "client_ip": "100.64.99.201",
        "cap_extra": "canary-capability-extra-1002",
        "bad_enum": "canary-bad-enum-value-1003",
    }

    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / canaries["state_path"]
    state_dir.mkdir()
    replay_root = tmp_path / canaries["worker_path"]
    replay_root.mkdir()
    evidence_dir = tmp_path / canaries["evidence_path"]
    evidence_dir.mkdir()
    db = state_dir / "orch.db"

    lane_dir = _write_stream(
        replay_root,
        canaries["lane_id"],
        [
            {"seq": 1, "ts": 10.0, "kind": "assistant", "text": f"{canaries['raw_event']} {canaries['agent_url']}"},
            {"seq": 2, "ts": 11.0, "kind": "scenario", "id": "s-1", "phase": "end"},
        ],
    )
    _create_db(db, [(canaries["lane_id"], QA_RECIPIENT, "claude-cloud", "owner/private-repo", str(lane_dir))])

    recorder = ProgressRecorder(state_dir / "qa-progress")
    recorder.mark_unavailable(
        Attempt(lane_id=canaries["lane_id"], run_id=canaries["run_id"], attempt=1, runner="cursor-cloud"),
        launch_called_at=1.0,
        started_at=2.0,
        agent_id=canaries["agent_id"],
    )

    host_env = {
        "HOME": str(home),
        "ORCH_STATE_DIR": str(state_dir),
        "ORCH_REPLAY_ROOT": str(replay_root),
        "DASHBOARD_DB_PATH": str(db),
        "DASHBOARD_REPLAY_ROOT": str(replay_root),
        "DASHBOARD_QA_EVIDENCE_DIR": str(evidence_dir),
        "DASHBOARD_GITHUB_CLIENT_ID": canaries["client_id"],
        "DASHBOARD_APPROVER": canaries["login"],
        "DASHBOARD_ACTION_CLIENTS": canaries["client_ip"],
    }

    for fmt in ("text", "json"):
        rc = readiness.main(["--format", fmt], env=host_env)
        assert rc == 1
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        for key, token in canaries.items():
            assert token not in combined, f"leaked {key} in host {fmt} output"

    dash_other = tmp_path / canaries["dash_path"]
    dash_other.mkdir()
    mismatch_env = {**host_env, "DASHBOARD_REPLAY_ROOT": str(dash_other)}
    for fmt in ("text", "json"):
        rc = readiness.main(["--format", fmt], env=mismatch_env)
        assert rc == 1
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        for key, token in canaries.items():
            assert token not in combined, f"leaked {key} in mismatch {fmt} output"

    cap_file = tmp_path / "caps.json"
    cap_file.write_text(
        json.dumps(
            {
                "worker": {"replay_root": "set", "refused": False, "progress_only": False, "path": str(replay_root)},
                "dashboard": {
                    "direct": True,
                    "replay_pinned": True,
                    "evidence_dir": "set",
                    "signin": True,
                    "login": canaries["login"],
                    "agent_url": canaries["agent_url"],
                },
                "roots_match": True,
                "lane_id": canaries["lane_id"],
                "run_id": canaries["run_id"],
                "agent_id": canaries["agent_id"],
                "extra": canaries["cap_extra"],
                "observations": {
                    "claude-cloud": {
                        "lanes_seen": 1,
                        "readable_scenario_lanes": 1,
                        "lane_id": canaries["lane_id"],
                    },
                    canaries["agent_id"]: {"lanes_seen": 5, "readable_scenario_lanes": 5},
                },
            }
        ),
        encoding="utf-8",
    )
    for fmt in ("text", "json"):
        rc = readiness.main(["--capabilities", str(cap_file), "--format", fmt], env={})
        assert rc == 1
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        for key, token in canaries.items():
            assert token not in combined, f"leaked {key} in capabilities {fmt} output"

    bad_cap_file = tmp_path / "bad_caps.json"
    bad_cap_file.write_text(
        json.dumps({"worker": {"replay_root": canaries["bad_enum"]}, "dashboard": {}}),
        encoding="utf-8",
    )
    rc = readiness.main(["--capabilities", str(bad_cap_file)], env={})
    assert rc == 2
    captured = capsys.readouterr()
    assert canaries["bad_enum"] not in (captured.out + captured.err)


@pytest.mark.parametrize(
    "scenario",
    ["unset", "refused", "progress-only", "root-mismatch", "not-yet-observed", "missing-measurement", "proven"],
)
def test_capabilities_file_matches_host_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], scenario: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    root_a = tmp_path / "replay-a"
    root_a.mkdir()
    root_b = tmp_path / "replay-b"
    root_b.mkdir()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    db = state_dir / "orch.db"
    _create_db(db, [])

    env: dict[str, str] = {
        "HOME": str(home),
        "ORCH_STATE_DIR": str(state_dir),
        "DASHBOARD_DB_PATH": str(db),
        "DASHBOARD_QA_EVIDENCE_DIR": str(evidence),
        "DASHBOARD_SIGNIN": "1",
    }
    cap_payload: dict[str, object]

    if scenario == "unset":
        env["DASHBOARD_REPLAY_ROOT"] = str(root_a)
        cap_payload = {
            "worker": {"replay_root": "unset", "refused": False, "progress_only": False},
            "dashboard": {"direct": True, "replay_pinned": True, "evidence_dir": "set", "signin": True},
            "roots_match": None,
        }
    elif scenario == "refused":
        env["ORCH_REPLAY_ROOT"] = str(home)
        env["DASHBOARD_REPLAY_ROOT"] = str(root_a)
        cap_payload = {
            "worker": {"replay_root": "set", "refused": True, "progress_only": False},
            "dashboard": {"direct": True, "replay_pinned": True, "evidence_dir": "set", "signin": True},
            "roots_match": None,
        }
    elif scenario == "progress-only":
        prog = state_dir / "qa-replay"
        prog.mkdir(mode=0o750)
        (prog / "qa").mkdir(mode=0o750)
        env["ORCH_REPLAY_ROOT"] = str(prog)
        env["ORCH_QA_PROGRESS_ROOT"] = str(prog)
        cap_payload = {
            "worker": {"replay_root": "set", "refused": False, "progress_only": True},
            "dashboard": {"direct": True, "replay_pinned": False, "evidence_dir": "set", "signin": True},
            "roots_match": None,
        }
    elif scenario == "root-mismatch":
        env["ORCH_REPLAY_ROOT"] = str(root_a)
        env["DASHBOARD_REPLAY_ROOT"] = str(root_b)
        cap_payload = {
            "worker": {"replay_root": "set", "refused": False, "progress_only": False},
            "dashboard": {"direct": True, "replay_pinned": True, "evidence_dir": "set", "signin": True},
            "roots_match": False,
        }
    elif scenario == "not-yet-observed":
        env["ORCH_REPLAY_ROOT"] = str(root_a)
        env["DASHBOARD_REPLAY_ROOT"] = str(root_a)
        cap_payload = {
            "worker": {"replay_root": "set", "refused": False, "progress_only": False},
            "dashboard": {"direct": True, "replay_pinned": True, "evidence_dir": "set", "signin": True},
            "roots_match": True,
        }
    elif scenario == "missing-measurement":
        env["ORCH_REPLAY_ROOT"] = str(root_a)
        env["DASHBOARD_REPLAY_ROOT"] = str(root_a)
        ProgressRecorder(state_dir / "qa-progress").mark_unavailable(
            Attempt(lane_id="lane-x", run_id="run-x", attempt=1, runner="claude-cloud"),
            launch_called_at=1.0,
            started_at=2.0,
            agent_id="a-1",
        )
        cap_payload = {
            "worker": {"replay_root": "set", "refused": False, "progress_only": False},
            "dashboard": {"direct": True, "replay_pinned": True, "evidence_dir": "set", "signin": True},
            "roots_match": True,
            "observations": {"claude-cloud": {"observer_unavailable_records": 1}},
        }
    else:
        assert scenario == "proven"
        env["ORCH_REPLAY_ROOT"] = str(root_a)
        env["DASHBOARD_REPLAY_ROOT"] = str(root_a)
        c_dir = _write_stream(root_a, "lane-c", [{"seq": 1, "ts": 1.0, "kind": "scenario", "id": "s-1", "phase": "end"}])
        u_dir = _write_stream(root_a, "lane-u", [{"seq": 1, "ts": 1.0, "kind": "scenario", "id": "s-1", "phase": "end"}])
        _create_db(
            db,
            [
                ("lane-c", QA_RECIPIENT, "claude-cloud", "o/r", str(c_dir)),
                ("lane-u", QA_RECIPIENT, "cursor-cloud", "o/r", str(u_dir)),
            ],
        )
        cap_payload = {
            "worker": {"replay_root": "set", "refused": False, "progress_only": False},
            "dashboard": {"direct": True, "replay_pinned": True, "evidence_dir": "set", "signin": True},
            "roots_match": True,
            "observations": {
                "claude-cloud": {"lanes_seen": 1, "readable_scenario_lanes": 1},
                "cursor-cloud": {"lanes_seen": 1, "readable_scenario_lanes": 1},
            },
        }

    cap_file = tmp_path / f"{scenario}.json"
    cap_file.write_text(json.dumps(cap_payload), encoding="utf-8")

    for fmt in ("json", "text"):
        rc_host = readiness.main(["--format", fmt], env=env)
        host_out = capsys.readouterr()
        rc_cap = readiness.main(["--capabilities", str(cap_file), "--format", fmt], env={})
        cap_out = capsys.readouterr()
        assert rc_host == rc_cap
        assert host_out.out == cap_out.out
        assert host_out.err == ""
        assert cap_out.err == ""
    assert (rc_host == 0) == (scenario == "proven")


def test_docs_cover_every_state_and_missing_link() -> None:
    guide = Path(__file__).resolve().parents[1] / "docs/architecture/qa.md"
    section = guide.read_text(encoding="utf-8").partition("## Worker to dashboard replay readiness\n")[2]
    section = section.partition("\n## ")[0]
    assert section, "Missing replay readiness guide"
    for value in (*readiness.STATES, *readiness.FIRST_MISSING_LINKS):
        assert f"`{value}`" in section


def test_host_check_is_offline_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    root = tmp_path / "replay"
    root.mkdir()
    db = state_dir / "orch.db"

    c_dir = _write_stream(root, "lane-c", [{"seq": 1, "ts": 1.0, "kind": "scenario", "id": "s-1", "phase": "end"}])
    u_dir = _write_stream(root, "lane-u", [{"seq": 1, "ts": 1.0, "kind": "scenario", "id": "s-1", "phase": "end"}])
    _create_db(
        db,
        [
            ("lane-c", QA_RECIPIENT, "claude-cloud", "o/r", str(c_dir)),
            ("lane-u", QA_RECIPIENT, "cursor-cloud", "o/r", str(u_dir)),
        ],
    )
    (state_dir / "qa-replay").mkdir(mode=0o750)
    (state_dir / "qa-replay" / "qa").mkdir(mode=0o750)

    def snapshot() -> dict[Path, tuple[int, bytes | None]]:
        return {
            p: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None)
            for p in tmp_path.rglob("*")
        }

    def no_network(*args, **kwargs):
        raise AssertionError("network call attempted during offline check")

    monkeypatch.setattr(socket, "socket", no_network)
    os.chmod(db, 0o444)
    try:
        before = snapshot()
        env = {
            "HOME": str(home),
            "ORCH_STATE_DIR": str(state_dir),
            "DASHBOARD_DB_PATH": str(db),
            "DASHBOARD_REPLAY_ROOT": str(root),
            "DASHBOARD_SIGNIN": "1",
        }
        assert readiness.main([], env=env) == 1
        default = capsys.readouterr().out
        assert default.count("collection=progress-only") == 2
        assert default.count("first_missing=worker-collection") == 2
        assert snapshot() == before

        rc = readiness.main(["--format", "json"], env={**env, "ORCH_REPLAY_ROOT": str(root)})
        out = capsys.readouterr().out
        assert rc == 0
        payload = json.loads(out)
        assert payload["all_proven"] is True

        assert snapshot() == before
    finally:
        os.chmod(db, 0o644)


def test_cli_rejects_mixed_capabilities_and_host_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cap_file = tmp_path / "caps.json"
    cap_file.write_text(json.dumps({"worker": {}, "dashboard": {}}), encoding="utf-8")
    for flag in ("--dashboard-direct", "--no-dashboard-direct", "--service-default"):
        rc = readiness.main(["--capabilities", str(cap_file), flag], env={})
        assert rc == 2
        assert capsys.readouterr().err


def test_host_check_refuses_symlink_or_unreadable_dashboard_root_and_symlink_stream(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    real_root = tmp_path / "real-replay"
    real_root.mkdir()
    link_root = tmp_path / "link-replay"
    link_root.symlink_to(real_root)

    env_link = {
        "HOME": str(home),
        "ORCH_STATE_DIR": str(state_dir),
        "ORCH_REPLAY_ROOT": str(real_root),
        "DASHBOARD_REPLAY_ROOT": str(link_root),
        "DASHBOARD_DIRECT": "1",
        "DASHBOARD_SIGNIN": "1",
    }
    rows_link = readiness.assess(readiness.collect_host_capabilities(env=env_link))
    for provider in readiness.PROVIDERS:
        assert rows_link[provider].state == "refused"
        assert rows_link[provider].first_missing == "dashboard-pin"

    env_snap = {**env_link, "DASHBOARD_DIRECT": "0"}
    rows_snap = readiness.assess(readiness.collect_host_capabilities(env=env_snap))
    for provider in readiness.PROVIDERS:
        assert rows_snap[provider].state == "unset"
        assert rows_snap[provider].detail == "unset"
        assert rows_snap[provider].replay == "unset"

    locked_root = tmp_path / "locked-replay"
    locked_root.mkdir()
    locked_root.chmod(0o000)
    try:
        env_locked = {
            "HOME": str(home),
            "ORCH_STATE_DIR": str(state_dir),
            "ORCH_REPLAY_ROOT": str(real_root),
            "DASHBOARD_REPLAY_ROOT": str(locked_root),
            "DASHBOARD_DIRECT": "1",
            "DASHBOARD_SIGNIN": "1",
        }
        rows_locked = readiness.assess(readiness.collect_host_capabilities(env=env_locked))
        for provider in readiness.PROVIDERS:
            assert rows_locked[provider].state == "refused"
            assert rows_locked[provider].first_missing == "dashboard-pin"
    finally:
        locked_root.chmod(0o755)

    outside = tmp_path / "outside.jsonl"
    outside.write_text(json.dumps({"seq": 1, "ts": 1.0, "kind": "scenario", "id": "s-1"}) + "\n", encoding="utf-8")
    lane_dir = real_root / QA_RECIPIENT / "lane-symlink"
    lane_dir.mkdir(parents=True)
    (lane_dir / "stream.jsonl").symlink_to(outside)
    db = state_dir / "orch.db"
    _create_db(db, [("lane-symlink", QA_RECIPIENT, "claude-cloud", "o/r", str(lane_dir))])
    env_ok = {
        "HOME": str(home),
        "ORCH_STATE_DIR": str(state_dir),
        "ORCH_REPLAY_ROOT": str(real_root),
        "DASHBOARD_DB_PATH": str(db),
        "DASHBOARD_REPLAY_ROOT": str(real_root),
        "DASHBOARD_SIGNIN": "1",
    }
    rows_ok = readiness.assess(readiness.collect_host_capabilities(env=env_ok))
    assert rows_ok["claude-cloud"].state == "not-yet-observed"
    assert rows_ok["claude-cloud"].readable_scenario_lanes == 0


def test_corrupt_db_exits_2_without_leaking_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    canary = "canary-corrupt-db-seg-444"
    bad_db = tmp_path / canary / "orch.db"
    bad_db.parent.mkdir()
    bad_db.write_bytes(b"not a sqlite database")
    rc = readiness.main(["--db", str(bad_db)], env={"HOME": str(tmp_path / "home")})
    assert rc == 2
    captured = capsys.readouterr()
    assert canary not in (captured.out + captured.err)


def test_cli_script_runs_directly_from_subprocess(tmp_path: Path) -> None:
    cap_file = tmp_path / "proven.json"
    cap_file.write_text(
        json.dumps(
            {
                "worker": {"replay_root": "set", "refused": False, "progress_only": False},
                "dashboard": {"direct": True, "replay_pinned": True, "evidence_dir": "set", "signin": True},
                "roots_match": True,
                "observations": {
                    "claude-cloud": {"lanes_seen": 1, "readable_scenario_lanes": 1},
                    "cursor-cloud": {"lanes_seen": 1, "readable_scenario_lanes": 1},
                },
            }
        ),
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parent.parent / "scripts" / "qa_replay_readiness.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--capabilities", str(cap_file), "--format", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["all_proven"] is True
    assert payload["providers"]["claude-cloud"]["state"] == "proven"
    assert payload["providers"]["cursor-cloud"]["state"] == "proven"


SCENARIO = {"claude-cloud": "s-1", "cursor-cloud": "s-2"}
OTHER = {"claude-cloud": "cursor-cloud", "cursor-cloud": "claude-cloud"}


class Rehearsal:
    """One real QaWorker running a lane per cloud provider, publishing to a shared replay root."""

    def __init__(self, tmp_path: Path, root: Path) -> None:
        self.root = root
        self.home = tmp_path / "home"
        self.lab = Lab(tmp_path, lanes=1, runners=readiness.PROVIDERS)
        self.db = self.lab.run.queue.path
        make = self.lab.new_worker

        def new_worker():
            worker = make()
            worker.environ = {"HOME": str(self.home), telemetry.REPLAY_ROOT_ENV: str(root)}
            return worker

        self.lab.new_worker = new_worker
        self.lab.worker = new_worker()
        for provider in readiness.PROVIDERS:
            self.lab.enqueue(ids=2, runner=provider)
        self.lab.silent.add((0, 1))
        self.start = self.lab.run.now[0]

    def poll(self, count: int = 1) -> None:
        for _ in range(count):
            self.lab.worker.tick()
            self.lab.worker.stream_activity()
            self.lab.run.now[0] += 30

    def checkpoint(self, provider: str) -> None:
        sid = SCENARIO[provider]
        prefix = lane_prefix(REPO, f"run-784-{provider}", 1) + "live/"
        self.lab.storage.objects[prefix + f"{sid}.json"] = note(sid, f"{provider} checkpoint")
        self.lab.storage.objects[prefix + f"{sid}.png"] = png()

    def finish(self) -> None:
        self.lab.silent.clear()
        self.poll(3)
        assert [lane[3] for lane in self.lab.lanes()] == ["reported", "reported"]

    def lane(self, provider: str) -> str:
        [(lane_id,)] = self.lab.run.rows("SELECT lane_id FROM qa_lanes WHERE runner = ?", provider)
        return lane_id

    def dashboard(self, serve_actions, actions_site: Path, monkeypatch: pytest.MonkeyPatch,
                  pinned: Path | None = None) -> Client:
        monkeypatch.setenv("ORCH_STATE_DIR", str(self.db.parent))
        env = _direct_env(actions_site, self.db, DASHBOARD_REPLAY_ROOT=str(pinned or self.root))
        return serve_actions(direct=server_module.load_config(env, process_user="factory-dash")[3])

    def readiness(self, **env: str) -> dict[str, readiness.ProviderRow]:
        environ = {
            "HOME": str(self.home),
            "ORCH_STATE_DIR": str(self.db.parent),
            "ORCH_REPLAY_ROOT": str(self.root),
            "DASHBOARD_DIRECT": "1",
            "DASHBOARD_REPLAY_ROOT": str(self.root),
            "DASHBOARD_SIGNIN": "1",
            **env,
        }
        return readiness.assess(readiness.collect_host_capabilities(env=environ, db_path=self.db))


def _stream(client: Client, job_id: str) -> tuple[int, list[dict]]:
    status, body = client.raw("GET", f"/api/jobs/{job_id}/stream")
    if status != 200:
        return status, [json.loads(body)]
    frames = _frames(body)
    assert frames[-1] == END
    records = [json.loads(frame["data"]) for frame in frames[:-1]]
    assert [int(frame["id"]) for frame in frames[:-1]] == [record["seq"] for record in records]
    return status, records


def _scenarios(records: list[dict]) -> list[tuple[str, str, str]]:
    return [(r["id"], r["phase"], r["result"]) for r in records if r.get("kind") == "scenario"]


def _signed_in(client: Client, fake_github: FakeGitHub) -> Client:
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    return client


def _states(rows: dict[str, readiness.ProviderRow]) -> dict[str, tuple[str, str | None, str]]:
    return {provider: (row.state, row.first_missing, row.replay) for provider, row in rows.items()}


@pytest.mark.parametrize("provider", readiness.PROVIDERS)
def test_checkpoint_reaches_signed_in_lane(
    tmp_path: Path, replay_root: Path, actions_site: Path, serve_actions, fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    rehearsal = Rehearsal(tmp_path, replay_root)
    rehearsal.checkpoint(provider)
    rehearsal.poll()
    rehearsal.finish()

    client = _signed_in(rehearsal.dashboard(serve_actions, actions_site, monkeypatch), fake_github)
    session = client.session()
    assert (session["direct"], session["replay"], session["qa_detail"]) == (True, True, True)
    status, records = _stream(client, rehearsal.lane(provider))
    assert status == 200
    assert _scenarios(records) == [(SCENARIO[provider], "end", "verified")]
    assert [r["text"] for r in records if r["kind"] == "assistant"] == [f"{provider} checkpoint"]
    assert {r["scenario"] for r in records if r["kind"] in ("browser", "assistant")} == {SCENARIO[provider]}
    assert _stream(client, rehearsal.lane(OTHER[provider])) == (404, [{"error": "not-found"}])

    assert _states(rehearsal.readiness()) == {
        provider: ("proven", None, "ok"),
        OTHER[provider]: ("not-yet-observed", "observed-lane", "not-yet-observed"),
    }


def _proven_rehearsal(tmp_path: Path, root: Path) -> Rehearsal:
    rehearsal = Rehearsal(tmp_path, root)
    for provider in readiness.PROVIDERS:
        rehearsal.checkpoint(provider)
    rehearsal.poll()
    rehearsal.finish()
    return rehearsal


def test_rehearsal_snapshot_mode_serves_no_lane(
    tmp_path: Path, replay_root: Path, serve_actions, fake_github: FakeGitHub,
) -> None:
    rehearsal = _proven_rehearsal(tmp_path, replay_root)
    client = _signed_in(serve_actions(), fake_github)
    session = client.session()
    assert (session["direct"], session["replay"], session["qa_detail"]) == (False, False, False)
    for provider in readiness.PROVIDERS:
        assert _stream(client, rehearsal.lane(provider)) == (404, [{"error": "not-found"}])

    rows = rehearsal.readiness(DASHBOARD_DIRECT="0", DASHBOARD_REPLAY_ROOT="")
    for provider in readiness.PROVIDERS:
        assert (rows[provider].state, rows[provider].first_missing) == ("unset", "dashboard-pin")
        assert (rows[provider].detail, rows[provider].replay) == ("unset", "unset")


@pytest.mark.parametrize("provider", readiness.PROVIDERS)
def test_rehearsal_unreadable_lane_is_not_observed(
    tmp_path: Path, replay_root: Path, actions_site: Path, serve_actions, fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    rehearsal = _proven_rehearsal(tmp_path, replay_root)
    client = _signed_in(rehearsal.dashboard(serve_actions, actions_site, monkeypatch), fake_github)
    lane_dir = replay_root / QA_RECIPIENT / rehearsal.lane(provider)
    lane_dir.chmod(0o000)
    try:
        assert _stream(client, rehearsal.lane(provider)) == (404, [{"error": "not-found"}])
        assert _stream(client, rehearsal.lane(OTHER[provider]))[0] == 200
        assert _states(rehearsal.readiness()) == {
            provider: ("not-yet-observed", "observed-lane", "not-yet-observed"),
            OTHER[provider]: ("proven", None, "ok"),
        }
    finally:
        lane_dir.chmod(0o750)


def test_rehearsal_different_roots_hide_every_lane(
    tmp_path: Path, replay_root: Path, actions_site: Path, serve_actions, fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rehearsal = _proven_rehearsal(tmp_path, replay_root)
    other_root = replay_root.parent / "other-replay"
    other_root.mkdir(mode=0o755)
    client = _signed_in(
        rehearsal.dashboard(serve_actions, actions_site, monkeypatch, pinned=other_root), fake_github
    )
    assert client.session()["replay"] is True
    for provider in readiness.PROVIDERS:
        assert _stream(client, rehearsal.lane(provider)) == (404, [{"error": "not-found"}])

    rows = rehearsal.readiness(DASHBOARD_REPLAY_ROOT=str(other_root))
    for provider in readiness.PROVIDERS:
        assert _states(rows)[provider] == ("root-mismatch", "publication-root", "root-mismatch")


def test_rehearsal_sign_out_closes_the_lane(
    tmp_path: Path, replay_root: Path, actions_site: Path, serve_actions, fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rehearsal = _proven_rehearsal(tmp_path, replay_root)
    client = rehearsal.dashboard(serve_actions, actions_site, monkeypatch)
    lane = rehearsal.lane("claude-cloud")
    assert _stream(client, lane) == (401, [{"error": "no-session"}])
    _signed_in(client, fake_github)
    assert _stream(client, lane)[0] == 200
    assert client.post("/api/signout")[0] == 200
    for provider in readiness.PROVIDERS:
        assert _stream(client, rehearsal.lane(provider)) == (401, [{"error": "no-session"}])

    rows = rehearsal.readiness(DASHBOARD_SIGNIN="0")
    for provider in readiness.PROVIDERS:
        assert _states(rows)[provider] == ("unset", "authorized-read", "unauthorized")


def test_rehearsal_lanes_without_a_checkpoint_have_no_stream(
    tmp_path: Path, replay_root: Path, actions_site: Path, serve_actions, fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rehearsal = Rehearsal(tmp_path, replay_root)
    rehearsal.poll()
    rehearsal.finish()
    client = _signed_in(rehearsal.dashboard(serve_actions, actions_site, monkeypatch), fake_github)
    rows = rehearsal.readiness()
    for provider in readiness.PROVIDERS:
        assert _stream(client, rehearsal.lane(provider)) == (404, [{"error": "not-found"}])
        assert _states(rows)[provider] == ("not-yet-observed", "observed-lane", "not-yet-observed")
        assert (rows[provider].lanes_seen, rows[provider].measurement) == (0, "available")


@pytest.mark.parametrize("fault", ["checkpoint-listing", "replay-write"])
def test_rehearsal_storage_fault_is_never_proof(
    tmp_path: Path, replay_root: Path, actions_site: Path, serve_actions, fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    rehearsal = Rehearsal(tmp_path, replay_root)
    for provider in readiness.PROVIDERS:
        rehearsal.checkpoint(provider)
    if fault == "checkpoint-listing":
        def unavailable(prefix: str) -> list[str]:
            raise StorageError("list qa/: 503")

        rehearsal.lab.storage.list_keys = unavailable
    else:
        (replay_root / QA_RECIPIENT).chmod(0o550)
    try:
        rehearsal.poll(2)
        rehearsal.lab.run.now[0] = rehearsal.start + 300
        rehearsal.lab.worker.tick()
        assert [lane[3:5] for lane in rehearsal.lab.lanes()] == [("timed-out", "no-result-in-time")] * 2

        client = _signed_in(rehearsal.dashboard(serve_actions, actions_site, monkeypatch), fake_github)
        rows = rehearsal.readiness()
        for provider in readiness.PROVIDERS:
            status, records = _stream(client, rehearsal.lane(provider))
            assert _scenarios(records if status == 200 else []) == []
            assert _states(rows)[provider] == ("not-yet-observed", "observed-lane", "not-yet-observed")
            assert rows[provider].measurement == "missing-measurement"
    finally:
        (replay_root / QA_RECIPIENT).chmod(0o750)


def test_rehearsal_restart_continues_the_lane_without_repeating_the_checkpoint(
    tmp_path: Path, replay_root: Path, actions_site: Path, serve_actions, fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rehearsal = Rehearsal(tmp_path, replay_root)
    for provider in readiness.PROVIDERS:
        rehearsal.checkpoint(provider)
    rehearsal.poll()
    rehearsal.lab.worker = rehearsal.lab.new_worker()
    rehearsal.poll(2)
    rehearsal.finish()

    client = _signed_in(rehearsal.dashboard(serve_actions, actions_site, monkeypatch), fake_github)
    for provider in readiness.PROVIDERS:
        status, records = _stream(client, rehearsal.lane(provider))
        assert status == 200
        assert _scenarios(records) == [(SCENARIO[provider], "end", "verified")]
        seqs = [r["seq"] for r in records]
        assert seqs == list(range(1, len(seqs) + 1))
    assert {row.state for row in rehearsal.readiness().values()} == {"proven"}


def test_rehearsal_ordinary_job_stream_works_while_qa_replay_is_missing(
    tmp_path: Path, replay_root: Path, actions_site: Path, serve_actions, fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rehearsal = Rehearsal(tmp_path, replay_root)
    rehearsal.finish()
    bot = replay_root / "claude-bot"
    bot.mkdir(mode=0o2750)
    job = "job-ordinary-1"
    session = telemetry.start_session(
        connect=lambda: sqlite3.connect(rehearsal.db), database=rehearsal.db, job_id=job, bot=bot.name,
        repo=REPO, command=["claude", "-p", "go"], log=lambda line: None,
        environ={"ORCH_JOB_STATE_DIR": str(tmp_path / "private"), telemetry.REPLAY_ROOT_ENV: str(replay_root)},
        stdout=io.BytesIO(),
    )
    assert session is not None
    event = {"type": "assistant", "message": {"content": [{"type": "text", "text": "ordinary work"}]}}
    session.consume(io.BytesIO(json.dumps(event).encode() + b"\n"))
    session.finish(0)

    client = _signed_in(rehearsal.dashboard(serve_actions, actions_site, monkeypatch), fake_github)
    status, records = _stream(client, job)
    assert status == 200
    assert "ordinary work" in json.dumps(records)
    rows = rehearsal.readiness()
    for provider in readiness.PROVIDERS:
        assert _stream(client, rehearsal.lane(provider)) == (404, [{"error": "not-found"}])
        assert _states(rows)[provider] == ("not-yet-observed", "observed-lane", "not-yet-observed")
