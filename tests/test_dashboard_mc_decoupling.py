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
    "activity", "tickets", "shell", "counts", "routing", "routing_editor", "usage_chip",
})
DECOUPLED_MODULES = (
    "machine", "story", "report", "accounts", "floor", "slots", "ci", "backlog", "tickets2",
    "mc_shell", "inbox", "common",
)
TOUCHED_MODULES = (
    "lib.dashboard_pages.machine", "lib.dashboard_pages.system",
    "lib.dashboard_pages.story", "lib.dashboard_pages.ticket_detail",
    "lib.dashboard_pages.journey_canvas",
    "lib.dashboard_pages.report", "lib.dashboard_pages.evals",
    "lib.dashboard_pages.efficiency", "lib.dashboard_pages.accounts",
    "lib.dashboard_pages.floor", "lib.dashboard_pages.settings",
    "lib.dashboard_pages.shell", "lib.dashboard_pages.mc_shell", "lib.dashboard_pages.usage_chip",
    "lib.dashboard_pages.slots", "lib.dashboard_pages.lanes",
    "lib.dashboard_pages.ci",
    "lib.dashboard_pages.backlog", "lib.dashboard_pages.cockpit",
    "lib.dashboard_pages.activity", "lib.dashboard_pages.tickets", "lib.dashboard_pages.tickets2",
    "lib.dashboard_pages.mc_shell",
    "lib.dashboard_page",
)
SYSTEM_REEXPORTS = (
    "_LOG_KINDS", "_log_kinds", "_ANCHOR", "_matrix_key",
    "_valid_anchor", "_BROKEN_STATES", "broken_items", "_no_waiter_text",
    "_POLL_STATE", "_BUDGET_STATE", "version_drift",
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
ACTIVITY_REEXPORTS = ("_VERDICT", "RELAY_WINDOW", "_NEEDS_ME")
TICKETS_REEXPORTS = (
    "GLYPH_TINT", "PHASE_GLYPH", "WAITING", "CARD_KINDS", "CAP", "SHELF_NEWEST", "SHELF_PHONE", "SHELF_PAGE",
    "STOPPED_WINDOW_SECONDS", "FIND_MAX", "JOB_CHIPS", "_WAIT_TINT", "_EMPTY", "COLUMNS", "COLUMN_NAMES",
    "_phase_glyph", "board_constants", "phase_table",
    "_key", "_join", "_first", "_kind", "_rank", "_closed_long_ago", "_ship_rank", "board",
)
SHELL_REEXPORTS = (
    "STATUS_LINKS", "STATUS_ABSENT_LINK", "shell_table", "_segment", "status_segments",
    "header_load", "_band", "_statusline", "document",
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
    pytest.param("activity", "tickets2", ACTIVITY_REEXPORTS, id="activity-tickets2"),
    pytest.param("tickets", "tickets2", TICKETS_REEXPORTS, id="tickets-tickets2"),
    pytest.param("shell", "mc_shell", SHELL_REEXPORTS, id="shell-mc_shell"),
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


def test_shell_count_reexport_identity() -> None:
    shell = importlib.import_module("lib.dashboard_pages.shell")
    mc_shell = importlib.import_module("lib.dashboard_pages.mc_shell")
    assert shell._count is mc_shell._fmt_count
    assert shell._count is not mc_shell._count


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
    r"//[^\n]*|/\*.*?\*/|(?<== )/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n])+/[a-z]*|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`|\bfunction\s+\w+|\w+|\S", re.S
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
    assert {
        "DETAIL", "SEL", "journeys", "reducedMotion", "phoneQuery", "journeyResize", "whoTint", "holdsStill",
        "TILES", "ageTile", "troubleChips", "trackerText", "trackerSpan",
        "stateLine", "startedClock", "endedClock", "shippedLine", "stoppedClock", "stoppedLine", "LINES", "hero", "jdPanel", "keepOpen",
        "legendItem", "shippedDur", "nowDur", "stepName", "legendWho", "reasonOf", "fillCaption", "journeyPanel", "nextPanel",
        "selection", "pick", "fitJourney", "fitJourneys", "placeHits", "drawOne", "journeyFrame",
        "recordBase", "isFamilyMember", "familyKeys", "familyMatch", "recordSafe", "keyAmbiguous", "fnv32", "qaField", "qaHistoryRev", "qaStale", "usableQa", "liveRecord",
        "ticketRow", "PICK", "recordRow", "sameTicket", "resolveTicket", "RECORDS", "trackedInStatus", "recordsBehind", "recordPending", "recordNeedsRefresh", "loadRecords",
        "detailContext", "wireJourney", "heroStrip", "heroTags", "noTicket",
    } <= core
    assert {"chartScroll", "flowModel"} <= detail
    assert story.SCRIPT_CORE.startswith(story.JOURNEY_SCRIPT)
    assert not re.search(r"__[A-Z]+__", story.SCRIPT_CORE)


def test_story_and_story_core_read_no_ticket_detail_js_binding_but_flow_model() -> None:
    detail = _js_top_level_names(JS_DIR / "ticket_detail.js")
    for name in ("story.js", "story_core.js"):
        toks = _JS_TOKEN.findall((JS_DIR / name).read_text(encoding="utf-8"))
        refs = {tok for i, tok in enumerate(toks) if tok in detail and (i == 0 or toks[i - 1] != ".")}
        assert refs <= {"flowModel"}, f"{name} reads ticket_detail.js bindings: {sorted(refs - {'flowModel'})}"


SHELL_TO_MC_SHELL = frozenset({
    "laneDevices", "headerLoad", "renderBand", "versionDrift", "agedHealth",
    "segment", "present", "statusSegments", "renderStatusLine",
})
SYSTEM_HEALTH_TO_MC_SHELL = frozenset({"POLL_STATE", "BUDGET_STATE"})


def test_shell_and_mc_shell_js_bindings_are_disjoint() -> None:
    shell = _js_top_level_names(JS_DIR / "shell.js")
    mc = _js_top_level_names(JS_DIR / "mc_shell.js")
    assert not shell & mc, sorted(shell & mc)
    assert SHELL_TO_MC_SHELL <= mc


def test_system_health_and_mc_shell_js_bindings_are_disjoint() -> None:
    health = _js_top_level_names(JS_DIR / "system_health.js")
    mc = _js_top_level_names(JS_DIR / "mc_shell.js")
    assert not health & mc, sorted(health & mc)
    assert SYSTEM_HEALTH_TO_MC_SHELL <= mc


SYSTEM_COMPONENTS_TO_MACHINE = frozenset({"BROKEN_STATES", "matrixKey", "validAnchor", "noWaiterText", "brokenItems"})
SYSTEM_LOG_TO_MACHINE = frozenset({"LOG_KINDS", "logKinds"})
SETTINGS_TO_MACHINE = frozenset({"stValue"})
SYSTEM_LOG_TO_ACCOUNTS = frozenset({"projectLine"})
SETTINGS_TO_COMMON_HEAD = frozenset({"stCount"})
COCKPIT_TO_SESSION_DRAWER = frozenset({"CK_QA_PATH", "ckSafeQaUrl", "ckRunUrl", "ckMediaUrl", "ckMediaGallery"})


@pytest.mark.parametrize(("legacy", "owner", "moved"), [
    pytest.param("system_components.js", "machine.js", SYSTEM_COMPONENTS_TO_MACHINE, id="system_components-machine"),
    pytest.param("system_log.js", "machine.js", SYSTEM_LOG_TO_MACHINE, id="system_log-machine"),
    pytest.param("settings.js", "machine.js", SETTINGS_TO_MACHINE, id="settings-machine"),
    pytest.param("system_log.js", "accounts.js", SYSTEM_LOG_TO_ACCOUNTS, id="system_log-accounts"),
    pytest.param("settings.js", "common_head.js", SETTINGS_TO_COMMON_HEAD, id="settings-common_head"),
    pytest.param("cockpit.js", "session_drawer.js", COCKPIT_TO_SESSION_DRAWER, id="cockpit-session_drawer"),
])
def test_legacy_and_mc_helper_js_bindings_are_disjoint(
    legacy: str, owner: str, moved: frozenset[str],
) -> None:
    legacy_names = _js_top_level_names(JS_DIR / legacy)
    owner_names = _js_top_level_names(JS_DIR / owner)
    shared = legacy_names & owner_names
    assert not shared, sorted(shared)
    assert moved <= owner_names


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
        "tileAnims", "tileTick", "tileFrame", "slotTile", "heldTile", "idleTile", "intakeGroups",
    } <= slots_names
    assert {"queueSpeed", "queueLane", "renderLanes", "renderIntake"} <= lanes_names
    for name in ("floor.js", "ci.js"):
        toks = _JS_TOKEN.findall((JS_DIR / name).read_text(encoding="utf-8"))
        refs = {tok for i, tok in enumerate(toks) if tok in lanes_names and (i == 0 or toks[i - 1] != ".")}
        assert not refs, f"{name} references lanes.js bindings: {sorted(refs)}"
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


def test_activity_relay_threads_wraps_tickets2_and_deletes_legacy_helpers() -> None:
    activity = importlib.import_module("lib.dashboard_pages.activity")
    tickets2 = importlib.import_module("lib.dashboard_pages.tickets2")

    snapshot = {
        "running": [
            {"repo": "org/app", "ticket_id": "1", "job_state": "running", "elapsed_seconds": 45},
            {"repo": "org/app", "ticket_id": "2", "job_state": "stale", "elapsed_seconds": 900},
        ],
        "queued": [
            {"repo": "org/app", "ticket_id": "3", "age_seconds": 30, "recipient": "codex-bot", "action": "review"},
        ],
        "relay": {
            "threads": [
                {
                    "repo": "org/app", "ticket_id": "1",
                    "handoffs": [{"kind": "bot_to_bot", "age_seconds": 120, "recipient": "grok-bot", "action": "review"}],
                    "verdicts": [], "now": None,
                },
                {
                    "repo": "org/app", "ticket_id": "2",
                    "handoffs": [{"kind": "handoff", "age_seconds": 950, "recipient": "claude-bot", "action": "build"}],
                    "verdicts": [], "now": None,
                },
                {
                    "repo": "org/app", "ticket_id": "3",
                    "handoffs": [],
                    "verdicts": [{"seq": 1, "kind": "routed", "age_seconds": 35, "outcome": "queued-review"}],
                    "now": None,
                },
                {
                    "repo": "org/app", "ticket_id": "4",
                    "handoffs": [{"kind": "failed", "age_seconds": 200, "recipient": "claude-bot", "action": "build"}],
                    "verdicts": [{"seq": 2, "kind": "stuck", "age_seconds": 150, "outcome": "stuck"}],
                    "now": {"kind": "stopped", "state": "stuck", "stopped_in": "build", "age_seconds": 150},
                },
                {
                    "repo": "org/app", "ticket_id": "5",
                    "handoffs": [{"kind": "handoff", "age_seconds": 300, "recipient": "codex-bot", "action": "review"}],
                    "verdicts": [],
                    "now": {"kind": "shipped", "how": "merged", "age_seconds": 60},
                },
                {
                    "repo": "org/app", "ticket_id": "6",
                    "handoffs": [],
                    "verdicts": [{"seq": 3, "kind": "waiting", "age_seconds": 80, "outcome": "waiting-max"}],
                    "now": {"kind": "idle", "state": "waiting-max", "waiting_on": "max", "age_seconds": 80},
                },
                {
                    "repo": "org/app", "ticket_id": "7",
                    "handoffs": [],
                    "verdicts": [
                        {"seq": 4, "kind": "routed", "age_seconds": 110, "outcome": "queued-plan"},
                        {"seq": 5, "kind": "unstuck", "age_seconds": None, "outcome": "authorized-unstick"},
                    ],
                    "now": {"kind": "idle", "state": "plan", "waiting_on": None, "age_seconds": 90},
                },
                {
                    "repo": "org/app", "ticket_id": "8",
                    "handoffs": [{"kind": "handoff", "age_seconds": 250, "recipient": "codex-bot", "action": "review"}],
                    "verdicts": [{"seq": 6, "kind": "shipped", "age_seconds": 20, "outcome": "merged"}],
                    "now": {"kind": "shipped", "how": "merged", "age_seconds": 20},
                },
            ],
        },
    }

    pure = tickets2.relay_threads(snapshot)
    wrapped = activity.relay_threads(snapshot)
    assert len(wrapped) == len(pure) == 8

    kinds = [tickets2._ending_kind(t["at"]) for t in pure]
    assert set(kinds) == {"running", "stale", "queued", "stopped", "shipped", "waiting", "idle", None}
    assert {t["key"] for t in pure if t["needs"]} == {"org/app#2", "org/app#4", "org/app#6"}
    assert {t["key"] for t in pure if t["wakes"]} == {"org/app#1"}
    assert {t["key"] for t in pure if t["shipped"]} == {"org/app#5", "org/app#8"}
    assert [s["row"]["seq"] for s in pure[6]["steps"]] == [4, 5]

    for p, w, kind in zip(pure, wrapped, kinds):
        assert "ending" not in p
        assert {k: v for k, v in w.items() if k != "ending"} == p
        assert w["ending"] is (activity._DRAW[kind] if kind is not None else None)

    assert not hasattr(activity, "_ENDINGS")
    assert not hasattr(activity, "_live_state")
    assert not hasattr(activity, "_rests")


BOARD_HELPERS = frozenset({
    "WAITING", "WAIT_TINT", "BOARD_EMPTY", "ticketKey", "joinKey", "cmp", "phaseTable", "boardOf",
})
MC_SCRIPTS = (
    "common_github.js", "mc_shell.js", "backlog.js", "tickets2.js", "report.js", "accounts.js", "routing_mix.js",
    "slots.js", "ci.js", "inbox.js", "machine.js", "story_core.js", "story.js", "journey_canvas.js",
    "session_drawer.js", "floor.js",
)


def test_mc_scripts_load_before_legacy_scripts() -> None:
    import lib.dashboard_page as dashboard_page
    from lib.dashboard_pages import common, counts, lanes, mc_shell, slots, tickets

    assert dashboard_page.SCRIPT.startswith(common.SCRIPT_HEAD + common.SCRIPT_GITHUB + mc_shell.SCRIPT)
    assert dashboard_page.SCRIPT.endswith(common.SCRIPT_TAIL)
    assert tickets.SCRIPT_TICKETS + counts.SCRIPT in dashboard_page.SCRIPT
    assert slots.SCRIPT + lanes.SCRIPT in dashboard_page.SCRIPT


def test_board_config_and_helpers_leave_tickets_js() -> None:
    from lib.dashboard_pages import tickets2

    head = _js_top_level_names(JS_DIR / "common_head.js")
    legacy = _js_top_level_names(JS_DIR / "tickets.js")
    board = _js_top_level_names(JS_DIR / "tickets2.js")
    moved = BOARD_HELPERS | {"BOARD", "known"}
    assert {"BOARD", "known"} <= head
    assert BOARD_HELPERS <= board
    assert not legacy & moved, sorted(legacy & moved)
    assert not legacy & board, sorted(legacy & board)
    assert not legacy & head, sorted(legacy & head)
    assert not board & head, sorted(board & head)
    assert "var BOARD = __BOARD__;" in (JS_DIR / "common_head.js").read_text(encoding="utf-8")
    assert not re.search(r"__[A-Z]+__", tickets2.SCRIPT)


RELAY_MODEL = frozenset({"VERDICT", "RELAY_WINDOW", "NEEDS_ME", "cmpStep", "liveRows", "relayThreads"})


def test_relay_model_leaves_activity_js() -> None:
    activity_names = _js_top_level_names(JS_DIR / "activity.js")
    tickets2_names = _js_top_level_names(JS_DIR / "tickets2.js")
    tickets2_text = (JS_DIR / "tickets2.js").read_text(encoding="utf-8")
    assert RELAY_MODEL <= tickets2_names
    assert not (activity_names & RELAY_MODEL), sorted(activity_names & RELAY_MODEL)
    assert not (activity_names & {"ENDINGS", "liveState", "rests"}), sorted(
        activity_names & {"ENDINGS", "liveState", "rests"}
    )
    assert "RELAY_DRAW" in activity_names
    assert not (activity_names & tickets2_names), sorted(activity_names & tickets2_names)
    assert not re.search(r"\bending\s*:|\.\s*ending\b", tickets2_text)


@pytest.mark.parametrize("legacy_file", ("tickets.js", "activity.js"))
def test_mc_scripts_are_disjoint_from_and_do_not_reference_tickets_js(legacy_file: str) -> None:
    legacy = _js_top_level_names(JS_DIR / legacy_file)
    for name in MC_SCRIPTS:
        mc_names = _js_top_level_names(JS_DIR / name)
        assert not legacy & mc_names, f"{name} shares top-level bindings with {legacy_file}: {sorted(legacy & mc_names)}"
        toks = _JS_TOKEN.findall((JS_DIR / name).read_text(encoding="utf-8"))
        refs = {tok for i, tok in enumerate(toks) if tok in legacy and (i == 0 or toks[i - 1] != ".")}
        assert not refs, f"{name} references {legacy_file} bindings: {sorted(refs)}"


EVALS_TO_REPORT = frozenset({
    "EV", "EVALS", "EV_STATES", "EV_DAY", "EV_TIME", "evNumber", "evObject", "evDay", "evHas", "evKeys", "evCount",
    "evRollup", "EV_REQUIRED", "evBundleFields", "evTime", "evMetric", "evWeek", "EV_CHECKS", "evValue", "evHalfUp",
    "evFixed", "evFormat", "evalsBundle", "loadEvals",
})


def test_evals_config_loader_and_helpers_leave_evals_js() -> None:
    from lib.dashboard_pages import evals as evals_mod
    from lib.dashboard_pages import report as report_mod

    legacy = _js_top_level_names(JS_DIR / "evals.js")
    report = _js_top_level_names(JS_DIR / "report.js")
    assert EVALS_TO_REPORT <= report
    assert not legacy & report, sorted(legacy & report)
    assert legacy == {"EV_TEXTS", "evCell", "drawEvals", "renderEvals"}
    assert not re.search(r"__[A-Z_]+__", report_mod.SCRIPT)
    assert not re.search(r"__[A-Z_]+__", evals_mod.SCRIPT)
    assert "texts" not in report_mod._EVALS_CONFIG


def test_mc_scripts_reference_no_evals_js_bindings() -> None:
    legacy = _js_top_level_names(JS_DIR / "evals.js")
    for name in MC_SCRIPTS:
        toks = _JS_TOKEN.findall((JS_DIR / name).read_text(encoding="utf-8"))
        refs = {tok for i, tok in enumerate(toks) if tok in legacy and (i == 0 or toks[i - 1] != ".")}
        assert not refs, f"{name} references evals.js bindings: {sorted(refs)}"


ROUTING_EDITOR_TO_ROUTING_MIX = frozenset({
    "RE", "RE_WORDS", "reReason", "reOut", "reResultOf", "reAppliedText", "reReconciled", "reTrack", "reButton",
})


def test_routing_helpers_leave_routing_editor_js() -> None:
    legacy = _js_top_level_names(JS_DIR / "routing_editor.js")
    mix = _js_top_level_names(JS_DIR / "routing_mix.js")
    assert not legacy & mix, sorted(legacy & mix)
    assert ROUTING_EDITOR_TO_ROUTING_MIX <= mix
    legacy_js = (JS_DIR / "routing_editor.js").read_text(encoding="utf-8")
    assert "Object.assign(RE, __ROUTING_EDITOR__);" in legacy_js
    assert "var RE" not in legacy_js


def test_mc_scripts_reference_no_routing_editor_js_bindings() -> None:
    legacy = _js_top_level_names(JS_DIR / "routing_editor.js")
    for name in MC_SCRIPTS:
        toks = _JS_TOKEN.findall((JS_DIR / name).read_text(encoding="utf-8"))
        refs = {tok for i, tok in enumerate(toks) if tok in legacy and (i == 0 or toks[i - 1] != ".")}
        assert not refs, f"{name} references routing_editor.js bindings: {sorted(refs)}"


def test_accounts_routing_words_match_routing_editor() -> None:
    from lib.dashboard_pages import accounts, routing_editor, settings

    assert accounts.ROUTING_CONFIG["reasons"] is accounts.ROUTING_REASONS
    assert accounts.ROUTING_CONFIG["errors"] is accounts.ROUTING_ERRORS
    assert accounts.ROUTING_CONFIG["queued"] is accounts.ROUTING_QUEUED
    assert accounts.ROUTING_REASONS == routing_editor.REASONS
    assert accounts.ROUTING_ERRORS == routing_editor.ERRORS
    assert accounts.ROUTING_QUEUED == settings.QUEUED
