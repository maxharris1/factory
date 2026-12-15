from __future__ import annotations

import re
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from lib.dashboard import render_static_assets
from lib.dashboard_page import render_page
from lib.dashboard_static import read_asset
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_mc_shell import seeded as mc_seeded
from tests.test_dashboard_tickets import VIEW_HARNESS, _panel_body, _panel_views, _views
from tests.test_dashboard_tree_layout import NOW as TREE_NOW, _chain, _layout, _pack, _ticket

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
let scrollCap = null;
const realCreateElement = document.createElement;
document.createElement = tag => {
  const node = realCreateElement(tag);
  let sx = 0;
  Object.defineProperty(node, 'scrollLeft', {
    get() { return sx; },
    set(v) {
      const n = Math.max(0, Number(v) || 0);
      sx = scrollCap != null && node.className.split(' ').includes('mc-tt-scroll') ? Math.min(n, scrollCap) : n;
    },
    configurable: true,
  });
  return node;
};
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
const strokesIn = root => {
  const lines = [], arrows = [], caps = [];
  const walk = n => {
    const cls = n.className.split(' ')[0];
    if (cls === 'mc-tt-line') {
      lines.push({tag: n.tagName, cls: n.className, kind: n.attrs['data-kind'] || null,
        hidden: n.attrs['aria-hidden'] || null, x: parseFloat(n.style.left), y: parseFloat(n.style.top),
        w: parseFloat(n.style.width), h: parseFloat(n.style.height)});
    } else if (cls === 'mc-tt-arrow') {
      arrows.push({tag: n.tagName, cls: n.className, kind: n.attrs['data-kind'] || null,
        hidden: n.attrs['aria-hidden'] || null, x: parseFloat(n.style.left), y: parseFloat(n.style.top)});
    } else if (cls === 'mc-tt-cap') {
      caps.push({tag: n.tagName, cls: n.className, kind: n.attrs['data-kind'] || null,
        hidden: n.attrs['aria-hidden'] || null, x: parseFloat(n.style.left), y: parseFloat(n.style.top)});
    }
    n.children.forEach(walk);
  };
  walk(root);
  return {lines, arrows, caps};
};
const focusablesIn = root => {
  const out = [];
  const walk = n => {
    if (n.tagName === 'button') {
      if (n.attrs['data-tt-back']) out.push(['control', n.attrs['data-tt-back'], n.textContent]);
      else if (n.className.split(' ').includes('mc-tt-pile')) out.push(['pile', n.attrs['data-chain'], n.textContent]);
      else out.push(['button', n.className, n.textContent]);
    } else if (n.tagName === 'a' && 'href' in n.attrs) {
      out.push(['tile', n.attrs['data-ticket'] || n.attrs.href, n.textContent]);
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
    "    } else if (kind === 'poll') {",
    "    } else if (kind === 'scroll-set') {\n"
    "      const sc = find(pane, n => n.className.split(' ').includes('mc-tt-scroll'));\n"
    "      if (!sc) throw new Error('no .mc-tt-scroll');\n"
    "      sc.scrollLeft = arg;\n"
    "    } else if (kind === 'scroll-cap') {\n"
    "      scrollCap = arg;\n"
    "    } else if (kind === 'poll') {",
).replace(
    "steps.push({view:",
    "const placed = placedIn(pane); "
    "const strokes = strokesIn(pane); "
    "const tiles = placed.filter(p => p[0] === 'a'); "
    "const keptTiles = tiles.filter(p => tileNodes.get(p[1]) === p[6]).map(p => p[1]); "
    "tileNodes = new Map(tiles.map(p => [p[1], p[6]])); "
    "const sc = find(pane, n => n.className.split(' ').includes('mc-tt-scroll')); "
    "const say = find(pane, n => n.className.split(' ').includes('mc-tt-say')); "
    "const focusables = focusablesIn(pane); "
    "steps.push({placed: placed.map(p => p.slice(0, 6)), strokes, keptTiles, "
    "scrollLeft: sc ? sc.scrollLeft : null, say: say ? say.textContent : null, "
    "controls: focusables.filter(f => f[0] === 'control').map(f => [f[1], f[2]]), "
    "tabOrder: focusables.map(f => f[0] + ':' + f[1]), "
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
    assert "mc-tt-legend" not in html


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
    out = run_harness(tmp_path, TREE_HARNESS, script, snapshot, "tickets", TREE_IDS,
                      [["press", ["data-tk-view", "tree"]], ["press", ["data-tt-back", "all"]], ["view", None]])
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


LEGEND_INTRO = (
    "A tile is a ticket. The strip on top is green when it is done, "
    "moving while it is in progress and grey while it waits."
)
LEGEND_ITEMS = [
    ("done", "the path already done"),
    ("flow", "waiting for work in progress"),
    ("wait", "waiting for something that is also waiting"),
    ("leftover", "fixes a review left behind"),
]


@needs_node
def test_lines_arrows_and_caps_match_tree_layout(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack())
    out = run_harness(tmp_path / "folded", TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, [["press", ["data-tk-view", "tree"]], ["view", None]])
    (view,) = _views(out)
    layout = _layout(tmp_path / "folded", _pack(), fn="treeLayout")
    assert view["errors"] == []
    assert [
        {"kind": n["kind"], "x": n["x"], "y": n["y"], "w": n["w"], "h": n["h"]}
        for n in view["strokes"]["lines"]
    ] == [
        {"kind": ln["kind"], "x": ln["x"], "y": ln["y"], "w": ln["w"], "h": ln["h"]}
        for ln in layout["lines"]
    ]
    assert [
        {"kind": n["kind"], "x": n["x"], "y": n["y"]}
        for n in view["strokes"]["arrows"]
    ] == layout["arrows"]
    assert view["strokes"]["caps"] == []
    assert all(n["tag"] == "i" and n["hidden"] == "true" for n in view["strokes"]["lines"])
    assert all(n["tag"] == "i" and n["hidden"] == "true" for n in view["strokes"]["arrows"])

    root = ET.fromstring(f"<div>{view['tree']}</div>")
    timeline = root.find(".//div[@class='mc-tt-timeline']")
    assert timeline is not None
    classes = [child.get("class", "").split()[0] for child in timeline]
    assert max(i for i, c in enumerate(classes) if c in ("mc-tt-line", "mc-tt-arrow")) < min(
        i for i, c in enumerate(classes) if c in ("mc-tt-tile", "mc-tt-pile")
    )

    out_all = run_harness(tmp_path / "all", TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot,
                          "tickets", TREE_IDS,
                          [["press", ["data-tk-view", "tree"]], ["press", ["data-tt-back", "all"]], ["view", None]])
    (view_all,) = _views(out_all)
    layout_all = _layout(tmp_path / "all", _pack(), back="all", fn="treeLayout")
    assert view_all["errors"] == []
    assert len(layout_all["caps"]) == 1
    assert [
        {"kind": n["kind"], "x": n["x"], "y": n["y"]}
        for n in view_all["strokes"]["caps"]
    ] == [{"kind": c.get("kind", "done"), "x": c["x"], "y": c["y"]} for c in layout_all["caps"]]
    assert len(ET.fromstring(view_all["tree"]).findall(".//i[@class='mc-tt-cap'][@data-kind]")) == len(
        layout_all["caps"]
    )
    assert all(n["tag"] == "i" and n["hidden"] == "true" for n in view_all["strokes"]["caps"])
    timeline_all = ET.fromstring(view_all["tree"]).find(".//div[@class='mc-tt-timeline']")
    assert timeline_all is not None
    classes_all = [child.get("class", "").split()[0] for child in timeline_all]
    assert max(i for i, c in enumerate(classes_all) if c in ("mc-tt-line", "mc-tt-arrow", "mc-tt-cap")) < min(
        i for i, c in enumerate(classes_all) if c in ("mc-tt-tile", "mc-tt-pile")
    )
    assert [
        {"kind": n["kind"], "x": n["x"], "y": n["y"], "w": n["w"], "h": n["h"]}
        for n in view_all["strokes"]["lines"]
    ] == [
        {"kind": ln["kind"], "x": ln["x"], "y": ln["y"], "w": ln["w"], "h": ln["h"]}
        for ln in layout_all["lines"]
    ]
    assert [
        {"kind": n["kind"], "x": n["x"], "y": n["y"]}
        for n in view_all["strokes"]["arrows"]
    ] == layout_all["arrows"]

    rising_tree = {"days": 0, "chains": [_chain(1, "Fork", None, [
        _ticket(1, "a", "progress"), _ticket(2, "b", "progress"), _ticket(3, "c", "progress"),
        _ticket(4, "d", "waiting", (1, 3)),
    ])]}
    rising_snapshot = dict(seeded, tree=rising_tree)
    out_rising = run_harness(tmp_path / "rising", TREE_HARNESS, render_static_assets(rising_snapshot)["app.js"],
                             rising_snapshot, "tickets", TREE_IDS,
                             [["press", ["data-tk-view", "tree"]], ["view", None]])
    (view_rising,) = _views(out_rising)
    layout_rising = _layout(tmp_path / "rising", rising_tree, fn="treeLayout")
    assert view_rising["errors"] == []
    vertical_pairs = [
        (node, expected)
        for node, expected in zip(view_rising["strokes"]["lines"], layout_rising["lines"])
        if expected["h"] > expected["w"]
    ]
    assert len(vertical_pairs) == 2
    assert any(expected["up"] and "mc-tt-v" in node["cls"].split() and "mc-tt-up" in node["cls"].split()
               for node, expected in vertical_pairs)
    assert any(not expected["up"] and "mc-tt-v" in node["cls"].split() and "mc-tt-up" not in node["cls"].split()
               for node, expected in vertical_pairs)


def test_flow_lines_stop_animating_under_reduced_motion(seeded: dict) -> None:
    tree_css = read_asset("css/tickets_tree.css")
    assert ".mc-tt-line[data-kind=\"done\"]" in tree_css and "#4f7a4a" in tree_css
    assert ".mc-tt-line[data-kind=\"flow\"]" in tree_css and ".8s steps(8) infinite" in tree_css
    assert "animation-direction:reverse" in tree_css
    assert ".mc-tt-arrow" in tree_css and "border-left:8px solid" in tree_css
    assert ".mc-tt-cap" in tree_css and "width:10px;height:10px" in tree_css

    reduced = re.search(r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{([^}]*(?:\{[^}]*\}[^}]*)*)\}", tree_css)
    assert reduced is not None
    block = reduced.group(1)
    assert 'data-kind="flow"' in block and "animation:none" in block.replace(" ", "")

    app_css = render_static_assets(seeded)["app.css"]
    tail = app_css[app_css.rindex("@media (prefers-reduced-motion: reduce)") :]
    assert "animation: none !important" in tail


@needs_node
def test_legend_shows_with_chains_and_is_absent_when_empty(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack())
    empty_snapshot = dict(snapshot, tree={"days": 0, "chains": []},
                          generated_at_epoch=snapshot["generated_at_epoch"] + 5)
    actions = [
        ["press", ["data-tk-view", "tree"]], ["view", None],
        ["poll", empty_snapshot], ["view", None],
    ]
    out = run_harness(tmp_path, TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, actions)
    populated, empty = _views(out)
    assert populated["errors"] == empty["errors"] == []

    pane = ET.fromstring(populated["tree"])
    assert [child.get("class") for child in pane] == ["mc-tt-top", "mc-tt-legend", "mc-tt-scroll"]
    legend = pane.find("div[@class='mc-tt-legend']")
    assert legend is not None
    assert legend.findtext("span") == LEGEND_INTRO
    items = legend.findall("span[@class='mc-tt-legend-item']")
    assert [
        (item.find("i").get("data-kind"), "".join(item.itertext()))
        for item in items
    ] == LEGEND_ITEMS
    assert all(
        item.find("i").get("class") == "mc-tt-sample" and item.find("i").get("aria-hidden") == "true"
        for item in items
    )

    _assert_tree_empty(empty)
    assert "mc-tt-legend" not in empty["tree"]
    assert "mc-tt-sample" not in empty["tree"]
    assert LEGEND_INTRO not in empty["tree"]
    for _, words in LEGEND_ITEMS:
        assert words not in empty["tree"]


@needs_node
def test_controls_and_pile_walk_back_all_and_fold_with_scroll_to(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack(), generated_at_epoch=TREE_NOW)
    script = render_static_assets(snapshot)["app.js"]
    actions = [
        ["press", ["data-tk-view", "tree"]], ["view", None],
        ["press", ["data-tt-back", "more"]], ["view", None],
        ["press", ["data-tt-back", "all"]], ["view", None],
        ["press", ["data-tt-back", "fold"]], ["view", None],
        ["click", {"cls": "mc-tt-pile", "attr": {"data-chain": "maxharris1/factory#201"}}], ["view", None],
    ]
    out = run_harness(tmp_path / "full", TREE_HARNESS, script, snapshot, "tickets", TREE_IDS, actions)
    folded, back1, back_all, refolded, via_pile = _views(out)
    assert all(v["errors"] == [] for v in (folded, back1, back_all, refolded, via_pile))
    assert out["replaced"] == []
    assert all(v["saves"] == [["mc-tickets-view", "tree"]] for v in (folded, back1, back_all, refolded, via_pile))

    l0 = _layout(tmp_path, _pack(), back=0, fn="treeLayout")
    l1 = _layout(tmp_path, _pack(), back=1, fn="treeLayout")
    la = _layout(tmp_path, _pack(), back="all", fn="treeLayout")
    today_label = next(c["label"] for c in l1["columns"] if c["key"] == "day-0")
    oldest_label = next(c["label"] for c in la["columns"] if c["kind"] == "day")
    today_plain = today_label.removesuffix(" · today")

    assert folded["controls"] == [["more", "◂ One more day back"], ["all", "◂◂ All the way back"]]
    assert folded["say"] == "Now and what is ahead. The past is folded into a pile at the start of each chain."
    assert folded["scrollLeft"] == l0["scrollTo"]

    assert back1["controls"] == [
        ["more", "◂ One more day back"], ["all", "◂◂ All the way back"], ["fold", "Fold the past ▸"],
    ]
    assert back1["say"] == f"Back to {today_plain}. Scroll sideways."
    assert re.findall(r'data-col="([^"]+)"', back1["tree"]) == ["earlier", "day-0", "now", "ahead-1", "ahead-2"]
    assert back1["scrollLeft"] == l1["scrollTo"]

    assert back_all["controls"] == [["fold", "Fold the past ▸"]]
    assert back_all["say"] == f"All the way back to {oldest_label}, where the oldest chain began. Scroll sideways."
    assert re.findall(r'data-col="([^"]+)"', back_all["tree"]) == [
        "day-2", "day-1", "day-0", "now", "ahead-1", "ahead-2",
    ]
    assert [p for p in back_all["placed"] if p[0] == "button"] == []
    assert len(back_all["strokes"]["caps"]) == 1
    assert back_all["scrollLeft"] == la["scrollTo"]

    assert refolded["controls"] == folded["controls"]
    assert refolded["say"] == folded["say"]
    assert re.findall(r'data-col="([^"]+)"', refolded["tree"]) == [
        "earlier", "last-done", "now", "ahead-1", "ahead-2",
    ]
    assert refolded["scrollLeft"] == l0["scrollTo"]

    assert via_pile["controls"] == back1["controls"]
    assert via_pile["say"] == back1["say"]
    assert re.findall(r'data-col="([^"]+)"', via_pile["tree"]) == ["earlier", "day-0", "now", "ahead-1", "ahead-2"]
    assert via_pile["scrollLeft"] == l1["scrollTo"]

    capped_actions = [
        ["scroll-cap", 300],
        ["press", ["data-tk-view", "tree"]], ["view", None],
        ["press", ["data-tt-back", "more"]], ["view", None],
        ["press", ["data-tt-back", "all"]], ["view", None],
        ["press", ["data-tt-back", "fold"]], ["view", None],
    ]
    capped_out = run_harness(tmp_path / "capped", TREE_HARNESS, script, snapshot, "tickets", TREE_IDS, capped_actions)
    c0, c1, ca, cf = _views(capped_out)
    assert c0["scrollLeft"] == min(l0["scrollTo"], 300)
    assert c1["scrollLeft"] == min(l1["scrollTo"], 300)
    assert ca["scrollLeft"] == min(la["scrollTo"], 300) == 300
    assert cf["scrollLeft"] == min(l0["scrollTo"], 300)


@needs_node
def test_poll_with_changed_tree_keeps_back_and_scroll_left(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack())
    changed_tree = _pack()
    changed_tree["chains"][1]["tickets"][1]["state"] = "progress"
    changed_tree["chains"][1]["name"] = "Read the clock twice"
    changed = dict(snapshot, tree=changed_tree, generated_at_epoch=snapshot["generated_at_epoch"] + 5)
    changed2_tree = _pack()
    changed2_tree["chains"][2]["name"] = "Record the poll time twice"
    changed2 = dict(changed, tree=changed2_tree, generated_at_epoch=changed["generated_at_epoch"] + 5)

    actions = [
        ["press", ["data-tk-view", "tree"]], ["view", None],
        ["press", ["data-tt-back", "more"]], ["view", None],
        ["scroll-set", 140],
        ["poll", changed], ["view", None],
        ["press", ["data-tt-back", "all"]], ["view", None],
        ["scroll-set", 410],
        ["poll", changed2], ["view", None],
    ]
    out = run_harness(tmp_path, TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, actions)
    _, back1, polled1, back_all, polled_all = _views(out)
    assert all(v["errors"] == [] for v in (back1, polled1, back_all, polled_all))

    assert not polled1["kept"]
    assert polled1["say"] == back1["say"]
    assert polled1["controls"] == back1["controls"]
    assert re.findall(r'data-col="([^"]+)"', polled1["tree"]) == ["earlier", "day-0", "now", "ahead-1", "ahead-2"]
    assert polled1["scrollLeft"] == 140
    assert "Read the clock twice" in polled1["tree"]

    assert not polled_all["kept"]
    assert polled_all["say"] == back_all["say"]
    assert polled_all["controls"] == [["fold", "Fold the past ▸"]]
    assert re.findall(r'data-col="([^"]+)"', polled_all["tree"]) == [
        "day-2", "day-1", "day-0", "now", "ahead-1", "ahead-2",
    ]
    assert polled_all["scrollLeft"] == 410
    assert "Record the poll time twice" in polled_all["tree"]


@needs_node
def test_zero_days_hides_back_controls_and_pile_hint(tmp_path: Path, seeded: dict) -> None:
    tree = {
        "days": 0,
        "chains": [
            _chain(301, "Old work", "feature", [_ticket(301, "Old work", "progress", type_="feature")], older_done=2),
            _chain(310, "Fresh work", "bug fix", [
                _ticket(310, "Fresh work", "progress", type_="bug fix"),
                _ticket(311, "Follow step", "waiting", (310,), type_="bug fix"),
            ]),
        ],
    }
    snapshot = dict(seeded, tree=tree)
    actions = [
        ["press", ["data-tk-view", "tree"]], ["view", None],
        ["click", {"cls": "mc-tt-pile", "attr": {"data-chain": "maxharris1/factory#301"}}], ["view", None],
    ]
    out = run_harness(tmp_path, TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, actions)
    first, after_pile = _views(out)
    for view in (first, after_pile):
        assert view["errors"] == []
        assert view["controls"] == []
        assert view["say"] == "Now and what is ahead. The past is folded into a pile at the start of each chain."
        assert "Show one more day back" not in view["tree"]
        assert "mc-tt-hint" not in view["tree"]
        assert [p[:2] for p in view["placed"] if p[0] == "button"] == [["button", "maxharris1/factory#301"]]


@needs_node
def test_tab_order_controls_then_each_band_pile_and_tiles_left_to_right(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack())
    actions = [
        ["press", ["data-tk-view", "tree"]], ["view", None],
        ["press", ["data-tt-back", "more"]], ["view", None],
        ["press", ["data-tt-back", "all"]], ["view", None],
    ]
    out = run_harness(tmp_path, TREE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, actions)
    folded, back1, back_all = _views(out)
    assert folded["errors"] == back1["errors"] == back_all["errors"] == []

    def short(order: list[str]) -> list[str]:
        return [item.replace("maxharris1/factory", "") for item in order]

    assert short(folded["tabOrder"]) == [
        "control:more", "control:all",
        "pile:#201", "tile:#203", "tile:#204", "tile:#205", "tile:#207", "tile:#206",
        "tile:#211", "tile:#212",
        "tile:#231",
        "pile:#221",
    ]
    assert short(back1["tabOrder"]) == [
        "control:more", "control:all", "control:fold",
        "pile:#201", "tile:#203", "tile:#204", "tile:#205", "tile:#207", "tile:#206",
        "tile:#211", "tile:#212",
        "tile:#231",
        "tile:#221", "tile:#222",
    ]
    assert short(back_all["tabOrder"]) == [
        "control:fold",
        "tile:#201", "tile:#202", "tile:#203", "tile:#204", "tile:#205", "tile:#207", "tile:#206",
        "tile:#211", "tile:#212",
        "tile:#231",
        "tile:#221", "tile:#222",
    ]

    tree_css = read_asset("css/tickets_tree.css")
    assert ".mc-tt-head-inner" in tree_css and "position:sticky" in tree_css and "left:246px" in tree_css
    assert ".mc-tt-btn:focus-visible" in tree_css
    assert ".mc-tt-pile:focus-visible" in tree_css
    assert ".mc-tt-tile:focus-visible" in tree_css
    assert '.mc-tt-tile[data-state="not-started"]:focus-visible' in tree_css


PHONE_HARNESS = TREE_HARNESS.replace(
    "eval(script);",
    "const phone = {media: '', matches: true, listeners: [],\n"
    "  addEventListener(type, fn) { if (type === 'change') phone.listeners.push(fn); }};\n"
    "global.matchMedia = media => { phone.media = media; return phone; };\n"
    "eval(script);",
    1,
).replace(
    "    } else if (kind === 'poll') {",
    "    } else if (kind === 'phone') {\n"
    "      phone.matches = arg;\n"
    "      phone.listeners.forEach(fn => fn({matches: arg, media: phone.media}));\n"
    "    } else if (kind === 'poll') {",
    1,
)


def _bands(view: dict) -> list[ET.Element]:
    root = ET.fromstring(f"<div>{view['tree']}</div>")
    return [n for n in root.iter("div") if n.get("class", "").split()[:1] == ["mc-tt-band"]]


def _css_rules(selector_part: str) -> str:
    css = read_asset("css/tickets_tree.css")
    return "".join(body for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css) if selector_part in sel)


