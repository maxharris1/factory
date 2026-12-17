from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "qa_scope_coverage.py"
_spec = importlib.util.spec_from_file_location("qa_scope_coverage", SCRIPT)
coverage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(coverage)

REPO = "maxharris1/factory"
OTHER = "maxharris1/other"
SINCE = datetime(2026, 12, 8, tzinfo=timezone.utc)
UNTIL = datetime(2026, 12, 15, tzinfo=timezone.utc)
LO, HI = SINCE.timestamp(), UNTIL.timestamp()
SCHEMA = """
CREATE TABLE qa_runs (
    run_id TEXT PRIMARY KEY, repo TEXT NOT NULL, ticket_id TEXT NOT NULL, head TEXT NOT NULL,
    patch_id TEXT, scope TEXT NOT NULL, runner TEXT NOT NULL, arm TEXT NOT NULL, job_id TEXT,
    state TEXT NOT NULL, reason TEXT, comment_id TEXT, started_at REAL NOT NULL
);
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, repo TEXT NOT NULL, ticket_id TEXT NOT NULL, action TEXT NOT NULL,
    recipient TEXT NOT NULL, source_comment_id TEXT NOT NULL, head TEXT, created_at REAL NOT NULL
);
"""
LAUNCH_SCHEMA = """
CREATE TABLE qa_lanes (
    lane_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, launch_called_at REAL, reason TEXT, runner TEXT NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE qa_waivers (repo TEXT NOT NULL, ticket_id TEXT NOT NULL, head TEXT NOT NULL);
"""


def _head(n: int, prefix: str = "") -> str:
    return (prefix + hashlib.sha1(str(n).encode()).hexdigest())[:40]


class Snapshot:
    def __init__(self, path: Path, *, launches: bool = False):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA + (LAUNCH_SCHEMA if launches else ""))
        self.launches = launches
        self.seq = 0
        self.secrets: list[str] = []

    def _id(self, kind: str) -> str:
        self.seq += 1
        value = f"{kind}-{self.seq:04d}-a1b2c3d4e5f6"
        self.secrets.append(value)
        return value

    def decision(self, pr: int, head: str, at: float, *, repo: str = REPO, reason: str | None = "qa-not-required",
                 arms: int = 1, patch_id: str | None = None, state: str = "reported",
                 launched: bool = False, failed_launch: bool = False, lane_runner: str = "claude-cloud",
                 lane_state: str = "reported") -> None:
        for arm in range(arms):
            scope = "none" if reason is not None else "full"
            run_id = self._id("run")
            self.conn.execute(
                "INSERT INTO qa_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, repo, str(pr), head, patch_id, scope, f"provider-{self._id('agent')}",
                 "primary" if arm == 0 else "shootout", None if scope == "none" else self._id("job"),
                 state, reason, self._id("comment"), at + arm),
            )
            if self.launches and scope != "none":
                if failed_launch:
                    self.conn.execute("INSERT INTO qa_lanes VALUES (?, ?, ?, 'launch-failed:LaunchFailed', ?, 'gap')",
                                      (self._id("lane"), run_id, at + 4, lane_runner))
                self.conn.execute("INSERT INTO qa_lanes VALUES (?, ?, ?, NULL, ?, ?)",
                                  (self._id("lane"), run_id, at + 5 if launched else None, lane_runner,
                                   lane_state if launched else "launching"))
        self.secrets.append(head)

    def waiver(self, pr: int, head: str, *, repo: str = REPO) -> None:
        self.conn.execute("INSERT INTO qa_waivers VALUES (?, ?, ?)", (repo, str(pr), head))

    def ready(self, pr: int, head: str, at: float, *, repo: str = REPO) -> None:
        self.conn.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, 'review', 'codex-bot', ?, ?, ?)",
            (self._id("job"), repo, str(pr), self._id("comment"), head, at),
        )
        self.secrets.append(head)

    def close(self) -> Path:
        self.conn.commit()
        self.conn.close()
        return self.path


def _report(path: Path, repo: str = REPO) -> dict:
    return coverage.build_report(path, repo=repo, since=SINCE, until=UNTIL)


def _frozen(tmp_path: Path) -> Snapshot:
    snap = Snapshot(tmp_path / "factory.db")
    snap.decision(1, _head(1), LO - 3600)
    snap.decision(1, _head(1), LO + 60)
    for i in range(84):
        pr = 100 + i // 2
        reason = ("qa-not-required", "qa-no-scenarios", None)[i % 3]
        snap.decision(pr, _head(1000 + i), LO + i * 600, reason=reason, arms=2 if reason is None else 1)
    for i in range(4):
        snap.decision(300 + i, _head(2000 + i), HI + i)
    snap.decision(400, _head(3000), LO + 10, repo=OTHER)
    snap.decision(401, _head(3001), LO + 10, repo=OTHER.upper())
    return snap


def test_frozen_window_counts_each_head_once(tmp_path: Path) -> None:
    report = _report(_frozen(tmp_path).close())

    assert report["decisions"] == {"carried_in": 1, "in_window": 84, "after_window": 4}
    assert report["categories"] == {"launch-unavailable": 28, "no-scenarios-diff-unavailable": 28,
                                    "qa-not-required": 28}
    heads = report["in_window_heads"]
    assert len(heads) == len({(item["pr"], item["head"]) for item in heads}) == 84
    assert "1" not in {item["pr"] for item in heads}


def test_interval_is_half_open_and_full_head_distinguishes_shared_prefix(tmp_path: Path) -> None:
    snap = Snapshot(tmp_path / "factory.db")
    snap.decision(5, "abcdef0123" + "0" * 30, LO)
    snap.decision(5, "abcdef0123" + "1" * 30, LO + 1)
    snap.decision(6, _head(6), HI)
    snap.decision(7, _head(7).upper(), LO + 2, repo=REPO.upper())

    report = _report(snap.close())

    assert report["decisions"] == {"carried_in": 0, "in_window": 3, "after_window": 1}


