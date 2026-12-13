"""The Floor's line bar: how many tickets sit at each stage of the line, and who it waits on (#2451);
and Working now: every slot of every device as its Lanes tile (#2452), and the CI lane's runners, runs and
stalled PRs (#2453); Headroom, what is left in each account's fullest window, and the Tape, the newest
finished handoffs (#2454)."""

from __future__ import annotations

import copy
import json
import re
from html import unescape
from pathlib import Path

import pytest

from lib.ci_lane import ci_lane
from lib.dashboard import collect_snapshot, render_pages, render_static_assets, tickets_json
from lib import health
from lib.dashboard_pages import accounts, floor, machine, mc_shell, slots, tickets
from lib.dashboard_pages.common import _e, _ticket, duration, ticket_page_href
from lib.dashboard_pages.slots import intake_groups
from lib.dashboard_static import read_asset
from tests.pool_helpers import TARGET_MACHINES_YML
from tests.test_dashboard import NOW, make_db
from tests.dashboard_test_support import (
    CI_HEAD_A as HEAD_A,
    CI_REPO as REPO,
    FLOOR_PAGE,
    HARNESS,
    POLL_HARNESS,
    _assert_slot_telemetry,
    _base,
    _intake_item,
    _no_script,
    _row,
    _run_page,
    _run_series,
    _section,
    _shape,
    _snapshot,
    _tiles,
    add_ci,
    crowded_snapshot,
    efficiency_snapshot as _usage_world,
    feeder,
    needs_node,
    run_harness,
    snapshot_with,
)
from tests.test_dashboard_mc_shell import _with
from tests.test_dashboard_pixelstrip import _node as _pixel_node
from tests.test_qa_dashboard_lane import _load_lane

LABELS = ["Backlog", "Queue", "Plan", "Build", "CI", "Review", "Ship", "Shipped"]
PHASES = {"queue": "Ask", "plan": "Plan", "build": "Build", "review": "Review", "ship": "Ship"}
CASES = ["seeded", "busy", "edges", "empty", "ci_twice"]


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> dict:
    snapshot = _snapshot(tmp_path_factory.mktemp("seeded"))
    snapshot["feeder"] = feeder("waiting-capacity", "waiting-capacity", "waiting-blocked", "error", "fed")
    return snapshot


@pytest.fixture(scope="module")
def empty(tmp_path_factory: pytest.TempPathFactory) -> dict:
    root = tmp_path_factory.mktemp("empty")
    make_db(root / "orch.db")
    (root / "orch.log").write_text("")
    return collect_snapshot(root / "orch.db", root / "orch.log", now=NOW)


def _lane(snapshot: dict, ticket_id: str, status: str, wait: int | None = None) -> None:
    snapshot["ci_lane"]["cards"][f"MaxHarris1/Cleffy#{ticket_id}"] = {
        "status": status, "wait": None if wait is None else {"waiting_seconds": wait},
    }


@pytest.fixture(scope="module")
def busy(seeded: dict) -> dict:
    now = seeded["generated_at_epoch"]
    snapshot = _with(seeded, [
        ("1", "building", 300), ("2", "fixing", 100), ("3", "review", 50), ("4", "waiting-max"),
        ("5", "stuck", 9000), ("6", "merged", None, now - 3600), ("7", "planning", 20), ("8", "fixing", 40),
    ], ci=[("queued", 30)], running=("1",))
    _lane(snapshot, "1", "running")
    _lane(snapshot, "8", "failed")
    _lane(snapshot, "5", "queued", 60)
    snapshot["driver_inbox"] = [{"id": 1}]
    return snapshot


@pytest.fixture(scope="module")
def edges(seeded: dict) -> dict:
    now = seeded["generated_at_epoch"]
    return _with(seeded, [
        ("1", "building", 600), ("2", "building"),
        ("3", "merged", None, now - 86401), ("4", "merged", None, now - 86400),
        ("5", "merged", None, now), ("6", "merged", None, now + 7200), ("7", "merged", None, now + 1),
    ], ci=[("queued", 30), ("queued", None)])


def _review_pair(seeded: dict) -> tuple[dict, dict]:
    plain = _with(seeded, [("1", "building", 300), ("3", "review", 50), ("4", "review", 20)])
    lane = copy.deepcopy(plain)
    _lane(lane, "3", "queued", 7200)
    return plain, lane


@pytest.fixture(scope="module")
def ci_twice(seeded: dict) -> dict:
    return _review_pair(seeded)[1]


def _counts(snapshot: dict) -> dict[str, int | None]:
    return {cell.stage.key: cell.count for cell in floor.line_model(snapshot)}


