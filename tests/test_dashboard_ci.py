from __future__ import annotations

import copy
import json
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from lib.ci_lane import ci_lane
from lib.dashboard import collect_snapshot, render_pages, render_static_assets, tickets_json, write_snapshot
from lib.dashboard_pages import ci as ci_page
from lib.dashboard_pages import floor, slots
from lib.dashboard_pages.ci import ci_lane_html, ci_popup
from lib.dashboard_pages.ticket_detail import ticket_view
from tests.test_dashboard import NOW, add_job, add_ticket, seeded
from tests.test_dashboard_floor import CI_ROW, _block, _blocks, _work
from tests.test_dashboard_story import _panel, _query, _story
from tests.dashboard_test_support import CHROME, Browser, _page_with_status_stub, needs_chrome
from tests.dashboard_test_support import BAR, POLL_HARNESS, _no_script, _section, needs_node, run_harness
from tests.dashboard_test_support import (
    CI_HEAD_A as HEAD_A,
    CI_HEAD_B as HEAD_B,
    CI_HEAD_C as HEAD_C,
    CI_HEAD_D as HEAD_D,
    CI_REPO as REPO,
    add_ci,
    ci_fixture,
    compact_snapshot,
    crowded_snapshot,
    snapshot_with,
)

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ("issue-851-ci-1440.png", "issue-851-ci-375.png")


def ci_snapshot(tmp_path: Path) -> dict:
    return snapshot_with(tmp_path, ci_fixture)


def _popup(snapshot: dict, ticket: str = "12") -> str:
    row = {"repo": REPO, "ticket_id": ticket, "source": None, "tracker": "github"}
    return ci_popup(snapshot, f"{REPO}#{ticket}", row)


def _ci_lane(html: str) -> str:
    start = html.index('<div class="lane" data-device="ci"')
    depth = 0
    for tag in re.finditer(r"<(/?)div\b[^>]*>", html[start:]):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return html[start : start + tag.end()]
    raise AssertionError("unclosed CI lane")


def _lane(snapshot: dict) -> str:
    return _ci_lane(_no_script(render_pages(snapshot)["index.html"]))


def _text(markup: str) -> str:
    return re.sub(r"<[^>]+>", " ", markup)


FLOOR_IDS = BAR + ["fl-line", "fl-work", "fl-headroom", "fl-tape"]


def _fl_ci(snapshot: dict) -> str:
    return _block(_work(render_pages(snapshot)["floor.html"]), CI_ROW)


def _fl_ci_script(tmp_path: Path, snapshot: dict, actions: list) -> dict:
    script = render_static_assets(snapshot)["app.js"]
    return run_harness(tmp_path, POLL_HARNESS, script, snapshot, "floor", FLOOR_IDS, actions)


def _fl_ci_drawn(tmp_path: Path, snapshot: dict) -> str:
    out = _fl_ci_script(tmp_path, snapshot, [["snap", ["fl-work"]]])
    return _block(out["steps"][0]["snap"]["fl-work"], CI_ROW)


def _checks(tmp_path: Path, snapshot: dict, ticket: str) -> str:
    return _panel(_story(tmp_path, snapshot, _query(f"{REPO}#{ticket}")), "checks")


def _with_pr(snapshot: dict, ticket: str, pr: str) -> dict:
    for key in ("tickets", "running", "queued"):
        for row in snapshot[key]:
            if row["repo"] == REPO and row["ticket_id"] == ticket:
                row["pr"] = pr
    return snapshot


def test_only_queued_and_running_runs_are_listed_newest_first(tmp_path: Path) -> None:
    runs = ci_snapshot(tmp_path)["ci_runs"]["runs"]
    assert [(run["ticket_id"], run["head_short"], run["status"], run["pr"]) for run in runs] == [
        ("12", HEAD_A[:7], "queued", "112"),
        ("13", HEAD_B[:7], "in_progress", "113"),
    ]
    jobs = runs[1]["jobs"]
    assert [job["name"] for job in jobs] == ["lint", "pytest (1/4)", "pytest (2/4)", "pytest (3/4)", "pytest (4/4)"]
    lint, first = jobs[:2]
    assert (first["elapsed_seconds"], first["queue_seconds"]) == (280, 20)
    assert (lint["status"], lint["conclusion"], lint["elapsed_seconds"], lint["queue_seconds"]) == (
        "completed", "success", 40, 10)
    waiting = jobs[4]
    assert (waiting["started_at"], waiting["elapsed_seconds"], waiting["queue_seconds"]) == (None, None, 300)


