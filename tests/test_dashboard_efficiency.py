import html
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import NamedTuple

import pytest

import lib.dashboard as dashboard
from lib import account_doctor, lane_limit, usage_readings
from lib.dashboard import collect_snapshot, render_page, render_pages
from lib.dashboard_pages import accounts, floor, report
from lib.machines_yml import load_machines_yml
from lib.usage_readings import Reading
from tests.test_dashboard import NOW, add_ticket, make_db, seeded
from tests.test_dashboard_accounts import (
    CURSOR_RESET,
    cursor_snapshot,
    cursor_world,
    record_cursor,
    recorded_cursor_snapshot,
)
from tests.dashboard_test_support import (
    MACHINES,
    _inner,
    _machines,
    _run_page,
    _section,
    _store,
    _text,
    efficiency_snapshot as _snapshot,
    needs_node,
)
from tests.dashboard_test_support import FLOOR_PAGE, Browser, _page_with_status_stub, needs_chrome

ORDER = ["headroom", "balance", "evals", "tokens", "rounds", "savings", "jobs-lifetime"]

CLAUDE_ONLY = "devices:\n  - name: box\n    local: true\n    slot_max: 3\n    harnesses:\n      claude: claude-bot\n"


def _page(snapshot: dict) -> str:
    return render_page(snapshot, "efficiency.html")


def _with_share(snapshot: dict, scripted: int, grok: int) -> dict:
    total = scripted + grok
    snapshot["handoff_savings"].update(
        scripted=scripted, bot_to_bot=grok, scripted_share=scripted / total if total else None
    )
    return snapshot


SHARES = [(0, 10, 0), (65, 35, 65), (100, 0, 100), (129, 71, 65), (0, 0, None)]


@pytest.mark.parametrize(("scripted", "grok", "lit"), SHARES)
def test_waffle_lights_the_scripted_share_rounded_to_a_whole_percent(
    tmp_path: Path, scripted: int, grok: int, lit: int | None
) -> None:
    snapshot = _with_share(_snapshot(tmp_path), scripted, grok)
    hands = _pan(_mc(tmp_path, snapshot, "server", "mc-rp-ship"), "mc-rp-hands")
    waffle = re.search(r'<div class="(mc-rp-waffle[^"]*)" aria-hidden="true">(.*?)</div>', hands)
    assert waffle, hands
    cls, cells = waffle.groups()
    assert cells.count("<span") == 100
    assert cells.count('<span class="mc-rp-s">') == (lit or 0)
    said = re.search(r'<span class="mc-rp-big">(.*?)</span><span class="mc-rp-cap">(.*?)</span>', hands)
    assert said, hands
    if lit is None:
        assert cls == "mc-rp-waffle mc-rp-none"
        assert said.groups() == ("—", "no handoffs yet")
    else:
        assert cls == "mc-rp-waffle"
        assert said.groups() == (f"{lit}%", "handed on by a script, no bot woken")


@needs_node
@pytest.mark.parametrize(("scripted", "grok", "lit"), SHARES)
def test_script_draws_the_same_waffle(tmp_path: Path, scripted: int, grok: int, lit: int | None) -> None:
    snapshot = _with_share(_snapshot(tmp_path), scripted, grok)
    assert _mc(tmp_path, snapshot, "script", "mc-rp-ship") == _inner(_report(snapshot), "mc-rp-ship")


def test_definition_texts_are_unchanged(tmp_path: Path) -> None:
    savings = _inner(_page(_snapshot(tmp_path)), "savings")
    assert (
        f'<p class="definition" id="share-definition">{html.escape(dashboard.SCRIPTED_SHARE_DEFINITION)}</p>'
        in savings
    )
    assert (
        "<details><summary>how each count is made</summary>"
        f'<p class="muted">{html.escape(dashboard.HANDOFF_SAVINGS_DEFINITION)}</p></details>'
    ) in savings


ENGINE_OUTCOMES = ("granted", "granted", "landed", "waiting", "escalated", "escalated", "escalated")


def _engine_snapshot(tmp_path: Path, outcomes: tuple[str, ...] = ENGINE_OUTCOMES, *, table: bool = True) -> dict:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        if not table:
            connection.execute("DROP TABLE engine_decisions")
        for n, outcome in enumerate(outcomes):
            connection.execute(
                "INSERT INTO engine_decisions (repo, ticket_id, site, subject, rule, outcome, checks,"
                " finding_ids, decided_at) VALUES ('maxharris1/factory', ?, 'cap', 'head', 'cap', ?, '[]', '[]', ?)",
                (str(n), outcome, NOW - n),
            )
    return collect_snapshot(db, log, now=NOW, machines_path=_machines(tmp_path))


def test_engine_counts_take_granted_and_landed_as_handled(tmp_path: Path) -> None:
    savings = _engine_snapshot(tmp_path)["handoff_savings"]
    assert (savings["engine_handled"], savings["engine_escalated"]) == (3, 3)


def test_engine_counts_are_zero_with_no_rows(tmp_path: Path) -> None:
    savings = _engine_snapshot(tmp_path, ())["handoff_savings"]
    assert (savings["engine_handled"], savings["engine_escalated"]) == (0, 0)


def test_engine_counts_are_zero_without_the_table(tmp_path: Path) -> None:
    savings = _engine_snapshot(tmp_path, (), table=False)["handoff_savings"]
    assert (savings["engine_handled"], savings["engine_escalated"]) == (0, 0)


def _counts(hands: str) -> dict[str, str]:
    return {_text(label): _text(value)
            for label, value in re.findall(r'<div class="mc-rp-kv"[^>]*><span>(.*?)</span><b>(.*?)</b></div>', hands)}


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
@pytest.mark.parametrize(("table", "handled", "escalated"), [(True, "3", "3"), (False, "0", "0")])
def test_savings_renders_engine_handled_and_escalated(
    tmp_path: Path, render: str, table: bool, handled: str, escalated: str
) -> None:
    snapshot = _engine_snapshot(tmp_path, ENGINE_OUTCOMES if table else (), table=table)
    counts = _counts(_pan(_mc(tmp_path, snapshot, render, "mc-rp-ship"), "mc-rp-hands"))
    assert counts["Handled by the rule engine"] == handled
    assert counts["Escalated by the rule engine"] == escalated


def _render(tmp_path: Path, snapshot: dict, render: str, ident: str) -> str:
    if render == "server":
        return _inner(_page(snapshot), ident)
    return _run_page(tmp_path, snapshot, "efficiency", [ident])["html"][ident]


def _report(snapshot: dict) -> str:
    return render_pages(snapshot)["report.html"]


def _mc(tmp_path: Path, snapshot: dict, render: str, ident: str) -> str:
    if render == "server":
        return _inner(_report(snapshot), ident)
    return _run_page(tmp_path, snapshot, "report", list(dict.fromkeys(["mc-rp-tiles", ident])))["html"][ident]


def _pan(row: str, cls: str) -> str:
    found = re.search(rf'<section class="mc-rp-pan {cls}">.*?</section>', row)
    assert found, (cls, row)
    return found.group(0)


class _FlRoom(NamedTuple):
    harness: str
    name: str
    tint: str
    lit: int
    slots: int
    tone: str
    left: str
    note: str


FL_ROOM = re.compile(
    r'<div class="fl-room">'
    r'<span class="bot ([^"]+)">([^<]*)</span>'
    r'<span class="fl-hname">([^<]*)</span>'
    r'<span class="fl-hmeter" aria-hidden="true">'
    r'<canvas class="px" data-px="meter" data-tint="([^"]+)" data-seed="\d+" data-used="(\d+)" data-slots="(\d+)"[^>]*></canvas>'
    r'</span>'
    r'<span class="fl-left ([^"]+)">([^<]*)</span>'
    r'<span class="fl-hnote">([^<]*)</span></div>'
)


def _fl_headroom(tmp_path: Path, snapshot: dict, render: str) -> str:
    if render == "server":
        return _inner(render_pages(snapshot)[FLOOR_PAGE], "fl-headroom")
    return _run_page(tmp_path, snapshot, "floor", ["fl-headroom"])["html"]["fl-headroom"]


def _fl_rooms(headroom: str) -> dict[str, _FlRoom]:
    found: dict[str, _FlRoom] = {}
    for harness_cls, harness, name, tint, lit, slots, tone, left, note in FL_ROOM.findall(headroom):
        assert harness_cls == harness, (harness_cls, harness)
        room = _FlRoom(
            html.unescape(harness),
            html.unescape(name),
            html.unescape(tint),
            int(lit),
            int(slots),
            html.unescape(tone),
            html.unescape(left),
            html.unescape(note),
        )
        assert room.name not in found, room.name
        found[room.name] = room
    assert len(found) == headroom.count('<div class="fl-room">'), headroom
    return found


