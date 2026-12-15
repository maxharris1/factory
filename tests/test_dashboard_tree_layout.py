from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from lib.dashboard_static import STATIC_DIR
from tests.dashboard_test_support import NODE, needs_node

RUN = r"""
const fs = require('fs');
const fn = new Function(fs.readFileSync(process.argv[2], 'utf8') + '\nreturn ' + process.argv[4] + ';')();
const input = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
process.stdout.write(JSON.stringify(fn(input.tree, input.opts)));
"""

NOW = int(datetime(2026, 12, 13, 20, tzinfo=timezone.utc).timestamp())


def _ticket(issue: int, title: str, state: str, depends_on: tuple[int, ...] = (), days_ago: int | None = None,
            type_: str | None = None, leftover: bool = False) -> dict:
    key = f"maxharris1/factory#{issue}"
    return {"key": key, "address": key, "label": f"factory#{issue}", "title": title, "type": type_,
            "state": state, "leftover": leftover, "depends_on": [f"maxharris1/factory#{d}" for d in depends_on],
            "done_days_ago": days_ago}


def _chain(issue: int, name: str, type_: str | None, tickets: list[dict], older_done: int = 0) -> dict:
    return {"id": f"maxharris1/factory#{issue}", "name": name, "more": 0, "type": type_,
            "older_done": older_done, "tickets": tickets}


def _pack() -> dict:
    return {"days": 3, "chains": [
        _chain(201, "Publish the tree block", "feature", [
            _ticket(201, "Publish the tree block", "done", days_ago=2, type_="feature"),
            _ticket(202, "Lay out the columns", "done", (201,), 1, "feature"),
            _ticket(203, "Lay out the rows", "done", (202,), 0, "feature"),
            _ticket(204, "Draw the tiles", "progress", (203,), type_="feature"),
            _ticket(205, "Draw the lines", "waiting", (204,), type_="feature"),
            _ticket(206, "Add the controls", "waiting", (205,), type_="feature"),
            _ticket(207, "Fixes left by the review of #204", "not-started", (204,), leftover=True),
        ]),
        _chain(211, "Read the clock once per poll", "bug fix", [
            _ticket(211, "Read the clock once per poll", "needs-you", type_="bug fix"),
            _ticket(212, "Show the poll time on Machine", "waiting", (211,), type_="bug fix"),
        ]),
        _chain(231, "Record the poll time", None, [_ticket(231, "Record the poll time", "progress")]),
        _chain(221, "Rename the report columns", "refactor", [
            _ticket(221, "Rename the report columns", "done", days_ago=0, type_="refactor"),
            _ticket(222, "Drop the unused report totals", "done", (221,), 0, "refactor"),
        ]),
    ]}