@pytest.mark.parametrize("case", CASES)
def test_the_eight_cells_sum_to_open_backlog_and_shipped(request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    cells = floor.line_model(snapshot)
    assert [cell.stage.label for cell in cells] == LABELS
    board = tickets.board(snapshot)
    columns = {col["phase"]: col["cards"] for col in board["columns"]}
    lane = {key.casefold(): card for key, card in snapshot["ci_lane"]["cards"].items()}

    def in_ci(card: dict) -> bool:
        found = lane.get(f"{card['ticket']['repo']}#{card['ticket']['ticket_id']}".casefold())
        return bool(found) and found["status"] in ("running", "queued")

    found = _counts(snapshot)
    for key, phase in PHASES.items():
        assert found[key] == sum(not in_ci(card) for card in columns.get(phase, [])), key
    items = (snapshot.get("feeder") or {}).get("items") or []
    backlog = sum(item["state"] in ("waiting-capacity", "waiting-blocked") for item in items)
    open_cards = sum(len(cards) for phase, cards in columns.items() if phase != "Stop")
    shipped = mc_shell.pulse_model(snapshot).shipped
    assert sum(cell.count or 0 for cell in cells) == open_cards + backlog + shipped


def test_a_ci_card_moves_its_ticket_from_review_to_ci(seeded: dict) -> None:
    plain, lane = _review_pair(seeded)
    before, after = _counts(plain), _counts(lane)
    assert (before["ci"], before["review"]) == (0, 2)
    assert (after["ci"], after["review"]) == (1, 1)
    ci = next(cell for cell in floor.line_model(lane) if cell.stage.key == "ci")
    assert (ci.note, ci.tone) == ("1 no runner · 2h 00m", "slow")


def test_the_busy_line_reads_each_stage(busy: dict) -> None:
    cells = {cell.stage.key: (cell.count, cell.note, cell.tone) for cell in floor.line_model(busy)}
    assert cells == {
        "backlog": (3, "2 can start", "plain"),
        "queue": (1, "", "plain"),
        "plan": (1, "", "plain"),
        "build": (2, "2 fixing", "plain"),
        "ci": (1, "", "plain"),
        "review": (1, "", "plain"),
        "ship": (0, "", "quiet"),
        "shipped": (1, "in 24h", "done"),
    }


def test_a_snapshot_without_a_feeder_reads_unknown(seeded: dict) -> None:
    for blind in ({**seeded, "feeder": None}, {k: v for k, v in seeded.items() if k != "feeder"}):
        backlog = floor.line_model(blind)[0]
        assert (backlog.stage.key, backlog.count, backlog.note, backlog.tone) == ("backlog", None, "", "quiet")
        assert re.search(r'data-stage="backlog"><span class="fl-head"><span class="fl-lab">Backlog</span>'
                         r"<b>unknown</b></span>", floor.line_bar(blind))


GROUP_ITEMS = [
    _intake_item(1, "done", fed_age_seconds=900),
    _intake_item(2, "done", fed_age_seconds=300),
    _intake_item(3, "fed", fed_age_seconds=900),
    _intake_item(4, "done", fed_age_seconds=86400),
    _intake_item(5, "done"),
    _intake_item(6, "error", fed_age_seconds=60),
    _intake_item(7, "waiting-capacity"),
    _intake_item(8, "waiting-blocked", reason="waiting on #7"),
    _intake_item(9, "waiting-capacity"),
    _intake_item(10, "refused-intake", reason="no acceptance criteria"),
    _intake_item(11, "fed", fed_age_seconds=86399),
    _intake_item(12, "eligible"),
]
GROUPS = [["6", "10"], ["7", "9"], ["8"], ["2", "1", "3", "11"]]


def test_intake_groups_returns_four_lists() -> None:
    groups = intake_groups(GROUP_ITEMS)
    assert [[x["issue"] for x in group] for group in groups] == GROUPS
    trouble, next_, blocked, fed = groups
    assert [len(trouble), len(next_), len(blocked), len(fed)] == [2, 2, 1, 4]
    assert groups.fed is fed and groups.next is next_


def _line_html(html: str) -> str:
    match = re.search(r'<nav class="fl-line" id="fl-line" aria-label="The line">(.*?)</nav>', html, flags=re.S)
    assert match, "the Floor draws the line bar"
    return match.group(1)


def _text(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html)


@pytest.mark.parametrize("case", CASES)
def test_line_numbers_are_the_model(request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    line = _line_html(render_pages(snapshot)[FLOOR_PAGE])
    drawn = re.findall(r'<a class="fl-cell (\w+)" href="([^"]+)" data-stage="(\w+)"><span class="fl-head">'
                       r'<span class="fl-lab">([^<]*)</span><b>([^<]*)</b>(?:<span class="fl-note">([^<]*)</span>)?',
                       line)
    expected = [
        (cell.tone, cell.stage.href, cell.stage.key, cell.stage.label,
         "unknown" if cell.count is None else str(cell.count), cell.note)
        for cell in floor.line_model(snapshot)
    ]
    assert [tuple(row) for row in drawn] == expected
    pulse = mc_shell.pulse_model(snapshot)
    waits = _text(line.split('<span class="mc-waits">', 1)[1])
    driver = [] if pulse.driver is None else [pulse.driver]
    assert [int(n) for n in re.findall(r"\d+", waits)] == [pulse.you, *driver, *([pulse.down] if pulse.down else [])]


@needs_node
@pytest.mark.parametrize("case", CASES)
def test_the_script_line_is_the_server_line(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "floor",
                      ["fl-line"], [])
    assert out["html"]["fl-line"] == _line_html(render_pages(snapshot)[FLOOR_PAGE])


def test_floor_loads_only_its_own_assets(seeded: dict) -> None:
    html = render_pages(seeded)[FLOOR_PAGE]
    loads = re.findall(r'\bsrc="([^"]*)"|<link\b[^>]*\bhref="([^"]*)"|url\(([^)]*)\)', html)
    for url in ("".join(found) for found in loads):
        assert not url.strip("'\"").startswith(("//", "http:", "https:", "data:")), url
    assert '="data:' not in html
    assert "<img" not in html
    outside = re.sub(r'<canvas class="px"[^>]*>', "", html)
    styles = re.findall(r'style="([^"]*)"', outside)
    assert styles and all(re.fullmatch(r"width:\d+(?:%|px)|flex:\d+", style) for style in styles), styles


def _fourteen(tmp_path: Path) -> dict:
    snapshot = _base(tmp_path)
    template = snapshot["running"][0]
    snapshot["running"] = [_row(template, name, device="pc", job=f"pc-{name}") for name in ("build", "review")]
    snapshot["slots"]["devices"] = [{"name": "pc", "slot_max": 14, "held": 0, "enabled": True, "placeholder": False,
                                     "harnesses": ["claude", "codex"]}]
    return snapshot


@pytest.fixture
def fourteen(tmp_path: Path) -> dict:
    return _fourteen(tmp_path)


@pytest.fixture
def tiles(tmp_path: Path) -> dict:
    return _tiles(tmp_path)


JOB_A, JOB_B, JOB_W = "a1" * 16, "b2" * 16, "c3" * 16


def _parts(job: str) -> dict:
    return {"job": job[:8], "job_parts": [job[:16], job[16:]]}


def _live(tmp_path: Path) -> dict:
    snapshot = _fourteen(tmp_path)
    build, review = snapshot["running"]
    build.update(_parts(JOB_A), telemetry={"attention": {"tests_failing": True}},
                 exposure=dict(build["exposure"], model="claude-opus-5-5"))
    review.update(_parts(JOB_B))
    snapshot["running"] += [dict(build, device=None, **_parts(JOB_W)), dict(review, job="pc-bare", job_parts=None)]
    return snapshot


@pytest.fixture
def live(tmp_path: Path) -> dict:
    return _live(tmp_path)


def _work(html: str) -> str:
    section = _section(_no_script(html), "fl-work")
    return section[section.index(">") + 1 : section.rindex("<")]


TILE = re.compile(r'<a class="tile .*?</a>|<div class="tile empty.*?<div class="lbl">[^<]*</div></div>')


def _rows(markup: str, row: str, grid: str) -> dict[str, str]:
    parts = re.split(rf'<div class="{row}(?: disabled)?" data-device="([^"]+)">', markup)[1:]
    return {name: chunk.split(f'<div class="{grid}">', 1)[1] for name, chunk in zip(parts[::2], parts[1::2])}


def _floor_tiles(markup: str) -> dict[str, list[str]]:
    devices = markup.split('<div class="fl-dev fl-ci"', 1)[0]
    return {name: TILE.findall(grid) for name, grid in _rows(devices, "fl-dev", "fl-tgrid").items()}


def _assert_fourteen(work: str) -> None:
    tiles = _floor_tiles(work)["pc"]
    assert len(tiles) == 14
    assert sum(tile.startswith('<a class="tile ') for tile in tiles) == 2
    assert sum(tile.startswith('<div class="tile empty free">') for tile in tiles) == 12
    assert re.search(r'data-device="pc"><div class="fl-dhead">.*?<span>2 / 14 slots</span>', work)


def test_a_14_slot_device_with_2_running_draws_14_tiles(tmp_path: Path) -> None:
    _assert_fourteen(_work(render_pages(_fourteen(tmp_path))[FLOOR_PAGE]))


@needs_node
def test_the_script_draws_14_tiles_too(tmp_path: Path) -> None:
    _assert_fourteen(_run_page(tmp_path, _fourteen(tmp_path), "floor", ["fl-work"])["html"]["fl-work"])


def _hrefs(tiles: dict[str, list[str]]) -> dict[str, list[str | None]]:
    return {name: [(re.match(r'<a class="tile [^"]*" href="([^"]*)"', t) or [None, None])[1] for t in row]
            for name, row in tiles.items()}


@needs_node
@pytest.mark.parametrize("case", [*CASES, "fourteen", "tiles", "live"])
def test_the_script_draws_the_same_slots(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    server = _work(render_pages(snapshot)[FLOOR_PAGE])
    script = _run_page(tmp_path, snapshot, "floor", ["fl-work"])["html"]["fl-work"]
    assert _shape(script) == _shape(server)
    assert _hrefs(_floor_tiles(script)) == _hrefs(_floor_tiles(server))
    assert _text(script.split("</h2>", 1)[0]) == _text(server.split("</h2>", 1)[0])


@needs_node
def test_floor_slot_telemetry_parity(tmp_path: Path) -> None:
    _assert_slot_telemetry(tmp_path, "floor", "fl-work")


def _down(tmp_path: Path) -> dict:
    snapshot = _fourteen(tmp_path)
    snapshot["health"] = {"components": [{"component": "device-probe", "device": "pc", "state": "down"}]}
    return snapshot


def _assert_out_of_reach(work: str) -> None:
    grid = _rows(work, "fl-dev", "fl-tgrid")["pc"]
    assert grid.count('<a class="tile') == 2
    assert 'class="tile empty' not in grid
    assert grid.count("<i></i>", grid.index('class="fl-sqs"')) == 12
    assert "12 slots out of reach" in _text(grid)
    assert 'href="machine.html"' in grid
    assert ">PROBE DOWN<" in work


def test_an_unreachable_device_shows_out_of_reach_slots_and_a_machine_link(tmp_path: Path) -> None:
    _assert_out_of_reach(_work(render_pages(_down(tmp_path))[FLOOR_PAGE]))


@needs_node
def test_the_script_shows_an_unreachable_device_the_same_way(tmp_path: Path) -> None:
    _assert_out_of_reach(_run_page(tmp_path, _down(tmp_path), "floor", ["fl-work"])["html"]["fl-work"])


def test_floor_tiles_link_to_the_run_or_fall_back_to_the_ticket(live: dict) -> None:
    work = _work(render_pages(live)[FLOOR_PAGE])
    links = _hrefs(_floor_tiles(work))
    build, review, wake, bare = live["running"]
    assert links["pc"][:3] == [
        _e(ticket_page_href(build) + "&job=" + JOB_A),
        _e(ticket_page_href(review) + "&job=" + JOB_B),
        _e(ticket_page_href(bare)),
    ]
    assert links["grok-wakes"] == [_e(ticket_page_href(wake))]
    assert "data-drawer-job" not in work and ">Live</button>" not in work


def test_grok_wakes_get_a_row(tmp_path: Path) -> None:
    snapshot = _fourteen(tmp_path)
    snapshot["running"].append(dict(snapshot["running"][0], device=None, job="wake-1"))
    tiles = _floor_tiles(_work(render_pages(snapshot)[FLOOR_PAGE]))
    assert len(tiles["grok-wakes"]) == 1 and len(tiles["pc"]) == 14


@needs_node
def test_a_floor_tile_beats_only_on_a_real_heartbeat_drop(tmp_path: Path) -> None:
    first = _tiles(tmp_path)
    first["running"][1]["heartbeat_age_seconds"] = 40
    second = copy.deepcopy(first)
    second["running"][1]["heartbeat_age_seconds"] = 45
    third = copy.deepcopy(second)
    third["running"][1]["heartbeat_age_seconds"] = 3
    second["generated_at_epoch"] = first["generated_at_epoch"] + 1
    third["generated_at_epoch"] = first["generated_at_epoch"] + 2
    seen = _run_series(tmp_path, [first, second, third], "floor", ["fl-line", "fl-work"])
    assert len(seen) >= 3, seen
    assert seen[0]["job-t-build"]["beats"] == 0 and seen[1]["job-t-build"]["beats"] == 0
    assert seen[-1]["job-t-build"]["beats"] == 1
    assert seen[-1]["job-t-plan"]["beats"] == 0


METER = re.compile(r'<span class="fl-meter" aria-hidden="true" style="width:(\d+)px"><canvas ([^>]*)>')
METER_DRAW = r"""
const s = new PX.Strip(canvas(opts.attrs, opts.width, 8));
const row = [];
const val = s._val;
s._val = function (effect, f, c, r) { const v = val.call(this, effect, f, c, r); if (r === 0) row[c] = v; return v; };
s._draw(0);
out.row = row;
"""


def _meter_blocks(tmp_path: Path, work: str) -> tuple[int, int]:
    width, attrs = METER.search(work).groups()
    tmp_path.mkdir(parents=True, exist_ok=True)
    attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', attrs))
    row = _pixel_node(tmp_path, METER_DRAW, width=int(width), attrs=attrs)["row"]
    blocks = [run for run in "".join("." if not v else "u" if v > 0.5 else "i" for v in row).split(".") if run]
    return sum(run[0] == "u" for run in blocks), sum(run[0] == "i" for run in blocks)


def _held(tmp_path: Path, held: int) -> dict:
    snapshot = _fourteen(tmp_path)
    snapshot["slots"]["devices"][0]["held"] = held
    return snapshot


@needs_node
@pytest.mark.parametrize(("held", "used"), [(0, 2), (11, 11), (14, 14)])
def test_the_meter_draws_every_slot_and_agrees_with_the_count(tmp_path: Path, held: int, used: int) -> None:
    snapshot = _held(tmp_path, held)
    server = _work(render_pages(snapshot)[FLOOR_PAGE])
    script = _run_page(tmp_path / "page", snapshot, "floor", ["fl-work"])["html"]["fl-work"]
    for work in (server, script):
        assert f"<span>{used} / 14 slots</span>" in work
        assert _meter_blocks(tmp_path / "px", work) == (used, 14 - used)


def _unreached(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(TARGET_MACHINES_YML.replace("    enabled: false\n", ""), encoding="utf-8")
    clock = [NOW - 30]
    store = health.HealthStore(db, devices={"pc", "box", "mac"}, clock=lambda: clock[0], uptime=lambda: None)
    for name in ("pc", "box", "mac"):
        store.beat(health.DEVICE_PROBE, name, pid=7, interval=60)
    clock[0] = NOW - 10
    store.checked(health.DEVICE_PROBE, "mac", pid=7, interval=60)
    return collect_snapshot(db, tmp_path / "unused.log", now=NOW, machines_path=machines)


def _assert_mac_out_of_reach(snapshot: dict, work: str) -> None:
    devices, _ = slots.lane_devices(snapshot)
    idle = sum(floor._free(device) for device in devices if device["enabled"] and device["name"] != "mac")
    assert f"<b>{idle}</b> idle" in work.split("</h2>", 1)[0]
    grid = _rows(work, "fl-dev", "fl-tgrid")["mac"]
    assert 'class="tile empty' not in grid
    assert 'class="fl-reach"' in grid and 'href="machine.html"' in grid
    assert ">PROBE DOWN<" in work.split('data-device="mac"', 1)[1].split('class="fl-tgrid"', 1)[0]


def test_a_device_whose_last_probe_failed_is_out_of_reach(tmp_path: Path) -> None:
    snapshot = _unreached(tmp_path)
    assert [device["name"] for device in machine._out_of_reach(snapshot)] == ["mac"]
    _assert_mac_out_of_reach(snapshot, _work(render_pages(snapshot)[FLOOR_PAGE]))


@needs_node
def test_the_script_shows_a_failed_probe_out_of_reach_too(tmp_path: Path) -> None:
    snapshot = _unreached(tmp_path)
    _assert_mac_out_of_reach(snapshot, _run_page(tmp_path / "page", snapshot, "floor", ["fl-work"])["html"]["fl-work"])


def test_working_now_spans_the_page_on_desktop(tmp_path: Path) -> None:
    snapshot = _fourteen(tmp_path)
    page = render_pages(snapshot)[FLOOR_PAGE]
    assert page.index('<div class="fl-cols"><section class="panel fl-work" id="fl-work"') < \
        page.index('<div class="fl-side"><section class="panel" id="fl-headroom"')
    css = render_static_assets(snapshot)["app.css"]
    assert re.search(r"(?:^|[}\s,])\.fl-cols\{[^}]*grid-column:1/-1", css)


def _crowded(tmp_path: Path) -> dict:
    snapshot = crowded_snapshot(tmp_path)
    (run,) = [r for r in snapshot["ci_runs"]["runs"] if r["ticket_id"] == "855"]
    hosted = copy.deepcopy(run)
    hosted.update(ticket_id="857", pr="858")
    for job in hosted["jobs"]:
        job.update(runner_kind="github-hosted", runner_name=None)
    snapshot["ci_runs"]["runs"].append(hosted)
    waits = {"AUT-7": 60, "5": 4 * 86400}
    for ticket in snapshot["tickets"]:
        if str(ticket["ticket_id"]) in waits:
            ticket["ci_wait"] = {"reason": "ci-pending", "checks": ["pytest"],
                                 "waiting_seconds": waits[str(ticket["ticket_id"])], "round": 1}
    snapshot["ci_lane"] = ci_lane(snapshot)
    return snapshot


@pytest.fixture
def crowded(tmp_path: Path) -> dict:
    return _crowded(tmp_path)


def _block(html: str, start: str) -> str:
    begin = html.index(start)
    depth = 0
    for tag in re.finditer(r"<(/?)div\b[^>]*>", html[begin:]):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return html[begin : begin + tag.end()]
    raise AssertionError(f"unclosed {start}")


def _blocks(html: str, start: str) -> list[str]:
    return [_block(html[at.start():], start) for at in re.finditer(re.escape(start), html)]


CI_ROW = '<div class="fl-dev fl-ci" id="fl-ci" data-device="ci">'


def _ci_keys(row: str) -> tuple[set[str], set[str]]:
    return set(re.findall(r'data-ci="([^"]*)"', row)), set(re.findall(r'data-runner="([^"]*)"', row))


@pytest.mark.parametrize("case", ["seeded", "busy", "edges", "empty", "crowded", "pending"])
def test_the_ci_row_lists_the_live_lane_runs(request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    work = _work(render_pages(snapshot)[FLOOR_PAGE])
    row = _block(work, CI_ROW)
    lane = ci_lane(snapshot)
    assert _ci_keys(row) == (set(lane["cards"]), {slot["runner"] for slot in lane["slots"]})
    assert len(_blocks(row, '<div class="tile ci ')) == sum(
        card["status"] != "queued" for card in lane["cards"].values()
    )
    assert len(_blocks(row, '<div class="ci-slot"')) == len(lane["slots"])
    assert row.endswith("</div></div>") and work.endswith(row)


def test_the_crowded_ci_row_draws_every_kind_of_run(crowded: dict) -> None:
    row = _block(_work(render_pages(crowded)[FLOOR_PAGE]), CI_ROW)
    assert re.findall(r'data-group="(\w+)"', row) == ["hosted", "failed"]
    assert re.findall(r'data-runner="([^"]+)"', row) == ["pc-wsl-bots-1", "pc-wsl-bots-2", "pc-wsl-bots-3"]
    assert "<b>CI</b>" in row and "2 running · 3 queued" in row and "pool live" in row
    assert '<span class="chip bad">1 failed in 24 h</span>' in row


def _chips(row: str) -> list[str]:
    return re.findall(r'<a class="chip warn" href="[^"]*" data-ci="([^"]*)">', row)


def test_stalled_chips_are_oldest_first_with_their_span(crowded: dict) -> None:
    row = _block(_work(render_pages(crowded)[FLOOR_PAGE]), CI_ROW)
    assert _chips(row) == ["maxharris1/tracy-harris-coaching#5", "aut0-code/aut0#AUT-7", "maxharris1/cleffy#12"]
    assert '<span class="igroup">3 waiting · no runner yet · 1m 00s to 4d 0h</span>' in row
    found = floor.stalled(crowded["ci_lane"], crowded)
    assert [key for key, _ in found.cards] == _chips(row) and found.span == "1m 00s to 4d 0h" and found.notes == []


@pytest.fixture
def noted(crowded: dict) -> dict:
    crowded["driver_inbox"] = [
        {"repo": "MaxHarris1/Cleffy", "ticket_id": 12, "detail": "rerun pytest <now>"},
        {"repo": "maxharris1/tracy-harris-coaching", "ticket_id": "5", "detail": "rerun pytest <now>"},
        {"repo": "maxharris1/factory", "ticket_id": "855", "detail": "rerun pytest <now>"},
        {"repo": "aut0-code/aut0", "ticket_id": "AUT-7", "detail": ""},
    ]
    return crowded


def _notes(row: str) -> list[str]:
    return [unescape(note) for note in re.findall(r'<p class="fl-cinote">([^<]*)</p>', row)]


def test_a_driver_note_names_how_many_stalled_tickets_it_covers(crowded: dict, noted: dict) -> None:
    assert floor.stalled(crowded["ci_lane"], {**crowded, "driver_inbox": []}).notes == []
    row = _block(_work(render_pages(noted)[FLOOR_PAGE]), CI_ROW)
    assert _notes(row) == ["The driver's note on 2 of them: rerun pytest <now>"]
    assert floor.stalled(noted["ci_lane"], noted).notes == [("rerun pytest <now>", 2)]


def test_no_stalled_row_without_queued_runs(seeded: dict) -> None:
    row = _block(_work(render_pages(seeded)[FLOOR_PAGE]), CI_ROW)
    assert 'class="fl-stalled"' not in row and 'class="chip warn"' not in row
    assert floor.stalled(seeded["ci_lane"], seeded) == floor.Stalled([], "", [])


@needs_node
@pytest.mark.parametrize("case", ["seeded", "busy", "edges", "empty", "crowded", "noted", "pending"])
def test_the_script_ci_row_is_the_server_ci_row(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    server = _block(_work(render_pages(snapshot)[FLOOR_PAGE]), CI_ROW)
    script = _block(_run_page(tmp_path / "page", snapshot, "floor", ["fl-work"])["html"]["fl-work"], CI_ROW)
    assert _shape(script) == _shape(server)
    assert _ci_keys(script) == _ci_keys(server)
    assert re.findall(r'href="([^"]*)"', script) == re.findall(r'href="([^"]*)"', server)
    assert _text(script.split('class="fl-cibody"', 1)[0]) == _text(server.split('class="fl-cibody"', 1)[0])
    assert _notes(script) == _notes(server)


def _eight_runners(tmp_path: Path) -> dict:
    def seed(connection) -> None:
        for n in range(8):
            connection.execute("INSERT INTO ci_runners VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (REPO, f"runner-{n}", "Linux", "online", int(n < 6), '["self-hosted"]', NOW))

    return snapshot_with(tmp_path / "db", seed)


@needs_node
def test_the_ci_meter_draws_every_runner_and_its_occupancy(tmp_path: Path) -> None:
    snapshot = _eight_runners(tmp_path)
    server = _block(_work(render_pages(snapshot)[FLOOR_PAGE]), CI_ROW)
    script = _block(_run_page(tmp_path / "page", snapshot, "floor", ["fl-work"])["html"]["fl-work"], CI_ROW)
    for row in (server, script):
        assert _meter_blocks(tmp_path / "px", row) == (6, 2)


QA_ROW = '<div class="fl-dev fl-qa" id="fl-qa" data-device="qa">'


def _qa_lane(lane_no: int, lane: list[str], repo: str | None = REPO, ticket_id: str | None = "12") -> dict:
    return {"repo": repo, "ticket_id": ticket_id, "lane": lane, "lane_no": lane_no, "runner": "local-docker",
            "state": "running", "agent_url": None, "has_stream": True}


QA_TICKET = dict(_qa_lane(1, [JOB_A[:16], JOB_A[16:]]), run=[JOB_W[:16], JOB_W[16:]])
QA_ORPHAN = _qa_lane(6, [JOB_B[:16], JOB_B[16:]], None, None)
QA_BAD = _qa_lane(5, ["BADHEX0000000000", JOB_W[16:]])


@needs_node
@pytest.mark.parametrize(("lanes", "row"), [
    ([QA_TICKET, QA_ORPHAN, QA_BAD], True),
    ([], False),
    ([QA_BAD], False),
], ids=["lanes", "none", "bad-only"])
def test_the_script_qa_lane_row_is_the_server_qa_lane_row(tmp_path: Path, seeded: dict, lanes: list[dict],
                                                           row: bool) -> None:
    snapshot = copy.deepcopy(seeded)
    snapshot["qa"] = {"lanes": lanes}
    server = _work(render_pages(snapshot)[FLOOR_PAGE])
    script = _run_page(tmp_path / "page", snapshot, "floor", ["fl-work"])["html"]["fl-work"]
    for work in (server, script):
        assert ('data-device="qa"' in work) is row
        assert "BADHEX0000000000" not in work
    if not row:
        return
    assert server.index(QA_ROW) > server.index(CI_ROW) and script.index(QA_ROW) > script.index(CI_ROW)
    qa = _block(server, QA_ROW)
    assert _block(script, QA_ROW) == qa
    assert '<span class="ticket">lane 6</span>' in qa
    assert "data-drawer-job" not in qa
    href = _e(ticket_page_href(QA_TICKET) + "&qa=" + JOB_W + "&lane=1")
    assert re.findall(r'<a class="qa-lane-link" href="([^"]+)">([^<]+)</a>', qa) == [(href, "Open lane 1")]


@pytest.fixture
def pending(tmp_path: Path) -> dict:
    def seed(connection) -> None:
        add_ci(connection, "12", HEAD_A, "live-runner-details-pending", "in_progress", pr="112",
               created_at=NOW - 90, started_at=NOW - 60)

    return snapshot_with(tmp_path, seed)


def _assert_running_not_stalled(row: str) -> None:
    (tile,) = _blocks(row, '<div class="tile ci ')
    assert tile.startswith('<div class="tile ci running"') and "0/1 passed, 1 running, 0 failed" in tile
    assert re.findall(r'data-group="(\w+)"', row) == ["pending"] and floor.RUNNER_PENDING in row
    assert "1 running · 0 queued" in row
    assert 'class="fl-stalled"' not in row and _chips(row) == []


def test_a_running_job_awaiting_its_runner_is_running_not_stalled(pending: dict) -> None:
    _assert_running_not_stalled(_block(_work(render_pages(pending)[FLOOR_PAGE]), CI_ROW))
    assert floor.stalled(pending["ci_lane"], pending) == floor.Stalled([], "", [])


@needs_node
def test_the_script_keeps_a_job_awaiting_its_runner_running(tmp_path: Path, pending: dict) -> None:
    script = _block(_run_page(tmp_path / "page", pending, "floor", ["fl-work"])["html"]["fl-work"], CI_ROW)
    _assert_running_not_stalled(script)


LIMIT = "usage limit until 2026-11-17 03:00 UTC"
UNTRACKED_REASON = "no automatic usage probe"


def _account(entry: dict, account: str, **fields: object) -> dict:
    return {**copy.deepcopy(entry), "account": account, "label": None, **fields}


def _rooms(tmp_path: Path) -> dict:
    snapshot = _usage_world(tmp_path)
    claude, codex, cursor = snapshot["usage"]["accounts"]
    stale = {w: {**claude[w], "state": "stale"} for w in ("five_hour", "seven_day")}
    unread = {w: {**cursor[w]} for w in ("five_hour", "seven_day")}
    claude.update(label="Claude main", running=2, recent_placements=1)
    snapshot["usage"]["accounts"] = [
        claude, codex, cursor,
        _account(claude, "claude-lim", limit_label=LIMIT, running=1, recent_placements=3),
        _account(claude, "claude-stale", state="stale", **stale),
        _account(codex, "codex-none", state="no telemetry", age_seconds=None, **unread),
        _account(cursor, "cursor-untracked", state="not tracked", not_tracked=UNTRACKED_REASON, age_seconds=None),
    ]
    rows = [
        {"job": f"h{i}", "repo": "o/factory", "ticket_id": str(100 + i), "source": None, "pr": None,
         "action": "review", "recipient": "codex", "state": "done", "kind": "handoff", "age_seconds": 30 + i * 70}
        for i in range(8)
    ]
    rows[0].update(kind="bot_to_bot", recipient="grok")
    rows[2].update(state="failed", recipient="claude", source="#7", pr="9")
    snapshot["handoff_savings"]["recent"] = rows
    return snapshot


@pytest.fixture(scope="module")
def rooms(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return _rooms(tmp_path_factory.mktemp("rooms"))


def test_headroom_rows_are_the_usage_accounts(rooms: dict) -> None:
    found = floor.headroom_model(rooms)
    assert found == [
        floor.Room("claude", "Claude main", "head-claude-claude-default", "59%", "ok", 12,
                   "resets in 2h 05m · 2 running · 1 recent placement"),
        floor.Room("codex", "codex-default", "head-codex-codex-default", "90%", "neutral", 18,
                   "5-hour only · resets in 1h 00m · 0 running · 0 recent placements"),
        floor.Room("cursor", "cursor-default", "head-cursor-cursor-default", "unknown", "muted", 0,
                   "no reading · never read"),
        floor.Room("claude", "claude-lim", "head-claude-claude-lim", LIMIT, "bad", 0,
                   "resets in 2h 05m · 1 running · 3 recent placements"),
        floor.Room("claude", "claude-stale", "head-claude-claude-stale", "unknown", "muted", 0,
                   "no reading · read 1m 00s ago"),
        floor.Room("codex", "codex-none", "head-codex-codex-none", "unknown", "muted", 0,
                   "no telemetry · never read"),
        floor.Room("cursor", "cursor-untracked", "head-cursor-cursor-untracked", "unknown", "muted", 0,
                   f"not tracked: {UNTRACKED_REASON} · never read"),
    ]
    now = rooms["generated_at_epoch"]
    for room, entry in zip(found, rooms["usage"]["accounts"]):
        assert room.name == accounts._name(entry)
        if entry["state"] == "not tracked":
            continue
        view = accounts._view(entry, now)
        assert room.lit == view["lit"]
        assert (room.left, room.tone) == (
            (view["limit"], "bad") if view["limit"]
            else ("unknown", "muted") if view["pct"] is None else (f"{view['pct']}%", view["tone"]))
    panel = _section(_no_script(render_pages(rooms)[FLOOR_PAGE]), "fl-headroom")
    drawn = re.findall(r'<div class="fl-room"><span class="bot (\w+)">\1</span><span class="fl-hname">([^<]*)</span>'
                       r'<span class="fl-hmeter" aria-hidden="true"><canvas class="px"[^>]*data-px-key="([^"]*)"'
                       r'[^>]*></canvas></span><span class="fl-left (\w+)">([^<]*)</span>'
                       r'<span class="fl-hnote">([^<]*)</span></div>', panel)
    assert [tuple(unescape(cell) for cell in row) for row in drawn] == [
        (room.harness, room.name, room.key, room.tone, room.left, room.note) for room in found]


def test_headroom_without_accounts_says_so(empty: dict) -> None:
    assert floor.headroom_model(empty) == []
    assert '<p class="empty">no accounts</p>' in _section(render_pages(empty)[FLOOR_PAGE], "fl-headroom")


GH = re.compile(r'<span class="gh">.*?</span>')
LI = re.compile(r'<li><span class="bot [^"]*">([^<]*)</span>(?:<span class="ticket">|<a class="ticket" href="[^"]*">)'
                r'([^<]*)</(?:span|a)><span class="what">([^<]*)</span>((?:<span class="chip [^"]*">[^<]*</span>)*)'
                r'<span class="when">([^<]*)</span></li>')


def _feed(markup: str) -> list[tuple[str, ...]]:
    return LI.findall(GH.sub("", markup))


@pytest.mark.parametrize("case", [*CASES, "rooms"])
def test_the_tape_is_the_just_happened_list(request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    tape = _section(_no_script(render_pages(snapshot)[FLOOR_PAGE]), "fl-tape")
    rows = (snapshot.get("handoff_savings") or {}).get("recent", [])
    assert _feed(tape) == [
        (_e(row["recipient"]), _e(_ticket(row)), _e("done" if row["kind"] == "bot_to_bot" else row["action"]),
         ('<span class="chip wake">grok wake</span>' if row["kind"] == "bot_to_bot" else "")
         + ('<span class="chip bad">failed</span>' if row["state"] == "failed" else ""),
         f"{duration(row['age_seconds'])} ago")
        for row in rows[: floor.TAPE_ROWS]]
    assert len(_feed(tape)) == min(len(rows), floor.TAPE_ROWS) == tape.count("<li>")
    assert re.findall(r'<a class="ticket" href="([^"]*)"', tape) == [
        _e(ticket_page_href(row)) for row in rows[: floor.TAPE_ROWS]]
    assert "github.com" not in tape and 'href="tickets.html">full log →</a>' in tape
    assert ('<p class="empty">no finished jobs yet</p>' in tape) == (not rows)


def test_the_busy_tape_marks_wakes_and_failures(rooms: dict) -> None:
    feed = _feed(_section(render_pages(rooms)[FLOOR_PAGE], "fl-tape"))
    assert len(feed) == 6
    assert feed[0] == ("grok", "factory#100", "done", '<span class="chip wake">grok wake</span>', "30s ago")
    assert feed[2] == ("claude", "factory#7 (PR #9)", "review", '<span class="chip bad">failed</span>', "2m 50s ago")


@pytest.mark.parametrize("case", ["rooms", "seeded", "empty"])
def test_headroom_and_tape_name_only_snapshot_values(request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    page = _no_script(render_pages(snapshot)[FLOOR_PAGE])
    entries = snapshot["usage"]["accounts"]
    rows = (snapshot.get("handoff_savings") or {}).get("recent", [])[: floor.TAPE_ROWS]
    head, tape = _section(page, "fl-headroom"), _section(page, "fl-tape")
    assert re.findall(r'<span class="fl-hname">([^<]*)</span>', head) == [_e(accounts._name(e)) for e in entries]
    assert [bot for bot, *_ in _feed(tape)] == [row["recipient"] for row in rows]
    for text in (unescape(_text(head)), unescape(_text(tape))):
        assert not re.search(r"[\[\]]|\bn/a\b|\bNEW\b|—", text), text


@needs_node
@pytest.mark.parametrize("case", ["rooms", "seeded", "empty"])
def test_the_script_headroom_and_tape_are_the_server_s(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    page = _no_script(render_pages(snapshot)[FLOOR_PAGE])
    still = HARNESS.replace("let nowMs = 1800000003000;", f"let nowMs = {int(snapshot['generated_at_epoch'] * 1000)};")
    out = run_harness(tmp_path, still, render_static_assets(snapshot)["app.js"], snapshot, "floor",
                      ["fl-headroom", "fl-tape"], [])["html"]
    for ident in ("fl-headroom", "fl-tape"):
        section = _section(page, ident)
        assert out[ident] == section[section.index(">") + 1 : section.rindex("<")], ident


def test_headroom_and_tape_stack_in_the_side_column(seeded: dict) -> None:
    main = render_pages(seeded)[FLOOR_PAGE]
    side = main.index('<div class="fl-side"><section class="panel" id="fl-headroom"')
    assert main.index('id="fl-work"') < side < main.index('id="fl-tape"')


FLOOR_SAMPLES = ("factory#2125", "factory#2045", "PR #2131", "PR #2124", "PR #2127", "PR #2129", "4 of 9 passed",
                 "14 of 19 passed", "claude is fixing it now", "AUT-2287", "AUT-2545", "3d 23h", "4d 4h",
                 "All eleven are Aut0", "resets in 4d 19h", "no fresh reading", "38 open · 4 being worked",
                 "device never reached", "2 / 8 slots", "20 idle", "self-hosted pool unread", "12m 20s ago",
                 "5m 27s ago", "7m 03s ago", "1m 05s ago")


@pytest.mark.parametrize("case", ["seeded", "empty", "busy", "crowded", "noted", "rooms", "fourteen", "pending"])
def test_no_floor_sample_or_placeholder_is_rendered(request, case: str) -> None:
    page = render_pages(request.getfixturevalue(case))[FLOOR_PAGE]
    text = " ".join(unescape(_text(_no_script(page).split("</head>", 1)[1])).split())
    assert not re.search(r"\[[^\]]*\]", text), re.search(r"\[[^\]]*\]", text)
    assert not re.search(r"\bNEW\b", text)
    assert [sample for sample in FLOOR_SAMPLES if sample in text] == []


RAIL = re.compile(r'<span class="fl-rail(?: off)?">.*?</span></span>')


def _rails(work: str) -> dict[str, list[str]]:
    devices = work.split('<div class="fl-dev fl-ci"', 1)[0]
    parts = re.split(r'<div class="fl-dev(?: disabled)?" data-device="([^"]+)">', devices)[1:]
    return {name: RAIL.findall(chunk.split('<div class="fl-tgrid">', 1)[0]) for name, chunk in zip(parts[::2], parts[1::2])}


def _full(tmp_path: Path) -> dict:
    snapshot = _fourteen(tmp_path)
    snapshot["slots"]["devices"][0]["slot_max"] = 2
    return snapshot


def _disabled(tmp_path: Path) -> dict:
    snapshot = _fourteen(tmp_path)
    snapshot["slots"]["devices"][0]["enabled"] = False
    return snapshot


def _assert_disabled_rail(work: str) -> None:
    assert "<b>0</b> idle" in work
    assert "· 12 idle</span>" not in work and "idle slots" not in work
    [rail] = _rails(work)["pc"]
    assert rail.startswith('<span class="fl-rail off">')
    assert '<span class="fl-rail-n">· 12 off</span>' in rail
    assert 'aria-label="12 off slots"' in rail and rail.count("<i></i>") == 12


def test_a_disabled_device_s_rail_counts_its_slots_off(tmp_path: Path) -> None:
    _assert_disabled_rail(_work(render_pages(_disabled(tmp_path))[FLOOR_PAGE]))


@needs_node
def test_the_phone_rail_counts_each_idle_slot(tmp_path: Path) -> None:
    seen = {}
    for name, build in (("fourteen", _fourteen), ("down", _down), ("full", _full), ("disabled", _disabled)):
        snapshot = build(tmp_path / name)
        server = _work(render_pages(snapshot)[FLOOR_PAGE])
        script = _run_page(tmp_path / name / "page", snapshot, "floor", ["fl-work"])["html"]["fl-work"]
        assert _rails(script) == _rails(server), name
        seen[name] = _rails(server)["pc"]
    rail = seen["fourteen"][0]
    assert '<span class="fl-rail-n">· 12 idle</span>' in rail
    assert 'aria-label="12 idle slots"' in rail and rail.count("<i></i>") == 12
    assert seen["down"] == [] and seen["full"] == []
    _assert_disabled_rail(_run_page(tmp_path / "off", _disabled(tmp_path / "off"), "floor", ["fl-work"])["html"]["fl-work"])


PAUSED_LINE = ('<p class="fl-paused">Intake paused since 2027-01-15 07:00 UTC by maxharris1. '
               "Tickets in flight keep going.</p>")
QUEUED = "queued, applies within about 2 minutes"


def _intake(snapshot: dict, paused: bool) -> dict:
    snapshot = copy.deepcopy(snapshot)
    snapshot["intake"] = ({"paused": True, "since": NOW - 3600, "by": "maxharris1"} if paused
                          else {"paused": False, "since": None, "by": None})
    snapshot["settings"] = {"results": []}
    return snapshot


@pytest.fixture(scope="module")
def paused(seeded: dict) -> dict:
    return _intake(seeded, True)


@pytest.fixture(scope="module")
def open_(seeded: dict) -> dict:
    return _intake(seeded, False)


def _heading(work: str) -> str:
    return work.split('<div class="fl-dev', 1)[0]


def test_a_paused_snapshot_draws_who_paused_intake_and_since_when_across_working_now(paused: dict) -> None:
    work = _work(render_pages(paused)[FLOOR_PAGE])
    assert _heading(work).endswith("</h2>" + PAUSED_LINE)


def test_an_open_snapshot_draws_no_paused_line(open_: dict) -> None:
    assert "fl-paused" not in render_pages(open_)[FLOOR_PAGE]


@pytest.mark.parametrize("case", ["paused", "open_"])
def test_the_server_floor_never_draws_the_intake_button(request, case: str) -> None:
    page = _no_script(render_pages(request.getfixturevalue(case))[FLOOR_PAGE])
    assert "Pause intake" not in page and "Resume intake" not in page and "<button" not in _work(page)


def test_the_pause_changes_only_the_floor_page(open_: dict, paused: dict) -> None:
    before, after = render_pages(open_), render_pages(paused)
    assert [name for name in before if before[name] != after[name]] == [FLOOR_PAGE]
    assert render_static_assets(open_) == render_static_assets(paused)


@needs_node
@pytest.mark.parametrize("case", ["paused", "open_"])
def test_the_script_heading_and_paused_line_are_the_server_s_when_signed_out(tmp_path: Path, request,
                                                                              case: str) -> None:
    snapshot = request.getfixturevalue(case)
    script = _run_page(tmp_path, snapshot, "floor", ["fl-work"])["html"]["fl-work"]
    assert _heading(script) == _heading(_work(render_pages(snapshot)[FLOOR_PAGE]))


SIGNED_IN = {"signed_in": True, "login": "maxharris1", "csrf": "csrf-value"}


def _floor_harness(session: dict | None, replies: list[dict]) -> str:
    stubs = ""
    if session is not None:
        stubs += ("  if (url === '/api/session') return Promise.resolve({ok: true, status: 200, json: () =>\n"
                  f"    Promise.resolve({json.dumps(session)})}});\n")
    stubs += (f"  if (url === '/api/settings') {{ const r = {json.dumps(replies)}[posts++];\n"
              "    steps.push({post: url, method: opts.method, body: JSON.parse(opts.body),\n"
              "      csrf: opts.headers['X-Factory-CSRF']});\n"
              "    return Promise.resolve({ok: r.status < 300, status: r.status, json: () => Promise.resolve(r.body)}); }\n")
    marker = "  if (url !== 'status.json' || opts.cache !== 'no-store') throw new Error('bad fetch ' + url);"
    press = "    } else if (kind === 'press') {"
    snap = ("    } else if (kind === 'snap') {\n"
            "      await new Promise(resolve => realSetTimeout(resolve, 30));\n"
            "      steps.push({snap: arg, html: ids['fl-work'].children.map(c => c.html()).join('')});\n")
    harness = (POLL_HARNESS.replace(marker, stubs + marker)
               .replace("global.fetch = (url, opts) => {", "let posts = 0;\nglobal.fetch = (url, opts) => {", 1)
               .replace(press, snap + press))
    assert marker in harness and "kind === 'snap'" in harness
    return harness


def _run_floor(tmp_path: Path, snapshot: dict, actions: list, replies: list[dict] | None = None,
               session: dict | None = SIGNED_IN) -> dict:
    out = run_harness(tmp_path, _floor_harness(session, replies or []), render_static_assets(snapshot)["app.js"],
                      snapshot, "floor", ["fl-work"], [["snap", "start"], *actions])
    out["snaps"] = {step["snap"]: step["html"] for step in out["steps"] if "snap" in step}
    out["posts"] = [step for step in out["steps"] if "post" in step]
    return out


INTAKE = {"attr": {"data-intake": "toggle"}}
CONFIRM = {"attr": {"data-intake": "confirm"}}
CANCEL = {"attr": {"data-intake": "cancel"}}


def _button(html: str) -> str:
    found = re.findall(r'<button[^>]*data-intake="toggle"[^>]*>([^<]*)</button>', _heading(html))
    assert len(found) == 1, _heading(html)
    return found[0]


def _status(html: str) -> str | None:
    found = re.search(r'<span class="fl-intake-out[^"]*" role="status">([^<]*)</span>', html)
    return found and unescape(found.group(1))


def _results(snapshot: dict, **row: object) -> dict:
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 2
    later["settings"]["results"].append({"actor": "maxharris1", "requested_at": "2027-01-15T08:00:00Z",
                                         "applied_at": "2027-01-15T08:01:00Z", "device": None, "field": "paused",
                                         "target": "intake", "account": None, **row})
    return later


@needs_node
def test_a_signed_in_approver_sees_pause_intake_in_the_working_now_heading(tmp_path: Path, open_: dict) -> None:
    html = _run_floor(tmp_path, open_, [])["snaps"]["start"]
    heading = _heading(html)
    assert re.search(r'<span class="count">.*<b>\d+</b> queued<button[^>]*data-intake="toggle"', heading), heading
    assert _button(html) == "Pause intake"


@needs_node
def test_a_signed_out_viewer_sees_no_intake_button(tmp_path: Path, open_: dict) -> None:
    html = _run_floor(tmp_path, open_, [], session={"signed_in": False})["snaps"]["start"]
    assert "data-intake" not in html


@needs_node
def test_clicking_pause_intake_asks_first_and_cancel_sends_nothing(tmp_path: Path, open_: dict) -> None:
    out = _run_floor(tmp_path, open_, [["click", INTAKE], ["snap", "asked"], ["poll", open_], ["snap", "polled"],
                                       ["click", CANCEL], ["snap", "cancelled"]])
    assert out["posts"] == []
    for asked in (out["snaps"]["asked"], out["snaps"]["polled"]):
        assert "Pause intake? Tickets in flight keep going." in asked
        assert re.search(r'data-intake="confirm"[^>]*>Confirm pause</button>', asked)
        assert re.search(r'data-intake="cancel"[^>]*>Cancel</button>', asked)
    assert "data-intake=\"confirm\"" not in out["snaps"]["cancelled"]
    assert _button(out["snaps"]["cancelled"]) == "Pause intake"


@needs_node
def test_confirming_posts_the_intake_request_then_shows_queued_then_applied(tmp_path: Path, open_: dict,
                                                                             paused: dict) -> None:
    applied = _results(paused, id="req-1", previous=False, new=True, result="applied", error=None)
    out = _run_floor(tmp_path, open_, [["click", INTAKE], ["click", CONFIRM], ["snap", "queued"],
                                       ["poll", applied], ["snap", "applied"]],
                     replies=[{"status": 202, "body": {"id": "req-1"}}])
    assert out["posts"] == [{"post": "/api/settings", "method": "POST", "csrf": "csrf-value",
                             "body": {"target": "intake", "expect": False, "value": True}}]
    assert _status(out["snaps"]["queued"]) == QUEUED
    assert "data-intake=\"confirm\"" not in out["snaps"]["queued"]
    assert _status(out["snaps"]["applied"]) == "applied"
    assert _button(out["snaps"]["applied"]) == "Resume intake"


@needs_node
def test_a_refusal_shows_the_factory_s_reason(tmp_path: Path, open_: dict) -> None:
    refused = _results(open_, id="req-2", previous=True, new=True, result="refused", error="changed")
    out = _run_floor(tmp_path, open_, [["click", INTAKE], ["click", CONFIRM], ["snap", "queued"],
                                       ["poll", refused], ["snap", "refused"]],
                     replies=[{"status": 202, "body": {"id": "req-2"}}])
    assert _status(out["snaps"]["queued"]) == QUEUED
    assert _status(out["snaps"]["refused"]) == "refused: changed"


@needs_node
def test_a_queued_request_keeps_its_place_when_the_toggle_is_clicked_again(tmp_path: Path, open_: dict) -> None:
    refused = _results(open_, id="req-1", previous=True, new=True, result="refused", error="changed")
    out = _run_floor(tmp_path, open_, [["click", INTAKE], ["click", CONFIRM], ["snap", "queued"],
                                       ["click", INTAKE], ["snap", "again"], ["poll", refused], ["snap", "after"]],
                     replies=[{"status": 202, "body": {"id": "req-1"}}])
    assert len(out["posts"]) == 1
    assert re.search(r'<button[^>]*data-intake="toggle"[^>]*disabled', _heading(out["snaps"]["queued"]))
    assert _status(out["snaps"]["again"]) == QUEUED
    assert "data-intake=\"confirm\"" not in out["snaps"]["again"]
    assert _status(out["snaps"]["after"]) == "refused: changed"
    assert not re.search(r'<button[^>]*data-intake="toggle"[^>]*disabled', _heading(out["snaps"]["after"]))


@needs_node
@pytest.mark.parametrize(("status", "error"), [(403, "not-approver"), (409, "changed"), (404, "not-in-snapshot")])
def test_a_request_the_server_turns_away_shows_its_reason(tmp_path: Path, open_: dict, status: int,
                                                          error: str) -> None:
    out = _run_floor(tmp_path, open_, [["click", INTAKE], ["click", CONFIRM], ["snap", "after"]],
                     replies=[{"status": status, "body": {"error": error}}])
    assert len(out["posts"]) == 1
    assert _status(out["snaps"]["after"]) == f"refused: {error}"
    assert _button(out["snaps"]["after"]) == "Pause intake"


@needs_node
def test_while_paused_the_button_reads_resume_intake_and_confirming_resumes(tmp_path: Path, paused: dict,
                                                                             open_: dict) -> None:
    resumed = _results(open_, id="req-3", previous=True, new=False, result="applied", error=None)
    out = _run_floor(tmp_path, paused, [["click", INTAKE], ["snap", "asked"], ["click", CONFIRM],
                                        ["poll", resumed], ["snap", "resumed"]],
                     replies=[{"status": 202, "body": {"id": "req-3"}}])
    start = out["snaps"]["start"]
    assert _button(start) == "Resume intake"
    assert _heading(start).endswith(PAUSED_LINE)
    assert "Resume intake? New tickets start entering again." in out["snaps"]["asked"]
    assert re.search(r'data-intake="confirm"[^>]*>Confirm resume</button>', out["snaps"]["asked"])
    assert out["posts"][0]["body"] == {"target": "intake", "expect": True, "value": False}
    assert _button(out["snaps"]["resumed"]) == "Pause intake"
    assert "fl-paused" not in out["snaps"]["resumed"]
    assert _status(out["snaps"]["resumed"]) == "applied"


DRAWER_DOM = (
    "function matches(n, sel) { return sel.split(',').some(one => { const m = /^\\s*(\\w+)(?:\\[([\\w-]+)\\])?\\s*$/.exec(one);\n"
    "  return n.tagName === m[1] && (!m[2] || m[2] in n.attrs); }); }\n"
    "const folded = (n, kid) => n.tagName === 'details' && !n.open && kid.tagName !== 'summary';\n"
    "function stops(root) { const out = []; const walk = (n, off) => { off = off || n.hidden || n.inert;\n"
    "  if (!off && matches(n, 'button, a[href], input, textarea') && !n.disabled) out.push(n);\n"
    "  n.children.forEach(c => walk(c, off || folded(n, c))); };\n"
    "  walk(root, false); return out; }\n"
    "function rendered(n) { for (; n.parentNode; n = n.parentNode) if (n.hidden || folded(n.parentNode, n)) return false;\n"
    "  return true; }\n"
    "function all(root, sel) { return root.children.flatMap(c => (matches(c, sel) ? [c] : []).concat(all(c, sel))); }\n"
    "class Node {"
)
SCROLL_DOM = (
    "Object.defineProperties(Node.prototype, {clientHeight: {get() { return 100; }},\n"
    "  scrollHeight: {get() { return Math.max(100, 20 * all(this, 'li').length); }},\n"
    "  scrollTop: {get() { return this._top || 0; },\n"
    "    set(v) { this._top = Math.max(0, Math.min(v, this.scrollHeight - this.clientHeight)); }}});\n"
    "const focusAny = Node.prototype.focus;\n"
    "Node.prototype.focus = function () { const sd = ids['session-drawer'];\n"
    "  if (!sd || !sd.contains(this) || rendered(this)) focusAny.call(this); };\n"
    "function esc(v) {"
)


FIRE = ("function fire(target, type, extra) {\n"
        "  const ev = Object.assign({type, target, button: 0, defaultPrevented: false,\n"
        "    preventDefault() { this.defaultPrevented = true; }, stopPropagation() {}}, extra || {});\n"
        "  for (let n = target; n; n = n.parentNode) (n.listeners[type] || []).forEach(fn => fn.call(n, ev));\n"
        "  (docListeners[type] || []).forEach(fn => fn(ev));\n"
        "  return ev;\n"
        "}\n")


EVENT_SOURCE = (
    "const sources = [];\n"
    "global.EventSource = class {\n"
    "  constructor(url) { this.url = url; this.readyState = 0; this.listeners = {}; sources.push(this);\n"
    "    steps.push({stream: 'open', url}); }\n"
    "  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }\n"
    "  close() { this.readyState = 2; steps.push({stream: 'close', url: this.url}); }\n"
    "  emit(type, ev) { ev = Object.assign({type, target: this}, ev);\n"
    "    if (this['on' + type]) this['on' + type](ev); (this.listeners[type] || []).forEach(fn => fn(ev)); }\n"
    "};\n"
    "Object.assign(global.EventSource, {CONNECTING: 0, OPEN: 1, CLOSED: 2});\n"
    "const source = at => { const src = sources[at < 0 ? sources.length + at : at];\n"
    "  if (!src) throw new Error('no EventSource at ' + at); return src; };"
)


STEER_STUBS = (
    "  if (url === '/api/session') { const a = sessionAnswers[Math.min(sessionFetches, sessionAnswers.length - 1)];\n"
    "    sessionFetches += 1; steps.push({session: url});\n"
    "    return a === null ? Promise.resolve({ok: false, status: 404, json: () => Promise.resolve({})})\n"
    "      : Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(a)}); }\n"
    "  if (url in authReplies) { steps.push({auth: url});\n"
    "    return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(authReplies[url])}); }\n"
    "  if (/^\\/api\\/jobs\\/[^/]+\\/steer$/.test(url)) {\n"
    "    steps.push({post: url, method: opts.method, body: JSON.parse(opts.body), csrf: opts.headers['X-Factory-CSRF']});\n"
    "    const r = steerReplies.shift() || {status: 202, body: {status: 'queued', op: 'nudge', pinned: false}};\n"
    "    return r.network ? Promise.reject(new Error('offline'))\n"
    "      : Promise.resolve({ok: r.status < 300, status: r.status, json: () => Promise.resolve(r.body)}); }\n"
)
SIGNIN_REPLIES = {"/api/signin": {"user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device",
                                  "interval": 5},
                  "/api/signin/poll": {"state": "signed-in", "login": "maxharris1", "csrf": "csrf-value"},
                  "/api/signout": {}}


def _drawer_harness(session: dict | list | None, replies: list[dict], root: str = "fl-work",
                    steer_replies: list[dict] | None = None) -> str:
    sessions = session if isinstance(session, list) else [session]
    stubs = (f"const sessionAnswers = {json.dumps(sessions)}, authReplies = {json.dumps(SIGNIN_REPLIES)};\n"
             f"const steerReplies = {json.dumps(steer_replies or [])};\nlet sessionFetches = 0;\n")
    snap = "      steps.push({snap: arg, html: ids['fl-work'].children.map(c => c.html()).join('')});\n"
    drawer = ("      const sd = ids['session-drawer'], head = sd && find(sd, n => n.className === 'sd-head');\n"
              "      const panel = sd && find(sd, n => n.className === 'sd-panel');\n"
              "      const sdBody = sd && find(sd, n => n.className === 'sd-body');\n"
              "      const bar = sd && find(sd, n => n.className === 'sd-steer');\n"
              "      const field = cls => find(bar, n => n.classList.contains(cls));\n"
              "      const pin = bar && find(field('sd-steer-pin'), n => n.tagName === 'input');\n"
              "      const badge = sd && find(sd, n => n.classList.contains('sd-badge') && !n.hidden);\n"
              "      const items = sdBody ? all(sdBody, 'li').filter(n => 'data-seq' in n.attrs) : [];\n"
              "      const part = (n, cls) => { const c = find(n, x => x.classList.contains(cls)); return c ? c.textContent : null; };\n"
              "      const section = cls => { const d = sdBody && find(sdBody, n => n.classList.contains(cls));\n"
              "        return d && !d.hidden ? {open: !!d.open, summary: part(d, 'sd-sum'),\n"
              "          rows: all(d, 'li').map(n => [n.className, n.textContent])} : null; };\n"
              "      steps.push({drawer: arg, hidden: sd ? !!sd.hidden : null, head: head ? head.textContent : null,\n"
              "        body: sdBody ? sdBody.textContent : null, badge: badge ? badge.textContent : null,\n"
              "        frames: items.map(n => Number(n.attrs['data-seq'])),\n"
              "        transcript: items.map(n => { const d = find(n, c => c.tagName === 'details');\n"
              "          return {seq: Number(n.attrs['data-seq']), cls: n.className, text: n.textContent, open: d ? !!d.open : null,\n"
              "            status: part(n, 'sd-status'), dur: part(n, 'sd-dur'), preview: part(n, 'sd-preview'),\n"
              "            actor: part(n, 'sd-steer-actor'), op: part(n, 'sd-steer-op'), said: part(n, 'sd-steer-text'),\n"
              "            chips: all(n, 'span').filter(c => c.classList.contains('chip')).map(c => [c.className, c.textContent])}; }),\n"
              "        plan: section('sd-plan'), agents: section('sd-agents'),\n"
              "        cloud: (a => a && !a.hidden && !a.parentNode.hidden ? {href: a.attrs.href, target: a.attrs.target,\n"
              "          rel: a.attrs.rel, text: a.textContent} : null)(sd && find(sd, n => n.classList.contains('sd-cloud-link'))),\n"
              "        evidence: (d => d && !d.hidden && !d.parentNode.hidden ? {summary: part(d, 'sd-sum'), rebuilt: (k => { const was = !!(k && k.sdSeen); if (k) k.sdSeen = true; return !was; })(d.children[0]),\n"
              "          imgs: all(d, 'img').map(n => n.attrs.src), videos: all(d, 'video').map(n => n.attrs.src)} : null)\n"
              "          (sd && find(sd, n => n.classList.contains('sd-evidence'))),\n"
              "        browser: (d => { if (!d) return null;\n"
              "          const img = find(d, n => n.tagName === 'img');\n"
              "          const mode = find(d, n => n.classList.contains('sd-browser-mode'));\n"
              "          const scrub = find(d, n => n.classList.contains('sd-browser-scrub'));\n"
              "          const prev = find(d, n => n.classList.contains('sd-browser-prev'));\n"
              "          const next = find(d, n => n.classList.contains('sd-browser-next'));\n"
              "          const ctl = find(d, n => n.classList.contains('sd-browser-timeline'));\n"
              "          const ticks = all(d, 'span').filter(n => n.classList.contains('sd-browser-tick')).map(t => ({\n"
              "            index: Number(t.attrs['data-index']), kind: t.attrs['data-kind'] || null, left: t.style.left,\n"
              "            title: t.title}));\n"
              "          return {hidden: !!d.hidden, open: !!d.open, summary: part(d, 'sd-sum'),\n"
              "            src: img ? img.attrs.src : null, img: img ? !img.hidden : null,\n"
              "            url: part(d, 'sd-browser-url'), action: part(d, 'sd-browser-action'),\n"
              "            ts: part(d, 'sd-browser-ts'), mode: mode.textContent, pressed: mode.attrs['aria-pressed'],\n"
              "            expired: !find(d, n => n.classList.contains('sd-browser-expired')).hidden,\n"
              "            timeline: ctl ? !ctl.hidden : false, min: scrub ? scrub.attrs.min : null,\n"
              "            max: scrub ? scrub.attrs.max : null, value: scrub ? scrub.value : null,\n"
              "            scrubDisabled: scrub ? !!scrub.disabled : null, prevDisabled: prev ? !!prev.disabled : null,\n"
              "            nextDisabled: next ? !!next.disabled : null, ticks}; })\n"
              "          (sdBody && find(sdBody, n => n.classList.contains('sd-browser'))),\n"
              "        scroll: sdBody ? {top: sdBody.scrollTop, max: sdBody.scrollHeight - sdBody.clientHeight} : null,\n"
              "        jump: !!(sd && find(sd, n => n.tagName === 'button' && n.textContent === 'Jump to live' && !n.hidden)),\n"
              "        signin: !!(sdBody && find(sdBody, n => n.tagName === 'button' && n.textContent === 'Sign in with GitHub')),\n"
              "        steer: bar ? {hidden: !!bar.hidden, value: field('sd-steer-input').value,\n"
              "          out: field('sd-steer-out').textContent, tone: field('sd-steer-out').className,\n"
              "          disabled: !!field('sd-steer-send').disabled, toggle: field('sd-steer-toggle').textContent,\n"
              "          op: field('sd-steer-toggle').attrs['data-op'], pressed: field('sd-steer-toggle').attrs['aria-pressed'],\n"
              "          stop: !field('sd-steer-stop').hidden, confirm: !field('sd-steer-confirm').hidden,\n"
              "          cancel: !field('sd-steer-cancel').hidden, role: !field('sd-steer-role').hidden,\n"
              "          pin: {checked: !!pin.checked, disabled: !!pin.disabled},\n"
              "          link: (a => a ? a.attrs.href : null)(find(field('sd-steer-out'), n => n.tagName === 'a'))} : null,\n"
              "        view: sd ? find(sd, n => n.className === 'sd-jump').parentNode.className : null,\n"
              "        mounted: body.children.filter(c => c.attrs.id === 'session-drawer').length,\n"
              "        outside: stops(body).filter(n => !(panel && panel.contains(n))).map(n => n.className),\n"
              "        focus: focusedNode && {cls: focusedNode.className, job: focusedNode.attrs['data-drawer-job'] || null,\n"
              "          connected: focusedNode.isConnected}});\n")
    query = ("global.document.querySelector = (sel) => { const m = /^\\[([\\w-]+)=\"([^\"]*)\"\\]$/.exec(sel);\n"
             "  return m ? find(body, n => n.attrs[m[1]] === m[2]) : null; };\nconst steps = [];\n"
             "if (ids['mc-tk-open'] && !ids['mc-tk-body']) {\n"
             "  const n = new Node('div'); n.attrs.id = 'mc-tk-body'; ids['mc-tk-body'] = n; ids['mc-tk-open'].appendChild(n);\n"
             "}\n"
             "const heldStatus = [];\nconst imgs = [], createNode = global.document.createElement;\n"
             "global.document.createElement = tag => { const n = createNode(tag);\n"
             "  if (tag === 'img') imgs.push(n); return n; };\n"
             "const holdStatus = JSON.parse(actionsText).some(([kind]) => kind === 'release');\n"
             + EVENT_SOURCE)
    events = ("const winCapture = {};\n"
              "global.addEventListener = (type, fn, capture) => {\n"
              "  if (capture) (winCapture[type] = winCapture[type] || []).push(fn); };\n"
              "function fire(target, type, extra) { let stopped = false;\n"
              "  const ev = Object.assign({type, target, button: 0, defaultPrevented: false,\n"
              "    preventDefault() { this.defaultPrevented = true; }, stopPropagation() { stopped = true; }}, extra || {});\n"
              "  (winCapture[type] || []).forEach(fn => { if (!stopped) fn(ev); });\n"
              "  for (let n = target; n && !stopped; n = n.parentNode) (n.listeners[type] || []).forEach(fn => fn.call(n, ev));\n"
              "  if (!stopped) (docListeners[type] || []).forEach(fn => fn(ev));\n"
              "  return ev;\n"
              "}\n"
              "Node.prototype.click = function () { steps.push({navigated: this.attrs.href || this.attrs.id}); };\n")
    actions = ("    } else if (kind === 'check') {\n"
               "      const box = find(pick(arg), n => n.tagName === 'input');\n"
               "      if (!box.disabled) { box.checked = !box.checked; fire(box, 'change'); }\n"
               "    } else if (kind === 'keyon') {\n"
               "      fire(arg[0] === 'body' ? body : focusedNode, 'keydown', {key: arg[1]});\n"
               "    } else if (kind === 'fold') {\n"
               "      find(body, n => n.classList.contains(arg[0])).open = arg[1];\n"
               "    } else if (kind === 'tab') {\n"
               "      steps.push({tab: arg, prevented: fire(focusedNode, 'keydown', {key: 'Tab', shiftKey: arg}).defaultPrevented});\n"
               "    } else if (kind === 'seed') {\n"
               "      const b = ids['fl-work'].appendChild(new Node('button'));\n"
               "      Object.entries(arg).forEach(([k, v]) => b.setAttribute(k, v));\n"
               "    } else if (kind === 'frame') {\n"
               "      const src = source(arg[0]); src.readyState = 1;\n"
               "      src.emit('message', {data: JSON.stringify(arg[1]), lastEventId: String(arg[1].seq)});\n"
               "    } else if (kind === 'img') {\n"
               "      const img = imgs[arg[1] < 0 ? imgs.length + arg[1] : arg[1]];\n"
               "      if (!img) throw new Error('no img at ' + arg[1]); fire(img, arg[0]);\n"
               "    } else if (kind === 'slide') {\n"
               "      const s = find(ids['session-drawer'], n => n.classList.contains('sd-browser-scrub'));\n"
               "      if (!s) throw new Error('no browser slider');\n"
               "      if (!s.disabled) { s.value = String(arg); fire(s, 'input'); }\n"
               "    } else if (kind === 'end') {\n"
               "      source(arg).emit('end', {data: ''});\n"
               "    } else if (kind === 'error') {\n"
               "      const src = source(arg[0]); src.readyState = arg[1]; src.emit('error', {});\n"
               "    } else if (kind === 'scroll') {\n"
               "      const b = find(ids['session-drawer'], n => n.className === 'sd-body'); b.scrollTop = arg; fire(b, 'scroll');\n"
               "    } else if (kind === 'tap') {\n"
               "      const b = find(body, n => n.tagName === 'button' && n.textContent === arg);\n"
               "      if (!b) throw new Error('nothing to tap: ' + arg); fire(b, 'click');\n"
               "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
               "    } else if (kind === 'timers') {\n"
               "      timers.splice(0).forEach(fn => fn());\n"
               "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
               "    } else if (kind === 'release') {\n"
               "      heldStatus.splice(0).forEach(fn => fn());\n"
               "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
               "    } else if (kind === 'key') {")
    reply = "return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(status)}); };"
    held = ("const res = {ok: true, status: 200, json: () => Promise.resolve(status)};\n"
            "  return holdStatus && fetches === 1 ? new Promise(resolve => heldStatus.push(() => resolve(res)))\n"
            "    : Promise.resolve(res); };")
    harness = (_floor_harness(None, replies).replace(snap, snap + drawer).replace("const steps = [];", query, 1)
               .replace("let posts = 0;\n", "let posts = 0;\n" + stubs, 1)
               .replace("  if (url === '/api/settings')", STEER_STUBS + "  if (url === '/api/settings')", 1)
               .replace("if (ms === 1500) polls.push(fn); return 0;",
                        "if (ms === 1500) polls.push(fn); else timers.push(fn); return 0;", 1)
               .replace("const polls = [];", "const polls = [], timers = [];", 1)
               .replace("class Node {", DRAWER_DOM, 1).replace("function esc(v) {", SCROLL_DOM, 1)
               .replace("    } else if (kind === 'key') {", actions, 1)
               .replace(FIRE, events, 1)
               .replace(reply, held, 1)
               .replace("  closest(tag) { let n = this; while (n && n.tagName !== tag) n = n.parentNode; return n || null; }",
                        "  closest(sel) { let n = this; while (n && !matches(n, sel)) n = n.parentNode; return n || null; }\n"
                        "  querySelectorAll(sel) { return all(this, sel); }", 1)
               .replace("global.location = {hash, ", "global.location = {hash, search: query, ", 1)
               .replace("const replaced = [];", "const replaced = [], query = hash.startsWith('?') ? hash : '';", 1)
               .replace("ids['fl-work']", f"ids[{json.dumps(root)}]"))
    for needle in ("sessionAnswers[", "steerReplies.shift", "timers.push(fn)", "polls = [], timers", "kind === 'tap'",
                   "steer: bar", "search: query", "query = hash", f"ids[{json.dumps(root)}]", "drawer: arg", "querySelector =", "function matches", "kind === 'tab'", "kind === 'fold'", "heldStatus.push",
                   "closest(sel)", "winCapture[type] || []", "stopped = true", "global.EventSource",
                   "kind === 'frame'", "kind === 'scroll'", "kind === 'img'", "kind === 'slide'", "scrollHeight: {get"):
        assert needle in harness, needle
    return harness


def _run_drawer(tmp_path: Path, snapshot: dict, actions: list, session: dict | list | None = SIGNED_IN,
                page: str = "floor", root: str = "fl-work", hash_: str = "",
                steer_replies: list[dict] | None = None) -> dict:
    tickets = "null" if page == "floor" else tickets_json(snapshot)
    buttons = []
    if page in {"floor", "story", "tickets"}:
        jobs = {step[1]["attr"]["data-drawer-job"] for step in actions
                if step[0] == "click" and "data-drawer-job" in step[1].get("attr", {})}
        buttons = [["seed", {"class": "sd-opener", "data-drawer-job": job}] for job in sorted(jobs)]
    steps = [*buttons, ["snap", "start"]]
    for action in actions:
        steps.append(action)
        if action[0] == "poll" and page != "story":
            steps.extend(buttons)
    out = run_harness(tmp_path, _drawer_harness(session, [], root, steer_replies),
                      render_static_assets(snapshot)["app.js"],
                      snapshot, page, [root, "mc-find"], steps, hash_, tickets)
    return {step["drawer"]: step for step in out["steps"] if "drawer" in step} | {
        "tabs": [step["prevented"] for step in out["steps"] if "tab" in step],
        "navigated": [step["navigated"] for step in out["steps"] if "navigated" in step],
        "posts": [step for step in out["steps"] if "post" in step],
        "sessions": sum("session" in step for step in out["steps"]),
        "streams": [(step["stream"], step["url"]) for step in out["steps"] if "stream" in step]}


OPEN_A = ["click", {"attr": {"data-drawer-job": JOB_A}}]
BACK_ON_A = {"cls": "sd-opener", "job": JOB_A, "connected": True}


@needs_node
def test_the_drawer_opens_once_on_the_body_with_the_job_header(tmp_path: Path, live: dict) -> None:
    snap = _run_drawer(tmp_path, live, [OPEN_A, ["snap", "open"]])
    assert snap["start"]["mounted"] == 0
    opened = snap["open"]
    assert opened["hidden"] is False and opened["mounted"] == 1
    for text in (f"job {JOB_A[:8]}", "claude", "claude-opus-5-5", "tests failing"):
        assert text in opened["head"], opened["head"]
    assert opened["focus"] == {"cls": "sd-close", "job": None, "connected": True}


@needs_node
@pytest.mark.parametrize("close", [["key", "Escape"], ["click", {"cls": "sd-backdrop"}], ["click", {"cls": "sd-close"}]],
                         ids=["escape", "backdrop", "close-button"])
def test_closing_hides_the_drawer_and_returns_focus_to_the_opener(tmp_path: Path, live: dict, close: list) -> None:
    closed = _run_drawer(tmp_path, live, [OPEN_A, close, ["snap", "closed"]])["closed"]
    assert closed["hidden"] is True and closed["mounted"] == 1
    assert closed["focus"] == BACK_ON_A


@needs_node
def test_the_drawer_survives_a_poll_and_focus_returns_to_the_new_opener(tmp_path: Path, live: dict) -> None:
    later = copy.deepcopy(live)
    later["generated_at_epoch"] += 2
    later["running"][0]["telemetry"] = {"attention": {"tests_failing": True, "looping": True}}
    snap = _run_drawer(tmp_path, live, [OPEN_A, ["poll", later], ["snap", "polled"], ["key", "Escape"],
                                        ["snap", "closed"], OPEN_A, ["snap", "reopened"]])
    polled = snap["polled"]
    assert polled["hidden"] is False and polled["mounted"] == 1 and "looping" in polled["head"]
    assert snap["closed"]["hidden"] is True and snap["closed"]["focus"] == BACK_ON_A
    assert snap["reopened"]["hidden"] is False and snap["reopened"]["mounted"] == 1


@needs_node
def test_the_drawer_opens_before_the_first_status_reply(tmp_path: Path, live: dict) -> None:
    snap = _run_drawer(tmp_path, live, [OPEN_A, ["snap", "held"], ["release"], ["snap", "replied"]])
    held = snap["held"]
    assert held["hidden"] is False and held["head"] == f"job {JOB_A[:8]}"
    assert held["focus"] == {"cls": "sd-close", "job": None, "connected": True}
    assert snap["replied"]["hidden"] is False and "tests failing" in snap["replied"]["head"]


@needs_node
def test_the_open_drawer_keeps_keyboard_focus_inside_it(tmp_path: Path, live: dict) -> None:
    snap = _run_drawer(tmp_path, live, [OPEN_A, ["snap", "open"], ["tab", True], ["snap", "back"], ["tab", False],
                                        ["snap", "on"], ["key", "Escape"], ["snap", "closed"]])
    assert "sd-opener" in snap["start"]["outside"]
    assert snap["open"]["outside"] == []
    assert snap["tabs"] == [True, True]
    for name in ("back", "on"):
        assert snap[name]["hidden"] is False and snap[name]["focus"]["cls"] == "sd-close", name
    assert snap["closed"]["outside"] == snap["start"]["outside"] and snap["closed"]["focus"] == BACK_ON_A


@needs_node
@pytest.mark.parametrize("target", ["focus", "body"])
def test_the_open_drawer_keeps_background_shortcuts_from_firing(tmp_path: Path, live: dict, target: str) -> None:
    snap = _run_drawer(tmp_path, live, [OPEN_A, ["keyon", [target, "/"]], ["snap", "open"], ["key", "Escape"],
                                        ["keyon", ["body", "/"]], ["snap", "closed"]])
    assert snap["open"]["hidden"] is False and snap["open"]["focus"]["cls"] == "sd-close"
    assert snap["closed"]["hidden"] is True
    assert snap["navigated"] == ["mc-find"]


def test_the_drawer_ships_in_the_bundle_without_html_sinks(seeded: dict) -> None:
    assets = render_static_assets(seeded)
    script, css = read_asset("js/session_drawer.js"), read_asset("css/session_drawer.css")
    assert script in assets["app.js"] and css in assets["app.css"]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in script, sink


NO_STREAM = "No live transcript recorded for this run"
OPEN_B = ["click", {"attr": {"data-drawer-job": JOB_B}}]
STREAM_A, STREAM_B = f"/api/jobs/{JOB_A}/stream", f"/api/jobs/{JOB_B}/stream"
END = ["end", -1]


def _frame(seq: int, kind: str = "assistant", at: int = -1, **fields) -> list:
    record = {"seq": seq, "ts": 1800000000.0 + seq, "kind": kind}
    return ["frame", [at, record | ({"text": f"line {seq}"} if kind == "assistant" else {}) | fields]]


@pytest.fixture
def streaming(live: dict) -> dict:
    for row in live["running"][:2]:
        row["telemetry"] = dict(row.get("telemetry") or {}, has_stream=True)
    return live


@needs_node
@pytest.mark.parametrize("session", [None, {"signed_in": False}], ids=["auth-off", "signed-out"])
def test_a_viewer_who_is_not_signed_in_sees_a_read_only_notice_and_no_stream_opens(
        tmp_path: Path, streaming: dict, session: dict | None) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, ["snap", "open"]], session=session)
    opened = snap["open"]
    assert opened["hidden"] is False and "read-only" in opened["body"].lower(), opened["body"]
    assert opened["badge"] is None and opened["frames"] == []
    assert opened["signin"] is (session is not None)
    assert snap["streams"] == []


@needs_node
@pytest.mark.parametrize("telemetry", [{"attention": {}}, {"has_stream": False}, None],
                         ids=["absent", "false", "no-telemetry"])
def test_a_run_without_a_stream_says_so_and_opens_no_stream(tmp_path: Path, live: dict,
                                                            telemetry: dict | None) -> None:
    live["running"][0]["telemetry"] = telemetry
    snap = _run_drawer(tmp_path, live, [OPEN_A, ["snap", "open"]])
    assert snap["open"]["body"] == NO_STREAM and snap["open"]["badge"] is None
    assert snap["streams"] == []


@needs_node
def test_a_streaming_run_opens_its_stream_with_a_live_badge_that_survives_a_poll(tmp_path: Path,
                                                                                 streaming: dict) -> None:
    later = copy.deepcopy(streaming)
    later["generated_at_epoch"] += 2
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, _frame(1, "assistant"), ["snap", "open"], ["poll", later],
                                             ["snap", "polled"]])
    assert snap["streams"] == [("open", STREAM_A)]
    for name in ("open", "polled"):
        assert snap[name]["badge"] == "LIVE" and snap[name]["frames"] == [1], name
    assert "LIVE" in snap["polled"]["head"] and "tests failing" in snap["polled"]["head"]


@needs_node
def test_a_paused_run_shows_one_paused_badge_in_the_drawer_head_until_it_resumes(tmp_path: Path,
                                                                                 streaming: dict) -> None:
    streaming["running"][0]["telemetry"]["attention"] = {"paused": True, "looping": True}
    later = copy.deepcopy(streaming)
    later["generated_at_epoch"] += 2
    later["running"][0]["telemetry"]["attention"]["paused"] = False
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, _frame(1), ["snap", "paused"], ["poll", later],
                                             ["snap", "resumed"]])
    paused, resumed = snap["paused"], snap["resumed"]
    assert "PAUSED" in paused["head"] and "looping" in paused["head"] and "paused" not in paused["head"]
    assert paused["badge"] == "LIVE"
    assert "PAUSED" not in resumed["head"] and "looping" in resumed["head"] and resumed["badge"] == "LIVE"


@needs_node
@pytest.mark.parametrize("close", [["key", "Escape"], ["click", {"cls": "sd-close"}]], ids=["escape", "close-button"])
def test_closing_the_drawer_closes_its_stream(tmp_path: Path, streaming: dict, close: list) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, close, _frame(1), ["snap", "closed"], OPEN_A])
    assert snap["streams"] == [("open", STREAM_A), ("close", STREAM_A), ("open", STREAM_A)]
    assert snap["closed"]["hidden"] is True


@needs_node
def test_switching_jobs_closes_the_old_stream_and_opens_the_new_one(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, _frame(1), OPEN_B, _frame(5, at=0), _frame(2),
                                             ["snap", "switched"], ["key", "Escape"], ["snap", "closed"]])
    assert snap["streams"] == [("open", STREAM_A), ("close", STREAM_A), ("open", STREAM_B), ("close", STREAM_B)]
    switched = snap["switched"]
    assert switched["hidden"] is False and f"job {JOB_B[:8]}" in switched["head"]
    assert switched["badge"] == "LIVE" and switched["frames"] == [2]
    assert snap["closed"]["hidden"] is True and snap["closed"]["outside"] == snap["start"]["outside"]


@needs_node
def test_the_end_event_closes_the_stream_and_turns_live_into_replay(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, _frame(1), ["snap", "live"], END, _frame(2, at=0),
                                             ["snap", "ended"], ["key", "Escape"]])
    assert snap["live"]["badge"] == "LIVE"
    assert snap["ended"]["badge"] == "REPLAY" and snap["ended"]["frames"] == [1]
    assert snap["streams"] == [("open", STREAM_A), ("close", STREAM_A)]


@needs_node
def test_a_stream_that_fails_before_its_first_frame_shows_no_transcript(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, ["error", [-1, 2]], ["snap", "failed"]])
    assert snap["failed"]["body"] == NO_STREAM and snap["failed"]["badge"] is None
    assert [url for kind, url in snap["streams"] if kind == "open"] == [STREAM_A]


