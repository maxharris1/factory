import json
import sqlite3
from pathlib import Path

import pytest

from lib import job_detail
from tests.test_dashboard import add_job, make_db

FILES = {f"~/.claude/skills/s{n}/SKILL.md": f"{n:064x}" for n in range(3)}
PASSED = {"device": "pc", "root": "~/.claude/skills", "checkout": "/f", "commit": "c", "files": FILES}
FAILED = {**PASSED, "error": "preflight-missing: /f/x"}


def _dump(data: object) -> str:
    return json.dumps(data, separators=(",", ":"), sort_keys=True)


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        for job_id, state in (("done", "done"), ("cancelled", "cancelled"), ("queued", "queued"),
                              ("running", "running")):
            add_job(connection, job_id, state=state, detail=_dump({"round": "1/3", "skill_preflight": PASSED}))
        add_job(connection, "failed", state="failed",
                detail=_dump({"spilled": ["brief"], "skill_preflight": FAILED}))
        add_job(connection, "counted", state="done",
                detail=_dump({"skill_preflight": {**PASSED, "checked_count": 9, "ok": False}}))
        add_job(connection, "absent", state="done", detail=_dump({"round": "1/3"}))
        add_job(connection, "plain", state="done", detail='stuck: "skill_preflight"')
        add_job(connection, "no-files", state="done", detail=_dump({"skill_preflight": {"device": "pc", "error": "e"}}))
    return db


def _details(db: Path) -> dict[str, str]:
    with sqlite3.connect(db) as connection:
        return dict(connection.execute("SELECT id, detail FROM jobs"))


def _strip(db: Path) -> int:
    connection = sqlite3.connect(db, isolation_level=None)
    try:
        return job_detail.strip_preflight_files(connection)
    finally:
        connection.close()


def test_finished_rows_lose_the_files_map_and_keep_every_other_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_detail, "BATCH", 2)
    db = _db(tmp_path)
    before = _details(db)

    assert _strip(db) == 4

    after = {job_id: json.loads(detail) for job_id, detail in _details(db).items() if job_id != "plain"}
    summary = {key: value for key, value in PASSED.items() if key != "files"}
    for job_id in ("done", "cancelled"):
        assert after[job_id] == {"round": "1/3", "skill_preflight": {**summary, "ok": True, "checked_count": 3}}
    assert after["failed"] == {
        "spilled": ["brief"],
        "skill_preflight": {**summary, "error": "preflight-missing: /f/x", "ok": False, "checked_count": 3},
    }
    assert after["counted"] == {"skill_preflight": {**summary, "checked_count": 9, "ok": False}}
    unchanged = ("queued", "running", "absent", "plain", "no-files")
    assert {job_id: _details(db)[job_id] for job_id in unchanged} == {job_id: before[job_id] for job_id in unchanged}


def test_a_second_strip_changes_nothing(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _strip(db)
    stripped = _details(db)

    assert _strip(db) == 0
    assert _details(db) == stripped
