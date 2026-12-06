from __future__ import annotations

import math

from lib.dashboard_pages.common import _e


# A job tile per PX state (common.PX_STATE carries the strip). `verbs` rotate while the job
# works; `text` is the fixed line 2 otherwise; `tone` colours it; `chip` is the state chip
# (none on healthy work); `hb` is the heartbeat bar's rule; `bad` gives the red border.
TILE_STATE: dict[str, dict] = {
    "plan": {"verbs": ["Pondering", "Sketching", "Scheming"], "tone": "live", "hb": "live"},
    "build": {"verbs": ["Assembling", "Stacking", "Forging"], "tone": "live", "hb": "live"},
    "review": {"verbs": ["Scrutinizing", "Combing", "Squinting"], "tone": "live", "hb": "live"},
    "fix": {"verbs": ["Patching", "Mending", "Tinkering"], "tone": "live", "hb": "live"},
    "clarify": {"verbs": ["Clarifying", "Untangling", "Answering"], "tone": "live", "hb": "live"},
    "update-from-main": {"verbs": ["Merging", "Syncing", "Reconciling"], "tone": "live", "hb": "live"},
    "claimed": {"text": "waiting to start", "tone": "", "chip": ["claimed", "warn"], "hb": "none"},
    "stale": {"text": "no heartbeat", "tone": "warn", "chip": ["stale", "warn"], "hb": "warn"},
    "dead": {"text": "runner dead", "tone": "bad", "chip": ["dead", "bad"], "hb": "bad", "bad": True},
    "overdue": {"text": "overdue", "tone": "bad", "hb": "bad", "bad": True},
    "stuck": {"text": "ticket stuck", "tone": "bad", "chip": ["stuck", "bad"], "hb": "bad", "bad": True},
    "unknown": {"text": None, "tone": "", "hb": "live"},
    "ci-running": {"verbs": ["Testing", "Checking", "Linting"], "tone": "live", "hb": "none"},
    "ci-queued": {"verbs": ["Queueing", "Waiting", "Lining up"], "tone": "warn", "hb": "none"},
    "ci-failed": {"text": "CI failed", "tone": "bad", "hb": "none", "bad": True},
}

GLYPH_ORDER = [2, 0, 1, 3]


def verb_at(state: str, secs: int, seed: int) -> str:
    verbs = TILE_STATE[state]["verbs"]
    return verbs[math.floor((secs + seed * 1.7) / 4) % len(verbs)] + "…"


def _letters(text: str) -> str:
    return "".join(f"<span>{_e(ch)}</span>" for ch in text)


def _tone(cls: str) -> str:
    return f" {cls}" if cls else ""
