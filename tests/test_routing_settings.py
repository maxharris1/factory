from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import get_args

import pytest

from lib import harness_report, routing_settings
from lib.role_router import (
    ROLE_SLOTS,
    BuildShare,
    Candidate,
    HarnessShares,
    ReviewShare,
    RoutingConfig,
    ShareTable,
    central_pool,
    central_routing,
    defaults_table,
    role_matrix,
)
from lib.routing_settings import (
    ACTIONS,
    DIFFICULTIES,
    REASONS,
    ROLES,
    Action,
    HarnessRow,
    HarnessSetting,
    Outcome,
    OverrideRefused,
    Seat,
    change,
    editable_harnesses,
    ensure_table,
    label,
    live_table,
    mix,
    observed,
    parse_override,
    recorded_outcome,
    refresh_observed,
)
from tests.test_harness_report import Db, _seed_claude_codex_and_gemini

SHIPPED = central_routing()


def _rows(config: RoutingConfig) -> dict[str, HarnessRow]:
    return {row.harness: row for row in editable_harnesses(config)}


def test_roles_are_the_draw_roles():
    assert ROLES == ("build", "review", "plan", "orchestrate", "qa")


def test_shipped_table_lists_every_harness_with_its_models():
    assert SHIPPED is not None and SHIPPED.budget == "medium"
    assert editable_harnesses(SHIPPED) == (
        HarnessRow(
            "claude",
            Seat("claude-opus-5-6", "anthropic"),
            Seat("claude-opus-5-6", "anthropic"),
            Seat("claude-opus-5-6", "anthropic"),
            Seat("claude-opus-5-6", "anthropic"),
            Seat("claude-opus-5-6", "anthropic"),
        ),
        HarnessRow(
            "codex",
            Seat("gpt-6.2-astra", "openai"),
            Seat("gpt-6.2-sol", "openai"),
            Seat("gpt-6.2-astra", "openai"),
            Seat("gpt-6.2-astra", "openai"),
            Seat("gpt-6.2-astra", "openai"),
        ),
        HarnessRow("cursor", Seat("grok-4.7-xhigh", "xai"), Seat("grok-4.7-xhigh", "xai")),
        HarnessRow(
            "gemini",
            Seat("gemini-4-neon", "google"),
            Seat("gemini-4-neon", "google"),
            Seat("gemini-4-neon", "google"),
            Seat("gemini-4-neon", "google"),
            Seat("gemini-4-neon", "google"),
        ),
    )


def test_small_tier_drops_cursor_and_uses_the_tier_models():
    assert editable_harnesses(replace(SHIPPED, budget="small")) == (
        HarnessRow(
            "claude",
            Seat("claude-sonnet-5-6", "anthropic"),
            Seat("claude-sonnet-5-6", "anthropic"),
            Seat("claude-opus-5-6", "anthropic"),
            Seat("claude-opus-5-6", "anthropic"),
            Seat("claude-opus-5-6", "anthropic"),
        ),
        HarnessRow(
            "codex",
            Seat("gpt-6-luna", "openai"),
            Seat("gpt-6-luna", "openai"),
            Seat("gpt-6.2-astra", "openai"),
            Seat("gpt-6.2-astra", "openai"),
            Seat("gpt-6.2-astra", "openai"),
        ),
        HarnessRow(
            "gemini",
            Seat("gemini-4-neon", "google"),
            Seat("gemini-4-neon", "google"),
            Seat("gemini-4-neon", "google"),
            Seat("gemini-4-neon", "google"),
            Seat("gemini-4-neon", "google"),
        ),
    )


def test_shipped_gemini_seats_never_name_the_crashing_flash_model():
    pools = [*SHIPPED.roles.values()]
    pools += [pool for tier in SHIPPED.budget_overrides.values() for pool in tier.values()]
    gemini = {c.model for pool in pools if pool != "inherit" for c in pool if c.harness == "gemini"}
    assert "gemini-3.8-flash" not in gemini
    assert [c.model for c in SHIPPED.roles["helper:fast"] if c.harness == "gemini"] == ["gemini-4-neon"]


def test_unlimited_tier_keeps_cursor_as_a_builder_only():
    cursor = _rows(replace(SHIPPED, budget="unlimited"))["cursor"]
    assert cursor == HarnessRow("cursor", Seat("grok-4.7-xhigh", "xai"), None)


def test_inherited_review_gives_no_review_seat():
    roles = MappingProxyType({**SHIPPED.roles, "review": "inherit"})
    rows = editable_harnesses(replace(SHIPPED, roles=roles))
    assert [row.harness for row in rows] == ["claude", "codex", "cursor", "gemini"]
    assert all(row.review is None for row in rows)


def test_build_seat_falls_through_to_a_typed_pool():
    config = RoutingConfig(
        budget="medium",
        roles=MappingProxyType({
            "build": (Candidate("claude", "claude-opus-5-5"),),
            "build:refactor": (Candidate("codex", "gpt-6.2-astra"),),
            "build:perf": (Candidate("codex", "gpt-6-luna"),),
        }),
    )
    assert editable_harnesses(config) == (
        HarnessRow("claude", Seat("claude-opus-5-5", "anthropic"), None),
        HarnessRow("codex", Seat("gpt-6.2-astra", "openai"), None),
    )


def test_central_pool_reads_the_active_tier():
    small = replace(SHIPPED, budget="small")
    assert central_pool(small, "build:feature") == small.budget_overrides["small"]["build"]
    assert central_pool(small, "plan") == SHIPPED.roles["plan"]
    assert central_pool(SHIPPED, "build:perf") == SHIPPED.roles["build:perf"]
    assert central_pool(SHIPPED, "review") == SHIPPED.roles["review"]


@pytest.mark.parametrize("roles", [{"review": "inherit"}, {}])
def test_central_pool_is_empty_for_an_inherited_or_absent_slot(roles):
    config = RoutingConfig(budget="medium", roles=MappingProxyType(roles))
    assert central_pool(config, "review") == ()


SPLIT = {
    "claude": {"difficulty": "hard", "build": 50, "review": 50},
    "codex": {"difficulty": "any", "build": 25, "review": 50},
    "gemini": {"difficulty": "easy", "build": 25, "review": 0},
}


def test_a_split_with_cursor_off_builds_the_table():
    table = parse_override(SPLIT, SHIPPED).table(version=3)
    assert table == ShareTable(
        build=(BuildShare("claude", 0.5, "hard"), BuildShare("codex", 0.25, "any"), BuildShare("gemini", 0.25, "easy")),
        review=(ReviewShare("claude", 0.5), ReviewShare("codex", 0.5), ReviewShare("gemini", 0.0)),
        build_off=frozenset({"cursor"}),
        review_off=frozenset({"cursor"}),
        version=3,
    )


def test_settings_give_each_harness_its_difficulty_and_percentages():
    value = {**SPLIT, "cursor": {"difficulty": "any"}, "claude": {"difficulty": "hard", "build": 50}}
    value["codex"] = {**SPLIT["codex"], "review": 100}
    assert parse_override(value, SHIPPED).settings == {
        "claude": HarnessSetting("hard", 50, None),
        "codex": HarnessSetting("any", 25, 100),
        "cursor": HarnessSetting("any", None, None),
        "gemini": HarnessSetting("easy", 25, 0),
    }


def test_key_order_does_not_change_the_table():
    reordered = {h: dict(reversed(SPLIT[h].items())) for h in reversed(SPLIT)}
    assert list(reordered) != list(SPLIT)
    assert parse_override(reordered, SHIPPED).table(version=1) == parse_override(SPLIT, SHIPPED).table(version=1)


def test_shipped_defaults_as_an_override_match_the_default_gemini_entries():
    value = {
        "claude": {"difficulty": "hard", "build": 75, "review": 0},
        "codex": {"difficulty": "hard", "build": 0, "review": 100},
        "cursor": {"difficulty": "hard", "build": 0, "review": 0},
        "gemini": {"difficulty": "hard", "build": 25},
    }
    table = parse_override(value, SHIPPED).table(version=1)
    defaults = defaults_table(SHIPPED)
    assert (table.build_off, table.review_off) == (frozenset(), frozenset({"gemini"}))
    assert [e for e in table.build if e.harness == "gemini"] == [e for e in defaults.build if e.harness == "gemini"]
    assert [e for e in table.review if e.harness == "gemini"] == [e for e in defaults.review if e.harness == "gemini"]


def test_reasons_and_difficulties_are_exposed_in_order():
    assert REASONS == (
        "bad-shape",
        "unknown-role",
        "unknown-difficulty",
        "bad-share",
        "unknown-harness",
        "empty-pool",
        "build-total",
        "review-total",
        "plan-total",
        "orchestrate-total",
        "qa-total",
        "no-cross-family-reviewer",
        "bad-model",
        "model-family-mismatch",
        "bad-effort",
        "bad-name",
        "duplicate-harness",
        "model-in-use",
    )
    assert DIFFICULTIES == ("hard", "any", "easy")


def _with(harness, **block):
    return {**SPLIT, harness: block}


