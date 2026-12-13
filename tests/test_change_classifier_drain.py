import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import change_classifier, cli, eval_corpus, eval_report, security_scan, wait_brief
from lib.change_classifier import (
    Classification,
    ClassifierConfig,
    ClassifierInput,
    build_messages,
    classify,
    classify_messages,
    parse_classification,
)
from lib.dispatch.schema import StateSchema
from lib.orch_yml import ChangeClassifierSettings, load_orch_yml
from lib.queue import SQLiteJobQueue
from tests.test_security_scan_drain import _holder, _release, scripted

_CHANGE = ClassifierInput(
    repo="Org/repo",
    ticket_id="4652",
    head="abc",
    goal="Keep reports private",
    criteria=("Check permissions",),
    policy_text="Report access changes require review.",
    changed_files=("lib/report.py",),
    diff_summary="+check_access(report)",
)
_RESULT_COLUMNS = (
    "risk_level", "needs_human_risk", "needs_human_decision", "ok_scope_preserved", "confidence", "payload_json",
)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(path, clock=lambda: 100.0)
    StateSchema(state_path=path, connect=queue.connect).initialize()
    with closing(queue.connect()) as connection:
        yield connection


def test_dispatch_schema_creates_change_classifications(db: sqlite3.Connection) -> None:
    columns = db.execute("PRAGMA table_info(change_classifications)").fetchall()
    assert {c["name"] for c in columns} == {
        "repo", "ticket_id", "head", "status", "input_json", "policy_sources_json", *_RESULT_COLUMNS,
        "detail", "attempts", "created_at", "updated_at",
    }
    assert {c["name"]: c["pk"] for c in columns if c["pk"]} == {"repo": 1, "ticket_id": 2, "head": 3}
    index = db.execute("PRAGMA index_info(change_classifications_status)")
    assert [c["name"] for c in index] == ["status", "updated_at"]


def test_ledger_constraints_survive_reinitialization(db: sqlite3.Connection, tmp_path: Path) -> None:
    insert = (
        "INSERT INTO change_classifications "
        "(repo, ticket_id, head, status, input_json, policy_sources_json, created_at, updated_at) "
        "VALUES ('Org/repo', '7', 'abc', 'pending', '{}', '[]', 1, 1)"
    )
    db.execute(insert)
    db.commit()
    change_classifier.ensure_table(db)
    change_classifier.ensure_table(db)
    path = tmp_path / "orch.db"
    StateSchema(state_path=path, connect=SQLiteJobQueue(path, clock=lambda: 100.0).connect).initialize()
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute(insert)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE change_classifications SET status = 'done'")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE change_classifications SET attempts = -1")


def test_enqueue_stores_redacted_capped_messages(db: sqlite3.Connection) -> None:
    token = "ghp_apikey" + "a" * 36
    marker = "MARKER-PAST-THE-CAP"
    diff = f"+value = '{token}'\n" + "+abc\n" * 5_000 + marker
    change = replace(_CHANGE, diff_summary=diff)
    assert len(diff) > change_classifier.INPUT_DIFF_CAP

    assert change_classifier.enqueue(db, change, ("factory.md", "AGENTS.md"), 10) is True

    (row,) = db.execute("SELECT * FROM change_classifications")
    assert (row["repo"], row["ticket_id"], row["head"]) == ("Org/repo", "4652", "abc")
    assert (row["status"], row["attempts"], row["created_at"], row["updated_at"]) == ("pending", 0, 10, 10)
    assert all(row[name] is None for name in (*_RESULT_COLUMNS, "detail"))
    stored = json.loads(row["input_json"])
    assert stored == {"messages": [dict(m) for m in build_messages(change)], "scope_check": False}
    assert token not in row["input_json"] and marker not in row["input_json"]
    assert all(diff not in str(value) for value in tuple(row))
    assert json.loads(row["policy_sources_json"]) == ["factory.md", "AGENTS.md"]


def test_enqueue_records_scope_check_for_followup(db: sqlite3.Connection) -> None:
    followup = replace(_CHANGE, prior_ok_comment="/ok ship it", followup_diff="+more")

    assert change_classifier.enqueue(db, followup, (), 10)

    (row,) = db.execute("SELECT input_json FROM change_classifications")
    stored = json.loads(row["input_json"])
    assert stored == {"messages": [dict(m) for m in build_messages(followup)], "scope_check": True}


def test_enqueue_once_per_head_in_caller_transaction(db: sqlite3.Connection) -> None:
    assert change_classifier.enqueue(db, _CHANGE, ("factory.md",), 1)
    (original,) = db.execute("SELECT * FROM change_classifications")

    assert change_classifier.enqueue(db, replace(_CHANGE, goal="Other"), (), 2) is False
    assert db.execute("SELECT * FROM change_classifications").fetchall() == [original]
    assert change_classifier.enqueue(db, replace(_CHANGE, head="def"), (), 2)
    assert db.execute("SELECT count(*) FROM change_classifications").fetchone()[0] == 2
    db.rollback()
    assert db.execute("SELECT * FROM change_classifications").fetchall() == []


