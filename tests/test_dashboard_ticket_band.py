from __future__ import annotations

import re
import sqlite3
import time
from datetime import date
from pathlib import Path

from lib.dashboard_pages import story
from tests.dashboard_test_support import SHIPPED, needs_node
from tests.test_dashboard_story import JOB_PARTS, RUNNING, _fixture, _query, _run, _running, _text
from tests.test_verify_factory_skill import FEATURES_DIR, _journey_step, _lane, _section

TITLE = "Ticket band: id, title and strip of runs"


def _band(markup: str) -> dict:
    band = re.search(r'<section class="tb-band"[^>]*>(.*?)</section>', markup, re.S)
    assert band, "the ticket page opens with the band"
    body = band.group(1)
    cells = re.findall(r'<li class="(tb-cell[^"]*)"([^>]*)>(.*?)</li>', body, re.S)
    return {
        "first": markup.index('<section class="tb-band"') < markup.index('<nav class="jd-crumb"'),
        "id": _text(re.search(r'<span class="tb-id">(.*?)</span>', body, re.S).group(1)),
        "title": _text(m.group(1)) if (m := re.search(r'<span class="tb-title"[^>]*>(.*?)</span>', body, re.S)) else None,
        "cells": [{"cls": set(cls.split()), "current": 'aria-current="true"' in attrs, "text": _text(text)}
                  for cls, attrs, text in cells],
        "strip": _text(re.search(r'<ol class="tb-strip"[^>]*>(.*?)</ol>', body, re.S).group(1)),
    }


def _live_fixture(tmp_path: Path) -> dict:
    snapshot = _fixture(tmp_path)
    row = _running(snapshot)
    row["job_parts"] = JOB_PARTS
    row["flow"]["visits"][-1]["jobs"][0]["job_parts"] = JOB_PARTS
    next(t for t in snapshot["tickets"] if t["ticket_id"] == "40")["title"] = TITLE
    return snapshot


@needs_node
def test_the_band_shows_the_id_title_and_one_cell_per_job_oldest_first_then_the_steps_left(tmp_path: Path) -> None:
    band = _band(_run(tmp_path, _live_fixture(tmp_path), _query(RUNNING))["html"]["storyview"])
    assert band["first"]
    assert (band["id"], band["title"]) == ("cleffy#40", TITLE)
    runs = [c for c in band["cells"] if "tb-then" not in c["cls"]]
    assert [c["text"] for c in runs] == ["build claude", "review r1 codex", "fix claude", "review r2 codex live"]
    assert [("live" in c["cls"], c["current"]) for c in runs] == [(False, False)] * 3 + [(True, True)]
    then = [c["text"] for c in band["cells"] if "tb-then" in c["cls"]]
    assert then == list(story.BAND_THEN[story.LANE["review"]]) == ["qa", "ship"]
    assert band["cells"][len(runs):] == [c for c in band["cells"] if "tb-then" in c["cls"]]


@needs_node
def test_a_finished_run_is_not_live_and_the_newest_cell_is_current(tmp_path: Path) -> None:
    snapshot = _live_fixture(tmp_path)
    _running(snapshot)["flow"]["visits"][-1]["jobs"][0]["finished"] = True
    runs = [c for c in _band(_run(tmp_path, snapshot, _query(RUNNING))["html"]["storyview"])["cells"]
            if "tb-then" not in c["cls"]]
    assert not any("live" in c["cls"] for c in runs)
    assert [c["current"] for c in runs] == [False] * 3 + [True]


@needs_node
def test_a_qa_cell_reads_its_result(tmp_path: Path) -> None:
    snapshot = _live_fixture(tmp_path)
    job = _running(snapshot)["flow"]["visits"][3]["jobs"][0]
    job.update(action="qa", recipient="qa", qa={"result": "PASS"}, exposure={**job["exposure"], "round": "1"})
    cells = _band(_run(tmp_path, snapshot, _query(RUNNING))["html"]["storyview"])["cells"]
    assert cells[2]["text"] == "qa r1 passed"


@needs_node
def test_a_ticket_with_no_jobs_says_no_runs_yet(tmp_path: Path) -> None:
    band = _band(_run(tmp_path, _fixture(tmp_path), _query(SHIPPED))["html"]["storyview"])
    assert band["id"] == "cleffy#88"
    assert band["title"] is None
    assert band["strip"] == "no runs yet"
    assert band["cells"] == []


EMPTY_TICKET = "107"


def test_the_live_journey_opens_a_ticket_with_no_jobs_and_checks_no_runs_yet(tmp_path: Path) -> None:
    lane = _lane()
    lane.write_weeks(tmp_path, date.today())
    lane.seed_ticket_qa(tmp_path / "ticket-qa.db", tmp_path, time.time())
    with sqlite3.connect(tmp_path / "ticket-qa.db") as connection:
        counts = [connection.execute(f"SELECT COUNT(*) FROM {table} WHERE ticket_id = ?", (EMPTY_TICKET,)).fetchone()[0]
                  for table in ("tracked_tickets", "jobs", "qa_runs")]
    assert counts == [1, 0, 0], "the ticket-qa site seeds the ticket with no jobs and no QA runs"

    drive = _section((FEATURES_DIR / "dashboard-mission-control.md").read_text(encoding="utf-8"),
                     "Driving it with verify-factory")
    step = _journey_step(drive, "Ticket band")
    for token in (f"{lane.TICKET_QA_PREFIX}/ticket.html#t=maxharris1%2Ffactory%23{EMPTY_TICKET}", "`li.tb-empty`",
                  "`no runs yet`", "no `li.tb-cell` other than `li.tb-then`", "band-empty.png"):
        assert token in step, token
    assert "browser-events.json" in _journey_step(drive, "Proof")