REFUSALS = [
    ("bad-shape", ["claude"]),
    ("bad-shape", {1: {"difficulty": "any"}}),
    ("bad-shape", {"claude": [("difficulty", "any")]}),
    ("bad-shape", _with("claude", build=50, review=50)),
    ("bad-shape", {"claude": {"difficulty": "any", 1: 50}}),
    ("unknown-role", _with("claude", difficulty="hard", build=50, review=50, helper=10)),
    ("unknown-difficulty", _with("claude", difficulty="medium", build=50, review=50)),
    ("bad-share", _with("claude", difficulty="hard", build=True, review=50)),
    ("bad-share", _with("claude", difficulty="hard", build=50.0, review=50)),
    ("bad-share", _with("claude", difficulty="hard", build="50", review=50)),
    ("bad-share", _with("claude", difficulty="hard", build=None, review=50)),
    ("bad-share", _with("claude", difficulty="hard", build=101, review=50)),
    ("bad-share", _with("claude", difficulty="hard", build=-1, review=50)),
    ("unknown-harness", {**SPLIT, "grok": {"difficulty": "any", "build": 0}}),
    ("unknown-harness", {**SPLIT, "unknown-harness": {"difficulty": "any"}}),
    ("unknown-harness", {**SPLIT, "grok": {"difficulty": "easy"}}),
    ("build-total", _with("claude", difficulty="hard", build=40, review=50)),
    ("build-total", _with("claude", difficulty="hard", build=60, review=50)),
    ("review-total", _with("claude", difficulty="hard", build=50, review=40)),
]


@pytest.mark.parametrize(("reason", "value"), REFUSALS)
def test_a_refused_value_names_one_reason(reason, value):
    with pytest.raises(OverrideRefused) as refused:
        parse_override(value, SHIPPED)
    assert isinstance(refused.value, ValueError)
    assert refused.value.reason == reason
    assert str(refused.value) == reason
    assert refused.value.args == (reason,)


def test_a_review_share_for_cursor_is_refused_when_unlimited():
    value = {**SPLIT, "cursor": {"difficulty": "any", "review": 0}}
    parse_override(value, SHIPPED)
    with pytest.raises(OverrideRefused) as refused:
        parse_override(value, replace(SHIPPED, budget="unlimited"))
    assert refused.value.reason == "unknown-harness"


def test_a_block_with_no_role_key_is_accepted_for_an_unlisted_harness():
    override = parse_override({**SPLIT, "cursor": {"difficulty": "easy"}}, replace(SHIPPED, budget="small"))
    assert override.settings["cursor"] == HarnessSetting("easy", None, None)
    assert "cursor" not in override.build_off | override.review_off


NEIGHBOURS = [
    ({"difficulty": "any", 1: 0}, {"difficulty": "any", "helper": 0}, "bad-shape"),
    ({"difficulty": "any", "helper": 0}, {"difficulty": "nope"}, "unknown-role"),
    ({"difficulty": "nope"}, {"difficulty": "any", "build": 500}, "unknown-difficulty"),
    ({"difficulty": "any", "build": 500}, {"difficulty": "any", "build": 0}, "bad-share"),
]


@pytest.mark.parametrize(("early", "late", "reason"), NEIGHBOURS)
def test_the_earlier_rule_wins_in_either_key_order(early, late, reason):
    rest = {h: b for h, b in SPLIT.items() if h != "claude"}
    pairs = [("claude", early), ("grok", late)]
    values = [{**dict(order), **rest} for order in (pairs, pairs[::-1])]
    assert [list(value)[:2] for value in values] == [["claude", "grok"], ["grok", "claude"]]
    for value in values:
        with pytest.raises(OverrideRefused) as refused:
            parse_override(value, SHIPPED)
        assert refused.value.reason == reason


def test_the_earlier_total_wins_in_either_key_order():
    for value in (
        {"claude": {"difficulty": "any", "build": 10}, "codex": {"difficulty": "any", "review": 10}},
        {"codex": {"difficulty": "any", "review": 10}, "claude": {"difficulty": "any", "build": 10}},
    ):
        with pytest.raises(OverrideRefused) as refused:
            parse_override(value, SHIPPED)
        assert refused.value.reason == "build-total"


def test_an_inherited_review_accepts_a_build_only_value():
    roles = MappingProxyType({**SHIPPED.roles, "review": "inherit"})
    value = {h: {"difficulty": b["difficulty"], "build": b["build"]} for h, b in SPLIT.items()}
    table = parse_override(value, replace(SHIPPED, roles=roles)).table(version=2)
    assert table.review == () and table.review_off == frozenset()
    assert table.build_off == frozenset({"cursor"})


class _ExplodingItems(dict):
    def items(self):
        raise RuntimeError("boom")

    def __iter__(self):
        raise RuntimeError("boom")

    def keys(self):
        raise RuntimeError("boom")


HOSTILE = [
    None,
    ["claude"],
    "claude",
    42,
    {("claude",): {"difficulty": "any"}},
    {"claude": {"difficulty": ["hard"]}},
    {"claude": {"difficulty": {"hard": 1}}},
    _with("claude", difficulty="hard", build=float("nan"), review=50),
    _with("claude", difficulty="hard", build=10**400, review=50),
    _ExplodingItems(SPLIT),
    {"claude": _ExplodingItems(difficulty="any")},
]


@pytest.mark.parametrize("value", HOSTILE)
def test_hostile_values_raise_only_a_refusal(value):
    with pytest.raises(OverrideRefused) as refused:
        parse_override(value, SHIPPED)
    assert type(refused.value) is OverrideRefused
    assert refused.value.reason in REASONS


MARK = "MARKER-7f3a"


@pytest.mark.parametrize(
    "value",
    [
        {MARK: {"difficulty": "any", "build": 10}},
        _with("claude", difficulty="hard", build=50, review=50, **{MARK: 1}),
        _with("claude", difficulty=MARK, build=50, review=50),
        _with("claude", difficulty="hard", build=MARK, review=50),
        _ExplodingItems({MARK: MARK}),
    ],
)
def test_a_refusal_carries_no_part_of_the_value(value):
    with pytest.raises(OverrideRefused) as refused:
        parse_override(value, SHIPPED)
    error = refused.value
    assert MARK not in str(error) and MARK not in repr(error) and MARK not in repr(error.args)
    assert error.__cause__ is None and error.__context__ is None


def _block(difficulty="any", **shares):
    return {"difficulty": difficulty, **shares}


STRANDING = [
    ("cursor-only-builder", {"cursor": _block(build=100), "claude": _block(review=100)}),
    ("no-review-key", {h: _block(b["difficulty"], build=b["build"]) for h, b in SPLIT.items()}),
    ("empty-mapping", {}),
]


@pytest.mark.parametrize("value", [v for _, v in STRANDING], ids=[i for i, _ in STRANDING])
def test_a_value_that_leaves_a_pool_with_nobody_on_is_refused(value):
    with pytest.raises(OverrideRefused) as refused:
        parse_override(value, SHIPPED)
    assert refused.value.reason == "empty-pool"


def test_empty_pool_comes_after_unknown_harness_and_before_the_totals():
    with pytest.raises(OverrideRefused) as refused:
        parse_override({"grok": _block(build=100)}, SHIPPED)
    assert refused.value.reason == "unknown-harness"
    with pytest.raises(OverrideRefused) as refused:
        parse_override({"claude": _block(build=10)}, SHIPPED)
    assert refused.value.reason == "empty-pool"


def test_a_pool_the_table_does_not_fill_is_not_checked():
    config = RoutingConfig(
        budget="medium",
        roles=MappingProxyType({
            "build": (Candidate("cursor", "claude-opus-4-6"),),
            "build:feature": "inherit",
            "review": (Candidate("codex", "gpt-6.2-sol"),),
        }),
    )
    parse_override({"cursor": _block(build=100), "codex": _block(review=100)}, config)


CROSS_FAMILY_REFUSED = [
    ("claude-reviews-claude", {"claude": _block(build=100, review=100)}),
    ("cursor-reviews-cursor", {"cursor": _block(build=100, review=100), "claude": _block(build=0)}),
]


@pytest.mark.parametrize("value", [v for _, v in CROSS_FAMILY_REFUSED], ids=[i for i, _ in CROSS_FAMILY_REFUSED])
def test_a_builder_with_no_reviewer_outside_its_family_is_refused(value):
    with pytest.raises(OverrideRefused) as refused:
        parse_override(value, SHIPPED)
    assert refused.value.reason == "no-cross-family-reviewer"


CROSS_FAMILY_ACCEPTED = [
    ("claude-reviews-cursor", {"cursor": _block(build=100), "claude": _block(build=0, review=100)}),
    ("gemini-on-at-zero", {"claude": _block(build=100), "gemini": _block(build=0, review=100)}),
]


@pytest.mark.parametrize("value", [v for _, v in CROSS_FAMILY_ACCEPTED], ids=[i for i, _ in CROSS_FAMILY_ACCEPTED])
def test_a_builder_with_a_reviewer_outside_its_family_is_accepted(value):
    parse_override(value, SHIPPED)


def test_cross_family_is_checked_last():
    with pytest.raises(OverrideRefused) as refused:
        parse_override({"claude": _block(build=100, review=90)}, SHIPPED)
    assert refused.value.reason == "review-total"


