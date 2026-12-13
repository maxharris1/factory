"""Issue #78: job links and a ticket's path and next steps.

- Without script, the floor's Working now panel and the tickets board link
  each job to ticket.html#t=<repo#ticket>.
- The Story's journey lists the path the ticket took, oldest first (a
  revisited state appears again, in sequence), and its next panel lists the
  chart's direct successors of the current state. Everything comes from
  model/chart.mmd.
"""

import re
import sqlite3
from itertools import pairwise, product
from pathlib import Path

import lib.dashboard_flow as flow
from lib.dashboard import collect_snapshot, render_pages
from tests.test_dashboard import NOW, add_job, add_ticket
from tests.dashboard_test_support import (
    CHART,
    FLOOR_PAGE,
    MINI,
    _chart_source,
    _history,
    _no_script,
    _quote,
    _section,
    _snapshot,
    _text,
    needs_node,
    seeded,
)
from tests.test_dashboard_story import _query, _story

# Ticket 40 (tests/test_dashboard_layout.py _history): built, reviewed,
# revised once, now in its second review.
TICKET_40_PATH = ["intake", "building", "review", "fixing", "review"]
TICKET_40 = "maxharris1/cleffy#40"


def _successors(path: Path, state: str) -> set[str]:
    """The chart's direct successors of `state`, read straight from the file."""
    _, edges = _chart_source(path)
    return {b for a, b in edges if a == state}


def _visits(markup: str, cls: str) -> list[str]:
    """The data-state of each visit in the `<ol class="{cls}">` list."""
    match = re.search(rf'<ol class="{cls}">(.*?)</ol>', markup, flags=re.S)
    assert match, f"no {cls} list"
    return re.findall(r'<[a-z]+[^>]*\bdata-state="([^"]+)"', match.group(1))


def _next_cards(markup: str) -> list[str]:
    """The target state of each Can come next card, in order."""
    return re.findall(r'<div class="card [a-z]+"><div class="head"><span class="to">([^<]+)</span>', markup)


def _with_finished_tickets(tmp_path: Path) -> dict:
    """Ticket 40's history plus a done ticket and a merged ticket, each with a
    queued job."""
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        _history(connection)
        add_ticket(connection, "maxharris1/cleffy", "50", state="done")
        add_job(connection, "t-done-1", state="queued", ticket_id="50")
        add_ticket(connection, "maxharris1/cleffy", "51", state="merged")
        add_job(connection, "t-merg-1", state="queued", ticket_id="51")
    return collect_snapshot(db, log, now=NOW)


# --- 3. the path and the next steps on the job view ------------------------------------


