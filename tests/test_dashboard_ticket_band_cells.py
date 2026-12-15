from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.dashboard_test_support import needs_node
from tests.test_dashboard_story import REVISE, RUNNING, _query, _run, _running, _text
from tests.test_dashboard_ticket_band import _live_fixture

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
