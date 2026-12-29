import hashlib
import itertools
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest

from lib import qa_evidence
from lib.dashboard import collect_snapshot, tickets_json
from lib.job_state import record_job_event
from lib.qa_cloud import checkpoint_key, checkpoint_keys
from lib.qa_evidence import MANIFEST_CAP, record_evidence_dir, recycle
from lib.qa_run_detail import db_proof_state, read_qa_run_detail
from tests.dashboard_test_support import dashboard_server
from lib.telemetry import ensure_table as ensure_telemetry_table
from tests.test_dashboard import NOW, add_job, add_ticket, make_db

RUN_ID = "0123456789abcdef" * 2
JOB_ID = "a" * 32
HEAD = "0123456789abcdef0123456789abcdef01234567"
BASE = "fedcba9876543210fedcba9876543210fedcba98"
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"


def _connect(db: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    return connection


def _seed(
    db: Path,
    *,
    detail: object,
    reason: object = None,
    ruled_by: object = None,
    ruling_reason: object = None,
    ruling_request: str | None = "spooled-request-1",
    head: str = HEAD,
    arm: str = "primary",
    comment_id: str | None = None,
    started_at: float = NOW - 900,
    finished_at: float = NOW - 300,
    ruled_at: float = NOW - 100,
    state: str = "reported",
) -> None:
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_job(
            connection, JOB_ID, action="qa", recipient="qa", state="done", repo="maxharris1/factory",
            ticket_id="4388", created_at=started_at, last_activity_at=finished_at,
            detail=detail if isinstance(detail, str) else json.dumps(detail),
        )
        connection.execute("UPDATE jobs SET finished_at = ? WHERE id = ?", (finished_at, JOB_ID))
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
            "result, cause, reason, comment_id, started_at, finished_at, ruling, ruled_by, ruled_at, ruling_reason, "
            "ruling_request) "
            "VALUES (?, 'maxharris1/factory', '4388', ?, 2, 'full', 'claude-cloud', ?, ?, ?, "
            "'FAIL', 'product', ?, ?, ?, ?, 'wrong', ?, ?, ?, ?)",
            (
                RUN_ID, head, arm, JOB_ID, state, reason, comment_id, started_at, finished_at, ruled_by, ruled_at,
                ruling_reason, ruling_request,
            ),
        )


def _detail(
    db: Path,
    run_id: str = RUN_ID,
    evidence_root: Path | None = None,
    *,
    current_head: str | None = None,
    now: float | None = None,
) -> dict | None:
    with _connect(db) as connection:
        kwargs: dict[str, object] = {"evidence_root": evidence_root}
        if current_head is not None:
            kwargs["current_head"] = current_head
        if now is not None:
            kwargs["now"] = now
        return read_qa_run_detail(connection, run_id, **kwargs)


@pytest.mark.parametrize(
    "run_id",
    ["", RUN_ID.upper(), RUN_ID[:31], "g" * 32, RUN_ID + "0", "f" * 32, None],
)
def test_an_invalid_or_unknown_run_id_reads_as_none(tmp_path: Path, run_id: object) -> None:
    _seed(tmp_path / "orch.db", detail={})

    assert _detail(tmp_path / "orch.db", run_id) is None  # type: ignore[arg-type]


def test_a_database_without_qa_runs_reads_as_none(tmp_path: Path) -> None:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, detail TEXT)")

    assert _detail(tmp_path / "orch.db") is None


def test_a_reported_run_carries_its_full_metadata(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(
        db,
        detail={
            "pr_number": 4391,
            "base_commit": BASE,
            "design_refs": ["https://example.com/design", "docs/design/run-page.md", "../escape", 7],
            "not_live": [{"criterion": "ac-2", "reason": "needs a real phone"}],
        },
        reason="lane 2 failed",
        ruled_by="maxharris1",
        ruling_reason="the product is wrong",
    )

    detail = _detail(db)

    assert detail == {
        "run": ["0123456789abcdef", "0123456789abcdef"],
        "repo": "maxharris1/factory",
        "ticket_id": "4388",
        "pr_number": 4391,
        "round": 2,
        "head_sha_short": HEAD[:12],
        "head_parts": [HEAD[:20], HEAD[20:]],
        "base_sha_short": BASE[:12],
        "state": "reported",
        "verdict": "FAIL",
        "cause": "product",
        "arm": "primary",
        "has_comment": False,
        "reason": "lane 2 failed",
        "ruling": "wrong",
        "ruled_by": "maxharris1",
        "ruled_at": NOW - 100,
        "ruling_reason": "the product is wrong",
        "ruling_request": "spooled-request-1",
        "started_at": NOW - 900,
        "finished_at": NOW - 300,
        "design_refs": ["https://example.com/design", "docs/design/run-page.md"],
        "not_live": [{"criterion": "ac-2", "reason": "needs a real phone"}],
        "scenarios": [],
        "lanes": [],
        "route": {
            "primary": None, "serving": "claude-cloud", "moves": [],
            "start": "unknown", "refusal": None, "executed": 0,
        },
        "evidence": {
            "standing": "current",
            "current_proof": True,
            "reason": None,
            "tested_head_short": HEAD[:12],
            "tested_head_parts": [HEAD[:20], HEAD[20:]],
            "base_head_short": BASE[:12],
            "superseded_by_head_short": None,
            "environment": {
                "runner": "claude-cloud",
                "scope": "full",
                "arm": "primary",
                "methods": [],
                "has_browser": False,
                "has_replay": False,
                "manifest": None,
                "lanes": [],
            },
            "scenarios": [],
            "exploratory": {
                "advisory": True,
                "affects_verdict": False,
                "findings": [],
                "lanes": [],
            },
        },
    }
    assert HEAD not in json.dumps(detail) and BASE not in json.dumps(detail)


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def test_a_40_hex_head_is_published_as_two_halves_and_never_whole(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"base_commit": BASE})

    detail = _detail(db)

    assert detail is not None
    parts = detail["head_parts"]
    assert [len(part) for part in parts] == [20, 20] and "".join(parts) == HEAD
    assert not [text for text in _strings(detail) if re.search(r"[0-9a-f]{40}", text)]


@pytest.mark.parametrize("head", ["", "not-a-sha", HEAD[:39], HEAD + "8", HEAD.upper(), HEAD[:39] + "g"])
def test_a_missing_or_malformed_head_has_null_parts_and_an_otherwise_unchanged_detail(
    tmp_path: Path, head: str
) -> None:
    good, bad = tmp_path / "good.db", tmp_path / "bad.db"
    _seed(good, detail={"base_commit": BASE})
    _seed(bad, detail={"base_commit": BASE}, head=head)

    expected, detail = _detail(good), _detail(bad)

    assert expected is not None and detail is not None
    assert detail["head_parts"] is None
    assert detail["evidence"]["tested_head_parts"] is None
    assert detail["evidence"]["current_proof"] is False
    assert detail["evidence"]["standing"] == "unverified"
    assert {**detail, "head_sha_short": None, "head_parts": None, "evidence": None} == {
        **expected, "head_sha_short": None, "head_parts": None, "evidence": None
    }


@pytest.mark.parametrize(
    ("arm", "comment_id", "has_comment"),
    [("primary", "7612899520", True), ("shootout", None, False)],
)
def test_arm_and_has_comment_reflect_the_row(
    tmp_path: Path, arm: str, comment_id: str | None, has_comment: bool
) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={}, arm=arm, comment_id=comment_id)

    detail = _detail(db)

    assert detail is not None
    assert (detail["arm"], detail["has_comment"]) == (arm, has_comment)
    assert comment_id is None or comment_id not in json.dumps(detail)


def test_a_run_whose_job_is_missing_reads_with_empty_job_facts(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={}, head="not-a-sha")
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM jobs")

    detail = _detail(db)

    assert detail is not None
    assert (detail["pr_number"], detail["head_sha_short"], detail["base_sha_short"]) == (None, None, None)
    assert (detail["design_refs"], detail["not_live"]) == ([], [])
    assert detail["route"]["primary"] is None
    assert detail["route"]["moves"] == []


@pytest.mark.parametrize(
    "job_detail",
    [
        "{not json",
        "[]",
        "null",
        {"pr_number": True, "base_commit": 12, "design_refs": "docs/x.md", "not_live": {"criterion": "ac-1"}},
        {"pr_number": "4391", "base_commit": BASE.upper(), "design_refs": None, "not_live": "ac-1"},
        {"pr_number": -1, "base_commit": "abc", "not_live": [None, 3, "ac-1", {"criterion": 1}]},
        {"spilled": None},
        {"spilled": 7},
        {"spilled": True},
        {"spilled": [["evidence"]]},
        {"spilled": [{"key": "evidence"}]},
        {"spilled": "evidence"},
        {"spilled": {"evidence": 1}},
    ],
)
def test_malformed_job_detail_degrades_without_raising(tmp_path: Path, job_detail: object) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail=job_detail)

    detail = _detail(db)

    assert detail is not None
    assert (detail["pr_number"], detail["base_sha_short"]) == (None, None)
    assert (detail["design_refs"], detail["not_live"]) == ([], [])


@pytest.mark.parametrize("spill", ["{not json", "[]", "null", "\xff\xfe"])
def test_a_malformed_spill_file_degrades_without_raising(tmp_path: Path, spill: str) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"pr_number": 4391, "spilled": ["evidence"]})
    (tmp_path / "job-detail").mkdir()
    (tmp_path / "job-detail" / f"{JOB_ID}.json").write_bytes(spill.encode("latin-1"))

    detail = _detail(db)

    assert detail is not None
    assert (detail["pr_number"], detail["design_refs"], detail["not_live"]) == (None, [], [])


def test_secret_path_and_control_wording_in_run_fields_is_scrubbed(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(
        db,
        detail={},
        reason=f"boom \x1b[31m{TOKEN}\x85 at /Users/x/.ssh/id_rsa",
        ruled_by=f"bot\x00{AWS_KEY} " + "x" * 100,
        ruling_reason="see /home/runner/work/factory/secret.log " + "y" * 400,
    )

    detail = _detail(db)

    assert detail is not None
    text = json.dumps(detail)
    for leaked in (TOKEN, AWS_KEY, "/Users/", "/home/runner", "\x1b", "\x85", "\x00"):
        assert leaked not in text
    assert detail["reason"].startswith("boom")
    assert detail["reason"].endswith("[path]")
    assert len(detail["ruled_by"]) == 64
    assert detail["ruling_reason"] == "see [path]"


def test_run_fields_are_capped_and_wrong_types_read_as_none(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={}, reason="r" * 500, ruled_by=b"maxharris1", ruling_reason="z" * 500)

    detail = _detail(db)

    assert detail is not None
    assert len(detail["reason"]) == 200 and detail["reason"].endswith("…")
    assert len(detail["ruling_reason"]) == 300
    assert detail["ruled_by"] is None


def test_not_live_wording_is_scrubbed_and_capped(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    not_live = [
        {"criterion": "ac-1", "reason": f"token {TOKEN}\x07 in /Users/x/notes.txt"},
        {"criterion": "ac-" + "9" * 40, "reason": "too long a criterion"},
        {"criterion": "AC-1; rm -rf /", "reason": "bad criterion"},
        {"criterion": "ac-3", "reason": ["not", "text"]},
        {"criterion": "ac-4", "reason": "w" * 500},
    ] + [{"criterion": f"ac-{n}", "reason": "filler"} for n in range(10, 40)]
    _seed(db, detail={"not_live": not_live, "design_refs": [f"docs/d{n}.md" for n in range(30)]})

    detail = _detail(db)

    assert detail is not None
    entries = detail["not_live"]
    assert entries[0] == {"criterion": "ac-1", "reason": "token [redacted] in [path]"}
    assert entries[1] == {"criterion": "ac-3", "reason": None}
    assert entries[2]["criterion"] == "ac-4" and len(entries[2]["reason"]) == 200
    assert len(entries) == 18
    assert len(detail["design_refs"]) == 12
    assert TOKEN not in json.dumps(detail) and "/Users/" not in json.dumps(detail)


def _lane_id(index: int) -> str:
    return f"{index:032x}"


def _add_lane(
    connection: sqlite3.Connection,
    *,
    lane_id: str,
    run_id: str = RUN_ID,
    job_id: str = JOB_ID,
    slice_no: int = 0,
    kind: str = "head",
    lane_no: int = 1,
    scenarios: object = ("qa-1",),
    commit_sha: str = HEAD,
    base_commit: str = BASE,
    runner: str = "claude-cloud",
    agent_url: str | None = None,
    state: str = "reported",
    attempt: int = 1,
    reason: object = None,
    result: object = None,
    started_at: float = NOW - 600,
    finished_at: float | None = NOW - 540,
) -> None:
    scenarios_text = scenarios if isinstance(scenarios, str) else json.dumps(list(scenarios))
    if result is None or isinstance(result, str):
        result_text = result
    else:
        result_text = json.dumps(result)
    connection.execute(
        "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, "
        "base_commit, runner, agent_url, state, attempt, reason, result, started_at, finished_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            lane_id, run_id, job_id, slice_no, kind, lane_no, scenarios_text, commit_sha,
            base_commit, runner, agent_url, state, attempt, reason, result_text, started_at, finished_at,
        ),
    )


ORDERED_MOVE = {
    "assigned": "cursor-cloud", "from": "cursor-cloud", "to": "claude-cloud",
    "policy": "ordered", "stage": "launch", "reason": "launch-usage-limit", "lane": 1, "attempt": 1,
}


def test_route_records_a_workspace_refusal_after_a_usage_limit(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"runner": "cursor-cloud", "live": [{"id": "qa-1"}]})
    with sqlite3.connect(db) as connection:
        record_job_event(connection, JOB_ID, "qa-runner-moved", json.dumps(ORDERED_MOVE), NOW)
        _add_lane(connection, lane_id=_lane_id(1), state="gap", reason="launch-failed:LaunchFailed")
        connection.execute("UPDATE qa_lanes SET setup_failure = 'workspace-refused'")

    assert _detail(db)["route"] == {
        "primary": "cursor-cloud", "serving": "claude-cloud",
        "moves": [{
            "from": "cursor-cloud", "to": "claude-cloud", "reason": "usage-limit",
            "stage": "launch", "lane_no": 1, "attempt": 1,
        }],
        "start": "not-started", "refusal": "workspace", "executed": 0,
    }


