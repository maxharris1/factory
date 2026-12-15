from __future__ import annotations

import re
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from lib.dashboard import render_static_assets
from lib.dashboard_page import render_page
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_mc_shell import seeded as mc_seeded
from tests.test_dashboard_tickets import VIEW_HARNESS, _panel_body, _panel_views, _views
from tests.test_dashboard_tree_layout import _pack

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
console.error = (...args) => errors.push(args.map(String).join(' '));
pane.setAttribute('data-pane', 'tree');
ids['mc-tk-body'].appendChild(pane);
eval(script);""",
).replace(
    "steps.push({view:",
    "steps.push({sameTree: pane === ids['mc-tt'] && pane.parentNode === ids['mc-tk-body'], "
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
    assert re.findall(r'data-chain="([^"]+)"', project) == ids_in_project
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
