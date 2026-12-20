from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from scripts import verify_dashboard
from tests.dashboard_test_support import BAR, CHROME, _snapshot, needs_node, run_harness
from tests.dashboard_test_support import HARNESS as HARNESS_BASE
from tests.test_dashboard_story import LIVE_ROW, RUNNING, STORY_IDS, _live_snapshot, _patched
from tests.test_dashboard_ticket_view import HASH, PICK_HARNESS, QA_RUN, _with_ids
from tests.test_qa_dashboard_lane import _load_lane, boot, ready_url

RUN_ID = "".join(QA_RUN["run"])
DETAIL = {"run_id": RUN_ID, "state": "reported", "verdict": "PASS", "lanes": [],
          "scenarios": [{"id": "qa-1", "result": "verified"}, {"id": "qa-2", "result": "failed"}]}
HARNESS = _patched(PICK_HARNESS, [
    ("        view: host ? host.textContent : null}});",
     "        view: host ? host.textContent : null, asks: asks.slice(),\n"
     "        pages: host ? (function walk(n, out) { if (n.tagName === 'a') out.push(n.attrs.href);"
     " (n.children || []).forEach(c => walk(c, out)); return out; })(host, []) : [],\n"
     "        rows: host ? (function walk(n, out) { if (n.tagName === 'tr' && n.children[0].tagName === 'th'"
     " && n.children[0].attrs.scope === 'row') out.push(n.children.map(c => c.textContent));"
     " (n.children || []).forEach(c => walk(c, out)); return out; })(host, []) : [],\n"
     "        selectable: host ? (function walk(n, out) { if (n.tagName === 'tr' && 'aria-selected' in n.attrs)"
     " out.push(n.children[0].textContent); (n.children || []).forEach(c => walk(c, out)); return out; })(host, []) : [],\n"
     "        selected: host ? (function walk(n) { if (n.attrs['aria-selected'] === 'true') return n.children[0].textContent;"
     " for (const c of n.children || []) { const f = walk(c); if (f) return f; } return null; })(host) : null,\n"
     "        sessionAsks: global.sessionAsks || 0,\n"
     "        rereads: held.filter(t => t.ms === 5000).length,\n"
     "        proof: ids['qa-proof'] && ids['qa-proof'].isConnected ? ids['qa-proof'].html() : null}});"),
    ("  const t = {fn}; held.push(t);", "  const t = {fn, ms}; held.push(t);"),
    ("  if (String(url).startsWith('/api/')) {\n",
     "  if (String(url).startsWith('/qa/runs/')) {\n"
     "    asks.push(url);\n"
     "    const text = (evalsAnswer || {})[url];\n"
     "    return Promise.resolve({ok: text !== undefined, status: text !== undefined ? 200 : 404,"
     " text: () => Promise.resolve(text || '')});\n"
     "  }\n"
     "  if (String(url).startsWith('/api/')) {\n"),
    ("    const answer = (evalsAnswer || {})[path] ||",
     "    if (path === '/api/session') global.sessionAsks = (global.sessionAsks || 0) + 1;\n"
     "    const given = (evalsAnswer || {})[path];\n"
     "    const answer = (Array.isArray(given) ? (given.length > 1 ? given.shift() : given[0]) : given) ||"),
])


def _qa_cell(tmp_path: Path, api: dict, polls: int = 0, clicks: tuple = (), then: tuple = (),
             same_hash: bool = True, harness: str = HARNESS, ticket: dict | None = None,
             qa: list[dict] | None = None, tail: str | None = None) -> list[dict]:
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    next(t for t in snapshot["tickets"] if t["ticket_id"] == "40").update(ticket or {})
    row = next(r for r in snapshot["running"] if r["ticket_id"] == "40")
    job = [j for v in row["flow"]["visits"] for j in v.get("jobs") or []][0]
    job["qa"] = {**QA_RUN, "result": "PASS"}
    records = json.loads(tickets_json(snapshot))
    records["tickets"][RUNNING]["qa"] = [QA_RUN] if qa is None else qa
    cell = HASH + (tail or "&job=" + "".join(job["job_parts"]))
    actions = [["settle", None], ["hashchange", cell], ["settle", None], ["strip", None]]
    actions += [["poll", {}], ["strip", None]] * polls
    for click in clicks:
        actions += [["click", click], ["settle", None], ["strip", None]]
    for action in then:
        actions += [action, ["settle", None], ["strip", None]]
    out = run_harness(tmp_path, harness, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      actions, HASH, json.dumps(records), api)
    strips = [step["strip"] for step in out["steps"] if "strip" in step]
    assert all(s["errors"] == [] for s in strips), strips
    if same_hash:
        assert all(s["hash"] == cell for s in strips), strips
        assert all(s["current"] == [s["cells"][0]] for s in strips), "the qa cell stays the current one"
    return strips


