from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from lib.dashboard import collect_snapshot
from lib.pstack_pin import ROOT
from lib.role_router import load_routing_yml
from lib.routing_settings import change, ensure_table
from tests.test_dashboard import NOW, seeded

SHIPPED_YML = ROOT / "config" / "routing.yml"
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
OVERRIDE = {
    "claude": {"difficulty": "hard", "build": 50, "review": 50},
    "codex": {"difficulty": "any", "build": 25, "review": 50},
    "gemini": {"difficulty": "easy", "build": 25, "review": 0},
}
OVERRIDE_LINE = "build: claude 50 hard, codex 25, gemini 25 easy; review: claude 50, codex 50, gemini 0"


def _cell(model, share, *, listed=True, on=True, flag=None):
    return {"model": model, "listed": listed, "on": on, "share": share, "flag": flag}


def _row(harness, difficulty, build, review):
    return {"harness": harness, "difficulty": difficulty, "build": build, "review": review}


def _yml(tmp_path: Path, *, drop: tuple[tuple[str, str], ...] = (), name: str = "routing.yml") -> Path:
    table = yaml.safe_load(SHIPPED_YML.read_text(encoding="utf-8"))
    for harness, role in drop:
        for slot, pool in table["roles"].items():
            if slot.split(":")[0] == role:
                table["roles"][slot] = [c for c in pool if c["harness"] != harness]
    path = tmp_path / name
    path.write_text(yaml.safe_dump(table), encoding="utf-8")
    return path


def _config(path: Path):
    config, _ = load_routing_yml(path)
    assert config is not None
    return config


def _save(db, yml, request_id, value, *, expect, actor="max", now=NOW - 300):
    return change(
        db,
        _config(yml),
        request_id=request_id,
        actor=actor,
        approver=actor,
        action="save",
        expect=expect,
        value=value,
        now=now,
    )


def _reset(db, yml, request_id, *, expect, actor="max", now=NOW - 100):
    return change(
        db, _config(yml), request_id=request_id, actor=actor, approver=actor, action="reset", expect=expect, now=now
    )


def _editor(db, log, yml=None) -> dict:
    kwargs = {} if yml is None else {"routing_path": yml}
    return collect_snapshot(db, log, now=NOW, **kwargs)["routing_editor"]


SHIPPED_DEFAULT_ROWS = [
    _row("claude", "any", _cell("claude-opus-5-5", None), _cell("claude-opus-5-5", None)),
    _row("codex", "any", _cell("gpt-6.2-astra", None), _cell("gpt-6.2-sol", None)),
    _row("cursor", "any", _cell("claude-opus-4-6", None), _cell("gpt-5.4", None)),
    _row("gemini", "hard", _cell("gemini-4-neon", 25), _cell("gemini-4-neon", 25)),
]


def test_defaults_list_every_editable_harness(tmp_path):
    db, log = seeded(tmp_path)
    assert _editor(db, log) == {
        "state": "ok",
        "version": None,
        "saved_by": None,
        "saved_at": None,
        "rows": SHIPPED_DEFAULT_ROWS,
        "audit": [],
    }


