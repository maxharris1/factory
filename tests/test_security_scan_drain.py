import json
import os
import resource
import signal
import sqlite3
import stat
import subprocess
import sys
from dataclasses import asdict
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from lib import cli, eval_corpus, security_scan
from lib.dispatch.schema import StateSchema
from lib.orch_yml import SecurityScanSettings
from lib.poll_source import HTTPResult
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


STORED = json.dumps({"repo": "Org/repo", "pr_title": "Auth", "changed_files": ["auth.py"], "diff_text": "+login()"})


def _envelope(content: object) -> str:
    return json.dumps({"choices": [{"message": {"content": content}}]})


CLEAN = HTTPResult(200, _envelope('{"status": "clean", "findings": []}'))
FINDING = {"severity": "high", "category": "authz", "file": "auth.py", "summary": "s", "evidence": "e"}
FINDINGS_PAYLOAD = json.dumps({"status": "findings", "findings": [FINDING]})


def scripted(*replies):
    calls = []
    queue = list(replies)

    def send(url, headers, data, timeout):
        calls.append((url, headers, data, timeout))
        if not queue:
            raise AssertionError("the drain called the transport")
        reply = queue.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    send.calls = calls
    return send


def _drain(path: Path, send, now: float = NOW, config=SETTINGS) -> security_scan.DrainSummary:
    return security_scan.drain(path, config, ENV, transport=send, clock=lambda: now)


