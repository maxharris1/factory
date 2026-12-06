from __future__ import annotations

import json

from lib.dashboard_pages.common import _e
from lib.dashboard_static import read_asset
from lib.queue import STOPPED_BY_APPROVER

PANELS = {
    "none": ("No ticket chosen", ""),
    "loading": ("Loading ticket", "Loading ticket {}… "),
    "missing": ("Ticket not found", "{} is not a tracked ticket. "),
}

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

_UNCHANGED = " Nothing was changed."
STORY_HOLD = {
    "hold": "Hold at ship",
    "release": "Release the hold",
    "signIn": "Sign in as the approver to use this.",
    "checking": "Checking hold state...",
    "saving": "Saving...",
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

CSS = read_asset("css/story.css")
SCRIPT = read_asset("js/story.js").replace("__STORY__", json.dumps({
    "tiles": STORY_TILES, "unread": STORY_UNREAD, "stoppedReason": STOPPED_BY_APPROVER,
    "hold": STORY_HOLD,
}))


def _no_ticket(address: str | None, loaded: bool, href: str = "job.html", name: str = "Tickets board") -> str:
    title, lead = PANELS["none" if address is None else "missing" if loaded else "loading"]
    return (
        f'<section class="panel"><h1><span>{title}</span></h1>'
        f'<p class="empty">{lead.format(_e(address))}Pick a ticket on the <a href="{href}">{name}</a>.</p></section>'
    )


def story_main(snapshot: dict) -> str:
    return f'<div id="storyview">{_no_ticket(None, False, "tickets.html", "Tickets page")}</div>'
