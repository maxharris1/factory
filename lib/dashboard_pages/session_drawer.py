from __future__ import annotations

from lib.dashboard_pages.common import full_job_id
from lib.dashboard_static import read_asset

CSS = read_asset("css/session_drawer.css")
SCRIPT = read_asset("js/live_thread.js") + read_asset("js/session_drawer.js")

QA_LANE_TONES = {
    "launching": "accent",
    "running": "accent",
    "reported": "ok",
    "dropped": "bad",
    "gap": "warn",
    "cancelled": "muted",
    "timed-out": "bad",
}


def qa_lane_id(lane: dict) -> str | None:
    return full_job_id(lane.get("lane"))


def qa_lane_tone(lane: dict) -> str:
    return QA_LANE_TONES.get(str(lane.get("state") or ""), "muted")
