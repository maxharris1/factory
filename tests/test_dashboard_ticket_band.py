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
        "first": markup.index('<section class="tb-band"') < markup.index('<section class="tk-view"'),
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
    assert [c["text"] for c in runs] == ["build claude", "review 1 codex", "fix claude", "review 2 codex · live"]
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
    assert cells[2]["text"] == "qa 1 · passed"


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
    say = re.search(r'<(?:span|button) class="(tb-say[^"]*)"[^>]*>(.*?)</(?:span|button)>', line.group(1), re.S)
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
                    ("what can happen next 2 steps to ship", set()), ("project context 4 jobs", set()), ("QA passed", set()),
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
    assert [cls for _, cls in line[1:]] == [set()] * 6


@needs_node
def test_a_qa_run_with_no_result_yet_reads_its_state(tmp_path: Path) -> None:
    snapshot = _live_fixture(tmp_path)
    snapshot["ticket_records"][RUNNING]["qa"] = [{"result": None, "state": "running"}]
    assert ("QA running", set()) in _state(_run(tmp_path, snapshot, _query(RUNNING))["html"]["storyview"])


@needs_node
def test_a_shipped_ticket_reads_its_whole_journey_and_nothing_next(tmp_path: Path) -> None:
    line = _state(_run(tmp_path, _fixture(tmp_path), _query(SHIPPED))["html"]["storyview"])
    assert line == [("Merged", set()), ("journey 1h 30m", set()), ("CI no CI", set()),
                    ("what can happen next shipped", set()), ("project context unavailable", set()),
                    ("QA not run yet", set()),
                    ("cost so far no reading", set())]


EMPTY_TICKET = "107"


def _mission_control_step(name: str) -> str:
    drive = _section((FEATURES_DIR / "dashboard-mission-control.md").read_text(encoding="utf-8"),
                     "Driving it with verify-factory")
    return _journey_step(drive, name)


def test_the_live_journey_opens_a_ticket_with_no_jobs_and_checks_no_runs_yet(tmp_path: Path) -> None:
    lane = _lane()
    lane.write_weeks(tmp_path, date.today())
    lane.seed_ticket_qa(tmp_path / "ticket-qa.db", tmp_path, time.time())
    with sqlite3.connect(tmp_path / "ticket-qa.db") as connection:
        counts = [connection.execute(f"SELECT COUNT(*) FROM {table} WHERE ticket_id = ?", (EMPTY_TICKET,)).fetchone()[0]
                  for table in ("tracked_tickets", "jobs", "qa_runs")]
    assert counts == [1, 0, 0], "the ticket-qa site seeds the ticket with no jobs and no QA runs"

    step = _mission_control_step("Ticket band")
    for token in (f"{lane.TICKET_QA_PREFIX}/ticket.html#t=maxharris1%2Ffactory%23{EMPTY_TICKET}", "`li.tb-empty`",
                  "`no runs yet`", "no `li.tb-cell` other than `li.tb-then`", "band-empty.png"):
        assert token in step, token
    assert "browser-events.json" in _mission_control_step("Proof")


SECTIONS = ("journey", "checks", "next", "context")


def _sections(tmp_path: Path, clicks: list[str], poll: bool = False) -> dict:
    tmp_path.mkdir(exist_ok=True)
    actions = [["click", {"attr": {"data-band": name}}] for name in clicks] + ([["poll", {}]] if poll else [])
    markup = _run(tmp_path, _with_ci(_live_fixture(tmp_path), "601"), _query(RUNNING), actions)["html"]["storyview"]
    band, rest = markup.split('<section class="tk-view"', 1)
    toggles = dict(re.findall(r'<button class="tb-fact tb-toggle" data-band="(\w+)" type="button" aria-expanded="(\w+)">',
                              band))
    shown = re.findall(r'<section class="jd-panel[^"]*" data-sec="(\w+)"[^>]*?( hidden)?>', band)
    return {"toggles": toggles, "open": [sec for sec, hidden in shown if not hidden],
            "in_band": [sec for sec, _ in shown], "outside": re.findall(r'data-sec="(journey|checks|next|context)"', rest)}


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
    assert seen["toggles"] == {"journey": "false", "checks": "true", "next": "false", "context": "false"}
    assert _sections(tmp_path / "again", ["next", "next"])["open"] == []


