from __future__ import annotations

from lib.dashboard_pages import efficiency
from lib.dashboard_pages.common import _e, duration
from lib.dashboard_static import read_asset

CSS = read_asset("css/usage_chip.css")
SCRIPT = read_asset("js/usage_chip.js")

OPEN = '<a class="uchip" id="usage-chip" href="efficiency.html#headroom"'


def _segment(harness: str, views: list[dict], now: float) -> dict:
    fresh = [view for view in views if view["entry"]["headroom"] is not None]
    if not fresh:
        kept = [v["entry"]["seven_day"] for v in views
                if v["entry"]["seven_day"]["state"] == "stale" and v["entry"]["seven_day"]["used"] is not None]
        if not kept:
            return {"harness": harness, "pct": None}
        newest = max(kept, key=lambda w: w["observed_at"])
        return {"harness": harness, "pct": None, "stale_used": efficiency._half_up(newest["used"] * 100),
                "age": duration(now - newest["observed_at"])}
    if len(fresh) == 1:
        pct, tone = efficiency._half_up(fresh[0]["entry"]["headroom"] * 100), fresh[0]["tone"]
    else:
        micro = sum(round(v["entry"]["headroom"] * 1_000_000) for v in fresh) / len(fresh)
        pct, tone = efficiency._half_up(micro / 10_000), efficiency._tone(micro / 1_000_000)
    if any(v["limit"] for v in fresh):
        tone = "bad"
    entry = min(fresh, key=lambda v: v["entry"]["headroom"])["entry"]
    fullest = max((entry[w] for w in efficiency.WINDOWS if entry[w]["state"] == "ok"), key=lambda w: w["used"])
    return {
        "harness": harness,
        "pct": pct,
        "tone": tone,
        "resets": None if fullest["resets_at"] is None else duration(fullest["resets_at"] - now),
    }


def _line(entry: dict, view: dict | None) -> str:
    limit = f" · {entry['limit_label']}" if entry["limit_label"] else ""
    if view is None:
        return f"{entry['harness']} {entry['account']}: not tracked{limit}"
    (w5, _), (w7, _) = view["windows"]
    room = "" if entry["headroom"] is None else f"{efficiency._half_up(entry['headroom'] * 100)}% headroom, "
    return f"{entry['harness']} {efficiency._name(entry)}: {room}5-hour {w5}, 7-day {w7}{limit}"


def chip_model(snapshot: dict) -> dict:
    now = snapshot["generated_at_epoch"]
    accounts = snapshot["usage"]["accounts"]
    views = [None if e["state"] == "not tracked" else efficiency._view(e, now) for e in accounts]
    tracked = [view for view in views if view is not None]
    pools: dict[str, list[dict]] = {}
    for view in tracked:
        pools.setdefault(view["entry"]["harness"], []).append(view)
    segments = [_segment(harness, pool, now) for harness, pool in pools.items()]
    live = [segment for segment in segments if segment["pct"] is not None]
    phone = {**min(live, key=lambda s: s["pct"]), "harness": "usage"} if live else {"harness": "usage", "pct": None}
    return {
        "segments": segments,
        "phone": phone if segments else None,
        "title": "\n".join(["Subscription headroom", *(_line(e, v) for e, v in zip(accounts, views))]),
    }


def _segment_html(segment: dict, phone: bool = False) -> str:
    seg = "uc-seg uc-phone" if phone else "uc-seg"
    harness = _e(segment["harness"])
    name = f'<span class="uc-name">{harness}</span>' if phone else f'<span class="uc-name {harness}">{harness}</span>'
    pct = segment["pct"]
    if pct is None:
        text = f"{segment['stale_used']}% used · stale {segment['age']}" if "stale_used" in segment else "stale"
        return f'<span class="{seg} stale">{name}<span class="uc-stale">{_e(text)}</span></span>'
    reset = "" if segment["resets"] is None else f'<span class="uc-reset">{segment["resets"]}</span>'
    return (
        f'<span class="{seg} {segment["tone"]}">{name}'
        f'<span class="uc-bar" aria-hidden="true"><i style="width:{pct}%"></i></span><b>{pct}%</b>{reset}</span>'
    )


def _usage_chip(snapshot: dict) -> str:
    model = chip_model(snapshot)
    if not model["segments"]:
        return f"{OPEN} hidden></a>"
    title = _e(model["title"])
    segments = "".join(map(_segment_html, model["segments"])) + _segment_html(model["phone"], phone=True)
    return f'{OPEN} title="{title}" aria-label="{title}">{segments}</a>'
