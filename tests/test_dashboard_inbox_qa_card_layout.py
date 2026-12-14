import copy
import html
import json
import re
from pathlib import Path

import pytest

from lib.dashboard import inbox_json, render_static_assets, snapshot_text, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_inbox_packets import QA_RUN, REPO, WAITING
from tests.test_dashboard_inbox_qa_card import DETAIL, QA_HARNESS, _snapshot
from tests.test_dashboard_qa_run import QA_SESSION


def _shot(scenario: str, exists: bool = True) -> dict:
    return {"lane_no": 1, "path": f"lane-1/{scenario}/after-screenshot.png", "exists": exists,
            "url": f"/qa/runs/{QA_RUN}/lane-1/{scenario}/after-screenshot.png"}


def _detail(**files: list[dict]) -> dict:
    detail = copy.deepcopy(DETAIL)
    detail["head_sha_short"] = "3c9e1f2"
    for scenario in detail["scenarios"]:
        scenario["asked_lane_no"] = 1
        scenario["files"] = files.get(scenario["id"].replace("-", "_"), [_shot(scenario["id"])])
    return detail


def _card(tmp_path: Path, detail: dict) -> tuple[dict, dict]:
    snapshot = _snapshot(tmp_path)
    status = json.loads(snapshot_text(snapshot, "status.json"))
    api = {"/api/session": QA_SESSION, f"/api/qa/runs/{QA_RUN}": {"status": 200, "body": detail},
           "inbox.json": {"status": 200, "body": json.loads(inbox_json(snapshot))}}
    page = ["snap", ["in-list", "in-card"]]
    actions = [["settle", None], page, ["click", {"attr": {"data-key": f"{REPO}#{WAITING}"}}], ["settle", None], page]
    out = run_harness(tmp_path, QA_HARNESS, render_static_assets(snapshot)["app.js"], status, "inbox",
                      ["in-list", "in-card", "in-toast"], actions, tickets=tickets_json(snapshot), evals=api)
    before, after = [html.unescape("".join(step["snap"].values())) for step in out["steps"] if "snap" in step]
    return before, after


def _blocks(card: str) -> dict[str, str]:
    found = re.findall(r'<div class="in-qa-block">(.*?)(?=<div class="in-qa-block">|</div></div><a )', card)
    return {re.search(r'class="qa-id [a-z]+">([^<]+)<', block).group(1): block for block in found}


@needs_node
def test_images_are_requested_only_after_the_card_is_selected(tmp_path: Path) -> None:
    before, after = _card(tmp_path, _detail())
    assert "<img" not in before and "/qa/runs/" not in before.replace(f'href="/qa/runs/{QA_RUN}"', "")
    shots = re.findall(r'<img src="([^"]+)"', after)
    assert shots == [f"/qa/runs/{QA_RUN}/lane-1/{s}/after-screenshot.png" for s in ("qa-2", "qa-4")]


@needs_node
@pytest.mark.parametrize("files", [[], [_shot("qa-4", exists=False)]], ids=["no file", "recycled"])
def test_a_scenario_without_a_screenshot_has_no_image(tmp_path: Path, files: list[dict]) -> None:
    _, after = _card(tmp_path, _detail(qa_4=files))
    blocks = _blocks(after)
    assert list(blocks) == ["qa-2", "qa-4"]
    assert blocks["qa-2"].count("<img") == 1
    assert "<img" not in blocks["qa-4"] and "in-qa-frame" not in blocks["qa-4"]
    assert "Hard to judge." in blocks["qa-4"]


@needs_node
def test_the_card_leads_with_the_run_view_sentence_and_head(tmp_path: Path) -> None:
    _, after = _card(tmp_path, _detail())
    card = after[after.index('<div class="in-qa">'):]
    order = [">FAIL</span>", "2 of 4 verified", "head 3c9e1f2", '<p class="qa-says">', "1 scenario failed",
             "1 needs your eyes.", 'class="in-qa-block"', ">Open the QA run</a>"]
    assert [card.index(part) for part in order] == sorted(card.index(part) for part in order)
    assert ">Open the QA run</a></div>" in card


@needs_node
def test_an_all_verified_run_shows_the_sentence_only(tmp_path: Path) -> None:
    detail = _detail()
    detail["verdict"] = "PASS"
    for scenario in detail["scenarios"]:
        scenario["result"] = "verified"
    _, after = _card(tmp_path, detail)
    assert '<p class="qa-says">All 4 scenarios verified.</p>' in after
    assert "in-qa-block" not in after and "<img" not in after
