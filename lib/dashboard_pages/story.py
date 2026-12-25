from __future__ import annotations

import json
import re

from lib.dashboard_flow import FLOWMAP_TINT, STOP_RED
from lib.dashboard_pages.common import _e
from lib.dashboard_pages.slots import TILE_STATE
from lib.dashboard_static import read_asset
from lib.max_actions import ACTIONS
from lib.queue import STOPPED_BY_APPROVER

PANELS = {
    "none": ("No ticket chosen", ""),
    "loading": ("Loading ticket", "Loading ticket {}… "),
    "missing": ("Ticket not found", "{} is not a tracked ticket. "),
}

LANE = {
    "intake": "ask",
    "questions": "ask",
    "waiting-max": "ask",
    "planning": "plan",
    "plan-check": "plan",
    "building": "build",
    "fixing": "build",
    "updating": "ship",
    "review": "review",
    "capped": "review",
    "ship": "ship",
    "awaiting-ok": "ship",
    "waiting-external": "ship",
    "merge-queue": "ship",
    "merged": "shipped",
    "post-merge": "shipped",
    "done": "shipped",
    "handed-off": "shipped",
    "refused": "stop",
    "abandoned": "stop",
    "stuck": "stop",
    "blocked": "stop",
}

BAND_PATH = ("plan", "build", "review", "qa", "ship")
BAND_THEN = {
    "ask": BAND_PATH,
    **{stage: BAND_PATH[i + 1:] for i, stage in enumerate(BAND_PATH)},
    "shipped": (),
    "stop": (),
}

TINT = FLOWMAP_TINT
STOP = STOP_RED

JOURNEY_SCRIPT = read_asset("js/journey_canvas.js").replace(
    "__JOURNEY__", json.dumps({"lane": LANE, "tint": TINT, "stop": STOP}, sort_keys=True)
)

VERBS = {name: spec["verbs"] for name, spec in TILE_STATE.items() if "verbs" in spec}
HB_TONE = {"live": "ok", "warn": "warn", "bad": "bad", "none": ""}
HEARTBEAT_TONE = {name: HB_TONE[spec["hb"]] for name, spec in TILE_STATE.items()}
STOP_TINT = STOP
TRACKER_NAMES = {"github": "GitHub", "linear": "Linear"}
SECTION_ORDER = ("journey", "next", "chart")
PHONE = "(max-width:699.98px)"
EXPOSURE_FIELDS = (("round", "review round", ""), ("model", "model", ""), ("effort", "effort", ""),
                   ("harness", "harness", ""), ("cli_version", "CLI version", ""),
                   ("brief_sha256", "brief sha256", ""), ("skill_paths", "skill paths", ", "), ("host", "host", ""),
                   ("factory_revision", "factory revision", ""))
LIVE_KINDS = ("running", "queued")
RECORD_FLAGS = ("stopped", "shipped")
ROW_FROM_TICKET = ("tracker", "source", "pr")
_ENDED = ("journey", "chart")
TICKET_KINDS = {
    "running": {"started": True, "still": False, "tail": "device", "strip": {},
                "tiles": ("elapsed", "heartbeat", "round", "hops"),
                "sections": ("journey", "next", "exposure", "chart")},
    "queued": {"started": False, "still": True, "tail": "queued", "strip": {},
               "tiles": ("waiting", "not_started", "round", "hops"), "sections": SECTION_ORDER},
    "stopped": {"started": False, "still": True, "tail": "", "line": "stopped",
                "strip": {"effect": "static", "tint": "#f7768e", "seed": 5},
                "tiles": ("stopped_for", "hops_before", "stop_round"), "lead": ("why",), "sections": _ENDED},
    "shipped": {"started": False, "still": True, "tail": "", "line": "shipped",
                "strip": {"effect": "off", "done": True, "tint": "#9ece6a"},
                "tiles": ("total", "rounds_done", "hops", "cost"), "sections": ("summary", "journey", "ended", "chart")},
    "idle": {"started": False, "still": True, "tail": "", "strip": {},
             "tiles": ("in_state", "record_round", "hops"), "sections": ("journey", "next", "chart")},
}
HOW = {"merged": ("merged", "merge"), "handed-off": ("handed off", "hand-off")}
END_PHASES = ("Stop", "Shipped")
END_TINT = {"shipped": "#9ece6a", "stopped": STOP_TINT}
JOURNEY_SUB = "this ticket through time · pick a step for its reason"
JOURNEY_TAP = "tap a step for its reason"

