from __future__ import annotations

import copy
import json
import re
import urllib.parse
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot, render_pages, render_static_assets, tickets_json
from lib.qa_run_detail import read_qa_run_detail
from tests.dashboard_test_support import POLL_HARNESS, needs_node, run_harness
from tests.test_dashboard import NOW
from tests.test_dashboard_floor import EVENT_SOURCE
from tests.test_dashboard_story import (
    LIVE_ROW,
    RUNNING,
    STORY_HARNESS,
    STORY_IDS,
    _live_snapshot,
    _patched,
    _query,
)

DETACH_HARNESS = _patched(STORY_HARNESS, [
    ("  removeChild(child) { this.children = this.children.filter(c => c !== child); child.parentNode = null; return child; }",
     "  removeChild(child) { this.children = this.children.filter(c => c !== child); child.parentNode = null; settle(); return child; }"),
    ("    this.children = kids; kids.forEach(c => { c.parentNode = this; }); this._text = ''; }",
     "    this.children = kids; kids.forEach(c => { c.parentNode = this; }); this._text = ''; settle(); }"),
    ("const steps = [];",
     "const steps = [];\n" + EVENT_SOURCE + "\n"
     "let marked = null, detaches = 0, blurs = 0, ready = false;\n"
     "function settle() {\n"
     "  if (!ready) return;\n"
     "  if (marked && !marked.isConnected) detaches += 1;\n"
     "  if (focusedNode && !focusedNode.isConnected) { focusedNode = null; blurs += 1; }\n"
     "}\n"
     "function inView(pred) { return find(ids.storyview, pred); }"),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'mark') {\n"
     "      marked = inView(n => n.attrs.id === 'tk-view');\n"
     "    } else if (kind === 'type') {\n"
     "      const input = inView(n => n.tagName === 'input');\n"
     "      input.focus();\n"
     "      input.value = arg;\n"
     "    } else if (kind === 'look') {\n"
     "      const host = inView(n => n.attrs.id === 'tk-view');\n"
     "      const input = host && find(host, n => n.tagName === 'input');\n"
     "      const at = document.activeElement;\n"
     "      steps.push({look: {same: !!host && host === marked, detaches, blurs, text: host ? host.textContent : null,\n"
     "        value: input ? input.value : null, focused: !!input && at === input}});\n"
     "    } else if (kind === 'record') {"),
    ("eval(script);", "ready = true;\neval(script);"),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'view') {\n"
     "      const host = inView(n => n.attrs.id === 'tk-view');\n"
     "      const root = host.children[0];\n"
     "      if (!window.rvRoot) window.rvRoot = root;\n"
     "      const slots = {};\n"
     "      ['run-head', 'run-thread', 'run-composer', 'run-rail'].forEach(id => {\n"
     "        const n = find(host, x => x.attrs.id === id); slots[id] = n ? n.children.length : null; });\n"
     "      const rail = find(host, x => x.attrs.id === 'run-rail');\n"
     "      const strip = find(host, x => x.tagName === 'canvas');\n"
     "      steps.push({view: {root: host.children.map(c => c.className), same: root === window.rvRoot, slots,\n"
     "        rail_in: rail && rail.parentNode.className, strip: strip && strip.attrs['data-px']}});\n"
     "    } else if (kind === 'record') {"),
])

STUB = """
  tkRegister('job', (function () {
    var host = null, n = 0;
    return {
      mount: function (h) { host = h; window.stubMounts = (window.stubMounts || 0) + 1; host.replaceChildren(el('input'), el('span')); },
      update: function () { n += 1; host.children[1].textContent = 'update ' + n; },
      unmount: function () { host = null; }
    };
  })());
"""


def _run(tmp_path: Path, snapshot: dict, actions: list, stub: bool = False) -> dict:
    assert 'data-page="story"' in render_pages(snapshot)["ticket.html"]
    script = render_static_assets(snapshot)["app.js"]
    if stub:
        script = _patched(script, [("  tkRegister('job', RUN_VIEW);\n", "  tkRegister('job', RUN_VIEW);\n" + STUB)])
        actions = actions + [["mounts", None]]
    harness = _patched(DETACH_HARNESS, [("    } else if (kind === 'mark') {",
                                       "    } else if (kind === 'mounts') {\n"
                                       "      steps.push({mounts: window.stubMounts});\n"
                                       "    } else if (kind === 'mark') {")])
    return run_harness(tmp_path, harness, script, snapshot, "story", STORY_IDS, actions, _query(RUNNING),
                       tickets_json(snapshot))


