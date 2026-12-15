from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lib.qa_lane_progress import Attempt, ProgressRecorder
from lib.queue import QA_RECIPIENT
from scripts import qa_replay_readiness as readiness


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
                    "progress-only", "worker-collection", "ok", "unset", "not-collected", "unset", "available"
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
                    "progress-only", "worker-collection", "ok", "ok", "not-collected", "progress-only", "available"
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


def test_host_check_distinguishes_progress_only_and_diagnostic_pin(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    progress_root = state_dir / "qa-replay"
    (progress_root / "qa").mkdir(parents=True)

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
    assert rows_default["claude-cloud"].state == "progress-only"
    assert rows_default["claude-cloud"].collection == "progress-only"
    assert rows_default["cursor-cloud"].state == "progress-only"
    assert rows_default["cursor-cloud"].collection == "not-collected"

    env_pinned = {
        **env_default,
        "ORCH_REPLAY_ROOT": str(progress_root),
        "ORCH_QA_PROGRESS_ROOT": str(progress_root),
        "DASHBOARD_REPLAY_ROOT": str(progress_root),
    }
    rows_pinned = readiness.assess(readiness.collect_host_capabilities(env=env_pinned))
    for provider in readiness.PROVIDERS:
        assert rows_pinned[provider].state == "progress-only"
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
        (prog / "qa").mkdir(parents=True)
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
    (state_dir / "qa-replay" / "qa").mkdir(parents=True)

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
        assert "collection=progress-only" in default
        assert "collection=not-collected" in default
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