def test_direct_route_counts_only_recorded_results(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"runner": "claude-cloud", "live": [{"id": "qa-1"}, {"id": "qa-2"}]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), scenarios=["qa-1", "qa-2"],
                  result={"scenarios": [{"id": "s-1", "result": "verified"}]})

    assert _detail(db)["route"] == {
        "primary": "claude-cloud", "serving": "claude-cloud", "moves": [],
        "start": "started", "refusal": None, "executed": 1,
    }


@pytest.mark.parametrize("state", ["running", "timed-out", "gap"])
def test_route_keeps_an_accepted_fallback_started(tmp_path: Path, state: str) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"runner": "cursor-cloud"})
    with sqlite3.connect(db) as connection:
        record_job_event(connection, JOB_ID, "qa-runner-moved", json.dumps(ORDERED_MOVE), NOW)
        _add_lane(connection, lane_id=_lane_id(1), state=state)
        connection.execute("UPDATE qa_lanes SET agent_id = 'accepted-agent'")
        _add_lane(connection, lane_id=_lane_id(2), lane_no=2, slice_no=1, runner="cursor-cloud",
                  state="gap", reason="launch-failed:LaunchFailed")
        add_job(connection, "b" * 32, repo="maxharris1/factory", ticket_id="4388", action="qa", recipient="qa",
                created_at=NOW, detail=json.dumps({"runner": "claude-cloud"}))
        record_job_event(connection, "b" * 32, "qa-runner-moved", json.dumps(ORDERED_MOVE), NOW)

    route = _detail(db)["route"]
    assert (route["primary"], route["serving"]) == ("cursor-cloud", "claude-cloud")
    assert [move["lane_no"] for move in route["moves"]] == [1]
    assert (route["start"], route["refusal"], route["executed"]) == ("started", None, 0)
    assert "accepted-agent" not in json.dumps(route)


@pytest.mark.parametrize("history", ["missing", "malformed", "requeued"])
def test_route_leaves_an_unrecorded_cause_unknown(tmp_path: Path, history: str) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"runner": "cursor-cloud"})
    with sqlite3.connect(db) as connection:
        if history == "requeued":
            record_job_event(connection, JOB_ID, "qa-runner-moved", json.dumps(ORDERED_MOVE), NOW)
            record_job_event(connection, JOB_ID, "qa-requeued", "previous launch", NOW)
        elif history == "malformed":
            record_job_event(connection, JOB_ID, "qa-runner-moved", "bad json", NOW)
        _add_lane(connection, lane_id=_lane_id(1), state="launching")

    assert _detail(db)["route"] == {
        "primary": "cursor-cloud", "serving": "claude-cloud",
        "moves": [{
            "from": "cursor-cloud", "to": "claude-cloud", "reason": "unknown",
            "stage": None, "lane_no": None, "attempt": None,
        }],
        "start": "unknown", "refusal": None, "executed": 0,
    }


def test_route_limits_event_fields_and_uses_the_first_assignment_in_order(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    private = "account-123 /Users/example https://cloud.example/agent raw-provider-error"
    first = {**ORDERED_MOVE, "to": "local-docker", "reason": "launch-outage"}
    second = {**ORDERED_MOVE, "from": private, "reason": private, "stage": private, "lane": 1000,
              "attempt": True, "assigned": "local-docker", "extra": private}
    with sqlite3.connect(db) as connection:
        record_job_event(connection, JOB_ID, "qa-runner-moved", json.dumps(first), NOW)
        record_job_event(connection, JOB_ID, "qa-runner-moved", json.dumps(second), NOW - 1)
        connection.execute("DELETE FROM jobs")

    detail = _detail(db)
    assert detail["route"]["primary"] == "cursor-cloud"
    assert detail["route"]["moves"] == [
        {"from": "cursor-cloud", "to": "local-docker", "reason": "unavailable",
         "stage": "launch", "lane_no": 1, "attempt": 1},
        {"from": None, "to": "claude-cloud", "reason": "unknown", "stage": None, "lane_no": None, "attempt": None},
    ]
    assert all(part not in json.dumps(detail) for part in private.split())


def test_route_stays_out_of_the_public_snapshot(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"runner": "cursor-cloud"})
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/factory", "4388")
        record_job_event(connection, JOB_ID, "qa-runner-moved", json.dumps(ORDERED_MOVE), NOW)

    snapshot = collect_snapshot(db, tmp_path / "missing.log", now=NOW)
    [run] = json.loads(tickets_json(snapshot))["tickets"]["maxharris1/factory#4388"]["qa"]
    assert "route" not in run
    assert "route" not in snapshot["qa"]["runs"][0]


def _add_telemetry(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    elapsed_seconds: float = 10.0,
    replay_dir: str | None = None,
    has_browser: int | None = None,
    harness: str = "claude",
) -> None:
    ensure_telemetry_table(connection)
    connection.execute(
        "INSERT INTO job_telemetry (job_id, bot, harness, repo, started_at, updated_at, elapsed_seconds, "
        "events, turns, tool_calls, files_touched, commands, test_runs, tokens_in, tokens_cached, "
        "tokens_out, steps, replay_dir, has_browser) "
        "VALUES (?, 'claude-bot', ?, 'maxharris1/factory', ?, ?, ?, 1, 1, '{}', 0, 0, 0, 0, 0, 0, '[]', ?, ?)",
        (job_id, harness, NOW - 600, NOW - 540, elapsed_seconds, replay_dir, has_browser),
    )


def test_every_lane_of_an_old_run_is_listed(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    three_days_ago = min(NOW, time.time()) - 3 * 86400
    run_started_at = three_days_ago - 600
    run_finished_at = three_days_ago
    run_ruled_at = three_days_ago + 200
    _seed(
        db,
        detail={},
        started_at=run_started_at,
        finished_at=run_finished_at,
        ruled_at=run_ruled_at,
    )
    other_run = "9" * 32
    other_lane = "e" * 32
    specs = [
        (
            slice_no,
            (slice_no % 8) + 1,
            attempt,
            "regression" if slice_no == 11 else "base-check" if slice_no == 12 else "head",
        )
        for slice_no in range(13)
        for attempt in ((1, 2) if slice_no < 12 else (1,))
    ]
    assert len(specs) == 25
    with sqlite3.connect(db) as connection:
        for index, (slice_no, lane_no, attempt, kind) in enumerate(reversed(specs), start=1):
            _add_lane(
                connection,
                lane_id=_lane_id(index),
                slice_no=slice_no,
                lane_no=lane_no,
                attempt=attempt,
                kind=kind,
                scenarios=[f"qa-{slice_no + 1}"],
                started_at=three_days_ago - 120,
                finished_at=three_days_ago,
            )
        _add_lane(
            connection,
            lane_id=other_lane,
            run_id=other_run,
            slice_no=0,
            lane_no=1,
            attempt=1,
            started_at=three_days_ago - 120,
            finished_at=three_days_ago,
        )

    detail = _detail(db)

    assert detail is not None
    assert (detail["started_at"], detail["finished_at"], detail["ruled_at"]) == (
        run_started_at, run_finished_at, run_ruled_at,
    )
    assert all(
        NOW - stamp > 86400 and time.time() - stamp > 86400
        for stamp in (detail["started_at"], detail["finished_at"], detail["ruled_at"])
    )
    with sqlite3.connect(db) as connection:
        job_stamps = connection.execute(
            "SELECT created_at, last_activity_at, finished_at FROM jobs WHERE id = ?",
            (JOB_ID,),
        ).fetchone()
    assert job_stamps == (run_started_at, run_finished_at, run_finished_at)
    lanes = detail["lanes"]
    assert len(lanes) == 25
    assert [(lane["lane_no"], lane["attempt"]) for lane in lanes] == sorted(
        (lane["lane_no"], lane["attempt"]) for lane in lanes
    )
    assert all(len(lane["lane"]) == 2 and all(len(part) == 16 for part in lane["lane"]) for lane in lanes)
    assert {lane["kind"] for lane in lanes} == {"head", "regression", "base-check"}
    assert all(lane["commit_short"] == HEAD[:12] and lane["base_commit_short"] == BASE[:12] for lane in lanes)
    assert other_lane[:16] not in json.dumps(detail)
    assert HEAD not in json.dumps(detail) and BASE not in json.dumps(detail)


def test_retries_are_ordered_by_lane_no_and_attempt(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), slice_no=1, lane_no=2, attempt=2, kind="regression")
        _add_lane(connection, lane_id=_lane_id(2), slice_no=0, lane_no=1, attempt=2, kind="head")
        _add_lane(connection, lane_id=_lane_id(3), slice_no=2, lane_no=3, attempt=1, kind="base-check")
        _add_lane(connection, lane_id=_lane_id(4), slice_no=1, lane_no=2, attempt=1, kind="regression")
        _add_lane(connection, lane_id=_lane_id(5), slice_no=0, lane_no=1, attempt=1, kind="head")

    detail = _detail(db)

    assert detail is not None
    assert [(lane["lane_no"], lane["attempt"], lane["kind"]) for lane in detail["lanes"]] == [
        (1, 1, "head"),
        (1, 2, "head"),
        (2, 1, "regression"),
        (2, 2, "regression"),
        (3, 1, "base-check"),
    ]


