from __future__ import annotations

import ast
import importlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PAGES_DIR = REPO_ROOT / "lib" / "dashboard_pages"
PAGES_PKG = ("lib", "dashboard_pages")
JS_DIR = REPO_ROOT / "lib" / "dashboard_static" / "js"

LEGACY_MODULES = frozenset({
    "system", "efficiency", "settings", "evals", "ticket_detail", "journey_canvas", "lanes", "cockpit",
})
DECOUPLED_MODULES = ("machine", "story", "report", "accounts", "floor", "slots", "ci", "backlog")
TOUCHED_MODULES = (
    "lib.dashboard_pages.machine", "lib.dashboard_pages.system",
    "lib.dashboard_pages.story", "lib.dashboard_pages.ticket_detail",
    "lib.dashboard_pages.journey_canvas",
    "lib.dashboard_pages.report", "lib.dashboard_pages.evals",
    "lib.dashboard_pages.efficiency", "lib.dashboard_pages.accounts",
    "lib.dashboard_pages.floor", "lib.dashboard_pages.settings",
    "lib.dashboard_pages.shell", "lib.dashboard_pages.usage_chip",
    "lib.dashboard_pages.slots", "lib.dashboard_pages.lanes",
    "lib.dashboard_pages.ci",
    "lib.dashboard_pages.backlog", "lib.dashboard_pages.cockpit",
    "lib.dashboard_page",
)
SYSTEM_REEXPORTS = (
    "_LOG_KINDS", "_log_kinds", "_ANCHOR", "_matrix_key",
    "_valid_anchor", "_BROKEN_STATES", "broken_items", "_no_waiter_text",
)
TICKET_DETAIL_REEXPORTS = (
    "PANELS", "_no_ticket", "VERBS", "HB_TONE", "HEARTBEAT_TONE", "TRACKER_NAMES", "PHONE",
    "EXPOSURE_FIELDS", "LIVE_KINDS", "RECORD_FLAGS", "ROW_FROM_TICKET", "SECTION_ORDER", "_ENDED",
    "TICKET_KINDS", "HOW", "END_PHASES", "STOP_TINT", "END_TINT", "JOURNEY_SUB", "JOURNEY_TAP",
)
JOURNEY_CANVAS_REEXPORTS = ("LANE", "TINT", "STOP")
EFFICIENCY_REEXPORTS = (
    "METER_CELLS", "WINDOWS", "WINDOW_NAMES", "_half_up", "_tone", "_window_cell", "_name",
)
SETTINGS_REEXPORTS = ("SIGNIN_HARNESSES", "SIGNIN_REMIND")
SYSTEM_ACCOUNTS_REEXPORTS = ("_project_line",)
LANES_REEXPORTS = (
    "TILE_STATE", "GLYPH_ORDER", "verb_at", "_letters", "_tone",
    "ATTENTION_CHIPS", "_device_chip", "_slot", "_held_tile", "_idle_tile",
    "QUEUE_TINT", "INTAKE_GROUP", "FED_TODAY_SECONDS",
    "lane_devices", "probe_down", "IntakeGroups", "intake_groups",
)


