from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import BAR, _snapshot, needs_node, run_harness
from tests.dashboard_test_support import HARNESS as HARNESS_BASE
from tests.test_dashboard_story import LIVE_ROW, RUNNING, STORY_IDS, _live_snapshot, _patched
from tests.test_dashboard_ticket_view import HASH, PICK_HARNESS, QA_RUN, _with_ids

RUN_ID = "".join(QA_RUN["run"])
DETAIL = {"run_id": RUN_ID, "state": "reported", "verdict": "PASS", "lanes": [],
          "scenarios": [{"id": "qa-1", "result": "verified"}, {"id": "qa-2", "result": "failed"}]}
HARNESS = _patched(PICK_HARNESS, [
    ("        view: host ? host.textContent : null}});",
     "        view: host ? host.textContent : null, asks: asks.slice(),\n"
     "        pages: host ? (function walk(n, out) { if (n.tagName === 'a') out.push(n.attrs.href);"
     " (n.children || []).forEach(c => walk(c, out)); return out; })(host, []) : []}});"),
])


def _qa_cell(tmp_path: Path, api: dict, polls: int = 0) -> list[dict]:
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    row = next(r for r in snapshot["running"] if r["ticket_id"] == "40")
    job = [j for v in row["flow"]["visits"] for j in v.get("jobs") or []][0]
    job["qa"] = {**QA_RUN, "result": "PASS"}
    records = json.loads(tickets_json(snapshot))
    records["tickets"][RUNNING]["qa"] = [QA_RUN]
    cell = HASH + "&job=" + "".join(job["job_parts"])
    actions = [["settle", None], ["hashchange", cell], ["settle", None], ["strip", None]]
    actions += [["poll", {}], ["strip", None]] * polls
    out = run_harness(tmp_path, HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      actions, HASH, json.dumps(records), api)
    strips = [step["strip"] for step in out["steps"] if "strip" in step]
    assert all(s["hash"] == cell and s["errors"] == [] for s in strips), strips
    assert all(s["current"] == [s["cells"][0]] for s in strips), "the qa cell stays the current one"
    return strips


SUMMARY_SESSIONS = {
    "read-only lane (404)": {"status": 404, "body": {"error": "not-found"}},
    "signed in, qa_detail false": {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "x",
                                                           "qa_detail": False}},
    "signed out, qa_detail false": {"status": 200, "body": {"signed_in": False, "qa_detail": False}},
}


@needs_node
@pytest.mark.parametrize("session", SUMMARY_SESSIONS.values(), ids=SUMMARY_SESSIONS.keys())
def test_the_qa_cell_opens_a_summary_and_never_asks_for_run_detail_without_qa_detail(
        tmp_path: Path, session: dict) -> None:
    strips = _qa_cell(tmp_path, {"/api/session": session}, polls=3)
    for strip in strips:
        assert "QA PASS" in strip["view"] and "Summary only." in strip["view"], strip["view"]
        assert f"/qa/runs/{RUN_ID}" in strip["pages"]
        assert not [url for url in strip["asks"] if url.startswith("/api/qa/runs/")], strip["asks"]


QA_SESSION = {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "x", "qa_detail": True}}


@needs_node
def test_with_qa_detail_a_reported_run_is_fetched_once_across_polls(tmp_path: Path) -> None:
    strips = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                 f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": DETAIL}}, polls=3)
    assert strips[-1]["asks"] == [f"/api/qa/runs/{RUN_ID}"]
    assert all("1 of 2 verified" in s["view"] and "Summary only." not in s["view"] for s in strips)


@needs_node
def test_a_failed_detail_read_offers_try_again(tmp_path: Path) -> None:
    (strip,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                   f"/api/qa/runs/{RUN_ID}": {"status": 500, "body": {"error": "boom"}}})
    assert "Could not load this run's detail." in strip["view"] and "Try again" in strip["view"]


SESSION_HARNESS = _patched(HARNESS_BASE, [
    ("global.fetch = (url, opts) => {\n",
     "global.fetch = (url, opts) => {\n"
     "  if (url === '/api/session') { const how = JSON.parse(evalsText).session;\n"
     "    if (how === 'throws') throw new Error('bad fetch ' + url);\n"
     "    if (how === 'rejects') return Promise.reject(new Error('offline'));\n"
     "    if (how === 'pending') return new Promise(() => {});\n"
     "    return Promise.resolve({ok: false, status: 404, json: () => Promise.resolve({error: 'not-found'})}); }\n"),
    ("process.stdout.write(JSON.stringify({fetches, steps,",
     "process.stdout.write(JSON.stringify({renders: global.renders || 0, fetches, steps,"),
])


SESSION_PAGES = {"floor": ["fl-work"], "story": ["storyview"], "backlog": ["bl-gates-body"],
                 "machine": ["mc-fix", "mc-devices"], "routing_mix": ["routing"]}


def _renders(tmp_path: Path, page: str, how: str) -> int:
    snapshot = _snapshot(tmp_path / page / how)
    script = _patched(render_static_assets(snapshot)["app.js"],
                      [("  function render(d) {\n", "  function render(d) {\n    global.renders = (global.renders || 0) + 1;\n")])
    out = run_harness(tmp_path / page / how, SESSION_HARNESS, script, snapshot, page, BAR + SESSION_PAGES[page], [], "",
                      tickets_json(snapshot), {"session": how})
    return out["renders"]


@needs_node
@pytest.mark.parametrize("how", ["throws", "rejects", "404"])
@pytest.mark.parametrize("page", SESSION_PAGES)
def test_a_session_that_settles_without_an_answer_does_not_repaint_the_page(
        tmp_path: Path, page: str, how: str) -> None:
    assert _renders(tmp_path, page, how) == _renders(tmp_path, page, "pending")
