from __future__ import annotations

import json
import re
import time
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from lib.dashboard import render_static_assets
from lib.dashboard_page import render_page
from tests.dashboard_test_support import CHROME, needs_node, run_harness
from tests.test_dashboard_mc_browser import _chrome, _open, _pick_view
from tests.test_dashboard_mc_shell import seeded as mc_seeded
from tests.test_dashboard_tickets import VIEW_HARNESS, _panel_body, _panel_views, _views
from tests.test_dashboard_tree_layout import _layout, _pack

seeded = mc_seeded


@pytest.mark.parametrize("available", [True, False], ids=["seeded", "unavailable"])
def test_server_tree_pane(seeded: dict, available: bool) -> None:
    html = render_page(seeded if available else dict(seeded, statechart=None), "tickets.html")
    buttons = ET.fromstring(f"<div>{_panel_views(html)}</div>")
    assert [(b.get("data-tk-view"), b.text, b.get("aria-pressed")) for b in buttons.findall("button")] == [
        ("board", "board", "true"), ("table", "table", "false"), ("tree", "tree", "false"),
    ]
    body = ET.fromstring(f"<div>{_panel_body(html, include_tree=True)}</div>")
    assert [e.get("data-pane") for e in body] == (["board", "table", "tree"] if available else [None, "tree"])
    assert html.count('id="mc-tt"') == html.count('data-pane="tree"') == 1
    pane = body.find("div[@id='mc-tt']")
    assert pane is not None and pane.get("data-pane") == "tree" and len(pane) == 0 and pane.text is None
    if not available:
        assert body.findtext("p") == "statechart unavailable"


TREE_HARNESS = VIEW_HARNESS.replace(
    "eval(script);",
    """const pane = ids['mc-tt'];
const errors = [];
let drawn = [];
let tileNodes = new Map();
const placedIn = root => {
  const out = [];
  const walk = n => {
    const cls = n.className.split(' ')[0];
    if (cls === 'mc-tt-tile' || cls === 'mc-tt-pile') {
      out.push([n.tagName, n.attrs['data-ticket'] || n.attrs['data-chain'],
        ...[n.style.left, n.style.top, n.style.width, n.style.height].map(parseFloat), n]);
    }
    n.children.forEach(walk);
  };
  walk(root);
  return out;
};
console.error = (...args) => errors.push(args.map(String).join(' '));
pane.setAttribute('data-pane', 'tree');
ids['mc-tk-body'].appendChild(pane);
eval(script);""",
).replace(
    "steps.push({view:",
    "const placed = placedIn(pane); "
    "const tiles = placed.filter(p => p[0] === 'a'); "
    "const keptTiles = tiles.filter(p => tileNodes.get(p[1]) === p[6]).map(p => p[1]); "
    "tileNodes = new Map(tiles.map(p => [p[1], p[6]])); "
    "steps.push({placed: placed.map(p => p.slice(0, 6)), keptTiles, "
    "sameTree: pane === ids['mc-tt'] && pane.parentNode === ids['mc-tk-body'], "
    "kept: pane.children.length > 0 && pane.children.every((c, i) => c === drawn[i]), "
    "drawn: (drawn = pane.children.slice()).length, "
    "errors: errors.slice(), tree: pane.html(), view:",
)

EMPTY_SENTENCE = "Nothing in this project is in progress, waiting or finished in the last day."
EMPTY_BODY = (
    "When a ticket in this project is labelled ready, its chain appears here. "
    "Finished chains leave this view the day after they finish; the Table view keeps them."
)


def _assert_tree_empty(view: dict) -> None:
    assert view["errors"] == []
    assert view["sameTree"]
    assert view["view"] == "tree"
    assert dict(view["pressed"])["tree"] == "true"
    html = view["tree"]
    assert "mc-tt-empty" in html
    assert "No chains to show" in html
    assert EMPTY_SENTENCE in html
    assert EMPTY_BODY in html
    assert "mc-tt-scroll" not in html