def test_a_lane_carries_telemetry_and_result_facts(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    url = "https://cursor.com/agents?id=bc-123"
    with sqlite3.connect(db) as connection:
        _add_lane(
            connection,
            lane_id=_lane_id(1),
            slice_no=0,
            lane_no=1,
            attempt=1,
            kind="head",
            scenarios=["qa-1", "qa-2"],
            agent_url=url,
            state="reported",
            reason="all clear",
            result={
                "status": "PASS",
                "method": "verify-factory",
                "boot_seconds": 12.5,
                "doctor": "health check passed",
            },
            started_at=NOW - 600,
            finished_at=NOW - 500,
        )
        _add_telemetry(
            connection,
            job_id=_lane_id(1),
            elapsed_seconds=42.5,
            replay_dir="/srv/factory/replay/lane-1",
            has_browser=1,
            harness="claude-cloud",
        )
        _add_lane(
            connection,
            lane_id=_lane_id(2),
            slice_no=1,
            lane_no=2,
            attempt=1,
            kind="regression",
            scenarios=["qa-3"],
            agent_url="http://insecure.example/agents",
            state="reported",
            result={
                "status": "ISSUES",
                "method": "fallback-playwright",
                "boot_seconds": 0,
                "doctor": "ok",
            },
            started_at=NOW - 500,
            finished_at=NOW - 425,
        )
        _add_lane(
            connection,
            lane_id=_lane_id(3),
            slice_no=2,
            lane_no=3,
            attempt=1,
            kind="base-check",
            scenarios=["qa-4"],
            state="running",
            result=None,
            started_at=NOW - 100,
            finished_at=None,
        )
        _add_lane(
            connection,
            lane_id=_lane_id(4),
            slice_no=3,
            lane_no=4,
            attempt=1,
            kind="head",
            scenarios=["qa-5"],
            state="reported",
            result={"status": "BLOCKED", "method": "fallback-control-ui", "boot_seconds": 4},
            started_at=NOW - 300,
            finished_at=NOW - 200,
        )
        _add_telemetry(
            connection,
            job_id=_lane_id(4),
            elapsed_seconds=0.0,
            replay_dir="",
            has_browser=0,
        )

    detail = _detail(db)

    assert detail is not None
    lane1, lane2, lane3, lane4 = detail["lanes"]
    assert lane1 == {
        "lane": [_lane_id(1)[:16], _lane_id(1)[16:]],
        "lane_no": 1,
        "slice": 0,
        "attempt": 1,
        "kind": "head",
        "commit_short": HEAD[:12],
        "base_commit_short": BASE[:12],
        "runner": "claude-cloud",
        "state": "reported",
        "reason": "all clear",
        "agent_url": url,
        "scenarios": ["qa-1", "qa-2"],
        "has_stream": True,
        "has_browser": True,
        "feed": "checkpoints",
        "checkpoint_keys": checkpoint_keys(_lane_id(1), ["qa-1", "qa-2"]),
        "elapsed_seconds": 42.5,
        "started_at": NOW - 600,
        "finished_at": NOW - 500,
        "status": "PASS",
        "method": "verify-factory",
        "boot_seconds": 12.5,
        "doctor": "health check passed",
        "manifest_present": False,
        "files": [],
    }
    assert (lane2["has_stream"], lane2["has_browser"], lane2["elapsed_seconds"]) == (False, False, 75.0)
    assert (lane2["agent_url"], lane2["status"], lane2["method"], lane2["boot_seconds"]) == (
        None, "ISSUES", "fallback-playwright", 0.0,
    )
    assert (lane3["has_stream"], lane3["has_browser"], lane3["elapsed_seconds"]) == (False, False, None)
    assert (lane3["status"], lane3["method"], lane3["boot_seconds"], lane3["doctor"]) == (None, None, None, None)
    assert (lane4["has_stream"], lane4["has_browser"], lane4["elapsed_seconds"]) == (False, False, 0.0)
    assert (lane4["status"], lane4["method"], lane4["boot_seconds"]) == ("BLOCKED", "fallback-control-ui", 4.0)


def test_lanes_work_without_job_telemetry_or_newer_columns(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), started_at=NOW - 200, finished_at=NOW - 120)

    detail = _detail(db)

    assert detail is not None
    assert len(detail["lanes"]) == 1
    lane = detail["lanes"][0]
    assert (lane["has_stream"], lane["has_browser"], lane["elapsed_seconds"]) == (False, False, 80.0)
    assert lane["feed"] is None

    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE job_telemetry (job_id TEXT PRIMARY KEY, elapsed_seconds REAL NOT NULL)")
        connection.execute("INSERT INTO job_telemetry (job_id, elapsed_seconds) VALUES (?, ?)", (_lane_id(1), 33.5))

    detail_partial = _detail(db)

    assert detail_partial is not None
    lane_partial = detail_partial["lanes"][0]
    assert (lane_partial["has_stream"], lane_partial["has_browser"], lane_partial["elapsed_seconds"]) == (
        False, False, 33.5,
    )
    assert lane_partial["feed"] is None

    with sqlite3.connect(db) as connection:
        detail_tuple = read_qa_run_detail(connection, RUN_ID)
    assert detail_tuple == detail_partial

    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE qa_lanes")
    detail_no_lanes = _detail(db)
    assert detail_no_lanes is not None and detail_no_lanes["lanes"] == []


def test_lane_feed_names_replay_checkpoints_or_none(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    with sqlite3.connect(db) as connection:
        for index, runner, has_browser, agent_url in (
            (1, "local-docker", 1, None),
            (2, "claude-cloud", 1, None),
            (3, "claude-cloud", None, None),
            (4, "local-docker", 0, None),
            (5, "claude-cloud", None, "https://cursor.com/agents?id=bc-5"),
            (6, "local-docker", None, "https://cursor.com/agents?id=bc-6"),
        ):
            _add_lane(connection, lane_id=_lane_id(index), slice_no=index, lane_no=index, runner=runner,
                      agent_url=agent_url)
            if has_browser is not None:
                _add_telemetry(connection, job_id=_lane_id(index), has_browser=has_browser)

    detail = _detail(db)

    assert detail is not None
    assert [lane["feed"] for lane in detail["lanes"]] == ["replay", "checkpoints", None, None, "checkpoints", None]
    assert [bool(lane["checkpoint_keys"]) for lane in detail["lanes"]] == [False, True, False, False, True, False]


@pytest.mark.parametrize(("runner", "harness", "replay_dir", "feed"), [
    ("claude-cloud", "claude", "/srv/replay/lane", "replay"),
    ("cursor-cloud", "cursor", "/srv/replay/lane", "replay"),
    ("claude-cloud", "claude-cloud", "/srv/replay/lane", "checkpoints"),
    ("cursor-cloud", "cursor-cloud", "/srv/replay/lane", "checkpoints"),
    ("claude-cloud", "claude", "", "checkpoints"),
    ("claude-cloud", "claude", None, "checkpoints"),
])
@pytest.mark.parametrize("has_browser", [0, 1])
def test_only_a_cloud_lane_with_a_full_stream_gets_the_replay_feed(
    tmp_path: Path, runner: str, harness: str, replay_dir: str | None, feed: str, has_browser: int,
) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), runner=runner, agent_url="https://claude.ai/code/session_1")
        _add_telemetry(connection, job_id=_lane_id(1), harness=harness, replay_dir=replay_dir, has_browser=has_browser)

    detail = _detail(db)

    assert detail is not None
    (lane,) = detail["lanes"]
    assert (lane["feed"], lane["agent_url"]) == (feed, "https://claude.ai/code/session_1")
    assert lane["checkpoint_keys"] == ({} if feed == "replay" else checkpoint_keys(_lane_id(1), ["qa-1"]))
    assert [row["feed"] for row in detail["evidence"]["environment"]["lanes"]] == [feed]


def test_checkpoint_keys_name_the_stream_ids_the_cloud_worker_gives_each_checkpoint() -> None:
    keys = checkpoint_keys(_lane_id(1), ["qa-1", "qa-2"])
    assert keys == {
        checkpoint_key(_lane_id(1), "s-1", "frame"): "qa-1",
        checkpoint_key(_lane_id(1), "s-1", "note"): "qa-1",
        checkpoint_key(_lane_id(1), "s-2", "frame"): "qa-2",
        checkpoint_key(_lane_id(1), "s-2", "note"): "qa-2",
    }


def test_lane_untrusted_strings_are_scrubbed_and_capped(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    with sqlite3.connect(db) as connection:
        _add_lane(
            connection,
            lane_id=_lane_id(1),
            slice_no=0,
            lane_no=1,
            agent_url=f"https://cursor.com/agents?token={TOKEN}",
            reason=f"gap \x1b[31m{TOKEN}\x85 at /Users/x/.ssh/id_rsa",
            result={"doctor": f"failed \x00{AWS_KEY} in /home/runner/work/factory/secret.log"},
        )
        _add_lane(
            connection,
            lane_id=_lane_id(2),
            slice_no=1,
            lane_no=2,
            reason="r" * 400,
            result={"doctor": "d" * 500},
        )

    detail = _detail(db)

    assert detail is not None
    text = json.dumps(detail)
    for leaked in (TOKEN, AWS_KEY, "/Users/", "/home/runner", "\x1b", "\x85", "\x00"):
        assert leaked not in text
    lane1, lane2 = detail["lanes"]
    assert lane1["agent_url"] is None
    assert lane1["reason"].startswith("gap") and lane1["reason"].endswith("[path]")
    assert lane1["doctor"].startswith("failed") and lane1["doctor"].endswith("[path]")
    assert len(lane2["reason"]) == 200 and lane2["reason"].endswith("…")
    assert len(lane2["doctor"]) == 300 and lane2["doctor"].endswith("…")


@pytest.mark.parametrize(
    "result_payload",
    [
        "{not json",
        "[]",
        "null",
        '"text"',
        {"status": "UNKNOWN", "method": "Bad Method!", "boot_seconds": -1, "doctor": 123},
        {"status": ["PASS"], "method": ["verify-factory"], "boot_seconds": True, "doctor": ["ok"]},
        {"status": 1, "method": "a" * 65, "boot_seconds": "3", "doctor": {"ok": True}},
        '{"status": "pass", "method": "verify-factory\\n", "boot_seconds": NaN, "doctor": ""}',
        '{"status": null, "method": "../escape", "boot_seconds": Infinity, "doctor": "   "}',
    ],
)
def test_malformed_lane_results_degrade_to_none_without_raising(tmp_path: Path, result_payload: object) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    with sqlite3.connect(db) as connection:
        _add_lane(
            connection,
            lane_id=_lane_id(1),
            commit_sha="short",
            base_commit=BASE.upper(),
            scenarios='["qa-1", 7, null, "qa-2"]',
            reason=b"not-a-str",
            result=result_payload,
        )
        _add_lane(
            connection,
            lane_id=_lane_id(2),
            slice_no=1,
            lane_no=2,
            scenarios="{not json",
            result=result_payload,
        )

    detail = _detail(db)

    assert detail is not None
    lane1, lane2 = detail["lanes"]
    assert (lane1["status"], lane1["method"], lane1["boot_seconds"], lane1["doctor"]) == (None, None, None, None)
    assert (lane1["commit_short"], lane1["base_commit_short"], lane1["reason"]) == (None, None, None)
    assert lane1["scenarios"] == ["qa-1", "qa-2"]
    assert (lane2["status"], lane2["method"], lane2["boot_seconds"], lane2["doctor"]) == (None, None, None, None)
    assert lane2["scenarios"] == []


LIVE = [
    {
        "id": "qa-1",
        "criterion": "ac-1",
        "steps": "Open the run page.",
        "passes": "The run header shows the verdict.",
        "pack": "dashboard",
        "saves": ["run header", "verdict.txt"],
    },
    {
        "id": "qa-2",
        "criterion": "ac-2",
        "steps": "Open lane 2.",
        "passes": "Lane 2 shows its doctor line.",
        "pack": None,
        "saves": [],
    },
    {
        "id": "qa-3",
        "criterion": "ac-3",
        "steps": "Open the base comparison.",
        "passes": "The base result is shown.",
        "pack": "dashboard",
        "saves": ["base"],
    },
]


def _reported(*items: dict) -> dict:
    return {"status": "ISSUES", "method": "verify-factory", "scenarios": list(items)}


def _item(scenario: str, result: str, **extra: object) -> dict:
    return {"id": scenario, "result": result, "cause": "product" if result == "failed" else None, **extra}


@pytest.mark.parametrize("run_state", ["queued", "running"])
def test_an_active_run_lists_its_asked_scenarios_without_results(tmp_path: Path, run_state: str) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE, "new": ["qa-2"]}, state=run_state)
    if run_state == "running":
        with sqlite3.connect(db) as connection:
            _add_lane(connection, lane_id=_lane_id(1), scenarios=["qa-1", "qa-2"], state="running", finished_at=None)
            _add_lane(connection, lane_id=_lane_id(2), slice_no=1, lane_no=2, scenarios=["qa-3"], state="launching")

    detail = _detail(db)

    assert detail is not None
    scenarios = detail["scenarios"]
    assert scenarios[0] == {
        "id": "qa-1",
        "criterion": "ac-1",
        "steps": "Open the run page.",
        "pass_test": "The run header shows the verdict.",
        "pack": "dashboard",
        "save": ["run-header.png", "verdict.txt", "after-screenshot.png", "pass-test-output.txt"],
        "is_new": False,
        "asked_lane_no": 1 if run_state == "running" else None,
        "result": None,
        "cause": None,
        "repeats": None,
        "observed": None,
        "findings": [],
        "base_result": None,
        "base_kind": None,
        "files": [],
    }
    assert [item["id"] for item in scenarios] == ["qa-1", "qa-2", "qa-3"]
    assert (scenarios[1]["is_new"], scenarios[1]["pack"], scenarios[1]["save"]) == (
        True, "none", ["after-screenshot.png", "pass-test-output.txt"],
    )
    assert scenarios[2]["asked_lane_no"] == (2 if run_state == "running" else None)


def test_a_reported_run_reads_results_from_the_newest_head_and_base_lanes(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE, "new": ["qa-3"]})
    finding = {
        "tag": "[blocking]",
        "steps": "Open lane 2.",
        "expected": "a doctor line",
        "observed": "nothing, failed 2 of 2",
    }
    with sqlite3.connect(db) as connection:
        _add_lane(
            connection, lane_id=_lane_id(1), slice_no=0, lane_no=1, attempt=1, scenarios=["qa-1"],
            result=_reported(_item("s-1", "failed", observed="old attempt", findings=[finding])),
        )
        _add_lane(
            connection, lane_id=_lane_id(2), slice_no=1, lane_no=2, attempt=1, scenarios=["qa-2", "qa-3"],
            result=_reported(
                _item("s-2", "failed", repeats=1, observed="no doctor line", findings=[finding]),
                _item("s-3", "verified", repeats=0, observed="base shown", findings=[]),
            ),
        )
        _add_lane(
            connection, lane_id=_lane_id(3), slice_no=0, lane_no=3, attempt=2, scenarios=["qa-1"],
            result=_reported(_item("s-1", "verified", repeats=0, observed="verdict FAIL shown", findings=[])),
        )
        _add_lane(
            connection, lane_id=_lane_id(4), slice_no=2, lane_no=4, kind="regression", scenarios=["qa-1"],
            result=_reported(_item("s-1", "verified")),
        )
        _add_lane(
            connection, lane_id=_lane_id(5), slice_no=3, lane_no=5, kind="base-check", attempt=1,
            scenarios=["qa-2"], result=_reported(_item("s-2", "verified")),
        )
        _add_lane(
            connection, lane_id=_lane_id(6), slice_no=3, lane_no=6, kind="base-check", attempt=2,
            scenarios=["qa-2"], result=_reported(_item("s-2", "failed")),
        )

    detail = _detail(db)

    assert detail is not None
    qa1, qa2, qa3 = detail["scenarios"]
    assert {key: qa1[key] for key in ("asked_lane_no", "result", "cause", "repeats", "observed", "findings")} == {
        "asked_lane_no": 3,
        "result": "verified",
        "cause": None,
        "repeats": 0,
        "observed": "verdict FAIL shown",
        "findings": [],
    }
    assert (qa1["base_result"], qa1["base_kind"]) == ("verified", "regression")
    assert {key: qa2[key] for key in ("asked_lane_no", "result", "cause", "repeats", "observed", "findings")} == {
        "asked_lane_no": 2,
        "result": "failed",
        "cause": "product",
        "repeats": 1,
        "observed": "no doctor line",
        "findings": [finding],
    }
    assert (qa2["base_result"], qa2["base_kind"]) == ("failed", "base-check")
    assert (qa3["result"], qa3["is_new"], qa3["base_result"], qa3["base_kind"]) == ("verified", True, None, None)
    assert len(detail["lanes"]) == 6


