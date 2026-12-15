import json
import time
import urllib.request
from pathlib import Path

import pytest

from tests.test_qa_dashboard_lane import _load_lane, boot, ready_url

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "dashboard_tree"
REPO = "maxharris1/factory"
STATES = {"done", "progress", "needs-you", "waiting", "not-started"}
TYPES = {"feature", "bug fix", "refactor", "perf", "docs", None}

SEEDED = {
    "#201": [
        (201, "Publish the tree block", "done", 2, []),
        (202, "Lay out the columns", "done", 1, [201]),
        (203, "Lay out the rows", "done", 0, [202]),
        (204, "Draw the tiles", "progress", None, [203]),
        (205, "Draw the lines", "waiting", None, [204]),
        (206, "Add the controls", "waiting", None, [205]),
        (207, "Fixes left by the review of #204", "not-started", None, [204]),
    ],
    "#211": [
        (211, "Read the clock once per poll", "needs-you", None, []),
        (212, "Show the poll time on Machine", "waiting", None, [211]),
    ],
    "#231": [
        (231, "Record the poll time", "progress", None, []),
    ],
    "#221": [
        (221, "Rename the report columns", "done", 0, []),
        (222, "Drop the unused report totals", "done", 0, [221]),
    ],
}
CHAIN_TYPES = {"#201": "feature", "#211": "bug fix", "#231": None, "#221": "refactor"}


def _tree(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["tree"]


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def test_the_tree_pack_holds_the_seeded_chains() -> None:
    tree = _tree("status.json")
    assert tree["days"] == 3
    assert [chain["id"] for chain in tree["chains"]] == [f"{REPO}{root}" for root in SEEDED]
    for chain, (root, rows) in zip(tree["chains"], SEEDED.items()):
        assert chain["type"] == CHAIN_TYPES[root]
        assert [
            (t["key"], t["title"], t["state"], t["done_days_ago"], t["depends_on"]) for t in chain["tickets"]
        ] == [
            (f"{REPO}#{n}", title, state, days, [f"{REPO}#{d}" for d in deps])
            for n, title, state, days, deps in rows
        ]
    assert _tree("empty.json") == {"days": 0, "chains": []}


@pytest.mark.parametrize("name", ["status.json", "empty.json"])
def test_the_tree_pack_matches_the_readme_shape(name: str) -> None:
    tree = _tree(name)
    done_days = []
    for chain in tree["chains"]:
        keys = {t["key"] for t in chain["tickets"]}
        roots = [t for t in chain["tickets"] if not t["depends_on"]]
        assert chain["id"] == roots[0]["key"]
        assert chain["name"] == roots[0]["title"]
        assert chain["more"] == len(roots) - 1 == 0
        assert chain["older_done"] == 0
        assert chain["type"] in TYPES
        for ticket in chain["tickets"]:
            number = ticket["key"].removeprefix(f"{REPO}#")
            assert ticket["address"] == ticket["key"]
            assert ticket["label"] == f"factory#{number}"
            assert ticket["state"] in STATES
            assert set(ticket["depends_on"]) <= keys - {ticket["key"]}
            assert ticket["leftover"] is (number == "207")
            assert ticket["type"] == (None if ticket["leftover"] else chain["type"])
            if ticket["state"] == "done":
                assert isinstance(ticket["done_days_ago"], int)
                done_days.append(ticket["done_days_ago"])
            else:
                assert ticket["done_days_ago"] is None
    assert tree["days"] == (1 + max(done_days) if done_days else 0)


def test_the_default_boot_serves_the_tree_sites(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        before: list[str] = []
        url = ready_url(process, before=before)
        tree_page = f"{url}tickets-tree/tickets.html"
        empty_page = f"{url}tickets-tree-empty/tickets.html"
        assert f"tickets tree: {tree_page}" in before
        assert f"tickets tree empty: {empty_page}" in before

        for page, name in ((tree_page, "status.json"), (empty_page, "empty.json")):
            status_url = page.replace("tickets.html", "status.json")
            served = _get_json(status_url)
            assert served["tree"] == _tree(name)
            time.sleep(0.05)
            with urllib.request.urlopen(page, timeout=5) as response:
                assert response.status == 200
            assert _get_json(status_url)["generated_at_epoch"] > served["generated_at_epoch"]

        assert _get_json(f"{url}status.json").get("tree") != _tree("status.json")
        repos = _get_json(f"{url}inbox-repos/status.json")
        assert repos["tickets"] == json.loads(lane.REPOS_PACK.read_text(encoding="utf-8"))["tickets"]
        assert repos.get("tree") is None
    finally:
        process.kill()
        process.wait(timeout=10)