STORY_TILES = {
    "running": ("elapsed", "heartbeat", "round", "hops"),
    "queued": ("waiting", "not_started", "round", "hops"),
    "idle": ("in_state", "record_round", "hops", "jobs"),
    "shipped": ("total", "rounds_done", "hops", "spend"),
    "stopped": ("stopped_for", "hops_before", "stop_round", "jobs"),
}

STEER_LINES = {
    "no-spool": "Steering is off on this factory",
    "telemetry-off": "This run is not recorded",
    "unsupported-harness": "This agent takes no nudges",
    "codex-refusal": "Codex started in a mode it cannot be steered in",
    "claude-no-stream": "Claude started without a live pipe",
    "no-factory-root": "The device has no factory checkout",
}

STORY_UNREAD = {
    "no-id": "no verdict comment is recorded for this round",
    "no-session": "you are not signed in to GitHub",
    "csrf": "you are not signed in to GitHub",
    "not-approver": "your GitHub account is not an approver",
    "not-in-snapshot": "the factory no longer lists this comment",
    "not-found": "this dashboard does not read GitHub for this address",
    "http-404": "this dashboard does not read GitHub",
    "rate-limited": "too many reads, try again shortly",
    "github": "GitHub did not answer",
    "github-status": "GitHub answered {n}",
    "network": "the dashboard server did not answer",
}

_UNCHANGED = " Nothing was changed."
STORY_HOLD = {
    "hold": "Hold at ship",
    "release": "Release the hold",
    "signIn": "Sign in as the approver to use this.",
    "signInAgain": "GitHub needs a new sign-in before the hold can be read.",
    "checking": "Checking hold state...",
    "saving": "Saving...",
    "unsure": "No confirmation came back, so this may have gone through. The button catches up on the next update.",
    "ok": {
        "hold": {
            "labelled": "Held. The factory waits for your OK at ship.",
            "already": "Already held. The factory waits for your OK at ship.",
        },
        "release": {
            "removed": "Released. The factory acts on its next poll, usually within 4 minutes.",
            "already": "Already released.",
        },
    },
    "refusal": {
        "no-session": "Your GitHub session has ended. Sign in again." + _UNCHANGED,
        "csrf": "Refresh the page to renew your session before trying again." + _UNCHANGED,
        "origin": "The dashboard refused this request from its origin." + _UNCHANGED,
        "not-approver": "Only the factory's approver can hold or release a ship." + _UNCHANGED,
        "not-hold-approver": "Your GitHub account is not the hold approver for this project." + _UNCHANGED,
        "bad-op": "The dashboard sent a hold action it does not understand." + _UNCHANGED,
        "bad-ref": "The dashboard could not identify this pull request." + _UNCHANGED,
        "linear-ref": "This ticket uses Linear." + _UNCHANGED,
        "linear-ticket": "This ticket uses Linear." + _UNCHANGED,
        "not-github": "This project does not track tickets in GitHub." + _UNCHANGED,
        "not-in-snapshot": "This pull request is no longer in the factory snapshot." + _UNCHANGED,
        "no-hold-rule": "This project has no hold at ship." + _UNCHANGED,
        "not-pull-request": "This is not an open pull request." + _UNCHANGED,
        "closed": "This pull request is closed." + _UNCHANGED,
        "no-such-label": "This hold label does not exist in the GitHub repository." + _UNCHANGED,
        "snapshot-unavailable": "The dashboard could not read the latest snapshot." + _UNCHANGED,
        "not-found": "Hold actions are unavailable on this dashboard." + _UNCHANGED,
        "github": "GitHub could not complete this hold request." + _UNCHANGED,
        "github-status": "GitHub answered {n} ({hint})." + _UNCHANGED,
        "network": "The dashboard server did not answer." + _UNCHANGED,
        "fallback": "The hold could not be changed." + _UNCHANGED,
    },
}

STORY_CONTEXT = {
    "title": "Project context",
    "loading": "Reading project context…",
    "unavailable": "Project context is unavailable: this snapshot does not record it for this ticket.",
    "noJobs": "No job of this ticket has recorded project context.",
    "none": "No project context was supplied to this job.",
    "jobUnavailable": {
        "not-recorded": "This job's project context was not recorded.",
        "unreadable": "This job's project context could not be read.",
    },
    "reasons": {
        "required-policy": "required project policy",
        "retrieved": "retrieved for this task",
        "trusted-fallback": "trusted fallback",
        "other": "other",
    },
}