@needs_node
def test_a_reconnect_keeps_the_stream_and_renders_each_seq_once(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, _frame(1), _frame(2), ["error", [-1, 0]], _frame(2), _frame(1),
                                             _frame(3), ["snap", "resumed"], ["error", [-1, 2]], ["snap", "dropped"]])
    assert snap["resumed"]["badge"] == "LIVE" and snap["resumed"]["frames"] == [1, 2, 3]
    assert snap["streams"][0] == ("open", STREAM_A) and ("open", STREAM_A) not in snap["streams"][1:]
    assert snap["dropped"]["frames"] == [1, 2, 3] and NO_STREAM not in snap["dropped"]["body"]


def _transcript(tmp_path: Path, streaming: dict, frames: list) -> dict:
    return _run_drawer(tmp_path, streaming, [OPEN_A, *frames, ["snap", "seen"]])["seen"]


@needs_node
def test_assistant_narration_renders_in_order_with_its_text(tmp_path: Path, streaming: dict) -> None:
    seen = _transcript(tmp_path, streaming, [_frame(1), _frame(2, text="two\nlines")])
    assert [(row["seq"], row["text"]) for row in seen["transcript"]] == [(1, "line 1"), (2, "two\nlines")]
    assert all("sd-say" in row["cls"].split() for row in seen["transcript"])
    assert seen["plan"] is None and seen["agents"] is None


