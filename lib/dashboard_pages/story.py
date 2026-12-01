from __future__ import annotations

import json

from lib.dashboard_pages.ticket_detail import _no_ticket
from lib.dashboard_static import read_asset

STORY_TILES = {
    "running": ("elapsed", "heartbeat", "round", "hops"),
    "queued": ("waiting", "not_started", "round", "hops"),
    "idle": ("in_state", "record_round", "hops", "jobs"),
    "shipped": ("total", "rounds_done", "hops", "spend"),
    "stopped": ("stopped_for", "hops_before", "stop_round", "jobs"),
}

CSS = read_asset("css/story.css")
SCRIPT = read_asset("js/story.js").replace("__STORY__", json.dumps({"tiles": STORY_TILES}))


def story_main(snapshot: dict) -> str:
    return f'<div id="storyview">{_no_ticket(None, False, "tickets.html", "Tickets page")}</div>'