def _looks(out: dict) -> list[dict]:
    return [step["look"] for step in out["steps"] if "look" in step]


def _with_commands(snapshot: dict, commands: int) -> dict:
    running = copy.deepcopy(snapshot["running"])
    row = next(r for r in running if r["ticket_id"] == "40")
    row["telemetry"]["commands"] = commands
    return {"running": running}


def _with_state(snapshot: dict, state: str) -> dict:
    running = copy.deepcopy(snapshot["running"])
    row = next(r for r in running if r["ticket_id"] == "40")
    row["job_state"] = state
    return {"running": running}


@needs_node
def test_the_job_view_is_the_run_view_and_its_host_is_the_same_node_across_five_polls(tmp_path: Path) -> None:
    snapshot = _live_snapshot(tmp_path, LIVE_ROW)
    next(r for r in snapshot["running"] if r["ticket_id"] == "40")["telemetry"]["has_stream"] = True
    states = ["running", "stale", "dead", "running", "stale"]
    actions: list = [["mark", None], ["look", None], ["view", None]]
    for state in states:
        actions += [["poll", _with_state(snapshot, state)], ["look", None], ["view", None]]
    out = _run(tmp_path, snapshot, actions)
    looks, views = _looks(out), [step["view"] for step in out["steps"] if "view" in step]
    assert len(looks) == len(views) == 6
    assert all(look["same"] for look in looks), "every poll keeps the one #tk-view node"
    assert looks[-1]["detaches"] == 0, "no poll took #tk-view out of the page"
    assert all(v["root"] == ["rv"] and v["same"] for v in views), "the run view mounts once and is never rebuilt"
    streamed = {"run-head": 3, "run-thread": 3, "run-composer": 0, "run-rail": 4}
    for view in views:
        assert view["slots"] == streamed, (
            "the thread holds rows, running and drop lines, and the rail holds Activity, Plan, Tests and This run")
    assert [s["stream"] for s in out["steps"] if "stream" in s] == ["open"], "five polls open one stream"
    assert all(v["rail_in"] == "rv-side" for v in views)
    assert all("Live run" not in look["text"] for look in looks)
    assert [v["strip"] for v in views] == ["scan", "scan", "decay", "static", "scan", "decay"], "the strip follows the job state"


@needs_node
def test_a_stub_view_keeps_a_typed_draft_and_focus_across_three_polls(tmp_path: Path) -> None:
    snapshot = _live_snapshot(tmp_path, LIVE_ROW)
    actions: list = [["mark", None], ["type", "half a thought"], ["look", None]]
    actions += [["poll", {}], ["look", None]] * 3
    out = _run(tmp_path, snapshot, actions, stub=True)
    looks = _looks(out)
    assert [look["value"] for look in looks] == ["half a thought"] * 4
    assert all(look["focused"] and look["same"] for look in looks)
    assert (looks[-1]["detaches"], looks[-1]["blurs"]) == (0, 0)
    counts = [int(look["text"].removeprefix("update ")) for look in looks]
    assert counts == sorted(set(counts)), "each poll calls update"
    assert out["steps"][-1] == {"mounts": 1}, "a poll updates the view and never mounts it again"


PICK_HARNESS = _patched(DETACH_HARNESS, [
    ("const steps = [];",
     "const steps = [];\nconst errors = [];\nconsole.error = (...args) => { errors.push(args.map(String).join(' ')); };"),
    ("    } else if (kind === 'mark') {",
     "    } else if (kind === 'strip') {\n"
     "      const host = inView(n => n.attrs.id === 'tk-view');\n"
     "      const cells = [];\n"
     "      (function walk(n) { if (/^tb-cell( live)?$/.test(n.className || '')) cells.push(n);"
     " (n.children || []).forEach(walk); })(ids.storyview);\n"
     "      steps.push({strip: {hash: location.hash, errors: errors.slice(), cells: cells.map(c => c.textContent),\n"
     "        hrefs: cells.map(c => { const a = find(c, n => n.tagName === 'a'); return a ? a.attrs.href : null; }),\n"
     "        current: cells.filter(c => c.attrs['aria-current'] === 'true').map(c => c.textContent),\n"
     "        view: host ? host.textContent : null}});\n"
     "    } else if (kind === 'mark') {"),
])
HASH = "#t=" + urllib.parse.quote(RUNNING, safe="")
LOOK = ["strip", None]