def test_repeated_ready_same_head_one_expected_attempt(tmp_path: Path) -> None:
    snap = Snapshot(tmp_path / "factory.db")
    for offset in (0, 300, 900):
        snap.ready(7, _head(7), LO + offset)
    snap.ready(7, _head(8), LO + 1200)
    snap.ready(9, _head(9), LO - 5)
    snap.ready(9, _head(9), LO + 5)

    report = _report(snap.close())

    assert report["expected_attempts"] == {"carried_in": 1, "in_window": 2, "after_window": 0}


@pytest.mark.parametrize("wal", [False, True])
def test_snapshot_bytes_unchanged(tmp_path: Path, wal: bool) -> None:
    path = _frozen(tmp_path).close()
    writer = None
    if wal:
        writer = sqlite3.connect(path)
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("UPDATE qa_runs SET reason = 'qa-no-scenarios' WHERE ticket_id = '300'")
        writer.commit()
        assert Path(f"{path}-wal").stat().st_size > 0
    files = sorted(tmp_path.iterdir())
    before = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files}
    try:
        report = _report(path)
    finally:
        after = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(tmp_path.iterdir())}
        if writer is not None:
            writer.close()

    assert after == before
    assert report["decisions"]["in_window"] == 84


def test_other_repo_excluded(tmp_path: Path) -> None:
    path = _frozen(tmp_path).close()

    other = _report(path, repo=OTHER)

    assert other["decisions"] == {"carried_in": 0, "in_window": 2, "after_window": 0}
    assert {item["pr"] for item in other["in_window_heads"]} == {"400", "401"}
    assert {item["pr"] for item in _report(path)["in_window_heads"]}.isdisjoint({"400", "401"})


def test_missing_tables_report_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()

    report = _report(path)

    assert {report[k] for k in ("decisions", "categories", "exposure", "in_window_heads", "expected_attempts",
                                "join")} == {"unavailable"}


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_output_has_no_raw_identifiers(tmp_path: Path, capsys: pytest.CaptureFixture[str], fmt: str) -> None:
    snap = _frozen(tmp_path)
    snap.decision(500, _head(5000), LO + 30, reason="carried:" + "f" * 32)
    for i in range(3):
        snap.ready(500, _head(5000), LO + 40 + i)
    secrets = snap.secrets + ["f" * 32]
    path = snap.close()

    code = coverage.main(["--project", REPO, "--db", str(path), "--since", "2026-12-08T00:00:00Z",
                          "--until", "2026-12-15T00:00:00Z", "--format", fmt])
    out = capsys.readouterr().out

    assert code == 0
    leaked = [secret for secret in secrets if secret in out]
    assert leaked == []
    assert "provider-" not in out
    if fmt == "json":
        report = json.loads(out)
        assert report["categories"]["carried"] == 1
        assert report["expected_attempts"]["in_window"] == 1
        assert {len(item["head"]) for item in report["in_window_heads"]} == {10}
    else:
        assert "#500 " + _head(5000)[:10] + " carried" in out


REPORT_KEYS = {"categories", "decisions", "expected_attempts", "exposure", "exposure_as_of", "in_window_heads",
               "join", "unjoined_heads", "withheld_heads"}
CATEGORIES = {"cancelled", "carried", "launch-failed", "launch-unavailable", "launched", "no-scenarios-diff-unavailable",
              "no-scenarios-scope-changed", "no-scenarios-unavailable", "other", "pending", "qa-not-required",
              "scope-unavailable"}


def _real_schema_snapshot(path: Path) -> Path:
    from lib.dispatch.schema import _qa_runs_table

    conn = sqlite3.connect(path)
    conn.execute(_qa_runs_table("qa_runs"))
    rows = [
        ("run-valid", "42", _head(42), "none", None, "qa-not-required"),
        ("run-session", "session-demo", "job-demo", "none", None, "unknown-reason-text"),
        ("run-short", "43", "abc1234", "none", None, "qa-not-required"),
        ("run-prefixed", "maxharris1/factory#44", _head(44), "full", "job-xyz", None),
    ]
    for run_id, ticket, head, scope, job_id, reason in rows:
        conn.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, reason,"
            " started_at) VALUES (?, 'demo/a', ?, ?, 1, ?, 'provider-agent-xyz', 'primary', ?, 'reported', ?, ?)",
            (run_id, ticket, head, scope, job_id, reason, LO + 60),
        )
    conn.commit()
    conn.close()
    return path


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_output_is_only_the_allowlist(tmp_path: Path, capsys: pytest.CaptureFixture[str], fmt: str) -> None:
    path = _real_schema_snapshot(tmp_path / "factory.db")

    code = coverage.main(["--project", "demo/a", "--db", str(path), "--since", "2026-12-08T00:00:00Z",
                          "--until", "2026-12-15T00:00:00Z", "--format", fmt])
    out = capsys.readouterr().out

    assert code == 0
    for raw in ("demo/a", "2026-12-08", "2026-12-15", "session-demo", "job-demo", "abc1234", "maxharris1",
                "unknown-reason-text", "provider", _head(42), _head(44)):
        assert raw not in out
    if fmt == "json":
        report = json.loads(out)
        assert set(report) == REPORT_KEYS
        assert report["decisions"] == {"carried_in": 0, "in_window": 4, "after_window": 0}
        assert set(report["categories"]) <= CATEGORIES
        assert report["in_window_heads"] == [{"pr": "42", "head": _head(42)[:10], "category": "qa-not-required"}]
        assert report["withheld_heads"] == 3
    else:
        detail = [line for line in out.splitlines() if line.startswith("  ")]
        assert detail == ["  #42 " + _head(42)[:10] + " qa-not-required"]
        assert "withheld_heads: 3" in out