@needs_node
def test_a_tool_call_pairs_into_one_collapsed_card_with_status_duration_and_preview(tmp_path: Path,
                                                                                    streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [
        OPEN_A, _frame(1, "tool_start", title="pytest", status="running"), ["snap", "running"],
        _frame(2, "tool_end", ts=1800000003.4, title="pytest", status="ok", output_preview="3 passed"),
        ["snap", "done"]])
    running, done = snap["running"]["transcript"], snap["done"]["transcript"]
    assert [(r["seq"], r["status"], r["dur"]) for r in running] == [(1, "running", "")]
    assert len(done) == 1
    card = done[0]
    assert card["seq"] == 1 and "sd-tool" in card["cls"].split() and "pytest" in card["text"]
    assert (card["status"], card["dur"], card["preview"], card["open"]) == ("ok", "2.4s", "3 passed", False)


@needs_node
def test_two_calls_of_one_tool_pair_first_in_first_out(tmp_path: Path, streaming: dict) -> None:
    seen = _transcript(tmp_path, streaming, [
        _frame(1, "tool_start", title="bash", status="running"),
        _frame(2, "tool_start", title="bash", status="running"),
        _frame(3, "tool_end", ts=1800000004.0, title="bash", status="ok", output_preview="first"),
        _frame(4, "tool_end", ts=1800000034.0, title="bash", status="error", output_preview="second")])
    assert [(r["seq"], r["status"], r["dur"], r["preview"]) for r in seen["transcript"]] == [
        (1, "ok", "3.0s", "first"), (2, "error", "32s", "second")]