@needs_node
def test_tree_project_filter_and_poll(tmp_path: Path, seeded: dict) -> None:
    tree = _pack()
    ids_in_project = [c["id"] for c in tree["chains"]]
    tree["chains"][0]["more"] = 2
    tree["chains"].append(dict(tree["chains"][2], id="maxharris1/factory-extra#999"))
    ticket = dict(seeded["tickets"][0], repo="maxharris1/factory")
    snapshot = dict(seeded, tree=tree, tickets=[ticket, *seeded["tickets"]])
    missing = dict(snapshot, generated_at_epoch=snapshot["generated_at_epoch"] + 5)
    del missing["tree"]
    restored = dict(snapshot, generated_at_epoch=missing["generated_at_epoch"] + 5)
    actions = [
        ["press", ["data-tk-view", "tree"]], ["view", None],
        ["press", ["data-tk-project", "maxharris1/factory"]], ["view", None],
        ["focus", ["id", "mc-tk-search"]], ["type", "unrelated title"],
        ["press", ["data-tk-state", "stopped"]], ["view", None],
        ["poll", missing], ["view", None], ["poll", restored], ["view", None],
        ["press", ["data-tk-project", "maxharris1/cleffy"]], ["view", None],
        ["press", ["data-tk-project", ""]],
        ["poll", dict(snapshot, tree=None, generated_at_epoch=restored["generated_at_epoch"] + 5)], ["view", None],
    ]
    ids = ["mc-tk-views", "mc-tk-body", "mc-tt", "mc-tk-projects", "mc-tk-search", "mc-tk-states"]
    out = run_harness(tmp_path, TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets", ids, actions)
    views = _views(out)
    assert all(
        v["errors"] == [] and v["sameTree"] and v["view"] == "tree" and dict(v["pressed"])["tree"] == "true"
        for v in views
    )
    assert views[0]["saves"] == [["mc-tickets-view", "tree"]]
    initial, project, searched, absent, back, no_match, null = [v["tree"] for v in views]
    assert "factory-extra#999" in initial
    assert project == searched == back
    assert re.findall(r'class="mc-tt-band[^"]*" data-chain="([^"]+)"', project) == ids_in_project
    assert re.findall(r'data-col="([^"]+)"', project) == ["earlier", "last-done", "now", "ahead-1", "ahead-2"]
    assert "CHAINS OF TICKETS" in project and "Now and what is ahead." in project
    assert project.count('class="mc-tt-now"') == 1
    assert project.count('class="mc-tt-type"') == 3 and project.count('class="mc-tt-bar"') == 4
    assert project.count('class="mc-tt-label"') == project.count('class="mc-tt-count"') == 4
    assert "Publish the tree block" in project and "and 2 more" in project and "1 leftover not started" in project
    for empty in (absent, no_match, null):
        assert "No chains to show" in empty and "mc-tt-empty" in empty and "mc-tt-scroll" not in empty


@needs_node
@pytest.mark.parametrize("tree_state", ["absent", "null"])
def test_tree_empty_without_tree_block(tmp_path: Path, seeded: dict, tree_state: str) -> None:
    snapshot = dict(seeded)
    if tree_state == "absent":
        snapshot.pop("tree", None)
    else:
        snapshot["tree"] = None
    project = snapshot["tickets"][0]["repo"]
    script = render_static_assets(snapshot)["app.js"]
    ids = ["mc-tk-views", "mc-tk-body", "mc-tt", "mc-tk-projects", "mc-tk-search", "mc-tk-states"]

    clicked = _views(
        run_harness(
            tmp_path / "click",
            TREE_HARNESS,
            script,
            snapshot,
            "tickets",
            ids,
            [["press", ["data-tk-view", "tree"]], ["view", None]],
        )
    )
    assert len(clicked) == 1
    _assert_tree_empty(clicked[0])
    assert clicked[0]["saves"] == [["mc-tickets-view", "tree"]]

    restored = _views(
        run_harness(
            tmp_path / "restore",
            TREE_HARNESS,
            script,
            snapshot,
            "tickets",
            ids,
            [
                ["store", "tree"],
                ["view", None],
                ["press", ["data-tk-project", project]],
                ["view", None],
            ],
        )
    )
    assert len(restored) == 2
    for view in restored:
        _assert_tree_empty(view)
        assert view["saves"] == []


TREE_IDS = ["mc-tk-views", "mc-tk-body", "mc-tt", "mc-tk-projects", "mc-tk-search", "mc-tk-states"]


@needs_node
def test_changed_tree_poll_redraws_bands_in_place(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack())
    same = dict(snapshot, generated_at_epoch=snapshot["generated_at_epoch"] + 5)
    changed_tree = _pack()
    changed_tree["chains"][1]["name"] = "Read the clock twice"
    del changed_tree["chains"][2]
    changed = dict(same, tree=changed_tree, generated_at_epoch=same["generated_at_epoch"] + 5)
    actions = [
        ["press", ["data-tk-view", "tree"]], ["view", None],
        ["poll", same], ["view", None],
        ["poll", changed], ["view", None],
    ]
    out = run_harness(tmp_path, TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, actions)
    first, unchanged, redrawn = _views(out)
    assert all(v["errors"] == [] and v["sameTree"] and v["view"] == "tree" for v in (first, unchanged, redrawn))
    assert unchanged["kept"] and unchanged["tree"] == first["tree"]
    assert not redrawn["kept"]
    assert re.findall(r'class="mc-tt-band[^"]*" data-chain="([^"]+)"', redrawn["tree"]) == [
        c["id"] for c in changed_tree["chains"]
    ]
    assert "Read the clock twice" in redrawn["tree"] and "Record the poll time" not in redrawn["tree"]


@needs_node
def test_day_columns_draw_dividers(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack())
    script = render_static_assets(snapshot)["app.js"]
    assert script.count("{back: 0, compact: false") == 1
    script = script.replace("{back: 0, compact: false", "{back: 'all', compact: false")
    out = run_harness(tmp_path, TREE_HARNESS, script, snapshot, "tickets", TREE_IDS,
                      [["press", ["data-tk-view", "tree"]], ["view", None]])
    (view,) = _views(out)
    assert view["errors"] == []
    cols = re.findall(r'data-col="([^"]+)"', view["tree"])
    assert cols[:3] == ["day-2", "day-1", "day-0"] and cols[3] == "now"
    assert view["tree"].count('class="mc-tt-divider"') == 3


def _tiles(view: dict) -> dict[str, ET.Element]:
    root = ET.fromstring(f"<div>{view['tree']}</div>")
    return {a.get("data-ticket"): a for a in root.iter("a") if a.get("class") == "mc-tt-tile"}


@needs_node
def test_tiles_and_piles_sit_where_tree_layout_puts_them(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack())
    out = run_harness(tmp_path, TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, [["press", ["data-tk-view", "tree"]], ["view", None]])
    (view,) = _views(out)
    layout = _layout(tmp_path, _pack(), fn="treeLayout")
    assert view["errors"] == []
    assert sorted(p for p in view["placed"] if p[0] == "a") == sorted(
        ["a", t["key"], t["x"], t["y"], t["w"], t["h"]] for t in layout["tiles"])
    assert [p for p in view["placed"] if p[0] == "button"] == [
        ["button", p["chain"], p["x"], p["y"], p["w"], p["h"]] for p in layout["piles"]]
    assert len(layout["tiles"]) == 8 and len(layout["piles"]) == 2

    tiles = _tiles(view)
    looks = {key.split("#")[1]: (a.get("data-state"), a.findtext(".//span[@class='mc-tt-chip']"),
                                 a.findtext(".//b[@class='mc-tt-id']"), a.findtext(".//span[@class='mc-tt-title']"),
                                 [(c.get("data-px"), c.get("data-tint"), c.get("data-still"), c.get("data-px-key"))
                                  for c in a.iter("canvas")])
             for key, a in tiles.items()}
    assert looks["204"] == ("progress", "feature", "factory#204", "Draw the tiles",
                            [("field", "#7aa2f7", None, "maxharris1/factory#204")])
    assert looks["203"][4] == [("decay", "#9ece6a", "true", "maxharris1/factory#203")]
    assert looks["211"][:2] == ("needs-you", "bug fix")
    assert looks["211"][4] == [("static", "#ff9e64", "true", "maxharris1/factory#211")]
    assert looks["205"][4] == [("static", "#6b7399", "true", "maxharris1/factory#205")]
    assert looks["207"] == ("not-started", "leftover", "factory#207", "Fixes left by the review of #204", [])
    assert looks["231"][1] is None and looks["231"][4][0][0] == "field"
    assert tiles["maxharris1/factory#231"].find(".//*[@class='mc-tt-chip']") is None
    assert tiles["maxharris1/factory#204"].get("href") == "ticket.html#t=maxharris1%2Ffactory%23204"

    root = ET.fromstring(f"<div>{view['tree']}</div>")
    pile, _ = [b for b in root.iter("button") if b.get("class") == "mc-tt-pile"]
    assert pile.get("data-chain") == "maxharris1/factory#201"
    assert ["".join(n.itertext()) for n in pile.iter() if n.get("class") in ("mc-tt-n", "mc-tt-words", "mc-tt-hint")] \
        == ["2", "tickets done", "Show one more day back"]
    assert [(c.get("data-px"), c.get("data-still")) for c in pile.iter("canvas")] == [("decay", "true")]
    words = " ".join("".join(a.itertext()) for a in tiles.values()).lower()
    assert not re.search(r"\b(claude|codex|cursor|grok|opus|sonnet|round|building|review|waiting|ago|\d+[smh])\b",
                         words.replace("fixes left by the review of", "")), words


@needs_node
def test_a_poll_keeps_the_tiles_it_leaves_in_place(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack())
    changed_tree = _pack()
    changed_tree["chains"][1]["tickets"][1]["state"] = "progress"
    changed_tree["chains"][1]["name"] = "Read the clock twice"
    changed = dict(snapshot, tree=changed_tree, generated_at_epoch=snapshot["generated_at_epoch"] + 5)
    actions = [["press", ["data-tk-view", "tree"]], ["view", None], ["poll", changed], ["view", None]]
    out = run_harness(tmp_path, TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, actions)
    first, polled = _views(out)
    assert first["errors"] == polled["errors"] == []
    assert not polled["kept"]
    keys = {p[1] for p in polled["placed"] if p[0] == "a"}
    assert set(polled["keptTiles"]) == keys - {"maxharris1/factory#212"}
    assert _tiles(polled)["maxharris1/factory#212"].get("data-state") == "progress"


TREE_PACK = Path(__file__).parent / "fixtures/dashboard_tree/status.json"
TREE_STRIPS = r"""
Object.fromEntries([...document.querySelectorAll('#mc-tt canvas.px')]
  .map(c => [c.getAttribute('data-px-key'), c.toDataURL()]))
"""
TILE_204 = "document.querySelector('a.mc-tt-tile[data-ticket=\"maxharris1/factory#204\"]')"
needs_chrome = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")


def _open_tree(chrome, site) -> None:
    _open(chrome, site, "tickets.html")
    _pick_view(chrome, "tree")


@needs_chrome
@pytest.mark.parametrize("reduced", [False, True], ids=["motion", "reduced"])
def test_only_the_in_progress_strips_move(tmp_path: Path, reduced: bool) -> None:
    with _chrome(tmp_path, overlay=json.loads(TREE_PACK.read_text()), reduced=reduced) as (chrome, site):
        _open_tree(chrome, site)
        first = chrome.run(TREE_STRIPS)
        time.sleep(1)
        later = chrome.run(TREE_STRIPS)
    assert len(first) == 9 and "maxharris1/factory#207" not in first and len(set(first.values())) > 1
    moved = {key for key in first if later[key] != first[key]}
    assert moved == (set() if reduced else {"maxharris1/factory#204", "maxharris1/factory#231"})


@needs_chrome
def test_a_poll_that_moves_another_ticket_keeps_the_tile_and_its_strip_running(tmp_path: Path) -> None:
    with _chrome(tmp_path, overlay=json.loads(TREE_PACK.read_text()), clock=True) as (chrome, site):
        _open_tree(chrome, site)
        chrome.run(f"window.__clock = 9000; window.__tile = {TILE_204}; "
                   "window.__scroll = document.querySelector('.mc-tt-scroll'); true")
        time.sleep(0.3)
        before = chrome.run(TREE_STRIPS)
        site.snapshot["tree"]["chains"][1]["tickets"][1]["state"] = "progress"
        site.next_snapshot()
        chrome.wait_for("document.querySelector('.mc-tt-scroll') !== window.__scroll", "tree redrawn by a poll")
        time.sleep(0.3)
        after = chrome.run(TREE_STRIPS)
        kept = chrome.run(f"{TILE_204} === window.__tile && window.__tile.isConnected")
        chrome.run("window.__clock = 9500; true")
        time.sleep(0.3)
        moved = chrome.run(TREE_STRIPS)
    key = "maxharris1/factory#204"
    assert kept
    assert after[key] == before[key]
    assert moved[key] != before[key]


TILE_BOXES = r"""
(() => {
  const box = n => { const r = n.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.top),
    Math.round(r.width), Math.round(r.height)]; };
  const tile = document.querySelector('a.mc-tt-tile[data-ticket="maxharris1/factory#205"]');
  const title = tile.querySelector('.mc-tt-title'), id = tile.querySelector('.mc-tt-id');
  return {
    tile: box(tile), strip: box(tile.querySelector('canvas.px')), now: box(document.querySelector('.mc-tt-now')),
    t204: box(document.querySelector('a.mc-tt-tile[data-ticket="maxharris1/factory#204"]')),
    titleLines: Math.round(title.getBoundingClientRect().height / parseFloat(getComputedStyle(title).lineHeight)),
    titleInside: title.getBoundingClientRect().bottom <= tile.getBoundingClientRect().bottom,
    idClipped: id.scrollWidth > id.clientWidth && getComputedStyle(id).textOverflow === 'ellipsis',
    idInside: id.getBoundingClientRect().right <= tile.getBoundingClientRect().right,
    dashed: getComputedStyle(document.querySelector('a.mc-tt-tile[data-state="not-started"]')).outlineStyle,
  };
})()
"""


@needs_chrome
def test_long_titles_clip_at_two_lines_and_long_labels_end_with_an_ellipsis(tmp_path: Path) -> None:
    pack = json.loads(TREE_PACK.read_text())
    ticket = pack["tree"]["chains"][0]["tickets"][4]
    ticket["title"] = "Draw the lines between every pair of tiles that depend on each other " * 2
    ticket["label"] = "a-very-long-repository-name-for-this-test#205"
    with _chrome(tmp_path, overlay=pack) as (chrome, site):
        _open_tree(chrome, site)
        seen = chrome.run(TILE_BOXES)
    assert seen["tile"][2:] == [236, 88] and seen["t204"][2:] == [236, 88], seen
    assert seen["strip"] == [*seen["tile"][:2], 236, 12], seen
    assert seen["now"][0] < seen["t204"][0] and seen["t204"][0] + 236 < seen["now"][0] + seen["now"][2], seen
    assert seen["titleLines"] == 2 and seen["titleInside"], seen
    assert seen["idClipped"] and seen["idInside"], seen
    assert seen["dashed"] == "dashed", seen