def test_categories_are_distinct(tmp_path: Path) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    cases = {
        "qa-not-required": {"reason": "qa-not-required"},
        "no-scenarios-scope-changed": {"reason": "qa-no-scenarios", "patch_id": "p" * 40},
        "no-scenarios-diff-unavailable": {"reason": "qa-no-scenarios"},
        "carried": {"reason": "carried:" + "a" * 32},
        "other": {"reason": "unknown-reason-text"},
        "cancelled": {"reason": None, "arms": 2, "state": "cancelled"},
        "launched": {"reason": None, "launched": True},
        "launch-failed": {"reason": None},
        "launched-after-retry": {"reason": None, "failed_launch": True, "launched": True},
        "launch-failed-explicitly": {"reason": None, "failed_launch": True},
        "pending": {"reason": None, "state": "queued"},
    }
    for pr, (category, kwargs) in enumerate(cases.items(), start=10):
        snap.decision(pr, _head(pr), LO + pr, **kwargs)

    report = _report(snap.close())

    expected = {name.removesuffix("-after-retry").removesuffix("-explicitly") for name in cases}
    assert report["categories"] == dict.fromkeys(sorted(expected), 1) | {"launched": 2, "launch-failed": 2}
    assert {item["category"] for item in report["in_window_heads"]} == expected


def test_missing_join_visible_when_totals_cancel(tmp_path: Path) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.ready(20, _head(20), LO + 1)
    snap.decision(20, _head(20), LO + 2)
    snap.ready(21, _head(21), LO + 3)
    snap.decision(22, _head(22), LO + 4)

    report = _report(snap.close())

    assert report["expected_attempts"]["in_window"] == report["decisions"]["in_window"] == 2
    assert report["join"] == {"ready_and_decision": 1, "ready_without_decision": 1, "decision_without_ready": 1,
                              "waived": 0}
    assert report["unjoined_heads"] == [
        {"pr": "21", "head": _head(21)[:10], "bucket": "ready_without_decision"},
        {"pr": "22", "head": _head(22)[:10], "bucket": "decision_without_ready"},
    ]


def test_join_spans_window_edge_and_counts_waivers(tmp_path: Path) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.ready(23, _head(23), HI - 1)
    snap.decision(23, _head(23).upper(), HI + 1, repo=REPO.upper())
    snap.ready(24, _head(24), LO + 5)
    snap.waiver(24, _head(24))

    report = _report(snap.close())

    assert report["join"] == {"ready_and_decision": 1, "ready_without_decision": 0, "decision_without_ready": 0,
                              "waived": 1}
    assert report["unjoined_heads"] == []


def test_join_without_waiver_table_reports_waived_unavailable(tmp_path: Path) -> None:
    snap = Snapshot(tmp_path / "factory.db")
    snap.ready(21, _head(21), LO + 3)

    report = _report(snap.close())

    assert report["join"]["waived"] == "unavailable"
    assert report["join"]["ready_without_decision"] == 1