def test_an_inherited_review_skips_the_cross_family_check():
    roles = MappingProxyType({**SHIPPED.roles, "review": "inherit"})
    parse_override({"claude": _block(build=100)}, replace(SHIPPED, roles=roles))


@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:")
    try:
        yield connection
    finally:
        connection.close()


def _insert(
    connection: sqlite3.Connection,
    *,
    at: float = 100.0,
    actor: str = "max",
    action: str = "save",
    request_id: str = "req-1",
    result: str = "applied",
    error: str | None = None,
    previous: str = "defaults",
    new: object = None,
) -> int:
    if new is None:
        new = json.dumps(SPLIT) if result == "applied" else "refused"
    cursor = connection.execute(
        "INSERT INTO routing_audit (at, actor, action, request_id, result, error, previous, new) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (at, actor, action, request_id, result, error, previous, new),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def test_ensure_table_creates_routing_audit_with_expected_columns(db):
    ensure_table(db)
    assert db.execute("PRAGMA table_info(routing_audit)").fetchall() == [
        (0, "id", "INTEGER", 0, None, 1),
        (1, "at", "REAL", 1, None, 0),
        (2, "actor", "TEXT", 1, None, 0),
        (3, "action", "TEXT", 1, None, 0),
        (4, "request_id", "TEXT", 1, None, 0),
        (5, "result", "TEXT", 1, None, 0),
        (6, "error", "TEXT", 0, None, 0),
        (7, "previous", "TEXT", 1, None, 0),
        (8, "new", "TEXT", 1, None, 0),
    ]


def test_routing_audit_autoincrement_does_not_reuse_a_deleted_id(db):
    ensure_table(db)
    first = _insert(db, request_id="req-1")
    assert first == 1
    db.execute("DELETE FROM routing_audit WHERE id = ?", (first,))
    second = _insert(db, request_id="req-2")
    assert second == 2


def test_ensure_table_is_idempotent(db):
    ensure_table(db)
    _insert(db, request_id="req-1")
    schema_before = db.execute("SELECT sql FROM sqlite_master WHERE name = 'routing_audit'").fetchone()
    rows_before = db.execute("SELECT * FROM routing_audit").fetchall()
    ensure_table(db)
    assert db.execute("SELECT sql FROM sqlite_master WHERE name = 'routing_audit'").fetchone() == schema_before
    assert db.execute("SELECT * FROM routing_audit").fetchall() == rows_before


def test_routing_audit_refuses_duplicate_request_id(db):
    ensure_table(db)
    _insert(db, request_id="dup")
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db, request_id="dup")


AUDIT_REFUSED_INSERTS = [
    ("bad-action", {"action": "delete"}),
    ("bad-result", {"result": "pending"}),
    ("applied-with-error", {"result": "applied", "error": "bad-shape"}),
    ("refused-without-error", {"result": "refused", "error": None, "new": "refused"}),
    ("refused-with-non-refused-new", {"result": "refused", "error": "bad-shape", "new": "{}"}),
    ("applied-with-refused-new", {"result": "applied", "error": None, "new": "refused"}),
]


@pytest.mark.parametrize(
    "fields",
    [fields for _, fields in AUDIT_REFUSED_INSERTS],
    ids=[name for name, _ in AUDIT_REFUSED_INSERTS],
)
def test_routing_audit_refuses_invalid_rows(db, fields):
    ensure_table(db)
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db, **fields)


def test_live_table_reads_the_newest_applied_save_by_id(db):
    other = {
        "claude": {"difficulty": "any", "build": 100, "review": 0},
        "codex": {"difficulty": "any", "build": 0, "review": 100},
    }
    ensure_table(db)
    _insert(db, at=500.0, request_id="req-1", new=json.dumps(other))
    live_id = _insert(db, at=100.0, request_id="req-2", new=json.dumps(SPLIT))
    _insert(db, at=900.0, request_id="req-3", result="refused", error="bad-shape")
    assert live_table(db, SHIPPED) == parse_override(SPLIT, SHIPPED).table(version=live_id)


def test_live_table_returns_defaults_when_newest_applied_row_is_a_reset(db):
    ensure_table(db)
    _insert(db, request_id="req-1", new=json.dumps(SPLIT))
    _insert(db, request_id="req-2", action="reset", previous=json.dumps(SPLIT), new="defaults")
    assert live_table(db, SHIPPED) == defaults_table(SHIPPED)


def test_live_table_returns_defaults_when_table_has_no_applied_row(db):
    ensure_table(db)
    assert live_table(db, SHIPPED) == defaults_table(SHIPPED)
    _insert(db, request_id="req-1", result="refused", error="bad-shape")
    assert live_table(db, SHIPPED) == defaults_table(SHIPPED)


def test_mix_is_the_defaults_never_saved_without_the_table(db):
    assert mix(db) == {"name": None, "version": None, "saved_at": None}


def test_a_refused_change_does_not_start_a_mix(db):
    ensure_table(db)
    _insert(db, request_id="req-1", result="refused", error="bad-shape")
    assert mix(db) == {"name": None, "version": None, "saved_at": None}


def test_mix_is_the_newest_applied_save_and_when_it_was_saved(db):
    ensure_table(db)
    _insert(db, at=100.0, request_id="req-1")
    live_id = _insert(db, at=200.0, request_id="req-2")
    _insert(db, at=300.0, request_id="req-3", result="refused", error="bad-shape")
    assert mix(db) == {"name": None, "version": live_id, "saved_at": 200.0}


def test_after_a_reset_the_defaults_mix_starts_at_the_reset(db):
    ensure_table(db)
    _insert(db, at=100.0, request_id="req-1")
    _insert(db, at=200.0, request_id="req-2", action="reset", previous=json.dumps(SPLIT), new="defaults")
    assert mix(db) == {"name": None, "version": None, "saved_at": 200.0}


def test_live_table_returns_defaults_without_creating_tables_when_table_is_missing(db):
    assert live_table(db, SHIPPED) == defaults_table(SHIPPED)
    assert db.execute("SELECT name FROM sqlite_master").fetchall() == []


def test_live_table_reads_on_a_read_only_connection_inside_a_transaction(tmp_path):
    db_path = tmp_path / "orch.db"
    writer = sqlite3.connect(db_path)
    try:
        ensure_table(writer)
        live_id = _insert(writer, request_id="req-1", new=json.dumps(SPLIT))
        writer.commit()
    finally:
        writer.close()

    reader = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, isolation_level=None)
    try:
        reader.execute("PRAGMA query_only = ON")
        reader.execute("BEGIN")
        assert reader.in_transaction
        assert live_table(reader, SHIPPED) == parse_override(SPLIT, SHIPPED).table(version=live_id)
        assert reader.in_transaction
    finally:
        reader.close()


def test_live_table_returns_defaults_for_a_non_sqlite_file(tmp_path):
    bad_path = tmp_path / "corrupt.db"
    bad_path.write_bytes(b"not a sqlite database\x00\xff")
    conn = sqlite3.connect(bad_path)
    try:
        assert live_table(conn, SHIPPED) == defaults_table(SHIPPED)
    finally:
        conn.close()


MALFORMED_NEW = [
    ("cut-off-json", '{"claude":'),
    ("json-string", '"hello"'),
    ("unknown-role", '{"claude":{"difficulty":"any","build":100,"helper":10}}'),
    ("unknown-difficulty", '{"claude":{"difficulty":"medium","build":100}}'),
    ("bad-share", '{"claude":{"difficulty":"any","build":101}}'),
    ("number", 42),
    ("raw-blob", b"\x80\x81"),
    ("utf8-json-blob", json.dumps(SPLIT).encode()),
]


@pytest.mark.parametrize("bad_new", [v for _, v in MALFORMED_NEW], ids=[k for k, _ in MALFORMED_NEW])
def test_live_table_returns_defaults_when_newest_applied_new_is_malformed(db, bad_new):
    ensure_table(db)
    _insert(db, request_id="req-1", new=json.dumps(SPLIT))
    _insert(db, request_id="req-2", new=bad_new)
    assert live_table(db, SHIPPED) == defaults_table(SHIPPED)


def test_live_table_keeps_cursor_entries_when_read_at_small_budget(db):
    with_cursor = {
        "claude": {"difficulty": "hard", "build": 40, "review": 40},
        "codex": {"difficulty": "any", "build": 20, "review": 40},
        "cursor": {"difficulty": "any", "build": 20, "review": 20},
        "gemini": {"difficulty": "easy", "build": 20, "review": 0},
    }
    ensure_table(db)
    live_id = _insert(db, request_id="req-1", new=json.dumps(with_cursor))
    table = live_table(db, replace(SHIPPED, budget="small"))
    assert table.version == live_id
    assert BuildShare("cursor", 0.2, "any") in table.build
    assert ReviewShare("cursor", 0.2) in table.review
    assert table.build_off == frozenset()
    assert table.review_off == frozenset()


def test_live_table_marks_cursor_off_when_omitted_at_shipped_budget(db):
    ensure_table(db)
    live_id = _insert(db, request_id="req-1", new=json.dumps(SPLIT))
    table = live_table(db, SHIPPED)
    assert table.version == live_id
    assert table.build_off == frozenset({"cursor"})
    assert table.review_off == frozenset({"cursor"})
    unlimited = live_table(db, replace(SHIPPED, budget="unlimited"))
    assert unlimited.version == live_id
    assert unlimited.build_off == frozenset({"cursor"})
    assert unlimited.review_off == frozenset()