SUMMARY_SESSIONS = {
    "read-only lane (404)": {"status": 404, "body": {"error": "not-found"}},
    "signed in, qa_detail false": {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "x",
                                                           "qa_detail": False}},
    "signed out, qa_detail false": {"status": 200, "body": {"signed_in": False, "qa_detail": False}},
}


@needs_node
@pytest.mark.parametrize(("name", "session"), SUMMARY_SESSIONS.items(), ids=SUMMARY_SESSIONS.keys())
def test_the_qa_cell_opens_a_summary_and_never_asks_for_run_detail_without_qa_detail(
        tmp_path: Path, name: str, session: dict) -> None:
    strips = _qa_cell(tmp_path, {"/api/session": session}, polls=3)
    for strip in strips:
        assert "PASS" in strip["view"] and "2 of 2 verified" in strip["view"]
        assert "Summary only." in strip["view"]
        if name == "read-only lane (404)":
            assert "This copy of the dashboard does not serve the full detail." in strip["view"]
            assert "Limited mode." not in strip["view"]
        else:
            assert "Limited mode." in strip["view"]
            assert "QA detail is disabled on this dashboard session." in strip["view"]
            assert "This copy of the dashboard does not serve the full detail." not in strip["view"]
        assert "No evidence files were saved for this run." in strip["view"]
        assert f"/qa/runs/{RUN_ID}" not in strip["pages"]
        assert not [url for url in strip["asks"] if url.startswith("/api/qa/runs/")], strip["asks"]


QA_SESSION = {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "x", "qa_detail": True}}