@needs_node
def test_a_failed_tool_and_an_error_record_read_as_errors(tmp_path: Path, streaming: dict) -> None:
    seen = _transcript(tmp_path, streaming, [
        _frame(1, "tool_start", title="deploy", status="running"),
        _frame(2, "tool_end", title="deploy", status="error", output_preview="boom"),
        _frame(3, "error", title="runner crashed", status="error")])
    tool, error = seen["transcript"]
    assert "sd-tool-error" in tool["cls"].split() and tool["status"] == "error"
    assert (tool["dur"], tool["preview"], tool["open"]) == ("1.0s", "boom", False)
    assert "sd-error" in error["cls"].split() and error["text"] == "runner crashed"


@needs_node
def test_a_tool_end_with_no_start_adds_no_card(tmp_path: Path, streaming: dict) -> None:
    seen = _transcript(tmp_path, streaming, [
        _frame(1, "tool_end", title="deploy", status="error", output_preview="boom"), _frame(2)])
    assert seen["frames"] == [2]


@needs_node
def test_overlapping_calls_of_one_tool_pair_by_call_id(tmp_path: Path, streaming: dict) -> None:
    seen = _transcript(tmp_path, streaming, [
        _frame(1, "tool_start", title="command", status="running", call_id="a"),
        _frame(2, "tool_start", title="command", status="running", call_id="b"),
        _frame(3, "tool_end", title="command", status="error", output_preview="b failed", call_id="b"),
        _frame(4, "tool_end", ts=1800000011.0, title="command", status="ok", output_preview="a done", call_id="a")])
    assert [(r["seq"], r["status"], r["dur"], r["preview"]) for r in seen["transcript"]] == [
        (1, "ok", "10s", "a done"), (2, "error", "1.0s", "b failed")]