def _with_ids(snapshot: dict) -> dict:
    row = next(r for r in snapshot["running"] if r["ticket_id"] == "40")
    jobs = [j for v in row["flow"]["visits"] for j in v.get("jobs") or []]
    for n, job in enumerate(jobs):
        job["job_parts"] = [f"{n:016x}", "f" * 16]
    row["job_parts"] = jobs[-1]["job_parts"]
    return snapshot


def _pick(tmp_path: Path, snapshot: dict, hash_: str, actions: list, qa: list | None = None) -> tuple[list[dict], str]:
    script = render_static_assets(snapshot)["app.js"]
    records = json.loads(tickets_json(snapshot))
    if qa is not None:
        records["tickets"][RUNNING]["qa"] = qa
    out = run_harness(tmp_path, PICK_HARNESS, script, snapshot, "story", STORY_IDS, actions, hash_,
                      json.dumps(records))
    return [step["strip"] for step in out["steps"] if "strip" in step], json.dumps(out)


@needs_node
def test_a_strip_cell_selects_its_job_and_back_returns_to_the_live_cell(tmp_path: Path) -> None:
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    (first,), _ = _pick(tmp_path, snapshot, HASH, [LOOK])
    oldest_href = first["hrefs"][0]
    assert all(re.fullmatch(re.escape(HASH) + "&job=[0-9a-f]{32}", h) for h in first["hrefs"]), first["hrefs"]
    strips, raw = _pick(tmp_path, snapshot, HASH, [LOOK, ["hashchange", oldest_href], LOOK, ["hashchange", HASH], LOOK])
    live, oldest, back = strips
    assert live["current"] == [first["cells"][-1]] and live["current"][0].endswith(" live")
    assert (oldest["hash"], oldest["current"]) == (oldest_href, [first["cells"][0]])
    assert "LIVE" in live["view"] and "LIVE" not in oldest["view"]
    assert "Open live transcript" not in live["view"] and "Open live transcript" not in oldest["view"]
    assert (back["hash"], back["current"]) == (HASH, live["current"])
    assert "LIVE" in back["view"] and "Open live transcript" not in back["view"]
    assert [s["errors"] for s in strips] == [[], [], []] and "RELOAD" not in raw


@needs_node
@pytest.mark.parametrize("tail", ["&job=" + "ab" * 16, "&job=garbage", "&job=", "&qa=" + "cd" * 16 + "&lane=9"])
def test_an_unknown_job_id_falls_back_to_the_default(tmp_path: Path, tail: str) -> None:
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    (default,), _ = _pick(tmp_path, snapshot, HASH, [LOOK])
    (strip,), raw = _pick(tmp_path, snapshot, HASH + tail, [LOOK])
    assert strip["hash"] == HASH + tail
    assert (strip["current"], strip["view"]) == (default["current"], default["view"])
    assert "LIVE" in strip["view"] and "Open live transcript" not in strip["view"]
    assert strip["errors"] == [] and "RELOAD" not in raw


QA_RUN = {"run": ["0123456789abcdef", "fedcba9876543210"], "runner": "claude-cloud", "arm": "primary",
          "state": "reported", "scope": "full", "result": "PASS", "lanes": 1, "lane_nos": [1, 2],
          "passed": 2, "total": 2, "evidence": "none", "evidence_label": "no evidence", "elapsed_seconds": 41}


@needs_node
@pytest.mark.parametrize(("tail", "lane"), [("", False), ("&lane=2", True), ("&lane=3", False), ("&lane=0", False)])
def test_a_qa_run_and_lane_select_by_address(tmp_path: Path, tail: str, lane: bool) -> None:
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    (strip,), _ = _pick(tmp_path, snapshot, HASH + "&qa=0123456789abcdeffedcba9876543210" + tail, [LOOK], [QA_RUN])
    assert "Open live transcript" not in strip["view"]
    assert ("PASS" in strip["view"] and "2 of 2 verified" in strip["view"]) is (not lane)
    assert ("Read-only view." in strip["view"]) is lane
    assert strip["errors"] == []


