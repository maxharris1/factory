from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

import pytest

from lib import dashboard_cli
from lib.dashboard import collect_snapshot
from scripts.verify_dashboard import FAILED_QA_CELL
from tests.dashboard_test_support import needs_node
from tests.test_dashboard import NOW, add_ticket, seeded
from tests.test_dashboard_story import REVISE, RUNNING, _query, _run, _running, _text
from tests.test_dashboard_ticket_band import _live_fixture
from tests.test_verify_factory_skill import FEATURES_DIR, _lane

APPROVE = {**REVISE, "text": "VERDICT: APPROVE", "parsed": {"kind": "verdict", "verdict": "APPROVE", "findings": []}}


def _band(out: dict) -> str:
    return re.search(r'<section class="tb-band".*?</ol>', out["html"]["storyview"], re.S).group(0)


def _links(band: str) -> list[tuple[str, str]]:
    head = re.search(r'<div class="tb-head">(.*?)</div>', band, re.S).group(1)
    found = re.findall(r'<a href="([^"]*)" rel="noopener noreferrer" target="_blank">(.*?)</a>', head)
    return [(text, href) for href, text in found]


def _cells(band: str) -> list[str]:
    return re.findall(r'<li class="tb-cell[^"]*"[^>]*>(.*?)</li>', band, re.S)


def _ticket(snapshot: dict, **fields: object) -> None:
    for row in [_running(snapshot), *(t for t in snapshot["tickets"] if t["ticket_id"] == "40")]:
        row.update(fields)


@needs_node
def test_the_first_row_links_the_issue_and_the_pr_on_github(tmp_path: Path) -> None:
    snapshot = _live_fixture(tmp_path)
    _ticket(snapshot, source="#12")
    assert _links(_band(_run(tmp_path, snapshot, _query(RUNNING)))) == [
        ("issue ↗", "https://github.com/maxharris1/cleffy/issues/12"),
        ("PR #40 ↗", "https://github.com/maxharris1/cleffy/pull/40"),
    ]


@needs_node
def test_a_ticket_with_no_pr_links_its_issue_only(tmp_path: Path) -> None:
    snapshot = _live_fixture(tmp_path)
    _ticket(snapshot, source=None, pr=None)
    assert _links(_band(_run(tmp_path, snapshot, _query(RUNNING)))) == [
        ("issue ↗", "https://github.com/maxharris1/cleffy/issues/40"),
    ]


@needs_node
def test_a_cell_reads_action_round_then_tinted_harness_then_one_fact(tmp_path: Path) -> None:
    snapshot = _live_fixture(tmp_path)
    jobs = [v["jobs"][0] for v in _running(snapshot)["flow"]["visits"] if v["jobs"]]
    jobs[0]["elapsed_seconds"] = 41 * 60 + 7
    cells = _cells(_band(_run(tmp_path, snapshot, _query(RUNNING))))
    assert [_text(c) for c in cells[:4]] == ["build claude · 41m", "review 1 codex", "fix claude", "review 2 codex · live"]
    assert '<span class="tb-who claude"> claude</span>' in cells[0]
    assert '<span class="tb-who codex"> codex</span>' in cells[1]
    assert re.search(r'<span class="tb-dot"[^>]*></span>review 2', cells[3])
    assert '<span class="tb-end tb-live"> · live</span>' in cells[3]


@needs_node
@pytest.mark.parametrize(("verdict", "fact", "flagged"), [(REVISE, "changes asked", True), (APPROVE, "approved", False)])
def test_a_finished_review_reads_its_verdict(tmp_path: Path, verdict: dict, fact: str, flagged: bool) -> None:
    snapshot = _live_fixture(tmp_path)
    review = _running(snapshot)["flow"]["visits"][2]["jobs"][0]
    review.update(verdict="9002", elapsed_seconds=600)
    out = _run(tmp_path, snapshot, _query(RUNNING), [["settle", None]], {"/api/ask": {"status": 200, "body": verdict}})
    cell = _cells(_band(out))[1]
    assert _text(cell) == f"review 1 codex · {fact}"
    assert ("tb-flag" in cell) is flagged


