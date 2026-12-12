import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from lib import eval_corpus, security_scan
from lib.dispatch.schema import StateSchema
from lib.orch_yml import SecurityScanSettings
from lib.queue import SQLiteJobQueue
from lib.wait_brief import DRAIN_LOCK_SUFFIX, RETENTION_SECONDS

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(path, clock=lambda: 100.0)
    StateSchema(state_path=path, connect=queue.connect).initialize()
    with closing(queue.connect()) as connection:
        yield connection


def test_dispatch_schema_creates_security_scans(db: sqlite3.Connection) -> None:
    columns = db.execute("PRAGMA table_info(security_scans)").fetchall()
    assert {c["name"] for c in columns} == {
        "repo", "ticket_id", "head", "status", "input_json", "surfaces_json",
        "findings_json", "detail", "attempts", "created_at", "updated_at",
    }
    assert {c["name"]: c["pk"] for c in columns if c["pk"]} == {"repo": 1, "ticket_id": 2, "head": 3}
    assert [c["name"] for c in db.execute("PRAGMA index_info(security_scans_status)")] == ["status", "updated_at"]


def test_ledger_constraints_survive_reinitialization(db: sqlite3.Connection) -> None:
    insert = (
        "INSERT INTO security_scans (repo, ticket_id, head, status, input_json, surfaces_json, created_at, updated_at) "
        "VALUES ('Org/repo', '7', 'abc', 'pending', '{}', '[]', 1, 1)"
    )
    db.execute(insert)
    security_scan.ensure_table(db)
    security_scan.ensure_table(db)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute(insert)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE security_scans SET status = 'done'")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE security_scans SET attempts = -1")


def test_enqueue_stores_capped_input_and_raw_surfaces(db: sqlite3.Connection) -> None:
    token = "ghp_apikey" + "a" * 36
    diff = f'--- a/main.py\n+++ b/main.py\n+value = "{token}"\n' + "+abc\n" * 12_000
    assert security_scan.enqueue(db, "Org/repo", 7, "abc", token, ["main.py"], diff, 10) is True
    (row,) = db.execute("SELECT * FROM security_scans")
    assert (row["repo"], row["ticket_id"], row["head"]) == ("Org/repo", "7", "abc")
    assert (row["status"], row["attempts"], row["created_at"], row["updated_at"]) == ("pending", 0, 10, 10)
    assert row["findings_json"] is None and row["detail"] is None
    stored = json.loads(row["input_json"])
    assert "ghp_" not in row["input_json"]
    assert stored["diff_text"].index("\n[truncated ") == security_scan.INPUT_DIFF_CAP
    surfaces = json.loads(row["surfaces_json"])
    assert surfaces == ["secrets-env"]
    change = security_scan.ScanInput("Org/repo", token, ("main.py",), diff, ("secrets-env",))
    assert security_scan.messages_from(stored, surfaces) == security_scan.build_messages(change)


def test_enqueue_once_per_head_in_caller_transaction(db: sqlite3.Connection) -> None:
    assert security_scan.enqueue(db, "Org/repo", "7", "abc", "Docs", ["docs/auth.md"], "", 1)
    (original,) = db.execute("SELECT * FROM security_scans")
    assert json.loads(original["surfaces_json"]) == []
    assert security_scan.enqueue(db, "Org/repo", "7", "abc", "Edit", ["auth.py"], "+login()", 2) is False
    assert db.execute("SELECT * FROM security_scans").fetchall() == [original]
    assert security_scan.enqueue(db, "Org/repo", "7", "def", "Edit", ["auth.py"], "+login()", 2)
    assert db.execute("SELECT count(*) FROM security_scans").fetchone()[0] == 2
    db.rollback()
    assert db.execute("SELECT * FROM security_scans").fetchall() == []


def test_prediction_records_export_newest_eligible_head_per_ticket(db: sqlite3.Connection, tmp_path: Path) -> None:
    db.executemany(
        "INSERT INTO security_scans (repo, ticket_id, head, status, created_at, updated_at, input_json, surfaces_json) "
        "VALUES (?, ?, ?, ?, ?, ?, '{}', '[]')",
        [
            ("Other/repo", "7", "abc", "findings", 1, 1),
            ("Org/repo", "7", "old", "findings", 2, 2),
            ("Org/repo", "7", "abc", "clean", 1, 3),
            ("Org/repo", "7", "new", "pending", 4, 4),
            ("Org/repo", "8", "z", "findings", 1, 3),
            ("Org/repo", "8", "a", "clean", 2, 3),
            ("Org/repo", "8", "b", "skipped", 2, 3),
            ("Org/repo", "9", "a", "pending", 1, 1),
            ("Org/repo", "9", "b", "rejected", 2, 2),
            ("Org/repo", "9", "c", "failed", 3, 3),
        ],
    )
    records = security_scan.prediction_records(db)
    assert records == [
        {"id": "Org/repo#7", "head": "abc", "flagged": False},
        {"id": "Org/repo#8", "head": "b", "flagged": False},
        {"id": "Other/repo#7", "head": "abc", "flagged": True},
    ]
    path = tmp_path / "predictions.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    assert eval_corpus.read_jsonl(path, "predictions") == {record["id"]: record for record in records}


