import json
import sqlite3
from pathlib import Path

import pytest

from lib.qa_run_detail import read_qa_run_detail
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
) -> None:
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_job(
            connection, JOB_ID, action="qa", recipient="qa", state="done", repo="maxharris1/factory",
            ticket_id="4388", detail=detail if isinstance(detail, str) else json.dumps(detail),
        )
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
            "result, cause, reason, started_at, finished_at, ruling, ruled_by, ruled_at, ruling_reason) "
            "VALUES (?, 'maxharris1/factory', '4388', ?, 2, 'full', 'claude-cloud', 'primary', ?, 'reported', "
            "'FAIL', 'product', ?, ?, ?, 'wrong', ?, ?, ?)",
            (RUN_ID, head, JOB_ID, reason, NOW - 900, NOW - 300, ruled_by, NOW - 100, ruling_reason),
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