def _layout(tmp_path: Path, tree: dict | None, back: int | str = 0, compact: bool = False,
            fn: str = "treeColumns") -> dict:
    (tmp_path / "run.js").write_text(RUN, encoding="utf-8")
    (tmp_path / "input.json").write_text(
        json.dumps({"tree": tree, "opts": {"back": back, "compact": compact, "now": NOW}}), encoding="utf-8")
    result = subprocess.run(
        [NODE, str(tmp_path / "run.js"), str(STATIC_DIR / "js" / "tickets_tree_layout.js"), str(tmp_path / "input.json"), fn],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _cols(out: dict) -> dict:
    return {c["key"]: c for c in out["columns"]}


def _where(out: dict) -> dict:
    return {t["key"].split("/factory")[1]: (t["col"], t["sub"]) for ch in out["chains"] for t in ch["tickets"]}


def _chain_out(out: dict, issue: int) -> dict:
    return next(ch for ch in out["chains"] if ch["chain"] == f"maxharris1/factory#{issue}")


@needs_node
def test_folded_pack_columns_and_headings(tmp_path: Path) -> None:
    out = _layout(tmp_path, _pack())
    assert [(c["key"], c["x"], c["w"]) for c in out["columns"]] == [
        ("earlier", 246, 236), ("last-done", 522, 236), ("now", 798, 236), ("ahead-1", 1074, 236), ("ahead-2", 1350, 236)]
    assert out["width"] == 1610
    assert out["now"] == {"x": 778, "w": 276}
    assert [(c["label"], c["sub"]) for c in out["columns"]] == [
        ("Earlier", "folded away"), ("Last done", "what came right before"), ("Now", "in progress"),
        ("Next in line", "waiting on one thing"), ("2nd in line", "waiting on two in a row")]
    assert out["dividers"] == []
    assert out["scrollTo"] == 0


@needs_node
def test_folded_pack_tickets_and_piles(tmp_path: Path) -> None:
    out = _layout(tmp_path, _pack())
    where = _where(out)
    assert where["#203"][0] == "last-done"
    assert {k for k, v in where.items() if v[0] == "now"} == {"#204", "#211", "#231"}
    assert {k for k, v in where.items() if v[0] == "ahead-1"} == {"#205", "#212", "#207"}
    assert {k for k, v in where.items() if v[0] == "ahead-2"} == {"#206"}
    assert not {"#201", "#202", "#221", "#222"} & where.keys()
    for issue in (201, 221):
        assert _chain_out(out, issue)["pile"] == {"count": 2, "words": "tickets done", "hint": "Show one more day back"}
    assert _chain_out(out, 211)["pile"] is None


@needs_node
def test_one_day_back_and_all_the_way_back(tmp_path: Path) -> None:
    out = _layout(tmp_path, _pack(), back=1)
    cols = _cols(out)
    assert "last-done" not in cols
    day = cols["day-0"]
    assert (day["kind"], day["w"], day["sub"]) == ("day", 512, "3 done")
    assert day["label"] == "Sun, Dec 13 · today"
    where = _where(out)
    assert where["#221"] == ("day-0", 0) and where["#222"] == ("day-0", 1) and where["#203"] == ("day-0", 0)
    assert out["dividers"] == [day["x"] - 20]
    assert _chain_out(out, 201)["pile"]["count"] == 2

    out = _layout(tmp_path, _pack(), back="all")
    cols = _cols(out)
    assert out["back"] == 3
    assert [c["key"] for c in out["columns"] if c["kind"] == "day"] == ["day-2", "day-1", "day-0"]
    assert [cols[k]["label"] for k in ("day-2", "day-1")] == ["Fri, Dec 11", "Sat, Dec 12"]
    assert "earlier" not in cols
    assert all(ch["pile"] is None for ch in out["chains"])


@needs_node
def test_count_lines_and_finished_chains(tmp_path: Path) -> None:
    out = _layout(tmp_path, _pack())
    assert [ch["summary"] for ch in out["chains"]] == [
        "3 of 6 done · 1 in progress · 2 waiting · 1 leftover not started",
        "2 tickets · 1 needs you · 1 waiting",
        "1 ticket in progress",
        "All 2 done · finished Sun, Dec 13",
    ]
    assert [ch["finished"] for ch in out["chains"]] == [False, False, False, True]
    assert _chain_out(out, 201)["bar"] == {"done": 3, "progress": 1, "needsYou": 0, "waiting": 2, "notStarted": 1}

    tree = _pack()
    for ticket in tree["chains"][3]["tickets"]:
        ticket["done_days_ago"] = 1
    assert "maxharris1/factory#221" not in [ch["chain"] for ch in _layout(tmp_path, tree)["chains"]]
    shown = _chain_out(_layout(tmp_path, tree, back=2), 221)
    assert shown["summary"] == "All 2 done · finished Sat, Dec 12"


@needs_node
def test_compact_sizes_and_scroll(tmp_path: Path) -> None:
    out = _layout(tmp_path, _pack(), compact=True)
    xs = [c["x"] for c in out["columns"]]
    assert xs == [12, 248, 484, 720, 956]
    assert {c["w"] for c in out["columns"]} == {208}
    assert out["now"] == {"x": 470, "w": 236}
    assert out["scrollTo"] == 484 - 76
    back = _layout(tmp_path, _pack(), back=1, compact=True)
    assert back["dividers"] == [_cols(back)["day-0"]["x"] - 14]


@needs_node
def test_scroll_keeps_four_columns_before_now_folded_and_two_after_going_back(tmp_path: Path) -> None:
    deep = {"days": 5, "chains": [_chain(1, "Deep", None, [
        _ticket(1, "a", "done", days_ago=4), _ticket(2, "b", "done", (1,), 3), _ticket(3, "c", "done", (2,), 2),
        _ticket(4, "d", "done", (3,), 1), _ticket(5, "e", "done", (4,), 0), _ticket(6, "f", "progress", (5,)),
    ])]}
    out = _layout(tmp_path, deep, back=4)
    assert out["scrollTo"] == _cols(out)["now"]["x"] - 246 - 2 * 276
    assert out["scrollTo"] > 0


@needs_node
def test_deeper_lines_ordinals_older_done_and_leftover_piles(tmp_path: Path) -> None:
    tree = {"days": 1, "chains": [_chain(1, "Long", "feature", [
        _ticket(1, "a", "progress"), *[_ticket(n, str(n), "waiting", (n - 1,)) for n in range(2, 13)],
    ], older_done=1), _chain(50, "Left", None, [
        _ticket(50, "x", "done", days_ago=0), _ticket(51, "y", "done", (50,), 0, leftover=True),
        _ticket(52, "z", "progress", (50,)),
    ])]}
    out = _layout(tmp_path, tree)
    cols = _cols(out)
    assert [cols[f"ahead-{k}"]["label"] for k in (3, 4, 11)] == ["3rd in line", "4th in line", "11th in line"]
    assert cols["ahead-3"]["sub"] == ""
    long = _chain_out(out, 1)
    assert long["pile"] == {"count": 1, "words": "ticket done", "hint": "Show one more day back"}
    assert long["summary"].startswith("1 of 13 done · 1 in progress · 11 waiting")
    left = _chain_out(out, 50)
    assert left["pile"] == {"count": 1, "words": "leftover done", "hint": "Show one more day back"}
    assert _where(out)["#50"] == ("last-done", 0)
    assert left["summary"] == "1 of 2 done · 1 in progress"
    assert left["bar"] == {"done": 1, "progress": 1, "needsYou": 0, "waiting": 0, "notStarted": 0}
    assert _layout(tmp_path, tree, back="all")["chains"][0]["pile"] == {"count": 1, "words": "ticket done", "hint": None}


@needs_node
def test_no_tree_or_nothing_shown_returns_nothing(tmp_path: Path) -> None:
    empty = {"back": 0, "width": 0, "scrollTo": 0, "columns": [], "now": None, "dividers": [], "chains": []}
    assert _layout(tmp_path, None) == empty
    assert _layout(tmp_path, {"days": 0, "chains": []}) == empty
    gone = {"days": 2, "chains": [_chain(9, "Old", None, [_ticket(9, "old", "done", days_ago=1)])]}
    assert _layout(tmp_path, gone)["columns"] == []


def _tree_layout(tmp_path: Path, tree: dict | None, back: int | str = 0, compact: bool = False) -> dict:
    return _layout(tmp_path, tree, back, compact, fn="treeLayout")


def _tiles(out: dict) -> dict:
    return {t["key"].split("/factory")[1]: t for t in out["tiles"]}


def _band(out: dict, issue: int) -> dict:
    return next(b for b in out["bands"] if b["chain"] == f"maxharris1/factory#{issue}")


def _no_shared_cell(out: dict) -> None:
    cells = [(t["x"], t["y"]) for t in out["tiles"]]
    assert len(cells) == len(set(cells))


def _line_into(out: dict, tile: dict) -> list[dict]:
    mid = tile["y"] + tile["h"] // 2 - 1
    return [ln for ln in out["lines"] if ln["h"] == 2 and ln["y"] == mid and ln["x"] + ln["w"] in (tile["x"] - 8, tile["x"])]


def _ahead_board() -> dict:
    links = {4443: (4437,), 4444: (4439,), 4445: (4440,), 4446: (4442,), 4447: (4445,), 4448: (4441, 4446),
             4449: (4446, 4436, 4444), 4450: (4447, 4436), 4451: (4448,), 4452: (4448, 4439), 4453: (4449, 4435),
             4454: (4449, 4448), 4455: (4449, 4438), 4456: (4451, 4452), 4457: (4453, 4443, 4438), 4458: (4454, 4450),
             4459: (4456,), 4460: (4457,), 4461: (4458,), 4462: (4459, 4461, 4455, 4460), 4463: (4462,),
             4464: (4462, 4463)}
    tickets = [_ticket(n, str(n), "progress" if n <= 4441 else "waiting", links.get(n, ())) for n in range(4435, 4465)]
    return {"days": 0, "chains": [_chain(4435, "Mission Control live run and QA view", "feature", tickets)]}


@needs_node
def test_rows_for_the_folded_pack(tmp_path: Path) -> None:
    out = _tree_layout(tmp_path, _pack())
    tiles = _tiles(out)
    assert tiles["#204"]["y"] == tiles["#205"]["y"] == tiles["#206"]["y"] == tiles["#203"]["y"]
    assert tiles["#207"]["x"] == tiles["#205"]["x"]
    assert tiles["#207"]["y"] == tiles["#205"]["y"] + 100
    for tile in out["tiles"]:
        top = next(b["y"] for b in out["bands"] if b["chain"] == tile["chain"]) + 14
        assert (tile["y"] - top) % 100 == 0 and tile["y"] >= top
        assert (tile["w"], tile["h"]) == (236, 88)
    assert tiles["#204"]["y"] == _band(out, 201)["y"] + 14
    assert tiles["#204"] | {"x": 0, "y": 0} == {
        "key": "maxharris1/factory#204", "chain": "maxharris1/factory#201", "x": 0, "y": 0, "w": 236, "h": 88,
        "state": "progress", "type": "feature", "leftover": False, "label": "factory#204", "title": "Draw the tiles",
        "address": "maxharris1/factory#204"}
    _no_shared_cell(out)
    assert out["columns"] == _layout(tmp_path, _pack())["columns"]


@needs_node
def test_ahead_board_has_no_shared_cells_or_negative_lines(tmp_path: Path) -> None:
    for compact in (False, True):
        out = _tree_layout(tmp_path, _ahead_board(), compact=compact)
        assert len(out["tiles"]) == 30
        assert [c["key"] for c in out["columns"]][-1] == "ahead-9"
        _no_shared_cell(out)
        assert out["lines"] and all(ln["w"] > 0 and ln["h"] > 0 for ln in out["lines"])
        assert all(t["y"] + t["h"] <= out["bands"][0]["y"] + out["bands"][0]["h"] - 14 for t in out["tiles"])
    assert _tree_layout(tmp_path, _ahead_board()) == _tree_layout(tmp_path, _ahead_board())


@needs_node
def test_line_kinds_and_arrows_for_the_pack(tmp_path: Path) -> None:
    out = _tree_layout(tmp_path, _pack())
    tiles = _tiles(out)
    pile = next(p for p in out["piles"] if p["chain"] == "maxharris1/factory#201")
    assert _line_into(out, tiles["#203"]) == [
        {"kind": "done", "x": pile["x"] + 236, "y": pile["y"] + 43, "w": 40, "h": 2, "up": False}]
    assert _line_into(out, tiles["#204"]) == [{"kind": "done", "x": 758, "y": tiles["#204"]["y"] + 43, "w": 40, "h": 2, "up": False}]
    for earlier, later, kind in (("#204", "#205", "flow"), ("#211", "#212", "flow"), ("#205", "#206", "wait")):
        a, b = tiles[earlier], tiles[later]
        assert _line_into(out, b) == [{"kind": kind, "x": a["x"] + 236, "y": b["y"] + 43, "w": b["x"] - 8 - a["x"] - 236, "h": 2, "up": False}]
        assert {"kind": kind, "x": b["x"] - 8, "y": b["y"] + 44 - 5} in out["arrows"]
    left = tiles["#207"]
    assert [ln for ln in out["lines"] if ln["kind"] == "leftover"] == [
        {"kind": "leftover", "x": 1034, "y": tiles["#204"]["y"] + 43, "w": 20, "h": 2, "up": False},
        {"kind": "leftover", "x": 1053, "y": tiles["#204"]["y"] + 44, "w": 2, "h": 100, "up": False},
        {"kind": "leftover", "x": 1054, "y": left["y"] + 43, "w": 20, "h": 2, "up": False}]
    assert len(out["arrows"]) == 3
    assert all(a["kind"] in ("flow", "wait") for a in out["arrows"])


@needs_node
def test_rising_line_sets_up_and_compact_turns_14_before_the_tile(tmp_path: Path) -> None:
    tree = {"days": 0, "chains": [_chain(1, "Fork", None, [
        _ticket(1, "a", "progress"), _ticket(2, "b", "progress"), _ticket(3, "c", "progress"),
        _ticket(4, "d", "waiting", (1, 3)),
    ])]}
    out = _tree_layout(tmp_path, tree, compact=True)
    tiles = _tiles(out)
    assert [tiles[f"#{n}"]["y"] - tiles["#1"]["y"] for n in (2, 3, 4)] == [100, 200, 100]
    runs = [ln for ln in out["lines"] if ln["w"] == 2]
    assert runs == [
        {"kind": "flow", "x": tiles["#4"]["x"] - 15, "y": tiles["#1"]["y"] + 44, "w": 2, "h": 100, "up": False},
        {"kind": "flow", "x": tiles["#4"]["x"] - 15, "y": tiles["#2"]["y"] + 44, "w": 2, "h": 100, "up": True}]
    _no_shared_cell(out)


@needs_node
def test_links_into_the_pile_and_to_unshown_tickets(tmp_path: Path) -> None:
    tree = {"days": 3, "chains": [_chain(1, "Piled", None, [
        _ticket(1, "a", "done", days_ago=2), _ticket(2, "b", "progress", (1, 99)), _ticket(3, "c", "waiting", (2, 98)),
    ])]}
    out = _tree_layout(tmp_path, tree, back=1)
    tiles, pile = _tiles(out), out["piles"][0]
    assert pile["count"] == 1 and pile["y"] == tiles["#2"]["y"]
    assert _line_into(out, tiles["#2"]) == [
        {"kind": "done", "x": pile["x"] + 236, "y": pile["y"] + 43, "w": tiles["#2"]["x"] - pile["x"] - 236, "h": 2, "up": False}]
    assert [ln["kind"] for ln in out["lines"]] == ["done", "flow"]
    assert len(out["arrows"]) == 1


@needs_node
def test_bands_height_and_the_finished_chain_cap(tmp_path: Path) -> None:
    out = _tree_layout(tmp_path, _pack())
    bands = out["bands"]
    assert bands[0]["y"] == 50
    assert all(b["h"] >= 132 for b in bands)
    assert all(b2["y"] == b1["y"] + b1["h"] + 10 for b1, b2 in zip(bands, bands[1:]))
    assert out["height"] == bands[-1]["y"] + bands[-1]["h"] + 12
    assert _band(out, 201)["h"] == 14 + 188 + 14
    assert {k: v for k, v in _band(out, 221).items() if k not in ("y", "h")} == {
        "chain": "maxharris1/factory#221", "finished": True, "name": "Rename the report columns", "more": 0,
        "type": "refactor", "summary": "All 2 done · finished Sun, Dec 13",
        "bar": {"done": 2, "progress": 0, "needsYou": 0, "waiting": 0, "notStarted": 0}, "label": {"w": 226, "h": 132}}
    assert out["caps"] == []

    out = _tree_layout(tmp_path, _pack(), back="all")
    last = _tiles(out)["#222"]
    assert out["caps"] == [{"x": last["x"] + 236 + 16, "y": last["y"] + 44 - 5}]
    assert {"kind": "done", "x": last["x"] + 236, "y": last["y"] + 43, "w": 16, "h": 2, "up": False} in out["lines"]
    assert _tree_layout(tmp_path, _pack(), back=2)["caps"] == []


@needs_node
def test_compact_bands_have_a_label_strip_and_no_minimum(tmp_path: Path) -> None:
    out = _tree_layout(tmp_path, _pack(), compact=True)
    solo = _band(out, 231)
    assert solo["h"] == 62 + 14 + 88 + 14
    assert solo["label"] == {"w": 342, "h": 62}
    assert _tiles(out)["#231"]["y"] == solo["y"] + 62 + 14
    assert (_tiles(out)["#231"]["w"], _tiles(out)["#231"]["h"]) == (208, 88)


@needs_node
def test_tree_layout_with_nothing_to_show(tmp_path: Path) -> None:
    out = _tree_layout(tmp_path, None)
    assert {k: out[k] for k in ("height", "bands", "tiles", "piles", "lines", "arrows", "caps", "chains")} == {
        "height": 0, "bands": [], "tiles": [], "piles": [], "lines": [], "arrows": [], "caps": [], "chains": []}