def test_a_running_retry_shadows_its_reported_first_attempt(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]}, state="running")
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), attempt=1, result=_reported(_item("s-1", "failed")))
        _add_lane(connection, lane_id=_lane_id(2), lane_no=2, attempt=2, state="running", finished_at=None)

    detail = _detail(db)

    assert detail is not None
    (qa1,) = detail["scenarios"]
    assert (qa1["asked_lane_no"], qa1["result"], qa1["cause"], qa1["observed"]) == (2, None, None, None)


def test_scenario_wording_and_results_are_scrubbed_and_capped(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    live = [
        {
            "id": "qa-1",
            "criterion": "ac-1",
            "steps": f"log in with {TOKEN}\x1b[31m then open /Users/x/.ssh/id_rsa",
            "passes": f"no \x00{AWS_KEY} " + "p" * 700,
            "pack": "p" * 100,
            "saves": ["../../etc/passwd", "/abs/shot.png", 7, ""] + [f"shot {n}" for n in range(40)],
        }
    ]
    findings = [
        {
            "tag": "[blocking]",
            "steps": f"curl -H 'Authorization: token {TOKEN}'",
            "expected": "e" * 900,
            "observed": "crash at /home/runner/work/factory/secret.log\x85",
        },
        {"tag": "[nit]", "steps": "s", "expected": "x", "observed": "o"},
        {"tag": ["[blocking]"], "steps": 1, "expected": None, "observed": {"a": 1}},
        "not a finding",
    ] + [{"tag": "[follow-up]", "steps": f"step {n}", "expected": "x", "observed": "o"} for n in range(30)]
    _seed(db, detail={"live": live})
    with sqlite3.connect(db) as connection:
        _add_lane(
            connection, lane_id=_lane_id(1),
            result=_reported(
                _item("s-1", "failed", repeats=1, observed=f"saw {AWS_KEY} in /Users/x/log " + "o" * 2000,
                      findings=findings),
            ),
        )

    detail = _detail(db)

    assert detail is not None
    text = json.dumps(detail, ensure_ascii=False)
    for leaked in (TOKEN, AWS_KEY, "/Users/", "/home/runner", "\\u001b", "\\u0000", "\x85", "/etc/passwd"):
        assert leaked not in text
    (qa1,) = detail["scenarios"]
    assert qa1["steps"].startswith("log in with [redacted") and qa1["steps"].endswith("[path]")
    assert len(qa1["pass_test"]) == 600 and qa1["pass_test"].endswith("…")
    assert len(qa1["pack"]) == 64
    assert len(qa1["save"]) == 20 and qa1["save"][:2] == ["etc-passwd.png", "abs-shot.png"]
    assert all("/" not in name and not name.startswith(".") for name in qa1["save"])
    assert qa1["observed"].startswith("saw [redacted") and "[path]" in qa1["observed"] and len(qa1["observed"]) <= 1000
    assert len(qa1["findings"]) == 12
    first, *rest = qa1["findings"]
    assert first["tag"] == "[blocking]" and "[redacted" in first["steps"]
    assert len(first["expected"]) == 600 and first["observed"] == "crash at [path]"
    assert all(item["tag"] == "[follow-up]" for item in rest)
    assert [item["steps"] for item in rest] == [f"step {n}" for n in range(11)]


def test_findings_with_invalid_tags_are_dropped_before_the_cap(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    invalid = [
        {"tag": "[nit]", "steps": "s"},
        {"tag": ["[blocking]"], "steps": "s"},
        {"tag": None, "steps": "s"},
        {"steps": "untagged"},
        {"tag": "[BLOCKING]", "steps": "s"},
    ] * 3
    findings = invalid + [{"tag": "[follow-up]", "steps": f"step {n}"} for n in range(12)]
    _seed(db, detail={"live": [{"id": "qa-1"}]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "failed", findings=findings)))

    (qa1,) = _detail(db)["scenarios"]

    assert [item["tag"] for item in qa1["findings"]] == ["[follow-up]"] * 12
    assert [item["steps"] for item in qa1["findings"]] == [f"step {n}" for n in range(12)]


@pytest.mark.parametrize(
    "item",
    [
        {"id": "s-1", "result": "passed", "cause": "bug", "repeats": True, "observed": 5, "findings": "none"},
        {"id": "s-1", "result": ["verified"], "cause": ["drift"], "repeats": 11, "observed": [], "findings": None},
        {"id": "s-1", "result": None, "cause": None, "repeats": -1, "observed": None, "findings": {"tag": "x"}},
        {"id": "s-1", "result": 1, "repeats": "1", "findings": [None, 3, []]},
        {"id": "s-1", "repeats": 1.0},
        {"id": 1, "result": "verified", "repeats": 1, "observed": "wrong id type"},
    ],
)
def test_wrong_typed_scenario_results_read_as_none(tmp_path: Path, item: dict) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(item))
        _add_lane(
            connection, lane_id=_lane_id(2), slice_no=1, lane_no=2, kind="regression",
            result=_reported({**item, "result": "drifted"}),
        )

    detail = _detail(db)

    assert detail is not None
    (qa1,) = detail["scenarios"]
    assert {key: qa1[key] for key in ("result", "cause", "repeats", "observed", "findings", "base_result")} == {
        "result": None, "cause": None, "repeats": None, "observed": None, "findings": [], "base_result": None,
    }


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "[]",
        "null",
        '{"scenarios": "s-1"}',
        '{"scenarios": [null, 1, "s-1", []]}',
        '{"scenarios": {"s-1": {"result": "verified"}}}',
        "[" * 100000 + "]" * 100000,
    ],
)
def test_a_malformed_result_file_leaves_scenarios_unreported(tmp_path: Path, payload: str) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=payload)
        _add_lane(connection, lane_id=_lane_id(2), slice_no=1, lane_no=2, kind="base-check", result=payload)

    detail = _detail(db)

    assert detail is not None
    (qa1,) = detail["scenarios"]
    assert (qa1["result"], qa1["base_result"], qa1["base_kind"]) == (None, None, None)


@pytest.mark.parametrize(
    "job_detail",
    [
        {"live": "qa-1"},
        {"live": {"id": "qa-1"}},
        {"live": [None, 3, "qa-1", {"id": 1}, {"id": "s-1"}, {"id": "qa-0"}, {"id": "qa-1; rm"}]},
        {"live": [{"id": "qa-1", "criterion": 1, "steps": [], "passes": {}, "pack": 3, "saves": "shot"}],
         "new": "qa-1"},
    ],
)
def test_malformed_live_scenarios_are_dropped_or_read_as_none(tmp_path: Path, job_detail: dict) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail=job_detail)

    detail = _detail(db)

    assert detail is not None
    assert detail["scenarios"] in (
        [],
        [{
            "id": "qa-1", "criterion": None, "steps": None, "pass_test": None, "pack": None,
            "save": ["after-screenshot.png", "pass-test-output.txt"], "is_new": False, "asked_lane_no": None,
            "result": None, "cause": None, "repeats": None, "observed": None, "findings": [],
            "base_result": None, "base_kind": None, "files": [],
        }],
    )


FILE_KEYS = {"path", "url", "lane_no", "kind", "size", "exists", "hash_ok", "mismatch_reason"}


def _evidence_root(tmp_path: Path, db: Path) -> tuple[Path, Path]:
    root = (tmp_path / "evidence").resolve()
    folder = root / "maxharris1" / "factory" / "4388" / RUN_ID
    folder.mkdir(parents=True)
    with sqlite3.connect(db) as connection:
        record_evidence_dir(connection, RUN_ID, folder)
    return root, folder


def _evidence(
    folder: Path, lane_no: int, files: dict[str, bytes], *, listed: list[object] = (), mismatches: object = (),
) -> None:
    lane_dir = folder / f"lane-{lane_no}"
    lane_dir.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        (lane_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (lane_dir / rel).write_bytes(data)
    entries = [
        {"path": rel, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for rel, data in sorted(files.items())
    ]
    if isinstance(mismatches, tuple):
        mismatches = list(mismatches)
    manifest = {"run_id": RUN_ID, "lane": lane_no, "files": [*entries, *listed], "mismatches": mismatches}
    (lane_dir / "manifest.json").write_text(json.dumps(manifest))


def _paths(entries: list[dict]) -> list[str]:
    return [entry["path"] for entry in entries]


def test_without_an_evidence_root_files_are_empty(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1))
    _root, folder = _evidence_root(tmp_path, db)
    _evidence(folder, 1, {"s-1/shot.png": b"png", "network.json": b"{}"})

    detail = _detail(db)

    assert detail is not None
    assert [scenario["files"] for scenario in detail["scenarios"]] == [[]]
    assert [(lane["manifest_present"], lane["files"]) for lane in detail["lanes"]] == [(False, [])]


def test_more_than_twelve_screenshots_attach_across_scenarios(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), scenarios=["qa-1", "qa-2", "qa-3"])
    root, folder = _evidence_root(tmp_path, db)
    shots = {f"{scenario}/shot-{n:02}.png": b"png" for scenario in ("s-1", "s-2", "qa-3") for n in range(5)}
    _evidence(folder, 1, shots)

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    qa1, qa2, qa3 = detail["scenarios"]
    assert _paths(qa1["files"]) == [f"s-1/shot-{n:02}.png" for n in range(5)]
    assert _paths(qa2["files"]) == [f"s-2/shot-{n:02}.png" for n in range(5)]
    assert _paths(qa3["files"]) == [f"qa-3/shot-{n:02}.png" for n in range(5)]
    assert {entry["kind"] for scenario in (qa1, qa2, qa3) for entry in scenario["files"]} == {"screenshot"}
    (lane,) = detail["lanes"]
    assert (lane["manifest_present"], lane["files"]) == (True, [])


def test_file_entries_have_the_exact_shape_and_a_routable_url(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1))
    root, folder = _evidence_root(tmp_path, db)
    _evidence(folder, 1, {"s-1/run header #1.png": b"12345"})

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    (entry,) = detail["scenarios"][0]["files"]
    assert set(entry) == FILE_KEYS
    assert entry == {
        "path": "s-1/run header #1.png",
        "url": f"/qa/runs/{RUN_ID}/lane-1/s-1/run%20header%20%231.png",
        "lane_no": 1,
        "kind": "screenshot",
        "size": 5,
        "exists": True,
        "hash_ok": True,
        "mismatch_reason": None,
    }
    route = dashboard_server().qa_route(urlparse(entry["url"]).path)
    assert route is not None
    assert (route.run_id, route.lane) == (RUN_ID, ("lane-1", "s-1", "run header #1.png"))


def test_unsafe_capped_and_reserved_paths_are_dropped(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1))
    root, folder = _evidence_root(tmp_path, db)
    unsafe = [
        "../x.png", "s-1/../x.png", "s-1/.hidden.png", ".env", "s-1/a\\b.png", "s-1/nul\x00.png",
        "s-1/c1\x85.png", "s-1/tab\t.png", "s-1//x.png", "/abs.png", "", "x" * 201, "result.json",
        7, None,
    ]
    sha = "f" * 64
    listed = [{"path": path, "sha256": sha, "size": 1} for path in unsafe]
    listed += ["not-a-dict", {"path": "valid-000.log", "size": 1}]
    listed += [{"path": f"valid-{n:03}.log", "sha256": sha, "size": 1} for n in range(205)]
    _evidence(folder, 1, {}, listed=listed)

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    (lane,) = detail["lanes"]
    assert _paths(lane["files"]) == [f"valid-{n:03}.log" for n in range(200)]
    assert all(set(entry) == FILE_KEYS for entry in lane["files"])
    assert sha not in json.dumps(detail) and "sha256" not in json.dumps(detail)