@needs_node
def test_the_open_section_survives_the_poll(tmp_path: Path) -> None:
    seen = _sections(tmp_path, ["journey", "checks"], poll=True)
    assert seen["open"] == ["checks"]
    assert seen["toggles"]["checks"] == "true"


@needs_node
def test_each_section_holds_the_panel_it_held_before(tmp_path: Path) -> None:
    markup = _run(tmp_path, _with_ci(_live_fixture(tmp_path), "601"), _query(RUNNING))["html"]["storyview"]
    band = markup.split('<section class="tk-view"', 1)[0]
    assert '<canvas class="jd-journey"' in band
    assert "Checks on PR #601" in band
    assert "What can happen next" in band and 'class="tb-next"' in band and 'class="jd-next"' not in band


SEEDED_LIVE = "maxharris1/factory#4"


def _seeded_snapshot(tmp_path: Path) -> dict:
    from lib import dashboard_cli

    run = tmp_path / "run"
    _lane().seed(run, time.time())
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")
    return dashboard_cli.collect(run / "orch.db", now=time.time(), evals_dir=run / "evals",
                                 refresh_seconds=config.refresh_seconds, job_states=job_states,
                                 poll_seconds=poll_seconds, orch=orch)


def _open_panel(markup: str) -> tuple[str, str, str]:
    band = markup.split('<section class="tk-view"', 1)[0]
    opened = [(sec, body) for sec, hidden, body in
              re.findall(r'<section class="jd-panel[^"]*" data-sec="(\w+)"( hidden)?>(.*?)</section>', band, re.S)
              if not hidden]
    assert len(opened) == 1, opened
    sec, body = opened[0]
    count = re.search(r'<span class="count">(.*?)</span>(?:<a|</h2>)', body, re.S)
    return sec, _text(re.search(r'<span class="t">(.*?)</span>', body, re.S).group(1)), _text(count.group(1))


@needs_node
def test_fixing_ticket_documents_only_the_rendered_one_step_to_ship(tmp_path: Path) -> None:
    markup = _run(tmp_path, _seeded_snapshot(tmp_path), _query(SEEDED_LIVE))["html"]["storyview"]
    rendered = [fact for fact, _ in _state(markup) if fact.startswith("what can happen next ")]
    assert rendered == ["what can happen next 1 step to ship"]
    assert re.findall(r"`(what can happen next [^`]+)`", _mission_control_step("Ticket band")) == rendered


@needs_node
def test_the_band_step_quotes_what_the_seeded_live_ticket_shows(tmp_path: Path) -> None:
    snapshot = _seeded_snapshot(tmp_path)
    clicks = [["click", {"attr": {"data-band": name}}] for name in ("journey", "checks")]
    shut = _run(tmp_path / "shut", snapshot, _query(SEEDED_LIVE))["html"]["storyview"]
    journey = _run(tmp_path / "journey", snapshot, _query(SEEDED_LIVE), clicks[:1])["html"]["storyview"]
    checks = _run(tmp_path / "checks", snapshot, _query(SEEDED_LIVE), clicks)["html"]["storyview"]
    step = _mission_control_step("Ticket band")

    band = _band(shut)
    quoted = [f"`.tb-id` reads `{band['id']}`", f"`.tb-title` reads `{band['title']}`"]
    quoted += [f"`{cell['text']}`" for cell in band["cells"]]
    say, *facts = _state(shut)
    quoted.append(f"`.tb-say` reading `{say[0]}`")
    quoted += ["`" + re.sub(r"^journey \d.*", "journey <duration>", fact) + "`" for fact, _ in facts]
    assert _open_panel(journey)[:2] == ("journey", "Journey")
    sec, heading, count = _open_panel(checks)
    quoted.append(f"`[data-sec={sec}]` (`{heading}`, `{count}`)")
    shipped = _run(tmp_path / "shipped", snapshot, _query("maxharris1/factory#5"))["html"]["storyview"]
    qa_cell = next(cell["text"] for cell in _band(shipped)["cells"] if cell["text"].startswith("qa "))
    quoted += [f"`{qa_cell}` cell", "the state line reads `" + next(f for f, _ in _state(shipped) if f.startswith("QA ")) + "`"]
    stuck = _run(tmp_path / "stuck", snapshot, _query("maxharris1/factory#6"))["html"]["storyview"]
    stuck_say, stuck_cls = _state(stuck)[0]
    quoted.append(f"`.tb-say` reads `{stuck_say}` with class `{' '.join(sorted(stuck_cls))}`")
    for token in quoted:
        assert token in step, token
