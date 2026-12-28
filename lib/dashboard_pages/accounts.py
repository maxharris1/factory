from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import NamedTuple

from lib import dashboard_accounts, harnesses, heal
from lib.dashboard_pages import report
from lib.dashboard_pages.common import _chip, _e, _panel, _span, duration, px_strip
from lib.dashboard_pages.machine import _plural, _reach, head
from lib.dashboard_pages.slots import active_local_devices
from lib.dashboard_static import read_asset
from lib.machines_yml import ACCOUNT_ID, DEFAULT_ACCOUNT_IDS, DEVICE_NAME, EXTERNAL
from lib.schema import EFFORTS, HARNESSES, MODEL_TOKEN

SELF_HEAL = (f"every {heal.PASS_SECONDS // 60} minutes; at most {heal.MAX_ATTEMPTS} restarts of a component "
             f"in {heal.WINDOW_SECONDS // 60} minutes; never overrides an operator's stop")
ACCOUNTS_NOTE = "click any device to inspect or sign in"
ADD_NOTE = "Choose which devices should use this account. You can sign in right after adding it."
CHECK_NOTE = "Checking sign-in verifies each online device without changing anything."
UNAVAILABLE_DEVICES = "Some device names are unavailable here. Add those devices in machines.yml."
CALLBACK_REMIND = ("After signing in, your browser may show a localhost page that can't be reached — that's normal. "
                   "Copy the full URL from your address bar and paste it here (never share it with anyone).")
SECRET_HINT = "Stored securely on the orchestrator (0600) and synced to devices over SSH."
AUTH_MODES = (("oauth", "Browser sign-in"), ("api_key", "API key"), ("endpoint", "Local endpoint"))
ENDPOINT_SCOPES = (("local", "Local"), ("tailnet", "Tailnet"))
PLACEMENTS = (("explicit", "Choose devices"), ("all", "All devices"), ("shard", "Shard across K"))
SCORECARD_TITLE = "RSI Outcome Scorecard"
RULES_COUNT = "read-only · set in code and in each project's factory.md"
SIGN_STATES: dict[str, tuple[str, str]] = {
    "ok": ("ok", "signed in"),
    "mismatch": ("warn", "signed in to another login"),
    "signed-out": ("bad", "signed out"),
    "unreachable": ("bad", "out of reach"),
    "unchecked": ("muted", "not checked yet"),
    "absent": ("muted", "not on this device"),
}
NEEDS_SIGN_IN = ("signed-out", "mismatch")
READ_ONLY_TEXT: dict[str, str] = {
    "default": "device default",
    "external": "external",
}

ROLES = ("build", "review", "plan", "orchestrate", "qa")
DRAWN_ROLES = ROLES
ROLE_SLOTS = {
    "build": ("build", "build:feature", "build:bug", "build:refactor", "build:perf"),
    "review": ("review",),
    "plan": ("plan",),
    "orchestrate": ("orchestrate",),
    "qa": ("qa",),
}
_HARNESS_CLASSES = ("claude", "codex", "cursor", "gemini", "grok")
_MAX_EPOCH = 253402300799
METER_CELLS = 20
WINDOWS = ("five_hour", "seven_day")
WINDOW_NAMES = {"five_hour": "5-hour", "seven_day": "7-day"}
SIGNIN_HARNESSES = ("claude", "codex", "cursor", "gemini")
SIGNIN_REMIND = "Paste a code only from a sign-in you just started here. Never paste a code someone sent you."

# The page shows exactly the links the drivers extract, which the server checks too.
SIGNIN_URLS = {
    name: f"^(?:{spec.url_pattern})$"
    for name in SIGNIN_HARNESSES if (spec := harnesses.signin_spec_for(name)) is not None
}

ACCOUNTS_CONFIG = {
    "selfHeal": SELF_HEAL,
    "note": ACCOUNTS_NOTE,
    "addNote": ADD_NOTE,
    "checkNote": CHECK_NOTE,
    "unavailableDevices": UNAVAILABLE_DEVICES,
    "rules": RULES_COUNT,
    "scorecardTitle": SCORECARD_TITLE,
    "signStates": SIGN_STATES,
    "needsSignIn": NEEDS_SIGN_IN,
    "signinHarnesses": SIGNIN_HARNESSES,
    "signinUrls": SIGNIN_URLS,
    "signinRemind": SIGNIN_REMIND,
    "callbackRemind": CALLBACK_REMIND,
    "secretHint": SECRET_HINT,
    "authModes": AUTH_MODES,
    "endpointScopes": ENDPOINT_SCOPES,
    "placements": PLACEMENTS,
    "readOnly": READ_ONLY_TEXT,
    "accountId": ACCOUNT_ID.pattern,
    "deviceName": DEVICE_NAME.pattern,
    "defaultIds": sorted(DEFAULT_ACCOUNT_IDS),
    "external": EXTERNAL,
    "harnessClasses": _HARNESS_CLASSES,
}

ROUTING_REASONS = {
    "bad-shape": "the change was not a set of harness settings",
    "unknown-role": "a share setting or pool names an unsupported role",
    "unknown-difficulty": "a difficulty is not hard, any or easy",
    "bad-share": "a share is not a whole number from 0 to 100",
    "unknown-harness": "a harness is unknown or has no seat for a role it was given",
    "empty-pool": "a routing pool would have no harness on",
    "build-total": "the build shares do not total 100",
    "review-total": "the review shares do not total 100",
    "plan-total": "the plan shares do not total 100",
    "orchestrate-total": "the orchestrate shares do not total 100",
    "qa-total": "the qa shares do not total 100",
    "no-cross-family-reviewer": "a builder would have no reviewer from another model family",
    "bad-model": "a model name is invalid",
    "model-family-mismatch": "a model family cannot be resolved for its harness or conflicts with it",
    "bad-effort": "an effort must be low, medium, high, xhigh or max",
    "bad-name": "a mix name must be text of at most 120 characters without control characters",
    "duplicate-harness": "a role pool lists a harness more than once",
    "model-in-use": "that model is currently selected in an active routing role",
    "changed": "another change was saved first",
}
ROUTING_ERRORS = {
    "not-approver": "only the approver can change routing shares",
    "no-routing-config": "config/routing.yml could not be loaded",
    "no-orch-db": "the orchestrator database is not available",
    "routing-db": "the routing database could not be updated",
    "no-session": "your sign-in session expired; sign in again",
    "csrf": "session token did not match; reload and try again",
    "origin": "request origin was not allowed",
    "busy": "too many pending requests; wait a moment and try again",
    "not-found": "settings endpoint is not enabled here",
    "not-in-snapshot": "routing editor data was missing from the snapshot",
    "spool": "could not queue the request on the dashboard host",
    "bad-op": "unknown routing action",
    "bad-keys": "request fields were rejected",
    "bad-value": "request values were rejected",
    "network": "could not reach the dashboard server",
}
ROUTING_QUEUED = "queued (applies within ~2 min)"