def _insert(
    db: sqlite3.Connection,
    head: str,
    *,
    surfaces_json: str = "[]",
    input_json: str = STORED,
    status: str = "pending",
    attempts: int = 0,
    updated_at: float = NOW - 10,
) -> None:
    db.execute(
        "INSERT INTO security_scans (repo, ticket_id, head, status, input_json, surfaces_json, attempts, "
        "created_at, updated_at) VALUES ('Org/repo', '7', ?, ?, ?, ?, ?, ?, ?)",
        (head, status, input_json, surfaces_json, attempts, updated_at, updated_at),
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
    send = scripted()

    summary = security_scan.drain(missing / "orch.db", config, environ, transport=send, clock=lambda: NOW)

    assert summary == security_scan.DrainSummary()
    assert not missing.exists()
    assert send.calls == []


def test_drain_never_creates_db(tmp_path: Path) -> None:
    send = scripted()
    with pytest.raises(sqlite3.OperationalError):
        _drain(tmp_path / "orch.db", send)
    assert not (tmp_path / "orch.db").exists()
    assert send.calls == []


def test_drain_without_table_creates_nothing(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    sqlite3.connect(path).close()
    send = scripted()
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
    send = scripted(CLEAN)
    summary = _drain(tmp_path / "orch.db", send)
    assert summary == security_scan.DrainSummary(clean=1, skipped=1, failed=1, interrupted=1, deleted=1)
    assert others() == before
    assert len(send.calls) == 1


def test_drain_busy_while_lock_held(db: sqlite3.Connection, tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    _seed_mixed(db)
    before = _rows(db)
    send = scripted(CLEAN)
    holder = _holder(Path(f"{path.resolve()}.security-scan.lock"))
    try:
        assert _drain(path, send) == security_scan.DrainSummary(busy=True)
        assert _rows(db) == before
        assert send.calls == []
    finally:
        _release(holder)

    other = _holder(Path(f"{path.resolve()}{DRAIN_LOCK_SUFFIX}"))
    try:
        assert _drain(path, send) == security_scan.DrainSummary(
            clean=1, skipped=1, failed=1, interrupted=1, deleted=1
        )
    finally:
        _release(other)
    assert len(send.calls) == 1


def test_drain_skips_rows_without_surfaces(db: sqlite3.Connection, tmp_path: Path) -> None:
    security_scan.enqueue(db, "Org/repo", "7", "docs", "Docs", ["docs/auth.md"], "", NOW - 10)
    db.commit()
    send = scripted()
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(skipped=1)
    row = _row(db, "docs")
    assert (row["status"], row["attempts"], row["detail"], row["updated_at"]) == ("skipped", 0, None, NOW)
    assert send.calls == []


@pytest.mark.parametrize("surfaces_json", ["not json", "{}", '"auth"', '["nope"]'])
def test_drain_fails_unparsable_surfaces(db: sqlite3.Connection, tmp_path: Path, surfaces_json: str) -> None:
    _insert(db, "bad", surfaces_json=surfaces_json)
    send = scripted()
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(failed=1)
    row = _row(db, "bad")
    assert (row["status"], row["detail"], row["attempts"], row["updated_at"]) == ("failed", "bad-input", 0, NOW)
    assert send.calls == []


def test_repeat_drain_changes_nothing(db: sqlite3.Connection, tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    _seed_mixed(db)
    send = scripted(CLEAN)
    _drain(path, send)
    settled = _rows(db)
    assert _drain(path, send, now=NOW + 29 * DAY) == security_scan.DrainSummary()
    assert _rows(db) == settled
    assert len(send.calls) == 1


def test_drain_fails_interrupted_claims(db: sqlite3.Connection, tmp_path: Path) -> None:
    _insert(db, "one", surfaces_json='["auth"]', attempts=1)
    _insert(db, "two", surfaces_json='["auth"]', attempts=2)
    send = scripted()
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
    send = scripted(CLEAN)
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(clean=1, deleted=5)
    heads = [row[2] for row in _rows(db)]
    assert heads == sorted(["pending", *(f"kept-{status}" for status in terminal)])
    assert len(send.calls) == 1


@pytest.mark.parametrize(
    ("reply", "status", "detail", "field"),
    [
        pytest.param(CLEAN, "clean", None, "clean", id="clean"),
        pytest.param(HTTPResult(200, _envelope(FINDINGS_PAYLOAD)), "findings", None, "findings", id="findings"),
        pytest.param(HTTPResult(200, _envelope("garbage")), "rejected", "not-json", "rejected", id="rejected"),
        pytest.param(HTTPResult(500, "oops"), "failed", "http-500", "failed", id="http-500"),
        pytest.param(TimeoutError(), "failed", "timeout", "failed", id="timeout"),
    ],
)
def test_drain_records_each_outcome(
    db: sqlite3.Connection, tmp_path: Path, reply, status: str, detail: str | None, field: str
) -> None:
    _insert(db, "auth", surfaces_json='["auth"]')
    send = scripted(reply)
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(**{field: 1})
    row = _row(db, "auth")
    assert (row["status"], row["detail"], row["attempts"], row["updated_at"]) == (status, detail, 1, NOW)
    if status == "findings":
        parsed = security_scan.parse_findings(FINDINGS_PAYLOAD)
        assert json.loads(row["findings_json"]) == [asdict(f) for f in parsed.findings]
    else:
        assert row["findings_json"] is None
    assert len(send.calls) == 1


def test_drain_claims_before_scanning(db: sqlite3.Connection, tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    _insert(db, "a", surfaces_json='["auth"]')
    _insert(db, "b", surfaces_json='["auth"]')
    seen = []
    inner = scripted(CLEAN, CLEAN)

    def send(url, headers, data, timeout):
        with closing(sqlite3.connect(path)) as other:
            seen.append(other.execute("SELECT head, status, attempts FROM security_scans ORDER BY head").fetchall())
        return inner(url, headers, data, timeout)

    assert _drain(path, send) == security_scan.DrainSummary(clean=2)
    assert seen == [
        [("a", "pending", 1), ("b", "pending", 0)],
        [("a", "clean", 1), ("b", "pending", 1)],
    ]
    assert len(inner.calls) == 2


@pytest.mark.parametrize(
    "input_json",
    [
        "not json",
        "[]",
        "{}",
        json.dumps({"repo": "r", "pr_title": "t", "changed_files": []}),
        json.dumps({"repo": "r", "pr_title": "t", "changed_files": [], "diff_text": "", "extra": 1}),
        json.dumps({"repo": "r", "pr_title": "t", "changed_files": "a.py", "diff_text": ""}),
    ],
)
def test_drain_fails_unparsable_input_without_call(db: sqlite3.Connection, tmp_path: Path, input_json: str) -> None:
    _insert(db, "auth", surfaces_json='["auth"]', input_json=input_json)
    send = scripted()
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(failed=1)
    row = _row(db, "auth")
    assert (row["status"], row["detail"], row["attempts"], row["updated_at"]) == ("failed", "bad-input", 0, NOW)
    assert send.calls == []


def test_drain_sends_stored_input_unchanged(db: sqlite3.Connection, tmp_path: Path) -> None:
    token = "ghp_apikey" + "a" * 36
    diff = f'--- a/main.py\n+++ b/main.py\n+value = "{token}"\n' + "+abc\n" * 12_000
    security_scan.enqueue(db, "Org/repo", 7, "abc", token, ["main.py"], diff, NOW - 10)
    db.commit()
    row = _row(db, "abc")
    send = scripted(CLEAN)
    assert _drain(tmp_path / "orch.db", send) == security_scan.DrainSummary(clean=1)
    ((url, headers, data, timeout),) = send.calls
    expected = security_scan.messages_from(json.loads(row["input_json"]), json.loads(row["surfaces_json"]))
    messages = json.loads(data)["messages"]
    assert messages == list(expected)
    assert messages[1]["content"].count("[truncated ") == 1
    assert b"ghp_" not in data
    assert (url, headers["Authorization"], timeout) == (ENDPOINT, "Bearer k", 30.0)


def test_crashed_scan_becomes_interrupted(db: sqlite3.Connection, tmp_path: Path) -> None:
    class Crash(BaseException):
        pass

    path = tmp_path / "orch.db"
    _insert(db, "auth", surfaces_json='["auth"]')
    send = scripted(Crash())
    with pytest.raises(Crash):
        _drain(path, send)
    with closing(sqlite3.connect(path)) as other:
        assert other.execute("SELECT status, attempts FROM security_scans").fetchall() == [("pending", 1)]
    assert _drain(path, send) == security_scan.DrainSummary(interrupted=1)
    row = _row(db, "auth")
    assert (row["status"], row["detail"], row["attempts"]) == ("failed", "interrupted", 1)
    assert len(send.calls) == 1


SECURITY_SCAN_YML = f"\nsecurity_scan:\n  mode: report\n  endpoint: {ENDPOINT}\n  api_key_env: SCAN_KEY\n  model: m\n"
SENTINEL = "max@example.com"
ZERO = "clean=0 findings=0 rejected=0 skipped=0 failed=0 interrupted=0 deleted=0"


def _orch_yml(directory: Path, block: str = SECURITY_SCAN_YML) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "orch.yml"
    path.write_text((ROOT / "config/orch.example.yml").read_text() + block)
    return path


def _cli_transport(monkeypatch: pytest.MonkeyPatch, *replies):
    send = scripted(*replies)
    monkeypatch.setattr("lib.security_scan._default_transport", lambda: send)
    return send


def _drain_argv(path: Path, orch: Path) -> list[str]:
    return ["security-scan", "drain", "--db", str(path), "--orch", str(orch)]


def test_cli_drain_prints_counts_then_zero_on_repeat(db: sqlite3.Connection, tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("SCAN_KEY", "k")
    send = _cli_transport(monkeypatch, CLEAN)
    _seed_mixed(db)
    argv = _drain_argv(tmp_path / "orch.db", _orch_yml(tmp_path / "config"))

    assert cli.main(argv) == 0
    assert capsys.readouterr().out.strip() == "clean=1 findings=0 rejected=0 skipped=1 failed=1 interrupted=1 deleted=1"
    settled = _rows(db)

    assert cli.main(argv) == 0
    assert capsys.readouterr().out.strip() == ZERO
    assert _rows(db) == settled
    assert len(send.calls) == 1


@pytest.mark.parametrize(
    ("block", "environ"),
    [
        pytest.param("", {"SCAN_KEY": "k"}, id="absent"),
        pytest.param(SECURITY_SCAN_YML.replace("mode: report", "mode: off"), {"SCAN_KEY": "k"}, id="mode-off"),
        pytest.param(SECURITY_SCAN_YML, {}, id="env-unset"),
        pytest.param(SECURITY_SCAN_YML, {"SCAN_KEY": "  "}, id="env-blank"),
    ],
)
def test_cli_drain_disabled_opens_nothing(tmp_path: Path, monkeypatch, capsys, block, environ) -> None:
    monkeypatch.delenv("SCAN_KEY", raising=False)
    monkeypatch.delenv("ORCH_DB", raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    send = _cli_transport(monkeypatch)
    monkeypatch.setattr("lib.security_scan.sqlite3.connect", lambda *a, **k: pytest.fail("opened the database"))
    missing = tmp_path / "absent"

    assert cli.main(_drain_argv(missing / "orch.db", _orch_yml(tmp_path / "config", block))) == 0
    assert capsys.readouterr().out.strip() == "security-scan disabled"
    assert send.calls == []
    assert not missing.exists()


def test_cli_drain_busy_while_lock_held(db: sqlite3.Connection, tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("SCAN_KEY", "k")
    send = _cli_transport(monkeypatch, CLEAN)
    path = tmp_path / "orch.db"
    _seed_mixed(db)
    before = _rows(db)
    holder = _holder(Path(f"{path.resolve()}.security-scan.lock"))
    try:
        assert cli.main(_drain_argv(path, _orch_yml(tmp_path / "config"))) == 0
    finally:
        _release(holder)
    assert capsys.readouterr().out.strip() == "busy"
    assert _rows(db) == before
    assert send.calls == []


@pytest.mark.parametrize("case", ["invalid-orch", "missing-db", "drain-error"])
def test_cli_drain_error_exits_1_with_redacted_stderr(tmp_path: Path, monkeypatch, capsys, case) -> None:
    monkeypatch.setenv("SCAN_KEY", "k")
    send = _cli_transport(monkeypatch, CLEAN)
    orch = _orch_yml(tmp_path / "config")
    path = tmp_path / "orch.db"
    if case == "invalid-orch":
        token = "ghp_" + "A1b2" * 9
        orch = _orch_yml(tmp_path / SENTINEL, SECURITY_SCAN_YML.replace("https://", f"http://{token}@"))
    elif case == "missing-db":
        path = tmp_path / SENTINEL / "orch.db"
    else:
        path = tmp_path / SENTINEL / "orch.db"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(
                "CREATE TABLE security_scans (repo TEXT, ticket_id TEXT, head TEXT, status TEXT, "
                "input_json TEXT, surfaces_json TEXT, attempts INTEGER, created_at REAL)"
            )
            connection.commit()

    assert cli.main(_drain_argv(path, orch)) == 1
    err = capsys.readouterr().err
    assert err.startswith("orch security-scan drain:")
    assert SENTINEL not in err
    assert "ghp_" not in err
    assert send.calls == []


def test_cli_drain_undecodable_orch_exits_1(db: sqlite3.Connection, tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("SCAN_KEY", "k")
    send = _cli_transport(monkeypatch, CLEAN)
    orch = tmp_path / SENTINEL / "orch.yml"
    orch.parent.mkdir()
    orch.write_text("projects: []\n", encoding="utf-16")

    assert cli.main(_drain_argv(tmp_path / "orch.db", orch)) == 1
    err = capsys.readouterr().err
    assert err.startswith("orch security-scan drain:")
    assert SENTINEL not in err
    assert send.calls == []


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs file permissions that bind")
@pytest.mark.parametrize("case", ["unreadable-orch", "inaccessible-db-dir"])
def test_cli_drain_os_error_exits_1_with_redacted_stderr(tmp_path: Path, monkeypatch, capsys, case) -> None:
    monkeypatch.setenv("SCAN_KEY", "k")
    send = _cli_transport(monkeypatch, CLEAN)
    locked = tmp_path / SENTINEL
    if case == "unreadable-orch":
        orch = _orch_yml(locked)
        path = tmp_path / "orch.db"
        orch.chmod(0)
    else:
        orch = _orch_yml(tmp_path / "config")
        locked.mkdir()
        path = locked / "orch.db"
        locked.chmod(0)
    try:
        assert cli.main(_drain_argv(path, orch)) == 1
    finally:
        locked.chmod(0o700)
        if case == "unreadable-orch":
            orch.chmod(0o600)
    err = capsys.readouterr().err
    assert err.startswith("orch security-scan drain:")
    assert "Traceback" not in err
    assert SENTINEL not in err
    assert send.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param([], id="no-subcommand"),
        pytest.param(["drain", "--bogus"], id="unknown-flag"),
        pytest.param(["nope"], id="unknown-subcommand"),
        pytest.param(["drain"], id="drain-no-db"),
        pytest.param(["predictions", "--db", "orch.db"], id="predictions-no-out"),
    ],
)
def test_cli_usage_errors_exit_2(tmp_path: Path, monkeypatch, argv) -> None:
    monkeypatch.setenv("SCAN_KEY", "k")
    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.chdir(tmp_path)
    send = _cli_transport(monkeypatch)
    extra = ["--orch", str(_orch_yml(tmp_path / "config"))] if argv[:1] == ["drain"] else []

    assert cli.main(["security-scan", *argv, *extra]) == 2
    assert send.calls == []
    assert not (tmp_path / "orch.db").exists()


def test_cli_predictions_score_with_eval_corpus(db: sqlite3.Connection, tmp_path: Path, capsys) -> None:
    for ticket, status in [("1", "findings"), ("2", "clean"), ("3", "skipped"), ("4", "rejected"), ("5", "pending")]:
        db.execute(
            "INSERT INTO security_scans (repo, ticket_id, head, status, input_json, surfaces_json, created_at, "
            "updated_at) VALUES ('Org/repo', ?, 'abc', ?, '{}', '[]', 1, 1)",
            (ticket, status),
        )
    db.commit()
    out = tmp_path / "predictions.jsonl"

    assert cli.main(["security-scan", "predictions", "--db", str(tmp_path / "orch.db"), "--out", str(out)]) == 0
    assert capsys.readouterr().out.strip() == "predictions=3"
    expected = security_scan.prediction_records(db)
    assert out.read_text().splitlines() == [
        json.dumps(record, sort_keys=True, separators=(",", ":")) for record in expected
    ]

    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text(
        '{"id": "Org/repo#1", "label": "positive", "source": "revert"}\n'
        '{"id": "Org/repo#2", "label": "negative", "source": "clean-shipped"}\n'
        '{"id": "Org/repo#3", "label": "negative", "source": "clean-shipped"}\n'
    )
    assert cli.main(["eval-corpus", "score", "--corpus", str(corpus), "--predictions", str(out)]) == 0
    assert capsys.readouterr().out.splitlines()[:5] == ["total: 3", "tp: 1", "fp: 0", "tn: 2", "fn: 0"]


def test_cli_predictions_without_table_writes_empty_file(tmp_path: Path, capsys) -> None:
    path = tmp_path / "orch.db"
    sqlite3.connect(path).close()
    out = tmp_path / "predictions.jsonl"
    assert cli.main(["security-scan", "predictions", "--db", str(path), "--out", str(out)]) == 0
    assert capsys.readouterr().out.strip() == "predictions=0"
    assert out.read_bytes() == b""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_FSIZE and SIGXFSZ are POSIX")
def test_cli_predictions_failed_export_keeps_previous_file(db: sqlite3.Connection, tmp_path: Path) -> None:
    db.execute(
        "INSERT INTO security_scans (repo, ticket_id, head, status, input_json, surfaces_json, created_at, "
        "updated_at) VALUES ('Org/repo', '1', 'abc', 'findings', '{}', '[]', 1, 1)"
    )
    db.commit()
    # SQLite WAL makes even a read-only connection write -shm, so RLIMIT_FSIZE would fail there before the export runs.
    db.execute("PRAGMA journal_mode=DELETE")
    argv = ["security-scan", "predictions", "--db", str(tmp_path / "orch.db"), "--out", str(tmp_path / "predictions.jsonl")]
    assert cli.main(argv) == 0
    out = tmp_path / "predictions.jsonl"
    good = out.read_bytes()

    def tiny_file_limit() -> None:
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (16, resource.RLIM_INFINITY))

    result = subprocess.run(
        [sys.executable, "-c", "import sys; from lib import cli; sys.exit(cli.main(sys.argv[1:]))", *argv],
        cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, preexec_fn=tiny_file_limit,
        capture_output=True, text=True, timeout=60,
    )

    assert result.returncode == 1
    assert result.stderr.startswith("orch security-scan predictions:")
    assert "File too large" in result.stderr
    assert out.read_bytes() == good
    assert sorted(path.name for path in tmp_path.iterdir()) == ["orch.db", "predictions.jsonl"]


@pytest.mark.parametrize("case", ["missing-db", "out-is-db", "out-is-db-via-missing-dir", "out-is-db-via-symlink"])
def test_cli_predictions_error_exits_1(db: sqlite3.Connection, tmp_path: Path, capsys, case) -> None:
    path = tmp_path / "orch.db"
    if case == "missing-db":
        path = tmp_path / SENTINEL / "orch.db"
        out = tmp_path / "predictions.jsonl"
    elif case == "out-is-db":
        out = path
    elif case == "out-is-db-via-missing-dir":
        out = Path(f"{tmp_path}/missing/../orch.db")
    else:
        out = tmp_path / "link.db"
        out.symlink_to(path)
    before = path.read_bytes() if path.exists() else None

    assert cli.main(["security-scan", "predictions", "--db", str(path), "--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("orch security-scan predictions:")
    assert SENTINEL not in err
    if before is None:
        assert not path.parent.exists() and not out.exists()
    else:
        assert path.read_bytes() == before
        assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def _predictions_argv(db: sqlite3.Connection, tmp_path: Path, out: Path | None = None) -> list[str]:
    db.execute(
        "INSERT INTO security_scans (repo, ticket_id, head, status, input_json, surfaces_json, created_at, "
        "updated_at) VALUES ('Org/repo', '1', 'abc', 'findings', '{}', '[]', 1, 1)"
    )
    db.commit()
    out = out or tmp_path / "predictions.jsonl"
    return ["security-scan", "predictions", "--db", str(tmp_path / "orch.db"), "--out", str(out)]


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o604])
def test_cli_predictions_refresh_keeps_destination_mode(db: sqlite3.Connection, tmp_path: Path, mode: int) -> None:
    argv = _predictions_argv(db, tmp_path)
    out = tmp_path / "predictions.jsonl"
    out.write_text("previous\n")
    out.chmod(mode)
    old_umask = os.umask(0o022)
    try:
        assert cli.main(argv) == 0
    finally:
        os.umask(old_umask)
    assert out.read_text() != "previous\n"
    assert out.stat().st_mode & 0o7777 == mode


def test_cli_predictions_new_file_follows_umask(db: sqlite3.Connection, tmp_path: Path) -> None:
    argv = _predictions_argv(db, tmp_path)
    old_umask = os.umask(0o077)
    try:
        assert cli.main(argv) == 0
    finally:
        os.umask(old_umask)
    assert (tmp_path / "predictions.jsonl").stat().st_mode & 0o7777 == 0o600


def test_cli_predictions_refresh_rewrites_destination_in_place(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch
) -> None:
    argv = _predictions_argv(db, tmp_path)
    out = tmp_path / "predictions.jsonl"
    out.write_text("previous\n")
    inode = out.stat().st_ino
    before = sorted(p.name for p in tmp_path.iterdir())
    real_write = os.write
    seen: list[list[str]] = []

    def write(fd, data):
        seen.append(sorted(p.name for p in tmp_path.iterdir()))
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", write)
    assert cli.main(argv) == 0
    assert seen and all(names == before for names in seen)
    assert out.stat().st_ino == inode
    assert out.read_text().startswith('{"flagged":true')


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes require POSIX")
def test_cli_predictions_writes_to_named_pipe_without_replacing_it(
    db: sqlite3.Connection, tmp_path: Path, capsys
) -> None:
    fifo = tmp_path / "predictions"
    os.mkfifo(fifo)
    inode = fifo.lstat().st_ino
    argv = _predictions_argv(db, tmp_path, fifo)
    before = sorted(p.name for p in tmp_path.iterdir())
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert cli.main(argv) == 0
        assert os.read(reader, 4096) == b'{"flagged":true,"head":"abc","id":"Org/repo#1"}\n'
    finally:
        os.close(reader)
    assert capsys.readouterr().out.strip() == "predictions=1"
    assert stat.S_ISFIFO(fifo.lstat().st_mode)
    assert fifo.lstat().st_ino == inode
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_cli_predictions_accepts_230_byte_basename(db: sqlite3.Connection, tmp_path: Path, capsys) -> None:
    if os.pathconf(tmp_path, "PC_NAME_MAX") < 230:
        pytest.skip("filesystem limits names to under 230 bytes")
    out = tmp_path / ("x" * 230)
    argv = _predictions_argv(db, tmp_path, out)
    before = sorted(p.name for p in tmp_path.iterdir())
    assert cli.main(argv) == 0
    assert capsys.readouterr().out.strip() == "predictions=1"
    assert out.read_bytes() == b'{"flagged":true,"head":"abc","id":"Org/repo#1"}\n'
    inode = out.stat().st_ino
    db.execute("UPDATE security_scans SET status = 'clean'")
    db.commit()
    assert cli.main(argv) == 0
    assert out.read_bytes() == b'{"flagged":false,"head":"abc","id":"Org/repo#1"}\n'
    assert out.stat().st_ino == inode
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([*before, out.name])


_ACL_ACCESS = "system.posix_acl_access"
_ACL_DEFAULT = "system.posix_acl_default"
_NOBODY = 65534


def _acl(*entries: tuple[int, int, int]) -> bytes:
    """Linux xattr form of a POSIX ACL: version 2, then (tag, perm, id) entries."""
    undefined = 0xFFFFFFFF
    body = b"".join(
        tag.to_bytes(2, "little") + perm.to_bytes(2, "little") + (undefined if ident is None else ident).to_bytes(4, "little")
        for tag, perm, ident in entries
    )
    return (2).to_bytes(4, "little") + body


def _set_acl(path: Path, name: str, value: bytes) -> None:
    try:
        os.setxattr(path, name, value)
    except OSError as exc:
        pytest.skip(f"no POSIX ACLs here: {exc}")


def _read_acl(path: Path) -> bytes | None:
    try:
        return os.getxattr(path, _ACL_ACCESS)
    except OSError:
        return None


# USER_OBJ rw-, USER nobody ---, GROUP_OBJ r--, MASK r--, OTHER r--: mode 0644, but nobody may not read.
_DENY_NOBODY = _acl((0x01, 6, None), (0x02, 0, _NOBODY), (0x04, 4, None), (0x10, 4, None), (0x20, 4, None))
# USER_OBJ rw-, USER nobody r--, GROUP_OBJ r--, MASK r--, OTHER ---: new files in the directory let nobody read.
_INHERIT_NOBODY_READ = _acl((0x01, 6, None), (0x02, 4, _NOBODY), (0x04, 4, None), (0x10, 4, None), (0x20, 0, None))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="POSIX ACL xattrs are Linux")
def test_cli_predictions_refresh_keeps_destination_acl(db: sqlite3.Connection, tmp_path: Path) -> None:
    argv = _predictions_argv(db, tmp_path)
    out = tmp_path / "predictions.jsonl"
    out.write_text("previous\n")
    out.chmod(0o644)
    _set_acl(out, _ACL_ACCESS, _DENY_NOBODY)

    assert cli.main(argv) == 0
    assert out.read_text() != "previous\n"
    assert _read_acl(out) == _DENY_NOBODY


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="POSIX ACL xattrs are Linux")
def test_cli_predictions_refresh_inherits_no_directory_acl(db: sqlite3.Connection, tmp_path: Path) -> None:
    argv = _predictions_argv(db, tmp_path)
    out = tmp_path / "predictions.jsonl"
    out.write_text("previous\n")
    out.chmod(0o640)
    _set_acl(tmp_path, _ACL_DEFAULT, _INHERIT_NOBODY_READ)

    assert cli.main(argv) == 0
    assert out.read_text() != "previous\n"
    assert _read_acl(out) is None
    assert out.stat().st_mode & 0o7777 == 0o640


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_FSIZE and SIGXFSZ are POSIX")
def test_cli_predictions_failed_new_export_leaves_no_file(db: sqlite3.Connection, tmp_path: Path) -> None:
    argv = _predictions_argv(db, tmp_path)
    db.execute("PRAGMA journal_mode=DELETE")

    def tiny_file_limit() -> None:
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (16, resource.RLIM_INFINITY))

    result = subprocess.run(
        [sys.executable, "-c", "import sys; from lib import cli; sys.exit(cli.main(sys.argv[1:]))", *argv],
        cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, preexec_fn=tiny_file_limit,
        capture_output=True, text=True, timeout=60,
    )

    assert result.returncode == 1
    assert "File too large" in result.stderr
    assert sorted(path.name for path in tmp_path.iterdir()) == ["orch.db"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores write permission bits")
def test_cli_predictions_write_protected_destination_exits_1(db: sqlite3.Connection, tmp_path: Path, capsys) -> None:
    argv = _predictions_argv(db, tmp_path)
    out = tmp_path / "predictions.jsonl"
    out.write_text("previous\n")
    out.chmod(0o444)

    assert cli.main(argv) == 1
    assert capsys.readouterr().err.startswith("orch security-scan predictions:")
    assert out.read_text() == "previous\n"
    assert out.stat().st_mode & 0o7777 == 0o444
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores read permission bits")
def test_cli_predictions_unreadable_destination_fails_before_writing(db: sqlite3.Connection, tmp_path: Path, capsys) -> None:
    argv = _predictions_argv(db, tmp_path)
    out = tmp_path / "predictions.jsonl"
    out.write_text("previous\n")
    out.chmod(0o200)
    try:
        assert cli.main(argv) == 1
    finally:
        out.chmod(0o600)
    assert capsys.readouterr().err.startswith("orch security-scan predictions:")
    assert out.read_text() == "previous\n"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_FSIZE and SIGXFSZ are POSIX")
@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores read permission bits")
def test_cli_predictions_failed_refresh_of_unreadable_destination_keeps_previous(
    db: sqlite3.Connection, tmp_path: Path
) -> None:
    db.execute(
        "INSERT INTO security_scans (repo, ticket_id, head, status, input_json, surfaces_json, created_at, "
        "updated_at) VALUES ('Org/repo', '1', 'abc', 'clean', '{}', '[]', 1, 1)"
    )
    db.commit()
    db.execute("PRAGMA journal_mode=DELETE")
    out = tmp_path / "predictions.jsonl"
    argv = ["security-scan", "predictions", "--db", str(tmp_path / "orch.db"), "--out", str(out)]
    assert cli.main(argv) == 0
    good = out.read_bytes()
    db.execute("UPDATE security_scans SET status = 'findings'")
    db.commit()
    out.chmod(0o200)

    def tiny_file_limit() -> None:
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (16, resource.RLIM_INFINITY))

    try:
        result = subprocess.run(
            [sys.executable, "-c", "import sys; from lib import cli; sys.exit(cli.main(sys.argv[1:]))", *argv],
            cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, preexec_fn=tiny_file_limit,
            capture_output=True, text=True, timeout=60,
        )
    finally:
        out.chmod(0o600)

    assert result.returncode == 1
    assert result.stderr.startswith("orch security-scan predictions:")
    assert out.read_bytes() == good