REPO = Path(__file__).resolve().parents[1]
CANONICAL_SPLIT = (
    '{"claude":{"build":50,"difficulty":"hard","review":50},'
    '"codex":{"build":25,"difficulty":"any","review":50},'
    '"gemini":{"build":25,"difficulty":"easy","review":0}}'
)
OTHER = {
    "claude": {"difficulty": "any", "build": 100, "review": 0},
    "codex": {"difficulty": "any", "build": 0, "review": 100},
}
CANONICAL_OTHER = (
    '{"claude":{"build":100,"difficulty":"any","review":0},'
    '"codex":{"build":0,"difficulty":"any","review":100}}'
)
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def _save(db, request_id, value, *, expect, actor="max", approver="max", now=1000.0):
    return change(
        db,
        SHIPPED,
        request_id=request_id,
        actor=actor,
        approver=approver,
        action="save",
        expect=expect,
        value=value,
        now=now,
    )


def _reset(db, request_id, *, expect, actor="max", approver="max", now=1000.0):
    return change(
        db,
        SHIPPED,
        request_id=request_id,
        actor=actor,
        approver=approver,
        action="reset",
        expect=expect,
        now=now,
    )


def _audit(db):
    with sqlite3.connect(db) as connection:
        return connection.execute("SELECT * FROM routing_audit ORDER BY id").fetchall()


def _live_at(db):
    with sqlite3.connect(db) as connection:
        return live_table(connection, SHIPPED)


def test_two_saves_and_a_reset_append_three_applied_rows(tmp_path):
    db = tmp_path / "orch.db"
    assert not db.exists()
    first = _save(db, "req-1", SPLIT, expect=None, actor="max", now=1000.5)
    second = _save(db, "req-2", OTHER, expect=1, actor="Max", now=2000.0)
    reset = _reset(db, "req-3", expect=2, actor="max", now=3000.25)
    assert (first, second, reset) == (
        Outcome(1, "applied", None, None, 1, "max"),
        Outcome(2, "applied", None, 1, 2, "max"),
        Outcome(3, "applied", None, 2, None, "max"),
    )
    assert _audit(db) == [
        (1, 1000.5, "max", "save", "req-1", "applied", None, "defaults", CANONICAL_SPLIT),
        (2, 2000.0, "max", "save", "req-2", "applied", None, CANONICAL_SPLIT, CANONICAL_OTHER),
        (3, 3000.25, "max", "reset", "req-3", "applied", None, CANONICAL_OTHER, "defaults"),
    ]
    assert _live_at(db) == defaults_table(SHIPPED)


def test_a_change_runs_in_one_immediate_transaction(tmp_path, monkeypatch):
    db = tmp_path / "orch.db"
    _save(db, "req-1", SPLIT, expect=None)
    statements: list[str] = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced)
    _save(db, "req-2", OTHER, expect=1)
    words = [statement.strip().split()[0].upper() for statement in statements]
    assert statements[0] == "BEGIN IMMEDIATE"
    assert statements[-1] == "COMMIT"
    assert words.count("INSERT") == 1
    assert [w for w in words if w in {"BEGIN", "COMMIT", "ROLLBACK", "END", "SAVEPOINT", "RELEASE"}] == ["BEGIN", "COMMIT"]


def test_a_stored_value_is_the_canonical_json_of_the_parsed_override(tmp_path):
    db = tmp_path / "orch.db"
    reordered = {h: dict(reversed(SPLIT[h].items())) for h in reversed(SPLIT)}
    with_cursor = {**reordered, "cursor": {"difficulty": "easy"}}
    assert _save(db, "req-1", SPLIT, expect=None).result == "applied"
    assert _save(db, "req-2", reordered, expect=1).result == "applied"
    assert _save(db, "req-3", with_cursor, expect=2).result == "applied"
    refused = _save(db, "req-4", {**reordered, TOKEN: {"difficulty": "any"}}, expect=3)
    assert refused == Outcome(4, "refused", "unknown-harness", 3, 3, "max")
    rows = _audit(db)
    assert [row[8] for row in rows] == [
        CANONICAL_SPLIT,
        CANONICAL_SPLIT,
        CANONICAL_SPLIT.replace('"gemini"', '"cursor":{"difficulty":"easy"},"gemini"'),
        "refused",
    ]
    assert not any(TOKEN in str(cell) for row in rows for cell in row)


@pytest.mark.parametrize("action", ["save", "reset"])
@pytest.mark.parametrize("expect", [None, 2, True, "1"], ids=["none", "two", "true", "string"])
def test_a_stale_expect_is_refused_as_changed(tmp_path, action, expect):
    db = tmp_path / "orch.db"
    _save(db, "req-1", SPLIT, expect=None)
    value = {**SPLIT, TOKEN: {"difficulty": "any"}} if action == "save" else None
    outcome = change(
        db,
        SHIPPED,
        request_id="req-2",
        actor="max",
        approver="max",
        action=action,
        expect=expect,
        value=value,
        now=2000.0,
    )
    assert outcome == Outcome(2, "refused", "changed", 1, 1, "max")
    assert _live_at(db) == parse_override(SPLIT, SHIPPED).table(version=1)
    rows = _audit(db)
    assert rows[1] == (2, 2000.0, "max", action, "req-2", "refused", "changed", CANONICAL_SPLIT, "refused")
    assert not any(TOKEN in str(cell) for row in rows for cell in row)


def test_a_90_split_is_refused_and_its_value_is_not_stored(tmp_path):
    db = tmp_path / "orch.db"
    _save(db, "req-1", SPLIT, expect=None)
    ninety = {**SPLIT, "claude": {"difficulty": "hard", "build": 40, "review": 50}}
    outcome = _save(db, "req-2", ninety, expect=1, now=2000.0)
    assert outcome == Outcome(2, "refused", "build-total", 1, 1, "max")
    unknown = _save(db, "req-3", {**SPLIT, TOKEN: {"difficulty": "any"}}, expect=1, now=3000.0)
    assert unknown == Outcome(3, "refused", "unknown-harness", 1, 1, "max")
    assert _live_at(db) == parse_override(SPLIT, SHIPPED).table(version=1)
    rows = _audit(db)
    assert rows[1] == (2, 2000.0, "max", "save", "req-2", "refused", "build-total", CANONICAL_SPLIT, "refused")
    assert rows[2] == (3, 3000.0, "max", "save", "req-3", "refused", "unknown-harness", CANONICAL_SPLIT, "refused")
    assert not any(TOKEN in str(cell) for row in rows for cell in row)


def test_a_save_from_the_defaults_is_applied_over_a_malformed_newest_row(tmp_path):
    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as connection:
        ensure_table(connection)
        _insert(connection, request_id="req-1", new=json.dumps(SPLIT))
        _insert(connection, request_id="req-2", new='{"claude":')
    outcome = _save(db, "req-3", OTHER, expect=None)
    assert outcome == Outcome(3, "applied", None, None, 3, "max")
    assert _audit(db)[2][7:] == ("defaults", CANONICAL_OTHER)
    assert _live_at(db) == parse_override(OTHER, SHIPPED).table(version=3)


def test_a_replayed_request_writes_nothing_and_returns_the_first_outcome(tmp_path):
    db = tmp_path / "orch.db"
    applied = _save(db, "req-1", SPLIT, expect=None)
    refused = _save(db, "req-2", OTHER, expect=None)
    _save(db, "req-3", OTHER, expect=1)
    rows = _audit(db)
    assert (applied, refused) == (
        Outcome(1, "applied", None, None, 1, "max"),
        Outcome(2, "refused", "changed", 1, 1, "max"),
    )
    assert len(rows) == 3
    assert _save(db, "req-1", SPLIT, expect=None) == applied
    assert _save(db, "req-1", OTHER, expect=3) == applied
    assert _reset(db, "req-1", expect=3) == applied
    assert _save(db, "req-2", OTHER, expect=None) == refused
    assert _save(db, "req-2", OTHER, expect=3) == refused
    assert _audit(db) == rows


def test_tracked_routing_yml_is_byte_identical_after_a_save_and_a_reset(tmp_path):
    db = tmp_path / "orch.db"
    tracked = REPO / "config" / "routing.yml"
    before = hashlib.sha256(tracked.read_bytes()).hexdigest()
    _save(db, "req-1", SPLIT, expect=None)
    assert hashlib.sha256(tracked.read_bytes()).hexdigest() == before
    _reset(db, "req-2", expect=1)
    assert hashlib.sha256(tracked.read_bytes()).hexdigest() == before
    assert [row[5] for row in _audit(db)] == ["applied", "applied"]


UNAPPROVED = [
    ("other-login", "someone-else", "max"),
    ("claude-bot", "claude-bot", "max"),
    ("grok", "grok", "max"),
    ("bot-suffix", "max[bot]", "max"),
    ("upper-bot-suffix", "max[BOT]", "max"),
    ("bot-approver", "claude-bot", "claude-bot"),
]


