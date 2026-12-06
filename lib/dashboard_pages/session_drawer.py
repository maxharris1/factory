from __future__ import annotations

import re

from lib.dashboard_pages.common import _e
from lib.dashboard_static import read_asset

CSS = read_asset("css/session_drawer.css")
SCRIPT = read_asset("js/session_drawer.js")


def drawer_button(row: dict, cls: str, text: str) -> str:
    """The script's drawerTrigger(row, cls, text) as markup: the button that opens the row's job in the
    Session Drawer, or "" when the row has no full job id."""
    parts = row.get("job_parts")
    if not (isinstance(parts, list) and len(parts) == 2
            and all(isinstance(p, str) and re.fullmatch(r"[a-f0-9]{16}", p) for p in parts)):
        return ""
    job = "".join(parts)
    return (
        f'<button class="{_e(cls)}" type="button" data-drawer-job="{job}" aria-haspopup="dialog" '
        f'aria-label="{_e(f"Open the live session of job {job[:8]}")}">{_e(text)}</button>'
    )
