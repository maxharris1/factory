from __future__ import annotations

import ast
import importlib
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PAGES_DIR = REPO_ROOT / "lib" / "dashboard_pages"
PAGES_PKG = ("lib", "dashboard_pages")
STATIC_DIR = REPO_ROOT / "lib" / "dashboard_static"
JS_DIR = STATIC_DIR / "js"

LEGACY_MODULES = frozenset({
    "system", "efficiency", "settings", "evals", "ticket_detail", "journey_canvas",
    "shell", "routing", "routing_editor",
})
DECOUPLED_MODULES = (
    "machine", "story", "report", "accounts", "floor", "slots", "ci", "backlog", "tickets",
    "mc_shell", "inbox", "common",
)
TOUCHED_MODULES = (
    "lib.dashboard_pages.machine",
    "lib.dashboard_pages.story",
    "lib.dashboard_pages.journey_canvas",
    "lib.dashboard_pages.report", "lib.dashboard_pages.accounts",
    "lib.dashboard_pages.floor",
    "lib.dashboard_pages.mc_shell",
    "lib.dashboard_pages.slots",
    "lib.dashboard_pages.ci",
    "lib.dashboard_pages.backlog",
    "lib.dashboard_pages.tickets",
    "lib.dashboard_pages.mc_shell",
    "lib.dashboard_page",
)
JOURNEY_CANVAS_REEXPORTS = ("LANE", "TINT", "STOP")
# Split so the plan's retired-name `git grep` stays empty.
PRE_RENAME_TICKETS = "tickets" + "2"
RETIRED_MODULES = (
    "activity", "cockpit", "counts", "efficiency", "evals", "lanes", "routing", "routing_editor", "settings", "shell",
    "system", "ticket_detail", PRE_RENAME_TICKETS, "usage_chip",
)
RETIRED_CSS = (
    "activity", "cockpit", "counts", "efficiency", "evals", "lanes", "routing", "routing_editor", "settings", "shell",
    "shell_nav", "system", "telemetry", "ticket_detail", "ticket_detail_phone", PRE_RENAME_TICKETS, "usage_chip",
)
RETIRED_JS = (
    "activity", "cockpit", "counts", "efficiency", "evals", "flowmap", "lanes", "routing", "routing_editor", "settings",
    "shell", "system_components", "system_health", "system_log", "telemetry", "ticket_detail", PRE_RENAME_TICKETS,
    "usage_chip",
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


def test_journey_canvas_reexport_identity() -> None:
    journey_canvas = importlib.import_module("lib.dashboard_pages.journey_canvas")
    story = importlib.import_module("lib.dashboard_pages.story")
    for name in JOURNEY_CANVAS_REEXPORTS:
        assert getattr(journey_canvas, name) is getattr(story, name), name


def test_every_retired_module_and_asset_is_absent() -> None:
    import lib.dashboard_page as dashboard_page

    assert [name for name in RETIRED_MODULES if importlib.util.find_spec(f"lib.dashboard_pages.{name}")] == []
    assert [name for name in RETIRED_MODULES if hasattr(dashboard_page, name)] == []
    present = [PAGES_DIR / f"{name}.py" for name in RETIRED_MODULES]
    present += [STATIC_DIR / "css" / f"{name}.css" for name in RETIRED_CSS]
    present += [JS_DIR / f"{name}.js" for name in RETIRED_JS]
    assert [str(path.relative_to(REPO_ROOT)) for path in present if path.exists()] == []


def test_journey_canvas_script_reexport_identity() -> None:
    journey_canvas = importlib.import_module("lib.dashboard_pages.journey_canvas")
    story = importlib.import_module("lib.dashboard_pages.story")
    assert journey_canvas.SCRIPT is story.JOURNEY_SCRIPT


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


def test_ticket_detail_is_deleted_and_story_core_owns_its_bindings() -> None:
    from lib.dashboard_pages import story

    core = _js_top_level_names(JS_DIR / "story_core.js")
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
    assert story.SCRIPT_CORE.startswith(story.JOURNEY_SCRIPT)
    assert not re.search(r"__[A-Z]+__", story.SCRIPT_CORE)


def test_flowmap_is_deleted_and_its_tint_stays() -> None:
    from lib import dashboard_flow, dashboard_page

    assert "FLOWMAP" not in _js_top_level_names(JS_DIR / "common_head.js")
    assert "__FLOWMAP__" not in dashboard_page.SCRIPT
    assert "drawFlowMap" not in (JS_DIR / "story_core.js").read_text(encoding="utf-8")
    assert not hasattr(dashboard_flow, "flowmap_layout") and not hasattr(dashboard_flow, "FLOWMAP_SCRIPT")
    assert not hasattr(dashboard_page, "_flowmap_json")
    assert set(dashboard_flow.FLOWMAP_TINT) == {"script", "claude", "codex", "cursor", "gemini", "grok", "human"}
    assert dashboard_flow.STOP_RED == "#f7768e"


SHELL_TO_MC_SHELL = frozenset({
    "laneDevices", "headerLoad", "renderBand", "versionDrift", "agedHealth",
    "segment", "present", "statusSegments", "renderStatusLine",
})
SYSTEM_HEALTH_TO_MC_SHELL = frozenset({"POLL_STATE", "BUDGET_STATE"})


def test_mc_shell_owns_the_old_shell_and_system_health_bindings() -> None:
    assert SHELL_TO_MC_SHELL | SYSTEM_HEALTH_TO_MC_SHELL <= _js_top_level_names(JS_DIR / "mc_shell.js")


SYSTEM_COMPONENTS_TO_MACHINE = frozenset({"BROKEN_STATES", "matrixKey", "validAnchor", "noWaiterText", "brokenItems"})
SYSTEM_LOG_TO_MACHINE = frozenset({"LOG_KINDS", "logKinds"})
SETTINGS_TO_MACHINE = frozenset({"stValue"})
SYSTEM_LOG_TO_ACCOUNTS = frozenset({"projectLine"})
SETTINGS_TO_COMMON_HEAD = frozenset({"stCount"})
COCKPIT_TO_SESSION_DRAWER = frozenset({"CK_QA_PATH", "ckSafeQaUrl", "ckRunUrl", "ckMediaUrl", "ckMediaGallery"})


def test_machine_and_accounts_own_the_system_js_bindings() -> None:
    assert SYSTEM_COMPONENTS_TO_MACHINE | SYSTEM_LOG_TO_MACHINE <= _js_top_level_names(JS_DIR / "machine.js")
    assert SYSTEM_LOG_TO_ACCOUNTS <= _js_top_level_names(JS_DIR / "accounts.js")


DRAWER_TO_COMMON_HEAD = frozenset({"fullJobId", "qaLaneTone", "SD_QA_TONE"})
DRAWER_TO_RUN_VIEW = frozenset({
    "SD_NO_STREAM", "SD_STATES", "SD_STEER_STATUS", "sdOwn", "sdList", "sdSecs", "sdSection", "replayable", "sdButton",
})
DRAWER_TO_RUN_RAIL = frozenset({"SD_MARK", "sdFill"})
DRAWER_TO_QA_LANE = frozenset({"sdBrowserTickKind", "sdBrowserKey"})


def test_run_files_own_the_drawer_shared_helpers() -> None:
    assert DRAWER_TO_COMMON_HEAD <= _js_top_level_names(JS_DIR / "common_head.js")
    assert DRAWER_TO_RUN_VIEW <= _js_top_level_names(JS_DIR / "run_view.js")
    assert DRAWER_TO_RUN_RAIL <= _js_top_level_names(JS_DIR / "run_rail.js")
    assert DRAWER_TO_QA_LANE <= _js_top_level_names(JS_DIR / "qa_lane.js")
    moved = DRAWER_TO_COMMON_HEAD | DRAWER_TO_RUN_VIEW | DRAWER_TO_RUN_RAIL | DRAWER_TO_QA_LANE
    assert moved.isdisjoint(_js_top_level_names(JS_DIR / "session_drawer.js"))


def test_session_drawer_owns_the_media_gallery() -> None:
    assert COCKPIT_TO_SESSION_DRAWER <= _js_top_level_names(JS_DIR / "session_drawer.js")
    css = (REPO_ROOT / "lib" / "dashboard_static" / "css" / "session_drawer.css").read_text(encoding="utf-8")
    rules = {line.split("{", 1)[0] for line in css.splitlines() if "{" in line}
    assert {
        ".ck-gallery", ".ck-media", ".ck-media img,.ck-media video", ".ck-media figcaption", ".ck-media figcaption a",
    } <= rules


def test_shared_headroom_and_format_helpers_live_in_mc_scripts() -> None:
    head = _js_top_level_names(JS_DIR / "common_head.js")
    assert {"el", "num", "pad", "halfUp", "tenths", "usd", "TOKEN_UNITS", "compactCount"} <= head
    assert "FONTS" not in head
    assert {"WINDOWS", "WINDOW_NAMES", "METER_CELLS", "usageTone", "accountName", "accountView"} <= (
        _js_top_level_names(JS_DIR / "accounts.js")
    )


def test_lanes_activity_and_usage_chip_are_deleted_and_slots_owns_lanes() -> None:
    import lib.dashboard_page as dashboard_page
    from lib.dashboard_pages import slots

    assert "__LANES__" not in dashboard_page.SCRIPT
    assert "Object.assign(LANES" not in dashboard_page.SCRIPT
    assert {
        "LANES", "LANES_MQ", "lanesStill", "probeDown", "deviceChip", "verbAt", "letters",
        "tileAnims", "tileTick", "tileFrame", "slotTile", "heldTile", "idleTile", "intakeGroups",
    } <= _js_top_level_names(JS_DIR / "slots.js")
    assert not re.search(r"__[A-Z]+__", slots.SCRIPT)
    assert set(slots.slots_table()) == {"tiles", "attention", "glyph", "intake_group", "fed_today"}


def test_backlog_waits_on_you_rows() -> None:
    backlog = importlib.import_module("lib.dashboard_pages.backlog")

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
    assert {r["ticket_id"] for r in backlog._waits_on_you_rows(valid_snap)} == {"1", "2", "3", "4"}
    assert backlog._context(valid_snap, []).you == {
        k for r in backlog._waits_on_you_rows(valid_snap) for k in backlog._row_keys(r)
    }

    mixed_snap = {"tickets": [None, "bad", *matching, *non_matching]}
    assert {r["ticket_id"] for r in backlog._waits_on_you_rows(mixed_snap)} == {"1", "2", "3", "4"}

    for empty_snap in ({}, {"tickets": []}, {"tickets": None}):
        assert backlog._waits_on_you_rows(empty_snap) == []


def test_tickets_relay_threads() -> None:
    tickets = importlib.import_module("lib.dashboard_pages.tickets")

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

    pure = tickets.relay_threads(snapshot)
    assert len(pure) == 8

    kinds = [tickets._ending_kind(t["at"]) for t in pure]
    assert set(kinds) == {"running", "stale", "queued", "stopped", "shipped", "waiting", "idle", None}
    assert {t["key"] for t in pure if t["needs"]} == {"org/app#2", "org/app#4", "org/app#6"}
    assert {t["key"] for t in pure if t["wakes"]} == {"org/app#1"}
    assert {t["key"] for t in pure if t["shipped"]} == {"org/app#5", "org/app#8"}
    assert [s["row"]["seq"] for s in pure[6]["steps"]] == [4, 5]

    assert all("ending" not in p for p in pure)


BOARD_HELPERS = frozenset({
    "WAITING", "WAIT_TINT", "BOARD_EMPTY", "ticketKey", "joinKey", "cmp", "phaseTable", "boardOf",
})
MC_SCRIPTS = (
    "common_github.js", "mc_shell.js", "backlog.js", "tickets.js", "report.js", "accounts.js", "routing_mix.js",
    "slots.js", "ci.js", "inbox.js", "machine.js", "story_core.js", "story.js", "journey_canvas.js",
    "session_drawer.js", "floor.js",
)


def test_mc_scripts_load_before_legacy_scripts() -> None:
    import lib.dashboard_page as dashboard_page
    from lib.dashboard_pages import common, mc_shell, slots

    assert dashboard_page.SCRIPT.startswith(common.SCRIPT_HEAD + common.SCRIPT_GITHUB + mc_shell.SCRIPT)
    assert dashboard_page.SCRIPT.endswith(common.SCRIPT_TAIL)
    assert slots.SCRIPT in dashboard_page.SCRIPT


def test_board_config_and_helpers_leave_tickets_js() -> None:
    import lib.dashboard_page as dashboard_page
    from lib.dashboard_pages import tickets

    assert hasattr(dashboard_page, "tickets")
    head = _js_top_level_names(JS_DIR / "common_head.js")
    board = _js_top_level_names(JS_DIR / "tickets.js")
    assert {"BOARD", "known"} <= head
    assert BOARD_HELPERS <= board
    assert not board & head, sorted(board & head)
    assert "var BOARD = __BOARD__;" in (JS_DIR / "common_head.js").read_text(encoding="utf-8")
    assert not re.search(r"__[A-Z]+__", tickets.SCRIPT)


RELAY_MODEL = frozenset({"VERDICT", "RELAY_WINDOW", "NEEDS_ME", "cmpStep", "liveRows", "relayThreads"})


def test_tickets_js_owns_the_relay_model() -> None:
    tickets_text = (JS_DIR / "tickets.js").read_text(encoding="utf-8")
    assert RELAY_MODEL <= _js_top_level_names(JS_DIR / "tickets.js")
    assert not re.search(r"\bending\s*:|\.\s*ending\b", tickets_text)


EVALS_TO_REPORT = frozenset({
    "EV", "EVALS", "EV_STATES", "EV_DAY", "EV_TIME", "evNumber", "evObject", "evDay", "evHas", "evKeys", "evCount",
    "evRollup", "EV_REQUIRED", "evBundleFields", "evTime", "evMetric", "evWeek", "EV_CHECKS", "evValue", "evHalfUp",
    "evFixed", "evFormat", "evalsBundle", "loadEvals",
})


def test_report_js_owns_the_evals_config_loader_and_helpers() -> None:
    from lib.dashboard_pages import report as report_mod

    assert EVALS_TO_REPORT <= _js_top_level_names(JS_DIR / "report.js")
    assert not re.search(r"__[A-Z_]+__", report_mod.SCRIPT)
    assert "texts" not in report_mod._EVALS_CONFIG


ROUTING_EDITOR_TO_ROUTING_MIX = frozenset({
    "RE", "RE_WORDS", "reReason", "reOut", "reResultOf", "reAppliedText", "reReconciled", "reTrack", "reButton",
})


def test_routing_helpers_leave_routing_editor_js() -> None:
    assert ROUTING_EDITOR_TO_ROUTING_MIX <= _js_top_level_names(JS_DIR / "routing_mix.js")


def test_accounts_routing_config_holds_its_words() -> None:
    from lib.dashboard_pages import accounts

    assert accounts.ROUTING_CONFIG["reasons"] is accounts.ROUTING_REASONS
    assert accounts.ROUTING_CONFIG["errors"] is accounts.ROUTING_ERRORS
    assert accounts.ROUTING_CONFIG["queued"] is accounts.ROUTING_QUEUED


def test_settings_efficiency_evals_and_telemetry_rendering_are_deleted() -> None:
    import lib.dashboard_page as dashboard_page
    from lib import dashboard_telemetry
    from lib.dashboard_pages import common

    assert not any(hasattr(dashboard_page, name) for name in ("TELEMETRY_CSS", "TELEMETRY_SCRIPT"))
    assert not any(
        hasattr(dashboard_telemetry, name) for name in ("rollup_panel", "TELEMETRY_CSS", "TELEMETRY_SCRIPT")
    )
    assert not hasattr(common, "SCRIPT_TELEMETRY")
    assert "__TELEMETRY__" not in dashboard_page.SCRIPT
    assert SETTINGS_TO_MACHINE <= _js_top_level_names(JS_DIR / "machine.js")
    assert SETTINGS_TO_COMMON_HEAD <= _js_top_level_names(JS_DIR / "common_head.js")