@pytest.mark.parametrize("action", ["save", "reset"])
@pytest.mark.parametrize(
    ("actor", "approver"),
    [(actor, approver) for _, actor, approver in UNAPPROVED],
    ids=[name for name, _, _ in UNAPPROVED],
)
def test_a_change_by_anyone_but_the_approver_is_refused(tmp_path, action, actor, approver):
    db = tmp_path / "orch.db"
    _save(db, "req-1", SPLIT, expect=None)
    outcome = change(
        db,
        SHIPPED,
        request_id="req-2",
        actor=actor,
        approver=approver,
        action=action,
        expect=1,
        value=OTHER if action == "save" else None,
        now=2000.0,
    )
    assert outcome == Outcome(2, "refused", "not-approver", 1, 1, "(other)")
    assert _live_at(db) == parse_override(SPLIT, SHIPPED).table(version=1)
    assert _audit(db)[1] == (
        2,
        2000.0,
        "(other)",
        action,
        "req-2",
        "refused",
        "not-approver",
        CANONICAL_SPLIT,
        "refused",
    )


def test_change_requires_approver_as_a_keyword_argument(tmp_path):
    db = tmp_path / "orch.db"
    with pytest.raises(TypeError):
        change(db, SHIPPED, request_id="req-1", actor="max", action="reset", expect=None, now=1000.0)


def test_not_approver_precedes_stale_expect_and_invalid_value(tmp_path):
    db = tmp_path / "orch.db"
    _save(db, "req-1", SPLIT, expect=None)
    ninety = {**SPLIT, "claude": {"difficulty": "hard", "build": 40, "review": 50}}
    first = _save(db, "req-2", ninety, expect=None, actor="someone-else", now=2000.0)
    second = _save(db, "req-3", _ExplodingItems(SPLIT), expect=None, actor="claude-bot", now=3000.0)
    assert first == Outcome(2, "refused", "not-approver", 1, 1, "(other)")
    assert second == Outcome(3, "refused", "not-approver", 1, 1, "(other)")
    assert _live_at(db) == parse_override(SPLIT, SHIPPED).table(version=1)
    assert _audit(db)[1:] == [
        (2, 2000.0, "(other)", "save", "req-2", "refused", "not-approver", CANONICAL_SPLIT, "refused"),
        (3, 3000.0, "(other)", "save", "req-3", "refused", "not-approver", CANONICAL_SPLIT, "refused"),
    ]


def test_replayed_request_returns_stored_outcome_for_any_actor(tmp_path):
    db = tmp_path / "orch.db"
    applied = _save(db, "req-1", SPLIT, expect=None)
    refused = _save(db, "req-2", OTHER, expect=1, actor="someone-else", now=2000.0)
    assert applied == Outcome(1, "applied", None, None, 1, "max")
    assert refused == Outcome(2, "refused", "not-approver", 1, 1, "(other)")
    rows = _audit(db)
    assert len(rows) == 2
    assert _save(db, "req-2", OTHER, expect=1, actor="max", now=3000.0) == refused
    assert _save(db, "req-1", OTHER, expect=1, actor="someone-else", now=4000.0) == applied
    assert _reset(db, "req-1", expect=1, actor="claude-bot", now=5000.0) == applied
    assert _audit(db) == rows
    assert _live_at(db) == parse_override(SPLIT, SHIPPED).table(version=1)


def test_unapproved_call_never_leaks_tokens_into_routing_audit(tmp_path):
    db = tmp_path / "orch.db"
    _save(db, "req-1", SPLIT, expect=None)
    token_plain = TOKEN.replace("_", "")[:39]
    secrets = (TOKEN, token_plain)
    index = 2
    for secret in secrets:
        values = (
            {secret: {"difficulty": "any", "build": 100}},
            _with("claude", difficulty="hard", build=50, review=50, **{secret: 1}),
            _with("claude", difficulty=secret, build=50, review=50),
            _with("claude", difficulty="hard", build=secret, review=50),
        )
        for value in values:
            outcome = _save(db, f"req-{index}", value, expect=1, actor=secret, now=1000.0 + index)
            assert (outcome.actor, outcome.result, outcome.error) == ("(other)", "refused", "not-approver")
            index += 1
        outcome = _reset(db, f"req-{index}", expect=1, actor=secret, now=1000.0 + index)
        assert (outcome.actor, outcome.result, outcome.error) == ("(other)", "refused", "not-approver")
        index += 1
    rows = _audit(db)
    assert len(rows) == index - 1
    assert not any(secret in str(cell) for row in rows for cell in row for secret in secrets)


def test_actions_and_version_label():
    assert ACTIONS == ("save", "reset")
    assert ACTIONS == get_args(Action)
    assert label(None) == "defaults"
    assert label(1) == "v1"
    assert label(42) == "v42"


def test_recorded_outcome_reads_empty_db_without_creating_table(tmp_path):
    db = tmp_path / "orch.db"
    sqlite3.connect(db).close()
    assert recorded_outcome(db, "req-1") is None
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []


def test_recorded_outcome_returns_stored_outcomes_even_after_later_rows(tmp_path):
    db = tmp_path / "orch.db"
    applied = _save(db, "req-1", SPLIT, expect=None)
    refused_actor = _save(db, "req-2", OTHER, expect=1, actor="someone-else", now=2000.0)
    refused_split = _save(
        db,
        "req-3",
        {**SPLIT, "claude": {"difficulty": "hard", "build": 40, "review": 50}},
        expect=1,
        now=3000.0,
    )
    reset = _reset(db, "req-4", expect=1, now=4000.0)
    later = _save(db, "req-5", OTHER, expect=None, now=5000.0)

    assert recorded_outcome(db, "req-1") == applied
    assert recorded_outcome(db, "req-2") == refused_actor
    assert recorded_outcome(db, "req-3") == refused_split
    assert recorded_outcome(db, "req-4") == reset
    assert recorded_outcome(db, "req-5") == later
    assert recorded_outcome(db, "req-missing") is None


def test_recorded_outcome_raises_on_missing_db_without_creating_file(tmp_path):
    missing = tmp_path / "absent.db"
    with pytest.raises(sqlite3.OperationalError):
        recorded_outcome(missing, "req-1")
    assert not missing.exists()


WEEK = 7 * 86400
NOW = WEEK + 100.0
IDLE = {"tickets": 0, "risk_high": 0, "plan_first": 0, "overlap": 0, "rows": []}


def _row(harness, model, tickets, risk_high, plan_first):
    return {"harness": harness, "model": model, "tickets": tickets, "risk_high": risk_high, "plan_first": plan_first}


SEEDED = {
    "build": {"tickets": 3, "risk_high": 1, "plan_first": 2, "overlap": 0,
              "rows": [_row("codex", "gpt-5", 2, 0, 2), _row("gemini", "gemini-3", 1, 1, 0)]},
    "review": {"tickets": 3, "risk_high": 1, "plan_first": 2, "overlap": 0,
               "rows": [_row("claude", "claude-opus", 2, 0, 2), _row("codex", "gpt-5", 1, 1, 0)]},
}


def test_observed_reduces_the_claude_codex_and_gemini_jobs(tmp_path, monkeypatch):
    db = Db(tmp_path / "orch.db")
    _seed_claude_codex_and_gemini(db)
    calls = []
    report = harness_report.rows

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return report(*args, **kwargs)

    monkeypatch.setattr(harness_report, "rows", spy)

    assert observed(db.path, now=NOW) == SEEDED
    assert calls == [((db.path,), {"since": NOW - WEEK})]


def test_a_ticket_under_two_harnesses_counts_in_each_row_and_in_overlap(tmp_path):
    db = Db(tmp_path / "orch.db")
    db.job("t1-build", "1", "build", "codex", at=NOW, risk="high", model="gpt-5")
    db.job("t1-fix", "1", "fix", "claude", at=NOW, risk="high", model="claude-opus")

    assert observed(db.path, now=NOW) == {
        "build": {"tickets": 1, "risk_high": 1, "plan_first": 0, "overlap": 1,
                  "rows": [_row("claude", "claude-opus", 1, 1, 0), _row("codex", "gpt-5", 1, 1, 0)]},
        "review": IDLE,
    }


def test_a_ticket_under_two_risks_counts_once_in_its_row(tmp_path):
    db = Db(tmp_path / "orch.db")
    db.job("t1-build", "1", "build", "codex", at=NOW, risk="low", model="gpt-5")
    db.job("t1-fix", "1", "fix", "codex", at=NOW, risk="high", model="gpt-5")

    assert observed(db.path, now=NOW)["build"] == {
        "tickets": 1, "risk_high": 1, "plan_first": 0, "overlap": 0, "rows": [_row("codex", "gpt-5", 1, 1, 0)],
    }