STORY_VENUE = {
    "label": "Venue",
    "options": ("auto", "local", "cloud"),
    "labels": {"auto": "Auto", "local": "Local", "cloud": "Cloud"},
    "queued": "queued (applies within ~2 min)",
    "applied": "venue override saved",
    "errors": {
        "not-approver": "Only the approver can change venue overrides.",
        "no-session": "Your sign-in session expired; sign in again.",
        "csrf": "Session token did not match; reload and try again.",
        "not-in-snapshot": "Venue settings were missing from this snapshot.",
        "bad-repo": "Repository name was rejected.",
        "bad-ticket": "Ticket id was rejected.",
        "unknown-override": "Venue override must be auto, local or cloud.",
        "no-orch-db": "Orchestrator database is unavailable.",
        "venue-db": "Venue database could not be updated.",
        "network": "The dashboard server did not answer.",
    },
}

_CORE_DETAIL = {"VERBS": VERBS, "HB": HEARTBEAT_TONE, "TRACKERS": TRACKER_NAMES, "KINDS": TICKET_KINDS,
                "LIVEKINDS": LIVE_KINDS, "RECORDFLAGS": RECORD_FLAGS, "ROWFROMTICKET": ROW_FROM_TICKET,
                "PANELS": PANELS, "ENDTINT": END_TINT, "HOW": HOW, "ENDPHASES": END_PHASES, "PHONE": PHONE,
                "JOURNEYSUB": JOURNEY_SUB, "JOURNEYTAP": JOURNEY_TAP, "EXPOSURE": EXPOSURE_FIELDS}
_CORE_SCRIPT = re.sub(r"__([A-Z]+)__", lambda m: json.dumps(_CORE_DETAIL[m.group(1)]), read_asset("js/story_core.js"))
SCRIPT_CORE = JOURNEY_SCRIPT + _CORE_SCRIPT

CSS = read_asset("css/story.css") + read_asset("css/ticket_band.css") + read_asset("css/run_view.css") + read_asset(
    "css/run_message.css") + read_asset("css/run_rail.css") + read_asset("css/run_activity.css") + read_asset(
    "css/run_steer.css") + read_asset("css/run_end.css") + read_asset("css/qa_run.css") + read_asset(
    "css/qa_proof.css") + read_asset("css/qa_run_actions.css") + read_asset("css/qa_lane.css") + read_asset(
    "css/qa_lane_checkpoints.css")
SCRIPT = read_asset("js/story.js").replace("__STORY__", json.dumps({
    "tiles": STORY_TILES, "unread": STORY_UNREAD, "stoppedReason": STOPPED_BY_APPROVER,
    "hold": STORY_HOLD, "steerLines": STEER_LINES, "context": STORY_CONTEXT,
    "venue": STORY_VENUE,
    "actionLabels": {name: spec.label for name, spec in ACTIONS.items()},
})) + read_asset("js/ticket_band.js").replace("__BAND__", json.dumps({"lane": LANE, "then": BAND_THEN})) + read_asset(
    "js/ticket_view.js") + read_asset("js/live_thread.js") + read_asset("js/run_rail.js") + read_asset(
    "js/run_message.js") + read_asset("js/run_view.js") + read_asset("js/run_activity.js") + read_asset(
    "js/run_steer.js") + read_asset("js/run_end.js") + read_asset("js/qa_run.js") + read_asset("js/qa_proof.js") + read_asset(
    "js/qa_run_actions.js") + read_asset(
    "js/qa_lane.js") + read_asset("js/qa_lane_checkpoints.js")


def _no_ticket(address: str | None, loaded: bool) -> str:
    title, lead = PANELS["none" if address is None else "missing" if loaded else "loading"]
    return (
        f'<section class="panel"><h1><span>{title}</span></h1>'
        f'<p class="empty">{lead.format(_e(address))}Pick a ticket on the <a href="tickets.html">Tickets page</a>.</p></section>'
    )


def story_main(snapshot: dict) -> str:
    return f'<div id="storyview">{_no_ticket(None, False)}</div>'
