"""Helpers every page uses, the base CSS, the script runtime (head and tail) and
PixelStrip (#138, docs/design/mission-control/SPEC.md section 6)."""

from __future__ import annotations

import html
import json
import re
import urllib.parse
from decimal import Decimal, ROUND_HALF_UP

from lib.exposure import UNKNOWN
from lib.pr_title import label
from lib.dashboard_static import read_asset


CSS_BASE = read_asset("css/common_base.css")


CSS_PANEL = read_asset("css/common_panel.css")


CSS_PARTS = read_asset("css/common_parts.css")


CSS_MISC = read_asset("css/common_misc.css")


CSS_TAIL = read_asset("css/common_tail.css")


QA_TONES = {"queued": "muted", "running": "accent", "PASS": "ok", "FAIL": "bad", "BLOCKED": "warn"}
SCENARIO_TONES = {"verified": "ok", "failed": "bad", "needs-human": "warn", "inconclusive": "muted"}


SCRIPT_HEAD = (
    read_asset("js/common_head.js")
    .replace("__QA_TONES__", json.dumps(QA_TONES, separators=(",", ":")))
    .replace("__SCENARIO_TONES__", json.dumps(SCENARIO_TONES, separators=(",", ":")))
)


SCRIPT_GITHUB = read_asset("js/common_github.js")



SCRIPT_TAIL = read_asset("js/common_tail.js")


LIST_MAX = 12


_BOTS = ("claude", "codex", "cursor", "grok")