def test_the_lane_cards_link_pr_and_head_and_the_popup_links_job_logs(tmp_path: Path) -> None:
    snapshot = ci_snapshot(tmp_path)
    row = _fl_ci(snapshot)
    assert row.count('<div class="tile ci ') == 1
    for href in (f"https://github.com/{REPO}/pull/113", f"https://github.com/{REPO}/commit/{HEAD_B[:7]}"):
        assert f'href="{href}"' in row, href
    assert f'data-ci="{REPO}#12"' in row.split('<div class="fl-stalled">')[1]
    lane = _lane(snapshot)
    for href in (f"https://github.com/{REPO}/pull/112", f"https://github.com/{REPO}/commit/{HEAD_A[:7]}"):
        assert f'href="{href}"' in lane, href
    checks = _checks(tmp_path, _with_pr(snapshot, "13", "113"), "13")
    assert f'href="https://github.com/{REPO}/actions/runs/9100/job/9102"' in checks
    assert HEAD_C[:7] not in row and HEAD_B not in row
    assert "ci-job" not in row


@pytest.mark.parametrize(("jobs", "listed"), [
    ([("queued", None), ("queued", None)], "queued"),
    ([("in_progress", None), ("queued", None)], "in_progress"),
    ([("completed", "success"), ("queued", None)], "in_progress"),
    ([("in_progress", None), ("completed", "failure")], "in_progress"),
    ([("completed", "success"), ("completed", "skipped")], None),
    ([("completed", "success"), ("completed", "failure")], None),
])
def test_a_runs_status_is_derived_from_its_jobs(tmp_path: Path, jobs: list, listed: str | None) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        for i, (status, conclusion) in enumerate(jobs):
            add_ci(connection, "12", HEAD_A, f"job {i}", status, conclusion)

    runs = snapshot_with(tmp_path, seed)["ci_runs"]["runs"]
    assert [run["status"] for run in runs] == ([listed] if listed else [])