def _legacy_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = tuple(alias.name.split("."))
                if parts[:2] == PAGES_PKG and len(parts) >= 3 and parts[2] in LEGACY_MODULES:
                    found.append(f"L{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = tuple(node.module.split(".")) if node.module else ()
            if node.level == 0:
                base = mod
            elif node.level - 1 <= len(PAGES_PKG):
                base = PAGES_PKG[: len(PAGES_PKG) - (node.level - 1)] + mod
            else:
                continue
            if base[:2] == PAGES_PKG and len(base) >= 3 and base[2] in LEGACY_MODULES:
                found.append(f"L{node.lineno}: from {'.' * node.level}{node.module or ''} import ...")
            elif base == PAGES_PKG:
                for alias in node.names:
                    if alias.name in LEGACY_MODULES:
                        found.append(f"L{node.lineno}: from {'.' * node.level}{node.module or ''} import {alias.name}")
    return found


@pytest.mark.parametrize("mod", DECOUPLED_MODULES)
def test_no_legacy_imports(mod: str) -> None:
    hits = _legacy_imports(PAGES_DIR / f"{mod}.py")
    assert hits == [], f"{mod}.py imports legacy modules: {hits}"


@pytest.mark.parametrize("module", TOUCHED_MODULES)
def test_fresh_import(module: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, f"import {module} failed:\n{proc.stderr}"


@pytest.mark.parametrize(("legacy_name", "owner_name", "symbols"), [
    pytest.param("system", "machine", SYSTEM_REEXPORTS, id="system-machine"),
    pytest.param("ticket_detail", "story", TICKET_DETAIL_REEXPORTS, id="ticket_detail-story"),
    pytest.param("journey_canvas", "story", JOURNEY_CANVAS_REEXPORTS, id="journey_canvas-story"),
    pytest.param("efficiency", "accounts", EFFICIENCY_REEXPORTS, id="efficiency-accounts"),
    pytest.param("settings", "accounts", SETTINGS_REEXPORTS, id="settings-accounts"),
    pytest.param("system", "accounts", SYSTEM_ACCOUNTS_REEXPORTS, id="system-accounts"),
    pytest.param("lanes", "slots", LANES_REEXPORTS, id="lanes-slots"),
])
def test_reexport_identity(legacy_name: str, owner_name: str, symbols: tuple[str, ...]) -> None:
    legacy = importlib.import_module(f"lib.dashboard_pages.{legacy_name}")
    owner = importlib.import_module(f"lib.dashboard_pages.{owner_name}")
    for name in symbols:
        assert hasattr(owner, name), f"{owner_name} missing {name}"
        assert getattr(legacy, name) is getattr(owner, name), f"{legacy_name}.{name} is not {owner_name}.{name}"


def test_journey_canvas_script_reexport_identity() -> None:
    journey_canvas = importlib.import_module("lib.dashboard_pages.journey_canvas")
    story = importlib.import_module("lib.dashboard_pages.story")
    assert journey_canvas.SCRIPT is story.JOURNEY_SCRIPT


def test_efficiency_view_delegates_to_accounts_and_honors_tone_patch(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = importlib.import_module("lib.dashboard_pages.accounts")
    efficiency = importlib.import_module("lib.dashboard_pages.efficiency")
    entry = {
        "account": "acct-1",
        "label": None,
        "state": "ok",
        "limit_label": None,
        "headroom": 0.8,
        "five_hour": {"state": "ok", "used": 0.2, "resets_at": 1600.0},
        "seven_day": {"state": "ok", "used": 0.1, "resets_at": 5000.0},
    }
    now = 1000.0

    baseline = efficiency._view(entry, now)
    assert baseline == accounts._view(entry, now)
    assert baseline["tone"] == "ok"

    monkeypatch.setattr(efficiency, "_tone", lambda _room: "warn")
    assert efficiency._view(entry, now)["tone"] == "warn"
    assert accounts._view(entry, now)["tone"] == "ok"

    monkeypatch.setattr(accounts, "_tone", lambda _room: "bad")
    assert accounts._view(entry, now)["tone"] == "bad"


_JS_TOKEN = re.compile(
    r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`|\bfunction\s+\w+|\w+|\S", re.S
)


def _js_top_level_names(path: Path) -> set[str]:
    tokens = _JS_TOKEN.findall(path.read_text(encoding="utf-8"))
    top = sum(tok in ("{", "(", "[") for tok in tokens) - sum(tok in ("}", ")", "]") for tok in tokens)
    names: set[str] = set()
    depth, in_var, expect = 0, False, False
    for tok in tokens:
        if tok in ("{", "(", "["):
            depth += 1
        elif tok in ("}", ")", "]"):
            depth -= 1
            if depth < top:
                names.clear()
        elif depth == top and tok.startswith("function") and tok[8:9].isspace():
            names.add(tok.split()[1])
        elif depth == top and tok == "var":
            in_var = expect = True
        elif depth == top and in_var and tok in (",", ";"):
            in_var = expect = tok == ","
        elif expect and re.fullmatch(r"[A-Za-z_$][\w$]*", tok):
            names.add(tok)
            expect = False
    return names


def test_story_core_and_ticket_detail_js_bindings_are_disjoint() -> None:
    from lib.dashboard_pages import story

    core = _js_top_level_names(JS_DIR / "story_core.js")
    detail = _js_top_level_names(JS_DIR / "ticket_detail.js")
    assert not core & detail, sorted(core & detail)
    assert {"DETAIL", "SEL", "journeys", "reducedMotion", "phoneQuery", "journeyResize", "whoTint", "holdsStill", "TILES", "ageTile", "troubleChips", "trackerText", "trackerSpan"} <= core
    assert {"chartScroll", "flowModel"} <= detail
    assert story.SCRIPT_CORE.startswith(story.JOURNEY_SCRIPT)
    assert not re.search(r"__[A-Z]+__", story.SCRIPT_CORE)



@pytest.mark.parametrize("legacy", ["efficiency.js", "telemetry.js"])
@pytest.mark.parametrize("owner", ["common_head.js", "accounts.js"])
def test_efficiency_and_telemetry_js_bindings_are_disjoint(legacy: str, owner: str) -> None:
    shared = _js_top_level_names(JS_DIR / legacy) & _js_top_level_names(JS_DIR / owner)
    assert not shared, sorted(shared)


def test_shared_headroom_and_format_helpers_live_in_mc_scripts() -> None:
    head = _js_top_level_names(JS_DIR / "common_head.js")
    assert {"el", "num", "pad", "halfUp", "tenths", "usd", "TOKEN_UNITS", "compactCount"} <= head
    assert "FONTS" not in head
    assert {"WINDOWS", "WINDOW_NAMES", "METER_CELLS", "usageTone", "accountName", "accountView"} <= (
        _js_top_level_names(JS_DIR / "accounts.js")
    )


def test_slots_and_lanes_js_bindings_are_disjoint() -> None:
    import lib.dashboard_page as dashboard_page
    from lib.dashboard_pages import lanes, slots

    slots_names = _js_top_level_names(JS_DIR / "slots.js")
    lanes_names = _js_top_level_names(JS_DIR / "lanes.js")
    assert not slots_names & lanes_names, sorted(slots_names & lanes_names)
    assert {
        "LANES", "LANES_MQ", "lanesStill", "probeDown", "deviceChip", "verbAt", "letters",
        "tileAnims", "tileTick", "tileFrame", "intakeGroups",
    } <= slots_names
    assert {"queueSpeed", "queueLane", "renderLanes", "renderIntake"} <= lanes_names
    assert not re.search(r"__[A-Z]+__", slots.SCRIPT)
    table = slots.slots_table()
    assert set(table) == {"tiles", "attention", "glyph", "intake_group", "fed_today"}
    assert all(table[k] == lanes.lanes_table()[k] for k in table)
    assert slots.SCRIPT + lanes.SCRIPT in dashboard_page.SCRIPT
    lanes_js = (JS_DIR / "lanes.js").read_text(encoding="utf-8")
    assert "Object.assign(LANES, __LANES__);" in lanes_js
    assert "var LANES" not in lanes_js


def test_backlog_waits_on_you_matches_cockpit_inbox_tickets() -> None:
    backlog = importlib.import_module("lib.dashboard_pages.backlog")
    cockpit = importlib.import_module("lib.dashboard_pages.cockpit")

    matching = [
        {"repo": "org/app", "ticket_id": "1", "state": "waiting-max"},
        {"repo": "org/app", "ticket_id": "2", "state": "awaiting-ok", "pr": 20},
        {"repo": "org/app", "ticket_id": "3", "state": "merge-queue", "wait": {"why": "awaiting-ok"}},
        {"repo": "org/app", "ticket_id": "4", "state": "merge-queue", "wait": {"why": "visual-qa-review"}, "source": "#40"},
    ]
    non_matching = [
        {"repo": "org/app", "ticket_id": "5", "state": "building"},
        {"repo": "org/app", "ticket_id": "6", "state": "review"},
        {"repo": "org/app", "ticket_id": "7", "state": "merge-queue", "wait": {"why": "ci"}},
        {"repo": "org/app", "ticket_id": "8", "state": "merge-queue", "wait": "not-a-dict"},
        {"repo": "org/app", "ticket_id": "9", "state": "merge-queue", "wait": None},
    ]

    valid_snap = {"tickets": [*matching, *non_matching]}
    assert {id(r) for r in backlog._waits_on_you_rows(valid_snap)} == {id(r) for r in cockpit.inbox_tickets(valid_snap)}
    assert {r["ticket_id"] for r in backlog._waits_on_you_rows(valid_snap)} == {"1", "2", "3", "4"}
    assert backlog._context(valid_snap, []).you == {
        k for r in cockpit.inbox_tickets(valid_snap) for k in backlog._row_keys(r)
    }

    mixed_snap = {"tickets": [None, "bad", *matching, *non_matching]}
    assert {id(r) for r in backlog._waits_on_you_rows(mixed_snap)} == {id(r) for r in cockpit.inbox_tickets(mixed_snap)}

    for empty_snap in ({}, {"tickets": []}, {"tickets": None}):
        assert backlog._waits_on_you_rows(empty_snap) == []
        assert cockpit.inbox_tickets(empty_snap) == []