def _model(snapshot: dict) -> dict[str, accounts.AccountRow]:
    return {row.id: row for row in accounts.accounts_model(snapshot)}


def _rows(headroom: str) -> dict[str, list[str]]:
    body = headroom[headroom.index("<tbody>") : headroom.index("</tbody>")]
    rows = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S):
        cells = [_text(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        rows[cells[0]] = cells[1:]
    return rows


def _blocks(headroom: str) -> list[str]:
    phone = headroom[headroom.index('<div class="ef-accts">') : headroom.index('<p class="ef-hnote-ph">')]
    return re.split(r'(?=<div class="ef-(?:acct|un)">)', phone)[1:]


METER = r'<span class="ef-meter" role="img" aria-label="([^"]*)">((?:<span(?: class="\w+")?></span>)*)</span>'


def _meters(markup: str) -> list[tuple[str, list[str | None]]]:
    return [(label, [cls or None for cls in re.findall(r'<span(?: class="(\w+)")?></span>', cells)])
            for label, cells in re.findall(METER, markup)]


def _usage_snapshot(tmp_path: Path, machines: str = MACHINES, **used: float | None) -> dict:
    db, log = seeded(tmp_path)
    resets = {"five_hour": NOW + 7500, "seven_day": NOW + 86400}
    with sqlite3.connect(db) as connection:
        usage_readings.ensure_table(connection)
        readings = [Reading(w, used[w], int(resets[w]), NOW - 60) for w in resets if used.get(w) is not None]
        if readings:
            _store(connection, "claude", "claude-bot", "box", *readings)
    return collect_snapshot(db, log, now=NOW, machines_path=_machines(tmp_path, machines))


CLAUDE = "claude claude-default via get_usage · read 1m 00s ago"
CODEX = "codex codex-default via rollout · read 1m 00s ago"
UNTRACKED_REASON = "no automatic usage probe"
UNTRACKED = f"not tracked: {UNTRACKED_REASON}"
CURSOR = "cursor cursor-default"


def _mark_untracked(snapshot: dict, *accounts: str, reason: str = UNTRACKED_REASON) -> dict:
    empty = {"used": None, "resets_at": None, "observed_at": None, "state": "no reading"}
    for entry in snapshot["usage"]["accounts"]:
        if entry["account"] in accounts:
            entry.update(
                state="not tracked",
                not_tracked=reason,
                five_hour=dict(empty),
                seven_day=dict(empty),
                headroom=None,
                observed_at=None,
                age_seconds=None,
            )
    return snapshot


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_headroom_has_one_row_per_account(tmp_path: Path, render: str) -> None:
    snapshot = _snapshot(tmp_path)
    rooms = _fl_rooms(_fl_headroom(tmp_path, snapshot, render))
    assert list(rooms) == ["claude-default", "codex-default", "cursor-default"]
    assert {
        name: (room.harness, room.left, room.tone, room.lit, room.note)
        for name, room in rooms.items()
    } == {
        "claude-default": ("claude", "59%", "ok", 12, "resets in 2h 05m · 0 running · 0 recent placements"),
        "codex-default": (
            "codex", "90%", "neutral", 18, "5-hour only · resets in 1h 00m · 0 running · 0 recent placements",
        ),
        "cursor-default": ("cursor", "unknown", "muted", 0, "no reading · never read"),
    }
    entries = {e["account"]: e for e in snapshot["usage"]["accounts"]}
    assert accounts._view(entries["claude-default"], NOW)["windows"] == [("41% used", None), ("26% used", None)]
    assert accounts._view(entries["codex-default"], NOW)["windows"] == [("10% used", None), ("stale", "muted")]
    model = _model(snapshot)
    assert model["claude-default"].squares == (
        accounts.Square("box", "unchecked"), accounts.Square("pc", "unchecked"),
    )
    assert model["codex-default"].squares == (accounts.Square("box", "unchecked"),)
    assert model["cursor-default"].squares == (accounts.Square("box", "unchecked"),)


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_headroom_meter_lights_5_percent_per_cell(tmp_path: Path, render: str) -> None:
    rooms = _fl_rooms(_fl_headroom(tmp_path, _snapshot(tmp_path), render))
    assert [(r.name, r.tone, r.tint, r.lit, r.slots, r.left) for r in rooms.values()] == [
        ("claude-default", "ok", floor.TONE_TINT["ok"], 12, 20, "59%"),
        ("codex-default", "neutral", floor.TONE_TINT["neutral"], 18, 20, "90%"),
        ("cursor-default", "muted", floor.TONE_TINT["muted"], 0, 20, "unknown"),
    ]


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
@pytest.mark.parametrize(("five_hour", "tone", "lit"), [
    (0.5, "ok", 10), (0.51, "warn", 10), (0.8, "warn", 4), (0.81, "bad", 4), (0.98, "bad", 0), (1.0, "bad", 0),
])
def test_headroom_colours_follow_the_page_thresholds(
    tmp_path: Path, render: str, five_hour: float, tone: str, lit: int
) -> None:
    snapshot = _usage_snapshot(tmp_path, five_hour=five_hour, seven_day=0.1)
    room = _fl_rooms(_fl_headroom(tmp_path, snapshot, render))["claude-default"]
    pct = round((1 - five_hour) * 100)
    assert (room.left, room.tone, room.tint, room.lit, room.slots) == (
        f"{pct}%", tone, floor.TONE_TINT[tone], lit, 20,
    )


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_headroom_header_has_no_proposed_chip(tmp_path: Path, render: str) -> None:
    headroom = _render(tmp_path, _snapshot(tmp_path), render, "headroom")
    assert headroom.startswith(
        '<h2><span>Subscription headroom</span><span class="count">per account</span></h2>'
    ), headroom[:120]
    assert "proposed" not in headroom


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_headroom_notes_replace_the_lede(tmp_path: Path, render: str) -> None:
    headroom = _render(tmp_path, _snapshot(tmp_path), render, "headroom")
    assert "ef-lede" not in headroom and "read at the start of every job" not in headroom
    assert ('</table></div><p class="ef-hnote">Headroom is what is left in the fullest window.</p>') in headroom
    assert headroom.endswith('<p class="ef-hnote-ph">Headroom is what is left in the fullest window.</p>')
    assert "One account is shared" not in headroom


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
@pytest.mark.parametrize(("used", "left", "lit", "note"), [
    ({"seven_day": 0.26}, "74%", 15, "7-day only · resets in 1d 0h · 0 running · 0 recent placements"),
    ({"five_hour": 0.41}, "59%", 12, "5-hour only · resets in 2h 05m · 0 running · 0 recent placements"),
])
def test_headroom_on_one_window_is_neutral_and_names_it(
    tmp_path: Path, render: str, used: dict, left: str, lit: int, note: str
) -> None:
    room = _fl_rooms(_fl_headroom(tmp_path, _usage_snapshot(tmp_path, **used), render))["claude-default"]
    assert (room.left, room.tone, room.tint, room.lit, room.slots, room.note) == (
        left, "neutral", floor.TONE_TINT["neutral"], lit, 20, note,
    )


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_a_claude_window_null_in_three_replies_shows_no_reading(tmp_path: Path, render: str) -> None:
    db, log = seeded(tmp_path)
    resets = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 86400))
    reply = {"type": "control_response", "response": {
        "subtype": "success", "request_id": usage_readings.GET_USAGE_ID, "response": {
            "rate_limits_available": True, "rate_limits": {
                "five_hour": None, "seven_day": {"utilization": 26, "resets_at": resets}}}}}
    with sqlite3.connect(db) as connection:
        for offset in (180, 120, 60):
            parsed = usage_readings.parse_get_usage(json.dumps(reply).encode(), NOW - offset)
            _store(connection, "claude", "claude-bot", "box", *parsed)
    snapshot = collect_snapshot(db, log, now=NOW, machines_path=_machines(tmp_path))
    assert accounts._view(snapshot["usage"]["accounts"][0], NOW)["windows"] == [
        ("no reading", "muted"), ("26% used", None),
    ]
    room = _fl_rooms(_fl_headroom(tmp_path, snapshot, render))["claude-default"]
    assert (room.left, room.tone, room.lit, room.note) == (
        "74%", "neutral", 15, "7-day only · resets in 1d 0h · 0 running · 0 recent placements",
    )


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_a_window_not_on_the_plan_leaves_the_other_as_the_whole_plan(tmp_path: Path, render: str) -> None:
    snapshot = _snapshot(tmp_path)
    [codex] = [e for e in snapshot["usage"]["accounts"] if e["harness"] == "codex"]
    codex.update(
        five_hour={"used": None, "resets_at": None, "observed_at": NOW - 60, "state": "not on plan"},
        seven_day={"used": 0.68, "resets_at": int(NOW + 86400), "observed_at": NOW - 60, "state": "ok"},
        headroom=0.32, state="ok",
    )
    assert accounts._view(codex, NOW)["windows"] == [("not on this plan", "muted"), ("68% used", None)]
    headroom = _fl_headroom(tmp_path, snapshot, render)
    room = _fl_rooms(headroom)["codex-default"]
    assert (room.left, room.tone, room.tint, room.lit, room.slots, room.note) == (
        "32%", "warn", floor.TONE_TINT["warn"], 6, 20, "resets in 1d 0h · 0 running · 0 recent placements",
    )
    assert "7-day only" not in headroom


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_headroom_with_no_window_shows_no_number(tmp_path: Path, render: str) -> None:
    rooms = _fl_rooms(_fl_headroom(tmp_path, _usage_snapshot(tmp_path), render))
    claude = rooms["claude-default"]
    assert (claude.left, claude.tone, claude.tint, claude.lit, claude.slots, claude.note) == (
        "unknown", "muted", floor.TONE_TINT["muted"], 0, 20, "no reading · never read",
    )
    assert rooms and all(r.left == "unknown" and "%" not in r.left and r.lit == 0 for r in rooms.values())


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_a_lane_limit_replaces_the_number_and_leaves_the_meter_unlit(tmp_path: Path, render: str) -> None:
    limit = "usage limit until 2026-11-17 03:00 UTC"
    snapshot = _snapshot(tmp_path)
    snapshot["usage"]["accounts"][0]["limit_label"] = limit
    room = _fl_rooms(_fl_headroom(tmp_path, snapshot, render))["claude-default"]
    assert (room.left, room.tone, room.tint, room.lit, room.slots) == (
        limit, "bad", floor.TONE_TINT["bad"], 0, 20,
    )
    assert "%" not in room.left


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_each_untracked_account_is_one_muted_row_with_its_reason(tmp_path: Path, render: str) -> None:
    snapshot = _mark_untracked(_accounts_snapshot(tmp_path, CURSOR_ULTRA), "cursor-default", "cursor-ultra")
    headroom = _fl_headroom(tmp_path, snapshot, render)
    rooms = _fl_rooms(headroom)
    expected_note = f"{UNTRACKED} · never read"
    for name in ("cursor-default", "cursor-ultra"):
        room = rooms[name]
        assert (room.harness, room.left, room.tone, room.tint, room.lit, room.slots, room.note) == (
            "cursor", "unknown", "muted", floor.TONE_TINT["muted"], 0, 20, expected_note,
        )
    assert "cursor-bot" not in headroom
    model = {row.id: row for row in accounts.accounts_model(snapshot)}
    assert (model["cursor-default"].plan, model["cursor-default"].windows, model["cursor-default"].squares) == (
        None, expected_note, (accounts.Square("box", "unchecked"), accounts.Square("pc", "absent")),
    )
    assert (model["cursor-ultra"].plan, model["cursor-ultra"].windows, model["cursor-ultra"].squares) == (
        "ultra", f"ultra · {expected_note}",
        (accounts.Square("box", "absent"), accounts.Square("pc", "unchecked")),
    )


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_harness_without_account_is_not_listed(tmp_path: Path, render: str) -> None:
    headroom = _fl_headroom(tmp_path, _usage_snapshot(tmp_path, CLAUDE_ONLY, five_hour=0.4, seven_day=0.2), render)
    rooms = _fl_rooms(headroom)
    assert list(rooms) == ["claude-default"]
    assert (rooms["claude-default"].harness, rooms["claude-default"].left) == ("claude", "60%")
    assert "codex" not in headroom and "cursor" not in headroom


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_headroom_phone_block_per_account(tmp_path: Path, render: str) -> None:
    snapshot = _mark_untracked(_snapshot(tmp_path), "cursor-default")
    blocks = _blocks(_render(tmp_path, snapshot, render, "headroom"))
    assert [_text(block) for block in blocks] == [
        f"{CLAUDE} 59% headroom 5-hour 41% used 7-day 26% used resets in 2h 05m"
        " 0 running · no max · box unchecked, pc unchecked",
        f"{CODEX} 90% headroom (5-hour only) 5-hour 10% used 7-day stale resets in 1h 00m"
        " 0 running · no max · box unchecked",
        f"{CURSOR} {UNTRACKED} 0 running · no max · box unchecked",
    ]
    assert [block[: block.index(">") + 1] for block in blocks] == ['<div class="ef-acct">'] * 2 + [
        '<div class="ef-un">']
    assert [len(_meters(block)) for block in blocks] == [1, 1, 0]
    assert '<span class="ef-hn ok">59%</span>' in blocks[0]
    assert '<div class="ef-hl">headroom (5-hour only)</div>' in blocks[1]
    assert re.findall(r'<div class="ef-wk">([^<]*)</div>', blocks[0]) == ["5-hour", "7-day", "resets"]


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_headroom_without_the_table_says_no_telemetry(tmp_path: Path, render: str) -> None:
    headroom = _fl_headroom(tmp_path, _snapshot(tmp_path, readings=False), render)
    rooms = _fl_rooms(headroom)
    assert list(rooms) == ["claude-default", "codex-default", "cursor-default"]
    for room in rooms.values():
        assert (room.left, room.tone, room.tint, room.lit, room.slots, room.note) == (
            "unknown", "muted", floor.TONE_TINT["muted"], 0, 20, "no telemetry · never read",
        )
    assert "%" not in _text(headroom)