@needs_node
@pytest.mark.parametrize("evidence", ["none", "present"])
def test_signed_in_detail_404_explains_missing_detail_and_recovers_via_try_again(
        tmp_path: Path, evidence: str) -> None:
    snap = {**QA_RUN, "result": "FAIL", "passed": 1, "scenarios": DETAIL["scenarios"], "evidence": evidence}
    replies = [{"status": 404, "body": {}}, {"status": 200, "body": GRADED}]
    missing, polled, recovered = _qa_cell(
        tmp_path,
        {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": replies},
        qa=[snap],
        then=(["poll", {}], ["click", {"button": "Try again", "cls": "qa-act"}]),
    )
    for strip in (missing, polled):
        assert "FAIL" in strip["view"] and "1 of 2 verified" in strip["view"]
        assert "This run's detail was not found." in strip["view"]
        assert "Try again" in strip["view"]
        assert "Summary only." not in strip["view"] and "Limited mode." not in strip["view"]
        assert sorted(strip["rows"]) == [["qa-1", "verified"], ["qa-2", "failed"]]
        assert _detail_reads(strip) == [f"/api/qa/runs/{RUN_ID}"]
        assert (f"/qa/runs/{RUN_ID}" in strip["pages"]) is (evidence == "present")
        if evidence == "none":
            assert "No evidence files were saved for this run." in strip["view"]
    assert _detail_reads(recovered) == [f"/api/qa/runs/{RUN_ID}"] * 2
    assert "This run's detail was not found." not in recovered["view"]
    assert "2 of 4 verified" in recovered["view"] and recovered["selected"] == "qa-2"


@needs_node
@pytest.mark.parametrize("recovered_session", [
    QA_SESSION,
    {"status": 200, "body": {"signed_in": False, "qa_detail": True}},
], ids=["signed-in", "signed-out"])
def test_session_503_shows_temporary_failure_without_background_retries_and_recovers(
        tmp_path: Path, recovered_session: dict) -> None:
    snap = {**QA_RUN, "result": "FAIL", "passed": 1, "scenarios": DETAIL["scenarios"], "evidence": "none"}
    api = {
        "/api/session": [{"status": 503, "body": {"error": "unavailable"}}, recovered_session],
        f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": GRADED},
    }
    degraded, polled_1, polled_2, recovered = _qa_cell(
        tmp_path, api, qa=[snap],
        then=(["poll", {}], ["poll", {}], ["click", {"button": "Try again", "cls": "qa-act"}]),
    )
    for strip in (degraded, polled_1, polled_2):
        assert "FAIL" in strip["view"] and "1 of 2 verified" in strip["view"]
        assert "Could not check your dashboard session right now." in strip["view"]
        assert "Try again" in strip["view"]
        assert "Summary only." not in strip["view"]
        assert "Limited mode." not in strip["view"]
        assert "does not serve the full detail" not in strip["view"]
        assert strip["sessionAsks"] == 1
        assert _detail_reads(strip) == []
        assert strip["rereads"] == 0
    assert recovered["sessionAsks"] == 2
    assert "Could not check your dashboard session right now." not in recovered["view"]
    if recovered_session["body"]["signed_in"]:
        assert _detail_reads(recovered) == [f"/api/qa/runs/{RUN_ID}"]
        assert "2 of 4 verified" in recovered["view"] and recovered["selected"] == "qa-2"
    else:
        assert _detail_reads(recovered) == []
        assert "Sign in to read this run's detail." in recovered["view"]


@needs_node
def test_unauthenticated_direct_host_prompts_sign_in_with_no_private_requests(tmp_path: Path) -> None:
    session = {"status": 200, "body": {"signed_in": False, "qa_detail": True}}
    strips = _qa_cell(tmp_path, {"/api/session": session}, polls=2)
    for strip in strips:
        assert "PASS" in strip["view"] and "2 of 2 verified" in strip["view"]
        assert "Sign in to read this run's detail." in strip["view"]
        assert "Sign in with GitHub" in strip["view"]
        assert "Summary only." not in strip["view"]
        assert "Limited mode." not in strip["view"]
        assert "Could not check your dashboard session right now." not in strip["view"]
        assert strip["sessionAsks"] == 1
        assert _detail_reads(strip) == []
        assert strip["rereads"] == 0


@needs_node
@pytest.mark.parametrize("status", [404, 405, 501])
def test_static_host_without_api_uses_static_summary_with_no_private_requests(tmp_path: Path, status: int) -> None:
    strips = _qa_cell(tmp_path, {"/api/session": {"status": status, "body": {"error": "not-found"}}}, polls=2)
    for strip in strips:
        assert "Summary only. This copy of the dashboard does not serve the full detail." in strip["view"]
        assert "Limited mode." not in strip["view"]
        assert "Could not check your dashboard session right now." not in strip["view"]
        assert strip["sessionAsks"] == 1
        assert _detail_reads(strip) == []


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


GRADED = {
    "run_id": RUN_ID, "state": "reported", "verdict": "FAIL",
    "scenarios": [
        {"id": "qa-1", "criterion": "ac-1", "pass_test": "Next shows the following page", "result": "verified"},
        {"id": "qa-2", "criterion": "ac-2", "pass_test": "On the last page, Next is disabled", "result": "failed",
         "base_result": "verified"},
        {"id": "qa-3", "criterion": "ac-3", "pass_test": "The arrow key turns the page", "result": "verified"},
        {"id": "qa-4", "criterion": "ac-4", "pass_test": "Both buttons stay in view", "result": "needs-human"},
    ],
    "not_live": [{"criterion": "ac-5", "reason": "Not tagged for live QA. Verified outside it."}],
    "lanes": [
        {"lane_no": 1, "kind": "head", "state": "reported", "has_stream": True, "agent_url": None},
        {"lane_no": 2, "kind": "base-check", "state": "reported", "has_stream": False,
         "agent_url": "https://cursor.com/agents?id=bc-1"},
    ],
}


@needs_node
def test_a_reported_run_is_graded_with_scenarios_not_live_rows_and_lanes(tmp_path: Path) -> None:
    first, picked = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                        f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": GRADED}},
                             clicks=[{"attr": {"data-tone": "ok", "aria-selected": "false"}}])
    view = first["view"]
    assert "FAIL" in view and "2 of 4 verified" in view
    assert "1 scenario failed, and it passes without this change. 1 needs your eyes." in view
    assert first["rows"] == [
        ["qa-2", "On the last page, Next is disabledac-2", "failed"],
        ["qa-4", "Both buttons stay in viewac-4", "needs you"],
        ["qa-1", "Next shows the following pageac-1", "verified"],
        ["qa-3", "The arrow key turns the pageac-3", "verified"],
        ["ac-5", "Not tagged for live QA. Verified outside it.", "not run live"],
    ]
    assert first["selected"] == "qa-2"
    lane = "#t=" + HASH[3:] + f"&qa={RUN_ID}&lane=1"
    assert lane in first["pages"] and "https://cursor.com/agents?id=bc-1" in first["pages"]
    assert "replay" in view and "cloud session ↗" in view
    assert picked["selected"] == "qa-1"
    assert picked["asks"] == [f"/api/qa/runs/{RUN_ID}"]


