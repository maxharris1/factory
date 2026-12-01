"""The Floor's line bar: how many tickets sit at each stage of the line, and who it waits on (#2451)."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot, render_pages, render_static_assets
from lib.dashboard_pages import floor, mc_shell, tickets
from tests.test_dashboard import NOW, make_db
from tests.test_dashboard_activity import HARNESS as POLL_HARNESS
from tests.test_dashboard_counts import feeder
from tests.test_dashboard_layout import _snapshot, needs_node, run_harness
from tests.test_dashboard_mc_shell import _with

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


def _line_html(html: str) -> str:
    match = re.search(r'<nav class="fl-line" id="fl-line" aria-label="The line">(.*?)</nav>', html, flags=re.S)
    assert match, "the Floor draws the line bar"
    return match.group(1)


def _text(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html)


@pytest.mark.parametrize("case", CASES)
def test_line_numbers_are_the_model(request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    line = _line_html(render_pages(snapshot)["floor.html"])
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
    assert out["html"]["fl-line"] == _line_html(render_pages(snapshot)["floor.html"])


def test_floor_loads_only_its_own_assets(seeded: dict) -> None:
    html = render_pages(seeded)["floor.html"]
    for url in re.findall(r'\b(?:src|href)="([^"]*)"', html):
        assert not url.startswith(("//", "http:", "https:", "data:")), url
    assert "<img" not in html
    outside = re.sub(r'<canvas class="px"[^>]*>', "", html)
    assert "style=" not in outside
