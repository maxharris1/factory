from __future__ import annotations

import json
import re
import sqlite3

import pytest
import yaml

from lib import harness_report
from lib.dashboard import collect_snapshot, render_page, write_snapshot
from lib.dashboard_pages import accounts
from lib.dashboard_pages.mc_shell import MC_PAGES
from lib.role_router import role_matrix
from lib.routing_settings import REASONS as CODES
from lib.routing_settings import (
    _observed_roles, add_model, catalog, ensure_table, live_override, observed, refresh_observed,
)
from lib.schema import EFFORTS
from tests.test_dashboard import NOW, seeded
from tests.dashboard_test_support import (
    OVERRIDE, ROUTING_EDITOR, _config, _defaults, _posts, _reset, _save, _yml, needs_node,
)
from tests.test_dashboard import snapshot_for
from tests.test_dashboard_mc_accounts import SAVE_MIX, SETTLE, _drive_mix, _routing_rows
from tests.test_dashboard_routing_panel import BETA_ORDER, OUT_OF_100, qa_mix_snapshot, qa_policy

TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
OVERRIDE_LINE = "build: claude 50 hard, codex 25, gemini 25 easy; review: claude 50, codex 50, gemini 0"


def _cell(model, share, *, listed=True, on=True, flag=None):
    return {"model": model, "listed": listed, "on": on, "share": share, "flag": flag}


def _row(harness, difficulty, build, review, plan=None, orchestrate=None, qa=None):
    defaults = {
        "claude": (
            _cell("claude-opus-5-6", 100),
            _cell("claude-opus-5-6", 100),
            _cell("claude-opus-5-6", 100),
        ),
        "codex": (
            _cell("gpt-6.2-astra", 0),
            _cell("gpt-6.2-astra", 0),
            _cell("gpt-6.2-astra", 0),
        ),
        "cursor": (
            _cell(None, None, listed=False, on=False),
            _cell(None, None, listed=False, on=False),
            _cell(None, None, listed=False, on=False),
        ),
        "gemini": (
            _cell("gemini-4-neon", 0),
            _cell("gemini-4-neon", 0),
            _cell("gemini-4-neon", 0),
        ),
    }
    d_plan, d_orch, d_qa = defaults[harness]
    return {
        "harness": harness,
        "difficulty": difficulty,
        "build": build,
        "review": review,
        "plan": d_plan if plan is None else plan,
        "orchestrate": d_orch if orchestrate is None else orchestrate,
        "qa": d_qa if qa is None else qa,
    }


def _editor(db, log, yml=None) -> dict:
    kwargs = {} if yml is None else {"routing_path": yml}
    return collect_snapshot(db, log, now=NOW, **kwargs)["routing_editor"]


SHIPPED_DEFAULT_ROWS = [
    _row("claude", "any", _cell("claude-opus-5-6", None), _cell("claude-opus-5-6", None)),
    _row("codex", "any", _cell("gpt-6.2-astra", None), _cell("gpt-6.2-sol", None)),
    _row("cursor", "any", _cell("grok-4.7-xhigh", None), _cell("grok-4.7-xhigh", None)),
    _row("gemini", "hard", _cell("gemini-4-neon", 25), _cell("gemini-4-neon", None)),
]


SHIPPED_MODELS = {
    "claude": ["claude-haiku-5-5", "claude-opus-5-6", "claude-sonnet-5-5"],
    "codex": ["gpt-6-luna", "gpt-6.2-astra", "gpt-6.2-sol"],
    "cursor": ["grok-4.7-xhigh"],
    "gemini": ["gemini-4-hydrogen", "gemini-4-neon"],
}


def _model_records(models):
    return [{"model": model, "efforts": list(EFFORTS)} for model in models]


WEEK = 7 * 86400
MISSING_LIVE = {"state": "missing", "since": None, "computed_at": None, "roles": None}
IDLE = {"tickets": 0, "risk_high": 0, "plan_first": 0, "overlap": 0, "rows": []}
BUILD_ONLY = {
    "build": {"tickets": 2, "risk_high": 1, "plan_first": 0, "overlap": 0, "rows": [
        {"harness": "codex", "model": "gpt-5", "tickets": 2, "risk_high": 1, "plan_first": 0}]},
    "review": IDLE,
}