@needs_node
def test_the_end_event_marks_a_still_open_tool_card_interrupted(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [
        OPEN_A, _frame(1, "tool_start", title="pytest", status="running", call_id="p"),
        _frame(2, "tool_end", ts=1800000003.5, title="pytest", status="ok", output_preview="3 passed", call_id="p"),
        _frame(3, "tool_start", title="deploy", status="running", call_id="d"), END, ["snap", "ended"]])
    ended = snap["ended"]
    assert ended["badge"] == "REPLAY"
    assert [(r["seq"], r["status"], r["dur"], r["preview"]) for r in ended["transcript"]] == [
        (1, "ok", "2.5s", "3 passed"), (3, "interrupted", "", None)]


@needs_node
def test_a_browser_record_fills_the_browser_panel_not_the_transcript(tmp_path: Path, streaming: dict) -> None:
    shot = _frame(2, "browser", frame_id="000002", url="https://example.com")
    seen = _transcript(tmp_path, streaming, [_frame(1), shot, _frame(3), _frame(2)])
    assert seen["frames"] == [1, 3]
    assert not any("example.com" in row["text"] for row in seen["transcript"])
    assert seen["browser"]["url"] == "https://example.com"
    assert seen["browser"]["src"] == f"/api/jobs/{JOB_A}/browser/frames/000002.jpg"


