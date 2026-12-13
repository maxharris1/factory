from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path

import pytest

from lib import change_classifier, cli, dashboard_evals, security_scan
from lib.dashboard_evals import MAX_BUNDLE_BYTES, collect_weekly, evals_json

WINDOW = ["--since", "1970-01-01T00:01:40Z", "--until", "1970-01-01T00:03:20Z"]
CRITICAL = json.dumps([{"severity": "low"}, {"severity": "critical"}, {"severity": "high"}])
SHADOW = {
    "security_scans": {"total": 6, "clean": 1, "findings": 3, "skipped": 1, "failed": 1, "critical_high": 2},
    "change_classifications": {
        "total": 7, "ready": 5, "failed": 1, "needs_human_risk": 2, "needs_human_decision": 1,
        "both_held": 1, "classifier_only": 1, "hold_paths_only": 1,
    },
}


def _scan(db: sqlite3.Connection, ticket: str, status: str, at: object, findings: str | None = None) -> None:
    db.execute(
        "INSERT INTO security_scans(repo, ticket_id, head, status, input_json, surfaces_json, findings_json, "
        "created_at, updated_at) VALUES ('owner/repo', ?, 'h', ?, '{}', '[]', ?, 0, ?)",
        (ticket, status, findings, at),
    )


def _classified(
    db: sqlite3.Connection, repo: str, ticket: str, head: str, status: str, at: object,
    risk: bool = False, decision: bool = False,
) -> None:
    db.execute(
        "INSERT INTO change_classifications(repo, ticket_id, head, status, input_json, policy_sources_json, "
        "needs_human_risk, needs_human_decision, created_at, updated_at) VALUES (?, ?, ?, ?, '{}', '[]', ?, ?, 0, ?)",
        (repo, ticket, head, status, risk, decision, at),
    )


def _shadow_db(path: Path) -> Path:
    with sqlite3.connect(path) as db:
        security_scan.ensure_table(db)
        change_classifier.ensure_table(db)
        db.execute("CREATE TABLE ship_holds(repo, ticket_id, head, approver, reasons, approve_comment_id, held_at)")
        db.executemany(
            "INSERT INTO ship_holds VALUES (?, ?, 'h', 'max', ?, 'c', 0)",
            [("Owner/Repo", "1", "size,paths"), ("owner/repo", "3", "paths"),
             ("owner/repo", "4", "size"), ("owner/repo", "9", "paths")],
        )
        _scan(db, "1", "clean", 100)
        _scan(db, "2", "findings", 150, CRITICAL)
        _scan(db, "3", "findings", "1970-01-01T00:02:00Z", json.dumps([{"severity": "high"}]))
        _scan(db, "4", "findings", 150, "not json")
        _scan(db, "5", "skipped", 150)
        _scan(db, "6", "failed", 200)
        _scan(db, "7", "findings", 99, CRITICAL)
        _scan(db, "8", "clean", 201)
        _classified(db, "owner/repo", "1", "old", "ready", 110, risk=False)
        _classified(db, "OWNER/repo", "1", "new", "ready", 150, risk=True, decision=True)
        _classified(db, "owner/repo", "2", "h", "ready", 150, risk=True)
        _classified(db, "owner/repo", "3", "h", "ready", 150)
        _classified(db, "owner/repo", "4", "h", "ready", 150)
        _classified(db, "owner/repo", "5", "h", "failed", 150)
        _classified(db, "owner/repo", "6", "h", "pending", 150)
        _classified(db, "owner/repo", "7", "h", "ready", 99, risk=True)
    return path


def _report(capsys: pytest.CaptureFixture[str], db: Path, *args: str) -> str:
    assert cli.main(["eval-report", "--db", str(db), *args]) == 0
    return capsys.readouterr().out


def test_windowed_shadow_counts_and_agreement_in_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = _shadow_db(tmp_path / "orch.db")
    digest = json.loads(_report(capsys, db, "--json", *WINDOW))["weekly_digest"]
    assert digest["shadow_calibration"] == SHADOW
    assert json.loads(_report(capsys, db, "--json"))["weekly_digest"]["shadow_calibration"] == {
        "security_scans": {"total": 8, "clean": 2, "findings": 4, "skipped": 1, "failed": 1, "critical_high": 3},
        "change_classifications": {
            "total": 8, "ready": 6, "failed": 1, "needs_human_risk": 3, "needs_human_decision": 1,
            "both_held": 1, "classifier_only": 2, "hold_paths_only": 1,
        },
    }