def test_text_lists_unjoined_heads(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.ready(21, _head(21), LO + 3)
    path = snap.close()

    coverage.main(["--project", REPO, "--db", str(path), "--since", "2026-12-08T00:00:00Z",
                   "--until", "2026-12-15T00:00:00Z"])
    out = capsys.readouterr().out

    assert "join: ready_and_decision=0, ready_without_decision=1, decision_without_ready=0, waived=0" in out
    assert "  #21 " + _head(21)[:10] + " ready_without_decision" in out


@pytest.mark.parametrize("fail", [True, False])
def test_failed_cloud_launch_is_not_launched(tmp_path: Path, fail: bool) -> None:
    from lib.qa_runners import LaunchFailed
    from tests import test_qa_cloud as qa_cloud

    lab = qa_cloud.Lab(tmp_path, lanes=1, gate="block")
    qa_cloud._ready_thread(lab)
    if fail:
        lab.fakes["claude-cloud"].launch_errors.append(LaunchFailed("bad image"))
    lab.tick(3)
    lab.run.post("q1", lab.only_comment())
    lab.run.poll()

    report = coverage.build_report(lab.run.queue.path, repo=qa_cloud.REPO, since=datetime.fromtimestamp(0, timezone.utc),
                                   until=datetime.fromtimestamp(2000, timezone.utc))

    assert report["categories"] == {"launch-failed" if fail else "launched": 1}
    providers = report["exposure"]["providers"]
    assert report["exposure"]["launches"] == (0 if fail else 1)
    assert {name: row["attempts"] for name, row in providers.items()} == ({} if fail else {"claude-cloud": 1})
    assert report["exposure"]["winner"] is None


@pytest.mark.parametrize(("table", "column", "categories"), [
    ("qa_runs", "patch_id", {"launched": 1, "no-scenarios-unavailable": 1, "qa-not-required": 1}),
    ("qa_runs", "state", {"launch-unavailable": 1, "no-scenarios-diff-unavailable": 1, "qa-not-required": 1}),
    ("qa_runs", "scope", {"scope-unavailable": 3}),
    ("qa_lanes", "launch_called_at", {"launch-unavailable": 1, "no-scenarios-diff-unavailable": 1,
                                      "qa-not-required": 1}),
    ("qa_lanes", "reason", {"launch-unavailable": 1, "no-scenarios-diff-unavailable": 1, "qa-not-required": 1}),
])
def test_missing_column_marks_only_its_evidence_unavailable(tmp_path: Path, table: str, column: str,
                                                            categories: dict[str, int]) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.decision(30, _head(30), LO + 1, reason="qa-no-scenarios")
    snap.decision(31, _head(31), LO + 2, reason=None, launched=True)
    snap.decision(32, _head(32), LO + 3)
    snap.ready(30, _head(30), LO + 1)
    snap.ready(33, _head(33), LO + 4)
    snap.conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")

    report = _report(snap.close())

    assert report["decisions"] == {"carried_in": 0, "in_window": 3, "after_window": 0}
    assert report["categories"] == categories
    assert report["join"] == {"ready_and_decision": 1, "ready_without_decision": 1, "decision_without_ready": 2,
                              "waived": 0}


@pytest.mark.parametrize(("table", "column", "fields"), [
    ("qa_runs", "started_at", ("decisions", "categories", "join")),
    ("jobs", "created_at", ("expected_attempts", "join")),
])
def test_missing_key_column_reports_its_side_unavailable(tmp_path: Path, table: str, column: str,
                                                         fields: tuple[str, ...]) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.decision(30, _head(30), LO + 1)
    snap.ready(30, _head(30), LO + 1)
    snap.conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")

    report = _report(snap.close())

    assert {field: report[field] for field in fields} == dict.fromkeys(fields, "unavailable")
    measured = "expected_attempts" if table == "qa_runs" else "decisions"
    assert report[measured]["in_window"] == 1


def test_missing_waiver_column_reports_waived_unavailable(tmp_path: Path) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.ready(21, _head(21), LO + 3)
    snap.conn.execute("ALTER TABLE qa_waivers DROP COLUMN head")

    report = _report(snap.close())

    assert report["join"]["waived"] == "unavailable"
    assert report["join"]["ready_without_decision"] == 1


@pytest.mark.parametrize(("table", "column", "categories"), [
    (None, None, "cancelled=2, launch-failed=1, launched=1"),
    ("qa_runs", "reason", "cancelled=2, launch-failed=1, launched=1"),
    ("qa_lanes", "launch_called_at", "cancelled=2, launch-unavailable=2"),
])
def test_missing_column_keeps_known_queued_outcomes(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                    table: str | None, column: str | None, categories: str) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    for pr, kwargs in enumerate(({"state": "cancelled"}, {"state": "stale"}, {"launched": True},
                                 {"failed_launch": True}), start=40):
        snap.decision(pr, _head(pr), LO + pr, reason=None, **kwargs)
        snap.ready(pr, _head(pr), LO + pr)
    if table:
        snap.conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    path = snap.close()
    args = ["--project", REPO, "--db", str(path), "--since", "2026-12-08T00:00:00Z", "--until", "2026-12-15T00:00:00Z"]

    coverage.main(args)
    text = capsys.readouterr().out
    coverage.main([*args, "--format", "json"])
    report = json.loads(capsys.readouterr().out)

    assert f"categories: {categories}\n" in text
    assert ", ".join(f"{name}={count}" for name, count in report["categories"].items()) == categories
    assert report["join"] == {"ready_and_decision": 4, "ready_without_decision": 0, "decision_without_ready": 0,
                              "waived": 0}


def _cli(path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[dict, str]:
    args = ["--project", REPO, "--db", str(path), "--since", "2026-12-08T00:00:00Z", "--until", "2026-12-15T00:00:00Z"]
    coverage.main([*args, "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    coverage.main(args)
    return report, capsys.readouterr().out


def test_zero_launches_no_rates_no_winner(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    for pr in range(50, 60):
        snap.ready(pr, _head(pr), LO + pr)
        snap.decision(pr, _head(pr), LO + pr, reason=("qa-not-required", "qa-no-scenarios")[pr % 2])
    snap.decision(60, _head(60), LO + 60, reason=None, failed_launch=True)
    snap.decision(61, _head(61), LO + 61, reason=None, state="cancelled", launched=True, lane_runner="codex-cloud")
    snap.decision(62, _head(62), LO - 1, reason=None, launched=True, lane_runner="codex-cloud")
    snap.decision(63, _head(63), HI, reason=None, launched=True, lane_runner="codex-cloud")

    report, text = _cli(snap.close(), capsys)

    assert report["exposure"] == {"launches": 0, "providers": {}, "winner": None}
    assert "exposure (cohort): no exposure (0 launches)" in text
    assert "%" not in text
    assert "winner" not in text


def test_positive_control_attributes_provider(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.decision(70, _head(70), LO + 70, reason=None, launched=True, lane_runner="codex-cloud")
    snap.decision(71, _head(71), LO + 71, reason="qa-not-required", lane_runner="claude-cloud")

    report, text = _cli(snap.close(), capsys)

    assert report["exposure"] == {
        "launches": 1,
        "providers": {"codex-cloud": {"attempts": 1, "succeeded": 1, "failed": 0, "unsettled": 0,
                                      "success_rate": 1.0, "failure_rate": 0.0}},
        "winner": None,
    }
    assert "exposure (cohort): launches=1\n" in text
    assert (
        "  codex-cloud attempts=1 reported=1 not_reported=0 unsettled=0 reported_rate=100.0% not_reported_rate=0.0%"
    ) in text
    for forbidden in ("winner", "succeeded", "success", "pass"):
        assert forbidden not in text.lower()


@pytest.mark.parametrize(("claude_state", "cursor_state"), [
    ("reported", "timed-out"),
    ("timed-out", "reported"),
])
def test_two_head_exposure_never_names_winner_in_either_direction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], claude_state: str, cursor_state: str
) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.decision(80, _head(80), LO + 80, reason=None, launched=True,
                  lane_runner="claude-cloud", lane_state=claude_state)
    snap.decision(81, _head(81), LO + 81, reason=None, launched=True,
                  lane_runner="cursor-cloud", lane_state=cursor_state)

    report, text = _cli(snap.close(), capsys)

    claude_reported = int(claude_state == "reported")
    cursor_reported = int(cursor_state == "reported")
    assert report["exposure"] == {
        "launches": 2,
        "providers": {
            "claude-cloud": {
                "attempts": 1, "succeeded": claude_reported, "failed": 1 - claude_reported, "unsettled": 0,
                "success_rate": float(claude_reported), "failure_rate": float(1 - claude_reported),
            },
            "cursor-cloud": {
                "attempts": 1, "succeeded": cursor_reported, "failed": 1 - cursor_reported, "unsettled": 0,
                "success_rate": float(cursor_reported), "failure_rate": float(1 - cursor_reported),
            },
        },
        "winner": None,
    }
    assert "exposure (cohort): launches=2\n" in text
    assert (
        f"  claude-cloud attempts=1 reported={claude_reported} not_reported={1 - claude_reported} unsettled=0"
        f" reported_rate={claude_reported * 100:.1f}% not_reported_rate={(1 - claude_reported) * 100:.1f}%"
    ) in text
    assert (
        f"  cursor-cloud attempts=1 reported={cursor_reported} not_reported={1 - cursor_reported} unsettled=0"
        f" reported_rate={cursor_reported * 100:.1f}% not_reported_rate={(1 - cursor_reported) * 100:.1f}%"
    ) in text
    for forbidden in ("winner", "succeeded", "success", "pass"):
        assert forbidden not in text.lower()


def test_reported_product_finding_and_pass_both_count_as_returned(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests import test_qa_cloud as qa_cloud

    lab = qa_cloud.Lab(tmp_path, lanes=1, gate="block")
    qa_cloud._ready_thread(lab)
    lab.tick(3)
    lab.run.post("q1", lab.only_comment())
    lab.run.poll()

    lab.current_head = qa_cloud.HEAD_B
    lab.head_outcome["qa-1"] = "failed"
    lab.run.post("r2", qa_cloud.ready(qa_cloud.HEAD_B, body=qa_cloud.scenarios("qa-1", "qa-2", pack="demo")),
                 head=qa_cloud.HEAD_B)
    lab.run.poll()
    lab.tick(8)
    fail_comment = lab.posted["qa-comment-2"][1]
    assert "result=FAIL" in fail_comment and "cause=product" in fail_comment
    lab.run.post("q2", fail_comment)
    lab.run.poll()
    assert lab.run.rows("SELECT state, result FROM qa_runs ORDER BY started_at") == [
        ("reported", "PASS"), ("reported", "FAIL"),
    ]

    db_path = lab.run.queue.path
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    args = ["--project", qa_cloud.REPO, "--db", str(db_path),
            "--since", "1970-01-01T00:00:00Z", "--until", "1970-01-01T01:00:00Z"]
    coverage.main([*args, "--format", "json"])
    raw_json = capsys.readouterr().out
    report = json.loads(raw_json)
    coverage.main(args)
    text = capsys.readouterr().out
    after = hashlib.sha256(db_path.read_bytes()).hexdigest()

    assert after == before
    assert report["categories"] == {"launched": 2}
    assert report["exposure"] == {
        "launches": 3,
        "providers": {
            "claude-cloud": {
                "attempts": 3, "succeeded": 3, "failed": 0, "unsettled": 0,
                "success_rate": 1.0, "failure_rate": 0.0,
            },
        },
        "winner": None,
    }
    assert "exposure (cohort): launches=3\n" in text
    assert (
        "  claude-cloud attempts=3 reported=3 not_reported=0 unsettled=0 reported_rate=100.0% not_reported_rate=0.0%"
    ) in text
    for forbidden in ("winner", "succeeded", "success", "pass"):
        assert forbidden not in text.lower()
    for secret in (qa_cloud.REPO, qa_cloud.HEAD_A, qa_cloud.HEAD_B):
        assert secret not in raw_json
        assert secret not in text


def test_exposure_handles_unsettled_unlisted_retries_and_launch_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.decision(82, _head(82), LO + 82, reason=None, launched=True,
                  lane_runner="claude-cloud", lane_state="reported")
    snap.decision(83, _head(83), LO + 83, reason=None, failed_launch=True, launched=True,
                  lane_runner="claude-cloud", lane_state="reported")
    snap.decision(84, _head(84), LO + 84, reason=None, failed_launch=True,
                  lane_runner="claude-cloud")
    snap.decision(85, _head(85), LO + 85, reason=None, launched=True,
                  lane_runner="codex-cloud", lane_state="timed-out")
    codex_run = snap.conn.execute("SELECT run_id FROM qa_runs WHERE ticket_id = '85'").fetchone()[0]
    snap.conn.execute("INSERT INTO qa_lanes VALUES (?, ?, ?, NULL, 'codex-cloud', 'reported')",
                      (snap._id("lane"), codex_run, LO + 86))
    snap.conn.execute("INSERT INTO qa_lanes VALUES (?, ?, ?, NULL, 'codex-cloud', 'running')",
                      (snap._id("lane"), codex_run, LO + 87))
    snap.decision(86, _head(86), LO + 88, reason=None, launched=True,
                  lane_runner="cursor-cloud", lane_state="running")
    unlisted_long = "a" * 33
    snap.decision(87, _head(87), LO + 89, reason=None, launched=True,
                  lane_runner="Provider-0042-a1b2", lane_state="reported")
    snap.decision(88, _head(88), LO + 90, reason=None, launched=True,
                  lane_runner=unlisted_long, lane_state="gap")
    path = snap.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    report, text = _cli(path, capsys)
    after = hashlib.sha256(path.read_bytes()).hexdigest()

    assert after == before
    assert report["categories"] == {"launch-failed": 1, "launched": 6}
    assert report["exposure"] == {
        "launches": 8,
        "providers": {
            "claude-cloud": {
                "attempts": 2, "succeeded": 2, "failed": 0, "unsettled": 0,
                "success_rate": 1.0, "failure_rate": 0.0,
            },
            "codex-cloud": {
                "attempts": 3, "succeeded": 1, "failed": 1, "unsettled": 1,
                "success_rate": 0.5, "failure_rate": 0.5,
            },
            "cursor-cloud": {
                "attempts": 1, "succeeded": 0, "failed": 0, "unsettled": 1,
                "success_rate": None, "failure_rate": None,
            },
            "unlisted": {
                "attempts": 2, "succeeded": 1, "failed": 1, "unsettled": 0,
                "success_rate": 0.5, "failure_rate": 0.5,
            },
        },
        "winner": None,
    }
    assert (
        "  claude-cloud attempts=2 reported=2 not_reported=0 unsettled=0 reported_rate=100.0% not_reported_rate=0.0%"
    ) in text
    assert (
        "  codex-cloud attempts=3 reported=1 not_reported=1 unsettled=1 reported_rate=50.0% not_reported_rate=50.0%"
    ) in text
    assert (
        "  cursor-cloud attempts=1 reported=0 not_reported=0 unsettled=1 reported_rate=n/a not_reported_rate=n/a"
    ) in text
    assert (
        "  unlisted attempts=2 reported=1 not_reported=1 unsettled=0 reported_rate=50.0% not_reported_rate=50.0%"
    ) in text
    for forbidden in ("winner", "succeeded", "success", "pass"):
        assert forbidden not in text.lower()
    raw_json = json.dumps(report)
    for secret in (*snap.secrets, "Provider-0042-a1b2", unlisted_long):
        assert secret not in raw_json
        assert secret not in text


@pytest.mark.parametrize(("table", "column", "categories"), [
    ("qa_lanes", "state", {"launched": 1}),
    ("qa_lanes", "runner", {"launched": 1}),
    ("qa_lanes", "launch_called_at", {"launch-unavailable": 1}),
    ("qa_lanes", "reason", {"launch-unavailable": 1}),
    ("qa_runs", "state", {"launch-unavailable": 1}),
    ("qa_runs", "scope", {"scope-unavailable": 1}),
])
def test_exposure_unavailable_without_launch_evidence(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                      table: str, column: str,
                                                      categories: dict[str, int]) -> None:
    snap = Snapshot(tmp_path / "factory.db", launches=True)
    snap.decision(90, _head(90), LO + 90, reason=None, launched=True)
    snap.conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")

    report, text = _cli(snap.close(), capsys)

    assert report["categories"] == categories
    assert report["exposure"] == "unavailable"
    assert "exposure (cohort): unavailable\n" in text


TIMED_SCHEMA = """
CREATE TABLE qa_lanes (
    lane_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, runner TEXT NOT NULL, state TEXT NOT NULL, reason TEXT,
    started_at REAL NOT NULL, launch_called_at REAL, finished_at REAL
);
"""
FAILED = "launch-failed:LaunchFailed"


def _timeline(path: Path, decisions: list[dict], at: float | None = None) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA + TIMED_SCHEMA)
    for n, decision in enumerate(decisions):
        if at is not None and decision["at"] >= at:
            continue
        run_id = f"run-{n}"
        state = decision.get("state", "reported") if at is None else "running"
        conn.execute(
            "INSERT INTO qa_runs VALUES (?, ?, ?, ?, NULL, 'full', 'provider-x', 'primary', 'job', ?, NULL, NULL, ?)",
            (run_id, decision.get("repo", REPO), str(decision["pr"]), _head(decision["pr"]), state, decision["at"]),
        )
        for m, (runner, called, finished, final, reason) in enumerate(decision["lanes"]):
            if at is not None and called - 1 >= at:
                continue
            if at is not None and (finished is None or finished >= at):
                final, reason, finished = ("running", None, None) if called < at else ("launching", None, None)
                called = called if called < at else None
            conn.execute("INSERT INTO qa_lanes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (f"lane-{n}-{m}", run_id, runner, final, reason, called - 1 if called else LO, called,
                          finished))
    conn.commit()
    conn.close()
    return path


def _at(seconds: float) -> datetime:
    return datetime.fromtimestamp(LO + seconds, timezone.utc)


def _iso(seconds: float) -> str:
    return _at(seconds).strftime("%Y-%m-%dT%H:%M:%SZ")


REPRO = [{"pr": 6326, "at": LO + 1, "lanes": [("claude-cloud", LO + 450, LO + 640, "reported", None)]}]
RETURNED = {"claude-cloud": {"attempts": 1, "succeeded": 1, "failed": 0, "unsettled": 0, "success_rate": 1.0,
                             "failure_rate": 0.0}}
UNSETTLED = {"claude-cloud": {"attempts": 1, "succeeded": 0, "failed": 0, "unsettled": 1, "success_rate": None,
                              "failure_rate": None}}


@pytest.mark.parametrize(("as_of", "launches", "providers", "text"), [
    (None, 0, {}, "exposure (as of cutoff): no exposure (0 launches)\n"),
    (430, 0, {}, "exposure (as of cutoff): no exposure (0 launches)\n"),
    (450, 0, {}, "exposure (as of cutoff): no exposure (0 launches)\n"),
    (451, 1, UNSETTLED, "  claude-cloud attempts=1 reported=0 not_reported=0 unsettled=1 reported_rate=n/a"),
    (500, 1, UNSETTLED, "  claude-cloud attempts=1 reported=0 not_reported=0 unsettled=1 reported_rate=n/a"),
    (640, 1, UNSETTLED, "  claude-cloud attempts=1 reported=0 not_reported=0 unsettled=1 reported_rate=n/a"),
    (641, 1, RETURNED, "  claude-cloud attempts=1 reported=1 not_reported=0 unsettled=0 reported_rate=100.0%"),
])
def test_as_of_reading_counts_only_events_before_the_cutoff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], as_of: int | None, launches: int, providers: dict, text: str
) -> None:
    path = _timeline(tmp_path / "factory.db", REPRO)
    args = ["--project", REPO, "--db", str(path), "--since", _iso(0), "--until", _iso(430)]
    if as_of is not None:
        args += ["--as-of", _iso(as_of)]

    coverage.main([*args, "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    coverage.main(args)
    out = capsys.readouterr().out

    assert report["decisions"] == {"carried_in": 0, "in_window": 1, "after_window": 0}
    assert report["exposure"] == {"launches": 1, "providers": RETURNED, "winner": None}
    assert report["exposure_as_of"] == {"launches": launches, "providers": providers, "timing_unavailable": 0,
                                        "winner": None}
    assert "exposure (cohort): launches=1\n" in out
    assert text in out
    if not launches:
        assert out.count("%") == 2
    for forbidden in ("winner", "succeeded", "success", "pass", "2026-12"):
        assert forbidden not in out.lower()


CONTEMPORANEOUS = [
    {"pr": 60, "at": LO + 1, "lanes": [("claude-cloud", LO + 100, LO + 1200, "timed-out", None),
                                       ("claude-cloud", LO + 1300, LO + 1500, "reported", None)]},
    {"pr": 61, "at": LO + 2, "state": "cancelled",
     "lanes": [("codex-cloud", LO + 200, LO + 1100, "cancelled", None)]},
    {"pr": 62, "at": LO + 3, "lanes": [("claude-cloud", LO + 300, LO + 301, "gap", FAILED),
                                       ("claude-cloud", LO + 400, LO + 900, "reported", None)]},
    {"pr": 63, "at": LO - 50, "lanes": [("claude-cloud", LO + 500, LO + 600, "reported", None)]},
    {"pr": 64, "at": LO + 4, "repo": OTHER, "lanes": [("claude-cloud", LO + 100, LO + 200, "reported", None)]},
]


@pytest.mark.parametrize("cutoff", [50, 150, 301, 302, 450, 1000])
def test_as_of_matches_a_contemporaneous_snapshot(tmp_path: Path, cutoff: int) -> None:
    final = _timeline(tmp_path / "final.db", CONTEMPORANEOUS)
    then = _timeline(tmp_path / "then.db", CONTEMPORANEOUS, at=LO + cutoff)
    for pr in (60, 61, 62, 65):
        for path in (final, then):
            with sqlite3.connect(path) as conn:
                conn.execute("INSERT INTO jobs VALUES (?, ?, ?, 'review', 'codex-bot', 'c', ?, ?)",
                             (f"job-{pr}", REPO, str(pr), _head(pr), LO + pr))
            conn.close()

    report = coverage.build_report(final, repo=REPO, since=SINCE, until=_at(1000), as_of=_at(cutoff))
    snapshot = coverage.build_report(then, repo=REPO, since=SINCE, until=_at(1000), as_of=_at(cutoff))

    as_of = report["exposure_as_of"]
    assert as_of.pop("timing_unavailable") == 0
    assert as_of == snapshot["exposure"]
    assert report["decisions"] == snapshot["decisions"] == {"carried_in": 1, "in_window": 3, "after_window": 0}
    assert report["join"] == snapshot["join"] == {"ready_and_decision": 3, "ready_without_decision": 1,
                                                  "decision_without_ready": 0, "waived": "unavailable"}


def test_later_events_neither_hide_nor_settle_earlier_attempts(tmp_path: Path) -> None:
    path = _timeline(tmp_path / "factory.db", CONTEMPORANEOUS)

    report = coverage.build_report(path, repo=REPO, since=SINCE, until=_at(1000), as_of=_at(1000))

    assert report["categories"] == {"cancelled": 1, "launched": 2}
    assert report["exposure"] == {
        "launches": 3,
        "providers": {"claude-cloud": {"attempts": 3, "succeeded": 2, "failed": 1, "unsettled": 0,
                                       "success_rate": 0.6667, "failure_rate": 0.3333}},
        "winner": None,
    }
    assert report["exposure_as_of"] == {
        "launches": 3,
        "providers": {
            "claude-cloud": {"attempts": 2, "succeeded": 1, "failed": 0, "unsettled": 1, "success_rate": 1.0,
                             "failure_rate": 0.0},
            "codex-cloud": {"attempts": 1, "succeeded": 0, "failed": 0, "unsettled": 1, "success_rate": None,
                            "failure_rate": None},
        },
        "timing_unavailable": 0,
        "winner": None,
    }
    later = coverage.build_report(path, repo=REPO, since=SINCE, until=_at(1000), as_of=_at(2000))
    assert later["exposure_as_of"]["providers"]["codex-cloud"]["unsettled"] == 1
    assert later["exposure_as_of"]["providers"]["claude-cloud"]["attempts"] == 3
    cohort = set(coverage.REPORT_KEYS) - {"exposure_as_of"}
    assert {key: later[key] for key in cohort} == {key: report[key] for key in cohort}


def test_missing_finish_time_marks_as_of_attribution_unavailable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _timeline(tmp_path / "factory.db", [
        {"pr": 70, "at": LO + 1, "lanes": [("claude-cloud", LO + 10, None, "reported", None)]},
        {"pr": 71, "at": LO + 2, "lanes": [("claude-cloud", LO + 10, None, "gap", FAILED),
                                           ("codex-cloud", LO + 20, None, "running", None)]},
        {"pr": 72, "at": LO + 3, "lanes": [("cursor-cloud", LO + 600, None, "reported", None)]},
    ])
    args = ["--project", REPO, "--db", str(path), "--since", _iso(0), "--until", _iso(500)]

    coverage.main([*args, "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    coverage.main(args)
    out = capsys.readouterr().out

    assert report["exposure_as_of"] == {"launches": 1, "providers": {"codex-cloud": UNSETTLED["claude-cloud"]},
                                        "timing_unavailable": 2, "winner": None}
    assert "exposure (as of cutoff): launches=1 timing_unavailable=2\n" in out


def test_as_of_unavailable_without_finish_column(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _timeline(tmp_path / "factory.db", REPRO)
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE qa_lanes DROP COLUMN finished_at")
    conn.close()

    report, text = _cli(path, capsys)

    assert report["exposure"] == {"launches": 1, "providers": RETURNED, "winner": None}
    assert report["exposure_as_of"] == "unavailable"
    assert "exposure (as of cutoff): unavailable\n" in text


UNTIMED = [{"pr": 6326, "at": LO + 1, "lanes": [("claude-cloud", None, LO + 640, "reported", None)]}]


@pytest.mark.parametrize("as_of", [430, 500, 641])
def test_lane_without_launch_time_is_flagged_not_dropped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], as_of: int
) -> None:
    path = _timeline(tmp_path / "factory.db", UNTIMED)
    args = ["--project", REPO, "--db", str(path), "--since", _iso(0), "--until", _iso(430), "--as-of", _iso(as_of)]

    coverage.main([*args, "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    coverage.main(args)
    out = capsys.readouterr().out

    assert report["exposure"] == {"launches": 0, "providers": {}, "winner": None}
    assert report["exposure_as_of"] == {"launches": 0, "providers": {}, "timing_unavailable": 1, "winner": None}
    assert "exposure (cohort): no exposure (0 launches)\n" in out
    assert "exposure (as of cutoff): launches=0 timing_unavailable=1\n" in out


@pytest.mark.parametrize(("reason", "as_of", "unavailable", "text"), [
    (FAILED, 430, 1, "exposure (as of cutoff): launches=0 timing_unavailable=1\n"),
    (FAILED, 440, 1, "exposure (as of cutoff): launches=0 timing_unavailable=1\n"),
    (FAILED, 441, 0, "exposure (as of cutoff): no exposure (0 launches)\n"),
    ("launch-failed:BriefTooLarge", 430, 0, "exposure (as of cutoff): no exposure (0 launches)\n"),
])
@pytest.mark.parametrize("agent_column", [False, True])
def test_untimed_launch_failure_after_the_cutoff_is_flagged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], reason: str, as_of: int, unavailable: int, text: str,
    agent_column: bool,
) -> None:
    path = _timeline(tmp_path / "factory.db", [
        {"pr": 6326, "at": LO + 1, "lanes": [("claude-cloud", None, LO + 440, "gap", reason)]},
    ])
    if agent_column:
        with sqlite3.connect(path) as conn:
            conn.execute("ALTER TABLE qa_lanes ADD COLUMN agent_id TEXT")
        conn.close()
    args = ["--project", REPO, "--db", str(path), "--since", _iso(0), "--until", _iso(430), "--as-of", _iso(as_of)]

    coverage.main([*args, "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    coverage.main(args)
    out = capsys.readouterr().out

    assert report["exposure_as_of"] == {"launches": 0, "providers": {}, "timing_unavailable": unavailable,
                                        "winner": None}
    assert text in out


@pytest.mark.parametrize(("state", "reason", "agent", "unavailable"), [
    ("launching", None, None, 0),
    ("gap", FAILED, None, 0),
    ("cancelled", None, False, 0),
    ("cancelled", None, True, 1),
    ("cancelled", None, None, 1),
    ("reported", None, False, 1),
])
def test_known_never_launched_lane_is_not_flagged(
    tmp_path: Path, state: str, reason: str | None, agent: bool | None, unavailable: int
) -> None:
    path = _timeline(tmp_path / "factory.db", [{"pr": 80, "at": LO + 1, "lanes": [
        ("claude-cloud", LO + 10, LO + 20, "reported", None),
        ("codex-cloud", None, None if state == "launching" else LO + 30, state, reason),
    ]}])
    if agent is not None:
        with sqlite3.connect(path) as conn:
            conn.execute("ALTER TABLE qa_lanes ADD COLUMN agent_id TEXT")
            conn.execute("UPDATE qa_lanes SET agent_id = 'agent' WHERE runner = 'claude-cloud'")
            if agent:
                conn.execute("UPDATE qa_lanes SET agent_id = 'agent' WHERE runner = 'codex-cloud'")
        conn.close()

    report = coverage.build_report(path, repo=REPO, since=SINCE, until=_at(500))

    assert report["exposure"] == {"launches": 1, "providers": RETURNED, "winner": None}
    assert report["exposure_as_of"] == {"launches": 1, "providers": RETURNED, "timing_unavailable": unavailable,
                                        "winner": None}


@pytest.mark.parametrize("column", ["scope", "state", "reason", "patch_id"])
def test_as_of_reads_without_decision_category_columns(tmp_path: Path, column: str) -> None:
    path = _timeline(tmp_path / "factory.db", REPRO)
    with sqlite3.connect(path) as conn:
        conn.execute(f"ALTER TABLE qa_runs DROP COLUMN {column}")
    conn.close()

    report = coverage.build_report(path, repo=REPO, since=SINCE, until=_at(430), as_of=_at(500))

    assert report["exposure_as_of"] == {"launches": 1, "providers": UNSETTLED, "timing_unavailable": 0,
                                        "winner": None}