ACCOUNTS = (
    "orch_host: box\n"
    "accounts:\n"
    "  - {id: codex-a, harness: codex, plan: pro}\n"
    "  - {id: codex-b, harness: codex}\n"
    "  - {id: cursor-grok-ultra, harness: external, plan: ultra, label: Cursor Grok Ultra}\n"
    "devices:\n"
    "  - name: box\n    local: true\n    slot_max: 3\n    harnesses:\n"
    "      claude: claude-bot\n      codex: {bot: codex-bot, account: codex-a}\n      cursor: cursor-bot\n"
    "  - name: pc\n    slot_max: 2\n    tailscale_name: pc\n    workdir_root: /w\n    factory_root: /f\n"
    "    ssh_alias: pc-{bot}\n    harnesses:\n      codex: {bot: codex-bot, account: codex-b}\n"
)
CODEX_A_RESET = int(NOW + 1800)
CODEX_B_RESET = int(NOW + 9000)
CURSOR_ULTRA = (
    ACCOUNTS.replace("accounts:\n", "accounts:\n  - {id: cursor-ultra, harness: cursor, plan: ultra}\n")
    .replace("    ssh_alias: pc-{bot}\n    harnesses:\n",
             "    ssh_alias: pc-{bot}\n    harnesses:\n      cursor: {bot: cursor-bot, account: cursor-ultra}\n")
)


def _accounts_snapshot(tmp_path: Path, machines: str = ACCOUNTS, limit: str | None = None) -> dict:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        _store(connection, "codex", "codex-bot", "box",
               Reading("five_hour", 0.9, CODEX_A_RESET, NOW - 120),
               Reading("seven_day", 0.3, int(NOW + 2 * 86400), NOW - 120))
        _store(connection, "codex", "codex-bot", "pc",
               Reading("five_hour", 0.2, CODEX_B_RESET, NOW - 300),
               Reading("seven_day", 0.15, int(NOW + 5 * 86400), NOW - 300))
        for device, account in (("box", "codex-a"), ("pc", "codex-b")):
            connection.execute("UPDATE usage_readings SET account = ? WHERE device = ?", (account, device))
        if limit is not None:
            connection.execute(lane_limit.ACCOUNT_DDL)
            connection.execute(
                f"INSERT INTO {lane_limit.ACCOUNT_TABLE} VALUES (?, 'codex', 'codex-bot', 'codex', ?, ?, 'stream', 'j')",
                (limit, NOW - 60, int(NOW + 3600)),
            )
    return collect_snapshot(db, log, now=NOW, machines_path=_machines(tmp_path, machines))