def test_render_prints_a_compact_shadow_section(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = _report(capsys, _shadow_db(tmp_path / "orch.db"), *WINDOW)
    assert (
        "shadow calibration\n"
        "security_scans total=6 clean=1 findings=3 skipped=1 failed=1 critical_high=2\n"
        "change_classifications total=7 ready=5 failed=1 needs_human_risk=2 needs_human_decision=1 "
        "both_held=1 classifier_only=1 hold_paths_only=1\n"
    ) in out


def _legacy(path: Path) -> Path:
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE decisions(choice, answered_at)")
    return path


def _empty_window(path: Path) -> Path:
    _shadow_db(path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE security_scans SET updated_at = 500")
        db.execute("UPDATE change_classifications SET updated_at = 500")
    return path


@pytest.mark.parametrize("make", [_legacy, _empty_window], ids=["no shadow tables", "no rows in window"])
def test_shadow_section_is_omitted_read_only_without_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], make
) -> None:
    folder = tmp_path / "snapshot"
    folder.mkdir()
    db = make(folder / "orch.db")
    before = sorted(folder.iterdir())
    folder.chmod(stat.S_IRUSR | stat.S_IXUSR)
    db.chmod(stat.S_IRUSR)
    try:
        payload = json.loads(_report(capsys, db, "--json", *WINDOW))
        text = _report(capsys, db, *WINDOW)
    finally:
        folder.chmod(stat.S_IRWXU)
    assert sorted(folder.iterdir()) == before
    assert list(payload["weekly_digest"]) == [
        "failure_causes", "conflict_files", "overruled_reasons", "decisions", "qa_by_runner", "account_totals",
    ]
    assert "shadow calibration" not in text


def test_one_shadow_table_with_legacy_ship_holds(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as conn:
        change_classifier.ensure_table(conn)
        conn.execute("CREATE TABLE ship_holds(repo, ticket_id, approve_comment_id)")
        conn.execute("INSERT INTO ship_holds VALUES ('owner/repo', '1', 'c')")
        _classified(conn, "owner/repo", "1", "h", "ready", 150, risk=True)
    digest = json.loads(_report(capsys, db, "--json", *WINDOW))["weekly_digest"]
    assert digest["shadow_calibration"] == {
        "security_scans": dict.fromkeys(SHADOW["security_scans"], 0),
        "change_classifications": dict(
            dict.fromkeys(SHADOW["change_classifications"], 0), total=1, ready=1, needs_human_risk=1, classifier_only=1,
        ),
    }


def _week(evals: Path, day: str, report: dict) -> None:
    (evals / f"weekly-{day}.json").write_text(json.dumps(report), encoding="utf-8")


def test_collect_weekly_accepts_legacy_and_shadow_snapshots(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shadow = json.loads(_report(capsys, _shadow_db(tmp_path / "shadow.db"), "--json", *WINDOW))
    legacy = json.loads(_report(capsys, _legacy(tmp_path / "legacy.db"), "--json", *WINDOW))
    evals = tmp_path / "evals"
    evals.mkdir()
    _week(evals, "2026-11-16", shadow)
    _week(evals, "2026-11-23", legacy)
    bundle = collect_weekly(evals)
    assert bundle["weekly_digest"] == legacy["weekly_digest"]

    _week(evals, "2026-11-30", shadow)
    bundle = collect_weekly(evals)
    assert bundle["weekly_digest"]["shadow_calibration"] == SHADOW
    assert [week["week"] for week in bundle["weeks"]] == ["2026-11-30", "2026-11-23", "2026-11-16"]
    assert len(evals_json(bundle).encode("utf-8")) <= MAX_BUNDLE_BYTES


def test_collect_weekly_drops_old_weeks_to_fit_with_shadow_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    shadow = json.loads(_report(capsys, _shadow_db(tmp_path / "shadow.db"), "--json", *WINDOW))
    evals = tmp_path / "evals"
    evals.mkdir()
    for day in ("2026-11-09", "2026-11-16", "2026-11-23"):
        _week(evals, day, shadow)
    full = collect_weekly(evals)
    one_week = {**full, "weeks": full["weeks"][:1]}
    monkeypatch.setattr(dashboard_evals, "MAX_BUNDLE_BYTES", len(evals_json(one_week).encode("utf-8")))
    bundle = collect_weekly(evals)
    assert bundle["weekly_digest"]["shadow_calibration"] == SHADOW
    assert ([week["week"] for week in bundle["weeks"]], bundle["skipped"]) == (["2026-11-23"], 2)


def test_collect_weekly_drops_a_malformed_shadow_digest(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shadow = json.loads(_report(capsys, _shadow_db(tmp_path / "shadow.db"), "--json", *WINDOW))
    shadow["weekly_digest"]["shadow_calibration"]["security_scans"]["critical_high"] = -1
    _week(tmp_path, "2026-11-23", shadow)
    assert "weekly_digest" not in collect_weekly(tmp_path)
