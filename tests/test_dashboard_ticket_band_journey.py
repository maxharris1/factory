from __future__ import annotations

import re
from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_story import RUNNING, STORY_HARNESS, STORY_IDS, _patched, _query, _running
from tests.test_dashboard_ticket_band import SEEDED_LIVE, _band, _live_fixture, _open_panel, _seeded_snapshot

pytestmark = needs_node
LIVE = "#t=maxharris1%2Ffactory%234"
SHIPPED = "#t=maxharris1%2Ffactory%235"
HARNESS = _patched(STORY_HARNESS, [
    ("eval(script);", """
const stored = evalsAnswer.storage;
const errors = [];
console.error = (...args) => errors.push(args.map(String).join(' '));
function storage() {
  if (!stored) throw new Error('storage denied');
  return stored;
}
global.localStorage = {
  getItem: key => storage()[key] ?? null,
  setItem: (key, value) => { storage()[key] = String(value); },
  removeItem: key => { delete storage()[key]; }
};
eval(script);"""),
    ("JSON.stringify({asks, fetches,", "JSON.stringify({stored, errors, address: location.hash, asks, fetches,"),
])


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return _seeded_snapshot(tmp_path_factory.mktemp("journey"))


def _page(
    tmp_path: Path, snapshot: dict, address: str = LIVE, clicks: tuple | list = (), storage: dict | None = None,
    *, denied: bool = False,
) -> tuple[str, dict | None, str]:
    actions = [["click", {"attr": {"data-" + key: value}}] for key, value in clicks]
    out = run_harness(tmp_path, HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      actions, address, tickets_json(snapshot), {"storage": None if denied else storage or {}})
    assert not out["errors"]
    return out["html"]["storyview"], out["stored"], out["address"]


OPEN = ("band", "journey")
SCALE = ("scale", "scale")


@pytest.mark.parametrize("slot", ["journey", "checks", "next", "context"])
def test_open_section_survives_reload_and_ticket_changes_until_closed(tmp_path: Path, seeded: dict, slot: str) -> None:
    click = ("band", slot)
    _, stored, _ = _page(tmp_path, seeded, clicks=[click])
    for address in (LIVE, SHIPPED):
        markup, stored, _ = _page(tmp_path, seeded, address, storage=stored)
        assert _open_panel(markup)[0] == slot
        assert re.search(fr'data-band="{slot}"[^>]*aria-expanded="true"', markup)
    _, stored, _ = _page(tmp_path, seeded, SHIPPED, [click], stored)
    markup, _, _ = _page(tmp_path, seeded, storage=stored)
    assert 'aria-expanded="true"' not in markup.split('id="tk-view"')[0]


def test_summary_precedes_the_existing_chart_and_controls(tmp_path: Path, seeded: dict) -> None:
    markup, _, _ = _page(tmp_path, seeded, clicks=[OPEN])
    panel = markup.split('data-sec="journey">')[1].split("</section>")[0]
    assert panel.index("4 hops so far, 1 of them a revise round.") < panel.index('<canvas class="jd-journey"')
    assert all(label in panel for label in (">even steps<", ">to scale<", ">replay<", 'class="key"'))


def test_summary_handles_a_new_ticket_unknown_times_and_the_current_visit(tmp_path: Path) -> None:
    snapshot = _live_fixture(tmp_path)
    flow = _running(snapshot)["flow"]
    now = snapshot["generated_at_epoch"]

    def summary() -> str:
        markup, _, _ = _page(tmp_path, snapshot, _query(RUNNING), [OPEN])
        return re.search(r'<p class="tb-say-journey">([^<]+)</p>', markup).group(1)

    assert summary() == "Most of the time went to review. 4 hops so far, 1 of them a revise round."
    flow["visits"] = flow["visits"][:2]
    for visit in flow["visits"]:
        visit.update(started_at=None, duration_seconds=None)
    assert summary() == "1 hop so far."
    flow["visits"] = flow["visits"][:1]
    flow["visits"][0].update(current=True, started_at=now - 3)
    assert summary() == "Just started."


def test_first_visit_opens_oldest_run_and_the_strip_selects_its_chart_visit(tmp_path: Path, seeded: dict) -> None:
    visits = seeded["ticket_records"][SEEDED_LIVE]["visits"]
    build, review = [v["jobs"][0] for v in visits if v["jobs"]][:2]
    oldest = LIVE + "&job=" + "".join(build["job_parts"])
    _, _, address = _page(tmp_path, seeded, clicks=[OPEN, ("visit", "0")])
    assert address == oldest
    markup, _, _ = _page(tmp_path, seeded, address)
    assert _band(markup)["cells"][0]["current"]
    assert re.search(r'data-state="building"[^>]*aria-pressed="true"', markup)
    _, _, address = _page(tmp_path, seeded, clicks=[OPEN, ("visit", "3")])
    assert address == LIVE + "&job=" + "".join(review["job_parts"])
    markup, _, address = _page(tmp_path, seeded, address, [OPEN, ("visit", "1")])
    assert address.endswith("".join(review["job_parts"]))
    assert re.search(r'data-visit="1"[^>]*aria-pressed="true"', markup)


def test_axis_survives_reload_and_unknown_durations_do_not_erase_it(tmp_path: Path, seeded: dict) -> None:
    record = seeded["ticket_records"]["maxharris1/factory#5"]
    assert record["shipped"] and record["all_durations_known"]
    _, stored, _ = _page(tmp_path, seeded, SHIPPED, [OPEN, SCALE])
    markup, stored, _ = _page(tmp_path, seeded, SHIPPED, storage=stored)
    assert 'data-scale="scale" aria-pressed="true"' in markup
    assert "5 hops." in markup
    unknown, stored, _ = _page(tmp_path, _live_fixture(tmp_path), _query(RUNNING), storage=stored)
    assert 'data-scale="even" aria-pressed="true"' in unknown and "to scale" not in unknown
    markup, _, _ = _page(tmp_path, seeded, storage=stored)
    assert 'data-scale="scale" aria-pressed="true"' in markup
    _, stored, _ = _page(tmp_path, seeded, clicks=[("scale", "even")], storage=stored)
    markup, _, _ = _page(tmp_path, seeded, storage=stored)
    assert 'data-scale="even" aria-pressed="true"' in markup


@pytest.mark.parametrize("denied", [False, True])
def test_invalid_or_denied_storage_starts_closed_and_buttons_still_work(
    tmp_path: Path, seeded: dict, denied: bool,
) -> None:
    invalid = {"mc-band-open": "unknown", "mc-journey-scale": "unknown"}
    markup, _, _ = _page(tmp_path, seeded, storage=invalid, denied=denied)
    assert re.findall(r'data-band="\w+"[^>]*aria-expanded="(\w+)"', markup) == ["false"] * 4
    assert 'data-scale="even" aria-pressed="true"' in markup
    markup, _, _ = _page(tmp_path, seeded, clicks=[OPEN, SCALE], storage=invalid, denied=denied)
    assert _open_panel(markup)[0] == "journey"
    assert 'data-scale="scale" aria-pressed="true"' in markup