@needs_node
def test_steer_records_render_inline_with_actor_op_status_pin_and_literal_text(tmp_path: Path,
                                                                              streaming: dict) -> None:
    seen = _transcript(tmp_path, streaming, [
        _frame(1, "steer", actor="maxharris1", op="nudge", text="Run <b>it</b> again.", status="applied",
               pinned_to_pr=True),
        _frame(2, "steer", actor="maxharris1", op="pause", text=None, status="queued", pinned_to_pr=False),
        _frame(3, "steer", actor="qa-approver", op="resume", text="", status="rejected", pinned_to_pr=False),
        _frame(4, "steer", actor="qa-approver", op="stop", text="Stop now.", status="failed", pinned_to_pr="yes"),
        _frame(5, "steer", actor="bot", op="nudge", text="odd", status="parked")])
    assert [(r["seq"], r["cls"], r["actor"], r["op"], r["said"], r["chips"]) for r in seen["transcript"]] == [
        (1, "sd-frame sd-steer-event", "maxharris1", "nudge", "Run <b>it</b> again.",
         [["chip sd-status ok", "delivered"], ["chip muted sd-pin", "pinned to PR"]]),
        (2, "sd-frame sd-steer-event", "maxharris1", "pause", None, [["chip sd-status warn", "queued"]]),
        (3, "sd-frame sd-steer-event", "qa-approver", "resume", None, [["chip sd-status bad", "rejected"]]),
        (4, "sd-frame sd-steer-event", "qa-approver", "stop", "Stop now.", [["chip sd-status bad", "failed"]]),
        (5, "sd-frame sd-steer-event", "bot", "nudge", "odd", [["chip sd-status muted", "parked"]])]


@needs_node
def test_a_plan_renders_a_checklist_that_each_record_replaces(tmp_path: Path, streaming: dict) -> None:
    first = [{"text": "read", "status": "done"}, {"text": "write", "status": "in_progress"},
             {"text": "ship", "status": "pending"}]
    second = [{"text": "read", "status": "done"}, {"text": "write", "status": "done"},
              {"text": "ship", "status": "in_progress"}, {"text": "skip", "status": "cancelled"},
              {"text": "odd", "status": "later"}]
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, _frame(1, "plan", plan=first), ["snap", "first"],
                                             _frame(2, "plan", plan=second), ["snap", "second"],
                                             _frame(3, "plan", plan="nope"), ["snap", "bad"]])
    assert snap["first"]["plan"] == {"open": True, "summary": "Plan · 1 of 3 done", "rows": [
        ["sd-plan-done", "[x]read"], ["sd-plan-in_progress", "[>]write"], ["sd-plan-pending", "[ ]ship"]]}
    plan = snap["second"]["plan"]
    assert plan["summary"] == "Plan · 2 of 5 done"
    assert [row[1] for row in plan["rows"]] == ["[x]read", "[x]write", "[>]ship", "[-]skip", "[ ]odd"]
    assert snap["second"]["frames"] == [] and snap["second"]["body"].count("Plan ·") == 1
    assert snap["bad"]["plan"] == {"open": True, "summary": "Plan · 0 of 0 done", "rows": []}


@needs_node
def test_sub_agents_render_rows_and_counts_that_later_records_update(tmp_path: Path, streaming: dict) -> None:
    spawned = [{"kind": "explore", "description": "map the drawer", "status": "running"},
               {"kind": "review", "description": "read the diff", "status": "running"}]
    later = [dict(spawned[0], status="finished"), dict(spawned[1], status="failed"),
             {"kind": "fix", "description": "patch it", "status": "queued"}]
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, _frame(1, "subagent", subagents=spawned), ["snap", "spawned"],
                                             _frame(2, "subagent", subagents=later), ["snap", "later"]])
    assert snap["spawned"]["agents"] == {"open": True, "summary": "Sub-agents · 2 spawned · 2 running", "rows": [
        ["sd-agent sd-agent-running", "exploremap the drawerrunning"],
        ["sd-agent sd-agent-running", "reviewread the diffrunning"]]}
    agents = snap["later"]["agents"]
    assert agents["summary"] == "Sub-agents · 3 spawned · 0 running"
    assert agents["rows"] == [["sd-agent sd-agent-finished", "exploremap the drawerfinished"],
                              ["sd-agent sd-agent-failed", "reviewread the difffailed"],
                              ["sd-agent", "fixpatch itqueued"]]
    assert snap["later"]["body"].count("Sub-agents ·") == 1


@needs_node
def test_the_qa_lane_live_transcript_shows_every_rendered_kind_and_the_browser_frame_in_its_panel(
        tmp_path: Path, streaming: dict) -> None:
    lane = _load_lane()
    frames = [["frame", [-1, {"seq": seq, "ts": 1800000000.0 + offset, **record}]]
              for seq, (offset, record) in enumerate(lane.DRAWER_TRANSCRIPT, 1)]
    assert {record["kind"] for _, record in lane.DRAWER_TRANSCRIPT} == {
        "assistant", "plan", "tool_start", "tool_end", "browser", "subagent", "steer", "error"}
    seen = _transcript(tmp_path, streaming, frames)
    assert [(r["seq"], r["cls"], r["status"], r["dur"], r["preview"], r["open"]) for r in seen["transcript"]] == [
        (1, "sd-frame sd-say", None, None, None, None),
        (3, "sd-frame sd-tool", "ok", "2.5s", "3 passed in 0.41s", False),
        (7, "sd-frame sd-tool sd-tool-error", "error", "1.0s", "exit 1: deploy refused", False),
        (9, "sd-frame sd-steer-event", "delivered", None, None, None),
        (10, "sd-frame sd-error", None, None, None, None)]
    texts = [r["text"] for r in seen["transcript"]]
    assert (texts[0], texts[3], texts[4]) == ("Reading the drawer code.",
                                              "qa-approvernudgedeliveredpinned to PRRun the drawer tests again.",
                                              "Rate limited, retrying")
    assert seen["plan"] == {"open": True, "summary": "Plan · 1 of 3 done", "rows": [
        ["sd-plan-done", "[x]Read the drawer"], ["sd-plan-in_progress", "[>]Render tool cards"],
        ["sd-plan-pending", "[ ]Write the tests"]]}
    assert seen["agents"] == {"open": True, "summary": "Sub-agents · 2 spawned · 1 running", "rows": [
        ["sd-agent sd-agent-running", "exploreMap the stream writersrunning"],
        ["sd-agent sd-agent-finished", "reviewRead the difffinished"]]}
    assert lane.DRAWER_IGNORED in seen["browser"]["url"] and seen["browser"]["hidden"] is False
    assert (seen["browser"]["max"], seen["browser"]["value"], seen["browser"]["scrubDisabled"],
            seen["browser"]["prevDisabled"], seen["browser"]["nextDisabled"]) == ("3", "3", False, False, True)
    assert [(t["index"], t["kind"], t["left"]) for t in seen["browser"]["ticks"]] == [
        (0, "navigation", "0%"), (1, "click", "33.33%"), (3, "error", "100%")]
    assert not any(lane.DRAWER_IGNORED in text for text in texts)


@needs_node
def test_the_qa_lane_replay_stream_ends_on_a_queued_unpinned_steer_row(tmp_path: Path, streaming: dict) -> None:
    lane = _load_lane()
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, *_frames(1, 3), _frame(4, **lane.DRAWER_REPLAY_STEER), END,
                                             ["snap", "ended"]])
    ended = snap["ended"]
    assert ended["badge"] == "REPLAY" and ended["frames"] == [1, 2, 3, 4]
    steer = ended["transcript"][3]
    assert (steer["cls"], steer["actor"], steer["op"], steer["said"], steer["chips"]) == (
        "sd-frame sd-steer-event", "qa-approver", "pause", None, [["chip sd-status warn", "queued"]])


def _frames(first: int, last: int) -> list:
    return [_frame(seq) for seq in range(first, last + 1)]


@needs_node
def test_the_transcript_stays_pinned_to_the_bottom_as_frames_arrive(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, *_frames(1, 8), ["snap", "first"], *_frames(9, 12),
                                             ["snap", "more"]])
    for name, count in (("first", 8), ("more", 12)):
        seen = snap[name]
        assert len(seen["frames"]) == count and seen["scroll"]["max"] > 0, name
        assert seen["scroll"]["top"] == seen["scroll"]["max"] and seen["jump"] is False, name


@needs_node
def test_scrolling_up_pauses_auto_scroll_and_shows_jump_to_live(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, *_frames(1, 8), ["scroll", 20], ["snap", "up"], *_frames(9, 12),
                                             ["snap", "reading"]])
    for name in ("up", "reading"):
        assert snap[name]["scroll"]["top"] == 20 and snap[name]["jump"] is True, name
    assert snap["reading"]["frames"] == list(range(1, 13))
    assert snap["reading"]["scroll"]["max"] > snap["up"]["scroll"]["max"]


@needs_node
def test_scrolling_back_to_the_bottom_resumes_auto_scroll(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, *_frames(1, 8), ["scroll", 0], ["scroll", 1000],
                                             ["snap", "bottom"], *_frames(9, 10), ["snap", "following"]])
    assert snap["bottom"]["jump"] is False
    following = snap["following"]
    assert following["scroll"]["top"] == following["scroll"]["max"] and following["jump"] is False


@needs_node
def test_jump_to_live_returns_to_the_bottom_hides_itself_and_follows_again(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, *_frames(1, 8), ["scroll", 0], *_frames(9, 10),
                                             ["click", {"cls": "sd-jump"}], ["snap", "jumped"], *_frames(11, 14),
                                             ["snap", "live"]])
    for name in ("jumped", "live"):
        seen = snap[name]
        assert seen["scroll"]["top"] == seen["scroll"]["max"] > 0 and seen["jump"] is False, name
    assert snap["live"]["frames"] == list(range(1, 15))


@needs_node
def test_a_paused_drawer_follows_the_next_job_it_opens(tmp_path: Path, streaming: dict) -> None:
    snap = _run_drawer(tmp_path, streaming, [OPEN_A, *_frames(1, 8), ["scroll", 0], ["snap", "paused"], OPEN_B,
                                             *_frames(1, 8), ["snap", "switched"]])
    assert snap["paused"]["jump"] is True
    switched = snap["switched"]
    assert switched["scroll"]["top"] == switched["scroll"]["max"] > 0 and switched["jump"] is False


STEERER = SIGNED_IN | {"steer": True}
STEER_A = f"/api/jobs/{JOB_A}/steer"
NUDGE = "Run the tests again."
TYPE_NUDGE = [["focus", ["aria-label", "Message to the running job"]], ["type", NUDGE]]
SEND = ["click", {"cls": "sd-steer-send"}]
SHOWN = {"hidden": False, "value": "", "out": "", "tone": "sd-steer-out", "disabled": False, "toggle": "Pause",
         "op": "pause", "pressed": "false", "stop": True, "confirm": False, "cancel": False, "role": False,
         "pin": {"checked": False, "disabled": False}, "link": None}
PIN = ["check", {"cls": "sd-steer-pin"}]
TOGGLE = ["click", {"cls": "sd-steer-toggle"}]
STOP = ["click", {"cls": "sd-steer-stop"}]
CONFIRM_STOP = ["click", {"cls": "sd-steer-confirm"}]
CANCEL_STOP = ["click", {"cls": "sd-steer-cancel"}]
CONFIRMING = {"stop": False, "confirm": True, "cancel": True}


@pytest.fixture
def steerable(streaming: dict) -> dict:
    for row in streaming["running"][:2]:
        row.update(stoppable=True, source="#14")
    return streaming


def _without_a(snapshot: dict) -> dict:
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 2
    later["running"] = later["running"][1:]
    return later


STEER_GATES = {
    "visible": (STEERER, True, lambda d: []),
    "steer-false": (SIGNED_IN | {"steer": False}, True, lambda d: []),
    "steer-absent": (SIGNED_IN, True, lambda d: []),
    "signed-out": ({"signed_in": False, "steer": True}, True, lambda d: []),
    "read-only-lane": (None, True, lambda d: []),
    "not-stoppable": (STEERER, False, lambda d: []),
    "job-left-running": (STEERER, True, lambda d: [_frame(1), ["poll", _without_a(d)]]),
    "stream-ended": (STEERER, True, lambda d: [_frame(1), END]),
    "stream-gone": (STEERER, True, lambda d: [["error", [-1, 2]]]),
}


@needs_node
@pytest.mark.parametrize("case", STEER_GATES)
def test_the_steering_bar_shows_only_for_a_running_stoppable_job_to_the_signed_in_approver(
        tmp_path: Path, steerable: dict, case: str) -> None:
    session, stoppable, then = STEER_GATES[case]
    steerable["running"][0]["stoppable"] = stoppable
    opened = _run_drawer(tmp_path, steerable, [OPEN_A, *then(steerable), ["snap", "open"]], session=session)["open"]
    assert opened["hidden"] is False
    if case == "visible":
        assert opened["steer"] == SHOWN and opened["badge"] == "LIVE"
    else:
        assert opened["steer"]["hidden"] is True


@needs_node
def test_signing_in_rereads_the_session_and_shows_the_steering_bar(tmp_path: Path, steerable: dict) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, ["snap", "out"], ["tap", "Sign in with GitHub"], ["snap", "code"],
                                             ["timers", None], ["snap", "in"]],
                       session=[{"signed_in": False}, STEERER])
    assert snap["out"]["signin"] is True and snap["out"]["steer"]["hidden"] is True
    assert snap["code"]["steer"]["hidden"] is True and "ABCD-1234" in snap["code"]["body"]
    assert snap["in"]["badge"] == "LIVE" and snap["in"]["steer"] == SHOWN
    assert snap["sessions"] == 2


@needs_node
def test_send_nudge_posts_the_op_and_text_with_csrf_and_shows_queued(tmp_path: Path, steerable: dict) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, *TYPE_NUDGE, ["snap", "typed"], SEND, ["snap", "sent"]],
                       session=STEERER)
    assert snap["typed"]["steer"]["value"] == NUDGE
    assert snap["posts"] == [{"post": STEER_A, "method": "POST", "body": {"op": "nudge", "text": NUDGE},
                              "csrf": "csrf-value"}]
    assert snap["sent"]["steer"] == SHOWN | {"out": "queued", "tone": "sd-steer-out ok"}


@needs_node
@pytest.mark.parametrize("reply, shown", [({"status": 409, "body": {"error": "job-not-running"}}, "job-not-running"),
                                          ({"status": 403, "body": {"error": "not-approver"}}, "not-approver"),
                                          ({"network": True}, "network")],
                         ids=["not-running", "not-approver", "network"])
def test_a_refused_nudge_shows_the_error_inline_and_keeps_the_draft(tmp_path: Path, steerable: dict, reply: dict,
                                                                    shown: str) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, *TYPE_NUDGE, SEND, ["snap", "refused"]], session=STEERER,
                       steer_replies=[reply])
    assert len(snap["posts"]) == 1
    assert snap["refused"]["steer"] == SHOWN | {"value": NUDGE, "out": "error: " + shown, "tone": "sd-steer-out bad"}


@needs_node
def test_a_blank_nudge_sends_nothing(tmp_path: Path, steerable: dict) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, TYPE_NUDGE[0], ["type", "  \n "], SEND, ["snap", "blank"]],
                       session=STEERER)
    assert snap["posts"] == []
    assert snap["blank"]["steer"]["out"] == "error: write a message first"


@needs_node
def test_the_nudge_draft_survives_polls(tmp_path: Path, steerable: dict) -> None:
    later = copy.deepcopy(steerable)
    later["generated_at_epoch"] += 2
    latest_ = copy.deepcopy(later)
    latest_["generated_at_epoch"] += 2
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, *TYPE_NUDGE, ["poll", later], ["poll", latest_],
                                             ["snap", "polled"]], session=STEERER)
    polled = snap["polled"]
    assert polled["steer"] == SHOWN | {"value": NUDGE}
    assert polled["focus"] == {"cls": "sd-steer-input", "job": None, "connected": True}


