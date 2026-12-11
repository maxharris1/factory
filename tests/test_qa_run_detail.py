import json
import sqlite3
import time
from pathlib import Path

import pytest

from lib.qa_run_detail import read_qa_run_detail
from lib.telemetry import ensure_table as ensure_telemetry_table
from tests.test_dashboard import NOW, add_job, make_db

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
    head: str = HEAD,
    started_at: float = NOW - 900,
    finished_at: float = NOW - 300,
    ruled_at: float = NOW - 100,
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
            "result, cause, reason, started_at, finished_at, ruling, ruled_by, ruled_at, ruling_reason) "
            "VALUES (?, 'maxharris1/factory', '4388', ?, 2, 'full', 'claude-cloud', 'primary', ?, 'reported', "
            "'FAIL', 'product', ?, ?, ?, 'wrong', ?, ?, ?)",
            (RUN_ID, head, JOB_ID, reason, started_at, finished_at, ruled_by, ruled_at, ruling_reason),
        )


def _detail(db: Path, run_id: str = RUN_ID) -> dict | None:
    with _connect(db) as connection:
        return read_qa_run_detail(connection, run_id)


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
        "base_sha_short": BASE[:12],
        "state": "reported",
        "verdict": "FAIL",
        "cause": "product",
        "reason": "lane 2 failed",
        "ruling": "wrong",
        "ruled_by": "maxharris1",
        "ruled_at": NOW - 100,
        "ruling_reason": "the product is wrong",
        "started_at": NOW - 900,
        "finished_at": NOW - 300,
        "design_refs": ["https://example.com/design", "docs/design/run-page.md"],
        "not_live": [{"criterion": "ac-2", "reason": "needs a real phone"}],
        "lanes": [],
    }
    assert HEAD not in json.dumps(detail) and BASE not in json.dumps(detail)


def test_a_run_whose_job_is_missing_reads_with_empty_job_facts(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    _seed(db, detail={}, head="not-a-sha")
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM jobs")

    detail = _detail(db)

    assert detail is not None
    assert (detail["pr_number"], detail["head_sha_short"], detail["base_sha_short"]) == (None, None, None)
    assert (detail["design_refs"], detail["not_live"]) == ([], [])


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


def _add_telemetry(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    elapsed_seconds: float = 10.0,
    replay_dir: str | None = None,
    has_browser: int | None = None,
) -> None:
    ensure_telemetry_table(connection)
    connection.execute(
        "INSERT INTO job_telemetry (job_id, bot, harness, repo, started_at, updated_at, elapsed_seconds, "
        "events, turns, tool_calls, files_touched, commands, test_runs, tokens_in, tokens_cached, "
        "tokens_out, steps, replay_dir, has_browser) "
        "VALUES (?, 'claude-bot', 'claude', 'maxharris1/factory', ?, ?, ?, 1, 1, '{}', 0, 0, 0, 0, 0, 0, '[]', ?, ?)",
        (job_id, NOW - 600, NOW - 540, elapsed_seconds, replay_dir, has_browser),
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
        "elapsed_seconds": 42.5,
        "started_at": NOW - 600,
        "finished_at": NOW - 500,
        "status": "PASS",
        "method": "verify-factory",
        "boot_seconds": 12.5,
        "doctor": "health check passed",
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

    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE job_telemetry (job_id TEXT PRIMARY KEY, elapsed_seconds REAL NOT NULL)")
        connection.execute("INSERT INTO job_telemetry (job_id, elapsed_seconds) VALUES (?, ?)", (_lane_id(1), 33.5))

    detail_partial = _detail(db)

    assert detail_partial is not None
    lane_partial = detail_partial["lanes"][0]
    assert (lane_partial["has_stream"], lane_partial["has_browser"], lane_partial["elapsed_seconds"]) == (
        False, False, 33.5,
    )

    with sqlite3.connect(db) as connection:
        detail_tuple = read_qa_run_detail(connection, RUN_ID)
    assert detail_tuple == detail_partial

    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE qa_lanes")
    detail_no_lanes = _detail(db)
    assert detail_no_lanes is not None and detail_no_lanes["lanes"] == []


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