def test_prediction_records_without_table() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        assert security_scan.prediction_records(connection) == []


ENDPOINT = "https://scan.example/v1"
SETTINGS = SecurityScanSettings(ENDPOINT, "SCAN_KEY", "m", 30)
ENV = {"SCAN_KEY": "k"}
NOW = 1_000_000_000.0
DAY = 86400


def fake_transport():
    calls = []

    def send(url, headers, data, timeout):
        calls.append((url, headers, data, timeout))
        raise AssertionError("the drain called the transport")

    send.calls = calls
    return send


def _drain(path: Path, send, now: float = NOW, config=SETTINGS) -> security_scan.DrainSummary:
    return security_scan.drain(path, config, ENV, transport=send, clock=lambda: now)


def _insert(
    db: sqlite3.Connection,
    head: str,
    *,
    surfaces_json: str = "[]",
    status: str = "pending",
    attempts: int = 0,
    updated_at: float = NOW - 10,
) -> None:
    db.execute(
        "INSERT INTO security_scans (repo, ticket_id, head, status, input_json, surfaces_json, attempts, "
        "created_at, updated_at) VALUES ('Org/repo', '7', ?, ?, '{}', ?, ?, ?, ?)",
        (head, status, surfaces_json, attempts, updated_at, updated_at),
    )
    db.commit()


def _rows(db: sqlite3.Connection) -> list[tuple]:
    return [tuple(row) for row in db.execute("SELECT * FROM security_scans ORDER BY repo, ticket_id, head")]


def _row(db: sqlite3.Connection, head: str) -> sqlite3.Row:
    return db.execute("SELECT * FROM security_scans WHERE head = ?", (head,)).fetchone()


def _seed_mixed(db: sqlite3.Connection) -> None:
    security_scan.enqueue(db, "Org/repo", "7", "docs", "Docs", ["docs/a.md"], "", NOW - 10)
    security_scan.enqueue(db, "Org/repo", "7", "auth", "Auth", ["auth.py"], "+login()", NOW - 10)
    db.commit()
    _insert(db, "bad", surfaces_json="not json")
    _insert(db, "claimed", surfaces_json='["auth"]', attempts=1)
    _insert(db, "old", status="clean", updated_at=NOW - 31 * DAY)


def _holder(path: Path) -> subprocess.Popen:
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, sys; f = open(sys.argv[1], 'a+'); fcntl.flock(f, fcntl.LOCK_EX); "
            "print('locked', flush=True); sys.stdin.read()",
            str(path),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None and holder.stdout.readline().strip() == "locked"
    return holder


def _release(holder: subprocess.Popen) -> None:
    assert holder.stdin is not None
    holder.stdin.close()
    holder.wait(timeout=10)


def _off_config(tmp_path: Path) -> SecurityScanSettings | None:
    from lib.orch_yml import load_orch_yml

    source = (ROOT / "config/orch.example.yml").read_text()
    path = tmp_path / "orch.yml"
    path.write_text(
        source + f"\nsecurity_scan:\n  mode: off\n  endpoint: {ENDPOINT}\n  api_key_env: SCAN_KEY\n  model: m\n"
    )
    config, _findings = load_orch_yml(path, allow_placeholders=True)
    assert config is not None
    return config.security_scan


@pytest.mark.parametrize(
    ("config", "environ"),
    [
        pytest.param(None, ENV, id="absent"),
        pytest.param("off", ENV, id="mode-off"),
        pytest.param(SETTINGS, {}, id="env-unset"),
        pytest.param(SETTINGS, {"SCAN_KEY": ""}, id="env-empty"),
        pytest.param(SETTINGS, {"SCAN_KEY": "  "}, id="env-blank"),
    ],
)
def test_disabled_drain_opens_nothing(tmp_path: Path, config, environ) -> None:
    if config == "off":
        config = _off_config(tmp_path)
    missing = tmp_path / "absent"
    send = fake_transport()

    summary = security_scan.drain(missing / "orch.db", config, environ, transport=send, clock=lambda: NOW)

    assert summary == security_scan.DrainSummary()
    assert not missing.exists()
    assert send.calls == []


def test_drain_never_creates_db(tmp_path: Path) -> None:
    send = fake_transport()
    with pytest.raises(sqlite3.OperationalError):
        _drain(tmp_path / "orch.db", send)
    assert not (tmp_path / "orch.db").exists()
    assert send.calls == []