_LOW = {
    "risk_level": "low",
    "needs_human_risk": False,
    "risk_reason": "",
    "needs_human_decision": False,
    "decision_question": "",
    "ok_scope_preserved": None,
    "confidence": "high",
}
_HIGH = {
    **_LOW,
    "risk_level": "high",
    "needs_human_risk": True,
    "risk_reason": "Changes report access.",
    "needs_human_decision": True,
    "decision_question": "Should admins see drafts?",
    "confidence": "medium",
}


def _content(body: str) -> str:
    return json.dumps({"choices": [{"message": {"content": body}}]})


def _reply(scope: bool | None) -> str:
    return _content(json.dumps({**_LOW, "ok_scope_preserved": scope}))


def _ok(body: str) -> SimpleNamespace:
    return SimpleNamespace(status=200, body=body)


@pytest.mark.parametrize(
    "change", [_CHANGE, replace(_CHANGE, head="def", prior_ok_comment="/ok ship it", followup_diff="+more")]
)
def test_classify_messages_sends_stored_messages(db: sqlite3.Connection, change: ClassifierInput) -> None:
    config = ClassifierConfig(endpoint="https://classifier.test/v1", api_key="sk-test", model="m", timeout_seconds=5)
    posted = []

    def send(url, headers, data, timeout):
        posted.append(json.loads(data.decode("utf-8")))
        return SimpleNamespace(status=200, body=_reply(True if change.prior_ok_comment else None))

    change_classifier.enqueue(db, change, (), 1)
    (row,) = db.execute("SELECT input_json FROM change_classifications WHERE head = ?", (change.head,))
    stored = json.loads(row["input_json"])

    result = classify_messages(config, stored["messages"], stored["scope_check"], send)

    assert posted[0]["messages"] == [dict(m) for m in build_messages(change)]
    assert result == classify(config, change, send)


def _classified(
    db: sqlite3.Connection, repo: str, ticket: str, head: str, *,
    status: str = "ready", risk: bool = False, decision: bool = False, at: float = 1.0,
) -> None:
    db.execute(
        "INSERT INTO change_classifications (repo, ticket_id, head, status, input_json, policy_sources_json, "
        "needs_human_risk, needs_human_decision, created_at, updated_at) VALUES (?, ?, ?, ?, '{}', '[]', ?, ?, ?, ?)",
        (repo, ticket, head, status, risk, decision, at, at),
    )


def _hold(db: sqlite3.Connection, repo: str, ticket: str, reasons: str) -> None:
    db.execute(
        "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
        "VALUES (?, ?, 'h', 'max', ?, '1', 1)",
        (repo, ticket, reasons),
    )


def _seed_buckets(db: sqlite3.Connection) -> None:
    _classified(db, "org/repo", "1", "a1", risk=True, decision=True)
    _hold(db, "org/repo", "1", "paths")
    _classified(db, "org/repo", "2", "a2", risk=True)
    _hold(db, "org/repo", "2", "label,paths")
    _classified(db, "org/repo", "3", "a3", risk=True)
    _classified(db, "org/repo", "4", "a4", decision=True)
    _hold(db, "org/repo", "4", "paths,visual-qa-review")
    _classified(db, "org/repo", "5", "a5")
    _hold(db, "org/repo", "5", "label")
    _classified(db, "org/repo", "6", "a6")
    _hold(db, "org/repo", "9", "paths")
    _classified(db, "org/repo", "10", "p", status="pending", risk=True, decision=True)
    _classified(db, "org/repo", "11", "r", status="rejected", risk=True, decision=True)
    _classified(db, "org/repo", "12", "f", status="failed", risk=True, decision=True)


def test_compare_counts_each_bucket(db: sqlite3.Connection) -> None:
    _seed_buckets(db)

    assert change_classifier.compare(db) == change_classifier.Comparison(
        both_held=2, classifier_only=1, hold_paths_only=1, neither=2, decision_flags=2
    )


def test_compare_newest_ready_row_wins(db: sqlite3.Connection) -> None:
    _classified(db, "org/repo", "7", "old", risk=True, decision=True, at=1)
    _classified(db, "org/repo", "7", "new", at=2)
    _classified(db, "org/repo", "7", "newest", status="rejected", risk=True, decision=True, at=3)

    assert change_classifier.compare(db) == change_classifier.Comparison(0, 0, 0, 1, 0)
    assert change_classifier.prediction_records(db) == [{"id": "org/repo#7", "head": "new", "flagged": False}]


def test_compare_folds_repo_case(db: sqlite3.Connection) -> None:
    _classified(db, "Org/Repo", "7", "new", risk=True, at=2)
    _classified(db, "org/repo", "7", "old", at=1)
    _hold(db, "org/repo", "7", "paths")

    assert change_classifier.compare(db) == change_classifier.Comparison(1, 0, 0, 0, 0)
    assert change_classifier.prediction_records(db) == [{"id": "org/repo#7", "head": "new", "flagged": True}]


