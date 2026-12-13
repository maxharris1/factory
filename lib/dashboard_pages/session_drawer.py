from __future__ import annotations

from lib.dashboard_pages.common import _e, full_job_id
from lib.dashboard_static import read_asset

CSS = read_asset("css/session_drawer.css")
SCRIPT = read_asset("js/live_thread.js") + read_asset("js/session_drawer.js")

QA_ACTIVE_STATES = frozenset({"launching", "running"})
QA_LANE_TONES = {
    "launching": "accent",
    "running": "accent",
    "reported": "ok",
    "dropped": "bad",
    "gap": "warn",
    "cancelled": "muted",
    "timed-out": "bad",
}


def _drawer_button_id(job: str | None, cls: str, text: str, label: str) -> str:
    if not job:
        return ""
    return (
        f'<button class="{_e(cls)}" type="button" data-drawer-job="{job}" aria-haspopup="dialog" '
        f'aria-label="{_e(f"{label} {job[:8]}")}">{_e(text)}</button>'
    )


def drawer_button(row: dict, cls: str, text: str, label: str = "Open the live session of job") -> str:
    return _drawer_button_id(full_job_id(row.get("job_parts")), cls, text, label)


def replay_button(job: dict) -> str:
    if job.get("finished") is True and job.get("has_stream") is True:
        return drawer_button(job, "replay", "Replay", "Replay the session of job")
    return ""


def qa_lane_id(lane: dict) -> str | None:
    return full_job_id(lane.get("lane"))


def qa_lane_tone(lane: dict) -> str:
    return QA_LANE_TONES.get(str(lane.get("state") or ""), "muted")


def qa_drawer_button(lane: dict, text: str | None = None) -> str:
    job = qa_lane_id(lane)
    if not job:
        return ""
    btn_text = text if text is not None else ("Live" if lane.get("state") in QA_ACTIVE_STATES else "Session")
    label = f"Open QA lane {lane.get('lane_no')} ({lane.get('runner')})"
    return _drawer_button_id(job, "qa-drawer", btn_text, label)