def test_drain_without_table_creates_nothing(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    sqlite3.connect(path).close()
    send = fake_transport()
    assert _drain(path, send) == security_scan.DrainSummary()
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT * FROM sqlite_master").fetchall() == []
    assert send.calls == []


def test_drain_writes_only_security_scans(db: sqlite3.Connection, tmp_path: Path) -> None:
    _seed_mixed(db)
    db.execute(
        "INSERT INTO wait_briefs (repo, ticket_id, wait_key, status, input_json, attempts, created_at, updated_at) "
        "VALUES ('Org/repo', '7', 'k', 'pending', '{}', 1, 1, 1)"
    )
    db.commit()

    def others() -> list[str]:
        return [line for line in db.iterdump() if "security_scans" not in line]

    before = others()
    send = fake_transport()
    summary = _drain(tmp_path / "orch.db", send)
    assert summary == security_scan.DrainSummary(skipped=1, failed=1, interrupted=1, deleted=1)
    assert others() == before
    assert send.calls == []


def test_drain_busy_while_lock_held(db: sqlite3.Connection, tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    _seed_mixed(db)
    before = _rows(db)
    send = fake_transport()
    holder = _holder(Path(f"{path.resolve()}.security-scan.lock"))
    try:
        assert _drain(path, send) == security_scan.DrainSummary(busy=True)
        assert _rows(db) == before
    finally:
        _release(holder)

    other = _holder(Path(f"{path.resolve()}{DRAIN_LOCK_SUFFIX}"))
    try:
        assert _drain(path, send) == security_scan.DrainSummary(skipped=1, failed=1, interrupted=1, deleted=1)
    finally:
        _release(other)
    assert send.calls == []


def test_drain_skips_rows_without_surfaces(db: sqlite3.Connection, tmp_path: Path) -> None:
    security_scan.enqueue(db, "Org/repo", "7", "docs", "Docs", ["docs/auth.md"], "", NOW - 10)
    db.commit()
    send = fake_transport()
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(skipped=1)
    row = _row(db, "docs")
    assert (row["status"], row["attempts"], row["detail"], row["updated_at"]) == ("skipped", 0, None, NOW)
    assert send.calls == []


@pytest.mark.parametrize("surfaces_json", ["not json", "{}", '"auth"', '["nope"]'])
def test_drain_fails_unparsable_surfaces(db: sqlite3.Connection, tmp_path: Path, surfaces_json: str) -> None:
    _insert(db, "bad", surfaces_json=surfaces_json)
    send = fake_transport()
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(failed=1)
    row = _row(db, "bad")
    assert (row["status"], row["detail"], row["attempts"], row["updated_at"]) == ("failed", "bad-input", 0, NOW)
    assert send.calls == []


def test_drain_leaves_sensitive_rows_pending(db: sqlite3.Connection, tmp_path: Path) -> None:
    security_scan.enqueue(db, "Org/repo", "7", "auth", "Auth", ["auth.py"], "+login()", NOW - 10)
    db.commit()
    before = _rows(db)
    send = fake_transport()
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary()
    assert _rows(db) == before
    assert send.calls == []


def test_repeat_drain_changes_nothing(db: sqlite3.Connection, tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    _seed_mixed(db)
    send = fake_transport()
    _drain(path, send)
    settled = _rows(db)
    assert _drain(path, send, now=NOW + 29 * DAY) == security_scan.DrainSummary()
    assert _rows(db) == settled
    assert send.calls == []


def test_drain_fails_interrupted_claims(db: sqlite3.Connection, tmp_path: Path) -> None:
    _insert(db, "one", surfaces_json='["auth"]', attempts=1)
    _insert(db, "two", surfaces_json='["auth"]', attempts=2)
    send = fake_transport()
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(interrupted=2)
    for head in ("one", "two"):
        row = _row(db, head)
        assert (row["status"], row["detail"], row["updated_at"]) == ("failed", "interrupted", NOW)
    assert send.calls == []


def test_drain_prunes_terminal_rows_after_30_days(db: sqlite3.Connection, tmp_path: Path) -> None:
    terminal = ("clean", "findings", "skipped", "rejected", "failed")
    for status in terminal:
        _insert(db, f"expired-{status}", status=status, updated_at=NOW - RETENTION_SECONDS - 1)
        _insert(db, f"kept-{status}", status=status, updated_at=NOW - RETENTION_SECONDS)
    _insert(db, "pending", surfaces_json='["auth"]', updated_at=NOW - 90 * DAY)
    send = fake_transport()
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(deleted=5)
    heads = [row[2] for row in _rows(db)]
    assert heads == sorted(["pending", *(f"kept-{status}" for status in terminal)])
    assert send.calls == []
