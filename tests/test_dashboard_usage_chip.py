import copy
import html
import math
import re
from fractions import Fraction
from pathlib import Path

import pytest

import lib.dashboard_page as page
from lib.dashboard import render_pages
from lib.dashboard_pages import efficiency, shell, usage_chip
from lib.dashboard_static import read_asset
from tests import dashboard_test_support as layout
from tests.dashboard_test_support import POLL_HARNESS as HARNESS
from tests.test_dashboard_accounts import recorded_cursor_snapshot
from tests.test_dashboard_efficiency import (
    CLAUDE_ONLY,
    NOW,
    STALE_AT,
    _accounts_snapshot,
    _mark_untracked,
    _usage_snapshot,
)

OPEN = '<a class="uchip" id="usage-chip" href="efficiency.html#headroom"'
HIDDEN = f"{OPEN} hidden></a>"
CURSOR_ONLY = "devices:\n  - name: box\n    local: true\n    slot_max: 3\n    harnesses:\n      cursor: cursor-bot\n"
CODEX_SEGMENT = (
    '<span class="uc-seg warn"><span class="uc-name codex">codex</span>'
    '<span class="uc-bar" aria-hidden="true"><i style="width:45%"></i></span>'
    '<b>45%</b><span class="uc-reset">30m 00s</span></span>'
)
PHONE = (
    '<span class="uc-seg uc-phone warn"><span class="uc-name">usage</span>'
    '<span class="uc-bar" aria-hidden="true"><i style="width:45%"></i></span>'
    '<b>45%</b><span class="uc-reset">30m 00s</span></span>'
)
STALE_PHONE = '<span class="uc-seg uc-phone stale"><span class="uc-name">usage</span><span class="uc-stale">stale</span></span>'
STALE_CLAUDE = '<span class="uc-seg stale"><span class="uc-name claude">claude</span><span class="uc-stale">stale</span></span>'
TITLE = (
    "Subscription headroom\n"
    "claude claude-default: 5-hour no reading, 7-day no reading\n"
    "codex codex-a: 10% headroom, 5-hour 90% used, 7-day 30% used\n"
    "cursor cursor-default: not tracked\n"
    "codex codex-b: 80% headroom, 5-hour 20% used, 7-day 15% used\n"
    "external Cursor Grok Ultra: 5-hour no reading, 7-day no reading"
)


def _entry(snapshot: dict, account: str) -> dict:
    [entry] = [e for e in snapshot["usage"]["accounts"] if e["account"] == account]
    return entry


def _segments(snapshot: dict) -> list[dict]:
    return usage_chip.chip_model(snapshot)["segments"]


def _attr(chip: str, name: str) -> str:
    return re.search(f' {name}="([^"]*)"', chip).group(1)


def _panel_tone(snapshot: dict) -> str:
    return re.search(r'<span class="ef-hn (\w+)">', efficiency._headroom(snapshot)).group(1)


def _go_stale(entry: dict) -> None:
    for window in efficiency.WINDOWS:
        entry[window] = {**entry[window], "used": None, "state": "stale"}
    entry["headroom"] = None


def _go_fresh(entry: dict, now: float, five_hour: float, seven_day: float) -> None:
    for window, used, ahead in (("five_hour", five_hour, 7200), ("seven_day", seven_day, 3 * 86400)):
        entry[window] = {**entry[window], "used": used, "resets_at": int(now + ahead), "state": "ok"}
    entry["state"] = "ok"
    entry["headroom"] = 1 - max(five_hour, seven_day)


def _codex(snapshot: dict) -> dict:
    [codex] = [s for s in _segments(snapshot) if s["harness"] == "codex"]
    return codex


def test_the_chip_is_one_link_to_the_headroom_panel(tmp_path: Path) -> None:
    chip = usage_chip._usage_chip(_accounts_snapshot(tmp_path))
    assert chip.startswith(OPEN) and chip.endswith("</a>")
    assert chip.count("<a") == 1
    assert not [word for word in ("<button", "<input", "<select", "<form", "<details", "tabindex") if word in chip]