def _values(value: object) -> list[object]:
    if isinstance(value, dict):
        return [item for nested in value.values() for item in _values(nested)]
    if isinstance(value, list):
        return [item for nested in value for item in _values(nested)]
    return [value]


def test_machines_fixture_names_two_codex_accounts(tmp_path: Path) -> None:
    config, findings = load_machines_yml(_machines(tmp_path, ACCOUNTS))
    assert config is not None and not [f for f in findings if f.severity == "error"], findings
    assert [device.account_for("codex") for device in config.devices] == ["codex-a", "codex-b"]


def test_two_accounts_on_one_bot_never_mix_readings(tmp_path: Path) -> None:
    usage = _accounts_snapshot(tmp_path)["usage"]
    entries = {e["account"]: e for e in usage["accounts"]}
    assert list(entries) == ["claude-default", "codex-a", "cursor-default", "codex-b", "cursor-grok-ultra"]
    a, b = entries["codex-a"], entries["codex-b"]
    assert (a["five_hour"]["used"], a["five_hour"]["resets_at"], a["headroom"]) == (0.9, CODEX_A_RESET, 0.1)
    assert (b["five_hour"]["used"], b["five_hour"]["resets_at"], b["headroom"]) == (0.2, CODEX_B_RESET, 0.8)
    assert not {0.9, CODEX_A_RESET, 0.1} & set(_values(b))
    assert not {0.2, CODEX_B_RESET, 0.8} & set(_values(a))
    assert {k: a[k] for k in ("harness", "bot", "bots", "devices", "plan", "label", "source")} == {
        "harness": "codex", "bot": "codex-bot", "bots": ["codex-bot"], "devices": ["box"],
        "plan": "pro", "label": None, "source": "rollout"}
    assert (b["bots"], b["devices"], b["plan"]) == (["codex-bot"], ["pc"], None)


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_two_accounts_on_one_bot_render_their_own_rows(tmp_path: Path, render: str) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    rooms = _fl_rooms(_fl_headroom(tmp_path, snapshot, render))
    a, b = rooms["codex-a"], rooms["codex-b"]
    assert (a.harness, a.left, a.tone, a.tint, a.lit, a.slots, a.note) == (
        "codex", "10%", "bad", floor.TONE_TINT["bad"], 2, 20, "resets in 30m 00s · 0 running · 0 recent placements",
    )
    assert (b.harness, b.left, b.tone, b.tint, b.lit, b.slots, b.note) == (
        "codex", "80%", "ok", floor.TONE_TINT["ok"], 16, 20, "resets in 2h 30m · 0 running · 0 recent placements",
    )
    assert not [text for text in ("10%", "30m 00s") if text in b.left + b.note]
    assert not [text for text in ("80%", "2h 30m") if text in a.left + a.note]
    entries = {e["account"]: e for e in snapshot["usage"]["accounts"]}
    assert accounts._view(entries["codex-a"], NOW)["windows"] == [("90% used", None), ("30% used", None)]
    assert accounts._view(entries["codex-b"], NOW)["windows"] == [("20% used", None), ("15% used", None)]
    model = _model(snapshot)
    assert model["codex-a"].squares == (accounts.Square("box", "unchecked"), accounts.Square("pc", "absent"))
    assert model["codex-b"].squares == (accounts.Square("box", "absent"), accounts.Square("pc", "unchecked"))


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_headroom_has_one_row_per_account_with_plan_source_age_and_devices(tmp_path: Path, render: str) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    headroom = _fl_headroom(tmp_path, snapshot, render)
    rooms = _fl_rooms(headroom)
    assert list(rooms) == ["claude-default", "codex-a", "cursor-default", "codex-b", "Cursor Grok Ultra"]
    assert "One account is shared" not in headroom and "bot grok" not in headroom
    assert {name: (rooms[name].harness, rooms[name].left, rooms[name].tone, rooms[name].lit, rooms[name].note)
            for name in ("cursor-default", "Cursor Grok Ultra")} == {
        "cursor-default": ("cursor", "unknown", "muted", 0, "no reading · never read"),
        "Cursor Grok Ultra": ("external", "unknown", "muted", 0, "no reading · never read"),
    }
    assert [(e["account"], e["source"], e["age_seconds"]) for e in snapshot["usage"]["accounts"]] == [
        ("claude-default", "get_usage", None),
        ("codex-a", "rollout", 120),
        ("cursor-default", "usage record", None),
        ("codex-b", "rollout", 300),
        ("cursor-grok-ultra", "external", None),
    ]
    model = _model(snapshot)
    assert list(model) == ["claude-default", "codex-a", "cursor-default", "codex-b", "cursor-grok-ultra"]
    assert {acc: (row.harness, row.plan, row.windows, row.squares) for acc, row in model.items()} == {
        "claude-default": ("claude", None, "no reading · never read", (accounts.Square("box", "unchecked"),)),
        "codex-a": (
            "codex", "pro", "pro · resets in 30m 00s · 0 running · 0 recent placements",
            (accounts.Square("box", "unchecked"), accounts.Square("pc", "absent")),
        ),
        "cursor-default": ("cursor", None, "no reading · never read", (accounts.Square("box", "unchecked"),)),
        "codex-b": (
            "codex", None, "resets in 2h 30m · 0 running · 0 recent placements",
            (accounts.Square("box", "absent"), accounts.Square("pc", "unchecked")),
        ),
        "cursor-grok-ultra": ("external", "ultra", "ultra · no reading · never read", ()),
    }


@pytest.mark.parametrize(("usage_tables", "unread"), [(False, "no telemetry"), (True, "no reading")],
                         ids=["no-usage-tables", "usage-tables"])
def test_a_declared_unread_cursor_account_is_tracked_and_lists_each_device_doctor_status(
    tmp_path: Path, usage_tables: bool, unread: str
) -> None:
    entries = {e["account"]: e for e in cursor_snapshot(tmp_path, usage_tables=usage_tables)["usage"]["accounts"]}
    cursor = entries["cursor-ultra"]
    assert (cursor["state"], cursor["not_tracked"], cursor["plan"], cursor["label"]) == (
        unread, None, "ultra", "Cursor Ultra")
    assert cursor["doctor"] == [{"device": "box", "status": "ok"}, {"device": "mac", "status": "signed-out"},
                                {"device": "pc", "status": "unreachable"}]
    claude = entries["claude-default"]
    assert (claude["not_tracked"], claude["doctor"]) == (None, [{"device": "box", "status": "unchecked"}])


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_a_declared_cursor_account_row_shows_its_plan_doctor_status_and_why_it_is_not_tracked(
    tmp_path: Path, render: str
) -> None:
    snapshot = _mark_untracked(cursor_snapshot(tmp_path), "cursor-ultra")
    room = _fl_rooms(_fl_headroom(tmp_path, snapshot, render))["Cursor Ultra"]
    assert (room.harness, room.left, room.tone, room.tint, room.lit, room.slots, room.note) == (
        "cursor", "unknown", "muted", floor.TONE_TINT["muted"], 0, 20, f"{UNTRACKED} · never read",
    )
    row = _model(snapshot)["cursor-ultra"]
    assert (row.plan, row.windows, row.squares) == ("ultra", f"ultra · {UNTRACKED} · never read", (
        accounts.Square("box", "ok"), accounts.Square("mac", "signed-out"), accounts.Square("pc", "unreachable"),
    ))


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_a_declared_unread_cursor_account_is_tracked_without_a_reason(tmp_path: Path, render: str) -> None:
    snapshot = _accounts_snapshot(tmp_path, CURSOR_ULTRA)
    entries = {e["account"]: e for e in snapshot["usage"]["accounts"]}
    for account in ("cursor-default", "cursor-ultra"):
        assert (entries[account]["state"], entries[account]["not_tracked"]) == ("no reading", None)
    assert {entries[a]["not_tracked"] for a in ("claude-default", "codex-a", "cursor-grok-ultra")} == {None}
    headroom = _fl_headroom(tmp_path, snapshot, render)
    assert "not tracked" not in headroom
    room = _fl_rooms(headroom)["cursor-ultra"]
    assert (room.harness, room.left, room.tone, room.tint, room.lit, room.slots, room.note) == (
        "cursor", "unknown", "muted", floor.TONE_TINT["muted"], 0, 20, "no reading · never read",
    )
    assert accounts._view(entries["cursor-ultra"], NOW)["windows"] == [("no reading", "muted")] * 2
    row = _model(snapshot)["cursor-ultra"]
    assert (row.plan, row.windows, row.squares) == (
        "ultra", "ultra · no reading · never read", (accounts.Square("box", "absent"), accounts.Square("pc", "unchecked")),
    )


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_an_account_limit_shows_only_on_its_own_row(tmp_path: Path, render: str) -> None:
    snapshot = _accounts_snapshot(tmp_path, limit="codex-a")
    entries = {e["account"]: e for e in snapshot["usage"]["accounts"]}
    assert entries["codex-a"]["limited_until"] == int(NOW + 3600)
    assert entries["codex-b"]["limited_until"] is None and entries["codex-b"]["limit_label"] is None
    rooms = _fl_rooms(_fl_headroom(tmp_path, snapshot, render))
    a, b = rooms["codex-a"], rooms["codex-b"]
    assert (a.left, a.tone, a.tint, a.lit, a.slots) == (
        entries["codex-a"]["limit_label"], "bad", floor.TONE_TINT["bad"], 0, 20,
    )
    assert a.left.startswith("usage limit until ")
    assert (b.left, b.tone, b.lit) == ("80%", "ok", 16)
    assert [r.name for r in rooms.values() if "usage limit" in r.left + r.note] == ["codex-a"]


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
@pytest.mark.parametrize(("done", "failed", "line"), [
    (174, 74, "174 jobs done · 74 failed · 70% of 248 finished"),
    (0, 0, "0 jobs done · 0 failed · no finished jobs yet"),
])
def test_lifetime_is_one_line_of_done_failed_and_success_rate(
    tmp_path: Path, render: str, done: int, failed: int, line: str
) -> None:
    snapshot = _snapshot(tmp_path)
    snapshot["queue"]["totals"].update(done=done, failed=failed)
    rounds = _pan(_mc(tmp_path, snapshot, render, "mc-rp-ship"), "mc-rp-rounds")
    life = re.findall(r'<span class="mc-rp-life">(.*?)</span>', rounds)
    assert [_text(m) for m in life] == [line], rounds
    assert f'<b class="mc-rp-ok">{done}</b>' in life[0] and f'<b class="mc-rp-bad">{failed}</b>' in life[0]


