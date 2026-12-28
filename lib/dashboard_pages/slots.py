from __future__ import annotations

import json
import math
from typing import NamedTuple

from lib.dashboard_pages.common import (
    _JOB_STATE, _bot, _chip, _e, _span, _ticket, _tile_label, duration, model_effort,
    px_job_strip, px_state, px_strip, run_page_href, ticket_page_href,
)
from lib.dashboard_static import read_asset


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

ATTENTION_CHIPS = [
    ("looping", "looping", "warn"),
    ("tests_failing", "tests failing", "bad"),
    ("stuck", "quiet", "warn"),
    ("paused", "paused", "warn"),
]

QUEUE_TINT = "#8b93b8"

INTAKE_GROUP = {
    "error": "trouble",
    "refused-intake": "trouble",
    "waiting-blocked": "blocked",
    "waiting-capacity": "next",
}
FED_TODAY_SECONDS = 86400


def slots_table() -> dict:
    return {"tiles": TILE_STATE, "attention": ATTENTION_CHIPS, "glyph": GLYPH_ORDER,
            "intake_group": INTAKE_GROUP, "fed_today": FED_TODAY_SECONDS}


CSS = read_asset("css/slots.css")
SCRIPT = read_asset("js/slots.js").replace("__SLOTS__", json.dumps(slots_table(), separators=(",", ":")))


def verb_at(state: str, secs: int, seed: int) -> str:
    verbs = TILE_STATE[state]["verbs"]
    return verbs[math.floor((secs + seed * 1.7) / 4) % len(verbs)] + "…"


def _letters(text: str) -> str:
    return "".join(f"<span>{_e(ch)}</span>" for ch in text)


def _tone(cls: str) -> str:
    return f" {cls}" if cls else ""


def _device_chip(device: dict, down: bool) -> str:
    if not device["enabled"]:
        return _chip("DISABLED", "muted")
    if device["placeholder"]:
        return _chip("PLACEHOLDER", "warn")
    if not device["listed"]:
        return _chip("UNLISTED", "warn")
    if down:
        return _chip("PROBE DOWN", "bad")
    return ""


def _slot(row: dict, seed: int = 1) -> str:
    href = ticket_page_href(row) if row["device"] is None else run_page_href(row)
    name = px_state(row)
    spec = TILE_STATE.get(name, TILE_STATE["unknown"])
    who = row["recipient"] if row["recipient"] in ("claude", "codex", "cursor", "grok") else "other"
    is_cloud = row.get("venue") == "cloud" and row.get("recipient") != "qa"
    cloud_runner = row.get("cloud_runner") if is_cloud and isinstance(row.get("cloud_runner"), str) else ""
    model = model_effort(row.get("exposure"))
    cloud_note = f" · cloud ({cloud_runner})" if cloud_runner else (" · cloud" if is_cloud else "")
    title = (
        f"{_ticket(row, full=True)} · {row['action']}"
        + (f" · round {row['round']}" if row.get("round") else "")
        + (f" · {model}" if model else "")
        + cloud_note
        + f" (job {row['job']})"
    )
    badge = _JOB_STATE.get(str(row.get("stale_cause"))) or (
        TILE_STATE.get(str(row.get("job_state")), {}).get("chip") if name == "overdue" else spec.get("chip")
    )
    telemetry = (row.get("telemetry") or {}) if row.get("job_state") == "running" and not badge and spec["hb"] == "live" else {}
    activity = telemetry.get("live_activity")
    attention = telemetry.get("attention") or {}
    chips = [(label, tone) for flag, label, tone in ATTENTION_CHIPS if attention.get(flag) is True]
    highlight = " attention-bad" if any(tone == "bad" for _, tone in chips) else " attention-warn" if chips else ""
    cloud_chip = '<span class="chip cloud-chip">☁ cloud</span>' if is_cloud else ""
    line1 = (
        _bot(row["recipient"]) + _span("ticket", _tile_label(row)) + cloud_chip
        + (_chip(badge[0], badge[1]) if badge else "")
        + "".join(_chip(label, tone) for label, tone in chips)
    )
    line2 = ""
    if spec.get("verbs"):
        cells = "".join('<i class="on"></i>' if q == GLYPH_ORDER[0] else "<i></i>" for q in range(4))
        line2 = f'<span class="glyph" aria-hidden="true">{cells}</span>'
    if isinstance(activity, str) and activity:
        line2 += f'<span class="verb live activity" title="{_e(activity)}">{_e(activity)}</span>'
    else:
        text = verb_at(name, 0, seed) if spec.get("verbs") else (row["action"] if spec["text"] is None else spec["text"])
        line2 += f'<span class="verb{_tone(spec["tone"])}" role="img" aria-label="{_e(text)}">{_letters(str(text))}</span>'
    rnd = str(row.get("round") or "")
    pips = ""
    parts = rnd.split("/")
    if len(parts) == 2 and parts[0].strip().isdigit() and parts[1].strip().isdigit():
        cur, cap = int(parts[0]), min(6, int(parts[1]))
        cells = "".join(
            f'<i class="{"done" if k < cur else "cur"}"></i>' if k <= cur else "<i></i>"
            for k in range(1, cap + 1)
        )
        pips = (
            f'<span class="round" title="round {_e(rnd)}"><span class="pips" aria-hidden="true">{cells}</span>'
            f"{_span(None, rnd)}</span>"
        )
    line3 = (
        ("" if name == "unknown" else _span("action", row["action"])) + pips
        + (_span("model", model) if model else "")
        + f'<span class="t">T+ <b>{duration(row["elapsed_seconds"])}</b></span>'
    )
    hb = spec["hb"]
    level = _tone(hb if hb in ("warn", "bad") else "")
    age = row.get("heartbeat_age_seconds")
    if hb == "none":
        width, hb_text = 0, "hb —"
    elif hb == "live":
        safe = max(0, int(age or 0))
        width, hb_text = max(8, 100 - safe * 6), f"hb {duration(safe)}"
    else:
        width, hb_text = 100, f"hb {duration(age)}"
    line4 = (
        f'<div class="hbar{level}" aria-hidden="true"><i style="width:{width}%"></i></div>'
        f'<span class="hbt{level}">{_e(hb_text)}</span>'
    )
    return (
        f'<a class="tile {who}{" cloud" if is_cloud else ""}{" bad" if spec.get("bad") else ""}{highlight}" '
        f'href="{_e(href)}" '
        f'title="{_e(title)}">{px_job_strip(row, 16)}<div class="tile-body">'
        f'<div class="tile-l1">{line1}</div><div class="tile-l2">{line2}</div>'
        f'<div class="tile-l3">{line3}</div><div class="tile-l4">{line4}</div></div></a>'
    )


