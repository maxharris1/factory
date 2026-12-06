from __future__ import annotations

import re

from lib.dashboard_pages.common import _e
from lib.dashboard_static import read_asset

CSS = read_asset("css/session_drawer.css")
SCRIPT = read_asset("js/session_drawer.js")


def drawer_button(row: dict, cls: str, text: str, label: str = "Open the live session of job") -> str:
    parts = row.get("job_parts")
    if not (isinstance(parts, list) and len(parts) == 2
            and all(isinstance(p, str) and re.fullmatch(r"[a-f0-9]{16}", p) for p in parts)):
        return ""
    job = "".join(parts)
    return (
        f'<button class="{_e(cls)}" type="button" data-drawer-job="{job}" aria-haspopup="dialog" '
        f'aria-label="{_e(f"{label} {job[:8]}")}">{_e(text)}</button>'
    )


def replay_button(job: dict) -> str:
    if job.get("finished") is True and job.get("has_stream") is True:
        return drawer_button(job, "replay", "Replay", "Replay the session of job")
    return ""