@needs_node
def test_under_700_wide_draws_label_strips_and_redraws_across_the_breakpoint(tmp_path: Path, seeded: dict) -> None:
    snapshot = dict(seeded, tree=_pack(), generated_at_epoch=TREE_NOW)
    actions = [["press", ["data-tk-view", "tree"]], ["view", None], ["phone", False], ["view", None],
               ["phone", True], ["view", None]]
    out = run_harness(tmp_path, PHONE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, actions)
    phone, wide, back = _views(out)
    compact = _layout(tmp_path, _pack(), compact=True, fn="treeLayout")
    full = _layout(tmp_path, _pack(), fn="treeLayout")
    assert phone["errors"] == wide["errors"] == back["errors"] == []

    for view, layout in ((phone, compact), (wide, full), (back, compact)):
        assert sorted(p for p in view["placed"] if p[0] == "a") == sorted(
            ["a", t["key"], t["x"], t["y"], t["w"], t["h"]] for t in layout["tiles"])
        assert view["scrollLeft"] == layout["scrollTo"]
    assert {p[4] for p in phone["placed"]} == {208}

    assert "CHAINS OF TICKETS" not in phone["tree"] and "CHAINS OF TICKETS" in wide["tree"]
    assert "mc-tt-compact" in phone["tree"] and "mc-tt-compact" not in wide["tree"]
    labels = [band.find("div[@class='mc-tt-label']") for band in _bands(phone)]
    assert labels[0].findtext("div[@class='mc-tt-name']") == "Publish the tree block"
    first = labels[0].find("div[@class='mc-tt-stats']")
    assert [c.get("class") for c in first] == ["mc-tt-bar", "mc-tt-count"]
    assert first.findtext("div[@class='mc-tt-count']").startswith("3 of 6 done")
    assert not any(lab.find(".//span[@class='mc-tt-type']") is not None for lab in labels)
    wide_first = _bands(wide)[0].find("div[@class='mc-tt-label']")
    assert [c.get("class") for c in wide_first.find("div[@class='mc-tt-stats']")] == [
        "mc-tt-type", "mc-tt-bar"]


@needs_node
def test_a_long_chain_name_under_700_wide_is_one_line_with_an_ellipsis(tmp_path: Path, seeded: dict) -> None:
    long_name = "Publish the tree block " + "and keep every chain readable on a phone " * 4
    tree = _pack()
    tree["chains"][0]["name"] = long_name
    snapshot = dict(seeded, tree=tree, generated_at_epoch=TREE_NOW)
    out = run_harness(tmp_path, PHONE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                      TREE_IDS, [["press", ["data-tk-view", "tree"]], ["view", None]])
    (view,) = _views(out)
    label = _bands(view)[0].find("div[@class='mc-tt-label']")
    assert label.findtext("div[@class='mc-tt-name']") == long_name
    name_rules = _css_rules(".mc-tt-compact .mc-tt-name")
    for declaration in ("white-space:nowrap", "overflow:hidden", "text-overflow:ellipsis", "display:block"):
        assert declaration in name_rules
    assert "max-width:100cqw" in _css_rules(".mc-tt-compact .mc-tt-label")
    assert "container-type:inline-size" in _css_rules(".mc-tk-body .mc-tt-compact")