def _held_tile(key: str, seed: int) -> str:
    strip = px_strip(key, state="held", seed=seed, height=16)
    return f'<div class="tile empty px-held">{strip}<div class="lbl">held</div></div>'


def _idle_tile(key: str, off: bool, seed: int, height: int = 16) -> str:
    strip = px_strip(key, state="held" if off else "idle", seed=seed, height=height)
    return f'<div class="tile empty free">{strip}<div class="lbl">{"off" if off else "idle"}</div></div>'


def active_local_devices(snapshot: dict) -> set[str]:
    """Devices holding a slot or running a local job. A disabled device
    outside this set is hidden, or folded under Turned off on Machine. Mirrors
    activeLocalDevices."""
    slots = snapshot.get("slots") or {}
    held = {row.get("name") for row in slots.get("devices") or () if row.get("held")}
    running = {
        row.get("device") for row in snapshot.get("running") or ()
        if row.get("recipient") != "qa" and row.get("venue") != "cloud"
    }
    return {name for name in held | running if name is not None}


def lane_devices(snapshot: dict) -> tuple[list[dict], list[dict]]:
    """The lanes the script draws: (devices with their running jobs, grok
    wakes), without disabled idle devices. Mirrors laneDevices in the page
    script."""
    slots = snapshot["slots"]
    host = slots["box"]["name"]
    devices = [
        {
            "name": row["name"],
            "slot_max": row["slot_max"],
            "held": row.get("held") or 0,
            "enabled": row["enabled"],
            "placeholder": row["placeholder"],
            "harnesses": row["harnesses"],
            "listed": True,
            "jobs": [],
        }
        for row in slots["devices"]
    ]
    by_name = {device["name"]: device for device in devices}
    held = slots.get("held") or {}
    listed = bool(devices)

    def lane(name: str) -> dict:
        if name not in by_name:
            by_name[name] = {
                "name": name,
                "slot_max": slots["box"]["slot_max"] if name == host else None,
                "held": held.get(name, 0),
                "enabled": True,
                "placeholder": False,
                "harnesses": [],
                "listed": name == host and not listed,
                "jobs": [],
            }
            devices.append(by_name[name])
        return by_name[name]

    wakes: list[dict] = []
    for row in snapshot["running"]:
        if row["recipient"] == "qa" or row.get("venue") == "cloud":
            continue
        if row["device"] is None:
            wakes.append(row)
        else:
            lane(row["device"])["jobs"].append(row)
    for name in held:
        lane(name)
    if not devices:
        lane(host)
    for device in devices:
        device["used"] = max(device["held"], len(device["jobs"]))
    active = active_local_devices(snapshot)
    return [device for device in devices if device["enabled"] or device["name"] in active], wakes


