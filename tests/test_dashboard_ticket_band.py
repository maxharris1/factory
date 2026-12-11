from __future__ import annotations

import re
import sqlite3
import time
from datetime import date
from pathlib import Path

from lib.dashboard_pages import story
from tests.dashboard_test_support import SHIPPED, needs_node
from tests.test_dashboard_story import JOB_PARTS, RECORD, RUNNING, _fixture, _query, _run, _running, _text, _with_ci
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


def _state(markup: str) -> list[tuple[str, set[str]]]:
    line = re.search(r'<div class="tb-state">(.*?)</div>', markup, re.S)
    assert line, "the band holds a state line"
    say = re.search(r'<span class="(tb-say[^"]*)">(.*?)</span>', line.group(1), re.S)
    facts = re.findall(r'<(?:span|button) class="tb-fact[^"]*"[^>]*><span class="tb-label">(.*?)</span>'
                       r'<span class="([^"]*)">(.*?)</span>',
                       line.group(1), re.S)
    return [(_text(say.group(2)), set(say.group(1).split()) - {"tb-say"})] + [
        (f"{_text(label)} {_text(fact)}", set(cls.split()) - {"tb-val"}) for label, cls, fact in facts]


def _ticket(snapshot: dict, ticket_id: str) -> dict:
    return next(t for t in snapshot["tickets"] if t["ticket_id"] == ticket_id)


@needs_node
def test_the_state_line_reads_the_state_journey_ci_next_qa_and_cost_with_no_tint_when_healthy(tmp_path: Path) -> None:
    snapshot = _with_ci(_live_fixture(tmp_path), "601")
    _ticket(snapshot, "40")["spend"]["cost_usd"] = 3.104
    snapshot["ticket_records"][RUNNING]["qa"] = [{"result": "PASS"}]
    line = _state(_run(tmp_path, snapshot, _query(RUNNING))["html"]["storyview"])
    assert line == [("Review, round 2 of 3", set()), ("journey 1h 23m", set()), ("CI 1 passed", set()),
                    ("what can happen next 2 steps to ship", set()), ("QA passed", set()),
                    ("cost so far $3.10", set())]


@needs_node
def test_failing_ci_and_a_failed_qa_are_tinted(tmp_path: Path) -> None:
    snapshot = _with_ci(_live_fixture(tmp_path), "601")
    snapshot["ci_lane"]["cards"][RUNNING]["progress"]["failed"] = 2
    snapshot["ticket_records"][RUNNING]["qa"] = [{"result": "FAIL"}, {"result": "PASS"}]
    line = dict(_state(_run(tmp_path, snapshot, _query(RUNNING))["html"]["storyview"]))
    assert (line["CI 2 failed"], line["QA failed"]) == ({"tb-bad"}, {"tb-bad"})


@needs_node
def test_a_wait_on_a_person_tints_the_sentence_and_a_ticket_with_no_qa_run_says_not_run_yet(tmp_path: Path) -> None:
    line = _state(_run(tmp_path, _fixture(tmp_path), _query(RECORD["idle"]))["html"]["storyview"])
    assert line[0] == ("Waiting on you: question", {"tb-wait"})
    assert ("QA not run yet", set()) in line
    assert [cls for _, cls in line[1:]] == [set()] * 5


@needs_node
def test_a_qa_run_with_no_result_yet_reads_its_state(tmp_path: Path) -> None:
    snapshot = _live_fixture(tmp_path)
    snapshot["ticket_records"][RUNNING]["qa"] = [{"result": None, "state": "running"}]
    assert ("QA running", set()) in _state(_run(tmp_path, snapshot, _query(RUNNING))["html"]["storyview"])


@needs_node
def test_a_shipped_ticket_reads_its_whole_journey_and_nothing_next(tmp_path: Path) -> None:
    line = _state(_run(tmp_path, _fixture(tmp_path), _query(SHIPPED))["html"]["storyview"])
    assert line == [("Merged", set()), ("journey 1h 30m", set()), ("CI no CI", set()),
                    ("what can happen next shipped", set()), ("QA not run yet", set()),
                    ("cost so far no reading", set())]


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


SECTIONS = ("journey", "checks", "next")


def _sections(tmp_path: Path, clicks: list[str], poll: bool = False) -> dict:
    tmp_path.mkdir(exist_ok=True)
    actions = [["click", {"attr": {"data-band": name}}] for name in clicks] + ([["poll", {}]] if poll else [])
    markup = _run(tmp_path, _with_ci(_live_fixture(tmp_path), "601"), _query(RUNNING), actions)["html"]["storyview"]
    band, rest = markup.split('<nav class="jd-crumb"', 1)
    toggles = dict(re.findall(r'<button class="tb-fact tb-toggle" data-band="(\w+)" type="button" aria-expanded="(\w+)">',
                              band))
    shown = re.findall(r'<section class="jd-panel[^"]*" data-sec="(\w+)"[^>]*?( hidden)?>', band)
    return {"toggles": toggles, "open": [sec for sec, hidden in shown if not hidden],
            "in_band": [sec for sec, _ in shown], "outside": re.findall(r'data-sec="(journey|checks|next)"', rest)}


@needs_node
def test_the_journey_checks_and_next_panels_live_closed_in_the_band(tmp_path: Path) -> None:
    seen = _sections(tmp_path, [])
    assert seen["in_band"] == list(SECTIONS)
    assert seen["outside"] == []
    assert seen["open"] == []
    assert seen["toggles"] == dict.fromkeys(SECTIONS, "false")


@needs_node
def test_opening_a_section_closes_the_other_and_a_second_click_closes_it(tmp_path: Path) -> None:
    assert _sections(tmp_path / "one", ["journey"])["open"] == ["journey"]
    seen = _sections(tmp_path / "two", ["journey", "checks"])
    assert seen["open"] == ["checks"]
    assert seen["toggles"] == {"journey": "false", "checks": "true", "next": "false"}
    assert _sections(tmp_path / "again", ["next", "next"])["open"] == []


@needs_node
def test_the_open_section_survives_the_poll(tmp_path: Path) -> None:
    seen = _sections(tmp_path, ["journey", "checks"], poll=True)
    assert seen["open"] == ["checks"]
    assert seen["toggles"]["checks"] == "true"


@needs_node
def test_each_section_holds_the_panel_it_held_before(tmp_path: Path) -> None:
    markup = _run(tmp_path, _with_ci(_live_fixture(tmp_path), "601"), _query(RUNNING))["html"]["storyview"]
    band = markup.split('<nav class="jd-crumb"', 1)[0]
    assert '<canvas class="jd-journey"' in band
    assert "Checks on PR #601" in band
    assert "What can happen next" in band and 'class="jd-next"' in band