@needs_node
@pytest.mark.parametrize(("result", "fact", "flagged"), [("PASS", "passed", False), ("FAIL", "failed", True)])
def test_a_qa_cell_reads_its_round_and_result(tmp_path: Path, result: str, fact: str, flagged: bool) -> None:
    snapshot = _live_fixture(tmp_path)
    job = _running(snapshot)["flow"]["visits"][3]["jobs"][0]
    job.update(action="qa", recipient="qa", qa={"result": result}, elapsed_seconds=300,
               exposure={**job["exposure"], "round": "1"})
    cell = _cells(_band(_run(tmp_path, snapshot, _query(RUNNING))))[2]
    assert _text(cell) == f"qa 1 · {fact}"
    assert ("tb-flag" in cell) is flagged


def _linear_snapshot(tmp_path: Path, pr: int | None) -> dict:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "OPS-60", tracker="linear")
    snapshot = collect_snapshot(db, log, now=NOW)
    for row in snapshot["tickets"]:
        if row["ticket_id"] == "OPS-60":
            row["pr"] = pr
    return snapshot


@needs_node
@pytest.mark.parametrize(("pr", "links"), [
    (None, [("issue ↗", "https://linear.app/issue/OPS-60")]),
    (41, [("issue ↗", "https://linear.app/issue/OPS-60"), ("PR #41 ↗", "https://github.com/maxharris1/cleffy/pull/41")]),
])
def test_a_linear_ticket_links_its_linear_issue_then_any_pr(tmp_path: Path, pr: int | None, links: list) -> None:
    out = _run(tmp_path, _linear_snapshot(tmp_path, pr), _query("maxharris1/cleffy#OPS-60"))
    assert _links(_band(out)) == links


def _lane_snapshot(run: Path, drawer: bool) -> dict:
    lane, now = _lane(), time.time()
    run.mkdir(parents=True)
    queue = lane.seed(run, now)
    if drawer:
        lane.seed_drawer_jobs(queue, run.resolve(), now)
        lane.seed_held_qa(queue, run.resolve(), now)
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")
    return dashboard_cli.collect(run / "orch.db", now=now, evals_dir=run / "evals", refresh_seconds=config.refresh_seconds,
                                 job_states=job_states, poll_seconds=poll_seconds, orch=orch)


def _picks(tmp_path: Path, snapshot: dict, ticket: str) -> list[str]:
    band = _band(_run(tmp_path, snapshot, _query(f"maxharris1/factory#{ticket}")))
    return [_text(a) for a in re.findall(r'<a class="tb-pick"[^>]*>(.*?)</a>', band, re.S)]


@needs_node
def test_the_qa_journeys_name_strip_cells_the_lane_seeds_render(tmp_path: Path) -> None:
    lane = _lane_snapshot(tmp_path / "lane", drawer=False)
    drawer = _lane_snapshot(tmp_path / "drawer", drawer=True)
    rendered = {"4": _picks(tmp_path, lane, "4"), "5": _picks(tmp_path, lane, "5"), "7": _picks(tmp_path, drawer, "7")}
    assert rendered == {"4": ["build 1 claude", "review 1 codex", "fix 1 claude · live"],
                        "5": ["qa 1 · passed"], "7": ["qa 1 · blocked", FAILED_QA_CELL]}
    guides = {name: (FEATURES_DIR / f"{name}.md").read_text(encoding="utf-8")
              for name in ("dashboard-mission-control", "dashboard-qa-run", "dashboard-qa-lane")}
    for cell in rendered["4"] + rendered["5"]:
        assert f"`{cell}`" in guides["dashboard-mission-control"], cell
    for name in ("dashboard-qa-run", "dashboard-qa-lane"):
        assert f"`{FAILED_QA_CELL}`" in guides[name], name
