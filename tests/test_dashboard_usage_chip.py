import re
from pathlib import Path

import pytest

import lib.dashboard_page as page
from lib.dashboard import render_pages
from lib.dashboard_pages import shell, usage_chip
from lib.dashboard_static import read_asset
from tests.test_dashboard_efficiency import (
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


def _segments(snapshot: dict) -> list[dict]:
    return usage_chip.chip_model(snapshot)["segments"]


def _untracked(tmp_path: Path) -> dict:
    return _mark_untracked(_usage_snapshot(tmp_path, CURSOR_ONLY), "cursor-default")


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