def test_lane_level_files_and_manifest_presence(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1))
        _add_lane(connection, lane_id=_lane_id(2), slice_no=1, lane_no=2, scenarios=["qa-2"])
    root, folder = _evidence_root(tmp_path, db)
    _evidence(folder, 1, {
        "result.json": b"{}", "network.json": b"[]", "trace.zip": b"zip", "s-1/shot.png": b"png",
    })
    (folder / "lane-2").mkdir()

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    lane1, lane2 = detail["lanes"]
    assert lane1["manifest_present"] is True
    assert [(entry["path"], entry["kind"]) for entry in lane1["files"]] == [
        ("network.json", "log"), ("trace.zip", "trace"),
    ]
    assert (lane2["manifest_present"], lane2["files"]) == (False, [])
    assert _paths(detail["scenarios"][0]["files"]) == ["s-1/shot.png"]
    assert "result.json" not in json.dumps(detail)


def test_kinds_are_classified_from_qa_evidence(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1))
    root, folder = _evidence_root(tmp_path, db)
    _evidence(folder, 1, {
        "s-1/pass-test-output.txt": b"ok", "s-1/trace.zip": b"z", "s-1/console.log": b"l",
        "s-1/run.webm": b"v", "s-1/shot.png": b"p",
    })

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    assert {entry["path"]: entry["kind"] for entry in detail["scenarios"][0]["files"]} == {
        "s-1/console.log": "log",
        "s-1/pass-test-output.txt": "other",
        "s-1/run.webm": "video",
        "s-1/shot.png": "screenshot",
        "s-1/trace.zip": "trace",
    }


def test_retry_precedence_attaches_files_from_latest_lanes_head_first(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), lane_no=1, attempt=1, result=_reported(_item("s-1", "failed")))
        _add_lane(connection, lane_id=_lane_id(2), slice_no=1, lane_no=2, kind="regression")
        _add_lane(connection, lane_id=_lane_id(3), lane_no=3, attempt=2, result=_reported(_item("s-1", "verified")))
    root, folder = _evidence_root(tmp_path, db)
    _evidence(folder, 1, {"s-1/old.png": b"old", "network.json": b"[]"})
    _evidence(folder, 2, {"s-1/base.png": b"base"})
    _evidence(folder, 3, {"s-1/new.png": b"new"})

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    (qa1,) = detail["scenarios"]
    assert [(entry["path"], entry["lane_no"]) for entry in qa1["files"]] == [
        ("s-1/new.png", 3), ("s-1/base.png", 2),
    ]
    lane1 = next(lane for lane in detail["lanes"] if lane["lane_no"] == 1)
    assert [(entry["path"], entry["lane_no"]) for entry in lane1["files"]] == [("network.json", 1)]


def test_files_recycled_by_qa_evidence_read_as_missing(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "verified")))
    root, folder = _evidence_root(tmp_path, db)
    result = json.dumps({"lane": 1, "scenarios": [{"id": "s-1", "result": "verified"}]}).encode()
    _evidence(folder, 1, {
        "result.json": result, "s-1/shot.png": b"png!", "s-1/trace.zip": b"zipzip", "s-1/console.log": b"log",
    })
    with sqlite3.connect(db) as connection:
        recycled = recycle(connection, root=root, repo="maxharris1/factory", now=NOW)
    assert not (folder / "lane-1" / "s-1" / "trace.zip").exists(), recycled

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    files = {entry["path"]: entry for entry in detail["scenarios"][0]["files"]}
    assert {path: (e["exists"], e["size"], e["kind"], e["hash_ok"]) for path, e in files.items()} == {
        "s-1/console.log": (False, 3, "log", True),
        "s-1/shot.png": (True, 4, "screenshot", True),
        "s-1/trace.zip": (False, 6, "trace", True),
    }


def _lane_files(db: Path, root: Path) -> list[dict]:
    detail = _detail(db, evidence_root=root)
    assert detail is not None
    (lane,) = detail["lanes"]
    return lane["files"]


def _one_lane(tmp_path: Path) -> tuple[Path, Path, Path]:
    db = tmp_path / "orch.db"
    _seed(db, detail={})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1))
    root, folder = _evidence_root(tmp_path, db)
    return db, root, folder


def _status(entries: list[dict]) -> dict[str, tuple[bool, str | None]]:
    return {entry["path"]: (entry["hash_ok"], entry["mismatch_reason"]) for entry in entries}


def test_size_and_sha256_mismatches_mark_entries_not_ok(tmp_path: Path) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"a.log": b"a", "b.log": b"b", "c.log": b"c"}, mismatches=[
        {"path": "a.log", "reason": "size"}, {"path": "b.log", "reason": "sha256"},
    ])

    assert _status(_lane_files(db, root)) == {
        "a.log": (False, "size"), "b.log": (False, "sha256"), "c.log": (True, None),
    }


@pytest.mark.parametrize("order", [("size", "sha256"), ("sha256", "size")])
def test_sha256_takes_precedence_over_size(tmp_path: Path, order: tuple[str, str]) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"a.log": b"a"}, mismatches=[{"path": "a.log", "reason": reason} for reason in order])

    assert _status(_lane_files(db, root)) == {"a.log": (False, "sha256")}


PRECEDENCE = ("sha256", "size", "missing", "invalid network.json", "bad path")


@pytest.mark.parametrize("reasons", [
    ("size", "sha256", "missing"),
    tuple(reversed(PRECEDENCE)),
    *itertools.permutations(PRECEDENCE, 2),
], ids=", ".join)
def test_mixed_mismatches_follow_the_planned_precedence(tmp_path: Path, reasons: tuple[str, ...]) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"a.log": b"a"}, mismatches=[{"path": "a.log", "reason": reason} for reason in reasons])

    expected = min(reasons, key=PRECEDENCE.index)
    assert _status(_lane_files(db, root)) == {"a.log": (False, expected)}


@pytest.mark.parametrize("reason", ["missing", "size", "sha256", "bad path", "invalid network.json"])
def test_each_closed_enum_reason_is_reported(tmp_path: Path, reason: str) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"network.json": b"[]"}, mismatches=[{"path": "network.json", "reason": reason}])

    assert _status(_lane_files(db, root)) == {"network.json": (False, reason)}


@pytest.mark.parametrize("mismatches", [{}, "x", None, 7])
def test_a_mismatches_value_that_is_not_a_list_is_ignored(tmp_path: Path, mismatches: object) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"a.log": b"a"}, mismatches=mismatches)

    assert _status(_lane_files(db, root)) == {"a.log": (True, None)}


def test_unknown_or_malformed_mismatches_are_ignored(tmp_path: Path) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"a.log": b"a", "b.log": b"b"}, listed=[
        {"path": "../x", "size": 1}, {"path": ".env", "size": 1},
    ], mismatches=[
        {"path": "a.log", "reason": "SHA256"},
        {"path": "a.log", "reason": "evil<script>"},
        {"path": "a.log", "reason": 7},
        {"path": "a.log", "reason": None},
        {"path": "a.log"},
        {"path": ["a.log"], "reason": "sha256"},
        "a.log",
        ["b.log", "sha256"],
        {"path": "../x", "reason": "sha256"},
        {"path": ".env", "reason": "sha256"},
        {"path": "./b.log", "reason": "sha256"},
        {"path": "a.log/", "reason": "sha256"},
    ])

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    assert _status(detail["lanes"][0]["files"]) == {"a.log": (True, None), "b.log": (True, None)}
    assert "evil" not in json.dumps(detail) and "SHA256" not in json.dumps(detail)


def test_a_mismatch_for_an_unlisted_path_adds_no_entry(tmp_path: Path) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"a.log": b"a"}, mismatches=[{"path": "gone.png", "reason": "missing"}])

    assert _status(_lane_files(db, root)) == {"a.log": (True, None)}


def test_recycled_and_mismatched_files_combine(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "verified")))
    root, folder = _evidence_root(tmp_path, db)
    result = json.dumps({"lane": 1, "scenarios": [{"id": "s-1", "result": "verified"}]}).encode()
    _evidence(folder, 1, {
        "result.json": result, "s-1/shot.png": b"png!", "s-1/trace.zip": b"zipzip", "s-1/console.log": b"log",
    }, mismatches=[
        {"path": "s-1/trace.zip", "reason": "sha256"}, {"path": "s-1/shot.png", "reason": "sha256"},
    ])
    with sqlite3.connect(db) as connection:
        recycle(connection, root=root, repo="maxharris1/factory", now=NOW)
    assert not (folder / "lane-1" / "s-1" / "trace.zip").exists()

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    files = {entry["path"]: entry for entry in detail["scenarios"][0]["files"]}
    assert {path: (e["exists"], e["hash_ok"], e["mismatch_reason"]) for path, e in files.items()} == {
        "s-1/console.log": (False, True, None),
        "s-1/shot.png": (True, False, "sha256"),
        "s-1/trace.zip": (False, False, "sha256"),
    }


def _assert_confined(detail: dict, root: Path) -> None:
    entries = [entry for lane in detail["lanes"] for entry in lane["files"]]
    entries += [entry for scenario in detail["scenarios"] for entry in scenario["files"]]
    for entry in entries:
        assert entry["url"].startswith(f"/qa/runs/{RUN_ID}/lane-{entry['lane_no']}/")
        assert ".." not in entry["path"].split("/") and not entry["path"].startswith("/")
        if entry["exists"]:
            lane_dir = root / "maxharris1" / "factory" / "4388" / RUN_ID / f"lane-{entry['lane_no']}"
            assert (lane_dir / entry["path"]).resolve().is_relative_to(root)


def _no_files(detail: dict | None) -> None:
    assert detail is not None
    assert [(lane["manifest_present"], lane["files"]) for lane in detail["lanes"]] == [(False, [])]


@pytest.mark.parametrize("linked", ["root", "run folder"])
def test_a_symlinked_evidence_root_or_run_folder_yields_no_files(tmp_path: Path, linked: str) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"a.log": b"a"})
    if linked == "root":
        link = tmp_path / "root-link"
        link.symlink_to(root, target_is_directory=True)
        _no_files(_detail(db, evidence_root=link))
    else:
        moved = tmp_path / "elsewhere"
        folder.rename(moved)
        folder.symlink_to(moved, target_is_directory=True)
        _no_files(_detail(db, evidence_root=root))


@pytest.mark.parametrize("linked", ["lane", "manifest"])
def test_a_symlinked_lane_dir_or_manifest_reads_as_absent(tmp_path: Path, linked: str) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 2, {"a.log": b"a"})
    if linked == "lane":
        (folder / "lane-1").symlink_to(folder / "lane-2", target_is_directory=True)
    else:
        (folder / "lane-1").mkdir()
        (folder / "lane-1" / "manifest.json").symlink_to(folder / "lane-2" / "manifest.json")

    _no_files(_detail(db, evidence_root=root))


def test_a_hardlinked_manifest_reads_as_absent(tmp_path: Path) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"a.log": b"a"})
    os.link(folder / "lane-1" / "manifest.json", tmp_path / "manifest-copy.json")

    _no_files(_detail(db, evidence_root=root))


def test_symlinked_and_hardlinked_files_read_as_missing(tmp_path: Path) -> None:
    db, root, folder = _one_lane(tmp_path)
    outside = tmp_path / "secret.log"
    outside.write_bytes(b"secret contents")
    _evidence(folder, 1, {"plain.log": b"plain"}, listed=[
        {"path": "linked.log", "size": 3}, {"path": "hard.log", "size": 4},
    ])
    (folder / "lane-1" / "linked.log").symlink_to(outside)
    os.link(outside, folder / "lane-1" / "hard.log")

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    files = detail["lanes"][0]["files"]
    assert {e["path"]: (e["exists"], e["size"]) for e in files} == {
        "plain.log": (True, 5), "linked.log": (False, 3), "hard.log": (False, 4),
    }
    assert "secret" not in json.dumps(detail)
    _assert_confined(detail, root)


def test_traversal_and_dot_paths_never_escape(tmp_path: Path) -> None:
    db, root, folder = _one_lane(tmp_path)
    (folder / "x.png").write_bytes(b"beside the lane")
    (folder / ".hidden").write_bytes(b"h")
    _evidence(folder, 1, {"ok.log": b"ok"}, listed=[
        {"path": "../x.png", "size": 1}, {"path": "s-1/../../x.png", "size": 1},
        {"path": "../.hidden", "size": 1}, {"path": ".hidden", "size": 1}, {"path": "s-1/.git/config", "size": 1},
    ])
    (folder / "lane-1" / ".hidden").write_bytes(b"dot")
    (folder / "lane-1" / "s-1" / ".git").mkdir(parents=True)
    (folder / "lane-1" / "s-1" / ".git" / "config").write_bytes(b"cfg")

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    assert _paths(detail["lanes"][0]["files"]) == ["ok.log"]
    _assert_confined(detail, root)