def test_role_counts_are_distinct_tickets_when_one_ticket_spans_two_harnesses(tmp_path):
    db = Db(tmp_path / "orch.db")
    db.job("t1-plan", "1", "plan", "claude", at=NOW, risk="high")
    db.job("t1-build", "1", "build", "codex", at=NOW, risk="high", model="gpt-5")
    db.job("t1-fix", "1", "fix", "claude", at=NOW, risk="high", model="claude-opus")
    db.job("t2-build", "2", "build", "codex", at=NOW, risk="low", model="gpt-5")

    assert observed(db.path, now=NOW)["build"] == {
        "tickets": 2, "risk_high": 1, "plan_first": 1, "overlap": 1,
        "rows": [_row("claude", "claude-opus", 1, 1, 1), _row("codex", "gpt-5", 2, 1, 1)],
    }


def test_row_counts_are_distinct_tickets_when_another_harness_raises_the_role_count(tmp_path):
    db = Db(tmp_path / "orch.db")
    db.job("t1-build", "1", "build", "codex", at=NOW, risk="low", model="gpt-5")
    db.job("t1-fix", "1", "fix", "codex", at=NOW, risk="high", model="gpt-5")
    db.job("t2-build", "2", "build", "claude", at=NOW, risk="low", model="claude-opus")

    assert observed(db.path, now=NOW)["build"] == {
        "tickets": 2, "risk_high": 1, "plan_first": 0, "overlap": 0,
        "rows": [_row("claude", "claude-opus", 1, 0, 0), _row("codex", "gpt-5", 1, 1, 0)],
    }


def test_an_empty_window_and_a_build_only_window(tmp_path):
    empty = Db(tmp_path / "empty.db")
    assert observed(empty.path, now=NOW) == {"build": IDLE, "review": IDLE}

    built = Db(tmp_path / "built.db")
    built.job("old-build", "9", "build", "gemini", at=NOW - WEEK - 1, model="gemini-3")
    built.job("t1-build", "1", "build", "codex", at=NOW, risk="high", model="gpt-5")
    built.job("t2-build", "2", "build", "codex", at=NOW, model="gpt-5")
    built.job("t3-build", "3", "build", "codex", at=NOW)
    assert observed(built.path, now=NOW) == {
        "build": {"tickets": 3, "risk_high": 1, "plan_first": 0, "overlap": 0,
                  "rows": [_row("codex", None, 1, 0, 0), _row("codex", "gpt-5", 2, 1, 0)]},
        "review": IDLE,
    }


def _stored(db: Path) -> tuple:
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute("SELECT id, since, computed_at, shares FROM routing_live").fetchone()


def _store(db: Path, computed_at: object) -> None:
    with closing(sqlite3.connect(db)) as connection:
        connection.execute(
            "CREATE TABLE routing_live (id INTEGER PRIMARY KEY CHECK (id = 1), since REAL NOT NULL,"
            " computed_at REAL NOT NULL, shares TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO routing_live VALUES (1, 0, ?, '{}')", (computed_at,))
        connection.commit()


def _traced(monkeypatch) -> list[str]:
    statements: list[str] = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced)
    return statements


def _no_report(*args, **kwargs):
    raise AssertionError("the harness report must not run")


def test_the_refresh_reads_jobs_only_through_the_harness_report(tmp_path, monkeypatch):
    db = Db(tmp_path / "orch.db")
    _seed_claude_codex_and_gemini(db)
    captured = harness_report.rows(db.path, since=NOW - WEEK)
    with closing(sqlite3.connect(db.path)) as connection:
        connection.execute("DROP TABLE jobs")
    monkeypatch.setattr(harness_report, "rows", lambda *args, **kwargs: captured)
    statements = _traced(monkeypatch)

    assert refresh_observed(db.path, now=NOW) is True
    assert json.loads(_stored(db.path)[3]) == SEEDED
    assert statements and not any("jobs" in statement for statement in statements)


def test_a_fresh_row_returns_after_one_select(tmp_path, monkeypatch):
    db = Db(tmp_path / "orch.db")
    assert refresh_observed(db.path, now=NOW - 14 * 60) is True
    monkeypatch.setattr(harness_report, "rows", _no_report)
    statements = _traced(monkeypatch)

    assert refresh_observed(db.path, now=NOW) is False
    assert statements == ["SELECT computed_at FROM routing_live WHERE id = 1"]


def test_a_16_minute_old_row_is_recomputed(tmp_path):
    db = Db(tmp_path / "orch.db")
    assert refresh_observed(db.path, now=NOW - 16 * 60) is True
    _seed_claude_codex_and_gemini(db)

    assert refresh_observed(db.path, now=NOW) is True
    row_id, since, computed_at, shares = _stored(db.path)
    assert (row_id, since, computed_at, json.loads(shares)) == (1, NOW - WEEK, NOW, SEEDED)


@pytest.mark.parametrize(
    ("computed_at", "written"),
    [("not a stamp", True), (NOW + 60, True), ("1970-01-08T00:00:40", False)],
)
def test_an_unreadable_or_future_stamp_is_due_and_a_datetime_string_is_read(tmp_path, computed_at, written):
    db = Db(tmp_path / "orch.db")
    _store(db.path, computed_at)

    assert refresh_observed(db.path, now=NOW) is written
    assert (_stored(db.path)[2] == NOW) is written


def test_a_missing_db_file_is_not_created(tmp_path):
    missing = tmp_path / "absent.db"
    assert refresh_observed(missing, now=NOW) is False
    assert not missing.exists()


def _candidate(harness="codex", model="gpt-custom", effort="high"):
    return {"harness": harness, "model": model, "effort": effort}


PLAN = [_candidate(), _candidate("claude", "claude-opus-5-5", "medium")]
NAMED = {"shares": SPLIT, "pools": {"plan": PLAN, "qa": [_candidate(effort="low")]}, "name": "Night shift"}


def test_inherited_shares_follow_tracked_share_changes_after_a_save(tmp_path):
    db = tmp_path / "orch.db"
    value = {"shares": None, "pools": {"plan": PLAN}}
    assert _save(db, "overlay", value, expect=None).new == 1
    drifted = replace(SHIPPED, shares={"gemini": HarnessShares(build=0.15, review=0.3)})
    with closing(sqlite3.connect(db)) as conn:
        config, table = routing_settings.live_routing(conn, drifted)
        assert central_pool(config, "plan") == tuple(Candidate(**c) for c in PLAN)
        assert table.build == (BuildShare("gemini", 0.15, "hard"),)
        assert table.review == (ReviewShare("gemini", 0.3),)
        assert table.build_off == table.review_off == frozenset()
        assert table.version == 1


def test_inherited_shares_cannot_save_a_same_family_only_review_pool():
    with pytest.raises(OverrideRefused, match="^no-cross-family-reviewer$"):
        parse_override({"shares": None, "pools": {"review": [_candidate()]}}, SHIPPED)


def test_named_pool_round_trip_from_legacy_and_replay(tmp_path):
    db = tmp_path / "orch.db"
    with closing(sqlite3.connect(db)) as conn:
        ensure_table(conn)
        _insert(conn, new=CANONICAL_SPLIT, request_id="legacy")
        conn.commit()
        assert mix(conn) == {"version": 1, "name": None, "saved_at": 100.0}
        assert live_table(conn, SHIPPED) == parse_override(SPLIT, SHIPPED).table(version=1)

    parsed = parse_override(NAMED, SHIPPED)
    assert parsed.name == "Night shift"
    assert parsed.pools == {
        "plan": (Candidate("codex", "gpt-custom", "high"), Candidate("claude", "claude-opus-5-5", "medium")),
        "qa": (Candidate("codex", "gpt-custom", "low"),),
    }
    first = _save(db, "named", NAMED, expect=1)
    assert first == Outcome(2, "applied", None, 1, 2, "max")
    with closing(sqlite3.connect(db)) as conn:
        saved = routing_settings.live_override(conn)
        assert (saved.settings, saved.pools, saved.name) == (parsed.settings, parsed.pools, parsed.name)
        assert mix(conn) == {"version": 2, "name": "Night shift", "saved_at": 1000.0}
        audit = routing_settings.editor(conn, Path("config/routing.yml"), now=1000.0)["audit"]
        assert audit[0]["new"].startswith("build: ")

    assert _save(db, "shares-only", OTHER, expect=2).new == 3
    assert _save(db, "named", None, expect=1) == first
    _, named, edited = _audit(db)
    assert named[-2] == CANONICAL_SPLIT
    assert json.loads(named[-1]) == NAMED
    assert edited[-2] == named[-1]
    assert json.loads(edited[-1]) == {**NAMED, "shares": OTHER}