def test_a_saved_override_reads_back_with_version_saver_and_shares(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    outcome = _save(db, yml, "req-1", OVERRIDE, expect=None, actor="max")
    assert outcome.result == "applied"
    editor = _editor(db, log, yml)
    assert (editor["state"], editor["version"], editor["saved_by"], editor["saved_at"]) == (
        "ok", outcome.row, "max", NOW - 300,
    )
    assert editor["rows"] == [
        _row("claude", "hard", _cell("claude-opus-5-5", 50), _cell("claude-opus-5-5", 50)),
        _row("codex", "any", _cell("gpt-6.2-astra", 25), _cell("gpt-6.2-sol", 50)),
        _row(
            "cursor", "any",
            _cell("claude-opus-4-6", None, on=False, flag="unmentioned"),
            _cell("gpt-5.4", None, on=False, flag="unmentioned"),
        ),
        _row("gemini", "easy", _cell("gemini-4-neon", 25), _cell("gemini-4-neon", 0)),
    ]


def test_a_harness_named_without_a_role_is_off_with_no_flag(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    value = {**OVERRIDE, "cursor": {"difficulty": "any"}}
    assert _save(db, yml, "req-1", value, expect=None).result == "applied"
    cursor = _editor(db, log, yml)["rows"][2]
    assert cursor == _row(
        "cursor", "any", _cell("claude-opus-4-6", None, on=False), _cell("gpt-5.4", None, on=False)
    )


def test_a_reset_reads_as_the_defaults_again(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    saved = _save(db, yml, "req-1", OVERRIDE, expect=None)
    assert _reset(db, yml, "req-2", expect=saved.row).result == "applied"
    editor = _editor(db, log, yml)
    assert (editor["version"], editor["saved_by"], editor["saved_at"]) == (None, None, None)
    assert editor["rows"] == SHIPPED_DEFAULT_ROWS
    assert [row["action"] for row in editor["audit"]] == ["reset", "save"]


def test_missing_or_invalid_routing_yml_keeps_the_version_and_drops_the_rows(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    saved = _save(db, yml, "req-1", OVERRIDE, expect=None)
    broken = tmp_path / "broken.yml"
    broken.write_text("budget: [not, a, budget]\n", encoding="utf-8")
    for path, state in ((tmp_path / "absent.yml", "missing"), (broken, "invalid")):
        editor = _editor(db, log, path)
        assert (editor["state"], editor["version"], editor["saved_by"], editor["rows"]) == (
            state, saved.row, "max", [],
        )
        assert [row["id"] for row in editor["audit"]] == [saved.row]


def test_rows_are_flagged_when_the_table_and_the_override_drift(tmp_path):
    db, log = seeded(tmp_path)
    before = _yml(tmp_path, drop=(("cursor", "build"), ("cursor", "review")), name="before.yml")
    assert _save(db, before, "req-1", OVERRIDE, expect=None).result == "applied"
    after = _yml(tmp_path, drop=(("gemini", "build"),), name="after.yml")
    assert _editor(db, log, after)["rows"] == [
        _row("claude", "hard", _cell("claude-opus-5-5", 50), _cell("claude-opus-5-5", 50)),
        _row("codex", "any", _cell("gpt-6.2-astra", 25), _cell("gpt-6.2-sol", 50)),
        _row(
            "cursor", "any",
            _cell("claude-opus-4-6", None, on=False, flag="unmentioned"),
            _cell("gpt-5.4", None, on=False, flag="unmentioned"),
        ),
        _row(
            "gemini", "easy",
            _cell(None, 25, listed=False, on=False, flag="unlisted"),
            _cell("gemini-4-neon", 0),
        ),
    ]


def test_a_harness_the_table_dropped_from_both_roles_keeps_its_row(tmp_path):
    db, log = seeded(tmp_path)
    assert _save(db, _yml(tmp_path), "req-1", OVERRIDE, expect=None).result == "applied"
    after = _yml(tmp_path, drop=(("gemini", "build"), ("gemini", "review")), name="after.yml")
    gemini = _editor(db, log, after)["rows"][-1]
    assert gemini == _row(
        "gemini", "easy",
        _cell(None, 25, listed=False, on=False, flag="unlisted"),
        _cell(None, 0, listed=False, on=False, flag="unlisted"),
    )


def test_audit_lists_two_saves_a_refusal_and_a_reset_newest_first(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    flat = {
        "claude": {"difficulty": "any", "build": 50, "review": 25},
        "codex": {"difficulty": "any", "build": 25, "review": 50},
        "gemini": {"difficulty": "any", "build": 25, "review": 25},
    }
    first = _save(db, yml, "req-1", flat, expect=None, actor="max", now=NOW - 400)
    second = _save(db, yml, "req-2", OVERRIDE, expect=first.row, actor="max", now=NOW - 300)
    bad = {**OVERRIDE, "claude": {"difficulty": "hard", "build": 60, "review": 50}}
    refused = _save(db, yml, "req-3", bad, expect=second.row, actor="sam", now=NOW - 200)
    reset = _reset(db, yml, "req-4", expect=second.row, actor="max", now=NOW - 100)
    assert refused.result == "refused" and reset.result == "applied"
    flat_line = "build: claude 50, codex 25, gemini 25; review: claude 25, codex 50, gemini 25"
    assert _editor(db, log, yml)["audit"] == [
        {"id": reset.row, "at": NOW - 100, "actor": "max", "action": "reset", "result": "applied",
         "error": None, "previous": OVERRIDE_LINE, "new": "defaults"},
        {"id": refused.row, "at": NOW - 200, "actor": "sam", "action": "save", "result": "refused",
         "error": "build-total", "previous": OVERRIDE_LINE, "new": "refused"},
        {"id": second.row, "at": NOW - 300, "actor": "max", "action": "save", "result": "applied",
         "error": None, "previous": flat_line, "new": OVERRIDE_LINE},
        {"id": first.row, "at": NOW - 400, "actor": "max", "action": "save", "result": "applied",
         "error": None, "previous": "defaults", "new": flat_line},
    ]


def test_audit_keeps_the_newest_ten(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    expect = None
    rows = []
    for n in range(12):
        outcome = _save(db, yml, f"req-{n}", OVERRIDE, expect=expect, now=NOW - 1000 + n)
        expect = outcome.row
        rows.append(outcome.row)
    assert [row["id"] for row in _editor(db, log, yml)["audit"]] == rows[::-1][:10]


def test_a_database_without_the_table_reads_as_defaults(tmp_path):
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'routing_audit'"
        ).fetchone() is None
    editor = _editor(db, log, _yml(tmp_path))
    assert (editor["version"], editor["audit"], editor["rows"]) == (None, [], SHIPPED_DEFAULT_ROWS)


def test_routing_audit_is_read_on_the_snapshot_connection_inside_its_transaction(tmp_path, monkeypatch):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    traces: list[tuple[str, list[str]]] = []
    connect = sqlite3.connect

    def spy(target, *args, **kwargs):
        connection = connect(target, *args, **kwargs)
        statements: list[str] = []
        traces.append((str(target), statements))
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", spy)
    collect_snapshot(db, log, now=NOW, routing_path=yml)
    touching = [(target, s) for target, s in traces if any("routing_audit" in line for line in s)]
    assert len(touching) == 1
    target, statements = touching[0]
    assert "mode=ro" in target
    begin = statements.index("BEGIN")
    commit = statements.index("COMMIT")
    reads = [i for i, line in enumerate(statements) if "routing_audit" in line]
    assert len(reads) >= 2
    assert all(begin < i < commit for i in reads)


def test_a_planted_token_never_reaches_status_json(tmp_path):
    db, log = seeded(tmp_path)
    good = json.dumps({"claude": {"difficulty": "any", "build": 100, "review": 100}})
    planted = json.dumps({TOKEN: {"difficulty": "any", "build": 100}, "claude": {"difficulty": "any", "build": 100}})
    rows = [
        ("2027-01-15T07:50:00+00:00", f"max {TOKEN}", "save", "applied", None, "defaults", good),
        (NOW - 500, "max", "save", "refused", f"bad {TOKEN}", good, "refused"),
        (NOW - 400, "x" * 200, "save", "applied", None, good, TOKEN),
        (NOW - 300, "max", "save", "applied", None, TOKEN, planted),
    ]
    with sqlite3.connect(db) as connection:
        ensure_table(connection)
        for n, (at, actor, action, result, error, previous, new) in enumerate(rows):
            connection.execute(
                "INSERT INTO routing_audit (at, actor, action, request_id, result, error, previous, new)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (at, actor, action, f"req-{n}", result, error, previous, new),
            )
    snapshot = collect_snapshot(db, log, now=NOW, routing_path=_yml(tmp_path))
    dumped = json.dumps(snapshot)
    assert TOKEN not in dumped and TOKEN[4:] not in dumped
    editor = snapshot["routing_editor"]
    newest, long_actor, refusal, oldest = editor["audit"]
    assert newest["previous"] == "unreadable"
    assert newest["new"] == "build: claude 100"
    assert long_actor["new"] == "unreadable"
    assert "x" * 81 not in long_actor["actor"]
    assert refusal["error"] != f"bad {TOKEN}"
    assert oldest["at"] == NOW - 600
    assert [row["harness"] for row in editor["rows"]] == ["claude", "codex", "cursor", "gemini"]


@pytest.mark.parametrize("planted", [TOKEN, f"{{\"{TOKEN}\": 1}}"])
def test_an_unreadable_live_value_reads_as_the_defaults(tmp_path, planted):
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        ensure_table(connection)
        connection.execute(
            "INSERT INTO routing_audit (at, actor, action, request_id, result, error, previous, new)"
            " VALUES (?, 'max', 'save', 'req-0', 'applied', NULL, 'defaults', ?)",
            (NOW - 10, planted),
        )
    editor = _editor(db, log, _yml(tmp_path))
    assert (editor["version"], editor["rows"]) == (None, SHIPPED_DEFAULT_ROWS)
    assert editor["audit"][0]["new"] == "unreadable"