@needs_node
def test_run_log_is_the_chronological_path_with_the_revisit_repeated(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    job = next(row for row in snapshot["running"] if row["ticket_id"] == "40")
    assert job["flow"]["path"] == TICKET_40_PATH
    markup = _story(tmp_path, snapshot, _query(TICKET_40))
    assert _visits(markup, "journey") == TICKET_40_PATH
    assert re.findall(r'<li class="st-row[^"]*\bnow\b[^"]*" data-visit="(\d+)"', markup) == ["4"]


@needs_node
def test_next_steps_are_the_charts_direct_successors_of_the_current_state(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    job = next(row for row in snapshot["running"] if row["ticket_id"] == "40")
    expected = _successors(CHART, "review")
    assert expected == {"blocked", "ship", "stuck", "fixing", "capped", "waiting-max"}
    assert set(job["flow"]["next"]) == expected
    assert set(_next_cards(_story(tmp_path, snapshot, _query(TICKET_40)))) == expected


def test_successors_and_finished_states_come_from_the_chart() -> None:
    for path in (CHART, MINI):
        chart = flow.load_chart(path)
        states, _ = _chart_source(path)
        for state in states:
            assert set(flow.successors(chart, state)) == _successors(path, state), (path.name, state)
    chart = flow.load_chart(CHART)
    # Finished: the chart has no way back to work from there.
    for state in ("done", "merged", "post-merge", "abandoned", "refused"):
        assert flow.is_terminal(chart, state), state
    # #108: a trusted ready after handoff re-enters review.
    for state in (
        "intake", "building", "review", "fixing", "ship", "waiting-external", "capped",
        "handed-off",
    ):
        assert not flow.is_terminal(chart, state), state
    assert not flow.is_terminal(chart, None)
    mini = flow.load_chart(MINI)
    assert flow.is_terminal(mini, "handed-off") and not flow.is_terminal(mini, "review")
    assert flow.successors(mini, "review") == ["fixing", "handed-off"]


@needs_node
def test_a_chart_change_changes_the_next_steps(tmp_path: Path) -> None:
    changed = tmp_path / "changed.mmd"
    text = MINI.read_text(encoding="utf-8")
    text = text.replace("  s4: handed-off\n", "  s4: handed-off\n  s5: waiting-max\n")
    text = text.replace("  s2 --> s4: ship = handoff\n", "  s2 --> s5: a product question\n")
    changed.write_text(text, encoding="utf-8")
    snapshot = _snapshot(tmp_path, chart_path=changed)
    job = next(row for row in snapshot["running"] if row["ticket_id"] == "40")
    assert set(job["flow"]["next"]) == _successors(changed, "review") == {"fixing", "waiting-max"}
    assert set(_next_cards(_story(tmp_path, snapshot, _query(TICKET_40)))) == {"fixing", "waiting-max"}


@needs_node
def test_a_finished_ticket_has_no_way_out(tmp_path: Path) -> None:
    snapshot = _with_finished_tickets(tmp_path)
    jobs = {row["ticket_id"]: row for row in snapshot["running"] + snapshot["queued"]}
    assert (jobs["50"]["flow"]["state"], jobs["50"]["flow"]["terminal"]) == ("done", True)
    assert (jobs["40"]["flow"]["state"], jobs["40"]["flow"]["terminal"]) == ("review", False)
    done = _story(tmp_path, snapshot, _query("maxharris1/cleffy#50"))
    assert _next_cards(done) == [] and "no way out: this ticket is finished" in done
    assert _next_cards(_story(tmp_path, snapshot, _query(TICKET_40)))


@needs_node
def test_the_ticket_page_draws_no_ring_or_breathing(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    assert "breathe" not in render_pages(snapshot)["ticket.html"]
    assert not re.search(r"\bring\b", _story(tmp_path, snapshot, _query(TICKET_40)))


def test_floor_and_tickets_link_jobs_to_the_ticket_page_without_script(tmp_path: Path) -> None:
    pages = render_pages(_snapshot(tmp_path))
    floor = _no_script(pages[FLOOR_PAGE])
    tickets = _section(_no_script(pages["tickets.html"]), "mc-tk-body")
    assert f'href="ticket.html#t={_quote(TICKET_40)}"' in _section(floor, "fl-work")
    for address in (TICKET_40, "maxharris1/cleffy#12"):
        assert f'href="ticket.html#t={_quote(address)}"' in tickets, address
    # #140: the Lanes job modal is dropped (STATUS.md decision 1), and with it the chart template.
    for needle in ('id="job-modal"', "modal-box", 'role="dialog"', 'id="flow-template"'):
        assert needle not in floor, needle


# --- 3, live: the Story script draws the same path and next steps -------------------------


@needs_node
def test_script_draws_the_same_path_and_next_steps(tmp_path: Path) -> None:
    view = _story(tmp_path, _snapshot(tmp_path), _query(TICKET_40))
    assert _visits(view, "journey") == TICKET_40_PATH
    assert set(_next_cards(view)) == _successors(CHART, "review")
    assert "round 2 of 3" in _text(view)


@needs_node
def test_script_shows_no_way_out_for_a_finished_ticket(tmp_path: Path) -> None:
    view = _story(tmp_path, _with_finished_tickets(tmp_path), _query("maxharris1/cleffy#50"))
    assert _next_cards(view) == [] and "no way out: this ticket is finished" in view
    assert "breathe" not in view


HUMAN_WAITS = {"waiting-max", "questions", "awaiting-ok", "waiting-external"}


def test_bridges_before_the_first_row_add_no_human_wait_visit() -> None:
    jobs = [
        flow.JobStep("plan", "claude", 1000.0, None, None),
        flow.JobStep("build", "claude", 2000.0, None, None),
        flow.JobStep("fix", "claude", 3000.0, None, None),
        flow.JobStep("review", "codex", 4000.0, None, None),
    ]
    rows = [flow.Transition("building", "review", 4000.0, "set-state")]
    result = flow.job_flow(flow.load_chart(CHART), jobs, "review", 5000.0, rows, None)
    assert HUMAN_WAITS.isdisjoint(result["path"]), result["path"]


def test_a_lone_build_job_draws_the_start_hop_off_chart() -> None:
    jobs = [flow.JobStep("build", "claude", 1000.0, None, None)]
    result = flow.job_flow(flow.load_chart(CHART), jobs, None, 2000.0)
    assert result["path"] == ["intake", "building"]
    assert result["visits"][1]["off_chart"] is True


def test_bridges_never_infer_human_waits_or_approval_only_edges() -> None:
    chart = flow.load_chart(CHART)
    names = [state["name"] for state in chart["states"]]
    for a, b in product(names, repeat=2):
        path = flow.chart_path(chart, [a, b])
        assert HUMAN_WAITS.isdisjoint(path[1:-1]), (a, b, path)
        if len(path) > 2:
            assert flow.EARNED_IN.keys().isdisjoint(pairwise(path)), path


def test_observed_approval_only_edges_stay_direct() -> None:
    chart = flow.load_chart(CHART)
    for a, b in flow.EARNED_IN:
        assert flow.chart_path(chart, [a, b]) == [a, b]


def test_fix_to_build_remains_a_jump_without_a_merge_queue_visit() -> None:
    jobs = [flow.JobStep("fix", "claude", 1000.0, None, None)]
    result = flow.job_flow(flow.load_chart(CHART), jobs, "building", 2000.0)
    assert result["path"] == ["intake", "fixing", "building"]
    assert result["visits"][-1]["off_chart"]


def test_clean_review_goes_through_ship_with_or_without_a_recorded_tail() -> None:
    chart = flow.load_chart(CHART)
    jobs = [
        flow.JobStep("build", "claude", 1000.0, None, None),
        flow.JobStep("review", "codex", 2000.0, None, None),
    ]
    for target in ("handed-off", "merge-queue", "awaiting-ok", "waiting-external"):
        path = ["intake", "building", "review", "ship", target]
        assert flow.job_flow(chart, jobs, target, 4000.0)["path"] == path
        rows = [flow.Transition(target, "merged", 3000.0, "set-state")]
        recorded = flow.job_flow(chart, jobs, "merged", 4000.0, rows)
        assert recorded["path"] == [*path, "merged"]


def test_a_visit_job_carries_its_recorded_duration_once_finished() -> None:
    jobs = [
        flow.JobStep("build", "claude", 1000.0, 1010.0, 1070.0, finished=True, elapsed_seconds=60),
        flow.JobStep("review", "codex", 2000.0, 2010.0, None, elapsed_seconds=30),
    ]
    result = flow.job_flow(flow.load_chart(CHART), jobs, "review", 3000.0)
    durations = {j["action"]: j["elapsed_seconds"] for v in result["visits"] for j in v["jobs"]}
    assert durations == {"build": 60, "review": None}