SIGN_IN = {"/api/session": QA_SESSION,
           "/api/signin": {"status": 200, "body": {"user_code": "ABCD-1234",
                                                   "verification_uri": "https://github.com/login/device", "interval": 1}},
           "/api/signin/poll": {"status": 200, "body": {"state": "signed-in", "login": "max", "csrf": "y"}}}
SIGN_OUT_AND_IN = (["click", {"button": "Sign out"}], ["poll", {}], ["click", {"button": "Sign in with GitHub"}],
                   ["poll", {}], ["poll", {}])


def _detail_reads(strip: dict) -> list[str]:
    return [url for url in strip["asks"] if url.startswith("/api/qa/runs/")]


@needs_node
@pytest.mark.parametrize("state", ["reported", "running"])
def test_run_detail_reads_stop_on_sign_out_and_resume_once_on_sign_in(tmp_path: Path, state: str) -> None:
    detail = GRADED if state == "reported" else {**GRADED, "state": "running", "verdict": None}
    strips = _qa_cell(tmp_path, {**SIGN_IN, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": detail}},
                      then=SIGN_OUT_AND_IN)
    opened, out, out_polled, signing, back, polled = strips
    assert _detail_reads(opened) == [f"/api/qa/runs/{RUN_ID}"]
    for strip in (out, out_polled):
        assert "Sign in to read this run's detail." in strip["view"] and "Summary only." not in strip["view"]
    assert _detail_reads(signing) == _detail_reads(opened), "no detail read while signed out"
    assert _detail_reads(back) == [f"/api/qa/runs/{RUN_ID}"] * 2, "one read on sign-in"
    assert "Summary only." not in back["view"]
    rereads = 0 if state == "reported" else 1
    assert len(_detail_reads(polled)) == 2 + rereads


@needs_node
def test_each_replay_link_selects_its_lane_base_checks_included(tmp_path: Path) -> None:
    lanes = [{**lane, "has_stream": True, "lane": [str(lane["lane_no"]) * 16, "b" * 16]} for lane in GRADED["lanes"]]
    streamed = {**GRADED, "lanes": lanes}
    hashes = ["#t=" + HASH[3:] + f"&qa={RUN_ID}&lane={n}" for n in (1, 2)]
    opened, *followed = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                            f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": streamed}},
                                 then=tuple(["hashchange", h] for h in hashes), same_hash=False)
    assert [h for h in hashes if h in opened["pages"]] == hashes, opened["pages"]
    for n, (hash_, strip) in enumerate(zip(hashes, followed), 1):
        assert strip["hash"] == hash_
        assert f"lane {n}" in strip["view"] and "Plan" in strip["view"] and "2 of 4 verified" not in strip["view"]