def test_no_tracked_account_draws_a_hidden_empty_link(tmp_path: Path) -> None:
    snapshot = _untracked(tmp_path / "untracked")
    assert [e["state"] for e in snapshot["usage"]["accounts"]] == ["not tracked"]
    assert usage_chip._usage_chip(snapshot) == HIDDEN
    snapshot["usage"]["accounts"] = []
    assert usage_chip._usage_chip(snapshot) == HIDDEN


def test_every_page_mounts_the_chip_just_before_the_link_badge(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    chip = usage_chip._usage_chip(snapshot)
    pages = {name: text for name, text in render_pages(snapshot).items() if "usage-chip" in text}
    assert set(pages) == {*shell.NAV_PAGES, "ticket.html", "evals.html", "settings.html"}
    for text in pages.values():
        assert text.count('id="usage-chip"') == 1
        assert f'</nav>{chip}<div class="link boot" id="link"' in text


def test_the_css_is_served() -> None:
    assert usage_chip.CSS == read_asset("css/usage_chip.css")
    assert usage_chip.CSS in page.CSS


def test_one_segment_per_harness_with_a_tracked_account_in_accounts_order(tmp_path: Path) -> None:
    snapshot = _mark_untracked(_accounts_snapshot(tmp_path), "cursor-default")
    assert [s["harness"] for s in _segments(snapshot)] == ["claude", "codex", "external"]


def test_a_segment_shows_the_name_bar_percent_and_reset(tmp_path: Path) -> None:
    chip = usage_chip._usage_chip(_accounts_snapshot(tmp_path))
    assert CODEX_SEGMENT in chip


@pytest.mark.parametrize(("headroom", "pct"), [(0.125, 13), (0.124, 12)])
def test_the_percent_rounds_half_up(tmp_path: Path, headroom: float, pct: int) -> None:
    snapshot = _usage_snapshot(tmp_path, five_hour=0.3, seven_day=0.1)
    snapshot["usage"]["accounts"][0]["headroom"] = headroom
    chip = usage_chip._usage_chip(snapshot)
    assert f'<i style="width:{pct}%"></i></span><b>{pct}%</b>' in chip


def test_the_reset_is_the_fullest_fresh_windows(tmp_path: Path) -> None:
    chip = usage_chip._usage_chip(_usage_snapshot(tmp_path, five_hour=0.3, seven_day=0.6))
    assert '<b>40%</b><span class="uc-reset">1d 0h</span></span>' in chip


def test_the_reset_is_left_out_when_that_window_has_none(tmp_path: Path) -> None:
    snapshot = _usage_snapshot(tmp_path, five_hour=0.3, seven_day=0.6)
    snapshot["usage"]["accounts"][0]["seven_day"]["resets_at"] = None
    chip = usage_chip._usage_chip(snapshot)
    assert "<b>40%</b></span>" in chip and "uc-reset" not in chip


def test_the_css_names_only_existing_colour_tokens() -> None:
    base = read_asset("css/common_base.css")
    used = set(re.findall(r"var\((--[\w-]+)\)", usage_chip.CSS))
    assert used and not [token for token in used if f"{token}:" not in base]
    for harness in ("claude", "codex", "cursor"):
        assert f".uc-name.{harness}{{color:var(--{harness})}}" in usage_chip.CSS
    assert not re.search(r"\.uc-name\.(?!claude|codex|cursor)\w", usage_chip.CSS)


def _blended(tmp_path: Path) -> dict:
    snapshot = _accounts_snapshot(tmp_path)
    _entry(snapshot, "codex-a")["headroom"] = 1.0
    _entry(snapshot, "codex-b")["headroom"] = 0.4
    return snapshot


def test_the_segment_shows_the_mean_headroom_of_the_providers_fresh_accounts(tmp_path: Path) -> None:
    snapshot = _blended(tmp_path)
    assert (_codex(snapshot)["pct"], _codex(snapshot)["tone"]) == (70, "ok")
    assert '<span class="uc-name codex">codex</span><span class="uc-bar" aria-hidden="true"><i style="width:70%"></i></span><b>70%</b>' in usage_chip._usage_chip(snapshot)
    lines = _attr(usage_chip._usage_chip(snapshot), "aria-label").split("\n")
    assert "codex codex-a: 100% headroom, 5-hour 90% used, 7-day 30% used" in lines
    assert "codex codex-b: 40% headroom, 5-hour 20% used, 7-day 15% used" in lines


def test_the_reset_is_the_lowest_headroom_accounts(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    assert (_codex(snapshot)["pct"], _codex(snapshot)["resets"]) == (45, "30m 00s")
    _entry(snapshot, "codex-b")["headroom"] = 0.05
    assert (_codex(snapshot)["pct"], _codex(snapshot)["resets"]) == (8, "2h 30m")


def test_an_account_with_no_fresh_reading_is_skipped(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    _go_stale(_entry(snapshot, "codex-a"))
    assert (_codex(snapshot)["pct"], _codex(snapshot)["tone"], _codex(snapshot)["resets"]) == (80, "ok", "2h 30m")


def _codex_pool(tmp_path: Path, rooms: list[float]) -> dict:
    snapshot = _accounts_snapshot(tmp_path)
    accounts = snapshot["usage"]["accounts"]
    template = _entry(snapshot, "codex-b")
    accounts.extend({**copy.deepcopy(template), "account": f"codex-{chr(ord('c') + i)}"} for i in range(len(rooms) - 2))
    for i, room in enumerate(rooms):
        _entry(snapshot, f"codex-{chr(ord('a') + i)}")["headroom"] = room
    return snapshot


@pytest.mark.parametrize(("rooms", "pct", "tone"), [
    ([0.01, 0.19, 0.4], 20, "warn"),
    ([0.05, 0.35], 20, "warn"),
    ([0.0, 0.01, 0.04, 0.09], 4, "bad"),
    ([0.04, 0.25], 15, "bad"),
    ([0.25, 0.75], 50, "ok"),
])
def test_the_blended_mean_rounds_half_up_and_meets_tone_thresholds_exactly(tmp_path: Path, rooms, pct, tone) -> None:
    codex = _codex(_codex_pool(tmp_path, rooms))
    assert (codex["pct"], codex["tone"]) == (pct, tone)


def test_every_two_account_integer_percent_mean_rounds_half_up(tmp_path: Path) -> None:
    snapshot = _codex_pool(tmp_path, [0.0, 0.0])
    a, b = _entry(snapshot, "codex-a"), _entry(snapshot, "codex-b")
    wrong = []
    for x in range(101):
        for y in range(x, 101):
            a["headroom"], b["headroom"] = round(x / 100, 6), round(y / 100, 6)
            codex = _codex(snapshot)
            mean = Fraction(x + y, 200)
            tone = "ok" if mean >= Fraction(1, 2) else "warn" if mean >= Fraction(1, 5) else "bad"
            expected = (math.floor(mean * 100 + Fraction(1, 2)), tone)
            if (codex["pct"], codex["tone"]) != expected:
                wrong.append((x, y, codex["pct"], codex["tone"]))
    assert wrong == []


def test_a_lane_limited_account_makes_the_blended_segment_bad(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path, limit="codex-b")
    assert (_codex(snapshot)["pct"], _codex(snapshot)["tone"]) == (45, "bad")


def test_a_harness_with_no_fresh_reading_reads_stale(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    for account in ("codex-a", "codex-b"):
        _go_stale(_entry(snapshot, account))
    chip = usage_chip._usage_chip(snapshot)
    assert STALE_CLAUDE in chip
    assert '<span class="uc-seg stale"><span class="uc-name codex">codex</span><span class="uc-stale">stale</span></span>' in chip
    body = chip[chip.index(">") + 1:]
    assert "uc-bar" not in body and "%" not in body and "uc-reset" not in body
    assert re.search(r"\.uc-seg\.stale \.uc-name[^{]*\{color:var\(--muted\)\}", usage_chip.CSS)
    assert re.search(r"\.uc-stale\{[^}]*color:var\(--muted\)", usage_chip.CSS)


def _stale_cursor(tmp_path: Path) -> dict:
    return recorded_cursor_snapshot(tmp_path, used="0.31", observed_at=STALE_AT)


def _fresh_cursor(tmp_path: Path) -> dict:
    return recorded_cursor_snapshot(tmp_path, used="0.31", observed_at=NOW - 3600)


def _cursor(snapshot: dict) -> dict:
    [cursor] = [s for s in _segments(snapshot) if s["harness"] == "cursor"]
    return cursor


def test_a_stale_cursor_segment_keeps_its_last_used_percent_and_age(tmp_path: Path) -> None:
    snapshot = _stale_cursor(tmp_path)
    assert _cursor(snapshot) == {"harness": "cursor", "pct": None, "stale_used": 31, "age": "1d 1h"}
    chip = usage_chip._usage_chip(snapshot)
    assert (
        '<span class="uc-seg stale"><span class="uc-name cursor">cursor</span>'
        '<span class="uc-stale">31% used · stale 1d 1h</span></span>'
    ) in chip
    assert "7-day 31% used · stale, read 1d 1h ago" in usage_chip.chip_model(snapshot)["title"]


def test_a_fresh_cursor_segment_shows_its_headroom(tmp_path: Path) -> None:
    snapshot = _fresh_cursor(tmp_path)
    cursor = _cursor(snapshot)
    assert (cursor["pct"], "stale_used" in cursor) == (69, False)
    [line] = [line for line in usage_chip.chip_model(snapshot)["title"].splitlines() if line.startswith("cursor ")]
    assert line.endswith("69% headroom, 5-hour no reading, 7-day 31% used")


@pytest.mark.parametrize(("five_hour", "tone"), [(0.5, "ok"), (0.51, "warn"), (0.8, "warn"), (0.81, "bad")])
def test_tones_are_the_headroom_panels(tmp_path: Path, five_hour: float, tone: str) -> None:
    snapshot = _usage_snapshot(tmp_path, CLAUDE_ONLY, five_hour=five_hour, seven_day=0.1)
    [segment] = _segments(snapshot)
    assert segment["tone"] == _panel_tone(snapshot) == tone


def test_one_fresh_window_of_two_is_neutral(tmp_path: Path) -> None:
    snapshot = _usage_snapshot(tmp_path, CLAUDE_ONLY, five_hour=0.41)
    [segment] = _segments(snapshot)
    assert segment["tone"] == _panel_tone(snapshot) == "neutral"


def test_a_lane_limit_is_bad(tmp_path: Path) -> None:
    snapshot = _usage_snapshot(tmp_path, CLAUDE_ONLY, five_hour=0.2, seven_day=0.1)
    snapshot["usage"]["accounts"][0]["limit_label"] = "usage limit until 2026-11-17 03:00 UTC"
    [segment] = _segments(snapshot)
    assert (segment["pct"], segment["tone"]) == (80, "bad")


def test_the_chip_follows_the_panels_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _usage_snapshot(tmp_path, CLAUDE_ONLY, five_hour=0.2, seven_day=0.1)
    monkeypatch.setattr(efficiency, "_tone", lambda room: "warn")
    [segment] = _segments(snapshot)
    assert segment["tone"] == _panel_tone(snapshot) == "warn"


def test_the_title_lists_every_account_with_both_windows(tmp_path: Path) -> None:
    snapshot = _mark_untracked(_accounts_snapshot(tmp_path), "cursor-default")
    assert usage_chip.chip_model(snapshot)["title"] == TITLE
    assert _attr(usage_chip._usage_chip(snapshot), "title") == TITLE


def test_the_title_ends_a_limited_accounts_line_with_its_limit_label(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path, limit="codex-a")
    [limited] = [e for e in snapshot["usage"]["accounts"] if e["limit_label"]]
    lines = usage_chip.chip_model(snapshot)["title"].split("\n")
    name = limited["label"] or limited["account"]
    [line] = [line for line in lines if line.startswith(f"{limited['harness']} {name}: ")]
    assert line.endswith(f" · {limited['limit_label']}")


def test_screen_readers_get_the_title_text(tmp_path: Path) -> None:
    chip = usage_chip._usage_chip(_accounts_snapshot(tmp_path))
    assert _attr(chip, "aria-label") == _attr(chip, "title")


def test_account_names_are_escaped(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    _entry(snapshot, "codex-a")["label"] = 'a<b"&c'
    chip = usage_chip._usage_chip(snapshot)
    for name in ("title", "aria-label"):
        assert "codex a&lt;b&quot;&amp;c: 10% headroom, 5-hour" in _attr(chip, name)


def test_an_untracked_accounts_line_keeps_its_limit_label(tmp_path: Path) -> None:
    snapshot = _mark_untracked(_accounts_snapshot(tmp_path), "cursor-default")
    _entry(snapshot, "cursor-default")["limit_label"] = "usage limit until 2026-11-17 03:00 UTC"
    chip = usage_chip._usage_chip(snapshot)
    line = "cursor cursor-default: not tracked · usage limit until 2026-11-17 03:00 UTC"
    assert line in usage_chip.chip_model(snapshot)["title"].split("\n")
    for name in ("title", "aria-label"):
        assert line in _attr(chip, name).split("\n")


def _own_colour(css: str, classes: set[str]) -> str | None:
    colour = None
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        declared = re.search(r"(?:^|;)color:([^;]+)", body)
        compounds = [s.strip() for s in selectors.split(",")]
        if declared and any(re.fullmatch(r"(\.[\w-]+)+", s) and set(s[1:].split(".")) <= classes for s in compounds):
            colour = declared.group(1)
    return colour


@pytest.mark.parametrize("harness", ["external", "gemini"])
def test_a_harness_with_no_token_keeps_the_text_colour(harness: str) -> None:
    assert _own_colour(page.app_css(), {"ok"}) == "var(--ok)"
    assert _own_colour(page.app_css(), {"uc-name", harness}) == "var(--text-2)"


def _go_all_stale(snapshot: dict) -> None:
    for entry in snapshot["usage"]["accounts"]:
        if entry["headroom"] is not None:
            _go_stale(entry)


def test_the_phone_segment_is_the_lowest_harness_labelled_usage(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    model = usage_chip.chip_model(snapshot)
    [codex] = [s for s in model["segments"] if s["harness"] == "codex"]
    assert model["phone"] == {**codex, "harness": "usage"}
    assert usage_chip._usage_chip(snapshot).endswith(f"{PHONE}</a>")


def _two_providers(tmp_path: Path) -> dict:
    snapshot = _mark_untracked(_accounts_snapshot(tmp_path), "cursor-default")
    _go_fresh(_entry(snapshot, "claude-default"), snapshot["generated_at_epoch"], five_hour=0.7, seven_day=0.2)
    return snapshot


def test_the_phone_segment_is_the_lowest_averaged_provider_not_a_mean_of_every_account(tmp_path: Path) -> None:
    snapshot = _two_providers(tmp_path)
    model = usage_chip.chip_model(snapshot)
    assert [(s["harness"], s["pct"]) for s in model["segments"]] == [("claude", 30), ("codex", 45), ("external", None)]
    assert model["phone"] == {**model["segments"][0], "harness": "usage"}
    assert model["phone"]["pct"] == 30


def _twenty_percent_trio(tmp_path: Path) -> dict:
    return _codex_pool(tmp_path, [0.01, 0.19, 0.4])


def _three_and_a_half_against_claude_at_four(tmp_path: Path) -> dict:
    snapshot = _codex_pool(tmp_path, [0.0, 0.01, 0.04, 0.09])
    _go_fresh(_entry(snapshot, "claude-default"), snapshot["generated_at_epoch"], five_hour=0.96, seven_day=0.2)
    return snapshot


def test_the_phone_segment_reads_usage_stale_when_no_harness_is_fresh(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    _go_all_stale(snapshot)
    assert usage_chip.chip_model(snapshot)["phone"] == {"harness": "usage", "pct": None}
    chip = usage_chip._usage_chip(snapshot)
    assert chip.endswith(f"{STALE_PHONE}</a>")


def test_no_tracked_account_has_no_phone_segment(tmp_path: Path) -> None:
    snapshot = _untracked(tmp_path)
    assert usage_chip.chip_model(snapshot)["phone"] is None
    assert "uc-phone" not in usage_chip._usage_chip(snapshot)


def _display(css: str, classes: set[str], narrow: bool) -> str:
    rules = [(sel, body, False) for sel, body in re.findall(r"([^{}@]+)\{([^{}]*)\}", re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", css))]
    for query, block in re.findall(r"@media\s*([^{]*)\{((?:[^{}]*\{[^{}]*\})*)[^{}]*\}", css):
        assert query.strip() == "(width<760px)", query
        if narrow:
            rules += [(sel, body, True) for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", block)]
    best = ((0, -1), "inline")
    for order, (selectors, body, _) in enumerate(rules):
        declared = re.search(r"(?:^|;)display:([^;]+)", body)
        for compound in (s.strip() for s in selectors.split(",")):
            if declared and re.fullmatch(r"(\.[\w-]+)+", compound) and set(compound[1:].split(".")) <= classes:
                best = max(best, ((compound.count("."), order), declared.group(1)))
    return best[1]


def test_only_the_phone_segment_shows_below_760() -> None:
    harness, phone = {"uc-seg", "ok"}, {"uc-seg", "uc-phone", "bad"}
    assert [_display(usage_chip.CSS, harness, False), _display(usage_chip.CSS, phone, False)] == ["inline-flex", "none"]
    assert [_display(usage_chip.CSS, harness, True), _display(usage_chip.CSS, phone, True)] == ["none", "inline-flex"]


CHIP_HARNESS = HARNESS.replace("global.window = global;", "const chipMount = ids['usage-chip'];\nglobal.window = global;", 1).replace(
    "    } else if (kind === 'poll') {",
    "    } else if (kind === 'chip') {\n"
    "      const mount = ids['usage-chip'];\n"
    "      steps.push({chip: {html: mount.children.map(c => c.html()).join(''), hidden: !!mount.hidden,\n"
    "        title: 'title' in mount.attrs ? mount.attrs.title : null,\n"
    "        aria: 'aria-label' in mount.attrs ? mount.attrs['aria-label'] : null, same: mount === chipMount}});\n"
    "    } else if (kind === 'poll') {",
    1,
)
CHIP_IDS = [*layout.BAR, "usage-chip"]


def _served(snapshot: dict) -> dict:
    chip = usage_chip._usage_chip(snapshot)
    head, inner = chip[: chip.index(">")], chip[chip.index(">") + 1 : -len("</a>")]
    attrs = {name: html.unescape(value) for name, value in re.findall(r' ([\w-]+)="([^"]*)"', head)}
    return {"html": inner, "hidden": head.endswith(" hidden"), "title": attrs.get("title"),
            "aria": attrs.get("aria-label"), "same": True}


def _chips(tmp_path: Path, snapshot: dict, actions: list, page_key: str = "main", script: str | None = None) -> list[dict]:
    from lib.dashboard_page import page_script
    assert "kind === 'chip'" in CHIP_HARNESS and "chipMount = ids" in CHIP_HARNESS
    script = script or page_script(snapshot.get("statechart"))
    out = layout.run_harness(tmp_path, CHIP_HARNESS, script, snapshot, page_key, CHIP_IDS, actions)
    return [step["chip"] for step in out["steps"] if "chip" in step]


def _limited(tmp_path: Path) -> dict:
    return _accounts_snapshot(tmp_path, limit="codex-a")


def _codex_stale(tmp_path: Path) -> dict:
    snapshot = _accounts_snapshot(tmp_path)
    for account in ("codex-a", "codex-b"):
        _go_stale(_entry(snapshot, account))
    return snapshot


def _untracked(tmp_path: Path) -> dict:
    return _mark_untracked(_usage_snapshot(tmp_path, CURSOR_ONLY), "cursor-default")


def _one_window(tmp_path: Path) -> dict:
    return _usage_snapshot(tmp_path, CLAUDE_ONLY, five_hour=0.41)


def _hostile(tmp_path: Path) -> dict:
    snapshot = _accounts_snapshot(tmp_path)
    _entry(snapshot, "codex-a")["label"] = 'a<b"&c\'d'
    return snapshot


@layout.needs_node
@pytest.mark.parametrize(("make", "page_key"), [
    (_accounts_snapshot, "main"), (_accounts_snapshot, "settings"), (_limited, "main"), (_codex_stale, "main"),
    (_untracked, "main"), (_one_window, "main"), (_hostile, "main"), (_blended, "main"), (_two_providers, "main"),
    (_twenty_percent_trio, "main"), (_three_and_a_half_against_claude_at_four, "main"),
    (_stale_cursor, "main"), (_fresh_cursor, "main"),
])
def test_the_script_draws_the_chip_the_server_draws(tmp_path: Path, make, page_key: str) -> None:
    snapshot = make(tmp_path / "snap")
    assert _chips(tmp_path / "run", snapshot, [["chip", None]], page_key) == [_served(snapshot)]


@layout.needs_node
def test_the_script_takes_its_tones_from_usage_tone(tmp_path: Path) -> None:
    from lib.dashboard_page import page_script
    snapshot = _usage_snapshot(tmp_path / "snap", CLAUDE_ONLY, five_hour=0.2, seven_day=0.1)
    rule = "function usageTone(x) { return x >= 0.5 ? 'ok' : x >= 0.2 ? 'warn' : 'bad'; }"
    script = page_script(snapshot.get("statechart"))
    assert script.count(rule) == 1
    [stock] = _chips(tmp_path / "stock", snapshot, [["chip", None]])
    [swapped] = _chips(tmp_path / "swapped", snapshot, [["chip", None]],
                       script=script.replace(rule, "function usageTone(x) { return 'warn'; }"))
    assert stock == _served(snapshot)
    assert re.findall(r'class="uc-seg (?:uc-phone )?(\w+)"', stock["html"]) == ["ok", "ok"]
    assert re.findall(r'class="uc-seg (?:uc-phone )?(\w+)"', swapped["html"]) == ["warn", "warn"]


@layout.needs_node
def test_a_poll_with_new_usage_redraws_the_chip_in_place(tmp_path: Path) -> None:
    first = _accounts_snapshot(tmp_path / "snap")
    lower = copy.deepcopy(first)
    lower["generated_at_epoch"] += 2
    _entry(lower, "codex-b")["headroom"] = 0.05
    gone = copy.deepcopy(first)
    gone["generated_at_epoch"] += 4
    gone["usage"]["accounts"] = []
    back = copy.deepcopy(first)
    back["generated_at_epoch"] += 6
    assert len({usage_chip._usage_chip(s) for s in (first, lower, gone)}) == 3
    actions = [["chip", None], ["poll", lower], ["chip", None], ["poll", gone], ["chip", None], ["poll", back], ["chip", None]]
    chips = _chips(tmp_path / "run", copy.deepcopy(first), actions)
    assert chips == [_served(s) for s in (first, lower, gone, back)]