ROUTING_CONFIG = {
    "title": "Routing: which model does which job",
    "roles": ROLES,
    "drawnRoles": DRAWN_ROLES,
    "roleSlots": ROLE_SLOTS,
    "harnesses": HARNESSES,
    "efforts": EFFORTS,
    "modelToken": MODEL_TOKEN.pattern,
    "harnessClasses": _HARNESS_CLASSES,
    "leanOrder": ("hard", "any", "easy"),
    "lean": {"hard": "hard tickets", "any": "any ticket", "easy": "easy tickets"},
    "reasons": ROUTING_REASONS,
    "errors": ROUTING_ERRORS,
    "queued": ROUTING_QUEUED,
    "rules": {
        "build": (
            "Lean sends a harness the hard tickets, the easy ones, or any. A share of 0 is a fallback "
            "(row order breaks fallback ties). Each ticket\u2019s draw is fixed by its repo and number, "
            "so the same ticket always lands the same way under a given mix."
        ),
        "review": (
            "A reviewer never comes from the builder\u2019s model family, so a share here is of the reviews "
            "that harness may take. A share of 0 is a fallback (row order breaks ties). A mix that leaves "
            "a builder with no reviewer is refused."
        ),
        "plan": (
            "A share of 0 is a fallback (row order breaks fallback ties). Each ticket\u2019s draw is fixed "
            "by its repo and number, so the same ticket always lands the same way under a given mix."
        ),
        "orchestrate": (
            "A share of 0 is a fallback (row order breaks fallback ties). Saved shares and row order "
            "govern orchestrate routing."
        ),
        "qa": (
            "Cloud QA dispatch follows each project\u2019s factory.md qa.runners order. The first runner is the "
            "primary. The next is a fallback when the first cannot launch, or runs in parallel with it when the "
            "project sets qa.shootout: true. The shares and models saved here are harness preferences; they never "
            "give a cloud runner a share of QA jobs."
        ),
        "ordered": (
            "No ratio is drawn for this role. Candidates are listed in configured preference order "
            "rather than assigned by share."
        ),
    },
    "text": {
        "rolesLabel": "Routing roles",
        "mixUnavailable": "mix unavailable",
        "mixPrefix": "mix version ",
        "mixSaved": " · saved ",
        "mixSaveTimeUnavailable": " · save time unavailable",
        "mixNameOpen": " · \u201c",
        "mixNameClose": "\u201d",
        "nameLabel": "name this mix",
        "nameAria": "Mix name",
        "nameNeedsChange": "Change a share or pool to save a named mix",
        "trackedDefaults": "tracked defaults",
        "notSavedYet": " · not saved yet",
        "routingMissing": "config/routing.yml not found",
        "routingInvalid": "config/routing.yml is invalid",
        "routingUnavailable": "routing unavailable",
        "sharesUnavailable": "routing shares unavailable",
        "orderUnavailable": "routing order unavailable",
        "poolConflict": "routing changed before save; model and effort edits discarded",
        "addLost": "catalog changed before save; added harness removed",
        "unavailable": "unavailable",
        "harnessDefault": "harness default",
        "listOrder": "list order",
        "byListOrder": "by list order",
        "fallbackOnly": "fallback only",
        "off": "off",
        "omittedUnmentioned": "off · not in the saved override",
        "omittedSaved": "off · omitted from saved mix",
        "unlisted": "no longer in routing.yml",
        "allOff": "all off",
        "noHarnesses": "no harnesses",
        "noCandidates": "no candidates",
        "firstPreference": "first in configured order",
        "laterPreference": "later in configured order",
        "first": " · first",
        "budgetSep": " budget · effort up to ",
        "shareOfPrefix": " of every 100 jobs",
        "underOneShare": "<1%",
        "underOneNote": "fewer than 1 of every 100 jobs",
        "drawnLeadPrefix": "Out of every 100 ",
        "drawnLeadSuffix": " jobs, this is who gets them.",
        "orderedLeadPrefix": "Configured preference order for ",
        "orderedLeadSuffix": " candidates.",
        "emptyDrawnPrefix": "No harnesses configured for ",
        "emptyOrderedPrefix": "No candidates configured for ",
        "emptyMissingRolePrefix": "No routing entry for ",
        "footApply": (
            "One model for each harness on a role. Saved changes apply within about 2 minutes, "
            "to tickets routed after that."
        ),
        "footReportBefore": "From the moment you save, the ",
        "footReportLink": "Report",
        "footReportHref": "report.html",
        "footReportAfter": (
            " compares these models on build and review: first-review approvals, rounds, "
            "cycle time and cost for each, within each risk band."
        ),
        "lessLabel": "\u2212",
        "moreLabel": "+",
        "lessAria": "5 fewer in 100",
        "moreAria": "5 more in 100",
        "shareAria": " share percent",
        "leanAria": " build lean",
        "removeLabel": "Remove",
        "removeAria": "Remove ",
        "totalPrefix": "Total: ",
        "totalBadSuffix": " — must equal 100% to save",
        "addLabel": "+ Add a harness",
        "addAria": "Add a harness to ",
        "addNone": "No more harnesses to add.",
        "addNeedsSeatPrefix": "Turn on a ",
        "addNeedsSeatSuffix": " seat before adding a fallback.",
        "addModelLabel": "Add model slug",
        "addModelAria": "Add a model slug",
        "addModelHarness": "Harness for the model slug",
        "addModelSlug": "Model slug",
        "catalogLabel": "Saved models for ",
        "catalogEmpty": "No models in catalog.",
        "removeModelAria": "Remove model ",
        "inUseTag": "in use",
        "inUseTitle": "Currently selected in: ",
        "qaLead": "Saved QA harness preferences. They do not split cloud QA traffic.",
        "qaShareNote": "saved preference, not cloud traffic",
        "qaFallbackNote": "saved fallback preference",
        "qaListOrderNote": "saved list-order preference",
        "qaFootApply": (
            "One model for each harness on a role. Saving records these QA preferences within about 2 minutes; "
            "it does not change which cloud runner a project\u2019s QA dispatches to."
        ),
        "qaPolicyHead": "Cloud QA runners, per project",
        "qaPolicyEmpty": "no projects configured",
        "qaSource": "factory.md qa.runners",
        "qaFirst": "first ",
        "qaThen": " · then ",
        "qaDisabled": "cloud QA off",
        "qaUnknown": "unknown",
        "qaNotRead": "runner order not read",
    },
}

VENUE_CONFIG = {
    "title": "Where jobs run",
    "subtitle": "Local machines vs. Cloud",
    "roles": ("plan", "build", "fix", "review", "qa"),
    "editableRoles": ("plan", "build", "fix"),
    "roleMeta": {
        "plan": {"label": "Plan", "hint": "research & implementation plan"},
        "build": {"label": "Build", "hint": "write code & self-verify"},
        "fix": {"label": "Fix", "hint": "address review & CI feedback"},
        "review": {"label": "Review", "hint": "code review"},
        "qa": {"label": "QA", "hint": "end-to-end verification"},
    },
    "presets": (
        {"id": "all-local", "label": "All Local", "plan": 0, "build": 0, "fix": None, "policy": "cloud-first-local-fallback"},
        {"id": "plan-cloud", "label": "Plan in Cloud", "plan": 100, "build": 0, "fix": None, "policy": "cloud-first-local-fallback"},
        {"id": "split-50", "label": "50 / 50 Split", "plan": 50, "build": 50, "fix": None, "policy": "cloud-first-local-fallback"},
        {"id": "cloud-first", "label": "Cloud First", "plan": 100, "build": 100, "fix": None, "policy": "cloud-first-local-fallback"},
    ),
    "policies": (
        "cloud-first-local-fallback",
        "cloud-only",
        "local-first-cloud-overflow",
        "local-only",
    ),
    "policyLabels": {
        "cloud-first-local-fallback": "Fall back to local machines (Recommended)",
        "cloud-only": "Wait in queue for a cloud slot",
        "local-first-cloud-overflow": "Fill local machines first, then overflow to cloud",
        "local-only": "Force everything local (pause all cloud dev)",
    },
    "repoPolicyLabels": {
        "cloud-first-local-fallback": "Fall back to local",
        "cloud-only": "Wait for cloud slot",
        "local-first-cloud-overflow": "Fill local, overflow cloud",
        "local-only": "Force local",
    },
    "defaultPolicy": "cloud-first-local-fallback",
    "defaults": {"plan": 0, "build": 0, "fix": None, "review": 0, "qa": 100},
    "targetRepos": ("maxharris1/factory", "maxharris1/Cleffy", "aut0-code/aut0"),
    "reasons": {
        "not-approver": "only the approver can change cloud routing settings",
        "changed": "another cloud routing change was saved first — reload and retry",
        "bad-shape": "cloud routing payload was invalid",
        "unknown-role": "unsupported role in cloud routing settings",
        "bad-share": "cloud share must be a whole number from 0 to 100",
        "unknown-policy": "unsupported fallback option",
        "bad-repo": "repository must be owner/repo",
        "bad-ticket": "ticket id was invalid",
        "unknown-override": "override must be auto, local or cloud",
        "bad-name": "setting name was invalid",
    },
    "errors": {
        "not-approver": "only the approver can change cloud routing settings",
        "no-orch-db": "the orchestrator database is not available",
        "venue-db": "the database could not be updated",
        "no-session": "your sign-in session expired; sign in again",
        "csrf": "session token did not match; reload and try again",
        "origin": "request origin was not allowed",
        "busy": "too many pending requests; wait a moment and try again",
        "not-found": "settings endpoint is not enabled here",
        "not-in-snapshot": "cloud routing data was missing from the snapshot",
        "spool": "could not queue the request on the dashboard host",
        "bad-op": "unknown settings action",
        "bad-keys": "request fields were rejected",
        "bad-value": "request values were rejected",
        "network": "could not reach the dashboard server",
    },
    "queued": ROUTING_QUEUED,
    "text": {
        "unavailable": "cloud routing unavailable",
        "defaults": "defaults",
        "versionPrefix": "v",
        "policyHeading": "If cloud slots are full or unavailable",
        "reviewNote": "Local only (cloud review coming in Wave 4)",
        "qaNote": "Always cloud",
        "reposHead": "Per-project overrides",
        "reposEmpty": "All projects follow the settings above",
        "pausedBanner": "Cloud development is paused. Pick a quick mode above or switch the fallback rule to re-enable.",
    },
}