def _is_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _pos_int(val: object) -> bool:
    return _is_int(val) and val > 0


def _cloud_dev_configured(snapshot: dict) -> bool:
    editor = snapshot.get("venue_editor")
    if not isinstance(editor, dict):
        return False
    overrides = editor.get("ticket_overrides")
    if isinstance(overrides, list):
        for ov in overrides:
            if isinstance(ov, dict) and ov.get("override") == "cloud":
                return True
    fleet_policy = editor.get("policy") if isinstance(editor.get("policy"), str) else None
    fleet_roles = editor.get("roles") if isinstance(editor.get("roles"), dict) else {}
    if fleet_policy != "local-only":
        for role in ("plan", "build", "fix"):
            if _pos_int(fleet_roles.get(role)):
                return True
    repos = editor.get("repos")
    if isinstance(repos, dict):
        for cfg in repos.values():
            if not isinstance(cfg, dict):
                continue
            repo_policy = cfg.get("policy") if isinstance(cfg.get("policy"), str) and cfg.get("policy") else None
            eff_policy = repo_policy or fleet_policy
            if eff_policy == "local-only":
                continue
            rroles = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
            plan = rroles["plan"] if _is_int(rroles.get("plan")) else fleet_roles.get("plan")
            build = rroles["build"] if _is_int(rroles.get("build")) else fleet_roles.get("build")
            fix = (
                rroles["fix"]
                if _is_int(rroles.get("fix"))
                else (fleet_roles["fix"] if _is_int(fleet_roles.get("fix")) else build)
            )
            if _pos_int(plan) or _pos_int(build) or _pos_int(fix):
                return True
    return False


def cloud_dev_lane(snapshot: dict) -> dict:
    """The Cloud dev working box on the Floor, mirroring cloudDevLane in mc_shell.js.

    Always returned so the Floor shows where cloud dev jobs will run: active
    when jobs are running/queued or cloud dev routing is enabled, and standby
    at 0% / local-only defaults.
    """
    jobs = [
        row
        for row in snapshot.get("running") or ()
        if row.get("venue") == "cloud" and row.get("recipient") != "qa"
    ]
    queued = sum(
        1
        for row in snapshot.get("queued") or ()
        if row.get("venue") == "cloud" and row.get("recipient") != "qa"
    )
    meta = snapshot.get("cloud_dev") if isinstance(snapshot.get("cloud_dev"), dict) else {}
    enabled = bool(jobs or queued or _cloud_dev_configured(snapshot))
    editor = snapshot.get("venue_editor")
    paused_local = isinstance(editor, dict) and editor.get("policy") == "local-only" and not enabled
    raw_cap = meta.get("cap")
    cap = raw_cap if _pos_int(raw_cap) else 4
    runners: list[str] = []
    for r in meta.get("runners") or ():
        if isinstance(r, str) and r and r not in runners:
            runners.append(r)
    for row in jobs:
        rname = row.get("cloud_runner")
        if isinstance(rname, str) and rname and rname not in runners:
            runners.append(rname)
    return {
        "name": "cloud",
        "slot_max": cap,
        "used": len(jobs),
        "queued": queued,
        "runners": runners,
        "enabled": enabled,
        "paused_local": paused_local,
        "jobs": jobs,
    }


def probe_down(snapshot: dict, name: str) -> bool:
    health = snapshot.get("health") or {}
    return any(
        c.get("component") == "device-probe" and c.get("device") == name and c.get("state") == "down"
        for c in health.get("components") or []
    )


class IntakeGroups(NamedTuple):
    trouble: list[dict]
    next: list[dict]
    blocked: list[dict]
    fed: list[dict]


def intake_groups(items: list[dict]) -> IntakeGroups:
    groups: dict[str, list[dict]] = {"trouble": [], "next": [], "blocked": [], "fed": []}
    for item in items:
        age = item.get("fed_age_seconds")
        group = INTAKE_GROUP.get(item["state"]) or ("fed" if age is not None and age < FED_TODAY_SECONDS else None)
        if group:
            groups[group].append(item)
    groups["fed"].sort(key=lambda item: item["fed_age_seconds"])
    return IntakeGroups(**groups)