@pytest.mark.parametrize(("fields", "reason"), [
    ({"pools": {"plan": [_candidate(model=f"bad/{MARK}")]}}, "bad-model"),
    ({"pools": {"plan": [_candidate(model=f"claude-{MARK}")]}}, "model-family-mismatch"),
    ({"pools": {"plan": [_candidate("cursor", MARK)]}}, "model-family-mismatch"),
    ({"pools": {"plan": [_candidate(effort=MARK)]}}, "bad-effort"),
    ({"name": [MARK]}, "bad-name"),
    ({"name": None}, "bad-name"),
    ({"name": MARK * 20}, "bad-name"),
    ({"name": MARK + "\n"}, "bad-name"),
    ({"name": MARK + "\x85"}, "bad-name"),
    ({"pools": {"plan": [_candidate(), _candidate(model=f"gpt-{MARK}")]}}, "duplicate-harness"),
    ({"pools": {"plan": []}}, "empty-pool"),
    ({"pools": {MARK: PLAN}}, "unknown-role"),
    ({"pools": {"review": [_candidate("cursor", f"claude-{MARK}")]},
      "shares": {"claude": _block(build=100), "cursor": _block(review=100)}}, "no-cross-family-reviewer"),
])
def test_extended_refusals_are_fixed_and_leave_the_previous_mix_live(tmp_path, fields, reason):
    db = tmp_path / "orch.db"
    _save(db, "original", SPLIT, expect=None)
    value = {"shares": SPLIT, **fields}
    with pytest.raises(OverrideRefused) as refused:
        parse_override(value, SHIPPED)
    assert refused.value.reason == str(refused.value) == reason
    assert refused.value.__context__ is refused.value.__cause__ is None
    assert _save(db, "rejected", value, expect=1) == Outcome(2, "refused", reason, 1, 1, "max")
    rows = _audit(db)
    assert rows[-1][-3:] == (reason, CANONICAL_SPLIT, "refused")
    assert MARK not in repr(rows)


def test_cross_family_check_uses_typed_file_builds_until_a_build_pool_is_saved():
    config = replace(SHIPPED, roles={**SHIPPED.roles, "build:bug": (Candidate("cursor", "claude-opus-5-5"),)})
    shares = {"cursor": _block(build=100), "claude": _block(build=0, review=100)}
    parse_override(shares, SHIPPED)
    with pytest.raises(OverrideRefused, match="^no-cross-family-reviewer$"):
        parse_override(shares, config)
    pools = {"build": [_candidate("cursor", "gpt-new"), _candidate("claude", "claude-opus-5-5")]}
    parse_override({"shares": shares, "pools": pools}, config)
    reviewers = [_candidate("claude", "claude-opus-5-5"), _candidate()]
    shares["codex"] = _block(review=0)
    parse_override({"shares": shares, "pools": {"review": reviewers}}, config)


def test_catalog_persists_custom_choices_independently_of_the_mix(tmp_path):
    db = tmp_path / "orch.db"
    _save(db, "original", SPLIT, expect=None)
    config = replace(SHIPPED, budget_overrides={"small": {"plan": (Candidate("cursor", "gpt-small-only"),)}})
    efforts = {"low", "medium", "high", "xhigh", "max"}
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        original = mix(conn)
        choices = routing_settings.catalog(conn, config)
        assert set(choices["cursor"]["gpt-small-only"]) == efforts
        assert set(choices["claude"]["claude-opus-5-6"]) == efforts
        assert set(choices["codex"]["gpt-6.2-astra"]) == efforts
    for _ in range(2):
        routing_settings.add_model(db, "cursor", "gpt-new")
    with closing(sqlite3.connect(db)) as conn:
        choices = routing_settings.catalog(conn, config)
        assert set(choices["cursor"]["gpt-new"]) == efforts
        assert "gpt-new" not in choices["codex"]
        assert conn.execute("SELECT harness, model FROM routing_models").fetchall() == [("cursor", "gpt-new")]
        assert mix(conn) == original
        assert conn.execute("SELECT count(*) FROM routing_audit").fetchone() == (1,)


@pytest.mark.parametrize(("harness", "model", "reason"), [
    ("codex", f"bad/{MARK}", "bad-model"),
    ("gemini", f"gpt-{MARK}", "model-family-mismatch"),
    ("cursor", MARK, "model-family-mismatch"),
    (MARK, "gpt-custom", "unknown-harness"),
])
def test_custom_model_refusals_do_not_persist_the_input(tmp_path, harness, model, reason):
    db = tmp_path / "orch.db"
    routing_settings.add_model(db, "codex", "gpt-valid")
    with pytest.raises(OverrideRefused) as refused:
        routing_settings.add_model(db, harness, model)
    assert str(refused.value) == refused.value.reason == reason
    assert refused.value.__context__ is refused.value.__cause__ is None
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT harness, model FROM routing_models").fetchall() == [("codex", "gpt-valid")]


def test_reset_removes_the_overlay_and_name_but_keeps_catalog_and_timestamp(tmp_path):
    db = tmp_path / "orch.db"
    routing_settings.add_model(db, "codex", "gpt-custom")
    assert _save(db, "named", NAMED, expect=None).new == 1
    assert _reset(db, "reset", expect=1, now=2000.0).result == "applied"
    with closing(sqlite3.connect(db)) as conn:
        assert mix(conn) == {"version": None, "name": None, "saved_at": 2000.0}
        assert routing_settings.live_override(conn) is None
        assert live_table(conn, SHIPPED) == defaults_table(SHIPPED)
        assert "gpt-custom" in routing_settings.catalog(conn, SHIPPED)["codex"]
        previous, new = conn.execute("SELECT previous, new FROM routing_audit WHERE action = 'reset'").fetchone()
        assert json.loads(previous) == NAMED
        assert new == "defaults"


def test_an_unnamed_pool_round_trips_and_remains_editable(tmp_path):
    db = tmp_path / "orch.db"
    value = {"shares": SPLIT, "pools": {"orchestrate": PLAN}}
    assert _save(db, "unnamed", value, expect=None).new == 1
    assert json.loads(_audit(db)[0][-1]) == value
    with closing(sqlite3.connect(db)) as conn:
        assert mix(conn) == {"version": 1, "name": None, "saved_at": 1000.0}
        assert routing_settings.live_override(conn).pools["orchestrate"] == tuple(Candidate(**c) for c in PLAN)
    assert _save(db, "shares-only", OTHER, expect=1).new == 2
    assert json.loads(_audit(db)[-1][-1]) == {**value, "shares": OTHER}


def test_reset_restores_the_file_pools_and_matrix_for_every_role(tmp_path):
    db = tmp_path / "orch.db"
    baseline = {role: central_pool(SHIPPED, role) for role in ROLE_SLOTS}
    baseline_matrix = role_matrix()["roles"]

    def current_matrix(conn):
        saved = routing_settings.live_override(conn)
        return role_matrix(apply_pools=saved.apply_pools if saved else None)["roles"]

    pools = {
        role: [_candidate("codex", f"gpt-{role}", "xhigh")]
        for role in ("build", "plan", "orchestrate", "qa")
    }
    pools["review"] = [_candidate("claude", "claude-review", "max")]
    shares = {"codex": _block(build=100), "claude": _block(review=100)}
    assert _save(db, "all-roles", {"shares": shares, "pools": pools}, expect=None).result == "applied"
    with closing(sqlite3.connect(db)) as conn:
        active, table = routing_settings.live_routing(conn, SHIPPED)
        assert table.version == 1
        for role in ROLE_SLOTS:
            edited = "build" if role.startswith("build:") else role
            expected = tuple(Candidate(**c) for c in pools[edited]) if edited in pools else baseline[role]
            assert central_pool(active, role) == expected
        assert current_matrix(conn) != baseline_matrix
        assert _reset(db, "reset", expect=1).result == "applied"
        reset, table = routing_settings.live_routing(conn, SHIPPED)
        assert {role: central_pool(reset, role) for role in ROLE_SLOTS} == baseline
        assert table == defaults_table(SHIPPED)
        assert current_matrix(conn) == baseline_matrix


def test_five_role_shares_parse_validate_and_populate_table():
    value = {
        "claude": {"difficulty": "hard", "build": 50, "review": 50, "plan": 80, "orchestrate": 100, "qa": 60},
        "codex": {"difficulty": "any", "build": 50, "review": 50, "plan": 20, "qa": 40},
        "gemini": {"difficulty": "easy", "plan": 0, "orchestrate": 0},
    }
    table = parse_override(value, SHIPPED).table(version=5)
    assert table.plan == (ReviewShare("claude", 0.8), ReviewShare("codex", 0.2), ReviewShare("gemini", 0.0))
    assert table.orchestrate == (ReviewShare("claude", 1.0), ReviewShare("gemini", 0.0))
    assert table.qa == (ReviewShare("claude", 0.6), ReviewShare("codex", 0.4))
    assert table.plan_off == frozenset()
    assert table.orchestrate_off == frozenset({"codex"})
    assert table.qa_off == frozenset({"gemini"})
    assert all(table.has_role_shares(role) for role in ROLES)


@pytest.mark.parametrize(("role", "reason"), [
    ("plan", "plan-total"),
    ("orchestrate", "orchestrate-total"),
    ("qa", "qa-total"),
])
def test_extra_role_shares_must_total_100_when_present(role, reason):
    value = {
        "claude": {"difficulty": "hard", "build": 50, "review": 50, role: 70},
        "codex": {"difficulty": "any", "build": 50, "review": 50, role: 20},
    }
    with pytest.raises(OverrideRefused) as refused:
        parse_override(value, SHIPPED)
    assert refused.value.reason == reason