def _shipped(snapshot: dict, rounds: list[int]) -> dict:
    base = next(t for t in snapshot["tickets"] if t["state"] == "merged")
    snapshot["tickets"] = [
        {**base, "ticket_id": str(500 + n), "source": f"#{500 + n}", "state": "merged", "round": r}
        for n, r in enumerate(rounds)
    ]
    return snapshot


def _bars(panel: str) -> list[tuple[str, str, str]]:
    return [
        (label, width, _text(n))
        for label, width, n in re.findall(
            r'<div class="mc-rp-bar"><span class="mc-rp-bk">(.*?)</span><span class="mc-rp-track" aria-hidden="true">'
            r'<span class="mc-rp-fill(?: mc-rp-zero)?" style="width:([\d.]+%)"></span></span>'
            r'<span class="mc-rp-bn">(.*?)</span></div>',
            panel,
        )
    ]


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_revise_rounds_draw_five_bars_on_the_fixture(tmp_path: Path, render: str) -> None:
    panel = _pan(_mc(tmp_path, _snapshot(tmp_path), render, "mc-rp-ship"), "mc-rp-rounds")
    assert '<span class="mc-rp-sub">4 shipped tickets</span>' in panel
    assert _bars(panel) == [
        ("0 rounds", "100.0%", "2 · 50%"),
        ("1 round", "50.0%", "1 · 25%"),
        ("2 rounds", "50.0%", "1 · 25%"),
        ("3 rounds", "0.0%", "0 · 0%"),
        ("4 or more", "0.0%", "0 · 0%"),
    ]


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_revise_rounds_bars_are_proportional_to_the_largest_bucket(tmp_path: Path, render: str) -> None:
    snapshot = _shipped(_snapshot(tmp_path), [0] * 88 + [1] * 71 + [2] * 31 + [3] * 12 + [4, 5, 7, 7])
    panel = _pan(_mc(tmp_path, snapshot, render, "mc-rp-ship"), "mc-rp-rounds")
    assert '<span class="mc-rp-sub">206 shipped tickets</span>' in panel
    assert _bars(panel) == [
        ("0 rounds", "100.0%", "88 · 43%"),
        ("1 round", "80.7%", "71 · 34%"),
        ("2 rounds", "35.2%", "31 · 15%"),
        ("3 rounds", "13.6%", "12 · 6%"),
        ("4 or more", "4.5%", "4 · 2%"),
    ]
    assert panel.count('class="mc-rp-fill mc-rp-zero"') == 1
    assert '<span class="mc-rp-fill mc-rp-zero" style="width:100.0%"></span>' in panel
    bars = panel[panel.index('<div class="mc-rp-bars">') : panel.index('<div class="mc-rp-kvs">')]
    assert re.findall(r"<b[^>]*>", bars) == ['<b class="mc-rp-ok">'] + ["<b>"] * 4
    assert re.search(r"[\w-]+#\d+", panel) is None