@needs_node
def test_a_checkpoints_lane_offers_its_cloud_session_instead_of_a_replay(tmp_path: Path) -> None:
    cloud = {**GRADED["lanes"][0], "has_stream": True, "feed": "checkpoints",
             "agent_url": "https://cursor.com/agents?id=bc-0"}
    (strip,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                   f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": {**GRADED, "lanes": [cloud]}}})
    assert cloud["agent_url"] in strip["pages"] and not [p for p in strip["pages"] if "&lane=" in p]


@needs_node
def test_an_all_verified_run_says_so_and_counts_criteria_not_run_live(tmp_path: Path) -> None:
    passed = {**GRADED, "verdict": "PASS",
              "scenarios": [{**s, "result": "verified"} for s in GRADED["scenarios"]]}
    (strip,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                   f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": passed}})
    assert "All 4 scenarios verified. 1 criterion was not run live." in strip["view"]
    assert strip["selected"] == "qa-1"


@needs_node
def test_a_run_with_no_lanes_yet_shows_waiting_rows_and_is_read_again(tmp_path: Path) -> None:
    running = {**GRADED, "state": "running", "verdict": None, "lanes": [],
               "scenarios": [{**s, "result": None} for s in GRADED["scenarios"]]}
    (strip,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                   f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": running}})
    assert "No verdicts yet. 0 of 0 lanes are still running." in strip["view"]
    assert [row[2] for row in strip["rows"]] == ["waiting"] * 4
    assert strip["rereads"] == 1


@needs_node
def test_a_running_run_embeds_its_head_lane_in_place_of_the_waiting_rows(tmp_path: Path) -> None:
    running = {**GRADED, "state": "running", "verdict": None,
               "scenarios": [{**s, "result": None} for s in GRADED["scenarios"]],
               "lanes": [GRADED["lanes"][1], {**GRADED["lanes"][0], "state": "running"}]}
    (strip,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                   f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": running}})
    assert "No verdicts yet." not in strip["view"] and "No scenario result observed yet." in strip["view"]
    assert "lane 1 · this change · running" in strip["view"] and "lane 2 · before it · reported" in strip["view"]
    assert [row[0] for row in strip["rows"]] == ["qa-1", "qa-2", "qa-3", "qa-4"]
    assert [row[-1] for row in strip["rows"]] == ["waiting"] * 4
    assert "Back to qa" not in strip["view"] and " verdicts" not in strip["view"]
    assert strip["rereads"] == 1


@needs_node
def test_a_waiting_run_is_read_again_until_it_reports(tmp_path: Path) -> None:
    running = {**GRADED, "state": "running", "verdict": None,
               "scenarios": [{**s, "result": None} for s in GRADED["scenarios"]]}
    reads = [{"status": 200, "body": running}] * 2 + [{"status": 200, "body": GRADED}]
    strips = _qa_cell(tmp_path, {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": reads}, polls=4)
    waiting, still, reported, *after = strips
    for strip in (waiting, still):
        assert [row[-1] for row in strip["rows"]] == ["waiting"] * 4 and strip["rereads"] == 1
    assert "2 of 4 verified" in reported["view"] and "scenarios checked" not in reported["view"]
    assert reported["rereads"] == 0
    assert all(_detail_reads(s) == [f"/api/qa/runs/{RUN_ID}"] * 3 for s in [reported, *after])


@needs_node
@pytest.mark.parametrize("base_result", [None, "verified"], ids=["missing", "stale"])
def test_blocked_base_timeout_keeps_head_results_and_failed_proof(tmp_path: Path, base_result: str | None) -> None:
    first, failed, third, fourth = GRADED["scenarios"]
    head, base = GRADED["lanes"]
    output = f"/qa/runs/{RUN_ID}/lane-1/qa-2/pass-test-output.txt"
    blocked = {
        **GRADED, "verdict": "BLOCKED", "reason": "Base comparison could not finish.",
        "lanes": [head, {**base, "state": "timed-out", "reason": "Lane exceeded its deadline."}],
        "scenarios": [
            {"id": "qa-5", "pass_test": "Go back", "result": None}, first,
            {**failed, "base_result": base_result, "asked_lane_no": 1, "observed": "Next stayed enabled.",
             "files": [{"path": "qa-2/pass-test-output.txt", "lane_no": 1, "exists": True, "url": output}]},
            third, fourth,
        ],
    }
    opened, picked = _qa_cell(tmp_path, {
        "/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": blocked},
        output: "Last page check failed.",
    }, clicks=[{"attr": {"data-tone": "ok", "aria-selected": "false"}}])
    assert "BLOCKED" in opened["view"] and blocked["reason"] in opened["view"]
    assert " of 5 verified" not in opened["view"] and "without this change" not in opened["view"]
    assert [(row[0], row[2]) for row in opened["rows"]] == [
        ("qa-2", "failed"), ("qa-4", "needs you"), ("qa-1", "verified"), ("qa-3", "verified"),
        ("qa-5", "not run"), ("ac-5", "not run live"),
    ]
    assert opened["selectable"] == ["qa-2", "qa-4", "qa-1", "qa-3"]
    assert "2 · before it · timed-out" in opened["view"] and "Lane exceeded its deadline." in opened["view"]
    assert "replay" in opened["view"]
    assert opened["selected"] == "qa-2" and "qa-2 · ac-2" in opened["proof"]
    assert "Next stayed enabled." in opened["proof"] and "Last page check failed." in opened["proof"]
    assert picked["selected"] == "qa-1" and "qa-1 · ac-1" in picked["proof"]


@needs_node
def test_a_blocked_run_shows_its_reason_and_each_lanes_doctor_line(tmp_path: Path) -> None:
    blocked = {**GRADED, "verdict": "BLOCKED", "reason": "No lane could boot the dashboard.",
               "scenarios": [{**s, "result": None} for s in GRADED["scenarios"]],
               "lanes": [{**lane, "doctor": f"doctor {lane['lane_no']}: docker is not running"}
                         for lane in GRADED["lanes"]]}
    (strip,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                   f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": blocked}})
    assert "BLOCKED" in strip["view"] and "No lane could boot the dashboard." in strip["view"]
    assert "doctor 1: docker is not running" in strip["view"] and "doctor 2" in strip["view"]
    assert strip["rows"] == [] and "verified" not in strip["view"]
    assert strip["proof"] is None


SESSION_HARNESS = _patched(HARNESS_BASE, [
    ("global.fetch = (url, opts) => {\n",
     "global.fetch = (url, opts) => {\n"
     "  if (url === '/api/session') { const how = JSON.parse(evalsText).session;\n"
     "    if (how === 'throws') throw new Error('bad fetch ' + url);\n"
     "    if (how === 'rejects') return Promise.reject(new Error('offline'));\n"
     "    if (how === 'pending') return new Promise(() => {});\n"
     "    if (how === '503') return Promise.resolve({ok: false, status: 503, json: () => Promise.resolve({error: 'unavailable'})});\n"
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
@pytest.mark.parametrize("how", ["throws", "rejects", "404", "503"])
@pytest.mark.parametrize("page", SESSION_PAGES)
def test_a_session_that_settles_without_an_answer_does_not_repaint_the_page(
        tmp_path: Path, page: str, how: str) -> None:
    assert _renders(tmp_path, page, how) == _renders(tmp_path, page, "pending")


@needs_node
def test_a_direct_route_keeps_the_compact_runner_fact(tmp_path: Path) -> None:
    direct = {
        **GRADED,
        "route": {
            "primary": QA_RUN["runner"], "serving": QA_RUN["runner"],
            "moves": [], "start": "started", "refusal": None, "executed": 4,
        },
    }
    (strip,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": direct}})
    assert f"{QA_RUN['runner']} · {QA_RUN['scope']} · 2 lanes" in strip["view"]
    for phrase in ("first", "fallback", "refused", "No tests ran", "→"):
        assert phrase not in strip["view"], phrase


@needs_node
def test_fallback_route_and_pre_acceptance_refusal_render_in_order_and_drop_on_switch(tmp_path: Path) -> None:
    blocked_id = "b" * 32
    blocked_snap = {
        **QA_RUN, "run": [blocked_id[:16], blocked_id[16:]], "runner": "claude-cloud",
        "result": "BLOCKED", "passed": 0, "total": 4, "lanes": 2, "lane_nos": [1, 2], "elapsed_seconds": 30,
    }
    blocked_detail = {
        **GRADED, "run_id": blocked_id, "verdict": "BLOCKED", "reason": None,
        "scenarios": [{**s, "result": None} for s in GRADED["scenarios"]],
        "lanes": [
            {"lane_no": 1, "kind": "head", "state": "gap", "reason": "launch-failed:LaunchFailed"},
            {"lane_no": 2, "kind": "base-check", "state": "gap", "reason": "launch-failed:LaunchFailed"},
        ],
        "route": {
            "primary": "cursor-cloud", "serving": "claude-cloud",
            "moves": [{"from": "cursor-cloud", "to": "claude-cloud", "reason": "usage-limit",
                       "stage": "launch", "lane_no": 1, "attempt": 1}],
            "start": "not-started", "refusal": "workspace", "executed": 0,
        },
    }
    direct_detail = {
        **GRADED,
        "route": {"primary": QA_RUN["runner"], "serving": QA_RUN["runner"],
                  "moves": [], "start": "started", "refusal": None, "executed": 4},
    }
    blocked_view, failed_view = _qa_cell(
        tmp_path,
        {
            "/api/session": QA_SESSION,
            f"/api/qa/runs/{blocked_id}": {"status": 200, "body": blocked_detail},
            f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": direct_detail},
        },
        qa=[QA_RUN, blocked_snap],
        tail=f"&qa={blocked_id}",
        then=(["hashchange", HASH + f"&qa={RUN_ID}"],),
        same_hash=False,
    )
    ordered = [
        "Cursor first · usage limit · Claude fallback",
        "Claude refused the workspace before accepting the run. No tests ran (0 scenarios executed).",
        "1 · this change · gap · Cursor → Claude · usage limit",
    ]
    positions = [blocked_view["view"].index(part) for part in ordered]
    assert positions == sorted(positions), (positions, blocked_view["view"])
    assert blocked_view["view"].count("Cursor → Claude") == 1
    assert "2 · before it · gap" in blocked_view["view"]
    assert blocked_view["rows"] == []

    assert "FAIL" in failed_view["view"] and "2 of 4 verified" in failed_view["view"]
    assert f"{QA_RUN['runner']} · {QA_RUN['scope']} · 2 lanes" in failed_view["view"]
    for leaked in ("Cursor first", "usage limit", "Claude fallback", "refused", "No tests ran",
                   "0 scenarios executed", "Cursor → Claude"):
        assert leaked not in failed_view["view"], leaked


@needs_node
@pytest.mark.parametrize(("route", "want_header", "want_note", "forbid"), [
    (
        {"primary": "cursor-cloud", "serving": "claude-cloud",
         "moves": [{"from": "cursor-cloud", "to": "claude-cloud", "reason": "unknown",
                    "stage": None, "lane_no": None, "attempt": None}],
         "start": "started", "refusal": None, "executed": 4},
        "Cursor first · cause unavailable · Claude fallback",
        None,
        ("No tests ran", "refused"),
    ),
    (
        {"primary": "claude-cloud", "serving": "claude-cloud", "moves": [],
         "start": "not-started", "refusal": "setup", "executed": 0},
        f"{QA_RUN['runner']} · {QA_RUN['scope']} · 2 lanes",
        "Claude refused setup before accepting the run. No tests ran (0 scenarios executed).",
        ("first", "fallback"),
    ),
    (
        {"primary": "cursor-cloud", "serving": "claude-cloud",
         "moves": [{"from": "cursor-cloud", "to": "claude-cloud", "reason": "busy",
                    "stage": "claim", "lane_no": 1, "attempt": 1}],
         "start": "not-started", "refusal": "launch", "executed": 0},
        "Cursor first · busy · Claude fallback",
        "Claude could not accept the run. No tests ran (0 scenarios executed).",
        ("refused",),
    ),
], ids=["accepted-unknown-reason", "direct-setup-refusal", "fallback-launch-refusal"])
def test_route_variants_render_bounded_reasons_and_refusals(
        tmp_path: Path, route: dict, want_header: str, want_note: str | None, forbid: tuple[str, ...]) -> None:
    detail = {**GRADED, "route": route}
    (strip,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": detail}})
    assert want_header in strip["view"]
    if want_note is not None:
        assert want_note in strip["view"]
    for text in forbid:
        assert text not in strip["view"], text


BLOCKED_PROBE = r"""(() => {
  const rect = el => {
    const r = el.getBoundingClientRect();
    return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height};
  };
  const head = document.querySelector('#tk-view .qa-head');
  const facts = head && head.querySelector('.qa-facts');
  const says = head && head.querySelector('.qa-says');
  const note = head && head.querySelector('.qa-route-note');
  const lanes = document.querySelector('#tk-view .qa-lanes');
  const laneRows = [...document.querySelectorAll('#tk-view .qa-lanes .qa-lane')];
  if (!head || !facts || !says || !note || !lanes || !laneRows.length) return null;
  const textRects = el => {
    const out = [];
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (!node.textContent.trim()) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const r = range.getBoundingClientRect();
      out.push({text: node.textContent.trim(), left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                width: r.width, height: r.height});
    }
    return out;
  };
  return {
    pathname: location.pathname,
    innerWidth: window.innerWidth,
    scrollWidth: document.scrollingElement.scrollWidth,
    headText: head.innerText,
    lanesText: lanes.innerText,
    tableRows: document.querySelectorAll('#tk-view tr.qa-row').length,
    head: rect(head),
    facts: rect(facts),
    says: rect(says),
    note: rect(note),
    laneBoxes: laneRows.map(rect),
    textBounds: [...textRects(facts), ...textRects(note), ...laneRows.flatMap(textRects)],
  };
})()"""


@pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")
@pytest.mark.parametrize(("width", "height"), [(390, 844), (1440, 900)], ids=["390x844", "1440x900"])
def test_blocked_fallback_run_reads_in_order_and_switches_to_failed_proof(
        tmp_path: Path, width: int, height: int) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        with verify_dashboard.chrome(Path(CHROME), (width, height), 30) as browser:
            browser.send("Page.navigate", url=f"{origin}/session-drawer/")
            live_job = browser.wait(
                r"document.querySelector('#drawer-jobs')?.textContent.match(/live:\s*(\w+)/)?.[1]", "live job"
            )
            blocked_run = browser.wait("document.querySelector('#drawer-qa-blocked')?.textContent.trim()", "blocked run")
            assert blocked_run == lane.HELD_BLOCKED_RUN
            browser.click(verify_dashboard.by_text("a", "Open the Floor"), "Open the Floor")
            browser.wait(verify_dashboard.DASHBOARD_READY, "Floor live")
            browser.click(f"document.querySelector('a.tile[href$=\"&job={live_job}\"]')", "live job tile")
            browser.click(verify_dashboard.by_text("#run-thread button", "Sign in with GitHub"), "Sign in with GitHub")
            browser.wait(
                "document.querySelector('#run-thread')?.innerText.includes('qa-approver')"
                " && document.querySelector('#run-head .sd-badge')?.textContent.trim() === 'LIVE'",
                "signed in",
            )

            browser.send("Page.navigate", url=f"{origin}/ticket.html#t=maxharris1%2Ffactory%237&qa={blocked_run}")
            browser.wait(verify_dashboard.DASHBOARD_READY, "blocked run page ready")
            seen = browser.wait(BLOCKED_PROBE, "blocked run route and refusal")

            assert seen["pathname"] == "/ticket.html"
            assert seen["scrollWidth"] <= width, seen
            assert seen["tableRows"] == 0, seen
            sequence = [
                "Cursor first",
                "usage limit",
                "Claude fallback",
                "Claude refused the workspace before accepting the run.",
                "No tests ran (0 scenarios executed).",
            ]
            offsets = [seen["headText"].index(part) for part in sequence]
            assert offsets == sorted(offsets), (offsets, seen["headText"])
            assert "1 · this change · gap · Cursor → Claude · usage limit" in seen["lanesText"]
            assert "launch-failed:LaunchFailed" in seen["lanesText"]
            for name in ("head", "facts", "says", "note"):
                box = seen[name]
                assert box["width"] > 0 and box["height"] > 0, (name, box)
                assert 0 <= box["left"] and box["right"] <= width + 0.5, (name, box)
            assert seen["facts"]["right"] <= seen["head"]["right"] + 0.5
            assert seen["note"]["right"] <= seen["head"]["right"] + 0.5
            for item in seen["textBounds"]:
                assert item["width"] > 0 and item["height"] > 0, item
                assert 0 <= item["left"] and item["right"] <= width + 0.5, item

            if width >= 900:
                browser.click(verify_dashboard.by_text("a.tb-pick", verify_dashboard.FAILED_QA_CELL), "failed run cell")
            else:
                browser.send("Page.navigate", url=f"{origin}/ticket.html#t=maxharris1%2Ffactory%237&qa={lane.HELD_QA_RUN}")
            proof = browser.wait(verify_dashboard.SETTLED_PROOF, "failed run proof")
            assert (proof["selected"], proof["proof"], proof["criterion"]) == ("qa-2", "qa-2", "ac-2")
            failed_view = browser.evaluate(
                "({text: document.getElementById('tk-view').innerText, "
                "scrollWidth: document.scrollingElement.scrollWidth})"
            )
            assert failed_view["scrollWidth"] <= width, failed_view
            assert "local-docker · full · 2 lanes" in failed_view["text"]
            assert "Criterion 2 reads as the brief says." in failed_view["text"]
            for leaked in ("Cursor first", "usage limit", "Claude fallback", "refused the workspace",
                           "No tests ran", "0 scenarios executed", "Cursor → Claude"):
                assert leaked not in failed_view["text"], leaked
            assert browser.events == [], browser.events
    finally:
        process.kill()
        process.wait(timeout=10)