def test_defaults_list_every_editable_harness(tmp_path):
    db, log = seeded(tmp_path)
    assert _editor(db, log) == {
        "state": "ok",
        "version": None,
        "name": None,
        "pools": {},
        "catalog": {harness: _model_records(models) for harness, models in SHIPPED_MODELS.items()},
        "saved_by": None,
        "saved_at": None,
        "rows": SHIPPED_DEFAULT_ROWS,
        "audit": [],
        "live": MISSING_LIVE,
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
    assert (editor["name"], editor["pools"]) == (None, {})
    assert editor["rows"] == [
        _row("claude", "hard", _cell("claude-opus-5-6", 50), _cell("claude-opus-5-6", 50)),
        _row("codex", "any", _cell("gpt-6.2-astra", 25), _cell("gpt-6.2-sol", 50)),
        _row(
            "cursor", "any",
            _cell("grok-4.7-xhigh", None, on=False, flag="unmentioned"),
            _cell("grok-4.7-xhigh", None, on=False, flag="unmentioned"),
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
        "cursor", "any", _cell("grok-4.7-xhigh", None, on=False), _cell("grok-4.7-xhigh", None, on=False)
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
    pools = {"plan": [{"harness": "claude", "model": "claude-test-plan", "effort": "high"}]}
    name = "Named plan"
    add_model(db, "claude", "claude-test-plan")
    saved = _save(db, yml, "req-1", {"shares": OVERRIDE, "name": name, "pools": pools}, expect=None)
    assert saved.result == "applied"
    broken = tmp_path / "broken.yml"
    broken.write_text("budget: [not, a, budget]\n", encoding="utf-8")
    for path, state in ((tmp_path / "absent.yml", "missing"), (broken, "invalid")):
        editor = _editor(db, log, path)
        assert (editor["state"], editor["version"], editor["saved_by"], editor["rows"]) == (
            state, saved.row, "max", [],
        )
        assert (editor["name"], editor["pools"], editor["saved_at"], editor["catalog"]) == (
            name, pools, NOW - 300, {},
        )
        assert [row["id"] for row in editor["audit"]] == [saved.row]


def _publish(tmp_path, db, log, yml):
    status, _ = write_snapshot(tmp_path / "out", collect_snapshot(db, log, now=NOW, routing_path=yml))
    return status.read_text(encoding="utf-8")


def test_published_named_mix_and_editor_reset(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    name = "Alternate mix"
    custom = "gpt-custom-build"
    pools = {
        "build": [
            {"harness": "codex", "model": custom, "effort": "xhigh"},
            {"harness": "gemini", "model": "gemini-4-neon", "effort": "low"},
            {"harness": "claude", "model": "claude-opus-5-5", "effort": "max"},
        ],
        "qa": [{"harness": "codex", "model": "gpt-6.2-sol", "effort": "high"}],
    }
    add_model(db, "codex", custom)
    saved = _save(db, yml, "req-1", {"shares": OVERRIDE, "name": name, "pools": pools}, expect=None)
    assert saved.result == "applied"
    with sqlite3.connect(db) as connection:
        active = live_override(connection)
    assert active is not None
    published = json.loads(_publish(tmp_path, db, log, yml))
    editor = published["routing_editor"]
    assert published["mix"] == {"version": saved.row, "name": name, "saved_at": NOW - 300}
    assert (editor["version"], editor["name"], editor["saved_at"], editor["saved_by"]) == (
        saved.row, name, NOW - 300, "max",
    )
    assert editor["pools"] == pools
    assert published["routing"] == role_matrix(yml, apply_pools=active.apply_pools)
    assert published["routing"] != role_matrix(yml)
    build = next(row for row in published["routing"]["roles"] if row["role"] == "build")
    assert [candidate["model"] for candidate in build["candidates"]] == [
        candidate["model"] for candidate in pools["build"]
    ]
    assert {"model": custom, "efforts": list(EFFORTS)} in editor["catalog"]["codex"]

    reset = _reset(db, yml, "req-2", expect=saved.row)
    assert reset.result == "applied"
    reset_published = json.loads(_publish(tmp_path, db, log, yml))
    reset_editor = reset_published["routing_editor"]
    assert reset_published["mix"] == {"version": None, "name": None, "saved_at": NOW - 100}
    assert (reset_editor["version"], reset_editor["name"], reset_editor["saved_at"], reset_editor["saved_by"]) == (
        None, None, None, None,
    )
    assert reset_editor["pools"] == {}
    assert reset_editor["catalog"] == editor["catalog"]
    assert reset_editor["rows"] == SHIPPED_DEFAULT_ROWS
    assert reset_published["routing"] == role_matrix(yml)


def test_published_editor_catalog_has_ordered_model_records(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    table = yaml.safe_load(yml.read_text(encoding="utf-8"))
    table["budget_overrides"]["unlimited"]["review"][0]["model"] = "gpt-budget-only"
    yml.write_text(yaml.safe_dump(table), encoding="utf-8")
    add_model(db, "codex", "gpt-custom")
    add_model(db, "codex", "gpt-6.2-sol")
    published = json.loads(_publish(tmp_path, db, log, yml))
    assert published["routing_editor"]["catalog"] == {
        **{harness: _model_records(models) for harness, models in SHIPPED_MODELS.items()},
        "codex": _model_records(["gpt-6-luna", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-budget-only", "gpt-custom"]),
    }


def test_published_routing_name_and_catalog_redact_planted_secrets(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    name = f"Test {TOKEN}"
    opaque = "S9y8N7t6" * 5
    add_model(db, "codex", opaque)
    saved = _save(db, yml, "req-1", {"shares": OVERRIDE, "name": name}, expect=None)
    assert saved.result == "applied"
    with sqlite3.connect(db) as connection:
        active = live_override(connection)
        assert active is not None and active.name == name
        assert catalog(connection, _config(yml))["codex"][opaque] == EFFORTS
    raw = _publish(tmp_path, db, log, yml)
    published = json.loads(raw)
    assert published["mix"]["name"] == "Test [redacted-token]"
    assert published["routing_editor"]["name"] == "Test [redacted-token]"
    assert {"model": "[redacted]", "efforts": list(EFFORTS)} in published["routing_editor"]["catalog"]["codex"]
    assert TOKEN not in raw and opaque not in raw


def test_rows_are_flagged_when_the_table_and_the_override_drift(tmp_path):
    db, log = seeded(tmp_path)
    before = _yml(tmp_path, drop=(("cursor", "build"), ("cursor", "review")), name="before.yml")
    assert _save(db, before, "req-1", OVERRIDE, expect=None).result == "applied"
    after = _yml(tmp_path, drop=(("gemini", "build"),), name="after.yml")
    assert _editor(db, log, after)["rows"] == [
        _row("claude", "hard", _cell("claude-opus-5-6", 50), _cell("claude-opus-5-6", 50)),
        _row("codex", "any", _cell("gpt-6.2-astra", 25), _cell("gpt-6.2-sol", 50)),
        _row(
            "cursor", "any",
            _cell("grok-4.7-xhigh", None, on=False, flag="unmentioned"),
            _cell("grok-4.7-xhigh", None, on=False, flag="unmentioned"),
        ),
        _row(
            "gemini", "easy",
            _cell(None, 25, listed=False, on=False, flag="unlisted"),
            _cell("gemini-4-neon", 0),
        ),
    ]


def test_a_role_newly_listed_for_a_harness_the_override_names_is_off_with_no_flag(tmp_path):
    db, log = seeded(tmp_path)
    before = _yml(tmp_path, drop=(("gemini", "review"),), name="before.yml")
    value = {**OVERRIDE, "gemini": {"difficulty": "easy", "build": 25}}
    assert _save(db, before, "req-1", value, expect=None).result == "applied"
    after = _yml(tmp_path, name="after.yml")
    gemini = _editor(db, log, after)["rows"][-1]
    assert gemini == _row("gemini", "easy", _cell("gemini-4-neon", 25), _cell("gemini-4-neon", None, on=False))


def test_a_reset_under_drift_turns_every_listed_harness_on_and_clears_the_flags(tmp_path):
    db, log = seeded(tmp_path)
    before = _yml(tmp_path, drop=(("cursor", "build"), ("cursor", "review")), name="before.yml")
    saved = _save(db, before, "req-1", OVERRIDE, expect=None)
    after = _yml(tmp_path, drop=(("gemini", "build"),), name="after.yml")
    assert _reset(db, after, "req-2", expect=saved.row).result == "applied"
    rows = _editor(db, log, after)["rows"]
    cells = [row[role] for row in rows for role in ("build", "review")]
    assert [row["harness"] for row in rows] == ["claude", "codex", "cursor", "gemini"]
    assert all(cell["flag"] is None for cell in cells)
    assert all(cell["on"] for cell in cells if cell["listed"])
    assert rows[-1]["build"] == _cell(None, 25, listed=False, on=False)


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


FLAT = {
    "claude": {"difficulty": "any", "build": 50, "review": 25},
    "codex": {"difficulty": "any", "build": 25, "review": 50},
    "gemini": {"difficulty": "any", "build": 25, "review": 25},
}
FLAT_LINE = "build: claude 50, codex 25, gemini 25; review: claude 25, codex 50, gemini 25"


def _four_changes(db, yml):
    first = _save(db, yml, "req-1", FLAT, expect=None, actor="max", now=NOW - 400)
    second = _save(db, yml, "req-2", OVERRIDE, expect=first.row, actor="max", now=NOW - 300)
    bad = {**OVERRIDE, "claude": {"difficulty": "hard", "build": 60, "review": 50}}
    refused = _save(db, yml, "req-3", bad, expect=second.row, actor="sam", now=NOW - 200)
    reset = _reset(db, yml, "req-4", expect=second.row, actor="max", now=NOW - 100)
    assert refused.result == "refused" and reset.result == "applied"
    return first, second, refused, reset


def test_audit_lists_two_saves_a_refusal_and_a_reset_newest_first(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    first, second, refused, reset = _four_changes(db, yml)
    assert _editor(db, log, yml)["audit"] == [
        {"id": reset.row, "at": NOW - 100, "actor": "max", "action": "reset", "result": "applied",
         "error": None, "previous": OVERRIDE_LINE, "new": "defaults"},
        {"id": refused.row, "at": NOW - 200, "actor": "sam", "action": "save", "result": "refused",
         "error": "build-total", "previous": OVERRIDE_LINE, "new": "refused"},
        {"id": second.row, "at": NOW - 300, "actor": "max", "action": "save", "result": "applied",
         "error": None, "previous": FLAT_LINE, "new": OVERRIDE_LINE},
        {"id": first.row, "at": NOW - 400, "actor": "max", "action": "save", "result": "applied",
         "error": None, "previous": "defaults", "new": FLAT_LINE},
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


def test_the_golden_fixture_has_the_keys_of_a_real_value(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    real = _editor(db, log, yml)
    fixture = ROUTING_EDITOR["routing_editor"]
    assert fixture.keys() == real.keys()
    for row in fixture["rows"]:
        assert row.keys() == real["rows"][0].keys()
        for role in ("build", "review", "plan", "orchestrate", "qa"):
            assert row[role].keys() == real["rows"][0][role].keys()
    assert len(fixture["audit"]) == 4
    for change_row in fixture["audit"]:
        assert change_row.keys() == real["audit"][0].keys()
    live = fixture["live"]
    assert live["state"] == "ok"
    assert live.keys() == real["live"].keys()
    assert _observed_roles(json.dumps(live["roles"])) == live["roles"]


def test_the_reason_words_cover_the_collector_codes():
    assert set(accounts.ROUTING_REASONS) == {*CODES, "changed"}
    assert all(isinstance(words, str) and words for words in accounts.ROUTING_REASONS.values())


def _store_live(db, *, shares=BUILD_ONLY, since=NOW - WEEK, computed_at=NOW - 60):
    assert refresh_observed(db, now=NOW - 60)
    text = shares if isinstance(shares, str) else json.dumps(shares)
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE routing_live SET since = ?, computed_at = ?, shares = ?", (since, computed_at, text))
    connection.close()


def test_live_is_missing_without_a_table_or_a_row(tmp_path):
    db, log = seeded(tmp_path)
    assert _editor(db, log)["live"] == MISSING_LIVE

    assert refresh_observed(db, now=NOW)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM routing_live")
    connection.close()
    assert _editor(db, log)["live"] == MISSING_LIVE


def _with(role, **changes):
    return {**BUILD_ONLY, role: {**BUILD_ONLY[role], **changes}}


def _split(key, total, overlap, rows):
    build = {"tickets": 2 - overlap, "risk_high": 0, "plan_first": 0, key: total, "overlap": overlap, "rows": [
        {"harness": "claude", "model": "claude-opus", "tickets": 1, "risk_high": 0, "plan_first": 0, key: rows[0]},
        {"harness": "codex", "model": "gpt-5", "tickets": 1, "risk_high": 0, "plan_first": 0, key: rows[1]},
    ]}
    return {**BUILD_ONLY, "build": build}


@pytest.mark.parametrize(
    "stored",
    [
        {"shares": "not json"},
        {"shares": {"build": BUILD_ONLY["build"]}},
        {"shares": _with("review", extra=0)},
        {"shares": _with("build", tickets=2.0)},
        {"shares": _with("build", tickets="2")},
        {"shares": _with("build", risk_high=3)},
        {"computed_at": "not a stamp"},
        {"shares": _with("build", overlap=True)},
        {"shares": _with("build", rows=BUILD_ONLY["build"]["rows"] * 2)},
        {"shares": _with("build", rows=[])},
        {"shares": _with("build", rows=[{**BUILD_ONLY["build"]["rows"][0], "harness": 7}])},
        {"shares": _with("build", rows=[{**BUILD_ONLY["build"]["rows"][0], "model": ["gpt-5"]}])},
        {"since": NOW},
        {"shares": _with("build", tickets=12, risk_high=10)},
        {"shares": _with("build", tickets=1, overlap=1)},
        {"shares": _with("build", risk_high=2)},
        {"shares": _with("build", risk_high=0)},
        {"shares": _with("build", plan_first=1)},
        {"shares": _with("build", overlap=1)},
        {"shares": _split("risk_high", 1, 0, (1, 1))},
        {"shares": _split("plan_first", 1, 0, (1, 1))},
    ],
    ids=["not-json", "missing-role", "extra-key", "float-count", "string-count", "risk-above-tickets", "unreadable-stamp",
         "bool-count", "duplicate-row", "no-rows-for-tickets", "number-harness", "list-model",
         "since-after-computed", "totals-above-rows", "row-above-tickets", "risk-above-rows", "row-above-risk",
         "plan-above-rows", "overlap-off-rows", "risk-overlap-above-overlap", "plan-overlap-above-overlap"],
)
def test_live_is_invalid_for_a_malformed_row(tmp_path, stored):
    db, log = seeded(tmp_path)
    _store_live(db, **stored)
    assert _editor(db, log)["live"] == {"state": "invalid", "since": None, "computed_at": None, "roles": None}


@pytest.mark.parametrize("key", ["risk_high", "plan_first"])
@pytest.mark.parametrize(("total", "overlap", "rows"), [(1, 1, (1, 1)), (1, 1, (1, 0)), (2, 0, (1, 1))])
def test_live_is_ok_when_shared_flagged_tickets_fit_the_overlap(tmp_path, key, total, overlap, rows):
    db, log = seeded(tmp_path)
    shares = _split(key, total, overlap, rows)
    _store_live(db, shares=shares)
    assert _editor(db, log)["live"]["roles"] == shares


def test_live_is_ok_for_a_model_name_the_harness_report_accepts(tmp_path):
    db, log = seeded(tmp_path)
    model = "m" * 128
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = 'd-claude-build-1'",
            (json.dumps({"routing": {"builder_model": model}}),),
        )
    connection.close()
    assert refresh_observed(db, now=NOW)

    live = _editor(db, log)["live"]
    assert live["state"] == "ok"
    assert model in {row["model"] for row in live["roles"]["build"]["rows"]}


def test_live_is_stale_after_an_hour(tmp_path):
    db, log = seeded(tmp_path)
    _store_live(db, computed_at=NOW - 3601)
    assert _editor(db, log)["live"] == {
        "state": "stale", "since": NOW - WEEK, "computed_at": NOW - 3601, "roles": None,
    }


def test_live_is_ok_and_the_snapshot_never_calls_the_harness_report(tmp_path, monkeypatch):
    db, log = seeded(tmp_path)
    assert refresh_observed(db, now=NOW - 60)
    roles = observed(db, now=NOW - 60)

    def no_report(*args, **kwargs):
        raise AssertionError("the snapshot must not run the harness report")

    monkeypatch.setattr(harness_report, "rows", no_report)
    assert _editor(db, log, tmp_path / "absent.yml")["live"] == {
        "state": "ok", "since": NOW - 60 - WEEK, "computed_at": NOW - 60, "roles": roles,
    }


def test_an_idle_role_is_ok_with_zero_tickets(tmp_path):
    db, log = seeded(tmp_path)
    _store_live(db, computed_at=NOW + 5)
    live = _editor(db, log)["live"]
    assert (live["state"], live["roles"]) == ("ok", BUILD_ONLY)
    assert live["roles"]["review"] == IDLE


def test_the_accounts_page_mounts_routing_between_accounts_and_the_scorecard(tmp_path):
    snapshot = _defaults(tmp_path)
    html = re.sub(r"<script>.*?</script>", "", render_page(snapshot, "accounts.html"), flags=re.S)
    assert re.findall(r'<section class="panel[^"]*" id="([^"]+)"', html) == [
        "mc-accounts", "routing", "mc-a-scorecard", "rules"]
    pages = [page.name for page in MC_PAGES if 'id="routing"' in render_page(snapshot, page.name)]
    assert pages == ["accounts.html"]


def test_error_words_are_non_empty_plain_strings():
    expected = {
        "not-approver", "no-routing-config", "no-orch-db", "routing-db", "no-session", "csrf", "origin",
        "busy", "not-found", "not-in-snapshot", "spool", "bad-op", "bad-keys", "bad-value", "network",
    }
    assert set(accounts.ROUTING_REASONS) == {*CODES, "changed"}
    assert expected <= set(accounts.ROUTING_ERRORS)
    for code, words in accounts.ROUTING_ERRORS.items():
        assert isinstance(words, str) and words and words != code


def _share_box(harness):
    return {"attr": {"aria-label": f"{harness} qa share percent"}}


@needs_node
def test_a_saved_95_percent_cursor_qa_share_never_promises_cloud_traffic(tmp_path):
    base = snapshot_for(tmp_path / "site")
    before = qa_mix_snapshot(base, tmp_path, cursor_share=0)
    saved = qa_mix_snapshot(base, tmp_path, cursor_share=95)
    saved["routing_editor"]["version"] = saved["mix"]["version"] = 4
    saved["generated_at_epoch"] += 5
    out = _drive_mix(tmp_path / "node", before, [
        ["click", {"attr": {"data-role": "qa"}}],
        ["type", {"pick": _share_box("cursor"), "value": "95"}],
        ["type", {"pick": _share_box("claude"), "value": "5"}],
        ["grab", "routing"], SAVE_MIX, SETTLE, ["poll", saved], ["grab", "routing"],
    ])
    preview, after = [step["grab"] for step in out["steps"] if "grab" in step]
    text = accounts.ROUTING_CONFIG["text"]
    for view in (preview, after):
        assert qa_policy(view) == qa_policy(accounts.routing_panel(accounts.routing_model(before), "qa"))
        assert ("configured", "org/beta", "factory.md qa.runners", BETA_ORDER) in qa_policy(view)
        rows = {row["harness"]: row for row in _routing_rows(view)}
        assert (rows["cursor"]["value"], rows["cursor"]["note"]) == ("95%", text["qaShareNote"])
        for promise in (OUT_OF_100, "of every 100 jobs", text["footApply"]):
            assert promise not in view
        assert text["qaFootApply"] in view
    (post,) = _posts(out)
    assert post["body"] == {"op": "save", "target": "routing", "expect": 3, "value": {
        "claude": {"difficulty": "any", "build": 100, "review": 0, "qa": 5},
        "codex": {"difficulty": "any", "build": 0, "review": 100},
        "cursor": {"difficulty": "any", "qa": 95},
    }}