def test_revise_rounds_with_no_shipped_ticket(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    snapshot["tickets"] = [t for t in snapshot["tickets"] if t["state"] == "building"]
    rounds = _pan(_inner(_report(snapshot), "mc-rp-ship"), "mc-rp-rounds")
    assert "no shipped tickets yet" in _text(rounds)
    assert "mc-rp-bar" not in rounds


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_who_is_working_is_gone(tmp_path: Path, render: str) -> None:
    snapshot = _snapshot(tmp_path)
    page = _page(snapshot)
    if render == "server":
        assert 'id="working"' not in page
        assert "Who is working now" not in page
    else:
        out = _run_page(tmp_path, snapshot, "efficiency", ["working"])
        assert out["html"]["working"] == "" and out["text"]["working"] == ""


@needs_node
@pytest.mark.parametrize(("readings", "telemetry"), [(True, ()), (False, ()), (True, "WIDE")])
def test_script_twins_match_the_server_render(tmp_path: Path, readings: bool, telemetry: object) -> None:
    snapshot = _snapshot(tmp_path, readings=readings, telemetry=WIDE if telemetry else ())
    pages = render_pages(snapshot)
    twins = (("report", "report.html", ["mc-rp-tiles", "mc-rp-ship", "mc-rp-usage"]),
             ("floor", FLOOR_PAGE, ["fl-headroom"]))
    for page, name, idents in twins:
        out = _run_page(tmp_path, snapshot, page, idents)
        for ident in idents:
            assert out["html"][ident] == _inner(pages[name], ident), ident


LONG_REPO = "maxharris1/the-factory-dashboard-efficiency-page-on-a-phone"
WIDE = tuple(
    {"harness": harness, "repo": LONG_REPO, "tokens_in": 2_635_600_591 + n,
     "tokens_cached": 812_400_000, "tokens_out": 45_200_000, "cost_usd": 12345.675 if n % 2 else None}
    for n, harness in enumerate(["claude", "codex", "claude", "codex", "claude"])
)


def _load(browser: Browser, snapshot: dict, width: int, script: bool, page: str = "efficiency.html") -> None:
    browser.call("Emulation.setScriptExecutionDisabled", value=not script)
    if script:
        browser.open(_page_with_status_stub(snapshot, page), width)
        return
    from lib.dashboard_page import app_css
    bare = Path(browser.tmp.name) / f"bare-{width}.html"
    bare.write_text(
        render_page(snapshot, page).replace('<link rel="stylesheet" href="/app.css">', f"<style>{app_css()}</style>", 1),
        encoding="utf-8",
    )
    browser.call("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=False)
    browser.call("Page.navigate", url=bare.as_uri())
    deadline = time.monotonic() + 30
    while not browser.eval(f"location.href === {json.dumps(bare.as_uri())} && document.readyState === 'complete' "
                           "&& document.fonts.status === 'loaded'"):
        assert time.monotonic() < deadline, f"{bare.name} never loaded"
        time.sleep(0.05)


WIDER_THAN_THE_PAGE = """[].filter.call(document.querySelectorAll('main .panel'), function (n) {
  return n.getBoundingClientRect().right > innerWidth + 0.5;
}).map(function (n) { return n.id; })"""


HEADROOM_VIEWS = """(function () {
  var panel = document.getElementById('headroom').getBoundingClientRect();
  function shown(n) { return getComputedStyle(n).display; }
  return {
    table: shown(document.querySelector('#headroom .ef-scroll')),
    blocks: [].map.call(document.querySelectorAll('#headroom .ef-acct'), function (n) {
      var r = n.getBoundingClientRect();
      return r.width > 0 && r.left >= panel.left && r.right <= panel.right && n.scrollWidth === n.clientWidth;
    }),
    notes: [shown(document.querySelector('.ef-hnote')), shown(document.querySelector('.ef-hnote-ph'))]
  };
})()"""


@needs_chrome
def test_efficiency_has_no_page_scroll_at_375_in_a_browser(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path, telemetry=WIDE)
    assert LONG_REPO in _inner(_page(snapshot), "tokens")
    browser = Browser()
    try:
        for script in (False, True):
            _load(browser, snapshot, 375, script)
            assert browser.eval("document.querySelectorAll('#tokens .ef-scroll > table').length") == 2, script
            assert browser.eval(WIDER_THAN_THE_PAGE) == [], script
            assert browser.eval("document.documentElement.scrollWidth") <= browser.eval("innerWidth"), script
            lefts = browser.eval(
                "[].map.call(document.querySelectorAll('main .panel'), function (n) {"
                " return [n.id, n.getBoundingClientRect().left]; })"
            )
            assert [ident for ident, _ in lefts] == ORDER, script
            assert len({left for _, left in lefts}) == 1, (script, lefts)
            assert browser.eval(HEADROOM_VIEWS) == {
                "table": "none", "blocks": [True] * 3, "notes": ["none", "block"]}, script
    finally:
        browser.close()


TOP_ROW = """(function () {
  var evals = document.getElementById('evals').getBoundingClientRect();
  var cost = document.getElementById('tokens').getBoundingClientRect();
  return {tops: [evals.top, cost.top], widths: [evals.width, cost.width], heights: [evals.height, cost.height]};
})()"""


@needs_chrome
def test_evals_sits_beside_cost_at_three_fifths_of_the_top_row_in_a_browser(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path, telemetry=WIDE)
    browser = Browser()
    try:
        for script in (False, True):
            _load(browser, snapshot, 1440, script)
            row = browser.eval(TOP_ROW)
            share = row["widths"][0] / sum(row["widths"])
            assert row["tops"][0] == row["tops"][1], (script, row)
            assert 0.57 <= share <= 0.63, (script, f"evals share {share:.1%}", row)
            assert row["heights"][0] == row["heights"][1], (script, row)
    finally:
        browser.close()


COST_ROWS = (
    {"harness": "claude", "repo": "maxharris1/cleffy", "tokens_in": 2_000_000_000,
     "tokens_cached": 1_900_000_000, "tokens_out": 30_000_000, "cost_usd": 1057.64},
    {"harness": "codex", "repo": "maxharris1/factory", "tokens_in": 635_600_591,
     "tokens_cached": 510_000_000, "tokens_out": 1_800_000},
)


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_cost_panel_has_four_tiles_in_order(tmp_path: Path, render: str) -> None:
    panel = _render(tmp_path, _snapshot(tmp_path, telemetry=COST_ROWS), render, "tokens")
    stats = re.search(r'<div class="stats">(.*?)</div><h3', panel)
    assert stats, panel
    assert stats.group(1) == (
        '<div class="stat"><b>$1,057.64</b><span>cost</span></div>'
        '<div class="stat"><b>2</b><span>jobs</span></div>'
        '<div class="stat" title="2,635,600,591"><b>2.636B</b><span>tokens in</span>'
        '<div class="cached" title="2.41B of 2.636B tokens in were cached">91% cached</div></div>'
        '<div class="stat" title="31,800,000"><b>31.8M</b><span>tokens out</span></div>'
    )


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
@pytest.mark.parametrize(("tokens_in", "cached", "line"), [
    (200, 101, "51% cached"), (200, 99, "50% cached"), (3, 2, "67% cached"), (5, 0, "0% cached"), (0, 0, None),
])
def test_cached_share_rounds_half_up_and_is_absent_without_tokens_in(
    tmp_path: Path, render: str, tokens_in: int, cached: int, line: str | None
) -> None:
    snapshot = _snapshot(tmp_path, telemetry=({"harness": "claude", "tokens_in": tokens_in,
                                               "tokens_cached": cached, "tokens_out": 7},))
    panel = _render(tmp_path, snapshot, render, "tokens")
    found = re.findall(r'<div class="cached" title="[^"]*">(.*?)</div>', panel)
    assert found == ([line] if line else []), panel


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_a_harness_without_cost_says_no_cost_reported(tmp_path: Path, render: str) -> None:
    tokens = _pan(_mc(tmp_path, _snapshot(tmp_path, telemetry=COST_ROWS), render, "mc-rp-usage"), "mc-rp-tokens")
    assert _costs(tokens) == {"claude": '<b class="mc-rp-v">$1,057.64</b>',
                              "codex": '<b class="mc-rp-v">$459.50 estimated</b>',
                              "all": '<b class="mc-rp-v">$1,517.14 estimated</b>'}, tokens
    assert '<p class="mc-rp-foot">0 jobs with unknown cost</p>' in tokens

    (tmp_path / "unpriced").mkdir()
    unpriced = _snapshot(tmp_path / "unpriced", telemetry=({"harness": "codex"}, {"harness": "cursor"}))
    tiles = _mc(tmp_path, unpriced, render, "mc-rp-tiles")
    cost = re.search(r'<span class="mc-rp-lab">What did it cost\?</span><span class="mc-rp-big">(.*?)</span>'
                     r'<span class="mc-rp-cap">(.*?)</span>', tiles)
    assert cost, tiles
    assert cost.group(1) == "unknown" and cost.group(2).endswith("no harness reports cost"), cost.groups()
    assert "$0.00" not in tiles + _mc(tmp_path, unpriced, render, "mc-rp-usage")

    (tmp_path / "untokened").mkdir()
    untokened = _snapshot(tmp_path / "untokened", telemetry=(
        {"harness": "codex", "tokens_in": 0, "tokens_cached": 0, "tokens_out": 0},))
    tokens = _pan(_mc(tmp_path, untokened, render, "mc-rp-usage"), "mc-rp-tokens")
    unknown = '<span class="mc-rp-v mc-rp-muted">unknown</span>'
    assert _costs(tokens) == {"codex": unknown, "all": unknown}, tokens
    assert '<p class="mc-rp-foot">1 job with unknown cost (codex 1) · 1 report no token usage</p>' in tokens


def _costs(tokens: str) -> dict[str, str]:
    return dict(re.findall(
        r'<div class="mc-rp-g6 mc-rp-tr"><span class="mc-rp-td mc-rp-l"><span class="mc-rp-cl">harness</span>'
        r'<span class="mc-rp-v[^"]*">([^<]*)</span></span>.*?'
        r'<span class="mc-rp-cl">cost</span>(.*?)</span></div>', tokens))


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_per_repo_sits_in_a_closed_details(tmp_path: Path, render: str) -> None:
    panel = _render(tmp_path, _snapshot(tmp_path, telemetry=COST_ROWS), render, "tokens")
    assert re.findall(r"<details[^>]*>", panel) == ["<details>"], panel
    assert panel.index("per harness</h3>") < panel.index("<table>") < panel.index("<details>")
    assert panel.count("<table>") == 2
    repo = re.search(r"<details><summary>per repo</summary>(.*?)</details>", panel)
    assert repo, panel
    assert "<table>" in repo.group(1) and "<th>repo</th>" in repo.group(1)
    assert set(_rows(repo.group(1))) == {"maxharris1/cleffy", "maxharris1/factory"}
    assert "per repo</h3>" not in panel


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_recent_jobs_table_is_gone(tmp_path: Path, render: str) -> None:
    snapshot = _snapshot(tmp_path, telemetry=COST_ROWS)
    assert [row["job"] for row in snapshot["telemetry"]["recent"]] == ["d-job-00", "d-job-00"]
    panel = _render(tmp_path, snapshot, render, "tokens")
    assert "recent jobs" not in _text(panel)
    assert "success; exit 0" not in panel and "d-job-00" not in panel
    assert "<th>job</th>" not in panel and "<th>exit</th>" not in panel


COST_TILES_AND_TABLES = """(function () {
  var tiles = [].map.call(document.querySelectorAll('#tokens .stat'), function (n) {
    var r = n.getBoundingClientRect(); return [n.querySelector('span').textContent, r.left, r.top];
  });
  document.querySelector('#tokens details').open = true;
  var panel = document.getElementById('tokens').getBoundingClientRect();
  var tables = [].map.call(document.querySelectorAll('#tokens table'), function (t) {
    var box = t.parentElement, r = box.getBoundingClientRect();
    return [box.className, getComputedStyle(box).overflowX, t.getBoundingClientRect().height > 0,
            r.left >= panel.left - 0.5 && r.right <= panel.right + 0.5];
  });
  return {tiles: tiles, tables: tables, scroll: document.documentElement.scrollWidth, width: innerWidth};
})()"""


@needs_chrome
def test_cost_tiles_are_two_by_two_at_375_in_a_browser(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path, telemetry=WIDE)
    browser = Browser()
    try:
        for script in (False, True):
            _load(browser, snapshot, 375, script)
            out = browser.eval(COST_TILES_AND_TABLES)
            assert [label for label, _, _ in out["tiles"]] == ["cost", "jobs", "tokens in", "tokens out"], script
            lefts = [round(left, 1) for _, left, _ in out["tiles"]]
            tops = [round(top, 1) for _, _, top in out["tiles"]]
            assert lefts[0] == lefts[2] < lefts[1] == lefts[3], (script, lefts)
            assert tops[0] == tops[1] < tops[2] == tops[3], (script, tops)
            assert out["tables"] == [["ef-scroll", "auto", True, True]] * 2, (script, out["tables"])
            assert out["scroll"] <= out["width"], (script, out)
    finally:
        browser.close()


TILE_VALUES = """(function () {
  return [].map.call(document.querySelectorAll('#tokens .stat'), function (tile) {
    tile.scrollIntoView({block: 'center'});
    var value = tile.querySelector('b'), range = document.createRange();
    range.selectNodeContents(value);
    var box = tile.getBoundingClientRect(), style = getComputedStyle(tile);
    var left = box.left + parseFloat(style.paddingLeft), right = box.right - parseFloat(style.paddingRight);
    var rects = [].slice.call(range.getClientRects());
    var lines = rects.map(function (r) { return Math.round(r.top); })
      .filter(function (top, i, all) { return all.indexOf(top) === i; }).length;
    var spill = rects.filter(function (r) { return r.left < left - 0.5 || r.right > right + 0.5; }).length;
    var end = rects[rects.length - 1], probe = document.elementFromPoint(end.right - 1, (end.top + end.bottom) / 2);
    return [tile.querySelector('span').textContent, value.textContent, spill, lines, value.contains(probe),
            parseFloat(getComputedStyle(value).fontSize)];
  });
})()"""
BIG_COST = tuple({**row, "cost_usd": 617_283.9 if row["cost_usd"] else None} for row in WIDE)


@needs_chrome
@pytest.mark.parametrize("width", [320, 375, 699, 700, 1440])
def test_cost_tile_values_stay_whole_inside_their_tiles_in_a_browser(tmp_path: Path, width: int) -> None:
    (tmp_path / "big").mkdir()
    cases = {"$24,691.35": _snapshot(tmp_path, telemetry=WIDE),
             "$1,234,567.80": _snapshot(tmp_path / "big", telemetry=BIG_COST)}
    browser = Browser()
    try:
        for cost, snapshot in cases.items():
            for script in (False, True):
                _load(browser, snapshot, width, script)
                tiles = browser.eval(TILE_VALUES)
                where = (cost, script, tiles)
                assert [(label, value) for label, value, *_ in tiles][:2] == [("cost", cost), ("jobs", "5")], where
                for label, value, spill, lines, visible, size in tiles:
                    assert spill == 0 and visible, (label, where)
                    assert size >= 14, (label, where)
                    if cost == "$24,691.35":
                        assert lines == 1, (label, where)
    finally:
        browser.close()


TOPS ="""(function () {
  var out = {};
  [].forEach.call(document.querySelectorAll('main .panel'), function (n) { out[n.id] = n.getBoundingClientRect().top; });
  return out;
})()"""


@needs_chrome
def test_efficiency_rows_at_1440_in_a_browser(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    browser = Browser()
    try:
        for script in (False, True):
            _load(browser, snapshot, 1440, script)
            top = browser.eval(TOPS)
            assert top["evals"] == top["tokens"] > top["balance"] > top["headroom"], (script, top)
            assert top["jobs-lifetime"] > top["rounds"] == top["savings"] > top["tokens"], (script, top)
            browser.eval("location.hash = '#headroom'")
            assert browser.eval("document.querySelector(':target').id") == "headroom", script
            assert browser.eval(HEADROOM_VIEWS) == {
                "table": "block", "blocks": [False] * 3, "notes": ["block", "none"]}, script
    finally:
        browser.close()


def test_efficiency_parts_carry_no_motion_of_their_own() -> None:
    assert "@keyframes" not in report.CSS and "animation" not in report.CSS
    assert "transition" not in report.CSS


def test_panels_are_in_the_artboard_order(tmp_path: Path) -> None:
    page = _page(_snapshot(tmp_path))
    found = [page.index(f'id="{ident}"') for ident in ORDER]
    assert found == sorted(found)
    rows = re.findall(r'<div class="ef-row">((?:<div style="[^"]*">.*?</section></div>)?.*?</section>)</div>',
                      _section(page, "hud"))
    assert [re.findall(r'<section class="[^"]*" id="([^"]+)"', row) for row in rows] == [
        ["headroom"], ["balance"], ["evals", "tokens"], ["rounds", "savings"],
    ]


def test_an_empty_factory_renders_every_panel(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    make_db(db)
    snapshot = collect_snapshot(db, tmp_path / "poll.log", now=NOW)
    pages = render_pages(snapshot)
    page = pages["report.html"]
    for ident in ("week", "tiles", "ship", "usage", "models", "digest", "scorecard", "measures"):
        assert f'id="mc-rp-{ident}"' in page, ident
    assert "no shipped tickets yet" in page and "no finished jobs yet" in page
    assert 'id="fl-headroom"' in pages[FLOOR_PAGE]


SHARED = (
    "orch_host: box\n"
    "accounts:\n"
    "  - {id: claude-a, harness: claude}\n"
    "  - {id: claude-b, harness: claude, plan: max, signed_in_on: [box, pc], max_jobs: 2}\n"
    "devices:\n"
    "  - name: box\n    local: true\n    slot_max: 3\n    home: /home/{bot}\n    harnesses:\n"
    "      claude: {bot: claude-bot, account: claude-a}\n"
    "  - name: pc\n    slot_max: 2\n    tailscale_name: pc\n    workdir_root: /w\n    factory_root: /f\n"
    "    ssh_alias: pc-{bot}\n    home: /home/{bot}\n    harnesses:\n      claude: {bot: claude-bot, account: claude-a}\n"
)


def _shared_snapshot(tmp_path: Path) -> dict:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute(usage_readings.ACCOUNT_READINGS_DDL)
        for account, five_hour, seven_day in (("claude-a", 0.4, 0.2), ("claude-b", 0.7, 0.1)):
            usage_readings.store(
                connection, harness="claude", bot="claude-bot", device="box", job_id="j", account=account,
                own_login=account == "claude-a",
                readings=[Reading("five_hour", five_hour, int(NOW + 7500), NOW - 60),
                          Reading("seven_day", seven_day, int(NOW + 86400), NOW - 60)])
        connection.execute(
            "CREATE TABLE device_slots (job_id TEXT PRIMARY KEY, device TEXT NOT NULL, harness TEXT NOT NULL, "
            "os_user TEXT NOT NULL, placed_at REAL NOT NULL, account TEXT)")
        connection.executemany(
            "INSERT INTO device_slots VALUES (?, ?, 'claude', 'claude-bot', ?, ?)",
            [("on-box-b", "box", NOW - 30, "claude-b"), ("on-pc-legacy", "pc", NOW - 30, None),
             ("on-box-a", "box", NOW - 30, "claude-a")])
        account_doctor.ensure_table(connection)
        connection.executemany(
            f"INSERT INTO {account_doctor.TABLE} (account, device, status, checked_at) VALUES (?, ?, ?, ?)",
            [("claude-b", "box", "ok", NOW - 60), ("claude-b", "pc", "signed-out", NOW - 60)])
    return collect_snapshot(db, log, now=NOW, machines_path=_machines(tmp_path, SHARED))


def test_each_account_carries_its_running_jobs_cap_and_devices_from_the_placement_read(tmp_path: Path) -> None:
    entries = {e["account"]: e for e in _shared_snapshot(tmp_path)["usage"]["accounts"]}
    assert list(entries) == ["claude-a", "claude-b"]
    assert {k: entries["claude-a"][k] for k in ("running", "max_jobs", "signed_in", "running_on")} == {
        "running": 2, "max_jobs": None, "signed_in": ["box", "pc"], "running_on": ["box", "pc"]}
    assert {k: entries["claude-b"][k] for k in ("running", "max_jobs", "signed_in", "running_on")} == {
        "running": 1, "max_jobs": 2, "signed_in": ["box"], "running_on": ["box"]}


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_two_claude_accounts_on_shared_devices_render_one_row_each(tmp_path: Path, render: str) -> None:
    snapshot = _shared_snapshot(tmp_path)
    rooms = _fl_rooms(_fl_headroom(tmp_path, snapshot, render))
    assert list(rooms) == ["claude-a", "claude-b"]
    assert {name: (r.harness, r.left, r.tone, r.tint, r.lit, r.slots, r.note) for name, r in rooms.items()} == {
        "claude-a": ("claude", "60%", "ok", floor.TONE_TINT["ok"], 12, 20,
                     "resets in 2h 05m · 2 running · 0 recent placements"),
        "claude-b": ("claude", "30%", "warn", floor.TONE_TINT["warn"], 6, 20,
                     "resets in 2h 05m · 1 running · 0 recent placements"),
    }
    entries = {e["account"]: e for e in snapshot["usage"]["accounts"]}
    assert accounts._view(entries["claude-a"], NOW)["windows"] == [("40% used", None), ("20% used", None)]
    assert accounts._view(entries["claude-b"], NOW)["windows"] == [("70% used", None), ("10% used", None)]
    model = _model(snapshot)
    assert {acc: (row.plan, row.windows, row.squares) for acc, row in model.items()} == {
        "claude-a": (None, "resets in 2h 05m · 2 running · 0 recent placements",
                     (accounts.Square("box", "unchecked"), accounts.Square("pc", "unchecked"))),
        "claude-b": ("max", "max · resets in 2h 05m · 1 running · 0 recent placements",
                     (accounts.Square("box", "ok"), accounts.Square("pc", "signed-out"))),
    }


def test_a_recorded_cursor_reading_makes_the_cursor_row_tracked(tmp_path: Path) -> None:
    entries = {e["account"]: e for e in recorded_cursor_snapshot(tmp_path)["usage"]["accounts"]}
    cursor = entries["cursor-ultra"]
    assert (cursor["state"], cursor["not_tracked"], cursor["source"]) == ("ok", None, "usage record")
    assert cursor["seven_day"] == {"used": 0.01, "resets_at": CURSOR_RESET, "observed_at": NOW - 60, "state": "ok"}
    assert cursor["five_hour"]["state"] == "no reading"
    assert cursor["headroom"] == 0.99
    assert (cursor["devices"], cursor["bots"], cursor["bot"]) == (["box", "mac", "pc"], ["cursor-bot"], "cursor-bot")
    assert "external" not in cursor["devices"] and "cursor-ultra" not in cursor["bots"]


STALE_AT = NOW - usage_readings.STALE_SECONDS - 3600


def _cursor_entry(snapshot: dict) -> dict:
    return next(e for e in snapshot["usage"]["accounts"] if e["account"] == "cursor-ultra")


def test_an_old_recorded_cursor_reading_keeps_its_percent_marked_stale(tmp_path: Path) -> None:
    cursor = _cursor_entry(recorded_cursor_snapshot(tmp_path, used="0.31", observed_at=STALE_AT))
    assert (cursor["state"], cursor["not_tracked"], cursor["headroom"]) == ("stale", None, None)
    assert cursor["seven_day"] == {"used": 0.31, "resets_at": CURSOR_RESET, "observed_at": STALE_AT, "state": "stale"}
    assert (cursor["observed_at"], cursor["age_seconds"]) == (STALE_AT, 90_000)


def test_a_fresh_recorded_cursor_reading_stays_ok_with_its_percent(tmp_path: Path) -> None:
    cursor = _cursor_entry(recorded_cursor_snapshot(tmp_path, used="0.31", observed_at=NOW - 3600))
    assert (cursor["state"], cursor["headroom"]) == ("ok", 0.69)
    assert cursor["seven_day"] == {"used": 0.31, "resets_at": CURSOR_RESET, "observed_at": NOW - 3600, "state": "ok"}


def test_a_recorded_cursor_window_that_has_reset_still_blanks(tmp_path: Path) -> None:
    cursor = _cursor_entry(recorded_cursor_snapshot(
        tmp_path, used="0.31", observed_at=NOW - 8 * 86_400, resets_at=int(NOW - 3600)))
    assert (cursor["seven_day"]["state"], cursor["seven_day"]["used"]) == ("stale", None)


def test_stale_cursor_exception_keeps_used_and_leaves_headroom_null(tmp_path: Path) -> None:
    cursor = _cursor_entry(recorded_cursor_snapshot(tmp_path, used="0.31", observed_at=STALE_AT))
    assert (cursor["seven_day"]["state"], cursor["seven_day"]["used"], cursor["headroom"]) == ("stale", 0.31, None)


def test_a_fresh_cursor_window_beside_a_stale_one_is_the_headroom(tmp_path: Path) -> None:
    db, machines = cursor_world(tmp_path, usage_tables=True)
    record_cursor(db, machines, window="weekly", used="0.31", observed_at=STALE_AT)
    record_cursor(db, machines, window="five_hour", used="0.20", observed_at=NOW - 60, resets_at=int(NOW + 3600))
    cursor = _cursor_entry(collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines))
    assert (cursor["seven_day"]["state"], cursor["seven_day"]["used"]) == ("stale", 0.31)
    assert (cursor["five_hour"]["state"], cursor["five_hour"]["used"], cursor["headroom"]) == ("ok", 0.2, 0.8)


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_a_stale_recorded_cursor_row_shows_its_percent_muted_with_its_age(tmp_path: Path, render: str) -> None:
    snapshot = recorded_cursor_snapshot(tmp_path, used="0.31", observed_at=STALE_AT)
    assert accounts._view(_cursor_entry(snapshot), NOW)["windows"] == [
        ("no reading", "muted"), ("31% used · stale, read 1d 1h ago", "muted"),
    ]
    room = _fl_rooms(_fl_headroom(tmp_path, snapshot, render))["Cursor Ultra"]
    assert (room.harness, room.left, room.tone, room.tint, room.lit, room.slots, room.note) == (
        "cursor", "unknown", "muted", floor.TONE_TINT["muted"], 0, 20, "no reading · read 1d 1h ago",
    )
    row = _model(snapshot)["cursor-ultra"]
    assert (row.plan, row.windows) == ("ultra", "ultra · no reading · read 1d 1h ago")


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_a_stale_recorded_cursor_window_shows_no_live_room_in_the_balance_table(tmp_path: Path, render: str) -> None:
    snapshot = recorded_cursor_snapshot(tmp_path, used="0.31", observed_at=STALE_AT)
    balance = _render(tmp_path, snapshot, render, "balance")
    (row,) = [row for row in re.findall(r"<tr[^>]*>(.*?)</tr>", balance, re.S) if "Cursor Ultra" in row]
    assert '<td class="bl-v muted">stale</td>' in row and "69%" not in row


@pytest.mark.parametrize("render", ["server", pytest.param("script", marks=needs_node)])
def test_a_recorded_cursor_row_shows_its_meter_not_the_muted_row(tmp_path: Path, render: str) -> None:
    snapshot = recorded_cursor_snapshot(tmp_path)
    headroom = _fl_headroom(tmp_path, snapshot, render)
    assert "not tracked" not in headroom
    room = _fl_rooms(headroom)["Cursor Ultra"]
    assert (room.harness, room.left, room.tone, room.tint, room.lit, room.slots, room.note) == (
        "cursor", "99%", "neutral", floor.TONE_TINT["neutral"], 20, 20,
        "7-day only · resets in 3d 0h · 0 running · 0 recent placements",
    )
    assert accounts._view(_cursor_entry(snapshot), NOW)["windows"] == [("no reading", "muted"), ("1% used", None)]
    row = _model(snapshot)["cursor-ultra"]
    assert (row.plan, row.windows, row.squares) == (
        "ultra", "ultra · 7-day only · resets in 3d 0h · 0 running · 0 recent placements",
        (accounts.Square("box", "ok"), accounts.Square("mac", "signed-out"), accounts.Square("pc", "unreachable")),
    )