CSS = read_asset("css/accounts.css")
SCRIPT = (
    read_asset("js/accounts.js").replace(
        "__MC_ACCOUNTS__",
        json.dumps(ACCOUNTS_CONFIG, separators=(",", ":")).replace("<", "\\u003c").replace("/", "\\/"),
    )
    + read_asset("js/routing_mix.js").replace(
        "__MC_ROUTING__",
        json.dumps(ROUTING_CONFIG, separators=(",", ":")).replace("<", "\\u003c"),
    )
    + read_asset("js/venue_routing.js").replace(
        "__MC_VENUE__",
        json.dumps(VENUE_CONFIG, separators=(",", ":")).replace("<", "\\u003c"),
    )
)


class Square(NamedTuple):
    device: str
    state: str
    enabled: bool = True


class Room(NamedTuple):
    left: str
    tone: str
    lit: int
    note: str


class AccountRow(NamedTuple):
    id: str
    harness: str
    plan: str | None
    room: Room
    windows: str
    squares: tuple[Square, ...]
    read_only: str | None
    strip_key: str
    can_check: bool
    auth_mode: str = "oauth"
    paused: bool = False
    placement: str = "explicit"
    shard_count: int | None = None
    label: str | None = None
    can_manage: bool = False


class Rule(NamedTuple):
    key: str
    text: str


class Rules(NamedTuple):
    known: bool
    rows: tuple[Rule, ...]
    projects: tuple[tuple[str, str, str], ...]


class BarSegment(NamedTuple):
    harness: str
    pct: int
    label: str
    kind: str


class RoutingRow(NamedTuple):
    harness: str
    harness_cls: str
    model: str
    effort: str
    lean: str | None
    value: str
    note: str
    live: bool
    seat_kind: str


class QaProject(NamedTuple):
    repo: str
    state: str
    source: str
    order: str


class RoleView(NamedTuple):
    role: str
    drawn: bool
    summary: str
    lead: str
    rule: str
    segments: tuple[BarSegment, ...]
    rows: tuple[RoutingRow, ...]
    empty: str | None
    errors: tuple[str, ...]
    qa_projects: tuple[QaProject, ...] = ()


class RoutingView(NamedTuple):
    subtitle: str
    mix_text: str
    roles: tuple[RoleView, ...]