@pytest.mark.parametrize("where", ["outside", "dotdot", "etc"])
def test_an_escaped_evidence_dir_yields_no_files(tmp_path: Path, where: str) -> None:
    db, root, _folder = _one_lane(tmp_path)
    outside = tmp_path / "outside" / "maxharris1" / "factory" / "4388" / RUN_ID
    outside.mkdir(parents=True)
    _evidence(outside, 1, {"a.log": b"a"})
    evidence_dir = {
        "outside": str(outside.resolve()),
        "dotdot": f"{root}/../outside/maxharris1/factory/4388/{RUN_ID}",
        "etc": "/etc",
    }[where]
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE qa_runs SET evidence_dir = ? WHERE run_id = ?", (evidence_dir, RUN_ID))

    _no_files(_detail(db, evidence_root=root))


@pytest.mark.parametrize("manifest", [None, b"{not json", b"[]", b"oversized"])
def test_missing_corrupt_or_oversized_manifest_reads_as_absent(tmp_path: Path, manifest: bytes | None) -> None:
    db, root, folder = _one_lane(tmp_path)
    _evidence(folder, 1, {"a.log": b"a"})
    path = folder / "lane-1" / "manifest.json"
    if manifest is None:
        path.unlink()
    elif manifest == b"oversized":
        valid = {"files": [{"path": "a.log", "size": 1}], "pad": "x" * MANIFEST_CAP}
        path.write_text(json.dumps(valid))
    else:
        path.write_bytes(manifest)

    _no_files(_detail(db, evidence_root=root))


def test_more_than_200_real_files_cap_at_200(tmp_path: Path) -> None:
    db, root, folder = _one_lane(tmp_path)
    outside = tmp_path / "secret.log"
    outside.write_bytes(b"secret")
    _evidence(folder, 1, {f"f-{n:03}.log": b"x" for n in range(230)}, listed=[{"path": "z-link.log", "size": 6}])
    (folder / "lane-1" / "z-link.log").symlink_to(outside)

    detail = _detail(db, evidence_root=root)

    assert detail is not None
    files = detail["lanes"][0]["files"]
    assert _paths(files) == [f"f-{n:03}.log" for n in range(200)]
    assert all(entry["exists"] for entry in files)
    _assert_confined(detail, root)


SIGNED_S3 = (
    "https://bucket.s3.amazonaws.com/qa/shot.png?"
    "X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=AKIAIOSFODNN7EXAMPLE"
    "&X-Amz-Signature=0123456789abcdef0123456789abcdef"
)
SIGNED_GCS = "https://storage.googleapis.com/bucket/shot.png?GoogleAccessId=svc&Signature=secret123"
NEW_HEAD = "9999999999abcdef9999999999abcdef99999999"


def _write_exploration(
    folder: Path,
    lane_no: int,
    payload: object,
    *,
    extra_files: dict[str, bytes] | None = None,
) -> Path:
    exp_dir = folder / f"lane-{lane_no}" / "exploration"
    exp_dir.mkdir(parents=True, exist_ok=True)
    record = exp_dir / "exploration.json"
    if isinstance(payload, bytes):
        record.write_bytes(payload)
    else:
        record.write_text(json.dumps(payload), encoding="utf-8")
    for rel, data in (extra_files or {}).items():
        path = exp_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return record


def test_evidence_summary_exposes_claim_observations_replay_before_after_environment_and_separate_exploration(
    tmp_path: Path,
) -> None:
    db = tmp_path / "orch.db"
    live = [
        {
            "id": "qa-1",
            "criterion": "ac-1",
            "steps": "1. Open the run page.\n2. Inspect the header.",
            "passes": "The run header shows the verdict.",
            "pack": "dashboard",
            "saves": ["after-screenshot.png"],
            "target": {
                "board": "RunPage",
                "state": "default",
                "fidelity": "exact",
                "assets": [{"role": "still", "version": "abc1234", "path": "docs/design/run-page.png"}],
            },
        },
        {
            "id": "qa-2",
            "criterion": "ac-2",
            "steps": "Open the new drawer list.",
            "passes": "Drawer renders cleanly.",
            "pack": None,
            "saves": ["before-screenshot.png", "after-screenshot.png"],
        },
    ]
    finding = {
        "tag": "[blocking]",
        "steps": "Open the run page on mobile.",
        "expected": "Verdict badge stays inside viewport.",
        "observed": "Badge clipped on right edge, failed 2 of 2.",
    }
    _seed(
        db,
        detail={
            "pr_number": 4943,
            "base_commit": BASE,
            "live": live,
            "new": ["qa-2"],
            "exploration": {
                "minutes": 5,
                "actions": 4,
                "action": "read",
                "consequences": ["hidden-content"],
                "fixtures": ["long-list"],
                "reset": "scripts/reset.sh",
            },
            "environment_manifest": {
                "origin": "dispatched",
                "lane": "lane-1",
                "run_id": RUN_ID,
                "complete": True,
                "parity": True,
                "capabilities": {"app-services": "measured", "browser": "measured", "fixtures": "measured"},
                "missing_optional": {"browser:console": "unavailable"},
                "untestable": {},
                "scratch": ["/tmp/lane-1/secret-host-path"],
            },
        },
    )
    with sqlite3.connect(db) as connection:
        _add_lane(
            connection,
            lane_id=_lane_id(1),
            slice_no=0,
            lane_no=1,
            kind="head",
            scenarios=["qa-1", "qa-2"],
            result={
                "status": "ISSUES",
                "method": "verify-factory",
                "boot_seconds": 9.5,
                "doctor": "healthy",
                "cpus": 4,
                "memory": 8192,
                "scenarios": [
                    _item(
                        "s-1",
                        "failed",
                        observed="Verdict badge clipped by 10px.",
                        findings=[finding],
                        visual={"target": "RunPage/default", "comparison": "compared", "drift": "beyond-tolerance"},
                    ),
                    _item("s-2", "verified", observed="Drawer opened with expected rows."),
                ],
            },
        )
        _add_telemetry(connection, job_id=_lane_id(1), elapsed_seconds=30.0, replay_dir="/srv/replay/l1", has_browser=1)
        _add_lane(
            connection,
            lane_id=_lane_id(2),
            slice_no=1,
            lane_no=2,
            kind="base-check",
            scenarios=["qa-1"],
            result={
                "status": "PASS",
                "method": "verify-factory",
                "boot_seconds": 8.0,
                "doctor": "healthy",
                "scenarios": [_item("s-1", "verified", observed="Verdict badge fit cleanly on base.")],
            },
        )
    root, folder = _evidence_root(tmp_path, db)
    _evidence(
        folder,
        1,
        {
            "s-1/after-screenshot.png": b"head-shot-1",
            "s-2/before-screenshot.png": b"head-before-2",
            "s-2/after-screenshot.png": b"head-after-2",
            "exploration/probe-1.png": b"probe-png",
        },
    )
    _evidence(folder, 2, {"s-1/after-screenshot.png": b"base-shot-1"})
    _write_exploration(
        folder,
        1,
        {
            "run_id": RUN_ID,
            "lane": 1,
            "commit": HEAD,
            "started_at": "2026-12-14T10:00:00+00:00",
            "ended_at": "2026-12-14T10:02:00+00:00",
            "stopped": "charter-done",
            "observations": [
                {
                    "probe": "list-filter-clear",
                    "steps": ["Reload with empty filter", "Press Enter twice"],
                    "observed": "Flash of empty table before rows appear.",
                    "counterevidence": "Loading placeholder briefly disappears.",
                    "artifacts": ["exploration/probe-1.png", "../outside.png", SIGNED_S3],
                }
            ],
            "reset": {"command": "scripts/reset.sh", "exit_code": 0},
        },
    )

    detail = _detail(db, evidence_root=root, now=NOW)

    assert detail is not None
    dumped = json.dumps(detail)
    assert HEAD not in dumped and BASE not in dumped
    assert "/tmp/lane-1/secret-host-path" not in dumped
    assert "X-Amz-Signature" not in dumped and "outside.png" not in dumped
    assert not [text for text in _strings(detail) if re.search(r"[0-9a-f]{40}", text)]

    ev = detail["evidence"]
    assert (ev["standing"], ev["current_proof"], ev["reason"]) == ("current", True, None)
    assert ev["tested_head_short"] == HEAD[:12]
    assert ev["tested_head_parts"] == [HEAD[:20], HEAD[20:]]
    assert ev["base_head_short"] == BASE[:12]
    assert ev["superseded_by_head_short"] is None

    env = ev["environment"]
    assert (env["runner"], env["scope"], env["arm"]) == ("claude-cloud", "full", "primary")
    assert env["methods"] == ["verify-factory"]
    assert (env["has_browser"], env["has_replay"]) == (True, True)
    assert env["manifest"] == {
        "origin": "dispatched",
        "complete": True,
        "parity": True,
        "capabilities": {"app-services": "measured", "browser": "measured", "fixtures": "measured"},
        "missing_optional": {"browser:console": "unavailable"},
        "untestable": {},
    }
    assert [(l["lane_no"], l["cpus"], l["memory_mb"]) for l in env["lanes"]] == [(1, 4, 8192), (2, None, None)]

    s1, s2 = ev["scenarios"]
    assert (s1["id"], s1["criterion"], s1["tested_head_short"], s1["current_proof"]) == ("qa-1", "ac-1", HEAD[:12], True)
    assert s1["claim"] == "The run header shows the verdict."
    assert s1["replay_steps"] == ["1. Open the run page.", "2. Inspect the header."]
    assert s1["observations"] == {
        "head": "Verdict badge clipped by 10px.",
        "base": "Verdict badge fit cleanly on base.",
        "base_result": "verified",
        "base_kind": "base-check",
    }
    assert s1["counterexamples"] == [finding]
    assert s1["before"] == {
        "available": True,
        "current_proof": True,
        "status": "available",
        "source": "base-lane",
        "path": "s-1/after-screenshot.png",
        "url": f"/qa/runs/{RUN_ID}/lane-2/s-1/after-screenshot.png",
        "lane_no": 2,
        "kind": "screenshot",
        "unavailable_reason": None,
    }
    assert s1["after"] == {
        "available": True,
        "current_proof": True,
        "status": "available",
        "source": "head-lane",
        "path": "s-1/after-screenshot.png",
        "url": f"/qa/runs/{RUN_ID}/lane-1/s-1/after-screenshot.png",
        "lane_no": 1,
        "kind": "screenshot",
        "unavailable_reason": None,
    }
    assert s1["visual"] == {
        "target": "RunPage/default",
        "fidelity": "exact",
        "advisory": False,
        "comparison": "compared",
        "drift": "beyond-tolerance",
        "unavailable_reason": None,
    }
    assert s1["unavailable_artifacts"] == []

    assert s2["before"]["source"] == "head-lane"
    assert s2["before"]["url"] == f"/qa/runs/{RUN_ID}/lane-1/s-2/before-screenshot.png"
    assert s2["after"]["url"] == f"/qa/runs/{RUN_ID}/lane-1/s-2/after-screenshot.png"

    exp = ev["exploratory"]
    assert (exp["advisory"], exp["affects_verdict"]) == (True, False)
    [lane] = exp["lanes"]
    assert (lane["stage"], lane["status"], lane["stage_reason"]) == ("requested", "skipped", "no runnable probe")
    assert exp["findings"] == []
    assert [f["tag"] for f in detail["scenarios"][0]["findings"]] == ["[blocking]"]
    assert detail["scenarios"][1]["findings"] == []