ACTIVE = {**QA_RUN, "repo": "MaxHarris1/Cleffy", "ticket_id": "40", "state": "running",
          "result": None, "passed": None, "total": None}
OTHER = {**ACTIVE, "run": ["a" * 16, "b" * 16], "runner": "cursor-cloud"}


def _qa_snapshot(tmp_path: Path, runs: list[dict], *, idle: bool = False) -> dict:
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    if idle:
        snapshot["running"] = [r for r in snapshot["running"] if r["ticket_id"] != "40"]
    snapshot["qa"]["runs"] = runs
    return snapshot


@needs_node
@pytest.mark.parametrize("state", ["queued", "running"])
def test_ticket_opens_newest_active_primary_on_current_head_before_history_refreshes(tmp_path: Path, state: str) -> None:
    runs = [OTHER, {**ACTIVE, "state": state}, {**OTHER, "arm": "shootout", "run": ["c" * 16] * 2},
            {**OTHER, "ticket_id": "41", "run": ["d" * 16] * 2},
            {**OTHER, "repo": "another/cleffy", "run": ["e" * 16] * 2}]
    snapshot = _qa_snapshot(tmp_path, runs, idle=True)
    (opened, polled), _ = _pick(tmp_path, snapshot, HASH, [LOOK, ["poll", {}], LOOK], [OTHER])
    for strip in (opened, polled):
        assert strip["hash"] == HASH and not strip["errors"]
        assert "claude-cloud" in strip["view"] and "Summary only." in strip["view"]
        assert "cursor-cloud" not in strip["view"]


@needs_node
def test_only_explicit_links_open_old_head_history_and_never_cross_tickets(tmp_path: Path) -> None:
    runs = [{**ACTIVE, "ticket_id": "41"}, {**OTHER, "arm": "shootout", "run": ["c" * 16] * 2},
            {**ACTIVE, "state": "reported", "run": ["d" * 16] * 2}]
    snapshot = _qa_snapshot(tmp_path, runs, idle=True)
    foreign = HASH + "&qa=" + "".join(ACTIVE["run"])
    history = HASH + "&qa=" + "".join(OTHER["run"])
    actions = [LOOK, ["hashchange", foreign], LOOK, ["hashchange", history], LOOK]
    (default, unknown, old), _ = _pick(tmp_path, snapshot, HASH, actions, [OTHER])
    assert "cursor-cloud" in old["view"]
    for strip in (default, unknown):
        assert "This run" in strip["view"] and "Summary only." not in strip["view"]


@needs_node
@pytest.mark.parametrize("kind", ["running", "queued", "queued during QA"])
def test_active_qa_does_not_replace_a_non_qa_job(tmp_path: Path, kind: str) -> None:
    snapshot = _qa_snapshot(tmp_path, [ACTIVE])
    row = next(r for r in snapshot["running"] if r["ticket_id"] == "40")
    if kind != "running":
        snapshot["queued"].append({**row, "age_seconds": 1})
        if kind == "queued":
            snapshot["running"].remove(row)
        else:
            row["action"] = "qa"
    (default,), _ = _pick(tmp_path, snapshot, HASH, [LOOK])
    assert "Port the tile grid to classes" in default["view"] and not default["errors"]


@needs_node
def test_explicit_jobs_history_and_lane_take_priority_over_active_qa(tmp_path: Path) -> None:
    snapshot = _qa_snapshot(tmp_path, [ACTIVE])
    row = next(r for r in snapshot["running"] if r["ticket_id"] == "40")
    row["action"] = "qa"
    build_id = next(j["job_parts"] for v in row["flow"]["visits"] for j in v.get("jobs") or [])
    failed = {**OTHER, "state": "reported", "result": "FAIL", "passed": 1, "total": 2}
    history = HASH + "&qa=" + "".join(failed["run"])
    lane = HASH + "&qa=" + "".join(ACTIVE["run"]) + "&lane=2"
    actions = [LOOK, ["hashchange", HASH + "&job=" + "".join(build_id)], LOOK, ["hashchange", history], LOOK,
               ["hashchange", lane], LOOK, ["hashchange", lane + "&job=" + "c" * 32], LOOK, ["hashchange", HASH], LOOK]
    strips, _ = _pick(tmp_path, snapshot, HASH, actions, [failed])
    opened, build, by_run, by_lane, transcript, back = strips
    assert all(not s["errors"] for s in strips)
    assert "claude-cloud" in opened["view"] and opened["view"] == back["view"]
    assert build["current"] == [build["cells"][0]] and "This run" in build["view"]
    assert "FAIL" in by_run["view"]
    assert "Read-only view." in by_lane["view"]
    assert "This run" in transcript["view"] and "following live" in transcript["view"]