def test_runner_cells_name_the_runner_or_say_what_it_waits_for(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        add_ci(connection, "12", HEAD_A, "self", "in_progress", started_at=NOW - 500,
               runner_name="pc-wsl-bots-1", runner_kind="self-hosted")
        add_ci(connection, "12", HEAD_A, "hosted", "in_progress", started_at=NOW - 590, runner_kind="github-hosted")
        add_ci(connection, "12", HEAD_A, "waiting", "queued", created_at=NOW - 75)
        add_ci(connection, "12", HEAD_A, "skipped", "completed", "cancelled", runner_kind="none")
        add_ci(connection, "12", HEAD_A, "unlooked", "in_progress", started_at=NOW - 600)

    runners = re.findall(r'<span class="ci-runner">([^<]*)</span>',
                         _checks(tmp_path, snapshot_with(tmp_path, seed), "12"))
    assert runners[:4] == [
        "GitHub-hosted · queued 10s",
        "self-hosted · pc-wsl-bots-1 · queued 1m 40s",
        "no runner",
        "runner unknown · queued 0s",
    ]
    assert re.fullmatch(r"waiting for runner · queued 1m 1\ds", runners[4]), runners


def test_recent_failures_name_the_failing_tests_with_a_flake_search(tmp_path: Path) -> None:
    snapshot = ci_snapshot(tmp_path)
    failures = snapshot["ci_runs"]["failures"]
    assert [(f["ticket_id"], f["name"], f["conclusion"], f["head_short"]) for f in failures] == [
        ("13", "pytest (2/4)", "failure", HEAD_D[:7]),
        ("12", "lint", "timed_out", HEAD_C[:7]),
    ]
    assert failures[0]["tests"] == ["tests/test_dashboard_lanes.py::test_queue_belt_moves",
                                    "tests/test_feeder.py::test_waiting_on_capacity"]
    section = _popup(snapshot, "13")
    failed = section[section.index("Recent failures (24 h)"):]
    assert f'href="https://github.com/{REPO}/actions/runs/8800/job/8802"' in failed
    assert (f'href="https://github.com/{REPO}/issues?q=is%3Aissue%20%22tests%2Ftest_feeder.py%3A%3A'
            'test_waiting_on_capacity%22"') in failed
    assert ">tests/test_feeder.py::test_waiting_on_capacity</a>" in failed
    assert "timed out" not in _text(failed) and "timed out" in _text(_popup(snapshot, "12"))


def test_a_failed_card_counts_every_check_of_the_failed_head(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        for name, conclusion in (("lint", "success"), ("pytest", "failure"), ("docs", "skipped")):
            add_ci(connection, "12", HEAD_A, name, "completed", conclusion, completed_at=NOW - 10)

    card = ci_lane(snapshot_with(tmp_path, seed))["cards"][f"{REPO}#12"]
    assert card["progress_text"] == "1/3 passed, 0 running, 1 failed, 1 skipped"
    assert card["progress"]["total"] == 3


def test_a_completed_job_on_a_runner_gone_from_the_pool_makes_no_busy_slot(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        connection.execute("INSERT INTO ci_runners VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (REPO, "current-linux", "Linux", "online", 0, '["self-hosted","factory-linux"]', NOW))
        add_ci(connection, "12", HEAD_A, "lint", "completed", "success", started_at=NOW - 100,
               completed_at=NOW - 10, runner_kind="self-hosted", runner_name="retired-linux")
        add_ci(connection, "12", HEAD_A, "pytest", "in_progress", started_at=NOW - 100,
               runner_kind="github-hosted", runner_name="GitHub Actions 1")

    snapshot = snapshot_with(tmp_path, seed)
    assert [(s["runner"], s["state"]) for s in ci_lane(snapshot)["slots"]] == [("current-linux", "idle")]
    assert '<div class="lbl">busy</div>' not in floor.ci_row(snapshot)


def test_failures_keep_a_day_newest_first_and_at_most_ten(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        for i in range(12):
            add_ci(connection, "12", HEAD_A, f"shard {i}", "completed", "failure", completed_at=NOW - 100 * i)
        add_ci(connection, "12", HEAD_B, "old", "completed", "failure", completed_at=NOW - 90000,
               seen_at=NOW - 86401)
        add_ci(connection, "12", HEAD_B, "skipped", "completed", "skipped", completed_at=NOW)

    failures = snapshot_with(tmp_path, seed)["ci_runs"]["failures"]
    assert [f["name"] for f in failures] == [f"shard {i}" for i in range(10)]


def test_a_failure_is_listed_for_a_day_from_when_it_completed_not_when_last_seen(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        add_ci(connection, "12", HEAD_A, "fresh", "completed", "failure", completed_at=NOW - 23 * 3600)
        add_ci(connection, "12", HEAD_B, "stale", "completed", "failure", completed_at=NOW - 3 * 86400)

    snapshot = snapshot_with(tmp_path, seed)
    failures = snapshot["ci_runs"]["failures"]
    assert [(f["name"], f["age_seconds"]) for f in failures] == [("fresh", 23 * 3600)]
    failed = _popup(snapshot).split("Recent failures (24 h)")[1]
    assert "fresh" in failed and "stale" not in failed and HEAD_B[:7] not in failed


def test_a_log_link_comes_only_from_github_job_ids(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        add_ci(connection, "12", HEAD_A, "from-url", "queued",
               log_url=f"https://github.com/{REPO}/actions/runs/71/job/72")
        add_ci(connection, "12", HEAD_A, "elsewhere", "queued", log_url="https://ci.example.invalid/runs/1/job/2")
        add_ci(connection, "12", HEAD_A, "bad-ids", "queued", run_id="1;drop", job_id="2")

    section = _checks(tmp_path, snapshot_with(tmp_path, seed), "12")
    assert re.findall(r'class="ci-a log" href="([^"]*)"', section) == [
        f"https://github.com/{REPO}/actions/runs/71/job/72"]
    assert "example.invalid" not in section


def test_ci_strings_are_redacted(tmp_path: Path) -> None:
    token = "ghp_" + "Q7x" * 8

    def seed(connection: sqlite3.Connection) -> None:
        add_ci(connection, "12", HEAD_A, f"deploy {token}", "in_progress", started_at=NOW - 5,
               runner_name=f"runner-{token}", runner_kind="self-hosted")
        add_ci(connection, "12", HEAD_B, "unit", "completed", "failure", failing_tests=json.dumps([f"t {token}"]))

    out = tmp_path / "out"
    write_snapshot(out, snapshot_with(tmp_path, seed))
    text = (out / "status.json").read_text(encoding="utf-8") + (out / "floor.html").read_text(encoding="utf-8")
    assert token not in text
    assert HEAD_A not in text and HEAD_A[:7] in text


def test_a_runner_pool_read_error_is_redacted_in_the_snapshot(tmp_path: Path) -> None:
    token = "ghp_" + "Q7x" * 8

    def seed(connection: sqlite3.Connection) -> None:
        connection.execute(
            "INSERT INTO ci_pool_reads VALUES (?, ?, ?, ?)",
            (REPO, NOW - 90, 0, f"RuntimeError: https://api.github.com/x {token}"),
        )

    snapshot = snapshot_with(tmp_path, seed)
    assert snapshot["ci_pool"]["reads"] == [{"repo": REPO, "read_at": NOW - 90, "age_seconds": 90, "ok": False,
                                             "error": "RuntimeError: [redacted-url] [redacted-token]"}]
    out = tmp_path / "out"
    write_snapshot(out, snapshot)
    assert token not in (out / "status.json").read_text(encoding="utf-8")


def test_a_database_without_ci_pool_reads_shows_no_reads(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        connection.execute("DROP TABLE ci_pool_reads")

    assert snapshot_with(tmp_path, seed)["ci_pool"]["reads"] == []


def test_a_database_without_ci_jobs_shows_an_empty_lane_and_popup(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE ci_jobs")
    snapshot = collect_snapshot(db, log, now=NOW)
    assert snapshot["ci_runs"] == {"runs": [], "failures": []}
    assert "no CI failures in the last 24 h" in _popup(snapshot)
    assert "no CI queued, running or failed in the last day" in _checks(tmp_path, snapshot, "12")
    row = _fl_ci(snapshot)
    assert "0 running · 0 queued" in row and '<div class="tile ci ' not in row


def test_the_ci_lane_replaces_the_ci_section_and_the_waiting_lane(tmp_path: Path) -> None:
    snapshot = ci_snapshot(tmp_path)
    html = render_pages(snapshot)["floor.html"]
    assert 'id="ci-runs"' not in html and 'data-device="ci-wait"' not in html
    assert re.findall(r'<div class="fl-dev[^"]*"[^>]* data-device="([^"]+)"', _work(html))[-1] == "ci"
    assert "1 running · 1 queued" in _text(_fl_ci(snapshot))


def test_a_rerun_with_its_times_cleared_shows_no_made_up_ages(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        add_ci(connection, "12", HEAD_A, "pytest", "queued", created_at=None)

    snapshot = snapshot_with(tmp_path, seed)
    (run,) = snapshot["ci_runs"]["runs"]
    assert (run["status"], run["age_seconds"], run["jobs"][0]["queue_seconds"]) == ("queued", None, None)
    section = _checks(tmp_path, snapshot, "12")
    assert "started" not in section and '<span class="ci-runner">waiting for runner</span>' in section


@needs_node
def test_the_script_draws_a_rerun_as_the_server_does(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        add_ci(connection, "12", HEAD_A, "pytest", "queued", created_at=None)

    snapshot = snapshot_with(tmp_path, seed)
    assert '<script src="/app.js" defer></script>' in render_pages(snapshot)["floor.html"]
    assert _fl_ci_drawn(tmp_path, snapshot) == _fl_ci(snapshot)


IDS = BAR + ["hud", "lanes", "just-happened", "intake"]


def _moved(snapshot: dict, seconds: int, status: str, conclusion: str | None = None) -> dict:
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += seconds
    run = later["ci_runs"]["runs"][0]
    job = run["jobs"][0]
    job["status"], job["conclusion"] = status, conclusion
    job["started_at"] = NOW - 10
    job["runner_kind"], job["runner_name"] = "self-hosted", "pc-wsl-bots-1"
    job["queue_seconds"], job["elapsed_seconds"] = 50, 10 + seconds
    if status == "completed":
        job["completed_at"] = NOW + seconds
        later["ci_runs"]["runs"].pop(0)
    else:
        run["status"] = "in_progress"
    later["ci_lane"] = ci_lane(later)
    return later


@needs_node
def test_the_script_redraws_the_lane_live_as_the_server_draws_it(tmp_path: Path) -> None:
    first = ci_snapshot(tmp_path)
    running = _moved(first, 3, "in_progress")
    passed = _moved(first, 5, "completed", "success")
    assert '<script src="/app.js" defer></script>' in render_pages(first)["floor.html"]
    snap = ["snap", ["fl-work"]]
    actions = [snap, ["advance", 3], snap, ["poll", running], snap, ["advance", 2], ["poll", passed], snap]
    out = _fl_ci_script(tmp_path, first, actions)
    seen = [_block(step["snap"]["fl-work"], CI_ROW) for step in out["steps"] if "snap" in step]
    assert out["fetches"] == 4
    assert seen[0] == _fl_ci(first)
    assert seen[2].replace(" fresh", "") == _fl_ci(running)
    assert seen[3] == _fl_ci(passed)
    assert "started 5m 03s ago" in _text(seen[1])
    assert "1 running · 1 queued" in _text(seen[0])
    assert "2 running · 0 queued" in _text(seen[2]) and "1 running · 0 queued" in _text(seen[3])
    assert seen[3].count('<div class="tile ci ') == 2 and 'data-group="failed"' in seen[3]
    assert "1 failed in 24 h" in _text(seen[3]) and 'aria-label="CI failed"' in seen[3]
    assert "ci-job" not in "".join(seen)


@needs_node
def test_the_ticket_page_script_draws_the_ci_popup_as_the_server_does(tmp_path: Path) -> None:
    snapshot = ci_snapshot(tmp_path)
    address = f"{REPO}#13"
    card = re.search(r'<a class="cover" href="([^"]+)"', _lane(snapshot).split('data-ci="maxharris1/cleffy#13"')[1])
    assert card.group(1).replace("&amp;", "&") == "ticket.html#t=maxharris1%2Fcleffy%2313&ci=1"
    server = ticket_view(snapshot, address, open_ci=True)
    dialog = server[server.index("<dialog"):server.index("</dialog>") + 9]
    assert 'id="ci-pop"' in dialog and dialog.count('<li class="ci-job') == 5
    assert "actions/runs/8800/job/8802" in dialog and "test_waiting_on_capacity" in dialog
    from lib.dashboard_page import page_script
    html = render_pages(snapshot)["ticket.html"]
    assert '<script src="/app.js" defer></script>' in html
    script = page_script(snapshot.get("statechart"))
    out = run_harness(tmp_path, POLL_HARNESS, script, snapshot, "ticket", BAR + ["hud", "ticketview"],
                      [["snap", ["ticketview"]]], "#t=maxharris1%2Fcleffy%2313&ci=1", tickets_json(snapshot))
    drawn = out["steps"][0]["snap"]["ticketview"]
    assert "cleffy#13" in drawn
    assert drawn[drawn.index("<dialog"):drawn.index("</dialog>") + 9] == dialog
    closed = run_harness(tmp_path / "closed", POLL_HARNESS, script, snapshot, "ticket",
                         BAR + ["hud", "ticketview"], [["snap", ["ticketview"]]], "#t=maxharris1%2Fcleffy%2313",
                         tickets_json(snapshot))["steps"][0]["snap"]["ticketview"]
    assert "<dialog" not in closed and 'class="ci-open" href="ticket.html#t=maxharris1%2Fcleffy%2313&amp;ci=1"' in closed


CI_LAYOUT = """(function () {
  var cards = [].map.call(document.querySelectorAll('#fl-ci .tile'), function (t) {
    var b = t.getBoundingClientRect(); return [Math.round(b.left), Math.round(b.right)]; });
  return {cards: cards, scrollWidth: document.documentElement.scrollWidth};
})()"""


@needs_chrome
def test_the_phone_page_has_no_sideways_scroll(tmp_path: Path) -> None:
    browser = Browser()
    try:
        browser.open(_page_with_status_stub(ci_snapshot(tmp_path), "floor.html"), 375)
        found = browser.eval(CI_LAYOUT)
    finally:
        browser.close()
    assert len(found["cards"]) == 2, found
    assert all(0 <= left and right <= 375 for left, right in found["cards"]), found
    assert found["scrollWidth"] <= 375, found


SIZED = {
    "compact": compact_snapshot,
    "skipped": lambda tmp_path: crowded_snapshot(tmp_path, "skipped"),
    "all-five": lambda tmp_path: crowded_snapshot(tmp_path, "skipped", "failure"),
}


def _card_lines(lane: str, key: str) -> list[str]:
    card = lane.split(f'data-ci="{key}"')[1].split('<div class="tile ci ')[0].split('<div class="ci-slot"')[0]
    assert "tile-l4" not in card
    return re.findall(r'<div class="tile-l\d">(.*?)</div>(?=<div class="tile-l\d">|</div>)', card, flags=re.S)


def test_a_compact_card_keeps_every_field_on_three_lines(tmp_path: Path) -> None:
    snapshot = compact_snapshot(tmp_path)
    lane = floor.ci_row(snapshot)
    card = lane.split(f'data-ci="{REPO}#13"')[1]
    strip = re.search(r'<canvas [^>]*data-px-key="ci-maxharris1/cleffy#13"[^>]*>', card).group(0)
    assert f"height:{ci_page.CARD_STRIP_HEIGHT}px" in strip and ci_page.CARD_STRIP_HEIGHT < 16
    ids, status, progress = _card_lines(lane, f"{REPO}#13")
    assert '<span class="ticket">cleffy#13</span>' in ids
    assert f'href="https://github.com/{REPO}/pull/113"' in ids and f">{HEAD_B[:7]}</a>" in ids
    assert 'role="img" aria-label="Testing…"' in status and 'class="glyph"' in status
    for needle in ("then review", "round 3", "waiting 2m 05s"):
        assert needle in _text(status), needle
    assert '<div class="cibar" aria-hidden="true"><i class="passed" style="flex:1"></i>' in progress
    assert "1/5 passed, 3 running, 0 failed, 1 queued" in progress
    assert f'href="https://github.com/{REPO}/pull/113/checks"' in progress
    checks = _text(_checks(tmp_path, _with_pr(snapshot, "12", "112"), "12"))
    assert re.search(r"started 1m 0\ds ago", checks), checks

    def failed_only(connection: sqlite3.Connection) -> None:
        add_ci(connection, "12", HEAD_A, "pytest", "completed", "failure", pr="112", completed_at=NOW - 90)

    failed = floor.ci_row(snapshot_with(tmp_path / "failed", failed_only))
    failed_status = _card_lines(failed, f"{REPO}#12")[1]
    assert 'aria-label="CI failed"' in failed_status and "failed 1m 30s ago" in _text(failed_status)


def test_idle_and_continuation_slots_use_the_compact_strip(tmp_path: Path) -> None:
    found = _blocks(floor.ci_row(compact_snapshot(tmp_path)), '<div class="ci-slot"')
    slots = {re.match(r'<div class="ci-slot" data-runner="([^"]+)">', slot).group(1): slot for slot in found}
    assert '<div class="tile empty ci-cont">' in slots["pc-wsl-bots-2"]
    assert "↳ cleffy#13 · pytest (3/4)" in slots["pc-wsl-bots-2"]
    assert '<div class="tile empty free">' in slots["pc-wsl-bots-3"] and '<div class="lbl">idle</div>' in slots["pc-wsl-bots-3"]
    for runner in ("pc-wsl-bots-2", "pc-wsl-bots-3"):
        assert re.findall(r"height:(\d+)px", slots[runner]) == [str(ci_page.CARD_STRIP_HEIGHT)], runner


def _rules(css: str) -> list[str]:
    css = re.sub(r"@media[^{]*\{", "", re.sub(r"@keyframes[^{]*\{[^}]*\}\}", "", css))
    return [sel.strip() for block in css.split("}") if "{" in block for sel in block.split("{")[0].split(",")]


def test_the_compact_css_leaves_build_cards_alone() -> None:
    for rule in (".tile{display:block;min-width:0;min-height:124px;",
                 ".tile-body{display:flex;flex-direction:column;gap:6px;padding:8px 10px 10px;",
                 ".verb{display:flex;white-space:pre;font:500 14px/1.25 var(--mono);",
                 ".tile-l2{display:flex;align-items:center;gap:7px;min-height:18px}"):
        assert rule in slots.CSS, rule
        assert rule not in floor.CSS, rule
    shared = re.compile(r"\.(tile|tile-l\d|tile-body|verb|glyph|px|lbl|ticket|t|action|round)\b")
    scoped = (".tile.ci", ".ci-slot", ".tile.empty.ci-cont", ".ci-body", ".ci-group", ".ci-")
    loose = [sel for sel in _rules(ci_page.CSS) if shared.search(sel) and not sel.startswith(scoped)]
    assert not loose, loose
    assert "height:16px" in slots._idle_tile("slot-box-1", False, 1)


CI_SIZES = """(function () {
  function h(sel) { return [].map.call(document.querySelectorAll(sel), function (t) {
    return Math.round(t.getBoundingClientRect().height); }); }
  return {build: h('#fl-work .fl-dev:not(.fl-ci) a.tile'),
          ci: h('#fl-ci .tile.ci'),
          idle: h('#fl-ci .ci-slot .tile.empty.free'),
          cont: h('#fl-ci .ci-slot .tile.empty.ci-cont'),
          scrollWidth: document.documentElement.scrollWidth};
})()"""


def _open_server_page(browser: Browser, html: str, width: int) -> None:
    from lib.dashboard_page import app_css
    page = Path(browser.tmp.name) / "page.html"
    page.write_text(
        html.replace('<link rel="stylesheet" href="/app.css">', f"<style>{app_css()}</style>", 1),
        encoding="utf-8",
    )
    browser.call("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=False)
    browser.call("Page.navigate", url=page.as_uri())
    browser.eval("""new Promise(function (done) { (function wait() {
      if (document.readyState === 'complete' && !document.scripts.length) document.fonts.ready.then(done);
      else setTimeout(wait, 50); })(); })""")


@needs_chrome
@pytest.mark.parametrize("width", [1440, 768, 375])
def test_ci_cards_draw_smaller_than_build_cards(tmp_path: Path, width: int) -> None:
    browser = Browser()
    try:
        for name, make in SIZED.items():
            snapshot = make(tmp_path / name)
            for renderer in ("live", "server"):
                if renderer == "live":
                    browser.open(_page_with_status_stub(snapshot, "floor.html"), width)
                else:
                    _open_server_page(browser, _no_script(render_pages(snapshot)["floor.html"]), width)
                found = browser.eval(CI_SIZES)
                assert found["build"] and found["ci"] and found["idle"] and found["cont"], (name, renderer, found)
                assert max(found["ci"] + found["idle"] + found["cont"]) < min(found["build"]), (name, renderer, found)
                assert found["scrollWidth"] <= width, (name, renderer, found)
    finally:
        browser.close()


@needs_node
@pytest.mark.parametrize("name", list(SIZED))
def test_the_script_draws_a_compact_card_as_the_server_does(tmp_path: Path, name: str) -> None:
    snapshot = SIZED[name](tmp_path)
    assert '<script src="/app.js" defer></script>' in render_pages(snapshot)["floor.html"]
    assert _fl_ci_drawn(tmp_path, snapshot) == _fl_ci(snapshot)


def write_screenshots(out: Path) -> list[Path]:
    html = _page_with_status_stub(compact_snapshot(Path(tempfile.mkdtemp())), "index.html")
    chrome = Browser()
    try:
        paths = []
        for name, width in zip(SHOTS, (1440, 375)):
            chrome.open(html, width)
            paths.append(out.resolve() / name)
            chrome.screenshot(paths[-1], width)
        return paths
    finally:
        chrome.close()


if __name__ == "__main__":
    if sys.argv[1:2] != ["--shots"] or len(sys.argv) != 3 or CHROME is None:
        sys.exit("usage: python -m tests.test_dashboard_ci --shots <dir>  (needs Chrome or Chromium)")
    for written in write_screenshots(Path(sys.argv[2])):
        print(written)


def ci_attention_fixture(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO ci_waits (repo, ticket_id, comment_id, head, reason, checks, since) "
        "VALUES (?, '12', 'r', ?, 'ci-base-red', '[]', ?)",
        (REPO, HEAD_A, NOW - 60),
    )
    connection.execute(
        "INSERT INTO ci_stale (repo, ticket_id, state, head, since) "
        "VALUES (?, '13', 'ci-base-red', ?, ?)",
        (REPO, HEAD_B, NOW - 60),
    )
    connection.execute(
        "INSERT INTO needs_attention (repo, ticket_id, reason, detail, raised_at) "
        "VALUES (?, '13', 'ci-stale', 'CI ci-base-red for 2.0 hours', ?)",
        (REPO, NOW - 30),
    )


def test_the_lane_counts_base_red_and_stale_ci_tickets(tmp_path: Path) -> None:
    snapshot = snapshot_with(tmp_path, ci_attention_fixture)

    assert snapshot["ci_attention"] == {"base_red": 2, "stale": 1}
    assert json.loads(json.dumps(snapshot))["ci_attention"] == {"base_red": 2, "stale": 1}
    text = " ".join(_text(_fl_ci(snapshot)).split())
    assert "base red 2" in text and "stale 1" in text


def test_a_quiet_lane_shows_no_ci_attention_counts(tmp_path: Path) -> None:
    snapshot = ci_snapshot(tmp_path)

    assert snapshot["ci_attention"] == {"base_red": 0, "stale": 0}
    text = _text(_fl_ci(snapshot))
    assert "base red" not in text and "stale " not in text


@needs_node
def test_the_script_draws_the_ci_attention_counts_as_the_server_does(tmp_path: Path) -> None:
    snapshot = snapshot_with(tmp_path, ci_attention_fixture)
    assert '<script src="/app.js" defer></script>' in render_pages(snapshot)["floor.html"]
    assert _fl_ci_drawn(tmp_path, snapshot) == _fl_ci(snapshot)


STALE_CAUSE = "CI stale after a main workflow change; a new update is needed"


def behind_base_workflow_fixture(connection: sqlite3.Connection) -> None:
    add_ticket(connection, REPO, "16", state="updating")
    connection.execute(
        "INSERT INTO ci_waits (repo, ticket_id, comment_id, head, reason, checks, since) "
        "VALUES (?, '16', 'c-approve', ?, 'ci-behind-base-workflow', '[]', ?)",
        (REPO, HEAD_D, NOW - 90),
    )


def test_an_update_behind_a_main_workflow_change_names_its_wait_on_the_ci_card(tmp_path: Path) -> None:
    snapshot = snapshot_with(tmp_path, behind_base_workflow_fixture)

    (ticket,) = [t for t in snapshot["tickets"] if t["repo"] == REPO and t["ticket_id"] == "16"]
    assert ticket["ci_wait"] == {"reason": "ci-behind-base-workflow", "checks": [], "waiting_seconds": 90,
                                 "head_short": HEAD_D[:7], "cause": STALE_CAUSE}
    card = snapshot["ci_lane"]["cards"][f"{REPO}#16"]
    assert (card["status"], card["head_short"], card["progress_text"]) == ("queued", HEAD_D[:7], STALE_CAUSE)
    assert (card["wait"]["step"], card["wait"]["cause"]) == ("update", STALE_CAUSE)
    checks = " ".join(_text(_checks(tmp_path, snapshot, "16")).split())
    assert STALE_CAUSE in checks
    assert "0/0 passed" not in checks and "checks pending" not in checks
    lane = ci_lane_html(snapshot)
    text = " ".join(_text(lane.split(f'data-ci="{REPO}#16"')[1].split('<div class="tile ci ')[0]).split())
    assert "then update" in text and HEAD_D[:7] in text


@needs_node
def test_the_script_draws_a_ci_wait_cause_as_the_server_does(tmp_path: Path) -> None:
    snapshot = snapshot_with(tmp_path, behind_base_workflow_fixture)
    assert STALE_CAUSE in _checks(tmp_path / "story", snapshot, "16")
    assert _fl_ci_drawn(tmp_path, snapshot) == _fl_ci(snapshot)


def behind_with_progress_fixture(connection: sqlite3.Connection) -> None:
    behind_base_workflow_fixture(connection)
    add_job(connection, "j-upd-16", action="update-from-main", repo=REPO, ticket_id="16", created_at=NOW - 30)
    add_ci(connection, "16", HEAD_D, "pytest", "completed", "success", pr="116", run_id="9600", job_id="9601",
           created_at=NOW - 300, started_at=NOW - 290, completed_at=NOW - 200, runner_kind="github-hosted")
    add_ci(connection, "16", HEAD_D, "lint", "in_progress", pr="116", run_id="9600", job_id="9602",
           created_at=NOW - 300, started_at=NOW - 280, runner_kind="github-hosted")


def test_a_stale_ci_card_names_the_cause_alongside_its_progress(tmp_path: Path) -> None:
    snapshot = snapshot_with(tmp_path, behind_with_progress_fixture)

    card = snapshot["ci_lane"]["cards"][f"{REPO}#16"]
    assert card["progress"]["total"] == 2
    assert card["progress_text"] == f"{STALE_CAUSE} · 1/2 passed, 1 running, 0 failed"
    row = _fl_ci(snapshot)
    text = " ".join(_text(row.split(f'data-ci="{REPO}#16"')[1].split('<div class="tile ci ')[0]).split())
    assert STALE_CAUSE in text and "1/2 passed, 1 running, 0 failed" in text and "then update" in text


def test_a_queued_update_names_its_stale_ci_in_the_queue_lane(tmp_path: Path) -> None:
    snapshot = snapshot_with(tmp_path, behind_with_progress_fixture)

    (row,) = [r for r in snapshot["queued"] if r["job"] == "j-upd-16"]
    assert row["ci_cause"] == STALE_CAUSE
    assert all("ci_cause" not in r for r in snapshot["queued"] if r["job"] != "j-upd-16")
    html = _no_script(render_pages(snapshot)["index.html"])
    queue = html[html.index('id="queue"'):]
    assert STALE_CAUSE in queue
    assert queue.index(STALE_CAUSE) > queue.index(f"{REPO.split('/')[1]}#16")


@needs_node
def test_the_script_draws_a_stale_ci_queue_row_and_card_as_the_server_does(tmp_path: Path) -> None:
    from lib.dashboard_page import page_script
    snapshot = snapshot_with(tmp_path, behind_with_progress_fixture)
    card = _fl_ci_drawn(tmp_path / "floor", snapshot)
    assert card == _fl_ci(snapshot)
    assert STALE_CAUSE in card
    script = page_script(snapshot.get("statechart"))
    out = run_harness(tmp_path, POLL_HARNESS, script, snapshot, "main", IDS, [["snap", ["lanes"]]])
    drawn = out["steps"][0]["snap"]["lanes"]
    server = _section(_no_script(render_pages(snapshot)["index.html"]), "lanes")
    queue = drawn[drawn.index('id="queue"'):]
    assert STALE_CAUSE in queue
    assert queue[:queue.index("</ul>")] == server[server.index('id="queue"'):][:queue.index("</ul>")]
