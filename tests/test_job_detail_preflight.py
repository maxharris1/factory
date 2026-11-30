import json
import sqlite3
from pathlib import Path

import pytest

from lib import cli, job_detail
from tests.test_dashboard import add_job, add_ticket, make_db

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


MAP = {f"skill-{n}/SKILL.md": "a" * 64 for n in range(20)}


def _cold(tmp_path: Path, detail: dict[str, object]) -> Path:
    db = tmp_path / "state" / "orch.db"
    db.parent.mkdir(parents=True)
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "12", state="merged")
        add_job(connection, "job", state="done", detail=_dump(detail))
    return db


def _read(db: Path) -> dict[str, object]:
    connection = sqlite3.connect(db)
    try:
        [(detail,)] = connection.execute("SELECT detail FROM jobs WHERE id = 'job'").fetchall()
        return json.loads(job_detail.load_row(connection, "job", detail))
    finally:
        connection.close()


def _number(out: str, prefix: str) -> list[int]:
    [line] = [line for line in out.splitlines() if line.startswith(prefix)]
    return [int(word) for word in line.replace(",", " ").split() if word.isdigit()]


def test_the_dry_run_reports_the_strip_and_sizes_the_spill_after_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _cold(tmp_path, {"skill_preflight": {"device": "local", "files": MAP}, "note": "keep"})

    assert cli.main(["db-spill-detail", "--db", str(db), "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert cli.main(["db-spill-detail", "--db", str(db), "--dir", str(tmp_path / "backups")]) == 0
    run = capsys.readouterr().out

    assert _number(preview, "would strip:") == _number(run, "stripped ")
    assert _number(run, "stripped ")[0] == 1
    assert _number(preview, "would move:") == _number(run, "moved 0 inline bytes") == [0]


def test_a_map_already_in_job_detail_stays_and_an_inline_map_is_dropped_for_merged_readers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    detail = {"skill_preflight": {"device": "local", "files": MAP}, "note": "keep"}
    spilled = _cold(tmp_path / "spilled", detail)
    inline = _cold(tmp_path / "inline", detail)
    connection = sqlite3.connect(spilled, isolation_level=None)
    try:
        assert job_detail.spill_cold(connection) == 1
    finally:
        connection.close()

    for db in (spilled, inline):
        assert cli.main(["db-spill-detail", "--db", str(db), "--dir", str(tmp_path / "backups")]) == 0
    capsys.readouterr()

    assert _read(spilled) == detail
    assert _read(inline) == {"note": "keep", "skill_preflight": {"device": "local", "checked_count": 20, "ok": True}}


def test_restoring_the_pre_spill_backup_recovers_the_original_detail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout = "/work" + "/project-integration/" * 26
    db = _cold(tmp_path, {
        "instruction": "build",
        "skill_preflight": {
            "device": "local", "root": "~/.claude/skills", "checkout": checkout, "commit": "c",
            "files": {"~/a": "d" * 64}, "error": f"preflight-missing: {checkout}/skills/a/SKILL.md",
        },
    })
    connection = sqlite3.connect(db, isolation_level=None)
    try:
        assert job_detail.spill_existing(connection) == 1
    finally:
        connection.close()
    original = _read(db)

    assert cli.main(["db-spill-detail", "--db", str(db), "--dir", str(tmp_path / "backups"), "--vacuum"]) == 0
    [backup] = [line.split(": ", 1)[1] for line in capsys.readouterr().out.splitlines() if line.startswith("backup: ")]
    assert "files" not in _read(db)["skill_preflight"]
    aside = tmp_path / "aside"
    aside.mkdir()
    for suffix in ("", "-wal", "-shm"):
        moved = Path(f"{db}{suffix}")
        if moved.exists():
            moved.rename(aside / moved.name)
    assert cli.main(["restore-db", "--db", str(db), "--backup", backup]) == 0

    assert _read(db) == original