@needs_node
def test_factory_7_card_opens_checkpoints_and_its_failed_cell_keeps_proof_after_poll(tmp_path: Path) -> None:
    from tests.test_dashboard_qa_lane import LANE_HARNESS, QA_SESSION
    from tests.test_qa_dashboard_lane import _load_lane

    lane = _load_lane()
    queue = lane.seed(tmp_path, NOW)
    lane.seed_held_qa(queue, tmp_path, NOW)
    snapshot = collect_snapshot(tmp_path / "orch.db", tmp_path / "poll.log", now=NOW)
    script = render_static_assets(snapshot)["app.js"]
    board = run_harness(tmp_path, POLL_HARNESS, script, snapshot, "tickets",
                        ["mc-tk-count", "mc-tk-states", "mc-tk-search", "mc-tk-body"], [])
    address = "#t=maxharris1%2Ffactory%237"
    cards = board["html"]["mc-tk-body"].split("<table", 1)[0]
    assert f'href="ticket.html{address}" data-ticket="maxharris1/factory#7"' in cards
    api = {"/api/session": QA_SESSION}
    with queue.connect() as connection:
        for run_id in (lane.DRAWER_QA_CHECKPOINT_RUN, lane.HELD_QA_RUN):
            detail = read_qa_run_detail(connection, run_id, evidence_root=lane.evidence_root(tmp_path), now=NOW)
            api["/api/qa/runs/" + run_id] = {"status": 200, "body": detail}
    stream = tmp_path / "replay" / lane.DRAWER_QA_CHECKPOINT_LANE / "stream.jsonl"
    messages = [["message", json.loads(line)] for line in stream.read_text().splitlines()]
    records = tickets_json(snapshot)
    visits = json.loads(records)["tickets"]["maxharris1/factory#7"]["visits"]
    job = next(j for v in visits for j in v.get("jobs", [])
               if j["action"] == "qa" and (j.get("qa") or {}).get("result") == "FAIL")
    prior = address + "&job=" + "".join(job["job_parts"])
    actions = [["settle", None], *messages, LOOK, ["hashchange", prior], ["settle", None], LOOK, ["poll", {}], LOOK]
    out = run_harness(tmp_path, LANE_HARNESS, script, snapshot, "story", STORY_IDS, actions, address, records, api)
    live, failed, polled = [step["strip"] for step in out["steps"] if "strip" in step]
    assert live["hash"] == address and live["hrefs"][live["cells"].index("qa 1 · failed")] == prior
    assert live["heading"] == "2 of 4 scenarios checked1 failed"
    assert [row[-1] for row in live["rows"]] == ["verified", "failed", "waiting", "waiting"]
    frame = f"/api/jobs/{lane.DRAWER_QA_CHECKPOINT_LANE}/browser/frames/000002.jpg"
    assert live["selected"] == "qa-2" and frame in live["asks"]
    for report in (failed, polled):
        assert report["hash"] == prior and "FAIL" in report["view"] and "2 of 4 verified" in report["view"]
        assert report["selected"] == "qa-2" and "qa-2 · ac-2" in report["proof"]
        assert "scenarios checked" not in report["view"]


@needs_node
def test_a_watched_primary_settles_to_its_report_only_while_on_the_current_head(tmp_path: Path) -> None:
    snapshot = _qa_snapshot(tmp_path, [ACTIVE], idle=True)
    report = {**ACTIVE, **QA_RUN}
    actions = [LOOK, ["poll", {"qa": {"runs": [report]}}], LOOK, ["poll", {"qa": {"runs": []}}], LOOK]
    (live, settled, moved), _ = _pick(tmp_path, snapshot, HASH, actions, [])
    assert "Evidence files are still pending" in live["view"]
    assert "PASS" in settled["view"] and "2 of 2 verified" in settled["view"]
    assert "This run" in moved["view"] and "PASS" not in moved["view"]