def _e(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return html.escape(str(value), quote=True)


def duration(seconds: object) -> str:
    """Like the script's dur(): 45s, 3m 05s, 2h 07m, 1d 4h."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return "—"
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    if seconds < 86400:
        return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"
    return f"{seconds // 86400}d {seconds % 86400 // 3600}h"


def _num(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return _e(value)


def _short(repo: object) -> str:
    return str(repo).rsplit("/", 1)[-1]


def _ticket(row: dict, *, full: bool = False) -> str:
    repo = str(row["repo"]) if full else _short(row["repo"])
    return label(repo, str(row["ticket_id"]), row.get("source"), row.get("pr"))


_GH_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_GH_NUMBER = re.compile(r"[0-9]+")


def github_refs(row: dict) -> dict | None:
    """The row's GitHub repo, issue and PR numbers (ghRefs in the script), or None."""
    repo, source, pr = str(row.get("repo") or ""), row.get("source"), row.get("pr")
    if not _GH_REPO.fullmatch(repo):
        return None
    issue = source[1:] if isinstance(source, str) and source.startswith("#") and _GH_NUMBER.fullmatch(source[1:]) else None
    pr = str(pr) if pr is not None and _GH_NUMBER.fullmatch(str(pr)) else None
    return {"repo": repo, "issue": issue, "pr": pr} if issue or pr else None


def github_comment_href(row: dict, comment_id: object) -> str | None:
    refs = github_refs(row)
    comment_id = str(comment_id)
    if refs is None or not _GH_NUMBER.fullmatch(comment_id):
        return None
    return f"https://github.com/{refs['repo']}/issues/{refs['pr'] or refs['issue']}#issuecomment-{comment_id}"


def qa_comment_href(row: dict, run: dict) -> str | None:
    return github_comment_href({**row, "pr": run["pr"] or row.get("pr")}, run["comment"])


_QA_HALF = re.compile(r"[0-9a-f]{16}")


def qa_href(halves: object) -> str | None:
    if not (
        isinstance(halves, list) and len(halves) == 2
        and all(isinstance(half, str) and _QA_HALF.fullmatch(half) for half in halves)
    ):
        return None
    return f"/qa/runs/{''.join(halves)}"


def qa_tone(run: dict) -> str:
    return QA_TONES.get(run["result"] or run["state"], "muted")


def qa_run_line(row: dict, run: dict) -> str:
    facts = [run["state"], run["scope"]]
    if run["lanes"]:
        facts.append(f"{run['lanes']} lane" + ("" if run["lanes"] == 1 else "s"))
    if run["passed"] is not None:
        facts.append(f"{run['passed']}/{run['total']} scenarios")
    chip_label = f"QA {run['result']}" if run["result"] else "QA"
    shootout = _span("tk-tag", "shootout") if run["arm"] == "shootout" else ""
    href = qa_href(run["run"])
    evidence = (
        f'<a href="{href}">evidence</a>' if run["evidence"] == "present" and href
        else _span(None, run["evidence_label"] or "")
    )
    comment_href = qa_comment_href(row, run)
    if comment_href:
        evidence += f'<a href="{_e(comment_href)}" rel="noopener noreferrer" target="_blank">QA comment</a>'
    return (
        f'<div class="tk-run">{_chip(chip_label, qa_tone(run))}'
        f'{_span("tk-dev", run["runner"])}{shootout}{_span("tk-out", " · ".join(facts))}{evidence}'
        f'{_span("tk-t", duration(run["elapsed_seconds"]))}</div>'
    )


def github_links(row: dict) -> str:
    """The issue and PR links on github.com (ghLinks in the script)."""
    refs = github_refs(row)
    if refs is None:
        return ""
    links = "".join(
        f'<a href="https://github.com/{_e(refs["repo"])}/{path}/{number}" rel="noopener noreferrer" '
        f'target="_blank">{text}</a>'
        for path, number, text in (("issues", refs["issue"], "issue ↗"), ("pull", refs["pr"], "PR ↗"))
        if number
    )
    return f'<span class="gh">{links}</span>'


def _job_label(row: dict) -> str:
    if row.get("tracker") == "linear":
        pr = row.get("pr")
        return f"{row['ticket_id']} (PR #{pr})" if pr else str(row["ticket_id"])
    return _ticket(row)


def _tile_label(row: dict) -> str:
    if row.get("tracker") == "linear":
        return str(row["ticket_id"])
    return label(_short(row["repo"]), str(row["ticket_id"]), row.get("source"), None)


def anchor(job: object) -> str:
    return "job-" + re.sub(r"[^A-Za-z0-9_-]", "-", str(job))


def _thread_key(row: dict) -> str:
    return f"{str(row['repo']).lower()}#{row['ticket_id']}"


def ticket_address(row: dict) -> str:
    return f"{row['repo']}#{row['ticket_id']}"


ENCODE_URI_COMPONENT_SAFE = "-_.!~*'()"


def ticket_page_href(row: dict, open_ci: bool = False) -> str:
    href = "ticket.html#t=" + urllib.parse.quote(ticket_address(row), safe=ENCODE_URI_COMPONENT_SAFE)
    return href + "&ci=1" if open_ci else href


def full_job_id(parts: object) -> str | None:
    if (isinstance(parts, list) and len(parts) == 2
            and all(isinstance(p, str) and re.fullmatch(r"[a-f0-9]{16}", p) for p in parts)):
        return "".join(parts)
    return None


QA_LANE_TONES = {
    "launching": "accent",
    "running": "accent",
    "reported": "muted",
    "dropped": "bad",
    "gap": "warn",
    "cancelled": "muted",
    "timed-out": "bad",
}


def qa_lane_id(lane: dict) -> str | None:
    return full_job_id(lane.get("lane"))


def qa_lane_tone(lane: dict) -> str:
    return QA_LANE_TONES.get(str(lane.get("state") or ""), "muted")


def run_page_href(row: dict) -> str:
    job = full_job_id(row.get("job_parts"))
    return ticket_page_href(row) + (f"&job={job}" if job else "")


def qa_lane_page_href(lane: dict) -> str | None:
    run = full_job_id(lane.get("run"))
    if not run or not lane.get("repo") or not lane.get("ticket_id"):
        return None
    return f"{ticket_page_href(lane)}&qa={run}&lane={lane['lane_no']}"


def _b(value: object, cls: str = "") -> str:
    attr = f' class="{cls}"' if cls else ""
    return f"<b{attr}>{_num(value)}</b>"


def _span(cls: str | None, text: object) -> str:
    attr = f' class="{cls}"' if cls else ""
    return f"<span{attr}>{_e(text)}</span>"


def model_effort(found: dict | None) -> str:
    if found is None:
        return ""
    return " · ".join(v for v in (found["model"], found["effort"]) if v != UNKNOWN)


def _bot(name: object) -> str:
    return _span(f"bot {name if name in _BOTS else 'other'}", name)


def _chip(text: object, cls: str = "muted") -> str:
    return _span(f"chip {cls}", text)


def checks_named(ci: dict) -> str:
    return ci.get("cause") or ", ".join(ci["checks"]) or "checks pending"


def checks_href(ticket: dict) -> str | None:
    refs = github_refs(ticket)
    if refs is None or refs["pr"] is None:
        return None
    return f'https://github.com/{refs["repo"]}/pull/{refs["pr"]}/checks'


def checks_link(ticket: dict) -> str:
    href = checks_href(ticket)
    return f'<a href="{_e(href)}">checks</a>' if href else ""


def _panel(
    ident: str, title: str, inner: str, *, count: object = None, count_html: str | None = None,
    extra: str = "", hidden: bool = False, heading_id: str | None = None, count_cls: str = "count",
    count_id: str | None = None,
) -> str:
    count_attr = f' id="{count_id}"' if count_id else ""
    head = _span(None, title) + ("" if count is None else f'<span class="{count_cls}"{count_attr}>{_e(count)}</span>')
    if count_html is not None:
        head += f'<span class="count">{count_html}</span>'
    classes = f"panel {extra}".strip()
    heading = f'<h2 id="{heading_id}">' if heading_id else "<h2>"
    return (
        f'<section class="{classes}" id="{ident}" aria-label="{_e(title)}"{" hidden" if hidden else ""}>'
        f"{heading}{head}</h2>{inner}</section>"
    )


def _feed(rows: list, empty: str, draw) -> str:
    if not rows:
        return f'<p class="empty">{_e(empty)}</p>'
    items = "".join(f"<li>{draw(row)}</li>" for row in rows[:LIST_MAX])
    more = (
        f'<p class="more">+{len(rows) - LIST_MAX} more</p>' if len(rows) > LIST_MAX else ""
    )
    return f'<ul class="feed">{items}</ul>{more}'


def _when(seconds: object, prefix: str = "", suffix: str = "") -> str:
    return _span("when", prefix + duration(seconds) + suffix)


# #75: lib/job_state.py's state of a running job, as a chip (JOB_STATE in the script).
_JOB_STATE = {
    "claimed": ("claimed, not started", "warn"),
    "stale": ("stale heartbeat", "warn"),
    "dead": ("runner dead", "bad"),
    "runner-gone": ("runner gone, worker alive", "warn"),
}


def _state_chip(row: dict) -> str:
    found = _JOB_STATE.get(row.get("stale_cause") or row.get("job_state"))  # type: ignore[arg-type]
    return _chip(found[0], found[1]) if found else ""


def _td(value: object, cls: str | None = None) -> str:
    attr = f' class="{cls}"' if cls else ""
    return f"<td{attr}>{_e(value)}</td>"


# The PixelStrip engine (#138, docs/design/mission-control/SPEC.md section 6):
# the drawing methods of reference/artboards/PixelStrip.dc.html, copied onto
# Strip.prototype, under one shared requestAnimationFrame loop. These lines
# differ from the artboard: decay's amount follows the strip's progress
# (heartbeat age / timeout) instead of a timer, and decay is therefore still;
# a caret with rate 0 is still too (#139: the lost link is static), and a
# still caret is always lit, so a 0.4 Hz caret never freezes dark.
PX_SCRIPT = read_asset("js/pixelstrip.js")


def px_script() -> str:
    return PX_SCRIPT.strip().replace("__PX__", json.dumps(px_table(), separators=(",", ":")))


# --- PixelStrip (#138, SPEC section 6) ----------------------------------------------
#
# One table maps a state to its strip effect and tint; the page script gets
# the same table (px_table) so the server and the script cannot drift. An
# effect is animated when it changes from frame to frame.
PX_EFFECTS = {
    "field": True,
    "fill": True,
    "scan": True,
    "patch": True,
    "spin3": True,
    "decay": False,
    "static": False,
    "twinkle": True,
    "conveyor": True,
    "meter": True,
    "caret": True,
    "off": False,
}


PX_ONESHOTS = {"beat": 600, "burst": 450, "done": 600}


PX_BOT_TINTS = {"claude": "#e0af68", "codex": "#7aa2f7", "cursor": "#bb9af7", "grok": "#73daca"}


PX_FALLBACK = "#9ece6a"


_PX_BAD = "#f7768e"


PX_BROKEN = ("dead", "overdue", "stuck", "blocked", "capped", "refused", "no_waiter", "down")


_PX_LINK = {"live": ("#9ece6a", 1), "stale": ("#ff9e64", 0.4), "lost": (_PX_BAD, 0), "boot": ("#8b93b8", 0),
            "paused": ("#8b93b8", 0)}


PX_STATE: dict[str, dict[str, str | float]] = {
    "plan": {"effect": "field", "tint": "bot"},
    "build": {"effect": "fill", "tint": "bot"},
    "review": {"effect": "scan", "tint": "bot"},
    "fix": {"effect": "patch", "tint": "bot"},
    "clarify": {"effect": "field", "tint": "bot"},
    "update-from-main": {"effect": "patch", "tint": "bot"},
    "claimed": {"effect": "spin3", "tint": "bot"},
    "stale": {"effect": "decay", "tint": "bot"},
    **{name: {"effect": "static", "tint": _PX_BAD} for name in PX_BROKEN},
    "idle": {"effect": "twinkle", "tint": PX_FALLBACK},
    "held": {"effect": "off", "tint": PX_FALLBACK, "frame": "px-held"},
    "waiting": {"effect": "static", "tint": "#ff9e64"},
    "unknown": {"effect": "off", "tint": PX_FALLBACK},
    # #139: the brand caret per link state (rate 1 blinks at 1 Hz, 0 is solid).
    **{f"link-{name}": {"effect": "caret", "tint": tint, "rate": rate} for name, (tint, rate) in _PX_LINK.items()},
    "band": {"effect": "field", "tint": PX_FALLBACK, "seed": 21},
    "attention": {"effect": "static", "tint": _PX_BAD, "seed": 5},
}


PX_ACTIONS = {name: name for name in ("plan", "build", "review", "fix", "clarify", "update-from-main")}


_PX_HEX = re.compile(r"#[0-9a-f]{6}")


def px_table() -> dict:
    return {
        "effects": PX_EFFECTS,
        "oneshots": PX_ONESHOTS,
        "states": PX_STATE,
        "actions": PX_ACTIONS,
        "bots": PX_BOT_TINTS,
        "fallback": PX_FALLBACK,
    }


def _fixed3(value: float) -> str:
    """0..1 to three places, rounded half up like the script's toFixed(3)."""
    return str(Decimal(max(0.0, min(1.0, float(value)))).quantize(Decimal("0.001"), ROUND_HALF_UP))


def px_strip(
    key: object,
    *,
    state: str = "unknown",
    effect: str | None = None,
    tint: str | None = None,
    bot: object = None,
    progress: float | None = None,
    heartbeat: float | None = None,
    load: float | None = None,
    rate: float | None = None,
    seed: float | None = None,
    speed: float | None = None,
    used: int | None = None,
    slots: int | None = None,
    burst: int | None = None,
    still: bool = False,
    cell: int | None = None,
    done: bool = False,
    height: int = 16,
) -> str:
    """A PixelStrip canvas (the script draws it; without script its CSS
    gradients are the still frame). `state` picks the effect, tint, rate and
    seed from PX_STATE; the keywords override them. Same markup as PX.strip."""
    entry = PX_STATE.get(state, PX_STATE["unknown"])
    effect = str(effect or entry["effect"])
    tint = tint or entry["tint"]
    rate = entry.get("rate") if rate is None else rate
    seed = entry.get("seed") if seed is None else seed
    if tint == "bot":
        tint = str(bot) if bot in PX_BOT_TINTS else PX_FALLBACK
    if tint not in PX_BOT_TINTS and not _PX_HEX.fullmatch(str(tint)):
        tint = PX_FALLBACK
    height = max(2, min(96, round(height)))
    attrs = [
        ("class", "px"),
        ("data-px", effect if effect in PX_EFFECTS else "off"),
        ("data-tint", tint),
    ]
    style = f"--px:{f'var(--{tint})' if tint in PX_BOT_TINTS else tint};"
    if progress is not None:
        value = _fixed3(progress)
        attrs.append(("data-progress", value))
        style += f"--p:{value};"
    if heartbeat is not None:
        attrs.append(("data-hb", str(max(0, int(heartbeat)))))
    if load is not None:
        value = _fixed3(load)
        attrs.append(("data-load", value))
        style += f"--l:{value};"
    if rate is not None:
        attrs.append(("data-rate", f"{float(rate):g}"))
    if seed is not None:
        attrs.append(("data-seed", f"{float(seed):g}"))
    for name, value in (("speed", speed), ("used", used), ("slots", slots), ("burst", burst)):
        if value is not None:
            attrs.append((f"data-{name}", f"{float(value):g}"))
    if still:
        attrs.append(("data-still", "true"))
    if cell is not None:
        attrs.append(("data-cell", str(max(2, min(16, int(cell))))))
    if done:
        attrs.append(("data-done", "true"))
    attrs += [("data-px-key", str(key)), ("aria-hidden", "true"), ("style", f"{style}height:{height}px")]
    return "<canvas " + " ".join(f'{name}="{_e(value)}"' for name, value in attrs) + "></canvas>"


def px_state(row: dict) -> str:
    """The PX_STATE key for a running job row of the snapshot. Broken rows win
    over the action, and anything the table does not know is "unknown" (still)."""
    job_state = row.get("job_state")
    if job_state == "dead":
        return "dead"
    if row.get("overdue"):
        return "overdue"
    if row.get("stuck"):
        return "stuck"
    if job_state in ("stale", "claimed"):
        return str(job_state)
    if job_state == "running" and row.get("action") in PX_ACTIONS:
        return PX_ACTIONS[row["action"]]
    return "unknown"


def _px_progress(state: str, row: dict) -> float | None:
    timeout = row.get("timeout_seconds") or 1
    if state == "build":
        return (row.get("elapsed_seconds") or 0) / timeout
    if state == "stale":
        return (row.get("heartbeat_age_seconds") or 0) / timeout
    return None


def px_frame(state: str) -> str:
    """The class for the box around a strip in this state ("px-held": the
    marching dashed border), or ""."""
    return PX_STATE.get(state, {}).get("frame", "")


def px_job_strip(row: dict, height: int = 16) -> str:
    """The strip of a running job row, keyed by its job id (PX.jobStrip)."""
    state = px_state(row)
    return px_strip(
        f"job-{row.get('job')}",
        state=state,
        bot=row.get("recipient"),
        progress=_px_progress(state, row),
        heartbeat=None if state == "claimed" else row.get("heartbeat_age_seconds"),
        height=height,
    )
