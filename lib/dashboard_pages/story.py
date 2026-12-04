from __future__ import annotations

import json

from lib.dashboard_pages.ticket_detail import _no_ticket
from lib.dashboard_static import read_asset
from lib.queue import STOPPED_BY_APPROVER

STORY_TILES = {
    "running": ("elapsed", "heartbeat", "round", "hops"),
    "queued": ("waiting", "not_started", "round", "hops"),
    "idle": ("in_state", "record_round", "hops", "jobs"),
    "shipped": ("total", "rounds_done", "hops", "spend"),
    "stopped": ("stopped_for", "hops_before", "stop_round", "jobs"),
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

CSS = read_asset("css/story.css")
SCRIPT = read_asset("js/story.js").replace("__STORY__", json.dumps({
    "tiles": STORY_TILES, "unread": STORY_UNREAD, "stoppedReason": STOPPED_BY_APPROVER,
}))


def story_main(snapshot: dict) -> str:
    return f'<div id="storyview">{_no_ticket(None, False, "tickets.html", "Tickets page")}</div>'
