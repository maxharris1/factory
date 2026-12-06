from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
import yaml

from lib import harness_report
from lib.dashboard import collect_snapshot, render_pages, write_snapshot
from lib.dashboard_page import app_css, page_script
from lib.dashboard_pages import routing_editor
from lib.dashboard_pages.routing_editor import _routing_editor
from lib.dashboard_static import read_asset
from lib.pstack_pin import ROOT
from lib.role_router import load_routing_yml, role_matrix
from lib.routing_settings import REASONS as CODES
from lib.routing_settings import (
    _observed_roles, add_model, catalog, change, ensure_table, live_override, observed, refresh_observed,
)
from lib.schema import EFFORTS
from tests.test_dashboard import NOW, seeded
from tests.test_dashboard_efficiency import _inner
from tests.test_dashboard_golden import ROUTING_EDITOR
from tests.test_dashboard_layout import _run_page, needs_node, run_harness
from tests.test_dashboard_lanes import browser, needs_chrome  # noqa: F401
from tests.test_dashboard_settings import SIGNED_IN
from tests.test_dashboard_settings_accounts import SCOPED_PICK, SET_ACTION
from tests.test_dashboard_shell import _place_harness
from tests.test_harness_report import Db, _seed_claude_codex_and_gemini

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


def _row(harness, difficulty, build, review, plan=None, orchestrate=None, qa=None):
    defaults = {
        "claude": (
            _cell("claude-opus-5-5", 100),
            _cell("claude-opus-5-5", 100),
            _cell("claude-opus-5-5", 100),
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
    _row("cursor", "any", _cell("grok-4.7-xhigh", None), _cell("grok-4.7-xhigh", None)),
    _row("gemini", "hard", _cell("gemini-4-neon", 25), _cell("gemini-4-neon", None)),
]


SHIPPED_MODELS = {
    "claude": ["claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5"],
    "codex": ["gpt-6-luna", "gpt-6.2-astra", "gpt-6.2-sol"],
    "cursor": ["grok-4.7-xhigh"],
    "gemini": ["gemini-3.8-flash", "gemini-4-hydrogen", "gemini-4-neon"],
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
        _row("claude", "hard", _cell("claude-opus-5-5", 50), _cell("claude-opus-5-5", 50)),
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
        _row("claude", "hard", _cell("claude-opus-5-5", 50), _cell("claude-opus-5-5", 50)),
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


NOTES = (
    "A fix or a re-build follows the build route stored on its ticket, not these shares.",
    "A plan runs on the harness that builds its ticket.",
    "Only a repo whose factory.md has a routing: block uses these shares.",
    "A change applies to the next ticket routed for the first time; a ticket already routed keeps its route.",
    "The guards and the cross-family review rule still apply to whichever harness is drawn.",
)
NOTES_HTML = '<ul class="re-notes">' + "".join(f"<li>{note}</li>" for note in NOTES) + "</ul>"
SUB_HTML = '<h3 class="re-sub">Recent changes</h3>'
LIVE_HEAD = "<thead><tr>" + "".join(
    f"<th>{name}</th>" for name in ("harness", "target", "model", "tickets", "risk-high", "plan-first")
) + "</tr></thead>"
WINDOW_HTML = '<span>window 7d 0h</span><span class="when">computed 1m 00s ago</span>'


def _live_source(tone, window=""):
    return f'<p class="re-source"><span class="chip {tone}">live distribution</span>{window}</p>'


def _no_data(tone, sentence, window=""):
    return f'<div class="re-live">{_live_source(tone, window)}<p class="empty">no data: {sentence}</p></div>'


BOTH_HTML = '<span class="muted">a ticket run by two harnesses or models counts in both lines</span>'
NOT_AVAILABLE = '<span class="muted">not available</span>'
OFF = '<span class="muted">off</span>'
UNKNOWN = '<span class="muted">unknown</span>'


def _of(count, total, share=None):
    return f'<td>{"" if share is None else _share(share)}<span class="re-of">{count} of {total}</span></td>'


def _zeros(tickets, risk_high, plan_first):
    return (_of(0, tickets), _of(0, risk_high), _of(0, plan_first))


def _line(model, cells, harness=None, target=None, span=1):
    model_html = f'<span class="re-model">{model}</span>' if model else '<span class="muted">not recorded</span>'
    head = f'<th scope="row" rowspan="{span}">{harness}</th><td rowspan="{span}">{target}</td>' if harness else ""
    return f'<tr>{head}<td>{model_html}</td>{"".join(cells)}</tr>'


def _live_role(role, counts, *lines):
    cells = (
        '<td colspan="3">no data: no ticket ran in the window</td>' if counts is None
        else "".join(f"<td>{count}</td>" for count in counts)
    )
    head = f'<th scope="rowgroup" colspan="3">{role}</th>'
    return f'<tbody data-role="{role}"><tr class="re-role">{head}{cells}</tr>{"".join(lines)}</tbody>'


def _live_block(build, review):
    return (
        f'<div class="re-live">{_live_source("ok", WINDOW_HTML + BOTH_HTML)}'
        f'<div class="re-live-scroll"><table class="re-live-table">{LIVE_HEAD}{build}{review}</table></div></div>'
    )


MISSING_BLOCK = _no_data("muted", "the live numbers have not been computed yet")
NO_CHANGES_HTML = SUB_HTML + '<p class="empty">No change has been saved or refused yet</p></section>'
SAVED_SOURCE = (
    '<p class="re-source"><span class="chip ok">saved version {version}</span>'
    '<span class="re-by">by max</span><span class="when">5m 00s ago</span></p>'
)


def _drawn(db, log, yml=None) -> str:
    kwargs = {} if yml is None else {"routing_path": yml}
    snapshot = collect_snapshot(db, log, now=NOW, **kwargs)
    return _routing_editor({key: snapshot[key] for key in ("routing_editor", "generated_at_epoch")})


def _share(share):
    return f'<span class="re-share">{share}%</span>'


def _seat(kind, role, model=None, *, chip="", share="", flag=""):
    word, tone = {"on": ("on", "ok"), "off": ("off", "muted"), "na": ("not available", "muted")}[kind]
    model_html = "" if model is None else f'<span class="re-model">{model}</span>'
    flag_html = f'<span class="chip warn">{flag}</span>' if flag else ""
    return (
        f'<td class="re-seat {kind}" data-role="{role}">{model_html}'
        f'<span class="chip {tone}">{word}</span>{share}{flag_html}</td>'
    )


def _total(role, share, *, rest=False, warn=False):
    cls = "re-total warn" if warn else "re-total"
    tail = '<span class="muted">rest by list order</span>' if rest else ""
    return f'<td class="{cls}" data-role="{role}">{_share(share)}{tail}</td>'


LIST_ORDER = '<span class="muted">list order</span>'


def test_the_panel_draws_the_tracked_defaults(tmp_path):
    db, log = seeded(tmp_path)
    html = _drawn(db, log)
    assert html.startswith(
        '<section class="panel" id="routing-editor" aria-label="Routing shares"><h2><span>Routing shares</span></h2>'
        '<p class="re-source"><span class="chip muted">tracked defaults</span></p>'
        '<div class="re-scroll"><table class="re-table"><thead><tr><th>harness</th><th>build</th><th>review</th>'
        "<th>difficulty</th></tr></thead><tbody>"
        '<tr data-harness="claude"><th scope="row">claude</th>'
        + _seat("on", "build", "claude-opus-5-5", share=LIST_ORDER)
        + _seat("on", "review", "claude-opus-5-5", share=LIST_ORDER)
        + '<td class="re-diff">any</td></tr>'
    )
    assert html.endswith(
        '<tr data-harness="gemini"><th scope="row">gemini</th>'
        + _seat("on", "build", "gemini-4-neon", share=_share(25))
        + _seat("on", "review", "gemini-4-neon", share=LIST_ORDER)
        + '<td class="re-diff">prefer hard</td></tr></tbody>'
        '<tfoot><tr><th scope="row">total</th>'
        + _total("build", 25, rest=True)
        + _total("review", 0, rest=True)
        + "<td></td></tr></tfoot></table></div>"
        + MISSING_BLOCK
        + NOTES_HTML
        + NO_CHANGES_HTML
    )
    assert [part.split('"')[0] for part in html.split('data-harness="')[1:]] == ["claude", "codex", "cursor", "gemini"]


def test_the_panel_draws_a_saved_override_with_its_version_saver_and_age(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    saved = _save(db, yml, "req-1", OVERRIDE, expect=None)
    html = _drawn(db, log, yml)
    assert SAVED_SOURCE.format(version=saved.row) + '<div class="re-scroll">' in html
    assert (
        '<tr data-harness="claude"><th scope="row">claude</th>'
        + _seat("on", "build", "claude-opus-5-5", share=_share(50))
        + _seat("on", "review", "claude-opus-5-5", share=_share(50))
        + '<td class="re-diff">prefer hard</td></tr>'
    ) in html
    assert (
        _seat("on", "review", "gemini-4-neon", share=_share(0)) + '<td class="re-diff">prefer easy</td></tr>'
    ) in html
    assert _total("build", 100) + _total("review", 100) + "<td></td></tr></tfoot>" in html
    assert "list order" not in html
    assert "warn" not in html.split("<tfoot>")[1]


def test_a_role_the_table_does_not_list_is_not_available(tmp_path):
    db, log = seeded(tmp_path)
    html = _drawn(db, log, _yml(tmp_path, drop=(("cursor", "review"),)))
    assert (
        _seat("on", "build", "grok-4.7-xhigh", share=LIST_ORDER)
        + '<td class="re-seat na" data-role="review"><span class="chip muted">not available</span></td>'
        + '<td class="re-diff">any</td></tr>'
    ) in html


def test_a_listed_seat_with_no_model_reads_as_the_harness_default(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    table = yaml.safe_load(yml.read_text(encoding="utf-8"))
    for pool in table["roles"].values():
        for candidate in pool:
            if candidate["harness"] == "codex":
                candidate.pop("model", None)
    yml.write_text(yaml.safe_dump(table), encoding="utf-8")
    html = _drawn(db, log, yml)
    assert (
        '<tr data-harness="codex"><th scope="row">codex</th>'
        + _seat("on", "build", "harness default", share=LIST_ORDER)
        + _seat("on", "review", "harness default", share=LIST_ORDER)
        + '<td class="re-diff">any</td></tr>'
    ) in html


def test_the_panel_holds_no_control(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    defaults = _drawn(db, log, yml)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    (tmp_path / "four").mkdir()
    four_db, four_log = seeded(tmp_path / "four")
    _four_changes(four_db, yml)
    renders = (defaults, _drawn(db, log, yml), _drawn(db, log, tmp_path / "absent.yml"), _drawn(four_db, four_log, yml))
    for html in renders:
        for tag in ("<form", "<button", "<input", "<select", "<textarea"):
            assert tag not in html


def test_a_saver_with_markup_is_drawn_as_text(tmp_path):
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        ensure_table(connection)
        connection.execute(
            "INSERT INTO routing_audit (at, actor, action, request_id, result, error, previous, new)"
            " VALUES (?, '<b>max</b>', 'save', 'req-0', 'applied', NULL, 'defaults', ?)",
            (NOW - 300, json.dumps(OVERRIDE)),
        )
    html = _drawn(db, log, _yml(tmp_path))
    assert '<span class="re-by">by &lt;b&gt;max&lt;/b&gt;</span>' in html
    assert "<b>&lt;b&gt;max&lt;/b&gt;</b>" in html
    assert html.count("<b>") == 1


@pytest.mark.parametrize("note", NOTES)
def test_the_panel_states_each_fixed_note(tmp_path, note):
    db, log = seeded(tmp_path)
    for html in (_drawn(db, log), _drawn(db, log, tmp_path / "absent.yml")):
        assert html.count(f"<li>{note}</li>") == 1
        assert html.count("<li>") == 5


def test_a_flagged_seat_shows_its_flag(tmp_path):
    db, log = seeded(tmp_path)
    before = _yml(tmp_path, drop=(("cursor", "build"), ("cursor", "review")), name="before.yml")
    assert _save(db, before, "req-1", OVERRIDE, expect=None).result == "applied"
    html = _drawn(db, log, _yml(tmp_path, drop=(("gemini", "build"),), name="after.yml"))
    assert _seat("off", "build", "grok-4.7-xhigh", flag="not in the saved override") in html
    assert (
        '<tr data-harness="gemini"><th scope="row">gemini</th>'
        + _seat("na", "build", share=_share(25), flag="no longer in routing.yml")
    ) in html
    assert _total("build", 75, warn=True) + _total("review", 100) + "<td></td></tr></tfoot>" in html


@pytest.mark.parametrize(
    ("content", "sentence"),
    [
        (None, "config/routing.yml not found"),
        ("budget: [not, a, budget]\n", "config/routing.yml is invalid; Role routing lists the errors"),
    ],
)
def test_a_missing_or_invalid_routing_yml_shows_that_state(tmp_path, content, sentence):
    db, log = seeded(tmp_path)
    saved = _save(db, _yml(tmp_path), "req-1", OVERRIDE, expect=None)
    path = tmp_path / "state.yml"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    html = _drawn(db, log, path)
    assert (
        SAVED_SOURCE.format(version=saved.row) + f'<p class="empty">{sentence}</p>' + MISSING_BLOCK + NOTES_HTML
        + SUB_HTML + '<ul class="feed">'
        + _change_html(saved.row, "max", "save", "applied", f"defaults → {OVERRIDE_LINE}", "5m 00s ago")
        + "</ul></section>"
    ) in html
    assert "<table" not in html and "re-scroll" not in html


def test_the_table_sits_alone_in_its_scroll_box(tmp_path):
    db, log = seeded(tmp_path)
    html = _drawn(db, log)
    assert html.count('<div class="re-scroll">') == 1
    inside, after = html.split('<div class="re-scroll">')[1].split("</div>", 1)
    assert inside.startswith('<table class="re-table">') and inside.endswith("</table>")
    assert inside.count("<table") == 1
    assert after.startswith(MISSING_BLOCK + '<ul class="re-notes">')


def _rules(css):
    return [tuple(line[:-1].split("{", 1)) for line in css.splitlines()]


def test_the_css_names_only_existing_colour_tokens():
    defined = set(re.findall(r"(--[\w-]+):", read_asset("css/common_base.css")))
    used = set(re.findall(r"var\((--[\w-]+)\)", routing_editor.CSS))
    assert used and used <= defined
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", routing_editor.CSS)
    assert all(line.startswith(("#routing-editor", ".re-")) for line in routing_editor.CSS.splitlines())


def test_only_the_table_has_a_minimum_width_and_its_box_scrolls():
    rules = dict(_rules(routing_editor.CSS))
    assert rules[".re-scroll"] == "overflow-x:auto"
    assert [selector for selector, body in _rules(routing_editor.CSS) if "min-width" in body] == [".re-table"]
    assert "overflow-wrap:anywhere" in rules[".re-source"]
    assert rules["#routing-editor .feed li"] == "overflow-wrap:anywhere"


@needs_chrome
def test_a_375px_page_does_not_scroll_sideways(tmp_path, browser):
    db, log = seeded(tmp_path)
    saver = "x" * 80
    reason = "y" * 80
    _insert(db, NOW - 300, saver, "applied", None, new=json.dumps(OVERRIDE))
    _insert(db, NOW - 200, "sam", "refused", reason, new="refused")
    html = _drawn(db, log, _yml(tmp_path))
    assert f'<span class="re-by">by {saver}</span>' in html
    assert f"<b>{saver}</b>" in html
    assert f'<span class="what">{reason}</span>' in html
    browser.open(
        f'<!doctype html><style>{app_css()}{routing_editor.CSS}</style>'
        f'<a id="link" class="link live"></a><main>{html}</main>',
        375,
    )
    assert browser.eval("document.documentElement.scrollWidth") == 375
    box = browser.eval("(function (b) { return [b.scrollWidth, b.clientWidth]; })(document.querySelector('.re-scroll'))")
    assert box[0] > box[1]
    edges = browser.eval(
        "(function (panel) { return [panel.getBoundingClientRect().right].concat("
        "Array.from(panel.querySelectorAll('.feed li > *'), function (e) { return e.getBoundingClientRect().right; }));"
        " })(document.getElementById('routing-editor'))"
    )
    assert len(edges) == 13
    assert all(right <= edges[0] for right in edges[1:])


@needs_chrome
def test_a_375px_page_with_live_lines_does_not_scroll_sideways(tmp_path, browser):
    db, log = seeded(tmp_path)
    model = "m" * 128
    _store_live(db, shares=_build(_ran("codex", model, 2, 1), _ran("zeta", None, 1), risk_high=1), **ONE_MINUTE)
    html = _drawn(db, log)
    assert f'<span class="re-model">{model}</span>' in html
    browser.open(
        f'<!doctype html><style>{app_css()}{routing_editor.CSS}</style>'
        f'<a id="link" class="link live"></a><main>{html}</main>',
        375,
    )
    assert browser.eval("document.documentElement.scrollWidth") == 375
    box = browser.eval(
        "(function (b) { return [b.scrollWidth, b.clientWidth]; })(document.querySelector('.re-live-scroll'))"
    )
    assert box[0] > box[1]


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


def _insert(db, at, actor, result, error, *, new="defaults"):
    with sqlite3.connect(db) as connection:
        ensure_table(connection)
        count = connection.execute("SELECT COUNT(*) FROM routing_audit").fetchone()[0]
        connection.execute(
            "INSERT INTO routing_audit (at, actor, action, request_id, result, error, previous, new)"
            " VALUES (?, ?, 'save', ?, ?, ?, 'defaults', ?)",
            (at, actor, f"req-{count}", result, error, new),
        )


def _change_html(row_id, actor, action, result, what, when):
    tone = {"applied": "ok", "refused": "bad"}[result]
    return (
        f'<li><span class="re-id">#{row_id}</span><b>{actor}</b><span>{action}</span>'
        f'<span class="chip {tone}">{result}</span><span class="what">{what}</span>'
        f'<span class="when">{when}</span></li>'
    )


def test_the_panel_lists_four_changes_newest_first(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    first, second, refused, reset = _four_changes(db, yml)
    html = _drawn(db, log, yml)
    assert html[html.index('<h3 class="re-sub">'):] == (
        '<h3 class="re-sub">Recent changes</h3><ul class="feed">'
        + _change_html(reset.row, "max", "reset", "applied", f"{OVERRIDE_LINE} → defaults", "1m 40s ago")
        + _change_html(refused.row, "sam", "save", "refused", "the build shares do not total 100", "3m 20s ago")
        + _change_html(second.row, "max", "save", "applied", f"{FLAT_LINE} → {OVERRIDE_LINE}", "5m 00s ago")
        + _change_html(first.row, "max", "save", "applied", f"defaults → {FLAT_LINE}", "6m 40s ago")
        + "</ul></section>"
    )


def test_the_panel_says_when_no_change_has_been_recorded(tmp_path):
    db, log = seeded(tmp_path)
    assert _drawn(db, log).endswith(NOTES_HTML + NO_CHANGES_HTML)


def test_the_reason_words_cover_the_collector_codes():
    assert set(routing_editor.REASONS) == {*CODES, "changed"}
    assert all(isinstance(words, str) and words for words in routing_editor.REASONS.values())


def test_an_unknown_reason_is_drawn_as_written_and_escaped(tmp_path):
    db, log = seeded(tmp_path)
    _insert(db, NOW - 60, "sam", "refused", "<b>nope", new="refused")
    html = _drawn(db, log, _yml(tmp_path))
    assert '<span class="what">&lt;b&gt;nope</span>' in html
    assert "<b>nope" not in html


def test_a_change_with_an_unreadable_time_shows_a_dash(tmp_path):
    db, log = seeded(tmp_path)
    _insert(db, "not a time", "max", "applied", None, new=json.dumps(OVERRIDE))
    feed = _drawn(db, log, _yml(tmp_path)).split('<ul class="feed">')[1]
    assert feed.endswith('<span class="when">—</span></li></ul></section>')
    assert "ago" not in feed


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


BOTH_ROLES = {
    "build": {"tickets": 3, "risk_high": 1, "plan_first": 2, "overlap": 0, "rows": [
        {"harness": "codex", "model": "gpt-5", "tickets": 2, "risk_high": 1, "plan_first": 1},
        {"harness": "claude", "model": "claude-opus", "tickets": 1, "risk_high": 0, "plan_first": 1}]},
    "review": {"tickets": 2, "risk_high": 1, "plan_first": 1, "overlap": 0, "rows": [
        {"harness": "claude", "model": "claude-opus", "tickets": 2, "risk_high": 1, "plan_first": 1}]},
}
EMPTY_WINDOW = {"build": IDLE, "review": IDLE}
ONE_MINUTE = {"since": NOW - 60 - WEEK, "computed_at": NOW - 60}
STALE = {"since": NOW - 3601 - WEEK, "computed_at": NOW - 3601}
NO_DATA_CASES = {
    "empty_window": {"shares": EMPTY_WINDOW, **ONE_MINUTE},
    "one_role": {"shares": BUILD_ONLY, **ONE_MINUTE},
    "missing": None,
    "invalid": {"shares": "not json"},
    "stale": STALE,
}


def _live_drawn(tmp_path, stored) -> str:
    db, log = seeded(tmp_path)
    if stored is not None:
        _store_live(db, **stored)
    html = _drawn(db, log)
    return html[html.index('<div class="re-live">'):html.index('<ul class="re-notes">')]


BOTH_ROLES_BLOCK = _live_block(
    _live_role(
        "build", (3, 1, 2),
        _line("claude-opus", (_of(1, 3, 33), _of(0, 1), _of(1, 2, 50)), "claude", LIST_ORDER),
        _line("gpt-5", (_of(2, 3, 67), _of(1, 1, 100), _of(1, 2, 50)), "codex", LIST_ORDER),
        _line("grok-4.7-xhigh", _zeros(3, 1, 2), "cursor", LIST_ORDER),
        _line("gemini-4-neon", _zeros(3, 1, 2), "gemini", _share(25)),
    ),
    _live_role(
        "review", (2, 1, 1),
        _line("claude-opus", (_of(2, 2, 100), _of(1, 1, 100), _of(1, 1, 100)), "claude", LIST_ORDER),
        _line("gpt-6.2-sol", _zeros(2, 1, 1), "codex", LIST_ORDER),
        _line("grok-4.7-xhigh", _zeros(2, 1, 1), "cursor", LIST_ORDER),
        _line("gemini-4-neon", _zeros(2, 1, 1), "gemini", LIST_ORDER),
    ),
)


def test_the_live_block_states_the_window_the_age_and_each_role_total(tmp_path):
    db, log = seeded(tmp_path)
    _store_live(db, shares=BOTH_ROLES, **ONE_MINUTE)
    html = _drawn(db, log)
    assert "</tfoot></table></div>" + BOTH_ROLES_BLOCK + '<ul class="re-notes">' in html
    assert html.count(BOTH_HTML) == 1


def test_a_one_role_window_says_no_ticket_ran_for_the_idle_role(tmp_path):
    assert _live_drawn(tmp_path, NO_DATA_CASES["one_role"]) == _live_block(
        _live_role(
            "build", (2, 1, 0),
            _line("claude-opus-5-5", _zeros(2, 1, 0), "claude", LIST_ORDER),
            _line("gpt-5", (_of(2, 2, 100), _of(1, 1, 100), _of(0, 0)), "codex", LIST_ORDER),
            _line("grok-4.7-xhigh", _zeros(2, 1, 0), "cursor", LIST_ORDER),
            _line("gemini-4-neon", _zeros(2, 1, 0), "gemini", _share(25)),
        ),
        _live_role("review", None),
    )


def test_an_empty_window_says_no_ticket_ran_for_both_roles(tmp_path):
    assert _live_drawn(tmp_path, NO_DATA_CASES["empty_window"]) == _live_block(
        _live_role("build", None), _live_role("review", None)
    )


def _seeded_jobs(tmp_path: Path) -> dict:
    (tmp_path / "jobs").mkdir(parents=True)
    jobs = Db(tmp_path / "jobs" / "orch.db")
    _seed_claude_codex_and_gemini(jobs)
    return observed(jobs.path, now=WEEK + 100)


def test_the_live_block_draws_seeded_claude_codex_and_gemini_jobs(tmp_path):
    drawn = _live_drawn(tmp_path, {"shares": _seeded_jobs(tmp_path), **ONE_MINUTE})
    assert drawn == _live_block(
        _live_role(
            "build", (3, 1, 2),
            _line("claude-opus-5-5", _zeros(3, 1, 2), "claude", LIST_ORDER),
            _line("gpt-5", (_of(2, 3, 67), _of(0, 1), _of(2, 2, 100)), "codex", LIST_ORDER),
            _line("grok-4.7-xhigh", _zeros(3, 1, 2), "cursor", LIST_ORDER),
            _line("gemini-3", (_of(1, 3, 33), _of(1, 1, 100), _of(0, 2)), "gemini", _share(25)),
        ),
        _live_role(
            "review", (3, 1, 2),
            _line("claude-opus", (_of(2, 3, 67), _of(0, 1), _of(2, 2, 100)), "claude", LIST_ORDER),
            _line("gpt-5", (_of(1, 3, 33), _of(1, 1, 100), _of(0, 2)), "codex", LIST_ORDER),
            _line("grok-4.7-xhigh", _zeros(3, 1, 2), "cursor", LIST_ORDER),
            _line("gemini-4-neon", _zeros(3, 1, 2), "gemini", LIST_ORDER),
        ),
    )
    assert (
        '<tr><th scope="row" rowspan="1">gemini</th><td rowspan="1"><span class="re-share">25%</span></td>'
        '<td><span class="re-model">gemini-3</span></td>'
        '<td><span class="re-share">33%</span><span class="re-of">1 of 3</span></td>'
        '<td><span class="re-share">100%</span><span class="re-of">1 of 1</span></td>'
        '<td><span class="re-of">0 of 2</span></td></tr>'
    ) in drawn


def _build(*rows, risk_high=0, plan_first=0):
    tickets = sum(row["tickets"] for row in rows)
    build = {"tickets": tickets, "risk_high": risk_high, "plan_first": plan_first, "overlap": 0, "rows": list(rows)}
    return {"build": build, "review": IDLE}


def _ran(harness, model, tickets, risk_high=0, plan_first=0):
    return {"harness": harness, "model": model, "tickets": tickets, "risk_high": risk_high, "plan_first": plan_first}


TWO_MODELS = _build(_ran("codex", "gpt-5", 2, 1), _ran("codex", None, 1), risk_high=1)
UNLISTED = _build(_ran("zeta", "z-1", 1), _ran("gemini", "gemini-3", 1), _ran("alpha", "a-1", 2))
PROTO = _build(_ran("__proto__", "<b>m</b>", 1))


def _build_body(drawn):
    return drawn[drawn.index('<tbody data-role="build">'):drawn.index('<tbody data-role="review">')]


def test_two_models_of_one_harness_share_its_harness_and_target_cells(tmp_path):
    body = _build_body(_live_drawn(tmp_path, {"shares": TWO_MODELS, **ONE_MINUTE}))
    assert (
        _line("gpt-5", (_of(2, 3, 67), _of(1, 1, 100), _of(0, 0)), "codex", LIST_ORDER, span=2)
        + _line(None, (_of(1, 3, 33), _of(0, 1), _of(0, 0)))
        + _line("grok-4.7-xhigh", _zeros(3, 1, 0), "cursor", LIST_ORDER)
    ) in body


def test_harnesses_the_editor_does_not_list_follow_in_stored_order(tmp_path):
    body = _build_body(_live_drawn(tmp_path, {"shares": UNLISTED, **ONE_MINUTE}))
    assert body.endswith(
        _line("gemini-3", (_of(1, 4, 25), _of(0, 0), _of(0, 0)), "gemini", _share(25))
        + _line("z-1", (_of(1, 4, 25), _of(0, 0), _of(0, 0)), "zeta", NOT_AVAILABLE)
        + _line("a-1", (_of(2, 4, 50), _of(0, 0), _of(0, 0)), "alpha", NOT_AVAILABLE)
        + "</tbody>"
    )


def test_a_saved_override_sets_each_target(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    _store_live(db, shares=BOTH_ROLES, **ONE_MINUTE)
    html = _drawn(db, log, yml)
    assert _live_role(
        "build", (3, 1, 2),
        _line("claude-opus", (_of(1, 3, 33), _of(0, 1), _of(1, 2, 50)), "claude", _share(50)),
        _line("gpt-5", (_of(2, 3, 67), _of(1, 1, 100), _of(1, 2, 50)), "codex", _share(25)),
        _line("grok-4.7-xhigh", _zeros(3, 1, 2), "cursor", OFF),
        _line("gemini-4-neon", _zeros(3, 1, 2), "gemini", _share(25)),
    ) + _live_role(
        "review", (2, 1, 1),
        _line("claude-opus", (_of(2, 2, 100), _of(1, 1, 100), _of(1, 1, 100)), "claude", _share(50)),
        _line("gpt-6.2-sol", _zeros(2, 1, 1), "codex", _share(50)),
        _line("grok-4.7-xhigh", _zeros(2, 1, 1), "cursor", OFF),
        _line("gemini-4-neon", _zeros(2, 1, 1), "gemini", _share(0)),
    ) in html


def test_a_missing_routing_yml_marks_every_target_unknown_and_draws_no_zero_line(tmp_path):
    db, log = seeded(tmp_path)
    _store_live(db, shares=BOTH_ROLES, **ONE_MINUTE)
    html = _drawn(db, log, tmp_path / "absent.yml")
    assert _live_role(
        "build", (3, 1, 2),
        _line("gpt-5", (_of(2, 3, 67), _of(1, 1, 100), _of(1, 2, 50)), "codex", UNKNOWN),
        _line("claude-opus", (_of(1, 3, 33), _of(0, 1), _of(1, 2, 50)), "claude", UNKNOWN),
    ) + _live_role(
        "review", (2, 1, 1),
        _line("claude-opus", (_of(2, 2, 100), _of(1, 1, 100), _of(1, 1, 100)), "claude", UNKNOWN),
    ) in html


def test_a_seat_the_table_dropped_is_not_available_and_draws_only_what_ran(tmp_path):
    yml = _yml(tmp_path, drop=(("gemini", "build"),))
    db, log = seeded(tmp_path / "ran")
    _store_live(db, shares=_seeded_jobs(tmp_path), **ONE_MINUTE)
    ran = _build_body(_drawn(db, log, yml))
    assert ran.endswith(
        _line("gemini-3", (_of(1, 3, 33), _of(1, 1, 100), _of(0, 2)), "gemini", NOT_AVAILABLE) + "</tbody>"
    )
    db, log = seeded(tmp_path / "idle")
    _store_live(db, shares=BOTH_ROLES, **ONE_MINUTE)
    idle = _build_body(_drawn(db, log, yml))
    assert ">gemini<" not in idle
    assert idle.endswith(_line("grok-4.7-xhigh", _zeros(3, 1, 2), "cursor", LIST_ORDER) + "</tbody>")


ROUNDING = {"round_1_of_8": (1, 8, 13), "round_1_of_300": (1, 300, 1), "round_299_of_300": (299, 300, 99)}


def _rounding(count, total):
    return _build(_ran("codex", "gpt-5", count), _ran("claude", "claude-opus", total - count))


@pytest.mark.parametrize(
    ("case", "block"),
    [
        ("missing", MISSING_BLOCK),
        ("invalid", _no_data("warn", "the stored live numbers could not be read")),
        ("stale", _no_data(
            "warn", "the live numbers are stale",
            '<span>window 7d 0h</span><span class="when">computed 1h 00m ago</span>',
        )),
    ],
)
def test_a_missing_invalid_or_stale_live_row_draws_no_table(tmp_path, case, block):
    drawn = _live_drawn(tmp_path, NO_DATA_CASES[case])
    assert drawn == block
    assert "re-live-table" not in drawn
    assert "counts in both lines" not in drawn


BOTH = ["server", pytest.param("script", marks=needs_node)]
POLLED_AT = NOW + 3


def _snapshot(db, log, yml=None, *, at=POLLED_AT) -> dict:
    kwargs = {} if yml is None else {"routing_path": yml}
    return collect_snapshot(db, log, now=at, **kwargs)


def _panel(tmp_path, snapshot, render) -> str:
    if render == "server":
        return _inner(render_pages(snapshot)["health.html"], "routing-editor")
    return _run_page(tmp_path, snapshot, "health", ["routing-editor"])["html"]["routing-editor"]


def _defaults(tmp_path):
    return _snapshot(*seeded(tmp_path))


def _saved(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    return _snapshot(db, log, yml)


def _flagged(tmp_path):
    db, log = seeded(tmp_path)
    before = _yml(tmp_path, drop=(("cursor", "build"), ("cursor", "review")), name="before.yml")
    _save(db, before, "req-1", OVERRIDE, expect=None)
    return _snapshot(db, log, _yml(tmp_path, drop=(("gemini", "build"),), name="after.yml"))


def _missing(tmp_path):
    db, log = seeded(tmp_path)
    _save(db, _yml(tmp_path), "req-1", OVERRIDE, expect=None)
    return _snapshot(db, log, tmp_path / "absent.yml")


def _invalid(tmp_path):
    db, log = seeded(tmp_path)
    _save(db, _yml(tmp_path), "req-1", OVERRIDE, expect=None)
    broken = tmp_path / "broken.yml"
    broken.write_text("budget: [not, a, budget]\n", encoding="utf-8")
    return _snapshot(db, log, broken)


def _changes(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    _four_changes(db, yml)
    return _snapshot(db, log, yml)


def _hostile(tmp_path):
    db, log = seeded(tmp_path)
    _insert(db, NOW - 300, "<b>max</b>", "applied", None, new=json.dumps(OVERRIDE))
    _insert(db, NOW - 60, "sam", "refused", "<b>nope", new="refused")
    _insert(db, "not a time", "max", "applied", None, new=json.dumps(OVERRIDE))
    return _snapshot(db, log, _yml(tmp_path))


def _live(stored):
    def build(tmp_path):
        db, log = seeded(tmp_path)
        if stored is not None:
            _store_live(db, **stored)
        return _snapshot(db, log)
    return build


def _live_saved(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    _store_live(db, shares=BOTH_ROLES, **ONE_MINUTE)
    return _snapshot(db, log, yml)


def _live_no_yml(tmp_path):
    db, log = seeded(tmp_path)
    _store_live(db, shares=BOTH_ROLES, **ONE_MINUTE)
    return _snapshot(db, log, tmp_path / "absent.yml")


def _seat_na(tmp_path):
    db, log = seeded(tmp_path)
    _store_live(db, shares=_seeded_jobs(tmp_path), **ONE_MINUTE)
    return _snapshot(db, log, _yml(tmp_path, drop=(("gemini", "build"),)))


CASES = {
    "defaults": _defaults, "saved": _saved, "flagged": _flagged, "missing": _missing,
    "invalid": _invalid, "changes": _changes, "hostile": _hostile,
    "live": _live({"shares": BOTH_ROLES, **ONE_MINUTE}), "one_role": _live(NO_DATA_CASES["one_role"]),
    "empty_window": _live(NO_DATA_CASES["empty_window"]), "live_invalid": _live(NO_DATA_CASES["invalid"]),
    "live_stale": _live(NO_DATA_CASES["stale"]),
    "seeded_jobs": lambda tmp_path: _live({"shares": _seeded_jobs(tmp_path), **ONE_MINUTE})(tmp_path),
    "two_models": _live({"shares": TWO_MODELS, **ONE_MINUTE}), "unlisted": _live({"shares": UNLISTED, **ONE_MINUTE}),
    "live_saved": _live_saved, "live_no_yml": _live_no_yml, "seat_na": _seat_na,
    **{name: _live({"shares": _rounding(count, total), **ONE_MINUTE}) for name, (count, total, _) in ROUNDING.items()},
    "proto": _live({"shares": PROTO, **ONE_MINUTE}),
}


@pytest.mark.parametrize("render", BOTH)
def test_versioned_pools_keep_tracked_share_totals_and_list_order(tmp_path, render):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    saved = _save(db, yml, "pool-only", {
        "shares": None, "pools": {"plan": [{"harness": "codex", "model": "gpt-custom", "effort": "high"}]},
    }, expect=None)
    assert saved.result == "applied"
    snapshot = _snapshot(db, log, yml)
    html = _panel(tmp_path, snapshot, render)
    assert html == _panel(tmp_path, snapshot, "server")
    assert f'saved version {saved.row}' in html
    assert _total("build", 25, rest=True) + _total("review", 0, rest=True) in html
    assert LIST_ORDER in html


@pytest.mark.parametrize("render", BOTH)
@pytest.mark.parametrize("case", CASES)
def test_server_and_script_draw_the_same_panel(tmp_path, case, render):
    snapshot = CASES[case](tmp_path / "db")
    server = _panel(tmp_path, snapshot, "server")
    assert server == _routing_editor(snapshot).split(">", 1)[1].rsplit("<", 1)[0]
    assert _panel(tmp_path, snapshot, render) == server


@pytest.mark.parametrize("render", BOTH)
@pytest.mark.parametrize(("case", "share"), [(name, share) for name, (_, _, share) in ROUNDING.items()])
def test_a_share_rounds_half_up_and_stays_between_1_and_99(tmp_path, case, share, render):
    count, total, _ = ROUNDING[case]
    snapshot = CASES[case](tmp_path / "db")
    drawn = _panel(tmp_path, snapshot, render)
    assert f'<td>{_share(share)}<span class="re-of">{count} of {total}</span></td>' in drawn


@pytest.mark.parametrize("render", BOTH)
def test_a_harness_named_proto_and_a_model_with_markup_draw_as_text(tmp_path, render):
    snapshot = CASES["proto"](tmp_path / "db")
    drawn = _panel(tmp_path, snapshot, render)
    assert _line("&lt;b&gt;m&lt;/b&gt;", (_of(1, 1, 100), _of(0, 0), _of(0, 0)), "__proto__", NOT_AVAILABLE) in drawn
    assert "<b>m</b>" not in drawn


@pytest.mark.parametrize("case", CASES)
def test_no_count_cell_prints_a_zero_percent(tmp_path, case):
    drawn = _routing_editor(CASES[case](tmp_path / "db"))
    live = drawn[drawn.index('<div class="re-live">'):drawn.index('<ul class="re-notes">')]
    assert not [cell for cell in re.findall(r"<td>(.*?)</td>", live) if ">0%<" in cell]


def test_the_system_page_mounts_the_panel_directly_after_role_routing(tmp_path):
    pages = render_pages(_defaults(tmp_path))
    html = re.sub(r"<script>.*?</script>", "", pages["health.html"], flags=re.S)
    mounts = re.findall(r'<section class="panel[^"]*" id="([^"]+)"', html)
    assert mounts[mounts.index("routing"):][:3] == ["routing", "routing-editor", "rules"]
    assert [name for name, page in pages.items() if 'id="routing-editor"' in page] == ["health.html"]


def _grab_harness() -> str:
    return _place_harness().replace(
        "    } else if (kind === 'put') {",
        "    } else if (kind === 'grab') {\n"
        "      steps.push({grab: ids[arg].children.map(c => c.html()).join('')});\n"
        "    } else if (kind === 'put') {",
    )


@needs_node
def test_a_poll_redraws_the_panel_in_place_and_keeps_the_scroll_position(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    first = _snapshot(db, log, yml)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    second = _snapshot(db, log, yml, at=POLLED_AT + 5)
    box = {"in": "routing-editor", "cls": "re-scroll", "top": 137}
    actions = [["grab", "routing-editor"], ["put", box], ["poll", second], ["grab", "routing-editor"], ["where", None]]
    out = run_harness(tmp_path, _grab_harness(), page_script(first.get("statechart")), first, "health",
                      ["routing-editor"], actions)
    before, after = (step["grab"] for step in out["steps"] if "grab" in step)
    assert before == _panel(tmp_path, first, "server")
    assert after == _panel(tmp_path, second, "server") != before
    scroll = next(step["scroll"] for step in out["steps"] if "where" in step)
    assert ["re-scroll", 0, 137, True] in scroll
    for html in (before, after):
        assert '<table class="re-table">' in html
        assert not re.search(r"<(form|button|input|select|textarea)\b", html)


FETCH = "global.fetch = (url, opts) => {\n"
STATUS_FETCH = "  if (url !== 'status.json' || opts.cache !== 'no-store') throw new Error('bad fetch ' + url);"
ACT_KEY = "    } else if (kind === 'key') {\n"
READ_ACTION = (
    "    } else if (kind === 'read') {\n"
    "      const node = pick(arg);\n"
    "      if (!node) throw new Error('nothing to read: ' + JSON.stringify(arg));\n"
    "      steps.push({read: {value: node.value, checked: node.checked, disabled: node.disabled,\n"
    "        text: node.textContent, cls: node.className, connected: node.isConnected}});\n"
    "    } else if (kind === 'exists') {\n"
    "      steps.push({exists: !!pick(arg)});\n"
    "    } else if (kind === 'settle') {\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 20));\n"
    "    } else if (kind === 'fetched') {\n"
    "      steps.push({fetched: fetched.slice()});\n"
    "    } else if (kind === 'page') {\n"
    "      steps.push({page: body.children.map(c => c.attrs.id ? '#' + c.attrs.id : c.html())});\n"
)
KEPT = re.compile(
    r'<span class="re-edit">.*?</span>|<select[^>]*>.*?</select>|<span class="re-sum[^"]*">[^<]*</span>'
    r'|<div class="re-form">.*?</div>'
)
SAVE = {"attr": {"data-op": "save"}}
READ_ONLY_NOTE = '<p class="re-readonly">read-only: sign-in is not available here</p>'
DISCARD = {"attr": {"data-op": "discard"}}
RESET = {"attr": {"data-op": "reset"}}
CONFIRM_RESET = {"attr": {"data-op": "confirm-reset"}}
CANCEL_RESET = {"attr": {"data-op": "cancel-reset"}}
CONFIRM_BOX = {"cls": "re-confirm"}
OUT = {"cls": "re-out"}


def _editor_harness(session: dict | None, replies: list[dict] | None = None) -> str:
    harness = _grab_harness()
    for needle in (FETCH, STATUS_FETCH, ACT_KEY, SCOPED_PICK[0]):
        assert needle in harness
    stub = "" if session is None else (
        "  if (url === '/api/session') return Promise.resolve({ok: true, status: 200, json: () =>\n"
        f"    Promise.resolve({json.dumps(session)})}});\n"
    )
    stub += (
        "  if (url === '/api/settings') {\n"
        "    const post = {url, method: opts.method, csrf: opts.headers && opts.headers['X-Factory-CSRF'],\n"
        "      body: opts.body === undefined ? null : JSON.parse(opts.body)};\n"
        "    steps.push({post});\n"
        "    const reply = replies.length ? replies.shift() : {status: 500, body: {error: 'unexpected'}};\n"
        "    if (reply.network) return Promise.reject(new Error('offline'));\n"
        "    return Promise.resolve({ok: reply.status >= 200 && reply.status < 300, status: reply.status,\n"
        "      json: () => Promise.resolve(reply.body)});\n"
        "  }\n"
    )
    init = f"const fetched = [];\nconst replies = {json.dumps(list(replies or []))};\n"
    return (harness.replace(FETCH, init + FETCH + "  fetched.push(url);\n")
            .replace(STATUS_FETCH, stub + STATUS_FETCH)
            .replace(ACT_KEY, SET_ACTION + READ_ACTION + ACT_KEY).replace(*SCOPED_PICK))


def _drive(tmp_path, snapshot, actions=(), *, session=SIGNED_IN, ids=("routing-editor",), replies=()) -> dict:
    return run_harness(tmp_path / "run", _editor_harness(session, replies), page_script(snapshot.get("statechart")),
                       snapshot, "health", list(ids), list(actions))


def _posts(out) -> list[dict]:
    return [step["post"] for step in out["steps"] if "post" in step]


def _exists(out) -> list[bool]:
    return [step["exists"] for step in out["steps"] if "exists" in step]


def _result_row(request_id, *, op="save", result="applied", new="v2", previous="v1", error=None, target="routing"):
    return {
        "id": request_id, "actor": "maxharris1", "requested_at": "2027-01-15T07:59:00Z",
        "applied_at": "2027-01-15T08:00:00Z", "device": None, "field": op,
        "previous": previous, "new": new, "result": result, "error": error,
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": target, "account": None,
    }


def _with_results(snapshot, *rows, at=None):
    copied = json.loads(json.dumps(snapshot))
    copied["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5 if at is None else at
    copied["settings"] = {"results": list(rows)}
    return copied


def _ctl(harness, role, what="percent"):
    return {"attr": {"aria-label": f"{harness} {role} {what}"}}


def _diff(harness):
    return {"attr": {"aria-label": f"{harness} difficulty"}}


def _set(spec, **props):
    return ["set", {"pick": spec, "props": props}]


def _total_of(role):
    return {"within": {"cls": "re-total", "attr": {"data-role": role}}, "cls": "re-sum"}


def _reads(out) -> list[dict]:
    return [step["read"] for step in out["steps"] if "read" in step]


def _two_polls(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    first = _snapshot(db, log, yml)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    return first, _snapshot(db, log, yml, at=POLLED_AT + 5)


def _pages(out) -> list[list[str]]:
    return [step["page"] for step in out["steps"] if "page" in step]


@needs_node
@pytest.mark.parametrize("case", ["saved", "missing"])
@pytest.mark.parametrize("session", [None, {"signed_in": False}], ids=["no-sign-in", "signed-out"])
def test_signed_out_the_panel_is_the_server_render_and_the_read_only_note_sits_before_it(tmp_path, session, case):
    snapshot = CASES[case](tmp_path / "db")
    later = _with_results(snapshot, _result_row("req-1"))
    actions = [["page", None], ["poll", later], ["page", None], ["fetched", None]]
    out = _drive(tmp_path, snapshot, actions, session=session, ids=("settings", "routing-editor"))
    html = out["html"]["routing-editor"]
    assert html == _panel(tmp_path, later, "server")
    assert not re.search(r"<(input|select|button)\b", html)
    assert _posts(out) == []
    fetched = next(step["fetched"] for step in out["steps"] if "fetched" in step)
    assert "/api/settings" not in fetched
    for page in _pages(out):
        assert page == ["#settings", READ_ONLY_NOTE, "#routing-editor"]


@needs_node
def test_signed_in_there_is_no_read_only_note(tmp_path):
    snapshot = _saved(tmp_path / "db")
    out = _drive(tmp_path, snapshot, [["page", None]], ids=("settings", "routing-editor"))
    assert _pages(out) == [["#settings", "#routing-editor"]]
    assert "re-readonly" not in out["html"]["routing-editor"]


@needs_node
def test_signed_in_each_listed_seat_has_a_toggle_and_a_percentage(tmp_path):
    snapshot = _flagged(tmp_path / "db")
    html = _drive(tmp_path, snapshot)["html"]["routing-editor"]
    assert KEPT.sub("", html) == _panel(tmp_path, snapshot, "server")
    listed = [(h, r) for h in ("claude", "codex", "cursor") for r in ("build", "review")] + [("gemini", "review")]
    for harness, role in listed:
        assert html.count(f'aria-label="{harness} {role} on"') == 1
        assert html.count(f'<input class="re-pct" type="number" min="0" max="100" step="1" '
                          f'aria-label="{harness} {role} percent">') == 1
    assert html.count('type="checkbox"') == html.count('class="re-pct"') == len(listed)
    assert "gemini build" not in html
    options = '<option value="hard">prefer hard</option><option value="any">any</option><option value="easy">prefer easy</option>'
    for harness in ("claude", "codex", "cursor", "gemini"):
        assert f'<select aria-label="{harness} difficulty">{options}</select>' in html
    assert '<button type="button" data-op="save">Save</button><button type="button" data-op="discard">Discard</button>' in html


@needs_node
def test_the_controls_start_from_the_live_values(tmp_path):
    out = _drive(tmp_path, _saved(tmp_path / "db"), [
        ["read", _ctl("claude", "build", "on")], ["read", _ctl("claude", "build")],
        ["read", _ctl("cursor", "build", "on")], ["read", _ctl("cursor", "build")],
        ["read", _diff("claude")], ["read", _diff("gemini")],
        ["read", _ctl("gemini", "review")], ["read", _total_of("build")], ["read", SAVE], ["read", DISCARD],
    ])
    on, pct, cursor_on, cursor_pct, claude_diff, gemini_diff, gemini_review, total, save, discard = _reads(out)
    assert (on["checked"], pct["value"], pct["disabled"]) == (True, "50", False)
    assert (cursor_on["checked"], cursor_pct["value"], cursor_pct["disabled"]) == (False, "", True)
    assert (claude_diff["value"], gemini_diff["value"], gemini_review["value"]) == ("hard", "easy", "0")
    assert (total["text"], total["cls"]) == ("draft 100%", "re-sum")
    assert save["disabled"] and discard["disabled"]


@needs_node
def test_a_poll_keeps_a_typed_value_its_focus_and_the_scroll(tmp_path):
    first, second = _two_polls(tmp_path)
    box = {"in": "routing-editor", "cls": "re-scroll", "top": 137}
    typed = {"in": "routing-editor", "attr": {"aria-label": "claude build percent"}, "focus": True}
    out = _drive(tmp_path, first, [["put", typed], _set(_ctl("claude", "build"), value="40"), ["put", box],
                                   ["poll", second], ["where", None], ["read", _ctl("claude", "build")]])
    where = next(step for step in out["steps"] if "where" in step)
    assert where["where"]["same"] and where["where"]["connected"]
    assert ["re-scroll", 0, 137, True] in where["scroll"]
    assert _reads(out)[0]["value"] == "40" and _reads(out)[0]["connected"]
    assert "saved version 1" in out["html"]["routing-editor"]


@needs_node
def test_turning_a_role_off_clears_and_disables_its_percentage(tmp_path):
    out = _drive(tmp_path, _saved(tmp_path / "db"), [
        _set(_ctl("claude", "build", "on"), checked=False), ["read", _ctl("claude", "build")],
        ["read", _total_of("build")], ["read", SAVE],
    ])
    pct, total, save = _reads(out)
    assert (pct["value"], pct["disabled"]) == ("", True)
    assert (total["text"], total["cls"]) == ("draft 50%", "re-sum warn")
    assert save["disabled"]


@needs_node
@pytest.mark.parametrize(("build", "total", "warn"), [("50", 100, False), ("40", 90, True), ("60", 110, True)])
def test_the_build_total_gates_save(tmp_path, build, total, warn):
    out = _drive(tmp_path, _saved(tmp_path / "db"), [
        _set(_ctl("claude", "review"), value="40"), _set(_ctl("codex", "review"), value="60"),
        _set(_ctl("claude", "build"), value=build), ["read", _total_of("build")], ["read", _total_of("review")],
        ["read", SAVE], ["read", DISCARD],
    ])
    build_total, review_total, save, discard = _reads(out)
    assert build_total["text"] == f"draft {total}%"
    assert build_total["cls"] == ("re-sum warn" if warn else "re-sum")
    assert (review_total["text"], review_total["cls"]) == ("draft 100%", "re-sum")
    assert save["disabled"] is warn and discard["disabled"] is False


@needs_node
@pytest.mark.parametrize("case", ["saved", "defaults"])
def test_save_is_disabled_on_an_unchanged_form(tmp_path, case):
    out = _drive(tmp_path, CASES[case](tmp_path / "db"), [["read", SAVE], ["read", DISCARD]])
    assert all(read["disabled"] for read in _reads(out))


@needs_node
def test_a_difficulty_change_alone_enables_save_until_it_is_put_back(tmp_path):
    difficulty = _diff("claude")
    out = _drive(tmp_path, _saved(tmp_path / "db"), [
        _set(difficulty, value="any"), ["read", SAVE], _set(difficulty, value="hard"), ["read", SAVE],
    ])
    assert [read["disabled"] for read in _reads(out)] == [False, True]


@needs_node
@pytest.mark.parametrize("typed", ["50", "50.0", "50.00", "5e1", " 50 "])
def test_a_whole_percentage_in_any_number_form_counts_toward_the_total(tmp_path, typed):
    out = _drive(tmp_path, _saved(tmp_path / "db"), [
        _set(_diff("claude"), value="any"), _set(_ctl("claude", "build"), value=typed),
        ["read", _total_of("build")], ["read", _total_of("review")], ["read", SAVE],
    ])
    build, review, save = _reads(out)
    assert (build["text"], build["cls"]) == ("draft 100%", "re-sum")
    assert (review["text"], review["cls"]) == ("draft 100%", "re-sum")
    assert save["disabled"] is False


@needs_node
@pytest.mark.parametrize("typed", ["abc", "150", "5.5", "1e3", "-5", "0x32", "Infinity"])
def test_a_share_that_is_not_a_whole_percentage_blocks_save(tmp_path, typed):
    out = _drive(tmp_path, _saved(tmp_path / "db"), [
        _set(_ctl("claude", "build"), value=typed), ["read", _total_of("build")], ["read", SAVE],
    ])
    total, save = _reads(out)
    assert total["cls"] == "re-sum warn" and save["disabled"]


@needs_node
def test_a_clean_form_follows_a_new_saved_version(tmp_path):
    first, second = _two_polls(tmp_path)
    out = _drive(tmp_path, first, [
        ["read", _ctl("claude", "build")], ["poll", second], ["read", _ctl("claude", "build")],
        ["read", _diff("claude")], ["read", _ctl("cursor", "build", "on")],
    ])
    before, after, difficulty, cursor = _reads(out)
    assert (before["value"], after["value"], difficulty["value"], cursor["checked"]) == ("", "50", "hard", False)


@needs_node
def test_an_edited_form_is_kept_when_live_changes(tmp_path):
    first, second = _two_polls(tmp_path)
    out = _drive(tmp_path, first, [
        _set(_ctl("claude", "build"), value="40"), ["poll", second], ["read", _ctl("claude", "build")],
        ["read", _ctl("codex", "build")], ["read", _diff("claude")], ["read", DISCARD],
        ["click", DISCARD], ["read", _ctl("claude", "build")], ["read", _ctl("codex", "build")], ["read", SAVE],
    ])
    kept, codex, difficulty, discard, restored, codex_live, save = _reads(out)
    assert (kept["value"], codex["value"], difficulty["value"], discard["disabled"]) == ("40", "", "any", False)
    assert (restored["value"], codex_live["value"], save["disabled"]) == ("50", "25", True)


def test_error_words_are_non_empty_plain_strings():
    expected = {
        "not-approver", "no-routing-config", "no-orch-db", "routing-db", "no-session", "csrf", "origin",
        "busy", "not-found", "not-in-snapshot", "spool", "bad-op", "bad-keys", "bad-value", "network",
    }
    assert set(routing_editor.REASONS) == {*CODES, "changed"}
    assert expected <= set(routing_editor.ERRORS)
    for code, words in routing_editor.ERRORS.items():
        assert isinstance(words, str) and words and words != code


@needs_node
def test_save_posts_the_override_and_shows_queued(tmp_path):
    out = _drive(
        tmp_path,
        _saved(tmp_path / "db"),
        [
            _set(_ctl("cursor", "build", "on"), checked=True),
            _set(_ctl("cursor", "build"), value="10"),
            _set(_ctl("claude", "build"), value="40"),
            _set(_ctl("gemini", "review", "on"), checked=False),
            _set(_diff("claude"), value="easy"),
            ["click", SAVE],
            ["settle", None],
            ["read", OUT],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
            ["click", SAVE],
            ["settle", None],
        ],
        replies=[{"status": 202, "body": {"id": "req-save-1"}}],
    )
    posts = _posts(out)
    assert len(posts) == 1
    post = posts[0]
    assert (post["url"], post["method"], post["csrf"]) == ("/api/settings", "POST", SIGNED_IN["csrf"])
    assert set(post["body"]) == {"target", "op", "expect", "value"}
    assert post["body"] == {
        "target": "routing",
        "op": "save",
        "expect": 1,
        "value": {
            "claude": {"difficulty": "easy", "build": 40, "review": 50},
            "codex": {"difficulty": "any", "build": 25, "review": 50},
            "cursor": {"difficulty": "any", "build": 10},
            "gemini": {"difficulty": "easy", "build": 25},
        },
    }
    status_out, save, discard, reset = _reads(out)
    assert (status_out["cls"], status_out["text"]) == ("re-out ok", "queued (applies within ~2 min)")
    assert save["disabled"] and discard["disabled"] and reset["disabled"]


@needs_node
def test_save_from_tracked_defaults_posts_expect_none(tmp_path):
    out = _drive(
        tmp_path,
        _defaults(tmp_path / "db"),
        [
            _set(_ctl("claude", "build"), value="50"),
            _set(_ctl("codex", "build"), value="25"),
            _set(_ctl("cursor", "build", "on"), checked=False),
            _set(_ctl("claude", "review"), value="50"),
            _set(_ctl("codex", "review"), value="25"),
            _set(_ctl("cursor", "review", "on"), checked=False),
            _set(_ctl("gemini", "review"), value="25"),
            ["click", SAVE],
            ["settle", None],
            ["read", OUT],
        ],
        replies=[{"status": 202, "body": {"id": "req-first"}}],
    )
    (post,) = _posts(out)
    assert set(post["body"]) == {"target", "op", "expect", "value"}
    assert post["body"]["expect"] is None
    assert post["body"]["op"] == "save"
    assert post["body"]["target"] == "routing"
    status_out = _reads(out)[0]
    assert (status_out["cls"], status_out["text"]) == ("re-out ok", "queued (applies within ~2 min)")


@needs_node
@pytest.mark.parametrize(
    ("reply", "code"),
    [
        ({"status": 409, "body": {"error": "changed"}}, "changed"),
        ({"status": 403, "body": {"error": "not-approver"}}, "not-approver"),
        ({"status": 429, "body": {"error": "busy"}}, "busy"),
        ({"status": 400, "body": {"error": "bad-value"}}, "bad-value"),
        ({"status": 500, "body": {"error": "spool"}}, "spool"),
        ({"network": True}, "network"),
        ({"status": 502, "body": {"error": "toString"}}, "toString"),
    ],
    ids=["409-changed", "403-not-approver", "429-busy", "400-bad-value", "500-spool", "network", "unknown-proto-key"],
)
def test_save_shows_an_error_for_non_202_answers(tmp_path, reply, code):
    words = {**routing_editor.ERRORS, **routing_editor.REASONS}.get(code, code)
    out = _drive(
        tmp_path,
        _saved(tmp_path / "db"),
        [
            _set(_diff("claude"), value="easy"),
            ["click", SAVE],
            ["settle", None],
            ["read", OUT],
            ["read", _diff("claude")],
            ["read", SAVE],
            ["read", DISCARD],
        ],
        replies=[reply],
    )
    status_out, diff, save, discard = _reads(out)
    assert (status_out["cls"], status_out["text"]) == ("re-out bad", f"error: {words}")
    assert diff["value"] == "easy"
    assert save["disabled"] is False and discard["disabled"] is False


@needs_node
def test_reset_is_disabled_on_tracked_defaults(tmp_path):
    out = _drive(
        tmp_path,
        _defaults(tmp_path / "db"),
        [["read", RESET], ["click", RESET], ["exists", CONFIRM_BOX]],
    )
    assert _reads(out)[0]["disabled"] is True
    assert _exists(out) == [False]
    assert _posts(out) == []


@needs_node
def test_reset_declined_posts_nothing(tmp_path):
    out = _drive(
        tmp_path,
        _saved(tmp_path / "db"),
        [
            ["exists", CONFIRM_BOX],
            ["click", RESET],
            ["exists", CONFIRM_BOX],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
            ["read", CONFIRM_RESET],
            ["read", CANCEL_RESET],
            ["click", CANCEL_RESET],
            ["exists", CONFIRM_BOX],
            ["read", RESET],
            ["click", RESET],
            ["exists", CONFIRM_BOX],
            _set(_diff("claude"), value="any"),
            ["exists", CONFIRM_BOX],
        ],
    )
    assert _exists(out) == [False, True, False, True, False]
    save, discard, reset_while, yes, no, reset_after = _reads(out)
    assert save["disabled"] and discard["disabled"] and reset_while["disabled"]
    assert yes["disabled"] is False and no["disabled"] is False
    assert reset_after["disabled"] is False
    assert _posts(out) == []


@needs_node
def test_reset_confirmed_posts_and_shows_tracked_defaults(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    saved = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    assert _reset(db, yml, "req-reset-1", expect=saved.row).result == "applied"
    after_reset = _with_results(
        _snapshot(db, log, yml, at=POLLED_AT + 10),
        _result_row("req-reset-1", op="reset", result="applied", previous="v1", new="defaults"),
        at=POLLED_AT + 10,
    )
    out = _drive(
        tmp_path,
        first,
        [
            _set(_diff("claude"), value="easy"),
            ["click", RESET],
            ["click", CONFIRM_RESET],
            ["settle", None],
            ["exists", CONFIRM_BOX],
            ["read", OUT],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
            ["poll", after_reset],
            ["read", OUT],
            ["read", _diff("claude")],
            ["read", _ctl("claude", "build")],
            ["read", _ctl("gemini", "build")],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
        ],
        replies=[{"status": 202, "body": {"id": "req-reset-1"}}],
    )
    (post,) = _posts(out)
    assert (post["url"], post["method"], post["csrf"]) == ("/api/settings", "POST", SIGNED_IN["csrf"])
    assert set(post["body"]) == {"target", "op", "expect"}
    assert post["body"] == {"target": "routing", "op": "reset", "expect": saved.row}
    assert _exists(out) == [False]
    queued, q_save, q_discard, q_reset, settled, claude_diff, claude_pct, gemini_pct, a_save, a_discard, a_reset = _reads(out)
    assert (queued["cls"], queued["text"]) == ("re-out ok", "queued (applies within ~2 min)")
    assert q_save["disabled"] and q_discard["disabled"] and q_reset["disabled"]
    assert (settled["cls"], settled["text"]) == ("re-out ok", "applied: tracked defaults")
    assert (claude_diff["value"], claude_pct["value"], gemini_pct["value"]) == ("any", "", "25")
    assert a_save["disabled"] and a_discard["disabled"] and a_reset["disabled"]


@needs_node
def test_applied_result_shows_new_version_and_clears_draft(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    first_outcome = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    updated = {**OVERRIDE, "claude": {"difficulty": "easy", "build": 40, "review": 50},
               "codex": {"difficulty": "any", "build": 35, "review": 50}}
    second_outcome = _save(db, yml, "req-save-2", updated, expect=first_outcome.row)
    assert second_outcome.result == "applied"
    after = _with_results(
        _snapshot(db, log, yml, at=POLLED_AT + 10),
        _result_row("req-save-2", op="save", result="applied", previous="v1", new=f"v{second_outcome.row}"),
        at=POLLED_AT + 10,
    )
    out = _drive(
        tmp_path,
        first,
        [
            _set(_ctl("claude", "build"), value="40"),
            _set(_ctl("codex", "build"), value="35"),
            _set(_diff("claude"), value="easy"),
            ["click", SAVE],
            ["settle", None],
            ["poll", after],
            ["read", OUT],
            ["read", _ctl("claude", "build")],
            ["read", _ctl("codex", "build")],
            ["read", _diff("claude")],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
        ],
        replies=[{"status": 202, "body": {"id": "req-save-2"}}],
    )
    settled, claude_pct, codex_pct, claude_diff, save, discard, reset = _reads(out)
    assert (settled["cls"], settled["text"]) == ("re-out ok", f"applied: saved version {second_outcome.row}")
    assert (claude_pct["value"], codex_pct["value"], claude_diff["value"]) == ("40", "35", "easy")
    assert save["disabled"] is True and discard["disabled"] is True and reset["disabled"] is False


@needs_node
@pytest.mark.parametrize(
    ("result", "error", "target", "expected_words"),
    [
        ("refused", "no-cross-family-reviewer", "routing",
         "a builder would have no reviewer from another model family"),
        ("refused", "no-routing-config", None, None),
        ("failed", "routing-db", "routing", None),
    ],
    ids=["refused-cross-family", "refused-spool-target-null", "failed-routing-db"],
)
def test_refused_result_shows_plain_reason_and_keeps_draft(tmp_path, result, error, target, expected_words):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    first_outcome = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    other = _save(db, yml, "req-other", FLAT, expect=first_outcome.row)
    assert other.result == "applied"
    after = _with_results(
        _snapshot(db, log, yml, at=POLLED_AT + 10),
        _result_row("req-refused", op="save", result=result, previous="v1", new=None, error=error, target=target),
        at=POLLED_AT + 10,
    )
    words = expected_words if expected_words is not None else routing_editor.ERRORS[error]
    out = _drive(
        tmp_path,
        first,
        [
            _set(_ctl("claude", "build"), value="40"),
            _set(_ctl("codex", "build"), value="35"),
            _set(_diff("claude"), value="easy"),
            ["click", SAVE],
            ["settle", None],
            ["poll", after],
            ["read", OUT],
            ["read", _ctl("claude", "build")],
            ["read", _ctl("codex", "build")],
            ["read", _diff("claude")],
            ["read", SAVE],
            ["read", DISCARD],
        ],
        replies=[{"status": 202, "body": {"id": "req-refused"}}],
    )
    settled, claude_pct, codex_pct, claude_diff, save, discard = _reads(out)
    assert (settled["cls"], settled["text"]) == ("re-out bad", f"{result}: {words}")
    assert (claude_pct["value"], codex_pct["value"], claude_diff["value"]) == ("40", "35", "easy")
    assert save["disabled"] is False and discard["disabled"] is False


@needs_node
def test_unrelated_results_keep_queued_state(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    first_outcome = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    middle = _with_results(
        first,
        _result_row("req-other", op="save", result="applied", previous="v1", new="v2"),
        _result_row("req-mine", op="save", result="pending", previous="v1", new=None),
        at=POLLED_AT + 5,
    )
    updated = {**OVERRIDE, "claude": {"difficulty": "easy", "build": 50, "review": 50}}
    second_outcome = _save(db, yml, "req-mine", updated, expect=first_outcome.row)
    final = _with_results(
        _snapshot(db, log, yml, at=POLLED_AT + 10),
        _result_row("req-other", op="save", result="applied", previous="v1", new="v2"),
        _result_row("req-mine", op="save", result="applied", previous="v1", new=f"v{second_outcome.row}"),
        at=POLLED_AT + 10,
    )
    out = _drive(
        tmp_path,
        first,
        [
            _set(_diff("claude"), value="easy"),
            ["click", SAVE],
            ["settle", None],
            ["poll", middle],
            ["read", OUT],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
            ["poll", final],
            ["read", OUT],
            ["read", SAVE],
            ["read", RESET],
        ],
        replies=[{"status": 202, "body": {"id": "req-mine"}}],
    )
    mid_out, mid_save, mid_discard, mid_reset, fin_out, fin_save, fin_reset = _reads(out)
    assert (mid_out["cls"], mid_out["text"]) == ("re-out ok", "queued (applies within ~2 min)")
    assert mid_save["disabled"] and mid_discard["disabled"] and mid_reset["disabled"]
    assert (fin_out["cls"], fin_out["text"]) == ("re-out ok", f"applied: saved version {second_outcome.row}")
    assert fin_save["disabled"] is True and fin_reset["disabled"] is False


@needs_node
def test_reset_waits_for_reconciled_defaults_before_settling(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    saved = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    stale = _with_results(
        first,
        _result_row("req-reset-1", op="reset", result="applied", previous="v1", new="defaults"),
        at=POLLED_AT + 5,
    )
    assert _reset(db, yml, "req-reset-1", expect=saved.row).result == "applied"
    reconciled = _with_results(
        _snapshot(db, log, yml, at=POLLED_AT + 10),
        _result_row("req-reset-1", op="reset", result="applied", previous="v1", new="defaults"),
        at=POLLED_AT + 10,
    )
    out = _drive(
        tmp_path,
        first,
        [
            ["click", RESET],
            ["click", CONFIRM_RESET],
            ["settle", None],
            ["poll", stale],
            ["read", OUT],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
            ["read", _diff("claude")],
            ["read", _ctl("claude", "build", "on")],
            ["read", _ctl("claude", "build")],
            ["click", RESET],
            ["exists", CONFIRM_BOX],
            ["poll", reconciled],
            ["read", OUT],
            ["read", _diff("claude")],
            ["read", _ctl("claude", "build", "on")],
            ["read", _ctl("claude", "build")],
            ["read", _ctl("gemini", "build")],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
        ],
        replies=[{"status": 202, "body": {"id": "req-reset-1"}}],
    )
    assert len(_posts(out)) == 1
    assert _exists(out) == [False]
    (
        s_out, s_save, s_discard, s_reset, s_diff, s_on, s_pct,
        r_out, r_diff, r_on, r_pct, r_gemini, r_save, r_discard, r_reset,
    ) = _reads(out)
    assert (s_out["cls"], s_out["text"]) == ("re-out ok", "queued (applies within ~2 min)")
    assert s_save["disabled"] and s_discard["disabled"] and s_reset["disabled"]
    assert s_diff["disabled"] and s_on["disabled"] and s_pct["disabled"]
    assert (r_out["cls"], r_out["text"]) == ("re-out ok", "applied: tracked defaults")
    assert (r_diff["value"], r_on["checked"], r_pct["value"], r_gemini["value"]) == ("any", True, "", "25")
    assert not r_diff["disabled"] and not r_on["disabled"] and not r_pct["disabled"] and not r_gemini["disabled"]
    assert r_save["disabled"] and r_discard["disabled"] and r_reset["disabled"]


@needs_node
@pytest.mark.parametrize("from_saved", [False, True], ids=["from-defaults", "from-saved"])
def test_save_waits_for_reconciled_version_before_settling(tmp_path, from_saved):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    if from_saved:
        prev = _save(db, yml, "req-1", OVERRIDE, expect=None)
        first = _snapshot(db, log, yml)
        edits = [
            _set(_ctl("claude", "build"), value="40"),
            _set(_ctl("codex", "build"), value="35"),
            _set(_diff("claude"), value="easy"),
        ]
        updated = {
            **OVERRIDE,
            "claude": {"difficulty": "easy", "build": 40, "review": 50},
            "codex": {"difficulty": "any", "build": 35, "review": 50},
        }
        outcome = _save(db, yml, "req-save", updated, expect=prev.row)
        previous_label = "v1"
        expected_pct, expected_diff = "40", "easy"
    else:
        first = _snapshot(db, log, yml)
        edits = [
            _set(_ctl("claude", "build"), value="50"),
            _set(_ctl("codex", "build"), value="25"),
            _set(_ctl("cursor", "build", "on"), checked=False),
            _set(_ctl("claude", "review"), value="50"),
            _set(_ctl("codex", "review"), value="25"),
            _set(_ctl("cursor", "review", "on"), checked=False),
            _set(_ctl("gemini", "review"), value="25"),
        ]
        updated = {
            "claude": {"difficulty": "any", "build": 50, "review": 50},
            "codex": {"difficulty": "any", "build": 25, "review": 25},
            "cursor": {"difficulty": "any"},
            "gemini": {"difficulty": "hard", "build": 25, "review": 25},
        }
        outcome = _save(db, yml, "req-save", updated, expect=None)
        previous_label = "defaults"
        expected_pct, expected_diff = "50", "any"
    assert outcome.result == "applied"
    row = _result_row("req-save", op="save", result="applied", previous=previous_label, new=f"v{outcome.row}")
    stale = _with_results(first, row, at=POLLED_AT + 5)
    reconciled = _with_results(_snapshot(db, log, yml, at=POLLED_AT + 10), row, at=POLLED_AT + 10)
    out = _drive(
        tmp_path,
        first,
        [
            *edits,
            ["click", SAVE],
            ["settle", None],
            ["poll", stale],
            ["read", OUT],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
            ["read", _diff("claude")],
            ["read", _ctl("claude", "build", "on")],
            ["read", _ctl("claude", "build")],
            ["poll", reconciled],
            ["read", OUT],
            ["read", SAVE],
            ["read", DISCARD],
            ["read", RESET],
            ["read", _diff("claude")],
            ["read", _ctl("claude", "build", "on")],
            ["read", _ctl("claude", "build")],
        ],
        replies=[{"status": 202, "body": {"id": "req-save"}}],
    )
    (
        s_out, s_save, s_discard, s_reset, s_diff, s_on, s_pct,
        r_out, r_save, r_discard, r_reset, r_diff, r_on, r_pct,
    ) = _reads(out)
    assert (s_out["cls"], s_out["text"]) == ("re-out ok", "queued (applies within ~2 min)")
    assert s_save["disabled"] and s_discard["disabled"] and s_reset["disabled"]
    assert s_diff["disabled"] and s_on["disabled"] and s_pct["disabled"]
    assert (s_diff["value"], s_pct["value"]) == (expected_diff, expected_pct)
    assert (r_out["cls"], r_out["text"]) == ("re-out ok", f"applied: saved version {outcome.row}")
    assert r_save["disabled"] and r_discard["disabled"] and not r_reset["disabled"]
    assert not r_diff["disabled"] and not r_on["disabled"] and not r_pct["disabled"]
    assert (r_diff["value"], r_pct["value"]) == (expected_diff, expected_pct)


@needs_node
def test_save_reconciles_when_followed_by_a_reset_to_defaults(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    v1 = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    updated = {**OVERRIDE, "claude": {"difficulty": "easy", "build": 50, "review": 50}}
    v2 = _save(db, yml, "req-save-2", updated, expect=v1.row, now=NOW - 200)
    other_reset = _reset(db, yml, "req-other-reset", expect=v2.row, actor="sam", now=NOW - 100)
    assert v2.result == "applied" and other_reset.result == "applied"
    row = _result_row("req-save-2", op="save", result="applied", previous="v1", new=f"v{v2.row}")
    stale = _with_results(first, row, at=POLLED_AT + 5)
    after_reset = _with_results(_snapshot(db, log, yml, at=POLLED_AT + 10), row, at=POLLED_AT + 10)
    assert after_reset["routing_editor"]["version"] is None
    out = _drive(
        tmp_path,
        first,
        [
            _set(_diff("claude"), value="easy"),
            ["click", SAVE],
            ["settle", None],
            ["poll", stale],
            ["read", OUT],
            ["read", _diff("claude")],
            ["poll", after_reset],
            ["read", OUT],
            ["read", _diff("claude")],
            ["read", _ctl("claude", "build")],
            ["read", SAVE],
            ["read", RESET],
        ],
        replies=[{"status": 202, "body": {"id": "req-save-2"}}],
    )
    s_out, s_diff, r_out, r_diff, r_pct, r_save, r_reset = _reads(out)
    assert (s_out["cls"], s_out["text"]) == ("re-out ok", "queued (applies within ~2 min)")
    assert s_diff["disabled"] is True and s_diff["value"] == "easy"
    assert (r_out["cls"], r_out["text"]) == ("re-out ok", f"applied: saved version {v2.row}")
    assert (r_diff["value"], r_diff["disabled"], r_pct["value"], r_pct["disabled"]) == ("any", False, "", False)
    assert r_save["disabled"] and r_reset["disabled"]


@needs_node
def test_immediate_202_with_stale_latest_waits_for_reconciliation(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    v1 = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    updated = {**OVERRIDE, "claude": {"difficulty": "easy", "build": 50, "review": 50}}
    v2 = _save(db, yml, "req-save-2", updated, expect=v1.row)
    assert v2.result == "applied"
    stale_applied = _with_results(
        first,
        _result_row("req-save-2", op="save", result="applied", previous="v1", new=f"v{v2.row}"),
        at=POLLED_AT + 5,
    )
    reconciled = _snapshot(db, log, yml, at=POLLED_AT + 10)
    out = _drive(
        tmp_path,
        first,
        [
            _set(_diff("claude"), value="easy"),
            ["poll", stale_applied],
            ["click", SAVE],
            ["settle", None],
            ["read", OUT],
            ["read", _diff("claude")],
            ["read", SAVE],
            ["read", RESET],
            ["poll", reconciled],
            ["read", OUT],
            ["read", _diff("claude")],
            ["read", SAVE],
            ["read", RESET],
        ],
        replies=[{"status": 202, "body": {"id": "req-save-2"}}],
    )
    q_out, q_diff, q_save, q_reset, r_out, r_diff, r_save, r_reset = _reads(out)
    assert (q_out["cls"], q_out["text"]) == ("re-out ok", "queued (applies within ~2 min)")
    assert (q_diff["value"], q_diff["disabled"]) == ("easy", True)
    assert q_save["disabled"] and q_reset["disabled"]
    assert (r_out["cls"], r_out["text"]) == ("re-out ok", f"applied: saved version {v2.row}")
    assert (r_diff["value"], r_diff["disabled"]) == ("easy", False)
    assert r_save["disabled"] and not r_reset["disabled"]


@needs_node
@pytest.mark.parametrize("state", ["missing", "invalid"])
def test_refused_save_is_visible_when_routing_config_is_unavailable(tmp_path, state):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    if state == "missing":
        bad_path = tmp_path / "absent.yml"
    else:
        bad_path = tmp_path / "broken.yml"
        bad_path.write_text("budget: [not, a, budget]\n", encoding="utf-8")
    unavail_queued = _snapshot(db, log, bad_path, at=POLLED_AT + 5)
    refused_row = _result_row(
        "req-refused-cfg", op="save", result="refused", previous="v1", new=None,
        error="no-routing-config", target=None,
    )
    unavail_refused = _with_results(unavail_queued, refused_row, at=POLLED_AT + 10)
    back_ok = _with_results(_snapshot(db, log, yml, at=POLLED_AT + 15), refused_row, at=POLLED_AT + 15)
    out = _drive(
        tmp_path,
        first,
        [
            _set(_diff("claude"), value="easy"),
            ["click", SAVE],
            ["settle", None],
            ["poll", unavail_queued],
            ["read", OUT],
            ["exists", SAVE],
            ["exists", DISCARD],
            ["exists", RESET],
            ["poll", unavail_refused],
            ["read", OUT],
            ["exists", SAVE],
            ["exists", DISCARD],
            ["exists", RESET],
            ["poll", back_ok],
            ["read", OUT],
            ["read", _diff("claude")],
            ["read", SAVE],
            ["read", DISCARD],
        ],
        replies=[{"status": 202, "body": {"id": "req-refused-cfg"}}],
    )
    q_out, ref_out, ok_out, ok_diff, ok_save, ok_discard = _reads(out)
    assert _exists(out) == [False, False, False, False, False, False]
    assert q_out["connected"] and (q_out["cls"], q_out["text"]) == ("re-out ok", "queued (applies within ~2 min)")
    assert ref_out["connected"] and (ref_out["cls"], ref_out["text"]) == (
        "re-out bad", "refused: config/routing.yml could not be loaded",
    )
    assert ok_out["connected"] and (ok_out["cls"], ok_out["text"]) == (
        "re-out bad", "refused: config/routing.yml could not be loaded",
    )
    assert out["html"]["routing-editor"].count('class="re-out') == 1
    assert (ok_diff["value"], ok_diff["disabled"]) == ("easy", False)
    assert not ok_save["disabled"] and not ok_discard["disabled"]


@needs_node
def test_refused_reset_is_visible_when_routing_config_becomes_missing(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    missing = _snapshot(db, log, tmp_path / "absent.yml", at=POLLED_AT + 5)
    back_ok = _snapshot(db, log, yml, at=POLLED_AT + 10)
    missing_refused = _with_results(
        missing,
        _result_row(
            "req-reset-missing", op="reset", result="refused", previous="v1", new=None,
            error="no-routing-config", target=None,
        ),
        at=POLLED_AT + 15,
    )
    out = _drive(
        tmp_path,
        first,
        [
            ["click", RESET],
            ["exists", CONFIRM_BOX],
            ["poll", missing],
            ["poll", back_ok],
            ["exists", CONFIRM_BOX],
            ["read", RESET],
            ["click", RESET],
            ["click", CONFIRM_RESET],
            ["settle", None],
            ["poll", missing_refused],
            ["read", OUT],
            ["exists", SAVE],
            ["exists", RESET],
        ],
        replies=[{"status": 202, "body": {"id": "req-reset-missing"}}],
    )
    assert _exists(out) == [True, False, False, False]
    reset_after_return, ref_out = _reads(out)
    assert reset_after_return["disabled"] is False
    assert ref_out["connected"] and (ref_out["cls"], ref_out["text"]) == (
        "re-out bad", "refused: config/routing.yml could not be loaded",
    )


@needs_node
@pytest.mark.parametrize("case", ["missing", "invalid"])
def test_signed_in_initial_unavailable_config_renders_no_form(tmp_path, case):
    out = _drive(tmp_path, CASES[case](tmp_path / "db"), [["exists", {"cls": "re-form"}], ["exists", OUT]])
    assert _exists(out) == [False, False]
    html = out["html"]["routing-editor"]
    assert 'class="re-form"' not in html
    assert not re.search(r"<(button|input|select)\b", html)


@needs_node
@pytest.mark.parametrize("outcome", ["applied", "refused", "http_error"])
def test_save_disables_editable_inputs_while_in_flight_without_clearing_shares(tmp_path, outcome):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    v1 = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    controls = [
        _diff("claude"),
        _ctl("claude", "build", "on"),
        _ctl("claude", "build"),
        _ctl("cursor", "build", "on"),
        _ctl("cursor", "build"),
    ]
    read_controls = [["read", spec] for spec in controls]
    actions = [
        _set(_ctl("claude", "build"), value="40"),
        _set(_ctl("codex", "build"), value="35"),
        _set(_diff("claude"), value="easy"),
        ["click", SAVE],
        ["read", OUT],
        *read_controls,
        ["read", _total_of("build")],
        ["settle", None],
    ]
    if outcome == "http_error":
        replies = [{"status": 409, "body": {"error": "changed"}}]
        actions += [["read", OUT], *read_controls, ["read", SAVE], ["read", DISCARD]]
    else:
        replies = [{"status": 202, "body": {"id": "req-save-2"}}]
        pending = _with_results(
            first,
            _result_row("req-save-2", op="save", result="pending", previous="v1", new=None),
            at=POLLED_AT + 5,
        )
        if outcome == "applied":
            updated = {
                **OVERRIDE,
                "claude": {"difficulty": "easy", "build": 40, "review": 50},
                "codex": {"difficulty": "any", "build": 35, "review": 50},
            }
            v2 = _save(db, yml, "req-save-2", updated, expect=v1.row)
            assert v2.result == "applied"
            final = _with_results(
                _snapshot(db, log, yml, at=POLLED_AT + 10),
                _result_row("req-save-2", op="save", result="applied", previous="v1", new=f"v{v2.row}"),
                at=POLLED_AT + 10,
            )
        else:
            final = _with_results(
                first,
                _result_row(
                    "req-save-2", op="save", result="refused", previous="v1", new=None,
                    error="no-cross-family-reviewer",
                ),
                at=POLLED_AT + 10,
            )
        actions += [
            *read_controls,
            ["read", _total_of("build")],
            ["poll", pending],
            *read_controls,
            ["poll", final],
            ["read", OUT],
            *read_controls,
            ["read", SAVE],
            ["read", DISCARD],
        ]
    out = _drive(tmp_path, first, actions, replies=replies)
    reads = _reads(out)
    sending_out, s_diff, s_on, s_pct, s_cursor_on, s_cursor_pct, s_total = reads[:7]
    assert sending_out["text"] == "sending…"
    assert all(r["disabled"] for r in (s_diff, s_on, s_pct, s_cursor_on, s_cursor_pct))
    assert (s_pct["value"], s_diff["value"], s_total["text"]) == ("40", "easy", "draft 100%")
    rest = reads[7:]
    if outcome != "http_error":
        q_diff, q_on, q_pct, q_cursor_on, q_cursor_pct, q_total = rest[:6]
        assert all(r["disabled"] for r in (q_diff, q_on, q_pct, q_cursor_on, q_cursor_pct))
        assert (q_pct["value"], q_total["text"]) == ("40", "draft 100%")
        p_diff, p_on, p_pct, p_cursor_on, p_cursor_pct = rest[6:11]
        assert all(r["disabled"] for r in (p_diff, p_on, p_pct, p_cursor_on, p_cursor_pct))
        assert p_pct["value"] == "40"
        rest = rest[11:]
    end_out, e_diff, e_on, e_pct, e_cursor_on, e_cursor_pct, e_save, e_discard = rest
    assert not e_diff["disabled"] and not e_on["disabled"] and not e_pct["disabled"] and not e_cursor_on["disabled"]
    assert e_cursor_pct["disabled"] is True
    assert (e_pct["value"], e_diff["value"]) == ("40", "easy")
    if outcome == "applied":
        assert (end_out["cls"], end_out["text"]) == ("re-out ok", "applied: saved version 2")
        assert e_save["disabled"] and e_discard["disabled"]
    else:
        assert end_out["cls"] == "re-out bad"
        assert not e_save["disabled"] and not e_discard["disabled"]


@needs_node
def test_reset_disables_editable_inputs_until_reconciled(tmp_path):
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    saved = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    row = _result_row("req-reset-1", op="reset", result="applied", previous="v1", new="defaults")
    stale = _with_results(first, row, at=POLLED_AT + 5)
    assert _reset(db, yml, "req-reset-1", expect=saved.row).result == "applied"
    reconciled = _with_results(_snapshot(db, log, yml, at=POLLED_AT + 10), row, at=POLLED_AT + 10)
    controls = [
        _diff("claude"),
        _ctl("claude", "build", "on"),
        _ctl("claude", "build"),
        _ctl("cursor", "build", "on"),
        _ctl("cursor", "build"),
    ]
    read_controls = [["read", spec] for spec in controls]
    out = _drive(
        tmp_path,
        first,
        [
            ["click", RESET],
            ["click", CONFIRM_RESET],
            ["read", OUT],
            *read_controls,
            ["settle", None],
            *read_controls,
            ["poll", stale],
            *read_controls,
            ["poll", reconciled],
            ["read", OUT],
            ["read", _diff("claude")],
            ["read", _ctl("claude", "build", "on")],
            ["read", _ctl("claude", "build")],
            ["read", _ctl("gemini", "build", "on")],
            ["read", _ctl("gemini", "build")],
        ],
        replies=[{"status": 202, "body": {"id": "req-reset-1"}}],
    )
    reads = _reads(out)
    assert reads[0]["text"] == "sending…"
    for offset in (1, 6, 11):
        group = reads[offset:offset + 5]
        assert all(r["disabled"] for r in group)
        assert group[2]["value"] == "50"
    end_out, r_diff, r_on, r_pct, r_gem_on, r_gem_pct = reads[16:]
    assert (end_out["cls"], end_out["text"]) == ("re-out ok", "applied: tracked defaults")
    assert all(not r["disabled"] for r in (r_diff, r_on, r_pct, r_gem_on, r_gem_pct))
    assert (r_pct["value"], r_gem_pct["value"]) == ("", "25")


@needs_node
def test_no_secret_or_csrf_token_reaches_the_panel_or_posted_bodies(tmp_path):
    session = {"signed_in": True, "login": "maxharris1", "csrf": TOKEN}
    db, log = seeded(tmp_path / "db")
    yml = _yml(tmp_path)
    v1 = _save(db, yml, "req-1", OVERRIDE, expect=None)
    first = _snapshot(db, log, yml)
    updated = {**OVERRIDE, "claude": {"difficulty": "easy", "build": 50, "review": 50}}
    v2 = _save(db, yml, "req-s", updated, expect=v1.row)
    assert v2.result == "applied"
    after_save = _with_results(
        _snapshot(db, log, yml, at=POLLED_AT + 5),
        _result_row("req-s", op="save", result="applied", previous="v1", new=f"v{v2.row}"),
        at=POLLED_AT + 5,
    )
    out = _drive(
        tmp_path,
        first,
        [
            _set(_diff("claude"), value="easy"),
            ["click", SAVE],
            ["settle", None],
            ["poll", after_save],
            ["click", RESET],
            ["click", CONFIRM_RESET],
            ["settle", None],
        ],
        session=session,
        replies=[
            {"status": 202, "body": {"id": "req-s"}},
            {"status": 202, "body": {"id": "req-r"}},
        ],
    )
    save_post, reset_post = _posts(out)
    assert set(save_post["body"]) == {"target", "op", "expect", "value"}
    assert set(reset_post["body"]) == {"target", "op", "expect"}
    assert save_post["csrf"] == TOKEN and reset_post["csrf"] == TOKEN
    for leaked in (out["html"]["routing-editor"], json.dumps(save_post["body"]), json.dumps(reset_post["body"])):
        assert TOKEN not in leaked and TOKEN[4:] not in leaked


@needs_node
def test_the_compute_age_counts_up_in_the_script(tmp_path):
    snapshot = CASES["live"](tmp_path / "db")
    assert '<span class="when">computed 1m 03s ago</span>' in _panel(tmp_path, snapshot, "server")
    later = _run_page(tmp_path, snapshot, "health", ["routing-editor"], actions=[["advance", 5]])
    assert '<span class="when">computed 1m 08s ago</span>' in later["html"]["routing-editor"]


@needs_node
def test_a_poll_redraws_a_missing_live_row_as_the_live_block(tmp_path):
    db, log = seeded(tmp_path / "db")
    first = _snapshot(db, log)
    _store_live(db, shares=BOTH_ROLES, **ONE_MINUTE)
    second = _snapshot(db, log, at=POLLED_AT + 5)
    actions = [["grab", "routing-editor"], ["poll", second], ["grab", "routing-editor"]]
    out = run_harness(tmp_path, _grab_harness(), page_script(first.get("statechart")), first, "health",
                      ["routing-editor"], actions)
    before, after = (step["grab"] for step in out["steps"] if "grab" in step)
    assert before == _panel(tmp_path, first, "server")
    assert after == _panel(tmp_path, second, "server") != before
    assert MISSING_BLOCK in before and MISSING_BLOCK not in after
    assert '<table class="re-live-table">' in after