def test_compare_missing_tables_count_as_empty(db: sqlite3.Connection) -> None:
    _seed_buckets(db)
    db.execute("DROP TABLE ship_holds")

    assert change_classifier.compare(db) == change_classifier.Comparison(0, 3, 0, 3, 2)
    with closing(sqlite3.connect(":memory:")) as bare:
        assert change_classifier.compare(bare) == change_classifier.Comparison(0, 0, 0, 0, 0)
        assert change_classifier.prediction_records(bare) == []


def test_compare_reads_one_snapshot(db: sqlite3.Connection, tmp_path: Path) -> None:
    _classified(db, "org/repo", "1", "a1", status="pending")
    _hold(db, "org/repo", "1", "paths")
    db.commit()
    interleaved = False

    def on_sql(sql: str) -> None:
        nonlocal interleaved
        if not interleaved and "sqlite_master" in sql and "change_classifications" in sql:
            interleaved = True
            db.execute("DELETE FROM ship_holds WHERE repo = 'org/repo' AND ticket_id = '1'")
            db.commit()
            db.execute(
                "UPDATE change_classifications SET status = 'ready', needs_human_risk = 1 "
                "WHERE repo = 'org/repo' AND ticket_id = '1' AND head = 'a1'"
            )
            db.commit()

    with closing(eval_report.open_snapshot(tmp_path / "orch.db")) as reader:
        reader.set_trace_callback(on_sql)
        assert change_classifier.compare(reader) == change_classifier.Comparison(0, 0, 0, 0, 0)
        assert interleaved
        assert change_classifier.compare(reader) == change_classifier.Comparison(0, 1, 0, 0, 0)


def test_compare_keeps_caller_transaction(db: sqlite3.Connection, tmp_path: Path) -> None:
    _seed_buckets(db)
    db.commit()
    expected = change_classifier.Comparison(2, 1, 1, 2, 2)

    with closing(eval_report.open_snapshot(tmp_path / "orch.db")) as reader:
        assert reader.in_transaction is False
        assert change_classifier.compare(reader) == expected
        assert reader.in_transaction is False

        reader.execute("BEGIN")
        assert reader.in_transaction is True
        assert change_classifier.compare(reader) == expected
        assert reader.in_transaction is True
        reader.execute("ROLLBACK")

    db.execute("BEGIN")
    _classified(db, "org/repo", "99", "u1", risk=True)
    assert change_classifier.compare(db) == change_classifier.Comparison(2, 2, 1, 2, 2)
    assert db.in_transaction is True
    db.rollback()
    assert change_classifier.compare(db) == expected
    assert db.in_transaction is False


def test_prediction_records_round_trip_through_eval_corpus(db: sqlite3.Connection, tmp_path: Path) -> None:
    _classified(db, "Org/Repo", "7", "old", at=1)
    _classified(db, "Org/Repo", "7", "new", risk=True, at=2)
    _classified(db, "org/repo", "10", "b", at=1)
    _classified(db, "a/b", "3", "c", risk=True, at=1)

    records = change_classifier.prediction_records(db)

    assert records == [
        {"id": "a/b#3", "head": "c", "flagged": True},
        {"id": "org/repo#10", "head": "b", "flagged": False},
        {"id": "org/repo#7", "head": "new", "flagged": True},
    ]
    path = tmp_path / "predictions.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    predictions = eval_corpus.read_jsonl(path, "predictions")
    corpus = {
        "a/b#3": {"id": "a/b#3", "label": "negative"},
        "org/repo#7": {"id": "org/repo#7", "label": "positive"},
        "org/repo#10": {"id": "org/repo#10", "label": "negative"},
    }
    result = eval_corpus.score(corpus, predictions)
    assert (result.tp, result.fp, result.tn, result.fn) == (1, 1, 1, 0)
    assert result.missing == result.extra == ()


SETTINGS = ChangeClassifierSettings("https://classifier.test/v1", "CLASSIFIER_KEY", "m", 30)
ENV = {"CLASSIFIER_KEY": "k"}
NOW = 1_000_000_000.0

_SHADOW = """
change_classifier:
  mode: shadow
  base_url: https://classifier.test/v1
  api_key_env: CLASSIFIER_KEY
  model: m
"""
_OFF = "\nchange_classifier: {mode: off}\n"


def _orch_yml(tmp_path: Path, block: str = _SHADOW) -> Path:
    example = Path(__file__).resolve().parents[1] / "config/orch.example.yml"
    path = tmp_path / "orch.yml"
    path.write_text(example.read_text() + block)
    return path


def _off_config(tmp_path: Path) -> ChangeClassifierSettings | None:
    config, _findings = load_orch_yml(_orch_yml(tmp_path, _OFF), allow_placeholders=True)
    assert config is not None
    return config.change_classifier