def test_unavailable_artifacts_explain_why_for_recycled_mismatched_missing_and_visual_gaps(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    live = [
        {
            "id": "qa-1",
            "criterion": "ac-1",
            "steps": "Check recycled file and visual target gap.",
            "passes": "All files intact.",
            "target": {
                "board": "Card",
                "state": "open",
                "unavailable": [{"kind": "missing", "detail": "still not exported"}],
            },
        },
        {
            "id": "qa-2",
            "criterion": "ac-2",
            "steps": "Check mismatched screenshot against valid visual target.",
            "passes": "Matches visual target.",
            "target": {
                "board": "Panel",
                "state": "directional",
                "fidelity": "directional",
                "assets": [{"role": "still", "version": "abc1234", "path": "docs/design/panel.png"}],
            },
        },
        {
            "id": "qa-3",
            "criterion": "ac-3",
            "steps": "Check new scenario.",
            "passes": "New scenario passes.",
        },
    ]
    _seed(db, detail={"live": live, "new": ["qa-3"]})
    with sqlite3.connect(db) as connection:
        _add_lane(
            connection,
            lane_id=_lane_id(1),
            scenarios=["qa-1", "qa-2", "qa-3"],
            result=_reported(
                _item(
                    "s-1",
                    "verified",
                    observed="ok",
                    visual={"target": "Card/open", "comparison": "compared", "drift": "none"},
                ),
                _item(
                    "s-2",
                    "verified",
                    observed="ok",
                    visual={"target": "Panel/directional", "comparison": "compared", "drift": "advisory"},
                ),
                _item("s-3", "verified", observed="ok"),
            ),
        )
    root, folder = _evidence_root(tmp_path, db)
    _evidence(
        folder,
        1,
        {"s-1/trace.zip": b"zip", "s-2/after-screenshot.png": b"bad-hash"},
        mismatches=[{"path": "s-2/after-screenshot.png", "reason": "sha256"}],
    )
    (folder / "lane-1" / "s-1" / "trace.zip").unlink()

    detail = _detail(db, evidence_root=root, now=NOW)

    assert detail is not None
    s1, s2, s3 = detail["evidence"]["scenarios"]
    assert s1["before"]["available"] is False
    assert s1["before"]["source"] == "visual-target"
    assert "still not exported" in s1["before"]["unavailable_reason"]
    assert s1["visual"]["comparison"] == "unavailable"
    assert "still not exported" in s1["visual"]["unavailable_reason"]
    assert s1["unavailable_artifacts"] == [
        {"path": "s-1/trace.zip", "lane_no": 1, "status": "missing", "reason": "artifact recycled or missing on disk"}
    ]

    assert s2["before"]["available"] is True
    assert s2["before"]["source"] == "visual-target"
    assert s2["before"]["path"] == "docs/design/panel.png"
    assert s2["before"]["url"] is None
    assert s2["after"]["available"] is False
    assert s2["after"]["current_proof"] is False
    assert s2["after"]["status"] == "mismatched"
    assert s2["after"]["url"] is None
    assert "sha256" in s2["after"]["unavailable_reason"]
    assert s2["visual"]["comparison"] == "unavailable"
    assert s2["visual"]["advisory"] is True
    assert "sha256" in s2["visual"]["unavailable_reason"]
    assert [(u["path"], u["status"]) for u in s2["unavailable_artifacts"]] == [
        ("s-2/after-screenshot.png", "mismatched"),
    ]

    assert s3["before"]["available"] is False
    assert "new scenario" in s3["before"]["unavailable_reason"]
    assert s3["after"]["available"] is False
    assert "no after screenshot" in s3["after"]["unavailable_reason"]


def test_superseded_head_cannot_be_presented_as_current_proof(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "verified", observed="ok")))
    root, folder = _evidence_root(tmp_path, db)
    _evidence(folder, 1, {"s-1/after-screenshot.png": b"png"})

    moved = _detail(db, evidence_root=root, current_head=NEW_HEAD, now=NOW)
    assert moved is not None
    assert moved["evidence"]["standing"] == "superseded"
    assert moved["evidence"]["current_proof"] is False
    assert moved["evidence"]["superseded_by_head_short"] == NEW_HEAD[:12]
    assert moved["evidence"]["reason"]
    (s1,) = moved["evidence"]["scenarios"]
    assert s1["current_proof"] is False
    assert s1["after"]["current_proof"] is False
    assert s1["after"]["status"] == "superseded"
    assert NEW_HEAD not in json.dumps(moved)

    newer_run = "f" * 32
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
            "started_at) VALUES (?, 'maxharris1/factory', '4388', ?, 3, 'full', 'claude-cloud', 'primary', "
            "'b', 'running', ?)",
            (newer_run, NEW_HEAD, NOW - 100),
        )
    superseded_by_row = _detail(db, evidence_root=root, now=NOW)
    assert superseded_by_row is not None
    assert superseded_by_row["evidence"]["standing"] == "superseded"
    assert superseded_by_row["evidence"]["current_proof"] is False
    assert superseded_by_row["evidence"]["superseded_by_head_short"] == NEW_HEAD[:12]

    stale_db = tmp_path / "stale.db"
    _seed(stale_db, detail={"live": LIVE[:1]}, state="stale")
    stale = _detail(stale_db, now=NOW)
    assert stale is not None
    assert stale["evidence"]["standing"] == "superseded"
    assert stale["evidence"]["current_proof"] is False
    assert "stale" in stale["evidence"]["reason"]


def _local_pass(tmp_path: Path, db: Path) -> tuple[Path, Path]:
    _seed(db, detail={"live": LIVE[:1]})
    result = {**_reported(_item("s-1", "verified", observed="ok")), "status": "PASS"}
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE qa_runs SET result = 'PASS', cause = NULL WHERE run_id = ?", (RUN_ID,))
        _add_lane(connection, lane_id=_lane_id(1), result=result)
    root, folder = _evidence_root(tmp_path, db)
    _evidence(folder, 1, {
        "s-1/after-screenshot.png": b"png", "s-1/pass-test-output.txt": b"ok",
        "result.json": json.dumps(result).encode(),
    })
    return root, folder / "lane-1"


def _leave_only_manifest(lane: Path) -> None:
    (lane / "s-1/after-screenshot.png").unlink()
    (lane / "s-1/pass-test-output.txt").unlink()
    (lane / "result.json").unlink()


def _assert_local_pass(detail: dict) -> None:
    evidence = detail["evidence"]
    assert evidence["standing"] == "current"
    assert evidence["current_proof"] is True
    assert "evidence pruned from storage" not in _strings(detail)
    files = detail["scenarios"][0]["files"]
    assert _paths(files) == ["s-1/after-screenshot.png", "s-1/pass-test-output.txt"]
    for entry in files:
        assert entry["exists"] is True
        assert entry["url"] == f"/qa/runs/{RUN_ID}/lane-1/{entry['path']}"
    after = evidence["scenarios"][0]["after"]
    assert after["status"] == "available"
    assert after["url"] == files[0]["url"]


def test_bucket_deleted_run_with_local_files_stays_current(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    root, _ = _local_pass(tmp_path, db)
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE qa_runs SET bucket_deleted_at = ? WHERE run_id = ?", (NOW - 5, RUN_ID))

    detail = _detail(db, evidence_root=root, now=NOW)
    assert detail is not None
    _assert_local_pass(detail)


@pytest.mark.parametrize("local", ["manifests", "missing", "no-root"])
def test_bucket_deleted_run_without_local_artifacts_is_pruned(tmp_path: Path, local: str) -> None:
    db = tmp_path / "orch.db"
    root, lane = _local_pass(tmp_path, db)
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE qa_runs SET bucket_deleted_at = ? WHERE run_id = ?", (NOW - 5, RUN_ID))
    if local == "manifests":
        _leave_only_manifest(lane)
    elif local == "missing":
        lane.parent.rename(root / "moved")

    detail = _detail(db, evidence_root=None if local == "no-root" else root, now=NOW)
    assert detail is not None
    evidence = detail["evidence"]
    assert evidence["standing"] == "expired"
    assert evidence["reason"] == "evidence pruned from storage"
    assert evidence["current_proof"] is False
    assert evidence["scenarios"][0]["after"]["status"] == "pruned"
    assert evidence["scenarios"][0]["after"]["url"] is None
    if local == "manifests":
        assert detail["scenarios"][0]["files"][0]["exists"] is False


def test_expired_object_and_retention_expiry_cannot_be_current_proof(tmp_path: Path) -> None:
    db = tmp_path / "expired-obj.db"
    _seed(db, detail={"live": LIVE[:1]})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "verified", observed="ok")))
    root, folder = _evidence_root(tmp_path, db)
    _evidence(
        folder,
        1,
        {"s-1/after-screenshot.png": b"png"},
    )
    manifest_path = folder / "lane-1" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][0]["expires_at"] = int(NOW - 10)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    detail = _detail(db, evidence_root=root, now=NOW)
    assert detail is not None
    assert detail["evidence"]["standing"] == "expired"
    assert detail["evidence"]["current_proof"] is False
    (s1,) = detail["evidence"]["scenarios"]
    assert s1["current_proof"] is False
    assert s1["after"]["available"] is False
    assert s1["after"]["current_proof"] is False
    assert s1["after"]["status"] == "expired"
    assert s1["after"]["url"] is None
    assert "expired" in s1["after"]["unavailable_reason"]
    assert detail["scenarios"][0]["files"][0]["exists"] is False

    assert qa_evidence.RETENTION == 30 * 86400
    ret_db = tmp_path / "retention.db"
    _seed(ret_db, detail={"live": LIVE[:1]})
    closed_expired = NOW - 31 * 86400
    with sqlite3.connect(ret_db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "verified", observed="ok")))
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, closed_at) "
            "VALUES ('maxharris1/factory', '4388', 'merged', ?)",
            (closed_expired,),
        )
    ret_root, ret_folder = _evidence_root(tmp_path / "ret", ret_db)
    _evidence(ret_folder, 1, {"s-1/after-screenshot.png": b"png"})
    with _connect(ret_db) as connection:
        ret_state = db_proof_state(connection, RUN_ID, now=NOW)
    assert ret_state is not None
    assert ret_state.retention_expiry == closed_expired + 30 * 86400
    expired = _detail(ret_db, evidence_root=ret_root, now=NOW)
    assert expired is not None
    assert expired["evidence"]["standing"] == "expired"
    assert expired["evidence"]["current_proof"] is False
    assert expired["evidence"]["scenarios"][0]["after"]["status"] == "expired"
    assert expired["evidence"]["scenarios"][0]["after"]["url"] is None
    assert expired["scenarios"][0]["files"][0]["exists"] is False

    kept_db = tmp_path / "retention-kept.db"
    _seed(kept_db, detail={"live": LIVE[:1]})
    closed_recent = NOW - 10 * 86400
    with sqlite3.connect(kept_db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "verified", observed="ok")))
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, closed_at) "
            "VALUES ('maxharris1/factory', '4388', 'merged', ?)",
            (closed_recent,),
        )
    kept_root, kept_folder = _evidence_root(tmp_path / "ret-kept", kept_db)
    _evidence(kept_folder, 1, {"s-1/after-screenshot.png": b"png"})
    with _connect(kept_db) as connection:
        kept_state = db_proof_state(connection, RUN_ID, now=NOW)
    assert kept_state is not None
    assert kept_state.retention_expiry == closed_recent + 30 * 86400
    kept = _detail(kept_db, evidence_root=kept_root, now=NOW)
    assert kept is not None
    assert kept["evidence"]["standing"] != "expired"
    assert kept["evidence"]["current_proof"] is True
    assert kept["scenarios"][0]["files"][0]["exists"] is True


def test_signed_urls_are_never_exposed_or_persisted_and_confinement_holds_for_exploration(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(
        db,
        detail={
            "live": [
                {
                    "id": "qa-1",
                    "criterion": "ac-1",
                    "steps": f"Open {SIGNED_S3}",
                    "passes": f"Matches {SIGNED_GCS}",
                    "target": {
                        "board": "B",
                        "state": "s",
                        "assets": [{"role": "still", "version": "1234", "url": SIGNED_S3}],
                    },
                }
            ],
            "design_refs": ["https://example.com/design", SIGNED_S3, SIGNED_GCS],
            "exploration": {"minutes": 5, "actions": 2, "action": "read", "consequences": [], "fixtures": []},
        },
    )
    with sqlite3.connect(db) as connection:
        _add_lane(
            connection,
            lane_id=_lane_id(1),
            result=_reported(_item("s-1", "verified", observed=f"fetched {SIGNED_S3}")),
        )
        _add_lane(
            connection,
            lane_id=_lane_id(2),
            slice_no=1,
            lane_no=2,
            kind="base-check",
            result=_reported(_item("s-1", "verified")),
        )
    root, folder = _evidence_root(tmp_path, db)
    _evidence(folder, 1, {"s-1/after-screenshot.png": b"png"}, listed=[])
    manifest_path = folder / "lane-1" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][0]["url"] = SIGNED_S3
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    outside = tmp_path / "outside-exp.json"
    outside.write_text(
        json.dumps({
            "run_id": RUN_ID,
            "lane": 1,
            "commit": HEAD,
            "started_at": "2026-12-14T10:00:00+00:00",
            "ended_at": "2026-12-14T10:01:00+00:00",
            "stopped": "charter-done",
            "observations": [{"probe": "secret", "steps": ["s"], "observed": "leaked", "counterevidence": None}],
        }),
        encoding="utf-8",
    )
    (folder / "lane-1" / "exploration").mkdir()
    (folder / "lane-1" / "exploration" / "exploration.json").symlink_to(outside)
    _write_exploration(
        folder,
        2,
        {
            "run_id": RUN_ID,
            "lane": 2,
            "commit": BASE,
            "started_at": "2026-12-14T10:00:00+00:00",
            "ended_at": "2026-12-14T10:01:00+00:00",
            "stopped": "charter-done",
            "observations": [{"probe": "base-probe", "steps": ["s"], "observed": "ignored", "counterevidence": None}],
        },
    )

    before_db_bytes = db.read_bytes()
    detail = _detail(db, evidence_root=root, now=NOW)
    assert db.read_bytes() == before_db_bytes
    assert detail is not None
    text = json.dumps(detail)
    for forbidden in ("X-Amz-Signature", "X-Amz-Credential", "GoogleAccessId", "secret123", "leaked", "base-probe"):
        assert forbidden not in text
    assert detail["design_refs"] == ["https://example.com/design"]
    assert detail["evidence"]["scenarios"][0]["after"]["url"] == f"/qa/runs/{RUN_ID}/lane-1/s-1/after-screenshot.png"
    assert detail["evidence"]["scenarios"][0]["before"]["available"] is False
    assert detail["evidence"]["exploratory"]["findings"] == []
    [lane] = detail["evidence"]["exploratory"]["lanes"]
    assert (lane["stage"], lane["status"], lane["stage_reason"]) == (
        "requested", "skipped", "fixture reset is not configured"
    )
    assert set(detail["scenarios"][0]["files"][0]) == FILE_KEYS