def test_remove_model_hides_unused_custom_and_builtin_slugs_and_blocks_in_use(tmp_path):
    db = tmp_path / "orch.db"
    routing_settings.add_model(db, "codex", "gpt-custom")
    with closing(sqlite3.connect(db)) as conn:
        assert "gpt-custom" in routing_settings.catalog(conn, SHIPPED)["codex"]
    routing_settings.remove_model(db, SHIPPED, "codex", "gpt-custom")
    with closing(sqlite3.connect(db)) as conn:
        assert "gpt-custom" not in routing_settings.catalog(conn, SHIPPED)["codex"]
        assert conn.execute("SELECT harness, model FROM routing_models").fetchall() == []

    # Built-in model currently active in a role is refused with model-in-use.
    with pytest.raises(OverrideRefused) as refused:
        routing_settings.remove_model(db, SHIPPED, "codex", "gpt-6.2-sol")
    assert refused.value.reason == "model-in-use"

    # Built-in model only in budget_overrides (not active in medium tier) can be removed and re-added.
    routing_settings.remove_model(db, SHIPPED, "codex", "gpt-6-luna")
    with closing(sqlite3.connect(db)) as conn:
        assert "gpt-6-luna" not in routing_settings.catalog(conn, SHIPPED)["codex"]
    routing_settings.add_model(db, "codex", "gpt-6-luna")
    with closing(sqlite3.connect(db)) as conn:
        assert "gpt-6-luna" in routing_settings.catalog(conn, SHIPPED)["codex"]


@pytest.mark.parametrize(("cursor_review", "pool", "entry"), [(None, False, None), (0, True, 0)])
def test_a_review_removal_save_leaves_no_share_entry_and_a_zero_share_keeps_one(
    tmp_path, cursor_review, pool, entry
):
    db = tmp_path / "orch.db"
    cursor = _block(build=20) if cursor_review is None else _block(build=20, review=cursor_review)
    shares = {"claude": _block(build=80, review=40), "codex": _block(build=0, review=60), "cursor": cursor}
    reviewers = [
        _candidate(c.harness, c.model, c.effort)
        for c in central_pool(SHIPPED, "review")
        if pool or c.harness != "cursor"
    ]
    assert _save(db, "req-1", {"shares": shares, "pools": {"review": reviewers}}, expect=None).result == "applied"

    with sqlite3.connect(db) as connection:
        config, table = routing_settings.live_routing(connection, SHIPPED)

    assert ("cursor" in {c.harness for c in central_pool(config, "review")}) is pool
    assert {e.harness: e.share for e in table.entries_for("review")}.get("cursor") == entry


def test_shipped_claude_opus_candidates_are_opus_5_6():
    expected_roles = {
        "orchestrate": "medium",
        "plan": "high",
        "plan:light": "medium",
        "build": "medium",
        "build:feature": "medium",
        "build:bug": "medium",
        "build:refactor": "medium",
        "build:perf": "medium",
        "review": "medium",
        "qa": "medium",
        "helper:deep": "medium",
    }
    expected_overrides = {
        ("unlimited", "orchestrate"): "max",
        ("unlimited", "plan"): "max",
        ("unlimited", "review"): "max",
    }
    seen_roles: dict[str, tuple[str | None, str | None]] = {}
    for slot, pool in SHIPPED.roles.items():
        if pool == "inherit":
            continue
        for cand in pool:
            if cand.harness == "claude" and (cand.model or "").startswith("claude-opus-"):
                seen_roles[slot] = (cand.model, cand.effort)
    assert seen_roles == {slot: ("claude-opus-5-6", effort) for slot, effort in expected_roles.items()}

    seen_overrides: dict[tuple[str, str], tuple[str | None, str | None]] = {}
    for tier, roles in SHIPPED.budget_overrides.items():
        for slot, pool in roles.items():
            if pool == "inherit":
                continue
            for cand in pool:
                if cand.harness == "claude" and (cand.model or "").startswith("claude-opus-"):
                    seen_overrides[(tier, slot)] = (cand.model, cand.effort)
    assert seen_overrides == {
        key: ("claude-opus-5-6", effort) for key, effort in expected_overrides.items()
    }
    assert [c.model for c in SHIPPED.roles["helper:standard"] if c.harness == "claude"] == ["claude-sonnet-5-6"]
    assert [c.model for c in SHIPPED.roles["helper:fast"] if c.harness == "claude"] == ["claude-haiku-5-5"]


def test_shipped_claude_sonnet_candidates_are_sonnet_5_6():
    slots = {("base", slot): pool for slot, pool in SHIPPED.roles.items()}
    for tier, roles in SHIPPED.budget_overrides.items():
        slots.update({(tier, slot): pool for slot, pool in roles.items()})
    sonnet = {
        key: (cand.harness, cand.model, cand.effort)
        for key, pool in slots.items()
        if pool != "inherit"
        for cand in pool
        if (cand.model or "").startswith("claude-sonnet-")
    }
    assert sonnet == {
        ("base", "helper:standard"): ("claude", "claude-sonnet-5-6", "medium"),
        ("small", "build"): ("claude", "claude-sonnet-5-6", "medium"),
        ("small", "review"): ("claude", "claude-sonnet-5-6", "medium"),
    }


def test_resaved_opus_pools_route_every_claude_opus_role_to_opus_5_6(tmp_path):
    db = tmp_path / "orch.db"
    saved_roles = ("build", "orchestrate", "plan", "qa", "review")

    def _pool_with_claude(role: str, model: str) -> list[dict[str, str | None]]:
        return [
            _candidate(c.harness, model if c.harness == "claude" else c.model, c.effort)
            for c in central_pool(SHIPPED, role)
        ]

    pools_v1 = {role: _pool_with_claude(role, "claude-opus-5-5") for role in saved_roles}
    assert _save(db, "opus-5-5", {"shares": SPLIT, "pools": pools_v1}, expect=None).result == "applied"

    with closing(sqlite3.connect(db)) as conn:
        config_v1, table_v1 = routing_settings.live_routing(conn, SHIPPED)

    overridden_slots = (
        "build", "build:feature", "build:bug", "build:refactor", "build:perf",
        "orchestrate", "plan", "qa", "review",
    )
    for slot in overridden_slots:
        claude = [c for c in central_pool(config_v1, slot) if c.harness == "claude"]
        assert [c.model for c in claude] == ["claude-opus-5-5"], slot
    for slot in ("plan:light", "helper:deep"):
        claude = [c for c in central_pool(config_v1, slot) if c.harness == "claude"]
        assert [c.model for c in claude] == ["claude-opus-5-6"], slot

    pools_v2 = {role: _pool_with_claude(role, "claude-opus-5-6") for role in saved_roles}
    assert _save(db, "opus-5-6", {"shares": SPLIT, "pools": pools_v2}, expect=1).result == "applied"

    with closing(sqlite3.connect(db)) as conn:
        config_v2, table_v2 = routing_settings.live_routing(conn, SHIPPED)
        choices = routing_settings.catalog(conn, SHIPPED)

    all_opus_slots = (*overridden_slots, "plan:light", "helper:deep")
    for slot in all_opus_slots:
        claude = [c for c in central_pool(config_v2, slot) if c.harness == "claude"]
        expected_effort = "high" if slot == "plan" else "medium"
        assert claude == [Candidate("claude", "claude-opus-5-6", expected_effort)], slot
    for role in saved_roles:
        before = [(c.harness, c.effort) for c in central_pool(config_v1, role)]
        after = [(c.harness, c.effort) for c in central_pool(config_v2, role)]
        assert after == before, role
    assert table_v2 == replace(table_v1, version=2)
    assert "claude-opus-5-6" in choices["claude"]


def test_resaved_sonnet_pools_route_saved_and_small_tier_roles_to_sonnet_5_6(tmp_path):
    db = tmp_path / "orch.db"
    small = replace(SHIPPED, budget="small")

    def _save_claude_model(request_id: str, model: str, *, expect: int | None) -> None:
        pools = {
            role: [
                _candidate(c.harness, model if c.harness == "claude" else c.model, c.effort)
                for c in central_pool(small, role)
            ]
            for role in ("build", "review")
        }
        assert _save(db, request_id, {"shares": SPLIT, "pools": pools}, expect=expect).result == "applied"

    def _claude(config: RoutingConfig, slot: str) -> list[Candidate]:
        return [c for c in central_pool(config, slot) if c.harness == "claude"]

    _save_claude_model("sonnet-5-5", "claude-sonnet-5-5", expect=None)
    with closing(sqlite3.connect(db)) as conn:
        before, table_before = routing_settings.live_routing(conn, small)
    for slot in ("build", "build:feature", "review"):
        assert _claude(before, slot) == [Candidate("claude", "claude-sonnet-5-5", "medium")], slot
    assert _claude(before, "helper:standard") == [Candidate("claude", "claude-sonnet-5-6", "medium")]

    _save_claude_model("sonnet-5-6", "claude-sonnet-5-6", expect=1)
    with closing(sqlite3.connect(db)) as conn:
        after, table_after = routing_settings.live_routing(conn, small)
        choices = routing_settings.catalog(conn, SHIPPED)
    for slot in ("build", "build:feature", "review", "helper:standard"):
        assert _claude(after, slot) == [Candidate("claude", "claude-sonnet-5-6", "medium")], slot
    for role in ("build", "review"):
        assert [(c.harness, c.effort) for c in central_pool(after, role)] == [
            (c.harness, c.effort) for c in central_pool(before, role)
        ], role
    assert table_after == replace(table_before, version=2)
    assert "claude-sonnet-5-6" in choices["claude"]