@pytest.mark.parametrize(
    ("settings", "environ"),
    [
        pytest.param(None, ENV, id="absent"),
        pytest.param("off", ENV, id="mode-off"),
        pytest.param(SETTINGS, {}, id="env-unset"),
        pytest.param(SETTINGS, {"CLASSIFIER_KEY": ""}, id="env-empty"),
        pytest.param(SETTINGS, {"CLASSIFIER_KEY": "  "}, id="env-blank"),
    ],
)
def test_disabled_drain_opens_nothing(tmp_path: Path, settings, environ) -> None:
    if settings == "off":
        settings = _off_config(tmp_path)
    missing = tmp_path / "absent"
    send = scripted()

    summary = change_classifier.drain(missing / "orch.db", settings, environ, transport=send, clock=lambda: NOW)

    assert summary == change_classifier.DrainSummary()
    assert not missing.exists()
    assert send.calls == []


def _drain(path: Path, send) -> change_classifier.DrainSummary:
    return change_classifier.drain(path, SETTINGS, ENV, transport=send, clock=lambda: NOW)


@contextmanager
def _held(path: Path, suffix: str) -> Iterator[None]:
    holder = _holder(Path(f"{path.resolve()}{suffix}"))
    try:
        yield
    finally:
        _release(holder)


def _rows(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute("SELECT * FROM change_classifications ORDER BY repo, ticket_id, head").fetchall()


def test_drain_busy_while_lock_held(db: sqlite3.Connection, tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    change_classifier.enqueue(db, _CHANGE, (), NOW)
    db.commit()
    before = _rows(db)
    send = scripted()

    with _held(path, ".change-classifier.lock"):
        assert _drain(path, send) == change_classifier.DrainSummary(busy=True)
        assert _rows(db) == before
        assert send.calls == []

    send = scripted(_ok(_reply(None)))
    with _held(path, wait_brief.DRAIN_LOCK_SUFFIX), _held(path, security_scan.DRAIN_LOCK_SUFFIX):
        assert _drain(path, send) == change_classifier.DrainSummary(ready=1)
        assert [(r["status"], r["attempts"]) for r in _rows(db)] == [("ready", 1)]
        assert len(send.calls) == 1


def test_drain_never_creates_db(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    send = scripted()
    with _held(path, ".change-classifier.lock"):
        assert _drain(path, send) == change_classifier.DrainSummary(busy=True)
    with pytest.raises(sqlite3.OperationalError):
        _drain(path, send)
    assert not path.exists()
    assert send.calls == []


def test_drain_without_table_creates_nothing(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    send = scripted()
    with closing(sqlite3.connect(path)) as connection:
        assert _drain(path, send) == change_classifier.DrainSummary()
        assert connection.execute("SELECT * FROM sqlite_master").fetchall() == []
    assert send.calls == []


_FOLLOWUP = replace(_CHANGE, head="b", prior_ok_comment="/ok ship it", followup_diff="+more")


def _states(path: Path) -> list[tuple[str, str, int]]:
    with closing(sqlite3.connect(path)) as other:
        return other.execute(
            "SELECT head, status, attempts FROM change_classifications ORDER BY head"
        ).fetchall()


def test_drain_claims_before_classifying(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "orch.db"
    assert change_classifier.enqueue(db, replace(_CHANGE, head="a"), (), NOW)
    assert change_classifier.enqueue(db, _FOLLOWUP, (), NOW)
    db.commit()
    stored = {row["head"]: json.loads(row["input_json"]) for row in _rows(db)}
    connections: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        connections.append(real_connect(*args, **kwargs))
        return connections[-1]

    monkeypatch.setattr(change_classifier.sqlite3, "connect", connect)
    seen = []
    replies = [_reply(None), _reply(True)]

    def send(url, headers, data, timeout):
        assert connections[0].in_transaction is False
        with closing(real_connect(path, timeout=0, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        seen.append(_states(path))
        return _ok(replies.pop(0))

    classify_calls = []
    real_classify = change_classifier.classify_messages

    def spy(config, messages, scope_check, transport=None):
        classify_calls.append((messages, scope_check))
        return real_classify(config, messages, scope_check, transport)

    monkeypatch.setattr(change_classifier, "classify_messages", spy)

    assert _drain(path, send) == change_classifier.DrainSummary(ready=2)
    assert seen == [
        [("a", "pending", 1), ("b", "pending", 0)],
        [("a", "ready", 1), ("b", "pending", 1)],
    ]
    assert classify_calls == [
        (stored["a"]["messages"], False),
        (stored["b"]["messages"], True),
    ]


@pytest.mark.parametrize("base_url", ["https://classifier.test/v1", "https://classifier.test/v1/"])
def test_drain_posts_to_chat_completions(db: sqlite3.Connection, tmp_path: Path, base_url: str) -> None:
    assert change_classifier.enqueue(db, _CHANGE, (), NOW)
    db.commit()
    (row,) = _rows(db)
    send = scripted(_ok(_reply(None)))
    settings = replace(SETTINGS, base_url=base_url)

    change_classifier.drain(tmp_path / "orch.db", settings, ENV, transport=send, clock=lambda: NOW)

    ((url, headers, data, timeout),) = send.calls
    assert url == "https://classifier.test/v1/chat/completions"
    assert headers["Authorization"] == "Bearer k"
    assert timeout == 30.0
    body = json.loads(data.decode("utf-8"))
    assert body["messages"] == json.loads(row["input_json"])["messages"]
    assert body["model"] == "m"


class _Crash(BaseException):
    pass


def test_crashed_classify_becomes_interrupted(db: sqlite3.Connection, tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    assert change_classifier.enqueue(db, _CHANGE, (), 5)
    db.commit()
    send = scripted(_Crash())

    with pytest.raises(_Crash):
        _drain(path, send)
    assert _settled(db) == [("abc", "pending", None, 1, NOW)]

    assert _drain(path, send) == change_classifier.DrainSummary(interrupted=1)
    assert _settled(db) == [("abc", "failed", "interrupted", 1, NOW)]
    assert len(send.calls) == 1


@pytest.mark.parametrize(
    ("change", "reply", "status", "detail"),
    [
        pytest.param(_CHANGE, _ok(_content(json.dumps(_HIGH))), "ready", None, id="ready-high"),
        pytest.param(_FOLLOWUP, _ok(_reply(True)), "ready", None, id="ready-scope"),
        pytest.param(_CHANGE, _ok(_content("not json")), "rejected", "not-json", id="not-json"),
        pytest.param(_CHANGE, _ok(_reply(True)), "rejected", "scope-mismatch", id="scope-mismatch"),
        pytest.param(_CHANGE, SimpleNamespace(status=500, body=""), "failed", "http-500", id="http-500"),
        pytest.param(_CHANGE, TimeoutError(), "failed", "timeout", id="timeout"),
        pytest.param(_CHANGE, _ok("{}"), "failed", "bad-response", id="bad-response"),
    ],
)
def test_drain_records_each_outcome(
    db: sqlite3.Connection, tmp_path: Path, change: ClassifierInput, reply, status: str, detail: str | None
) -> None:
    assert change_classifier.enqueue(db, change, (), 5)
    db.commit()
    send = scripted(reply)

    assert _drain(tmp_path / "orch.db", send) == change_classifier.DrainSummary(**{status: 1})

    (row,) = _rows(db)
    assert (row["status"], row["detail"], row["attempts"], row["updated_at"]) == (status, detail, 1, NOW)
    if status != "ready":
        assert all(row[name] is None for name in _RESULT_COLUMNS)
        return
    content = json.loads(reply.body)["choices"][0]["message"]["content"]
    expected = parse_classification(content, scope_check=change.prior_ok_comment is not None)
    assert isinstance(expected, Classification)
    assert (
        row["risk_level"], bool(row["needs_human_risk"]), bool(row["needs_human_decision"]),
        row["ok_scope_preserved"], row["confidence"],
    ) == (
        expected.risk_level, expected.needs_human_risk, expected.needs_human_decision,
        expected.ok_scope_preserved, expected.confidence,
    )
    assert json.loads(row["payload_json"]) == asdict(expected)


def test_drain_counts_a_mixed_batch(db: sqlite3.Connection, tmp_path: Path) -> None:
    _seed_mixed(db)
    for at, head in ((NOW + 1, "rejected"), (NOW + 2, "failed")):
        assert change_classifier.enqueue(db, replace(_CHANGE, head=head), (), at)
    db.commit()
    send = scripted(_ok(_reply(None)), _ok(_content("[]")), SimpleNamespace(status=503, body=""))

    assert _drain(tmp_path / "orch.db", send) == change_classifier.DrainSummary(
        ready=1, rejected=1, failed=2, interrupted=1, deleted=1
    )
    assert [(head, status, detail) for head, status, detail, *_ in _settled(db)] == [
        ("abc", "ready", None),
        ("bad", "failed", "bad-input"),
        ("claimed", "failed", "interrupted"),
        ("failed", "failed", "http-503"),
        ("rejected", "rejected", "not-json"),
    ]


class LeakKey123Error(Exception):
    pass


def test_failed_detail_never_holds_the_key(db: sqlite3.Connection, tmp_path: Path) -> None:
    assert change_classifier.enqueue(db, _CHANGE, (), 5)
    db.commit()
    send = scripted(LeakKey123Error("LeakKey123"))

    summary = change_classifier.drain(
        tmp_path / "orch.db", SETTINGS, {"CLASSIFIER_KEY": "LeakKey123"}, transport=send, clock=lambda: NOW
    )

    assert summary == change_classifier.DrainSummary(failed=1)
    assert _settled(db) == [("abc", "failed", "transport", 1, NOW)]
    assert not any("LeakKey123" in line for line in db.iterdump())


def _settled(db: sqlite3.Connection) -> list[tuple[str, str, str, int, float]]:
    return [
        (row["head"], row["status"], row["detail"], row["attempts"], row["updated_at"])
        for row in _rows(db)
    ]


def test_drain_fails_interrupted_claims(db: sqlite3.Connection, tmp_path: Path) -> None:
    for head, attempts in (("one", 1), ("two", 2)):
        assert change_classifier.enqueue(db, replace(_CHANGE, head=head), (), 5)
        db.execute("UPDATE change_classifications SET attempts = ? WHERE head = ?", (attempts, head))
    db.commit()
    send = scripted()

    assert _drain(tmp_path / "orch.db", send) == change_classifier.DrainSummary(interrupted=2)
    assert _settled(db) == [("one", "failed", "interrupted", 1, NOW), ("two", "failed", "interrupted", 2, NOW)]
    assert send.calls == []


_MESSAGES = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]


@pytest.mark.parametrize(
    "input_json",
    [
        pytest.param("not json", id="not-json"),
        pytest.param("[]", id="list"),
        pytest.param("{}", id="empty"),
        pytest.param(json.dumps({"scope_check": False}), id="no-messages"),
        pytest.param(json.dumps({"messages": _MESSAGES}), id="no-scope-check"),
        pytest.param(json.dumps({"messages": _MESSAGES, "scope_check": False, "x": 1}), id="extra-key"),
        pytest.param(json.dumps({"messages": _MESSAGES, "scope_check": 1}), id="scope-int"),
        pytest.param(json.dumps({"messages": _MESSAGES, "scope_check": "true"}), id="scope-str"),
        pytest.param(json.dumps({"messages": _MESSAGES[0], "scope_check": False}), id="messages-dict"),
        pytest.param(json.dumps({"messages": _MESSAGES[:1], "scope_check": False}), id="one-message"),
        pytest.param(json.dumps({"messages": [*_MESSAGES, _MESSAGES[1]], "scope_check": False}), id="three"),
        pytest.param(
            json.dumps({"messages": [{"role": "system"}, _MESSAGES[1]], "scope_check": False}), id="no-content"
        ),
        pytest.param(
            json.dumps({"messages": [{**_MESSAGES[0], "name": "x"}, _MESSAGES[1]], "scope_check": False}),
            id="message-extra-key",
        ),
        pytest.param(
            json.dumps({"messages": [{"role": "system", "content": None}, _MESSAGES[1]], "scope_check": False}),
            id="content-null",
        ),
        pytest.param(
            json.dumps({"messages": [{"role": 1, "content": "s"}, _MESSAGES[1]], "scope_check": False}),
            id="role-int",
        ),
    ],
)
def test_drain_fails_bad_input_without_call(db: sqlite3.Connection, tmp_path: Path, input_json: str) -> None:
    db.execute(
        "INSERT INTO change_classifications "
        "(repo, ticket_id, head, status, input_json, policy_sources_json, created_at, updated_at) "
        "VALUES ('Org/repo', '7', 'bad', 'pending', ?, '[]', 5, 5)",
        (input_json,),
    )
    db.commit()
    send = scripted()

    assert _drain(tmp_path / "orch.db", send) == change_classifier.DrainSummary(failed=1)
    assert _settled(db) == [("bad", "failed", "bad-input", 0, NOW)]
    assert send.calls == []


def test_drain_prunes_terminal_rows_after_30_days(db: sqlite3.Connection, tmp_path: Path) -> None:
    boundary = NOW - wait_brief.RETENTION_SECONDS
    for status in ("ready", "rejected", "failed"):
        _classified(db, "org/repo", "1", f"{status}-old", status=status, at=boundary - 1)
        _classified(db, "org/repo", "1", f"{status}-kept", status=status, at=boundary)
    old = NOW - 90 * 86400
    assert change_classifier.enqueue(db, replace(_CHANGE, repo="org/repo", ticket_id="1", head="queued"), (), old)
    assert change_classifier.enqueue(db, replace(_CHANGE, repo="org/repo", ticket_id="1", head="claimed"), (), old)
    db.execute("UPDATE change_classifications SET attempts = 1 WHERE head = 'claimed'")
    db.commit()
    path = tmp_path / "orch.db"
    send = scripted(_ok(_reply(None)))

    assert _drain(path, send) == change_classifier.DrainSummary(ready=1, interrupted=1, deleted=3)
    assert _settled(db) == [
        ("claimed", "failed", "interrupted", 1, NOW),
        ("failed-kept", "failed", None, 0, boundary),
        ("queued", "ready", None, 1, NOW),
        ("ready-kept", "ready", None, 0, boundary),
        ("rejected-kept", "rejected", None, 0, boundary),
    ]
    after = _rows(db)
    assert _drain(path, send) == change_classifier.DrainSummary()
    assert _rows(db) == after
    assert len(send.calls) == 1


def _seed_mixed(db: sqlite3.Connection) -> None:
    assert change_classifier.enqueue(db, _CHANGE, (), NOW)
    assert change_classifier.enqueue(db, replace(_CHANGE, head="claimed"), (), 5)
    db.execute("UPDATE change_classifications SET attempts = 1 WHERE head = 'claimed'")
    db.execute(
        "INSERT INTO change_classifications "
        "(repo, ticket_id, head, status, input_json, policy_sources_json, created_at, updated_at) "
        "VALUES ('Org/repo', '4652', 'bad', 'pending', '{}', '[]', 5, 5)"
    )
    _classified(db, "org/repo", "1", "expired", status="ready", at=1)


def test_repeat_drain_changes_nothing(db: sqlite3.Connection, tmp_path: Path) -> None:
    _seed_mixed(db)
    db.commit()
    path = tmp_path / "orch.db"
    send = scripted(_ok(_reply(None)))

    assert _drain(path, send) == change_classifier.DrainSummary(ready=1, failed=1, interrupted=1, deleted=1)
    rows = _rows(db)
    dump = list(db.iterdump())
    assert _drain(path, send) == change_classifier.DrainSummary()
    assert _rows(db) == rows
    assert list(db.iterdump()) == dump
    assert len(send.calls) == 1


def test_drain_writes_only_change_classifications(db: sqlite3.Connection, tmp_path: Path) -> None:
    _seed_mixed(db)
    db.execute(
        "INSERT INTO ticket_state (repo, ticket_id, workflow_state, gate_count, stuck) "
        "VALUES ('Org/repo', '4652', 'building', 0, 0)"
    )
    _hold(db, "Org/repo", "4652", "paths")
    wait_brief.ensure_table(db)
    db.execute(
        "INSERT INTO wait_briefs (repo, ticket_id, wait_key, status, input_json, attempts, created_at, updated_at) "
        "VALUES ('Org/repo', '4652', '1', 'pending', '{}', 1, 5, 5)"
    )
    db.commit()
    others = [line for line in db.iterdump() if "change_classifications" not in line]
    tickets = db.execute("SELECT * FROM ticket_state").fetchall()
    holds = db.execute("SELECT * FROM ship_holds").fetchall()
    send = scripted(_ok(_reply(None)))

    summary = _drain(tmp_path / "orch.db", send)

    assert summary == change_classifier.DrainSummary(ready=1, failed=1, interrupted=1, deleted=1)
    assert [line for line in db.iterdump() if "change_classifications" not in line] == others
    assert db.execute("SELECT * FROM ticket_state").fetchall() == tickets
    assert db.execute("SELECT * FROM ship_holds").fetchall() == holds
    assert len(send.calls) == 1


@pytest.fixture
def cli_transport(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLASSIFIER_KEY", "k")
    monkeypatch.delenv("ORCH_DB", raising=False)
    send = scripted(_ok(_reply(None)))
    monkeypatch.setattr(change_classifier, "_default_transport", lambda: send)
    return send


def test_cli_drain_prints_counts_then_zero_on_repeat(db, tmp_path, cli_transport, monkeypatch, capsys) -> None:
    _seed_mixed(db)
    db.commit()
    monkeypatch.setenv("ORCH_DB", str(tmp_path / "orch.db"))
    argv = ["classify", "drain", "--orch", str(_orch_yml(tmp_path))]

    assert cli.main(argv) == 0
    assert capsys.readouterr().out == "ready=1 rejected=0 failed=1 interrupted=1 deleted=1\n"
    settled = _rows(db)

    assert cli.main(argv) == 0
    assert capsys.readouterr().out == "ready=0 rejected=0 failed=0 interrupted=0 deleted=0\n"
    assert _rows(db) == settled
    assert len(cli_transport.calls) == 1


@pytest.mark.parametrize(
    ("block", "key"), [("", "k"), (_OFF, "k"), (_SHADOW, None), (_SHADOW, "  ")],
    ids=["absent", "mode-off", "env-unset", "env-blank"],
)
def test_cli_drain_disabled_opens_nothing(tmp_path, cli_transport, monkeypatch, capsys, block, key) -> None:
    if key is None:
        monkeypatch.delenv("CLASSIFIER_KEY")
    else:
        monkeypatch.setenv("CLASSIFIER_KEY", key)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened database"))
    missing = tmp_path / "absent"
    argv = ["classify", "drain", "--orch", str(_orch_yml(tmp_path, block))]

    for extra in ([], ["--db", str(missing / "orch.db")]):
        assert cli.main(argv + extra) == 0
        assert capsys.readouterr().out == "classify disabled\n"
    assert cli_transport.calls == []
    assert not missing.exists()


def test_cli_drain_busy_while_lock_held(db, tmp_path, cli_transport, capsys) -> None:
    _seed_mixed(db)
    db.commit()
    before = _rows(db)
    path = tmp_path / "orch.db"

    with _held(path, ".change-classifier.lock"):
        assert cli.main(["classify", "drain", "--db", str(path), "--orch", str(_orch_yml(tmp_path))]) == 0
    assert capsys.readouterr().out == "busy\n"
    assert _rows(db) == before
    assert cli_transport.calls == []


@pytest.mark.parametrize("case", ["invalid-orch", "missing-db", "drain-error"])
def test_cli_drain_error_exits_1_with_redacted_stderr(tmp_path, cli_transport, capsys, case) -> None:
    sentinel = "max@example.com"
    path = tmp_path / sentinel / "orch.db"
    if case == "invalid-orch":
        path.parent.mkdir()
        token = "ghp_" + "A1b2" * 9
        orch = _orch_yml(path.parent, _SHADOW.replace("https://", f"http://{token}@"))
    else:
        orch = _orch_yml(tmp_path)
    if case == "drain-error":
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE change_classifications (status TEXT)")

    assert cli.main(["classify", "drain", "--db", str(path), "--orch", str(orch)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("orch classify drain:")
    assert sentinel not in err and "ghp_" not in err
    assert cli_transport.calls == []
    if case == "missing-db":
        assert "no database at" in err
        assert not path.parent.exists()
    elif case == "invalid-orch":
        assert "base_url" in err


@pytest.mark.parametrize("argv", [[], ["drain", "--bogus"], ["nope"], ["drain"], ["compare"]])
def test_cli_usage_errors_exit_2(tmp_path, cli_transport, monkeypatch, capsys, argv) -> None:
    monkeypatch.chdir(tmp_path)
    extra = ["--orch", str(_orch_yml(tmp_path))] if argv[:1] == ["drain"] else []
    assert cli.main(["classify", *argv, *extra]) == 2
    assert "orch classify" in capsys.readouterr().err
    assert cli_transport.calls == []
    assert not (tmp_path / "orch.db").exists()


def test_cli_compare_prints_buckets(db: sqlite3.Connection, tmp_path: Path, capsys) -> None:
    _seed_buckets(db)
    db.commit()
    argv = ["classify", "compare", "--db", str(tmp_path / "orch.db")]
    expected = dict(both_held=2, classifier_only=1, hold_paths_only=1, neither=2, decision_flags=2)

    assert cli.main(argv) == 0
    assert capsys.readouterr().out == "both_held=2 classifier_only=1 hold_paths_only=1 neither=2 decision_flags=2\n"
    assert cli.main([*argv, "--json"]) == 0
    output = capsys.readouterr().out
    assert json.loads(output) == expected
    assert output == json.dumps(expected, sort_keys=True) + "\n"


def test_cli_compare_opens_db_read_only(tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "orch.db"
    sqlite3.connect(path).close()
    before = path.read_bytes()
    compare = change_classifier.compare

    def check_read_only(connection):
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("CREATE TABLE probe (id INTEGER)")
        return compare(connection)

    monkeypatch.setattr(change_classifier, "compare", check_read_only)
    assert cli.main(["classify", "compare", "--db", str(path)]) == 0
    assert capsys.readouterr().out == "both_held=0 classifier_only=0 hold_paths_only=0 neither=0 decision_flags=0\n"
    assert path.read_bytes() == before


def test_cli_compare_predictions_score_with_eval_corpus(db: sqlite3.Connection, tmp_path: Path, capsys) -> None:
    _classified(db, "Org/repo", "2", "b")
    _classified(db, "Org/repo", "1", "a", risk=True)
    db.commit()
    out = tmp_path / "predictions.jsonl"
    argv = ["classify", "compare", "--db", str(tmp_path / "orch.db"), "--predictions-out", str(out)]

    assert cli.main(argv) == 0
    assert "classifier_only=1" in capsys.readouterr().out
    assert out.read_text() == (
        '{"flagged":true,"head":"a","id":"org/repo#1"}\n'
        '{"flagged":false,"head":"b","id":"org/repo#2"}\n'
    )
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text(
        '{"id":"org/repo#1","label":"positive","source":"revert"}\n'
        '{"id":"org/repo#2","label":"negative","source":"clean-shipped"}\n'
    )
    assert cli.main(["eval-corpus", "score", "--corpus", str(corpus), "--predictions", str(out)]) == 0
    assert capsys.readouterr().out.splitlines()[:5] == ["total: 2", "tp: 1", "fp: 0", "tn: 1", "fn: 0"]


@pytest.mark.parametrize("case", ["missing-db", "same-db", "hard-link"])
def test_cli_compare_error_exits_1(tmp_path: Path, capsys, case: str) -> None:
    path = tmp_path / "orch.db"
    out = tmp_path / "predictions.jsonl"
    if case != "missing-db":
        with closing(sqlite3.connect(path)) as connection:
            change_classifier.ensure_table(connection)
        before = path.read_bytes()
        if case == "hard-link":
            out.hardlink_to(path)
        else:
            out = path

    assert cli.main(["classify", "compare", "--db", str(path), "--predictions-out", str(out)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("orch classify compare:")
    if case == "missing-db":
        assert not path.exists() and not out.exists()
    else:
        assert "--predictions-out must differ from --db" in err
        assert path.read_bytes() == before