@needs_node
def test_the_open_drawer_keeps_keyboard_focus_inside_it_including_the_steering_bar(tmp_path: Path,
                                                                                   steerable: dict) -> None:
    names = ("input", "send", "pin", "toggle", "stop", "wrapped")
    tabs = [step for name in names for step in (["tab", False], ["snap", name])]
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, *tabs, ["tab", True], ["snap", "back"]], session=STEERER)
    assert [snap[name]["focus"]["cls"] for name in (*names, "back")] == [
        "sd-steer-input", "sd-steer-send", "", "sd-steer-toggle", "sd-steer-stop", "sd-close", "sd-steer-stop"]
    assert snap["tabs"] == [True] * 7 and snap["back"]["outside"] == []


@needs_node
@pytest.mark.parametrize(("opened", "order"), [(True, ["sd-browser-mode", "sd-steer-input"]),
                                               (False, ["sd-steer-input", "sd-steer-send"])],
                         ids=["browser-open", "browser-collapsed"])
def test_tab_from_close_skips_the_browser_toggle_only_while_its_panel_is_collapsed(tmp_path: Path, steerable: dict,
                                                                                    opened: bool, order: list) -> None:
    browser = _frame(1, "browser", frame_id="000001", url="http://a/", action="navigate", key_moment=False)
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, browser, ["fold", ["sd-browser", opened]], ["tab", False],
                                             ["snap", "first"], ["tab", False], ["snap", "second"], ["tab", True],
                                             ["tab", True], ["snap", "back"]], session=STEERER)
    assert snap["first"]["browser"]["open"] is opened
    assert [snap[name]["focus"]["cls"] for name in ("first", "second", "back")] == [*order, "sd-close"]
    assert snap["tabs"] == [True] * 4


@needs_node
def test_tab_from_close_visits_enabled_browser_timeline_controls_and_skips_them_when_collapsed(
        tmp_path: Path, steerable: dict) -> None:
    lane = _load_lane()
    steerable["running"][0].update(source=None, pr=None)
    frames = [["frame", [-1, {"seq": seq, "ts": 1800000000.0 + offset, **record}]]
              for seq, (offset, record) in enumerate(lane.DRAWER_TRANSCRIPT, 1)]
    open_stops = ("mode", "prev", "scrub", "input", "send", "toggle", "stop", "wrapped")
    steps = [OPEN_A, *frames, *(step for name in open_stops for step in (["tab", False], ["snap", name])),
             ["fold", ["sd-browser", False]], ["tab", False], ["snap", "collapsed"]]
    snap = _run_drawer(tmp_path, steerable, steps, session=STEERER)
    assert [snap[name]["focus"]["cls"] for name in open_stops] == [
        "sd-browser-mode", "sd-browser-prev", "sd-browser-scrub",
        "sd-steer-input", "sd-steer-send", "sd-steer-toggle", "sd-steer-stop", "sd-close"]
    assert snap["collapsed"]["focus"]["cls"] == "sd-steer-input"


def _paused(snapshot: dict, paused: bool | None) -> dict:
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 2
    telemetry = later["running"][0]["telemetry"]
    if paused is None:
        telemetry.pop("attention", None)
    else:
        telemetry["attention"] = dict(telemetry.get("attention") or {}, paused=paused)
    return later


@needs_node
@pytest.mark.parametrize("paused, label, op", [(True, "Resume", "resume"), (False, "Pause", "pause"),
                                               (None, "Pause", "pause")], ids=["paused", "running", "absent"])
def test_the_toggle_reads_pause_or_resume_from_the_paused_telemetry(tmp_path: Path, steerable: dict,
                                                                    paused: bool | None, label: str, op: str) -> None:
    flipped = not paused
    opened = _paused(steerable, paused)
    snap = _run_drawer(tmp_path, opened, [OPEN_A, ["snap", "open"], ["poll", _paused(opened, flipped)], ["snap", "polled"]],
                       session=STEERER)
    assert snap["open"]["steer"] == SHOWN | {"toggle": label, "op": op, "pressed": str(paused is True).lower()}
    assert {k: snap["polled"]["steer"][k] for k in ("toggle", "op", "pressed")} == (
        {"toggle": "Resume", "op": "resume", "pressed": "true"} if flipped
        else {"toggle": "Pause", "op": "pause", "pressed": "false"})


@needs_node
@pytest.mark.parametrize("paused, op", [(False, "pause"), (True, "resume")], ids=["pause", "resume"])
def test_the_toggle_posts_pause_or_resume_with_csrf_and_shows_queued(tmp_path: Path, steerable: dict,
                                                                     paused: bool, op: str) -> None:
    snap = _run_drawer(tmp_path, _paused(steerable, paused), [OPEN_A, TOGGLE, ["snap", "sent"]], session=STEERER,
                       steer_replies=[{"status": 202, "body": {"status": "queued", "op": op, "pinned": False}}])
    assert snap["posts"] == [{"post": STEER_A, "method": "POST", "body": {"op": op}, "csrf": "csrf-value"}]
    sent = snap["sent"]["steer"]
    assert (sent["out"], sent["tone"], sent["op"]) == (op + " queued", "sd-steer-out ok", op)


@needs_node
@pytest.mark.parametrize("reply, shown", [({"status": 409, "body": {"error": "job-not-running"}}, "job-not-running"),
                                          ({"status": 403, "body": {"error": "not-approver"}}, "not-approver"),
                                          ({"network": True}, "network")],
                         ids=["not-running", "not-approver", "network"])
def test_a_refused_pause_shows_the_error_inline(tmp_path: Path, steerable: dict, reply: dict, shown: str) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, TOGGLE, ["snap", "refused"]], session=STEERER,
                       steer_replies=[reply])
    assert [post["body"] for post in snap["posts"]] == [{"op": "pause"}]
    assert snap["refused"]["steer"] == SHOWN | {"out": "error: " + shown, "tone": "sd-steer-out bad"}


@needs_node
def test_stop_asks_inline_and_cancel_backs_out_without_posting(tmp_path: Path, steerable: dict) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, STOP, ["snap", "asking"], CANCEL_STOP, ["snap", "cancelled"]],
                       session=STEERER)
    assert snap["posts"] == []
    assert snap["asking"]["steer"] == SHOWN | CONFIRMING
    assert snap["asking"]["focus"]["cls"] == "sd-steer-cancel"
    assert snap["cancelled"]["steer"] == SHOWN
    assert snap["cancelled"]["focus"]["cls"] == "sd-steer-stop" and snap["cancelled"]["hidden"] is False


@needs_node
def test_confirm_stop_posts_stop_with_csrf_and_shows_queued(tmp_path: Path, steerable: dict) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, STOP, CONFIRM_STOP, ["snap", "sent"]], session=STEERER,
                       steer_replies=[{"status": 202, "body": {"status": "queued", "op": "stop", "pinned": False}}])
    assert snap["posts"] == [{"post": STEER_A, "method": "POST", "body": {"op": "stop"}, "csrf": "csrf-value"}]
    assert snap["sent"]["steer"] == SHOWN | {"out": "stop queued", "tone": "sd-steer-out ok"}
    assert snap["sent"]["focus"]["cls"] == "sd-steer-stop"


@needs_node
@pytest.mark.parametrize("escape", [["key", "Escape"], ["keyon", ["focus", "Escape"]]], ids=["outside", "inside"])
def test_escape_cancels_the_stop_confirmation_before_closing_the_drawer(tmp_path: Path, steerable: dict,
                                                                        escape: list) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, STOP, escape, ["snap", "cancelled"], escape, ["snap", "closed"]],
                       session=STEERER)
    assert snap["posts"] == []
    assert snap["cancelled"]["hidden"] is False and snap["cancelled"]["steer"] == SHOWN
    assert snap["closed"]["hidden"] is True


STOP_RESETS = {
    "switch-job": (lambda d: [OPEN_B], False),
    "stream-ended": (lambda d: [END], False),
    "job-left-running": (lambda d: [["poll", _without_a(d)]], False),
    "poll-while-steerable": (lambda d: [["poll", _paused(d, False)]], True),
}


@needs_node
@pytest.mark.parametrize("case", STOP_RESETS)
def test_the_stop_confirmation_resets_on_switching_jobs_or_the_job_ending(tmp_path: Path, steerable: dict,
                                                                          case: str) -> None:
    then, kept = STOP_RESETS[case]
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, _frame(1), STOP, *then(steerable), ["snap", "after"]],
                       session=STEERER)
    shown = {k: snap["after"]["steer"][k] for k in CONFIRMING}
    assert shown == (CONFIRMING if kept else {"stop": True, "confirm": False, "cancel": False})
    assert snap["posts"] == []


@needs_node
def test_jump_to_live_sits_in_the_view_above_the_steering_bar(tmp_path: Path, steerable: dict) -> None:
    opened = _run_drawer(tmp_path, steerable, [OPEN_A, ["snap", "open"]], session=STEERER)["open"]
    assert opened["view"] == "sd-view"
    css = read_asset("css/session_drawer.css")
    assert ".sd-view{position:relative;" in css and ".sd-jump{position:absolute;bottom:16px;" in css


PIN_URL = "https://github.com/maxharris1/cleffy/issues/14#issuecomment-1"


@needs_node
def test_pin_to_pr_is_unchecked_by_default_and_a_nudge_omits_pin_to_pr(tmp_path: Path, steerable: dict) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, ["snap", "open"], *TYPE_NUDGE, SEND, ["snap", "sent"]],
                       session=STEERER)
    assert snap["open"]["steer"]["pin"] == {"checked": False, "disabled": False}
    assert [post["body"] for post in snap["posts"]] == [{"op": "nudge", "text": NUDGE}]
    assert snap["sent"]["steer"]["out"] == "queued" and snap["sent"]["steer"]["link"] is None


@needs_node
def test_a_checked_pin_sends_pin_to_pr_and_links_the_pin_url(tmp_path: Path, steerable: dict) -> None:
    reply = {"status": 202, "body": {"status": "queued", "op": "nudge", "pinned": True, "pin_url": PIN_URL}}
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, PIN, ["snap", "checked"], *TYPE_NUDGE, SEND, ["snap", "sent"]],
                       session=STEERER, steer_replies=[reply])
    assert snap["checked"]["steer"]["pin"] == {"checked": True, "disabled": False}
    assert [post["body"] for post in snap["posts"]] == [{"op": "nudge", "text": NUDGE, "pin_to_pr": True}]
    assert snap["sent"]["steer"] == SHOWN | {"out": "queued · pinned", "tone": "sd-steer-out ok", "link": PIN_URL,
                                             "pin": {"checked": True, "disabled": False}}


NOT_GITHUB = {"linear": {"source": "AUT-9", "pr": None, "tracker": "linear", "ticket_id": "AUT-9"},
              "repo-without-owner": {"repo": "cleffy"}}


@needs_node
@pytest.mark.parametrize("case", NOT_GITHUB)
def test_pin_to_pr_is_disabled_and_unchecked_for_a_non_github_ticket(tmp_path: Path, steerable: dict,
                                                                     case: str) -> None:
    without_refs = copy.deepcopy(steerable)
    without_refs["generated_at_epoch"] += 2
    without_refs["running"][0].update(NOT_GITHUB[case])
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, PIN, ["snap", "checked"], ["poll", without_refs], PIN,
                                             ["snap", "polled"], *TYPE_NUDGE, SEND], session=STEERER)
    assert snap["checked"]["steer"]["pin"] == {"checked": True, "disabled": False}
    assert snap["polled"]["steer"]["pin"] == {"checked": False, "disabled": True}
    assert [post["body"] for post in snap["posts"]] == [{"op": "nudge", "text": NUDGE}]


@needs_node
@pytest.mark.parametrize("case", NOT_GITHUB)
def test_tab_skips_the_disabled_pin_on_a_non_github_ticket(tmp_path: Path, steerable: dict, case: str) -> None:
    without_refs = copy.deepcopy(steerable)
    without_refs["running"][0].update(NOT_GITHUB[case])
    names = ("input", "send", "toggle", "stop", "wrapped")
    tabs = [step for name in names for step in (["tab", False], ["snap", name])]
    snap = _run_drawer(tmp_path, without_refs, [OPEN_A, *tabs], session=STEERER)
    assert snap["wrapped"]["steer"]["pin"] == {"checked": False, "disabled": True}
    assert [snap[name]["focus"]["cls"] for name in names] == [
        "sd-steer-input", "sd-steer-send", "sd-steer-toggle", "sd-steer-stop", "sd-close"]


PIN_ERRORS = {"no-target": ({"pin_error": "no-target"}, "no-target"),
              "github-422": ({"pin_error": "github", "github_status": 422}, "github (github 422)"),
              "github-401": ({"pin_error": "github", "github_status": 401}, "github (github 401)")}


@needs_node
@pytest.mark.parametrize("case", PIN_ERRORS)
def test_a_failed_pin_shows_pin_error_inline(tmp_path: Path, steerable: dict, case: str) -> None:
    fields, shown = PIN_ERRORS[case]
    reply = {"status": 202, "body": {"status": "queued", "op": "nudge", "pinned": False, **fields}}
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, PIN, *TYPE_NUDGE, SEND, ["snap", "sent"]],
                       session=[STEERER, {"signed_in": False}], steer_replies=[reply])
    assert snap["posts"][0]["body"]["pin_to_pr"] is True
    sent = snap["sent"]["steer"]
    signed_out = case == "github-401"
    assert snap["sessions"] == (2 if signed_out else 1)
    assert sent["hidden"] is signed_out
    assert (sent["out"], sent["tone"], sent["link"]) == ("queued · pin failed: " + shown, "sd-steer-out bad", None)


@needs_node
def test_pause_and_stop_never_send_pin_to_pr_even_when_checked(tmp_path: Path, steerable: dict) -> None:
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, PIN, TOGGLE, STOP, CONFIRM_STOP], session=STEERER)
    assert [post["body"] for post in snap["posts"]] == [{"op": "pause"}, {"op": "stop"}]


@needs_node
@pytest.mark.parametrize("action", ["review", "build", "implement", "fix", "plan", "qa"])
def test_the_steering_reviewer_badge_shows_only_for_review_jobs(tmp_path: Path, steerable: dict, action: str) -> None:
    steerable["running"][0]["action"] = action
    later = copy.deepcopy(steerable)
    later["generated_at_epoch"] += 2
    later["running"][0]["action"] = "review"
    snap = _run_drawer(tmp_path, steerable, [OPEN_A, ["snap", "open"], ["poll", later], ["snap", "polled"]],
                       session=STEERER)
    assert snap["open"]["steer"]["role"] is (action == "review")
    assert snap["polled"]["steer"]["role"] is True


def test_no_script_outside_session_drawer_calls_drawer_triggers() -> None:
    js_dir = Path(__file__).resolve().parents[1] / "lib/dashboard_static/js"
    pattern = re.compile(r"\b(drawerOpen|drawerTrigger|replayTrigger|qaDrawerTrigger)\b")
    hits = {
        path.name: pattern.findall(path.read_text(encoding="utf-8"))
        for path in sorted(js_dir.glob("*.js"))
        if path.name != "session_drawer.js"
    }
    assert {name: found for name, found in hits.items() if found} == {}