def _utc(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or value > _MAX_EPOCH:
        return None
    try:
        return datetime.fromtimestamp(math.floor(value), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (OverflowError, OSError, ValueError):
        return None


def _non_empty(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _valid_share(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 100:
        return value
    return None


def _harness_cls(harness: str) -> str:
    return harness if harness in _HARNESS_CLASSES else "other"


def _ordinal(rank: int) -> str:
    mod100 = rank % 100
    if 11 <= mod100 <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(rank % 10, "th")
    return f"{rank}{suffix}"


def _mix_text(mix: object) -> str:
    t = ROUTING_CONFIG["text"]
    if not isinstance(mix, dict):
        return t["mixUnavailable"]
    version = mix.get("version")
    if isinstance(version, bool):
        version = None
    saved = _utc(mix.get("saved_at"))
    if version is not None:
        name = mix.get("name")
        named = f"{t['mixPrefix']}{version}"
        if isinstance(name, str) and name:
            named += f"{t['mixNameOpen']}{name}{t['mixNameClose']}"
        return named + (t["mixSaved"] + saved if saved is not None else t["mixSaveTimeUnavailable"])
    if saved is not None:
        return f"{t['trackedDefaults']}{t['mixSaved']}{saved}"
    return f"{t['trackedDefaults']}{t['notSavedYet']}"


def _routing_subtitle(routing: object) -> str:
    t = ROUTING_CONFIG["text"]
    if not isinstance(routing, dict):
        return t["routingUnavailable"]
    state = routing.get("state")
    if state == "ok":
        budget = _non_empty(routing.get("budget"))
        ceiling = _non_empty(routing.get("ceiling"))
        if budget and ceiling:
            return f"{budget}{t['budgetSep']}{ceiling}"
        return t["routingUnavailable"]
    if state == "missing":
        return t["routingMissing"]
    if state == "invalid":
        return t["routingInvalid"]
    return t["routingUnavailable"]


def _roles_by_name(routing: object) -> dict[str, dict]:
    if not isinstance(routing, dict) or routing.get("state") != "ok":
        return {}
    raw = routing.get("roles")
    if not isinstance(raw, list):
        return {}
    found: dict[str, dict] = {}
    for entry in raw:
        if isinstance(entry, dict) and isinstance(entry.get("role"), str):
            found[entry["role"]] = entry
    return found


def _routing_errors(routing: object) -> tuple[str, ...]:
    if not isinstance(routing, dict) or routing.get("state") != "invalid":
        return ()
    raw = routing.get("errors")
    if not isinstance(raw, list):
        return ()
    return tuple(err for err in raw if isinstance(err, str) and err)


def _slot_candidates(roles_map: dict[str, dict], role: str) -> list[dict]:
    cands: list[dict] = []
    for slot in ROLE_SLOTS[role]:
        entry = roles_map.get(slot)
        if not entry:
            continue
        raw = entry.get("candidates")
        if not isinstance(raw, list):
            continue
        for cand in raw:
            if isinstance(cand, dict) and isinstance(cand.get("harness"), str):
                cands.append(cand)
    return cands


def _find_candidate(cands: list[dict], harness: str, seat_model: object) -> dict | None:
    for cand in cands:
        if cand["harness"] == harness and cand.get("model") == seat_model:
            return cand
    for cand in cands:
        if cand["harness"] == harness:
            return cand
    return None


def _drawn_role_view(role: str, roles_map: dict[str, dict], routing_errors: tuple[str, ...], editor: object) -> RoleView:
    t = ROUTING_CONFIG["text"]
    qa = role == "qa"
    lead = t["qaLead"] if qa else f"{t['drawnLeadPrefix']}{role}{t['drawnLeadSuffix']}"
    rule = ROUTING_CONFIG["rules"][role]
    editor_state = editor.get("state") if isinstance(editor, dict) else None
    if editor_state != "ok":
        if editor_state == "missing":
            empty = t["routingMissing"]
        elif editor_state == "invalid":
            empty = t["routingInvalid"]
        else:
            empty = t["sharesUnavailable"]
        return RoleView(role, True, t["unavailable"], lead, rule, (), (), empty, routing_errors)

    raw_rows = editor.get("rows") if isinstance(editor.get("rows"), list) else []
    editor_entries: list[tuple[str, dict, dict]] = []
    by_harness: dict[str, tuple[dict, dict]] = {}
    for row in raw_rows:
        if not isinstance(row, dict) or not isinstance(row.get("harness"), str):
            continue
        seat = row.get(role)
        if not isinstance(seat, dict):
            continue
        listed = bool(seat.get("listed"))
        on = bool(seat.get("on"))
        flag = seat.get("flag")
        if listed and not on:
            continue
        if not listed and flag != "unlisted":
            continue
        harness = row["harness"]
        if harness not in by_harness:
            by_harness[harness] = (row, seat)
            editor_entries.append((harness, row, seat))

    cands = _slot_candidates(roles_map, role)
    if not by_harness and role not in ("build", "review") and cands:
        seen_fallback: set[str] = set()
        for cand in cands:
            h = cand["harness"]
            if h in seen_fallback:
                continue
            seen_fallback.add(h)
            seat = {
                "model": cand.get("model"),
                "listed": True,
                "on": True,
                "share": 100 if len(seen_fallback) == 1 else 0,
                "flag": None,
            }
            by_harness[h] = ({"harness": h, "difficulty": "any", role: seat}, seat)
            editor_entries.append((h, by_harness[h][0], seat))
    ordered_harnesses: list[str] = []
    seen: set[str] = set()
    for cand in cands:
        h = cand["harness"]
        if h in by_harness and h not in seen:
            seen.add(h)
            ordered_harnesses.append(h)
    for harness, _, _ in editor_entries:
        if harness not in seen:
            seen.add(harness)
            ordered_harnesses.append(harness)

    if not ordered_harnesses:
        return RoleView(
            role, True, t["noHarnesses"], lead, rule, (), (), f"{t['emptyDrawnPrefix']}{role}.", routing_errors,
        )

    staged: list[dict] = []
    segments: list[BarSegment] = []
    remaining = 100
    tracked_defaults = ("version" in editor and editor["version"] is None) or editor.get("shares_defaults") is True
    for harness in ordered_harnesses:
        row, seat = by_harness[harness]
        listed = bool(seat.get("listed"))
        on = bool(seat.get("on"))
        share = _valid_share(seat.get("share"))
        flag = seat.get("flag")
        cand = _find_candidate(cands, harness, seat.get("model")) if listed else None

        if listed:
            model = _non_empty(seat.get("model")) or (_non_empty(cand.get("model")) if cand else None) or t["harnessDefault"]
        else:
            model = _non_empty(seat.get("model")) or t["unavailable"]

        if cand is not None:
            effort = _non_empty(cand.get("effort")) or t["harnessDefault"]
        else:
            effort = t["unavailable"]

        lean = ROUTING_CONFIG["lean"].get(row.get("difficulty"), t["unavailable"]) if role == "build" else None

        if listed and on and share is not None and (share > 0 or tracked_defaults):
            seat_kind = "share"
            value = f"{share}%" if share > 0 else t["underOneShare"]
            note = t["qaShareNote"] if qa else f"{share}{t['shareOfPrefix']}" if share > 0 else t["underOneNote"]
            live = True
            if share > 0 and remaining > 0:
                pct = min(share, remaining)
                remaining -= pct
                label = f"{model} · {share}" if pct >= 20 else str(share)
                segments.append(BarSegment(harness, pct, label, "harness"))
        elif listed and on and share == 0:
            seat_kind = "fallback"
            value = "0%"
            note = t["qaFallbackNote"] if qa else t["fallbackOnly"]
            live = False
        elif listed and on:
            seat_kind = "list_order"
            value = t["listOrder"]
            note = t["qaListOrderNote"] if qa else t["byListOrder"]
            live = False
        elif listed:
            seat_kind = "omitted"
            value = t["off"]
            note = t["omittedUnmentioned"] if flag == "unmentioned" else t["omittedSaved"]
            live = False
        else:
            seat_kind = "unlisted"
            value = f"{share}%" if share is not None else t["off"]
            note = t["unlisted"]
            live = False

        staged.append({
            "harness": harness,
            "model": model,
            "effort": effort,
            "lean": lean,
            "value": value,
            "note": note,
            "live": live,
            "seat_kind": seat_kind,
            "share": share,
        })

    assigned = 100 - remaining
    has_list_order = any(item["seat_kind"] == "list_order" for item in staged)
    has_share = any(item["seat_kind"] == "share" for item in staged)
    show_rest = remaining > 0 and (has_list_order or (tracked_defaults and has_share))
    if show_rest:
        if assigned == 0:
            rest_label = t["byListOrder"]
        elif remaining >= 20:
            rest_label = f"{t['byListOrder']} · {remaining}"
        else:
            rest_label = str(remaining)
        segments.append(BarSegment("rest", remaining, rest_label, "rest"))

    rows: list[RoutingRow] = []
    for item in staged:
        live = (remaining > 0) if item["seat_kind"] == "list_order" else item["live"]
        rows.append(RoutingRow(
            harness=item["harness"],
            harness_cls=_harness_cls(item["harness"]),
            model=item["model"],
            effort=item["effort"],
            lean=item["lean"],
            value=item["value"],
            note=item["note"],
            live=live,
            seat_kind=item["seat_kind"],
        ))

    summary_parts = [
        f"{item['harness']} {item['share']}"
        for item in staged
        if item["seat_kind"] == "share" and item["share"] > 0
    ]
    if show_rest:
        summary_parts.append(f"{remaining} {t['byListOrder']}" if summary_parts else t["byListOrder"])
    if summary_parts:
        summary = " · ".join(summary_parts)
    elif any(item["seat_kind"] == "fallback" for item in staged):
        summary = t["fallbackOnly"]
    else:
        summary = t["allOff"]

    return RoleView(role, True, summary, lead, rule, tuple(segments), tuple(rows), None, routing_errors)


def _ordered_role_view(
    role: str, routing_state: str | None, roles_map: dict[str, dict], routing_errors: tuple[str, ...],
) -> RoleView:
    t = ROUTING_CONFIG["text"]
    lead = f"{t['orderedLeadPrefix']}{role}{t['orderedLeadSuffix']}"
    rule = ROUTING_CONFIG["rules"]["ordered"]
    if routing_state != "ok":
        if routing_state == "missing":
            empty = t["routingMissing"]
        elif routing_state == "invalid":
            empty = t["routingInvalid"]
        else:
            empty = t["orderUnavailable"]
        return RoleView(role, False, t["unavailable"], lead, rule, (), (), empty, routing_errors)

    entry = roles_map.get(role)
    if entry is None:
        return RoleView(
            role, False, t["unavailable"], lead, rule, (), (), f"{t['emptyMissingRolePrefix']}{role}.", (),
        )
    raw_cands = entry.get("candidates")
    cands = [c for c in raw_cands if isinstance(c, dict) and isinstance(c.get("harness"), str)] if isinstance(raw_cands, list) else []
    if not cands:
        return RoleView(
            role, False, t["noCandidates"], lead, rule, (), (), f"{t['emptyOrderedPrefix']}{role}.", (),
        )

    rows: list[RoutingRow] = []
    for idx, cand in enumerate(cands, 1):
        harness = cand["harness"]
        model = _non_empty(cand.get("model")) or t["harnessDefault"]
        effort = _non_empty(cand.get("effort")) or t["harnessDefault"]
        rows.append(RoutingRow(
            harness=harness,
            harness_cls=_harness_cls(harness),
            model=model,
            effort=effort,
            lean=None,
            value=_ordinal(idx),
            note=t["firstPreference"] if idx == 1 else t["laterPreference"],
            live=idx == 1,
            seat_kind="ordered",
        ))
    first = rows[0]
    segments = (BarSegment(first.harness, 100, f"{first.model}{t['first']}", "harness"),)
    summary = " › ".join(r.harness for r in rows)
    return RoleView(role, False, summary, lead, rule, segments, tuple(rows), None, ())


def _qa_runner(runner: dict) -> str:
    model = _non_empty(runner.get("model"))
    return f"{runner['runner']} ({model})" if model else runner["runner"]


def _qa_projects(projects: object, roles_map: dict[str, dict]) -> tuple[QaProject, ...]:
    """Per-project cloud QA runner order from factory.md. No runners reads as off only when the facts were read."""
    t = ROUTING_CONFIG["text"]
    raw = (roles_map.get("qa") or {}).get("runners")
    read = isinstance(raw, list)
    by_repo: dict[str, list[dict]] = {}
    for runner in raw if read else ():
        if isinstance(runner, dict) and isinstance(runner.get("repo"), str) and isinstance(runner.get("runner"), str):
            by_repo.setdefault(runner["repo"].lower(), []).append(runner)
    rows: list[QaProject] = []
    seen: set[str] = set()
    for project in projects if isinstance(projects, list) else ():
        repo = project.get("repo") if isinstance(project, dict) else None
        if not isinstance(repo, str) or repo.lower() in seen:
            continue
        seen.add(repo.lower())
        runners = by_repo.get(repo.lower())
        if runners:
            order = t["qaFirst"] + t["qaThen"].join(_qa_runner(r) for r in runners)
            rows.append(QaProject(repo, "configured", t["qaSource"], order))
        elif read and project.get("status") == "ok":
            rows.append(QaProject(repo, "disabled", t["qaSource"], t["qaDisabled"]))
        else:
            reason = project.get("reason") if project.get("status") != "ok" else None
            rows.append(QaProject(repo, "unknown", t["qaUnknown"], _non_empty(reason) or t["qaNotRead"]))
    return tuple(rows)


def routing_model(snapshot: dict) -> RoutingView:
    routing = snapshot.get("routing")
    editor = snapshot.get("routing_editor")
    routing_state = routing.get("state") if isinstance(routing, dict) else None
    roles_map = _roles_by_name(routing)
    errors = _routing_errors(routing)
    qa_projects = _qa_projects(snapshot.get("projects"), roles_map)
    roles = tuple(
        _drawn_role_view(role, roles_map, errors, editor)
        if role in DRAWN_ROLES
        else _ordered_role_view(role, routing_state, roles_map, errors)
        for role in ROLES
    )
    roles = tuple(rv._replace(qa_projects=qa_projects) if rv.role == "qa" else rv for rv in roles)
    return RoutingView(
        subtitle=_routing_subtitle(routing),
        mix_text=_mix_text(snapshot.get("mix")),
        roles=roles,
    )


def _seg_html(seg: BarSegment, show_label: bool) -> str:
    pct = max(0, min(100, int(seg.pct)))
    cls = "mc-a-rt-seg-rest" if seg.kind == "rest" else f"mc-a-rt-h-{_harness_cls(seg.harness)}"
    text = _e(seg.label) if show_label else ""
    return f'<span class="mc-a-rt-seg {cls}" data-t="{pct // 10}" data-o="{pct % 10}">{text}</span>'


def _role_button(rv: RoleView, selected: bool) -> str:
    cls = "mc-a-rt-role is-selected" if selected else "mc-a-rt-role"
    pressed = "true" if selected else "false"
    segs = "".join(_seg_html(seg, False) for seg in rv.segments)
    return (
        f'<button class="{cls}" type="button" data-role="{_e(rv.role)}" aria-pressed="{pressed}">'
        f'<span class="mc-a-rt-rh"><b class="mc-a-rt-rn">{_e(rv.role)}</b>'
        f'<span class="mc-a-rt-rs">{_e(rv.summary)}</span></span>'
        f'<span class="mc-a-rt-bar mc-a-rt-bar-sm" aria-hidden="true">{segs}</span>'
        "</button>"
    )


def _routing_row_html(row: RoutingRow) -> str:
    lean = f'<span class="mc-a-rt-field mc-a-rt-lean">{_e(row.lean)}</span>' if row.lean is not None else ""
    val_cls = "mc-a-rt-val mc-a-rt-live" if row.live else "mc-a-rt-val mc-a-rt-dim"
    return (
        f'<div class="mc-a-rt-row mc-a-rt-seat-{row.seat_kind}" '
        f'data-harness="{_e(row.harness)}">'
        f'<span class="mc-a-rt-chip mc-a-rt-h-{row.harness_cls}">{_e(row.harness)}</span>'
        f'<span class="mc-a-rt-field mc-a-rt-model">{_e(row.model)}</span>'
        f'<span class="mc-a-rt-field mc-a-rt-effort">{_e(row.effort)}</span>'
        f"{lean}"
        f'<b class="{val_cls}">{_e(row.value)}</b>'
        f'<span class="mc-a-rt-note">{_e(row.note)}</span>'
        "</div>"
    )


def _qa_policy_html(projects: tuple[QaProject, ...]) -> str:
    t = ROUTING_CONFIG["text"]
    if projects:
        body = '<ul class="mc-a-rt-qa-rows">' + "".join(
            f'<li class="mc-a-rt-qa-row" data-state="{p.state}" data-repo="{_e(p.repo)}">'
            f'<b class="mc-a-rt-qa-repo">{_e(p.repo)}</b>'
            f'<span class="mc-a-rt-qa-src">{_e(p.source)}</span>'
            f'<span class="mc-a-rt-qa-order">{_e(p.order)}</span></li>'
            for p in projects
        ) + "</ul>"
    else:
        body = f'<p class="empty">{_e(t["qaPolicyEmpty"])}</p>'
    return f'<div class="mc-a-rt-qa"><p class="mc-a-rt-qa-head">{_e(t["qaPolicyHead"])}</p>{body}</div>'


def _role_detail(rv: RoleView) -> str:
    t = ROUTING_CONFIG["text"]
    qa = rv.role == "qa"
    bar = (
        f'<div class="mc-a-rt-bar mc-a-rt-bar-lg" aria-hidden="true">'
        f'{"".join(_seg_html(seg, True) for seg in rv.segments)}</div>'
        if rv.segments else ""
    )
    if rv.rows:
        body = '<div class="mc-a-rt-rows">' + "".join(_routing_row_html(row) for row in rv.rows) + "</div>"
    else:
        body = f'<p class="empty mc-a-rt-empty">{_e(rv.empty or "")}</p>'
    errors = (
        '<ul class="mc-a-rt-errors">' + "".join(f"<li>{_e(err)}</li>" for err in rv.errors) + "</ul>"
        if rv.errors else ""
    )
    return (
        f'<div class="mc-a-rt-detail" data-detail-role="{_e(rv.role)}">'
        f'<div class="mc-a-rt-head"><b class="mc-a-rt-title">{_e(rv.role)}</b>'
        f'<span class="mc-a-rt-lead">{_e(rv.lead)}</span></div>'
        f'{_qa_policy_html(rv.qa_projects) if qa else ""}'
        f"{bar}{body}{errors}"
        f'<p class="mc-a-rt-rule">{_e(rv.rule)}</p>'
        f'<p class="mc-a-rt-foot">{_e(t["qaFootApply" if qa else "footApply"])}</p>'
        f'<p class="mc-a-rt-foot mc-a-rt-report">{_e(t["footReportBefore"])}'
        f'<a href="{_e(t["footReportHref"])}">{_e(t["footReportLink"])}</a>'
        f'{_e(t["footReportAfter"])}</p>'
        "</div>"
    )


def _venue_int(val: object, default: int) -> int:
    return val if isinstance(val, int) and not isinstance(val, bool) and 0 <= val <= 100 else default


def _venue_pct_phrase(pct: int) -> str:
    if pct == 0:
        return "all local"
    if pct == 100:
        return "all cloud"
    return f"{pct}% cloud / {100 - pct}% local"


def _venue_mode_label(policy: str, roles: dict) -> str:
    if policy == "local-only":
        return "Paused (Local only)"
    plan = _venue_int(roles.get("plan"), 0)
    build = _venue_int(roles.get("build"), 0)
    raw_fix = roles.get("fix")
    fix = build if raw_fix is None else _venue_int(raw_fix, build)
    if plan == 0 and build == 0 and fix == 0:
        return "All Local"
    if plan == 100 and build == 0 and fix == 0:
        return "Plan in Cloud"
    if plan == 50 and build == 50 and fix == 50:
        return "50 / 50 Split"
    if plan == 100 and build == 100 and fix == 100:
        return "Cloud First"
    return "Custom Mix"


def _venue_plain_summary(policy: str, roles: dict) -> str:
    if policy == "local-only":
        return (
            "All cloud development is paused — every dev job runs on your local machines. "
            "QA still runs in the cloud."
        )
    plan = _venue_int(roles.get("plan"), 0)
    build = _venue_int(roles.get("build"), 0)
    raw_fix = roles.get("fix")
    fix = build if raw_fix is None else _venue_int(raw_fix, build)
    if plan == 0 and build == 0 and fix == 0:
        return (
            "All development runs on your local machines. QA runs in the cloud. "
            "(You can still send a single ticket to the cloud from its ticket page.)"
        )
    fallback = {
        "cloud-first-local-fallback": "If cloud slots are full or unavailable, jobs fall back to your local machines.",
        "cloud-only": "If cloud slots are full, jobs wait in the cloud queue instead of running locally.",
        "local-first-cloud-overflow": "Local machines fill first, then extra jobs overflow to the cloud.",
    }.get(policy, "")
    tail = f" {fallback}" if fallback else ""
    if plan == 100 and build == 100 and fix == 100:
        return f"All development (plan, build, fix) runs in the cloud.{tail}"
    if plan == 100 and build == 0 and fix == 0:
        return f"Planning runs in the cloud (100%). Building and fixing run on your local machines.{tail}"
    if build == fix:
        return f"Plan: {_venue_pct_phrase(plan)} · Build & Fix: {_venue_pct_phrase(build)}.{tail}"
    return (
        f"Plan: {_venue_pct_phrase(plan)} · Build: {_venue_pct_phrase(build)} · "
        f"Fix: {_venue_pct_phrase(fix)}.{tail}"
    )


def _venue_ssr_html(editor: object) -> str:
    if not isinstance(editor, dict):
        return ""
    ver = editor.get("version")
    policy = editor.get("policy") if isinstance(editor.get("policy"), str) else VENUE_CONFIG["defaultPolicy"]
    raw_roles = editor.get("roles") if isinstance(editor.get("roles"), dict) else {}
    saved = _utc(editor.get("saved_at"))
    mode = _venue_mode_label(policy, raw_roles)
    base = (
        f"{mode} · v{ver}"
        if isinstance(ver, int) and not isinstance(ver, bool)
        else f"{mode} · {VENUE_CONFIG['text']['defaults']}"
    )
    status = base + (f" · saved {saved}" if saved else "")
    summary_text = _venue_plain_summary(policy, raw_roles)
    items = []
    for role in VENUE_CONFIG["roles"]:
        meta = VENUE_CONFIG["roleMeta"][role]
        val = raw_roles.get(role, VENUE_CONFIG["defaults"][role])
        if role == "review":
            label = "Local only"
        elif role == "qa" and val == 100:
            label = "Always cloud"
        elif role == "fix" and val is None:
            label = "Same as Build"
        elif val == 0:
            label = "All local"
        elif val == 100:
            label = "All cloud"
        else:
            label = f"{val}% cloud"
        items.append(f"<div><dt>{_e(meta['label'])}</dt><dd>{_e(label)}</dd></div>")
    raw_overrides = editor.get("ticket_overrides")
    overrides = [
        o for o in raw_overrides
        if isinstance(o, dict) and isinstance(o.get("repo"), str) and o.get("ticket_id") is not None
    ] if isinstance(raw_overrides, list) else []
    ov_html = ""
    if overrides:
        joined = ", ".join(f"{o['repo']}#{o['ticket_id']} ({o.get('override', 'auto')})" for o in overrides)
        ov_html = f'<p class="mc-a-vn-note" data-vn-overrides="{len(overrides)}">{_e("Active ticket overrides: " + joined)}</p>'
    return (
        '<div class="mc-a-vn" id="mc-venue">'
        '<div class="mc-a-vn-head">'
        f'<div class="mc-a-vn-heading"><b class="mc-a-vn-title">{_e(VENUE_CONFIG["title"])}</b>'
        f'<span class="mc-a-vn-tag">{_e(VENUE_CONFIG["subtitle"])}</span></div>'
        f'<span class="mc-a-vn-meta">{_e(status)}</span></div>'
        f'<p class="mc-a-vn-say">{_e(summary_text)}</p>'
        f'<dl class="mc-a-vn-summary">{"".join(items)}</dl>'
        f"{ov_html}"
        "</div>"
    )


def routing_panel(view: RoutingView, selected: str = "build", *, venue_editor: object = None) -> str:
    t = ROUTING_CONFIG["text"]
    cur = next((rv for rv in view.roles if rv.role == selected), view.roles[0])
    buttons = "".join(_role_button(rv, rv.role == cur.role) for rv in view.roles)
    inner = (
        f'<p class="mc-a-rt-mix">{_e(view.mix_text)}</p>'
        '<div class="mc-a-rt-wrap">'
        f'<div class="mc-a-rt-roles" role="group" aria-label="{_e(t["rolesLabel"])}">{buttons}</div>'
        f"{_role_detail(cur)}"
        "</div>"
        f"{_venue_ssr_html(venue_editor)}"
    )
    return _panel("routing", ROUTING_CONFIG["title"], inner, count=view.subtitle)


def scorecard_panel(view: report.Scorecard) -> str:
    rows = []
    for row in view.rows:
        cells = "".join(
            f'<div><dt>{_e(label)}</dt><dd>{_e(report.TEXT["unknown"] if value is None else value)}</dd></div>'
            for label, value in zip(report.SCORECARD_COLS, row, strict=True)
        )
        rows.append(f'<dl class="mc-a-score-row">{cells}</dl>')
    if rows:
        inner = "".join(rows)
    else:
        message = report.TEXT["empty_scorecard" if view.present else "no_scorecard"]
        inner = f'<p class="empty">{_e(message)}</p>'
    return _panel("mc-a-scorecard", SCORECARD_TITLE, inner, count=view.sub)


def _half_up(value: float) -> int:
    return math.floor(value + 0.5)


def _tone(room: float) -> str:
    return "ok" if room >= 0.5 else "warn" if room >= 0.2 else "bad"


def _window_cell(window: dict, fresh: bool, now: float) -> tuple[str, str | None]:
    if fresh:
        return f"{_half_up(window['used'] * 100)}% used", None
    if window["state"] == "stale" and window["used"] is not None:
        return f"{_half_up(window['used'] * 100)}% used · stale, read {duration(now - window['observed_at'])} ago", "muted"
    return "not on this plan" if window["state"] == "not on plan" else window["state"], "muted"


def _name(entry: dict) -> str:
    return entry["label"] or entry["account"]


def _view(entry: dict, now: float, *, tone_fn=None) -> dict:
    tone = _tone if tone_fn is None else tone_fn
    state = entry["state"]
    fresh = [w for w in WINDOWS if entry[w]["state"] == "ok"]
    planned = [w for w in WINDOWS if entry[w]["state"] != "not on plan"]
    if state == "no telemetry":
        windows = [(state, "muted")] * len(WINDOWS)
        resets = (state, "muted")
    else:
        windows = [_window_cell(entry[w], w in fresh, now) for w in WINDOWS]
        ends = [entry[w]["resets_at"] for w in fresh if entry[w]["resets_at"] is not None]
        resets = (f"in {duration(min(ends) - now)}", None) if ends else ("no reading", "muted")
    view = {"entry": entry, "windows": windows, "resets": resets, "limit": entry["limit_label"],
            "pct": None, "tone": None, "tag": None, "lit": 0}
    if entry["limit_label"] or not fresh:
        reason = entry["limit_label"] or ("no telemetry" if state == "no telemetry" else "no reading")
        return {**view, "label": f"{_name(entry)} headroom: {reason}"}
    only = WINDOW_NAMES[fresh[0]] if len(fresh) == 1 and len(planned) > 1 else None
    pct = _half_up(entry["headroom"] * 100)
    lit = (2 * pct + 5) // 10
    window = "" if only is None else f", from the {only} window only"
    return {
        **view, "pct": pct, "lit": lit, "tone": "neutral" if only else tone(entry["headroom"]),
        "tag": None if only is None else f"({only} only)",
        "label": f"{_name(entry)} headroom {pct} percent{window}: {lit} of {METER_CELLS} cells lit",
    }


def _project_line(project: dict) -> str:
    rounds = project.get("rounds")
    if project.get("status") != "ok" or not rounds:
        return f"ship mode and round cap: unknown ({project.get('reason') or 'not read'})"
    approver = f" (approver {project['approver']})" if project.get("approver") else ""
    return (
        f"ship mode {project['ship']}{approver} · "
        f"round cap {rounds['low']} low, {rounds['high']} high"
    )


def rules_model(snapshot: dict) -> Rules:
    rules = snapshot.get("rules") or []
    return Rules(
        known=bool(rules),
        rows=(*(Rule(row["key"], row["text"]) for row in rules), Rule("self-heal", SELF_HEAL)),
        projects=tuple((p["repo"], p["tracker"], _project_line(p)) for p in snapshot.get("projects") or []),
    )


def rules_panel(rules: Rules) -> str:
    inner = "" if rules.known else '<p class="empty">rules unavailable</p>'
    inner += '<ul class="mc-a-rules">' + "".join(
        f'<li class="mc-a-rule">{_span("mc-a-k", rule.key)}{_span("mc-a-v", rule.text)}</li>' for rule in rules.rows
    ) + '</ul><div class="sys-sub">projects</div>'
    if rules.projects:
        inner += '<ul class="feed">' + "".join(
            f'<li>{_span("ticket", repo)}{_span("what", tracker)}{_span("sys-proj", line)}</li>'
            for repo, tracker, line in rules.projects
        ) + "</ul>"
    else:
        inner += '<p class="empty">no projects loaded</p>'
    return _panel("rules", "Rules and limits", inner, count=RULES_COUNT)


def _floor():
    from lib.dashboard_pages import floor
    return floor


def _identity_key(raw_hash: object, fallback: str) -> str:
    return f"h:{raw_hash}" if isinstance(raw_hash, str) and raw_hash else f"n:{fallback}"


def squares(account: dict, snapshot: dict) -> tuple[Square, ...]:
    devices = (snapshot.get("slots") or {}).get("devices") or []
    harness = str(account.get("harness") or "")
    declared: dict[str, tuple[str, object, bool]] = {}
    for entry in account.get("signed_in_on") or ():
        if isinstance(entry, dict) and entry.get("device"):
            dev_name = str(entry["device"])
            declared[_identity_key(entry.get("device_hash"), dev_name)] = (
                dev_name,
                entry.get("status"),
                entry.get("device_enabled") is not False,
            )
    probe_down: set[str] = set()
    disabled_devices: set[str] = set()
    for d in devices:
        if not isinstance(d, dict) or not d.get("name"):
            continue
        key = _identity_key(d.get("device_hash"), str(d["name"]))
        if _reach(d.get("probe"))[0] == "out of reach":
            probe_down.add(key)
        if d.get("enabled") is False:
            disabled_devices.add(key)
    ordered: list[tuple[str, str]] = []
    seen: set[str] = set()
    for d in devices:
        if not isinstance(d, dict) or not d.get("name"):
            continue
        name = str(d["name"])
        key = _identity_key(d.get("device_hash"), name)
        if ((harness and harness in (d.get("harnesses") or ())) or key in declared) and key not in seen:
            seen.add(key)
            ordered.append((key, name))
    for key, (dev_name, _, _) in declared.items():
        if key not in seen:
            seen.add(key)
            ordered.append((key, dev_name))
    active = active_local_devices(snapshot)
    result: list[Square] = []
    for key, name in ordered:
        pair = declared.get(key)
        dev_enabled = (key not in disabled_devices) and (pair is None or pair[2])
        if not dev_enabled and name not in active:
            continue
        if pair is None:
            state = "absent"
        elif key in probe_down:
            state = "unreachable"
        else:
            status = pair[1]
            if status in SIGN_STATES and status != "absent":
                state = str(status)
            else:
                state = "unchecked"
        result.append(Square(name, state, dev_enabled))
    return tuple(result)


def accounts_model(snapshot: dict) -> tuple[AccountRow, ...]:
    usage_by_key = {
        _identity_key(entry.get("account_hash"), str(entry["account"])): entry
        for entry in ((snapshot.get("usage") or {}).get("accounts") or ())
        if isinstance(entry, dict) and entry.get("account")
    }
    now = snapshot.get("generated_at_epoch")
    rows: list[AccountRow] = []
    for account in snapshot.get("accounts") or ():
        if not isinstance(account, dict):
            continue
        acc_id = str(account.get("id") or account.get("name") or "")
        acc_label = _non_empty(account.get("label"))
        acc_hash = _non_empty(account.get("account_hash"))
        harness = str(account.get("harness") or "")
        plan = _non_empty(account.get("plan"))
        usage_entry = usage_by_key.get(_identity_key(acc_hash, acc_id))
        if usage_entry is not None and now is not None:
            fr = _floor()._room(usage_entry, now)
            room = Room(fr.left, fr.tone, fr.lit, fr.note)
        else:
            room = Room("—", "muted", 0, "")
        not_tracked = _non_empty(account.get("not_tracked"))
        detail = room.note or (f"not tracked: {not_tracked}" if not_tracked else "")
        windows = " · ".join(part for part in (plan, detail) if part)
        ro = account.get("read_only")
        read_only = ro if isinstance(ro, str) and ro in READ_ONLY_TEXT else None
        strip_key = f"head-{harness}-{acc_hash or acc_id}"
        raw_id = account.get("id")
        valid_id = isinstance(raw_id, str) and ACCOUNT_ID.fullmatch(raw_id) is not None
        can_check = ro != "external" and harness != EXTERNAL and valid_id
        can_manage = ro is None and harness != EXTERNAL and valid_id and raw_id not in DEFAULT_ACCOUNT_IDS
        auth_mode = _non_empty(account.get("auth_mode")) or "oauth"
        paused = bool(account.get("paused"))
        placement = _non_empty(account.get("placement")) or "explicit"
        raw_shards = account.get("shard_count")
        shard_count = raw_shards if type(raw_shards) is int else None
        rows.append(AccountRow(
            acc_id, harness, plan, room, windows, squares(account, snapshot), read_only,
            strip_key, can_check, auth_mode, paused, placement, shard_count, acc_label, can_manage,
        ))
    return tuple(rows)


def _account_row_html(row: AccountRow) -> str:
    tints = _floor().TONE_TINT
    meter = px_strip(
        row.strip_key,
        effect="meter",
        tint=tints.get(row.room.tone, tints["muted"]),
        used=row.room.lit,
        slots=METER_CELLS,
        still=True,
        cell=2,
        height=8,
    )
    devs_parts = []
    for sq in row.squares:
        tone, label = SIGN_STATES[sq.state]
        cls = "mc-a-dv muted is-off" if not sq.enabled else f"mc-a-dv {tone}"
        suffix = " · off" if not sq.enabled else (" · sign in" if sq.state == "signed-out" else (" · wrong login" if sq.state == "mismatch" else ""))
        sr_label = "device off" if not sq.enabled else label
        devs_parts.append(
            f'<span class="{cls}" data-device="{_e(sq.device)}" data-state="{_e(sq.state)}">'
            f'<span class="mc-a-sq" aria-hidden="true"></span>{_e(sq.device)}{_e(suffix)}{_span("vh", ", " + sr_label)}'
            "</span>"
        )
    devs = "".join(devs_parts)
    ro = (
        f'<span class="mc-a-ro">{_chip(READ_ONLY_TEXT[row.read_only], "muted")}</span>'
        if row.read_only in READ_ONLY_TEXT else ""
    )
    check = (
        '<button class="mc-a-rt-btn" type="button" data-op="doctor" disabled="">Check sign-in</button>'
        '<span class="mc-m-out" role="status"></span>' if row.can_check else ""
    )
    signin = "".join(
        _span("muted", f"{sq.device}: sign in at the device")
        for sq in row.squares
        if sq.enabled and sq.state in NEEDS_SIGN_IN
    )
    badges = ""
    if row.auth_mode == "api_key":
        badges += _chip("api key", "muted")
    elif row.auth_mode == "endpoint":
        badges += _chip("endpoint", "muted")
    if row.placement == "shard" and row.shard_count:
        badges += _chip(f"shard:{row.shard_count}", "muted")
    elif row.placement == "all":
        badges += _chip("all devices", "muted")
    if row.paused:
        badges += _chip("paused", "warn")
    title = row.label or row.id
    sub_id = _span("mc-a-subid", row.id) if row.label and row.label != row.id else ""
    return (
        f'<div class="mc-a-row" data-account="{_e(row.id)}" data-harness="{_e(row.harness)}">'
        f'<span class="mc-a-who"><span class="mc-a-chip mc-a-rt-h-{_harness_cls(row.harness)}">{_e(row.harness)}</span>'
        f'<span class="mc-a-name"><b class="mc-a-id">{_e(title)}</b>{sub_id}</span>{badges}</span>'
        f'<span class="mc-a-room"><span class="mc-a-meter" aria-hidden="true">{meter}</span>'
        f'<b class="mc-a-left {row.room.tone}">{_e(row.room.left)}</b></span>'
        f'<span class="mc-a-win">{_e(row.windows)}</span>'
        f'<span class="mc-a-devs">{devs}</span>'
        f"{ro}{check}{signin}"
        "</div>"
    )


def _add_devices(snapshot: dict, harness: str) -> tuple[tuple[tuple[str, bool], ...], bool]:
    active = active_local_devices(snapshot)
    raw = [
        (device.get("name"), device.get("enabled") is not False)
        for device in (snapshot.get("slots") or {}).get("devices") or ()
        if isinstance(device, dict) and harness in (device.get("harnesses") or ())
        and (device.get("enabled") is not False or device.get("name") in active)
    ]
    valid: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for name, enabled in raw:
        if isinstance(name, str) and DEVICE_NAME.fullmatch(name) and name != EXTERNAL:
            if name not in seen:
                seen.add(name)
                valid.append((name, enabled))
    valid_count = sum(
        1 for name, _ in raw
        if isinstance(name, str) and DEVICE_NAME.fullmatch(name) and name != EXTERNAL
    )
    return tuple(valid), valid_count != len(raw)


def _add_account_html(devices: tuple[tuple[str, bool], ...], unavailable: bool) -> str:
    options = "".join(f'<option value="{h}">{h}</option>' for h in SIGNIN_HARNESSES)
    auth_options = "".join(f'<option value="{k}">{_e(label)}</option>' for k, label in AUTH_MODES)
    scope_options = "".join(f'<option value="{k}">{_e(label)}</option>' for k, label in ENDPOINT_SCOPES)
    place_options = "".join(f'<option value="{k}">{_e(label)}</option>' for k, label in PLACEMENTS)
    box_parts = []
    for name, enabled in devices:
        lbl_cls = "" if enabled else ' class="muted"'
        chk_attr = ' checked=""' if enabled else ""
        off_text = "" if enabled else " (off)"
        box_parts.append(
            f'<label{lbl_cls}>'
            f'<input type="checkbox" data-device="{_e(name)}"{chk_attr} disabled="">'
            f'{_e(name)}{off_text}</label>'
        )
    boxes = "".join(box_parts)
    if unavailable:
        boxes += _span("muted", UNAVAILABLE_DEVICES)
    elif not boxes:
        boxes = '<span class="muted">No devices run this harness.</span>'
    return (
        '<details class="mc-a-add-details"><summary class="mc-a-add-toggle">+ Add account</summary>'
        '<div class="mc-a-add"><div class="mc-a-add-fields">'
        '<label>Account name<input type="text" data-field="id" placeholder="e.g. claude-work" disabled=""></label>'
        '<label>Provider<select data-field="harness" disabled="">' + options + '</select></label>'
        '<label>Max jobs<input type="number" data-field="max_jobs" min="1" max="64" '
        'placeholder="1–64" disabled=""></label>'
        '<button class="mc-a-rt-btn" type="button" data-op="add" disabled="">Add account</button></div>'
        '<div class="mc-a-add-devices" role="group" aria-label="Devices">' + boxes + '</div>'
        '<details class="mc-a-add-adv"><summary>Advanced options (API key, local endpoint, sharding)</summary>'
        '<div class="mc-a-add-fields">'
        '<label>Auth<select data-field="auth_mode" disabled="">' + auth_options + '</select></label>'
        '<label>Placement<select data-field="placement" disabled="">' + place_options + '</select></label>'
        '</div>'
        '<div class="mc-a-add-extra" hidden>'
        '<label hidden>Endpoint<input type="url" data-field="endpoint" placeholder="local or tailnet URL" disabled=""></label>'
        '<label hidden>Scope<select data-field="endpoint_scope" disabled="">' + scope_options + '</select></label>'
        '<label hidden>Shards<input type="number" data-field="shard_count" min="1" max="64" placeholder="1–64" disabled=""></label>'
        '<label hidden>API key<input type="password" data-field="api_key" autocomplete="off" placeholder="write-only" disabled=""></label>'
        '</div></details>'
        '<span class="mc-m-out" role="status"></span>'
        f'<p>{_e(ADD_NOTE)}</p></div></details>'
    )


def accounts_panel(rows: tuple[AccountRow, ...], devices: tuple[tuple[tuple[str, bool], ...], bool], alerts: str = "") -> str:
    count = f"{_plural(len(rows), 'account')} · {ACCOUNTS_NOTE}"
    inner = '<div class="mc-a-rows">' + "".join(_account_row_html(row) for row in rows) + "</div>" if rows else ""
    return _panel("mc-accounts", "Accounts", alerts + inner + _add_account_html(*devices), count=count)


def _attention_list(pairs: list[dict[str, object]]) -> str:
    rows = []
    for pair in pairs:
        label = f"{pair['account']}@{pair['device']}"
        status = "needs attention" if pair["held"] else "signed out"
        href = pair["signin_href"]
        action = f'<a class="mc-a-alert-btn" href="{_e(href)}">Sign in</a>' if href else ""
        rows.append(
            f'<li class="mc-a-alert">{_span("mc-a-pair", label)}'
            f'{_span("mc-a-status", status)}{action}</li>'
        )
    return '<ul class="mc-a-alerts">' + "".join(rows) + "</ul>" if rows else ""


def main(snapshot: dict) -> str:
    pairs = dashboard_accounts.attention_pairs(snapshot.get("accounts") or [])
    return (
        head("accounts.html", len(pairs))
        + accounts_panel(accounts_model(snapshot), _add_devices(snapshot, SIGNIN_HARNESSES[0]), _attention_list(pairs))
        + routing_panel(routing_model(snapshot), venue_editor=snapshot.get("venue_editor"))
        + scorecard_panel(report.scorecard_view(snapshot))
        + rules_panel(rules_model(snapshot))
    )