def test_unscoped_exploration_is_hidden_and_lane_commit_mismatch_preserved(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    live = [
        {**LIVE[0], "steps": "Open the saved items list."},
        LIVE[1],
    ]
    _seed(
        db,
        detail={
            "live": live,
            "exploration": {
                "minutes": 5,
                "actions": 2,
                "action": "read",
                "consequences": ["hidden-content"],
                "fixtures": ["long-list"],
                "reset": "reset.sh",
            },
        },
    )
    with sqlite3.connect(db) as connection:
        _add_lane(
            connection,
            lane_id=_lane_id(1),
            slice_no=0,
            lane_no=1,
            scenarios=["qa-1"],
            commit_sha=HEAD,
            result=_reported(_item("s-1", "verified", observed="ok")),
        )
        _add_lane(
            connection,
            lane_id=_lane_id(2),
            slice_no=1,
            lane_no=2,
            scenarios=["qa-2"],
            commit_sha=NEW_HEAD,
            result=_reported(_item("s-2", "verified", observed="ok")),
        )
    root, folder = _evidence_root(tmp_path, db)
    _evidence(folder, 1, {"s-1/after-screenshot.png": b"png", "exploration/kept.png": b"p"})
    _evidence(folder, 2, {"s-2/after-screenshot.png": b"png"})
    _write_exploration(
        folder,
        1,
        {
            "run_id": RUN_ID,
            "lane": 1,
            "commit": HEAD,
            "started_at": "2026-12-14T10:00:00+00:00",
            "ended_at": "2026-12-14T10:01:00+00:00",
            "stopped": "charter-done",
            "observations": [
                {
                    "probe": probe,
                    "steps": [f"use {TOKEN} at /Users/x/file\x00 {SIGNED_S3}"],
                    "observed": f"saw {AWS_KEY} in /home/runner/work/secret",
                    "counterevidence": f"contradicts {TOKEN}",
                    "artifacts": ["exploration/kept.png", "exploration/missing.png"],
                }
                for probe in ("list-last-item", "list-filter-clear", "list-last-item", "list-filter-clear")
            ],
            "reset": {"command": "reset.sh", "exit_code": 1},
        },
    )
    _write_exploration(
        folder,
        2,
        {
            "run_id": RUN_ID,
            "lane": 2,
            "commit": HEAD,
            "started_at": "2026-12-14T10:00:00+00:00",
            "ended_at": "2026-12-14T10:01:00+00:00",
            "stopped": "charter-done",
            "observations": [{"probe": "wrong-commit", "steps": ["s"], "observed": "o", "counterevidence": None}],
        },
    )

    detail = _detail(db, evidence_root=root, now=NOW)

    assert detail is not None
    dumped = json.dumps(detail)
    for leaked in (TOKEN, AWS_KEY, "/Users/", "/home/runner", "X-Amz-Signature", "wrong-commit"):
        assert leaked not in dumped
    s1, s2 = detail["evidence"]["scenarios"]
    assert s1["current_proof"] is True
    assert s2["current_proof"] is False
    assert s2["proof_reason"] == "lane commit does not match run head"
    assert s2["after"]["status"] == "superseded"
    assert s2["after"]["current_proof"] is False

    exp = detail["evidence"]["exploratory"]
    assert exp["findings"] == []
    assert [(lane["lane_no"], lane["stage"], lane["status"], lane["stage_reason"]) for lane in exp["lanes"]] == [
        (1, "requested", "skipped", "no runnable probe"),
        (2, "requested", "skipped", "no runnable probe"),
    ]


def test_superseded_head_covers_carry_forward_waivers_and_distinguishes_same_head_reruns(tmp_path: Path) -> None:
    # f-1: A later scope='none' carry-forward row for a newer head supersedes the original run.
    db_carry = tmp_path / "carry.db"
    _seed(db_carry, detail={"live": LIVE[:1]})
    with sqlite3.connect(db_carry) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "verified", observed="ok")))
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
            "result, reason, started_at, finished_at) "
            "VALUES (?, 'maxharris1/factory', '4388', ?, 3, 'none', 'claude-cloud', 'primary', NULL, 'reported', "
            "'PASS', ?, ?, ?)",
            ("e" * 32, NEW_HEAD, "carried:" + RUN_ID, NOW - 100, NOW - 100),
        )
    root_carry, folder_carry = _evidence_root(tmp_path / "carry-ev", db_carry)
    _evidence(folder_carry, 1, {"s-1/after-screenshot.png": b"png"})
    carried = _detail(db_carry, evidence_root=root_carry, now=NOW)
    assert carried is not None
    assert carried["evidence"]["standing"] == "superseded"
    assert carried["evidence"]["current_proof"] is False
    assert carried["evidence"]["superseded_by_head_short"] == NEW_HEAD[:12]
    assert carried["evidence"]["scenarios"][0]["current_proof"] is False
    assert carried["evidence"]["scenarios"][0]["after"]["current_proof"] is False
    assert carried["evidence"]["scenarios"][0]["after"]["status"] == "superseded"

    # A later scope='none' row or shootout/running row on the SAME head does NOT supersede the primary run,
    # whereas a later reported non-none rerun on the same head and arm DOES supersede it.
    db_same = tmp_path / "same.db"
    _seed(db_same, detail={"live": LIVE[:1]})
    with sqlite3.connect(db_same) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "verified", observed="ok")))
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
            "result, reason, started_at, finished_at) "
            "VALUES (?, 'maxharris1/factory', '4388', ?, 2, 'none', 'alt-runner', 'primary', NULL, 'reported', "
            "'PASS', ?, ?, ?)",
            ("d" * 32, HEAD, "carried:" + RUN_ID, NOW - 200, NOW - 200),
        )
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
            "result, started_at, finished_at) "
            "VALUES (?, 'maxharris1/factory', '4388', ?, 2, 'full', 'alt-runner', 'shootout', 's1', 'reported', "
            "'PASS', ?, ?)",
            ("c" * 32, HEAD, NOW - 150, NOW - 140),
        )
    root_same, folder_same = _evidence_root(tmp_path / "same-ev", db_same)
    _evidence(folder_same, 1, {"s-1/after-screenshot.png": b"png"})
    still_current = _detail(db_same, evidence_root=root_same, now=NOW)
    assert still_current is not None
    assert still_current["evidence"]["standing"] == "current"
    assert still_current["evidence"]["current_proof"] is True

    with sqlite3.connect(db_same) as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
            "result, started_at, finished_at) "
            "VALUES (?, 'maxharris1/factory', '4388', ?, 3, 'full', 'alt-runner-2', 'primary', 'r2', 'reported', "
            "'PASS', ?, ?)",
            ("b" * 32, HEAD, NOW - 100, NOW - 90),
        )
    rerun = _detail(db_same, evidence_root=root_same, now=NOW)
    assert rerun is not None
    assert rerun["evidence"]["standing"] == "superseded"
    assert rerun["evidence"]["current_proof"] is False
    assert rerun["evidence"]["superseded_by_head_short"] is None

    # A qa_waivers row for a newer head also supersedes the earlier run.
    db_waived = tmp_path / "waived.db"
    _seed(db_waived, detail={"live": LIVE[:1]})
    with sqlite3.connect(db_waived) as connection:
        _add_lane(connection, lane_id=_lane_id(1), result=_reported(_item("s-1", "verified", observed="ok")))
        connection.execute(
            "INSERT INTO qa_waivers (repo, ticket_id, head, comment_id, author, waived_at, reason) "
            "VALUES ('maxharris1/factory', '4388', ?, 'c-1', 'maxharris1', ?, 'waived')",
            (NEW_HEAD, NOW - 100),
        )
    waived = _detail(db_waived, now=NOW)
    assert waived is not None
    assert waived["evidence"]["standing"] == "superseded"
    assert waived["evidence"]["current_proof"] is False
    assert waived["evidence"]["superseded_by_head_short"] == NEW_HEAD[:12]


def test_legacy_list_exploration_cannot_establish_findings_or_reset(tmp_path: Path) -> None:
    from lib import qa_exploration
    from tests import test_qa_exploration

    offer = test_qa_exploration._read_offer(tmp_path / "offer", actions=2)
    live = [
        {
            "id": "qa-1",
            "criterion": test_qa_exploration.LIST_SCENARIO["criterion"],
            "steps": test_qa_exploration.LIST_SCENARIO["steps"],
            "passes": "shown",
            "pack": "demo",
            "saves": [],
        }
    ]
    explore_base = {**test_qa_exploration.EXPLORE, "actions": 2}
    record_payload = {
        "run_id": RUN_ID,
        "lane": 1,
        "commit": HEAD,
        "started_at": "2026-12-14T10:00:00Z",
        "ended_at": "2026-12-14T10:01:00Z",
        "stopped": "charter-done",
        "observations": [
            test_qa_exploration._observation("invented-probe"),
            test_qa_exploration._observation("list-last-item"),
            test_qa_exploration._observation("list-filter-clear"),
        ],
        "reset": {"command": "make status", "exit_code": 0},
    }

    db = tmp_path / "configured.db"
    _seed(db, detail={"live": live, "exploration": {**explore_base, "reset": offer.reset}})
    with sqlite3.connect(db) as connection:
        _add_lane(connection, lane_id=_lane_id(1), scenarios=["qa-1"], result=_reported(_item("s-1", "verified")))
    root, folder = _evidence_root(tmp_path / "ev1", db)
    _evidence(folder, 1, {"s-1/after-screenshot.png": b"png"})
    _write_exploration(folder, 1, record_payload)

    direct = qa_exploration.read(folder / "lane-1", offer, run_id=RUN_ID, lane=1, commit=HEAD)
    assert isinstance(direct, qa_exploration.Exploration)
    detail = _detail(db, evidence_root=root, now=NOW)
    assert detail is not None
    exp = detail["evidence"]["exploratory"]
    assert [o.probe for o in direct.observations] == ["list-last-item", "list-filter-clear"]
    assert exp["findings"] == []
    assert [(lane["stage"], lane["stage_reason"]) for lane in exp["lanes"]] == [("requested", "no runnable probe")]

    db_unchecked = tmp_path / "unchecked.db"
    _seed(db_unchecked, detail={"live": live, "exploration": explore_base})
    with sqlite3.connect(db_unchecked) as connection:
        _add_lane(connection, lane_id=_lane_id(1), scenarios=["qa-1"], result=_reported(_item("s-1", "verified")))
    root2, folder2 = _evidence_root(tmp_path / "ev2", db_unchecked)
    _evidence(folder2, 1, {"s-1/after-screenshot.png": b"png"})
    _write_exploration(folder2, 1, {**record_payload, "reset": {"command": "make seed", "exit_code": 0}})
    unchecked = _detail(db_unchecked, evidence_root=root2, now=NOW)
    assert unchecked is not None
    assert unchecked["evidence"]["exploratory"]["findings"] == []
    assert [(lane["stage"], lane["stage_reason"]) for lane in unchecked["evidence"]["exploratory"]["lanes"]] == [
        ("requested", "fixture reset is not configured")
    ]

    db_ok = tmp_path / "ok.db"
    _seed(db_ok, detail={"live": live, "exploration": {**explore_base, "reset": "make seed"}})
    with sqlite3.connect(db_ok) as connection:
        _add_lane(connection, lane_id=_lane_id(1), scenarios=["qa-1"], result=_reported(_item("s-1", "verified")))
    root3, folder3 = _evidence_root(tmp_path / "ev3", db_ok)
    _evidence(folder3, 1, {"s-1/after-screenshot.png": b"png"})
    _write_exploration(folder3, 1, {**record_payload, "reset": {"command": "make seed", "exit_code": 0}})
    confirmed = _detail(db_ok, evidence_root=root3, now=NOW)
    assert confirmed is not None
    assert confirmed["evidence"]["exploratory"]["findings"] == []
    assert [(lane["stage"], lane["stage_reason"]) for lane in confirmed["evidence"]["exploratory"]["lanes"]] == [
        ("requested", "no runnable probe")
    ]

    db_off = tmp_path / "off.db"
    _seed(db_off, detail={"live": live})
    with sqlite3.connect(db_off) as connection:
        _add_lane(connection, lane_id=_lane_id(1), scenarios=["qa-1"], result=_reported(_item("s-1", "verified")))
    root4, folder4 = _evidence_root(tmp_path / "ev4", db_off)
    _evidence(folder4, 1, {"s-1/after-screenshot.png": b"png"})
    _write_exploration(folder4, 1, record_payload)
    off = _detail(db_off, evidence_root=root4, now=NOW)
    assert off is not None
    assert off["evidence"]["exploratory"]["lanes"] == []
    assert off["evidence"]["exploratory"]["findings"] == []
