from __future__ import annotations

import html
import json
import re
import sqlite3
import subprocess
import urllib.parse
from pathlib import Path

import pytest

from lib.dashboard import RECORDS, collect_snapshot, render_pages, render_static_assets, tickets_json
from lib.dashboard_pages import story
from tests.dashboard_test_support import (
    BAR,
    HARNESS,
    NODE,
    RECORD,
    SHIPPED,
    _history,
    _snapshot,
    _with_shipped,
    add_telemetry,
    needs_node,
    run_harness,
)
from tests.test_dashboard import NOW, add_job, seeded


def _patched(text: str, edits: list[tuple[str, str]]) -> str:
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text


STORY_HARNESS = _patched(HARNESS, [
    ("global.location = {hash, ",
     "global.location = {search: hash.startsWith('#') ? '' : hash.split('#')[0], "
     "hash: hash.includes('#') ? hash.slice(hash.indexOf('#')) : '', "),
    ("  focus() { global.document.activeElement = this; }",
     "  get open() { return 'open' in this.attrs; }\n"
     "  set open(v) { if (v) this.attrs.open = ''; else delete this.attrs.open; }\n"
     "  focus() { global.document.activeElement = this; }"),
    ("const status = JSON.parse(statusText);", "let status = JSON.parse(statusText);"),
    ("global.addEventListener = () => {};",
     "const windowListeners = {hashchange: []};\n"
     "global.addEventListener = (type, fn) => { if (windowListeners[type]) windowListeners[type].push(fn); };"),
    ("return find(body, n => (spec.href",
     "return find(body, n => (spec.button === undefined || n.tagName === 'button' && n.textContent === spec.button) && (spec.href"),
    ("function act(actions) {", "async function act(actions) {"),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'open') {\n"
     "      const node = pick(arg);\n"
     "      if (!node) throw new Error('nothing to open: ' + JSON.stringify(arg));\n"
     "      node.open = true;\n"
     "      fire(node, 'toggle');\n"
     "    } else if (kind === 'hashchange') {\n"
     "      location.hash = arg;\n"
     "      windowListeners.hashchange.forEach(fn => fn());\n"
     "    } else if (kind === 'settle') {\n"
     "      await new Promise(resolve => realSetTimeout(resolve, 20));\n"
     "    } else if (kind === 'poll') {\n"
     "      status = {...status, ...arg, generated_at_epoch: status.generated_at_epoch + 1};\n"
     "      held.splice(0).forEach(t => t.fn());\n"
     "      await new Promise(resolve => realSetTimeout(resolve, 20));\n"
     "    } else if (kind === 'read-stop') {\n"
     "      const box = pick({cls: 'st-stop'}); steps.push({stop: box ? box.textContent : null});\n"
     "    } else if (kind === 'record') {"),
    ("  fetches += 1;\n",
     "  if (String(url).startsWith('/api/')) {\n"
     "    const path = String(url).split('?')[0];\n"
     "    if (path === '/api/settings') steps.push({post: JSON.parse(opts.body), method: opts.method, csrf: opts.headers['X-Factory-CSRF']});\n"
     "    if (path !== '/api/session') asks.push(url);\n"
     "    const answer = (evalsAnswer || {})[path] ||\n"
     "      (path === '/api/session' ? {status: 200, body: {signed_in: true, login: 'max', csrf: 'x'}} : {status: 404, body: {error: 'not-found'}});\n"
     "    return Promise.resolve({ok: answer.status >= 200 && answer.status < 300, status: answer.status, json: () => Promise.resolve(answer.body)});\n"
     "  }\n"
     "  fetches += 1;\n"),
    ("const intervals = [];\n",
     "const intervals = [];\n"
     "const asks = [];\n"
     "const held = [];\n"
     "const realSetTimeout = setTimeout, realClearTimeout = clearTimeout;\n"
     "global.setTimeout = (fn, ms) => { if (!(ms >= 1000)) return realSetTimeout(fn, ms);\n"
     "  const t = {fn}; held.push(t); return t; };\n"
     "global.clearTimeout = (t) => { const i = held.indexOf(t); if (i >= 0) held.splice(i, 1); else realClearTimeout(t); };\n"),
    ("  act(JSON.parse(actionsText));\n  process.stdout.write(JSON.stringify({fetches, ",
     "  act(JSON.parse(actionsText)).then(() => process.stdout.write(JSON.stringify({asks, fetches, "),
    (", () => process.exit(0));\n}, 200);", ", () => process.exit(0)));\n}, 200);"),
])
STORY_IDS = BAR + ["hud", "storyview"]
RUNNING = "maxharris1/cleffy#40"
QUEUED = "maxharris1/cleffy#12"
TRACKED = {"running": RUNNING, "queued": QUEUED, **RECORD}


def _fixture(tmp_path: Path) -> dict:
    return _with_shipped(_snapshot(tmp_path))


def _query(address: str) -> str:
    return "?ticket=" + urllib.parse.quote(address, safe="/")


def _run(tmp_path: Path, snapshot: dict, query: str, actions: list | None = None, api: dict | None = None) -> dict:
    assert 'data-page="story"' in render_pages(snapshot)["ticket.html"]
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, STORY_HARNESS, script, snapshot, "story", STORY_IDS, actions or [], query,
                      tickets_json(snapshot), api)
    assert out["tickets"] >= 1
    return out


def _story(tmp_path: Path, snapshot: dict, query: str) -> str:
    return _run(tmp_path, snapshot, query)["html"]["storyview"]


def _text(markup: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


@needs_node
@pytest.mark.parametrize("kind", list(TRACKED))
def test_a_tracked_ticket_opens_with_its_band_journey_and_view(tmp_path: Path, kind: str) -> None:
    address = TRACKED[kind]
    markup = _story(tmp_path, _fixture(tmp_path), _query(address))
    assert markup.startswith(f'<article class="jobpage ticketpage st-page" data-ticket="{html.escape(address)}">'
                             '<section class="tb-band"')
    assert '<section class="tk-view" id="tk-view">' in markup
    assert '<canvas class="jd-journey"' in markup
    assert '<nav class="jd-crumb"' not in markup
    assert '<section class="jd-hero"' not in markup
    assert 'data-sec="story"' not in markup
    assert "story-hero" not in markup
    assert "ticket-hero-" not in markup


@needs_node
def test_an_untracked_ticket_shows_a_plain_not_found_message(tmp_path: Path) -> None:
    markup = _story(tmp_path, _fixture(tmp_path), _query("maxharris1/cleffy#999999"))
    assert markup == (
        '<section class="panel"><h1><span>Ticket not found</span></h1><p class="empty">'
        "maxharris1/cleffy#999999 is not a tracked ticket. "
        'Pick a ticket on the <a href="tickets.html">Tickets page</a>.</p></section>'
    )


@needs_node
@pytest.mark.parametrize("query", ["", "?ticket=", "?other=1", "#t=", "#other=1", "#"])
def test_no_ticket_parameter_says_no_ticket_chosen(tmp_path: Path, query: str) -> None:
    snapshot = _fixture(tmp_path)
    markup = _story(tmp_path, snapshot, query)
    assert markup == (
        '<section class="panel"><h1><span>No ticket chosen</span></h1><p class="empty">'
        'Pick a ticket on the <a href="tickets.html">Tickets page</a>.</p></section>'
    )
    assert f'<div id="storyview">{markup}</div>' in render_pages(snapshot)["ticket.html"]


def test_the_served_story_page_is_built(tmp_path: Path) -> None:
    page = render_pages(_snapshot(tmp_path))["ticket.html"]
    assert "This screen is not built yet." not in page
    assert story.story_main({}) in page


@needs_node
def test_the_address_may_encode_the_slash_too(tmp_path: Path) -> None:
    markup = _story(tmp_path, _fixture(tmp_path), "?ticket=" + urllib.parse.quote(RUNNING, safe=""))
    assert markup.startswith(f'<article class="jobpage ticketpage st-page" data-ticket="{RUNNING}">')


@needs_node
@pytest.mark.parametrize("address", [
    "#t=" + urllib.parse.quote(RUNNING, safe=""),
    "#t=" + urllib.parse.quote(RUNNING, safe="") + "&ci=1",
    "?ticket=" + urllib.parse.quote(RUNNING, safe="") + "#t=" + urllib.parse.quote(QUEUED, safe=""),
    "?ticket=#t=" + urllib.parse.quote(RUNNING, safe=""),
])
def test_story_accepts_hash_ticket_address_with_query_precedence(tmp_path: Path, address: str) -> None:
    markup = _story(tmp_path, _fixture(tmp_path), address)
    assert markup.startswith(f'<article class="jobpage ticketpage st-page" data-ticket="{RUNNING}">')


@needs_node
def test_story_redraws_on_hashchange(tmp_path: Path) -> None:
    opened = "#t=" + urllib.parse.quote(RUNNING, safe="")
    out = _run(tmp_path, _fixture(tmp_path), opened, [["hashchange", "#t=" + urllib.parse.quote(QUEUED, safe="")]])
    assert out["html"]["storyview"].startswith(
        f'<article class="jobpage ticketpage st-page" data-ticket="{QUEUED}">')


def test_every_ticket_kind_has_four_story_tiles() -> None:
    assert story.STORY_TILES.keys() == story.TICKET_KINDS.keys()
    assert all(len(tiles) == 4 for tiles in story.STORY_TILES.values())


def _running(snapshot: dict) -> dict:
    return next(row for row in snapshot["running"] if row["ticket_id"] == "40")


JOB_PARTS = ["0123456789abcdef", "fedcba9876543210"]
STOP = ["click", {"button": "Stop this job"}]
CONFIRM = ["click", {"button": "Confirm"}]
CANCEL = ["click", {"button": "Cancel"}]
READ = ["read-stop", None]
SETTLE = ["settle", None]
ACCEPTED = {"/api/settings": {"status": 202, "body": {"id": "stop-request"}}}
AUDIT = {"id": "stop-request", "target": "job", "field": "stop", "device": None}


def _stop_fixture(tmp_path: Path, kind: str = "running") -> dict:
    snapshot = _fixture(tmp_path)
    action = "build" if kind == "queued" else "review"
    row = next(r for r in snapshot[kind] if r.get("record") == TRACKED[kind] and r["action"] == action)
    snapshot[kind] = [row]
    row.update(job=JOB_PARTS[0][:8], job_parts=JOB_PARTS, stoppable=True)
    return snapshot


@needs_node
@pytest.mark.parametrize(("signed_in", "stoppable", "parts", "visible"), [
    (True, True, JOB_PARTS, True), (False, True, JOB_PARTS, False), (True, False, JOB_PARTS, False),
    (True, True, None, False), (True, True, ["".join(JOB_PARTS)], False),
    (True, True, [JOB_PARTS[0], "bad"], False),
])
def test_stop_requires_a_session_and_an_eligible_job_identity(
    tmp_path: Path, signed_in: bool, stoppable: bool, parts: list | None, visible: bool,
) -> None:
    snapshot = _stop_fixture(tmp_path)
    _running(snapshot).update(stoppable=stoppable, job_parts=parts)
    api = {"/api/session": {"status": 200, "body": {"signed_in": signed_in, "login": "max", "csrf": "x"}}}
    out = _run(tmp_path, snapshot, _query(RUNNING), api=api)
    assert (">Stop this job</button>" in out["html"]["storyview"]) == visible


@needs_node
def test_stop_can_be_cancelled_after_a_poll_without_posting(tmp_path: Path) -> None:
    out = _run(tmp_path, _stop_fixture(tmp_path), _query(RUNNING), [STOP, ["poll", {}], CANCEL])
    assert ">Stop this job</button>" in out["html"]["storyview"]
    assert "Confirm</button>" not in out["html"]["storyview"]
    assert out["asks"] == []


@needs_node
@pytest.mark.parametrize("kind", ["running", "queued"])
def test_stop_follows_a_parked_ticket_through_slot_release_and_replacement(tmp_path: Path, kind: str) -> None:
    snapshot = _stop_fixture(tmp_path, kind)
    address = TRACKED[kind]
    live, = snapshot[kind]
    ticket = next(t for t in snapshot["tickets"] if t["record"] == address)
    parked = {**ticket, "wait": {"detail": "stopped-by-approver"}, "job_stopping": kind == "running"}
    applied = {**AUDIT, "result": "applied", "previous": kind, "new": "cancelled", "error": None}
    newer = {**live, "job_parts": [JOB_PARTS[0], "0123456789abcdef"]}
    actions = [STOP, CONFIRM, SETTLE, READ, ["poll", {"settings": {"results": [
        {**applied, "id": "other"}, {**applied, "target": "restart"}]}}], READ,
        ["poll", {"settings": {"results": [applied]}}], READ,
        ["poll", {kind: [], "tickets": [parked]}], READ,
        ["poll", {"tickets": [{**parked, "job_stopping": False}]}], READ,
        ["poll", {"settings": {"results": []}}], READ, ["poll", {"tickets": [ticket]}], READ,
        ["poll", {kind: [newer]}], READ]
    out = _run(tmp_path, snapshot, _query(address), actions, ACCEPTED)
    assert [s for s in out["steps"] if "post" in s] == [{
        "post": {"target": "job", "op": "stop", "job_id": "".join(JOB_PARTS)}, "method": "POST", "csrf": "x"}]
    applied_state = "stopping" if kind == "running" else "stopped"
    assert [s["stop"] for s in out["steps"] if "stop" in s] == [
        "queued", "queued", applied_state, applied_state, "stopped", "stopped", None, "Stop this job"]


@needs_node
@pytest.mark.parametrize("immediate", [True, False])
def test_stop_shows_a_too_late_response_or_a_delayed_refusal(tmp_path: Path, immediate: bool) -> None:
    snapshot = _stop_fixture(tmp_path)
    api = {"/api/settings": {"status": 409, "body": {"error": "too-late"}}} if immediate else ACCEPTED
    actions = [STOP, CONFIRM, SETTLE, READ, ["poll", {"running": [], "settings": {"results": [
        {**AUDIT, "result": "refused", "previous": "done", "new": None, "error": "too-late"}]}}], READ,
        ["poll", {"settings": {"results": []}}], READ]
    out = _run(tmp_path, snapshot, _query(RUNNING), actions, api)
    assert [s["stop"] for s in out["steps"] if "stop" in s] == [
        "too late" if immediate else "queued", "too late", "too late"]


REVISE = {"id": "9002", "author": "codex", "created_at": "2027-01-15T08:00:00Z",
          "url": "https://github.com/maxharris1/cleffy/issues/12#issuecomment-9002",
          "text": "VERDICT: REVISE\n<b>not markup</b>", "truncated": False,
          "parsed": {"kind": "verdict", "verdict": "REVISE",
                     "findings": [{"id": "f-1", "text": "the guard is missing"}, {"id": "f-2", "text": "no test"}]}}


def _panel(markup: str, sec: str) -> str | None:
    found = re.search(rf'<section class="jd-panel[^"]*"[^>]*data-sec="{sec}"[^>]*>(.*?)</section>', markup, re.S)
    return found.group(1) if found else None


def _successors(snapshot: dict, state: str) -> set[str]:
    return {edge["to"] for edge in snapshot["statechart"]["edges"] if edge["from"] == state}


@needs_node
@pytest.mark.parametrize(("kind", "state"), [("running", "review"), ("idle", "waiting-max")])
def test_what_can_happen_next_lists_the_successors_of_the_current_state(tmp_path: Path, kind: str, state: str) -> None:
    snapshot = _fixture(tmp_path)
    panel = _panel(_story(tmp_path, snapshot, _query(TRACKED[kind])), "next")
    assert panel and "What can happen next" in panel
    listed = re.findall(r'<span class="tb-next-to[^"]*">([^<]*)</span>', panel)
    assert listed and set(listed) == _successors(snapshot, state) and len(listed) == len(set(listed))


@needs_node
def test_what_can_happen_next_lists_the_successors_of_a_shipped_ticket_s_state(tmp_path: Path) -> None:
    snapshot = _fixture(tmp_path)
    state = snapshot[RECORDS][SHIPPED]["state"]
    successors = _successors(snapshot, state)
    assert successors, state
    panel = _panel(_story(tmp_path, snapshot, _query(SHIPPED)), "next")
    assert panel and "no way out" not in panel, panel
    assert set(re.findall(r'<span class="tb-next-to[^"]*">([^<]*)</span>', panel)) == successors


@needs_node
@pytest.mark.parametrize("kind", list(TRACKED))
def test_every_ticket_shows_the_run_view_and_no_live_run_panel(tmp_path: Path, kind: str) -> None:
    markup = _story(tmp_path, _fixture(tmp_path), _query(TRACKED[kind]))
    assert _panel(markup, "liverun") is None and "Live run" not in markup
    if kind in ("running", "queued"):
        assert '<div class="rv-side"><div class="rv-rail" id="run-rail">' in markup
        assert 'No plan published' in markup
    else:
        assert '<p class="empty">No runs yet</p>' in markup


LIVE_PLAN = [
    {"text": "Read the codex verdict", "status": "done"},
    {"text": "Rerun the golden digests", "status": "done"},
    {"text": "Port the tile grid to classes", "status": "in_progress"},
    {"text": "Escape the plan text", "status": "pending"},
    {"text": "Render both screenshots", "status": "pending"},
    {"text": "Post the ready handoff", "status": "pending"},
]
LIVE_AGENTS = [
    {"kind": "comment-sicko", "description": "Sweep the diff for narration", "status": "running",
     "started_at": NOW - 40, "finished_at": None},
]
LIVE_ROW = {
    "tokens_in": 184321, "tokens_cached": 151143, "tokens_out": 6890, "cost_usd": 0.4217,
    "files_touched": 3, "commands": 6, "plan": json.dumps(LIVE_PLAN),
    "current_task": "Port the tile grid to classes", "last_finished": "Rerun the golden digests",
    "subagents": json.dumps(LIVE_AGENTS),
}


def _live_snapshot(tmp_path: Path, row: dict | None) -> dict:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        _history(connection)
    if row is not None:
        add_telemetry(db, "h-review2", **row)
    return collect_snapshot(db, log, now=NOW)


def _with_ci(snapshot: dict, pr: str, ci_pr: str | None = None, job_name: str = "statechart") -> dict:
    from lib.ci_lane import ci_lane
    row = next(r for r in snapshot["running"] if f"{r['repo']}#{r['ticket_id']}" == RUNNING)
    row["pr"] = pr
    job = {"run_id": 7, "job_id": 70, "runner_kind": "github-hosted", "runner_name": None, "queue_seconds": 4,
           "started_at": "2026-12-01T00:00:00Z", "elapsed_seconds": 50}
    snapshot["ci_runs"] = {"failures": [], "runs": [{
        "repo": row["repo"], "ticket_id": row["ticket_id"], "source": None, "tracker": "github", "pr": ci_pr or pr,
        "head_short": "abc1234", "status": "in_progress", "age_seconds": 60,
        "jobs": [{**job, "name": "pytest", "status": "completed", "conclusion": "success"},
                 {**job, "name": job_name, "status": "in_progress", "conclusion": None, "job_id": 71}]}]}
    snapshot["ci_lane"] = ci_lane(snapshot)
    return snapshot


@needs_node
def test_checks_show_the_live_ci_summary_of_the_ticket_s_pr(tmp_path: Path) -> None:
    snapshot = _with_ci(_fixture(tmp_path), "601")
    panel = _panel(_story(tmp_path, snapshot, _query(RUNNING)), "checks")
    assert panel and "Checks on PR #601" in panel
    assert 'href="https://github.com/maxharris1/cleffy/pull/601/checks"' in panel
    text = _text(panel)
    assert "1/2 passed, 1 running, 0 failed" in text
    assert "pytest" in text and "statechart" in text


@needs_node
def test_checks_leave_out_ci_of_a_pr_the_ticket_no_longer_names(tmp_path: Path) -> None:
    snapshot = _with_ci(_fixture(tmp_path), "1462", ci_pr="1338", job_name="old-pr-only")
    panel = _panel(_story(tmp_path, snapshot, _query(RUNNING)), "checks")
    assert panel and "Checks on PR #1462" in panel
    text = _text(panel)
    assert "old-pr-only" not in text and "pytest" not in text and "passed" not in text, text
    assert "no CI queued, running or failed in the last day" in text


@needs_node
def test_checks_say_so_when_the_ticket_has_no_ci(tmp_path: Path) -> None:
    panel = _panel(_story(tmp_path, _fixture(tmp_path), _query(RECORD["idle"])), "checks")
    assert panel and "no CI queued, running or failed in the last day" in _text(panel)


def _with_comment_api(harness: str) -> str:
    return harness.replace("global.fetch = (url, opts) => {", r"""
const posts = [];
global.fetch = (url, opts) => {
  if (url === '/api/session') return Promise.resolve({status: 200, ok: true,
    json: () => Promise.resolve({signed_in: true, login: 'maxharris1', csrf: 'tok'})});
  if (url === '/api/comment') {
    posts.push({headers: opts.headers, body: JSON.parse(opts.body)});
    return Promise.resolve({status: 200, ok: true,
      json: () => Promise.resolve({url: 'https://github.com/maxharris1/cleffy/pull/601#issuecomment-1'})});
  }
  return pageFetch(url, opts);
};
const pageFetch = (url, opts) => {""")


COMMENT_HARNESS = _with_comment_api(STORY_HARNESS).replace(
    "act(JSON.parse(actionsText))",
    "find(body, n => n.tagName === 'textarea').value = 'looks good';\n  act(JSON.parse(actionsText))",
).replace("process.stdout.write(JSON.stringify({asks, fetches,", "process.stdout.write(JSON.stringify({posts, asks, fetches,")


def _draft_harness(harness: str) -> str:
    return _with_comment_api(harness).replace("setTimeout(() => {\n  act(JSON.parse(actionsText))", r"""setTimeout(async () => {
  await act(JSON.parse(actionsText));
  const text = find(body, n => n.tagName === 'textarea');
  const target = find(body, n => n.tagName === 'select');
  if (target) target.value = target.children[target.children.length - 1].value;
  text.value = 'looks good';
  fire(find(body, n => n.tagName === 'button' && n.textContent === 'Post'), 'click');
  text.value = 'unsent follow-up';
  await new Promise(resolve => setTimeout(resolve, 50));
  steps.push({posts, draft: text.value});
  Promise.resolve()""")


@needs_node
def test_the_comment_button_posts_through_api_comment(tmp_path: Path) -> None:
    snapshot = _with_ci(_fixture(tmp_path), "601")
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, COMMENT_HARNESS, script, snapshot, "story", STORY_IDS,
                      [["click", {"cls": "st-post"}]], _query(RUNNING), tickets_json(snapshot))
    assert "Comment on PR #601" in out["html"]["storyview"]
    assert out["posts"] == [{"headers": {"Content-Type": "application/json", "X-Factory-CSRF": "tok"},
                             "body": {"repo": "maxharris1/cleffy", "kind": "pull", "number": 601, "body": "looks good"}}]


@needs_node
def test_a_posted_comment_keeps_a_draft_typed_while_it_was_sending(tmp_path: Path) -> None:
    snapshot = _with_ci(_fixture(tmp_path), "601")
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, _draft_harness(STORY_HARNESS), script, snapshot, "story", STORY_IDS, [],
                      _query(RUNNING), tickets_json(snapshot))
    sent = out["steps"][-1]
    assert [post["body"]["body"] for post in sent["posts"]] == ["looks good"]
    assert sent["draft"] == "unsent follow-up"


@needs_node
@pytest.mark.parametrize("retry", [False, True])
def test_a_comment_github_refuses_twice_offers_a_sign_in(tmp_path: Path, retry: bool) -> None:
    snapshot = _with_ci(_fixture(tmp_path), "601")
    refused = json.dumps({"error": "github", "github_status": 401, **({"retry": True} if retry else {})})
    harness = _patched(COMMENT_HARNESS, [(
        "return Promise.resolve({status: 200, ok: true,\n      json: () => Promise.resolve({url: "
        "'https://github.com/maxharris1/cleffy/pull/601#issuecomment-1'})});",
        f"return Promise.resolve({{status: 502, ok: false, json: () => Promise.resolve({refused})}});")])
    out = run_harness(tmp_path, harness, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      [["click", {"cls": "st-post"}], ["settle", None]], _query(RUNNING), tickets_json(snapshot))
    markup = out["html"]["storyview"]
    assert ("Sign in with GitHub" in markup) is not retry
    assert ("Your GitHub sign-in has ended. Sign in again, then send. Nothing was posted." in markup) is not retry
    assert ("error: github 401" in markup) is retry


TICKET_SAMPLES = ("factory#2045", "#2045", "#2129", "3f715b63", "6450e951", "$2.21", "Pool claude-cloud", "14m 59s",
                  "19s ago", "claude-opus-5-5", "3.8M", "696eb5ac")


@needs_node
@pytest.mark.parametrize("kind", list(TRACKED))
def test_the_story_shows_real_snapshot_data_only(tmp_path: Path, kind: str) -> None:
    snapshot = _with_ci(_fixture(tmp_path), "601")
    markup = _story(tmp_path, snapshot, _query(TRACKED[kind]))
    assert "st-page" in markup
    text = _text(markup)
    assert not re.search(r"\[[^\]]*\]", text), re.search(r"\[[^\]]*\]", text)
    assert not re.search(r"\bNEW\b", text)
    assert [sample for sample in TICKET_SAMPLES if sample in text] == []


def test_stop_snapshot_identifies_live_jobs_and_publishes_slot_release(tmp_path: Path) -> None:
    import json

    from lib.dashboard import collect_snapshot, redact, snapshot_text
    from lib.device_pool import DevicePool
    from tests.test_dashboard import NOW, add_job, add_ticket, make_db
    from tests.test_remote_start import config_of, machines_file

    db, log = tmp_path / "orch.db", tmp_path / "poller.log"
    log.touch()
    queue = make_db(db)
    running = "abcd1234ef567890abcd1234ef567891"
    queued = "abcd1234ef567890abcd1234ef567892"
    scripted = "abcd1234ef567890abcd1234ef567893"
    with queue.connect() as connection:
        add_ticket(connection, "maxharris1/cleffy", "12")
        add_job(connection, running)
    pool = DevicePool(queue, config_of(machines_file(tmp_path)))
    claimed = pool.claim("claude")
    assert claimed is not None and claimed[0].id == running
    with queue.connect() as connection:
        add_job(connection, queued, ticket_id="13")
        add_job(connection, scripted, action="qa", ticket_id="14")
        add_job(connection, "legacy-job", ticket_id="15")

    def status_text() -> str:
        return snapshot_text(collect_snapshot(db, log, now=NOW), "status.json")

    serialized = status_text()
    status = json.loads(serialized)
    for key, ticket, job_id, stoppable in [
        ("running", "12", running, True), ("queued", "13", queued, True), ("queued", "14", scripted, False)
    ]:
        row = next(item for item in status[key] if item["ticket_id"] == ticket)
        assert row["job"] == job_id[:8]
        assert redact(job_id) != job_id and job_id not in serialized
        assert row["job_parts"] == [job_id[:16], job_id[16:]]
        assert all(redact(part) == part for part in row["job_parts"])
        assert row["stoppable"] is stoppable
    legacy = next(item for item in status["queued"] if item["ticket_id"] == "15")
    assert legacy["job_parts"] is None and legacy["stoppable"] is False
    assert status["tickets"][0]["job_stopping"] is False
    assert queue.stop(running, actor="max").outcome == "stopped"
    assert json.loads(status_text())["tickets"][0]["job_stopping"] is True
    assert pool.release(running, owner="claude")
    assert json.loads(status_text())["tickets"][0]["job_stopping"] is False


HOLD_REF = "maxharris1/cleffy#601"
HOLD_AT_SHIP = "Hold at ship"
RELEASE_THE_HOLD = "Release the hold"
SIGN_IN_NOTE = "Sign in as the approver to use this."
HELD = "Held. The factory waits for your OK at ship."
ALREADY_HELD = "Already held. The factory waits for your OK at ship."
RELEASED = "Released. The factory acts on its next poll, usually within 4 minutes."
ALREADY_RELEASED = "Already released."
CHECKING = "Checking hold state..."
SAVING = "Saving..."


def _with_label_api(harness: str) -> str:
    fetch = (
        "    if (path === '/api/settings') steps.push({post: JSON.parse(opts.body), method: opts.method, "
        "csrf: opts.headers['X-Factory-CSRF']});\n"
        "    if (path !== '/api/session') asks.push(url);\n"
    )
    recorded = (
        "    if (path === '/api/settings') steps.push({post: JSON.parse(opts.body), method: opts.method, "
        "csrf: opts.headers['X-Factory-CSRF']});\n"
        "    if (path === '/api/label' || path === '/api/label/state') {\n"
        "      posts.push({path: path, method: opts.method, headers: opts.headers, body: JSON.parse(opts.body)});\n"
        "      if (path === '/api/label/state' && deferState) {\n"
        "        return new Promise((resolve, reject) => { stateReply = (answer) => answer\n"
        "          ? resolve(labelResponse(answer)) : reject(new Error('offline')); });\n"
        "      }\n"
        "      if (path === '/api/label' && deferLabel) {\n"
        "        return new Promise((resolve, reject) => { labelReply = (answer) => answer\n"
        "          ? resolve(labelResponse(answer)) : reject(new Error('offline')); });\n"
        "      }\n"
        "    }\n"
        "    if (path !== '/api/session') asks.push(url);\n"
    )
    prelude = (
        "const asks = [];\n"
        "const posts = [];\n"
        "let labelReply = null, stateReply = null;\n"
        "const deferState = JSON.parse(actionsText).some(([kind]) => kind === 'defer-state');\n"
        "const deferLabel = JSON.parse(actionsText).some(([kind]) => kind === 'defer-label');\n"
        "function labelResponse(answer) {\n"
        "  return {ok: answer.status >= 200 && answer.status < 300, status: answer.status,\n"
        "          json: () => Promise.resolve(answer.body || {})};\n"
        "}\n"
    )
    read = (
        "    } else if (kind === 'read-hold') {\n"
        "      const btn = pick({cls: 'st-hold'});\n"
        "      const note = find(body, n => n.className.split(' ').includes('st-hold-note'));\n"
        "      const out = find(body, n => n.className.split(' ').includes('st-hold-out'));\n"
        "      const actions = find(body, n => n.className.split(' ').includes('st-actions') &&\n"
        "        n.parentNode.className.split(' ').includes('tb-controls'));\n"
        "      steps.push({label: btn ? btn.textContent : null, disabled: btn ? btn.getAttribute('disabled') : null,\n"
        "        note: note ? note.textContent : null, status: out ? out.textContent : null,\n"
        "        tone: out ? out.className : null, actions: !!actions});\n"
        "    } else if (kind === 'answer') {\n"
        "      evalsAnswer[arg.path] = arg.reply;\n"
        "    } else if (kind === 'reply-state' || kind === 'reply-label') {\n"
        "      const reply = kind === 'reply-state' ? stateReply : labelReply;\n"
        "      if (reply) reply(arg);\n"
        "      await new Promise(resolve => realSetTimeout(resolve, 20));\n"
        "    } else if (kind === 'read-stop') {\n"
    )
    text = harness.replace(fetch, recorded, 1).replace("const asks = [];\n", prelude, 1).replace(
        "    } else if (kind === 'read-stop') {\n", read, 1,
    ).replace(
        "process.stdout.write(JSON.stringify({asks, fetches,",
        "process.stdout.write(JSON.stringify({posts, asks, fetches,",
        1,
    )
    assert text != harness
    return text


LABEL_HARNESS = _with_label_api(STORY_HARNESS)


def _project_hold() -> dict:
    return {
        "label": "factory:hold",
        "label_hash": "a1b2c3d4e5f60718",
        "approver": "maxharris1",
        "approver_hash": "1234567890abcdef",
    }


def _eligible(tmp_path: Path, **ticket) -> dict:
    snapshot = _fixture(tmp_path)
    row = next(item for item in snapshot["tickets"] if item["record"] == RUNNING)
    row["pr"] = "601"
    row.update(ticket)
    snapshot["projects"] = [{
        "repo": "maxharris1/cleffy", "status": "ok", "tracker": "github", "hold": _project_hold(),
    }]
    return snapshot


def _state_api(on: bool, **extra: dict) -> dict:
    return {"/api/label/state": {"status": 200, "body": {"on": on, "label": "factory:hold"}}, **extra}


def _hold_run(tmp_path: Path, snapshot: dict, actions: list, api: dict | None = None,
              address: str = RUNNING) -> dict:
    script = render_static_assets(snapshot)["app.js"]
    return run_harness(tmp_path, LABEL_HARNESS, script, snapshot, "story", STORY_IDS, actions,
                       _query(address), tickets_json(snapshot), api)


def _hold_button(markup: str) -> str:
    match = re.search(r'<button class="st-hold"[^>]*>.*?</button>', markup)
    assert match, markup
    return match.group(0)


@needs_node
@pytest.mark.parametrize("on,label", [(False, HOLD_AT_SHIP), (True, RELEASE_THE_HOLD)])
def test_an_open_github_pr_shows_hold_or_release_in_band_controls(tmp_path: Path, on: bool, label: str) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [], _state_api(on))
    markup = out["html"]["storyview"]
    assert '<div class="tb-controls">' in markup and markup.count('class="st-actions"') == 1
    button = _hold_button(markup)
    assert label in button and "disabled" not in button
    other = RELEASE_THE_HOLD if label == HOLD_AT_SHIP else HOLD_AT_SHIP
    assert other not in button
    assert out["posts"] == [{
        "path": "/api/label/state", "method": "POST",
        "headers": {"Content-Type": "application/json", "X-Factory-CSRF": "x"},
        "body": {"ref": HOLD_REF},
    }]


@needs_node
def test_hold_checks_the_label_before_drawing_an_enabled_button(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["defer-state", None], ["read-hold", None],
        ["reply-state", {"status": 200, "body": {"on": False, "label": "factory:hold"}}],
        ["read-hold", None],
    ], {})
    loading, ready = out["steps"]
    assert loading == {"label": HOLD_AT_SHIP, "disabled": "disabled", "note": None, "status": CHECKING,
                       "tone": "st-hold-out", "actions": True}
    assert ready["label"] == HOLD_AT_SHIP and ready["disabled"] is None and ready["status"] is None
    assert out["posts"] == [{
        "path": "/api/label/state", "method": "POST",
        "headers": {"Content-Type": "application/json", "X-Factory-CSRF": "x"},
        "body": {"ref": HOLD_REF},
    }]


@needs_node
@pytest.mark.parametrize(("on", "status", "body", "sentence", "flipped"), [
    (False, 201, {"result": "labelled", "label": "factory:hold"}, HELD, RELEASE_THE_HOLD),
    (False, 200, {"result": "already", "label": "factory:hold"}, ALREADY_HELD, RELEASE_THE_HOLD),
    (True, 200, {"result": "removed", "label": "factory:hold"}, RELEASED, HOLD_AT_SHIP),
    (True, 200, {"result": "already", "label": "factory:hold"}, ALREADY_RELEASED, HOLD_AT_SHIP),
])
def test_pressing_hold_or_release_posts_the_op_and_flips_the_button(
    tmp_path: Path, on: bool, status: int, body: dict, sentence: str, flipped: str,
) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["click", {"cls": "st-hold"}], ["settle", None], ["poll", {}],
    ], {**_state_api(on), "/api/label": {"status": status, "body": body}})
    markup = out["html"]["storyview"]
    assert flipped in _hold_button(markup)
    assert sentence in markup
    assert 'class="st-hold-out ok"' in markup
    assert out["posts"][1] == {
        "path": "/api/label", "method": "POST",
        "headers": {"Content-Type": "application/json", "X-Factory-CSRF": "x"},
        "body": {"op": "release" if on else "hold", "ref": HOLD_REF},
    }


@needs_node
@pytest.mark.parametrize(("on", "status", "body", "sentence"), [
    (False, 403, {"error": "not-hold-approver"},
     "Your GitHub account is not the hold approver for this project. Nothing was changed."),
    (False, 409, {"error": "no-such-label"},
     "This hold label does not exist in the GitHub repository. Nothing was changed."),
    (False, 502, {"error": "github", "github_status": 403, "hint": "OAuth app may need approval for this org / SSO"},
     "GitHub answered 403 (OAuth app may need approval for this org / SSO). Nothing was changed."),
    (False, 500, {"error": "weird"}, "The hold could not be changed. Nothing was changed."),
])
def test_a_refused_hold_stays_put_and_says_nothing_changed(
    tmp_path: Path, on: bool, status: int, body: dict, sentence: str,
) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [["click", {"cls": "st-hold"}], ["settle", None]],
                    {**_state_api(on), "/api/label": {"status": status, "body": body}})
    markup = out["html"]["storyview"]
    assert (RELEASE_THE_HOLD if on else HOLD_AT_SHIP) in _hold_button(markup)
    assert (HOLD_AT_SHIP if on else RELEASE_THE_HOLD) not in _hold_button(markup)
    assert sentence in markup and 'class="st-hold-out bad"' in markup
    assert out["posts"][1]["body"] == {"op": "release" if on else "hold", "ref": HOLD_REF}


@needs_node
@pytest.mark.parametrize(("status", "body", "sentence"), [
    (401, {"error": "no-session"}, "Your GitHub session has ended. Sign in again. Nothing was changed."),
    (403, {"error": "csrf"}, "Refresh the page to renew your session before trying again. Nothing was changed."),
    (502, {"error": "github", "github_status": 401}, "GitHub answered 401. Nothing was changed."),
])
def test_a_dead_session_signs_out_and_drops_hold(
    tmp_path: Path, status: int, body: dict, sentence: str,
) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path),
                    [["click", {"attr": {"data-band": "next"}}], ["click", {"cls": "st-hold"}], ["settle", None]],
                    {**_state_api(False), "/api/label": {"status": status, "body": body}})
    markup = out["html"]["storyview"]
    assert sentence in markup
    assert 'class="tb-act-out bad" role="status"' in markup
    assert "st-hold" not in markup
    assert "signed in as" not in markup
    assert [post["path"] for post in out["posts"]] == ["/api/label/state", "/api/label"]


@needs_node
def test_a_second_click_while_saving_does_not_post_again(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["defer-label", None], ["click", {"cls": "st-hold"}], ["read-hold", None],
        ["click", {"cls": "st-hold"}],
        ["reply-label", {"status": 201, "body": {"result": "labelled", "label": "factory:hold"}}],
        ["read-hold", None],
    ], _state_api(False))
    saving, done = [step for step in out["steps"] if "status" in step]
    assert saving["label"] == HOLD_AT_SHIP and saving["disabled"] == "disabled" and saving["status"] == SAVING
    assert done["label"] == RELEASE_THE_HOLD and done["disabled"] is None and done["status"] == HELD
    assert [post["path"] for post in out["posts"]] == ["/api/label/state", "/api/label"]
    assert out["posts"][1]["body"] == {"op": "hold", "ref": HOLD_REF}


@needs_node
def test_a_lost_label_request_keeps_hold_and_says_it_may_have_gone_through(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["defer-label", None], ["click", {"cls": "st-hold"}], ["reply-label", None],
    ], _state_api(False))
    markup = out["html"]["storyview"]
    assert HOLD_AT_SHIP in _hold_button(markup)
    assert "No confirmation came back, so this may have gone through. The button catches up on the next update." in markup


@needs_node
@pytest.mark.parametrize(("on", "reply", "sentence"), [
    (False, {"status": 409, "body": {"error": "no-such-label"}},
     "This hold label does not exist in the GitHub repository. Nothing was changed."),
    (True, {"status": 502, "body": {"error": "github", "github_status": 403}},
     "GitHub answered 403. Nothing was changed."),
    (False, None, "No confirmation came back, so this may have gone through. The button catches up on the next update."),
])
def test_a_refusal_survives_the_recheck_a_snapshot_starts(
    tmp_path: Path, on: bool, reply: dict | None, sentence: str,
) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["defer-label", None], ["click", {"cls": "st-hold"}], ["poll", {}], ["read-hold", None],
        ["reply-label", reply], ["settle", None], ["read-hold", None],
    ], _state_api(on))
    saving, refused = _reads(out)
    assert saving["status"] == SAVING
    assert refused["label"] == (RELEASE_THE_HOLD if on else HOLD_AT_SHIP) and refused["disabled"] is None
    assert refused["status"] == sentence and "bad" in refused["tone"]
    assert _probes(out) == ["/api/label/state", "/api/label", "/api/label/state"]


@needs_node
@pytest.mark.parametrize("session", [None, {"signed_in": False}])
def test_signed_out_shows_no_hold_button_and_posts_nothing(tmp_path: Path, session: dict | None) -> None:
    api = {"/api/session": {"status": 404, "body": {}}} if session is None else {
        "/api/session": {"status": 200, "body": session},
    }
    out = _hold_run(tmp_path, _eligible(tmp_path), [], api)
    markup = out["html"]["storyview"]
    assert "st-hold" not in markup
    assert HOLD_AT_SHIP not in _text(markup) and RELEASE_THE_HOLD not in _text(markup)
    assert out["posts"] == []


def _hide(snapshot: dict, case: str) -> dict:
    ticket = next(item for item in snapshot["tickets"] if item["record"] == RUNNING)
    project = snapshot["projects"][0]
    if case == "linear-ticket":
        ticket["tracker"] = "linear"
    elif case == "linear-key":
        ticket["ticket_id"] = "AUT-7"
    elif case == "no-pr":
        ticket["pr"] = None
    elif case == "merged":
        ticket["state"] = "merged"
    elif case == "abandoned":
        ticket["state"] = "abandoned"
    elif case == "refused":
        ticket["state"] = "refused"
    elif case == "done":
        ticket["state"] = "done"
    elif case == "shipped":
        ticket["shipped_how"] = "merged"
    elif case == "no-hold":
        project["hold"] = None
    elif case == "hold-missing":
        del project["hold"]
    elif case == "linear-project":
        project["tracker"] = "linear"
    else:
        raise AssertionError(case)
    return snapshot


@needs_node
@pytest.mark.parametrize("case", [
    "linear-ticket", "linear-key", "no-pr", "merged", "abandoned", "refused", "done", "shipped",
    "no-hold", "hold-missing", "linear-project",
])
def test_an_ineligible_ticket_shows_neither_hold_button(tmp_path: Path, case: str) -> None:
    out = _hold_run(tmp_path, _hide(_eligible(tmp_path), case), [], _state_api(False))
    markup = out["html"]["storyview"]
    assert "st-actions" not in markup and "st-hold" not in markup
    assert HOLD_AT_SHIP not in _text(markup) and RELEASE_THE_HOLD not in _text(markup)
    assert out["posts"] == []


@needs_node
@pytest.mark.parametrize(("status", "error"), [
    (409, "closed"), (409, "not-pull-request"), (409, "linear-ticket"), (409, "not-github"),
    (409, "no-hold-rule"), (404, "not-in-snapshot"),
])
def test_a_state_probe_that_closes_the_pr_hides_the_hold_button(tmp_path: Path, status: int, error: str) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [],
                    {"/api/label/state": {"status": status, "body": {"error": error}}})
    markup = out["html"]["storyview"]
    assert "st-actions" not in markup and "st-hold" not in markup
    assert out["posts"] == [{
        "path": "/api/label/state", "method": "POST",
        "headers": {"Content-Type": "application/json", "X-Factory-CSRF": "x"},
        "body": {"ref": HOLD_REF},
    }]


@needs_node
def test_a_locked_probe_error_shows_the_reason_and_does_not_post_a_label(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [["click", {"cls": "st-hold"}]], {
        "/api/label/state": {"status": 403, "body": {"error": "not-approver"}},
        "/api/label": {"status": 201, "body": {"result": "labelled", "label": "factory:hold"}},
    })
    markup = out["html"]["storyview"]
    button = _hold_button(markup)
    assert HOLD_AT_SHIP in button and 'disabled="disabled"' in button
    assert "Only the factory's approver can hold or release a ship. Nothing was changed." in _text(markup)
    assert [post["path"] for post in out["posts"]] == ["/api/label/state"]


def _state_reply(on: bool) -> dict:
    return {"path": "/api/label/state", "reply": {"status": 200, "body": {"on": on, "label": "factory:hold"}}}


def _probes(out: dict) -> list[str]:
    return [post["path"] for post in out["posts"]]


@needs_node
@pytest.mark.parametrize(("before", "after"), [(False, True), (True, False)])
def test_hold_rechecks_the_label_on_each_new_snapshot(tmp_path: Path, before: bool, after: bool) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["read-hold", None], ["answer", _state_reply(after)], ["poll", {}], ["read-hold", None],
        ["poll", {}], ["read-hold", None],
    ], _state_api(before))
    first, second, third = out["steps"]
    label = {False: HOLD_AT_SHIP, True: RELEASE_THE_HOLD}
    assert first["label"] == label[before] and first["disabled"] is None
    assert second["label"] == third["label"] == label[after]
    assert second["disabled"] is None and third["disabled"] is None
    assert _probes(out) == ["/api/label/state"] * 3


@needs_node
def test_hold_rechecks_when_the_project_hold_comes_back_changed(tmp_path: Path) -> None:
    snapshot = _eligible(tmp_path)
    gone = [{**snapshot["projects"][0], "hold": None}]
    changed = [{**snapshot["projects"][0], "hold": {**_project_hold(), "label": "factory:wait",
                                                     "label_hash": "0f1e2d3c4b5a6978"}}]
    out = _hold_run(tmp_path, snapshot, [
        ["read-hold", None], ["poll", {"projects": gone}], ["read-hold", None],
        ["answer", _state_reply(True)], ["poll", {"projects": changed}], ["read-hold", None],
    ], _state_api(False))
    held, hidden, back = out["steps"]
    assert held["label"] == HOLD_AT_SHIP
    assert hidden["actions"] is False and hidden["label"] is None
    assert back["label"] == RELEASE_THE_HOLD and back["disabled"] is None
    assert _probes(out) == ["/api/label/state"] * 2


@needs_node
def test_a_failed_probe_is_not_read_as_no_hold(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["read-hold", None], ["click", {"cls": "st-hold"}], ["settle", None],
        ["answer", _state_reply(True)], ["poll", {}], ["read-hold", None],
    ], {
        "/api/label/state": {"status": 502, "body": {"error": "github", "github_status": 503}},
        "/api/label": {"status": 200, "body": {"result": "already", "label": "factory:hold"}},
    })
    failed, recovered = [step for step in out["steps"] if "label" in step]
    assert failed["disabled"] == "disabled"
    assert failed["status"] == "GitHub answered 503. Nothing was changed."
    assert recovered["label"] == RELEASE_THE_HOLD and recovered["disabled"] is None
    assert _probes(out) == ["/api/label/state"] * 2


@needs_node
def test_a_click_waits_while_a_recheck_is_in_flight(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["defer-state", None], ["reply-state", _state_reply(False)["reply"]], ["read-hold", None],
        ["poll", {}], ["click", {"cls": "st-hold"}], ["read-hold", None],
        ["reply-state", _state_reply(True)["reply"]], ["read-hold", None],
    ], {"/api/label": {"status": 201, "body": {"result": "labelled", "label": "factory:hold"}}})
    ready, checking, rechecked = [step for step in out["steps"] if "label" in step]
    assert ready["label"] == HOLD_AT_SHIP and ready["disabled"] is None
    assert checking["disabled"] == "disabled"
    assert rechecked["label"] == RELEASE_THE_HOLD and rechecked["disabled"] is None
    assert _probes(out) == ["/api/label/state"] * 2


@needs_node
def test_a_flip_is_kept_until_the_settle_window_ends(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["click", {"cls": "st-hold"}], ["settle", None], ["poll", {}], ["read-hold", None],
        ["advance", 120], ["answer", _state_reply(False)], ["poll", {}], ["read-hold", None],
    ], {**_state_api(False), "/api/label": {"status": 201, "body": {"result": "labelled", "label": "factory:hold"}}})
    kept, rechecked = [step for step in out["steps"] if "label" in step]
    assert kept["label"] == RELEASE_THE_HOLD and kept["status"] == HELD
    assert rechecked["label"] == HOLD_AT_SHIP
    assert _probes(out) == ["/api/label/state", "/api/label", "/api/label/state"]


@needs_node
@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize(("status", "error", "sentence"), [
    (409, "closed", "This pull request is closed. Nothing was changed."),
    (409, "not-pull-request", "This is not an open pull request. Nothing was changed."),
    (409, "no-hold-rule", "This project has no hold at ship. Nothing was changed."),
    (404, "not-in-snapshot", "This pull request is no longer in the factory snapshot. Nothing was changed."),
])
def test_a_closed_refusal_removes_both_actions_and_keeps_the_words(
    tmp_path: Path, on: bool, status: int, error: str, sentence: str,
) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["click", {"cls": "st-hold"}], ["settle", None], ["read-hold", None], ["poll", {}], ["read-hold", None],
    ], {**_state_api(on), "/api/label": {"status": status, "body": {"error": error}}})
    for step in out["steps"]:
        if "label" in step:
            assert step["label"] is None and step["actions"] is False, step
            assert step["status"] == sentence and "bad" in step["tone"], step
    markup = out["html"]["storyview"]
    assert HOLD_AT_SHIP not in _text(markup) and RELEASE_THE_HOLD not in _text(markup)
    assert _probes(out) == ["/api/label/state", "/api/label"]


def _hidden(step: dict) -> bool:
    return step["label"] is None and step["actions"] is False


def _reads(out: dict) -> list[dict]:
    return [step for step in out["steps"] if "label" in step]


@needs_node
@pytest.mark.parametrize(("status", "error"), [
    (409, "closed"), (409, "not-pull-request"), (409, "no-hold-rule"), (404, "not-in-snapshot"),
])
def test_a_hidden_hold_rechecks_after_the_settle_window(tmp_path: Path, status: int, error: str) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["read-hold", None], ["answer", _state_reply(True)], ["poll", {}], ["read-hold", None],
        ["advance", 120], ["poll", {}], ["read-hold", None],
    ], {"/api/label/state": {"status": status, "body": {"error": error}}})
    closed, waiting, reopened = _reads(out)
    assert _hidden(closed) and _hidden(waiting)
    assert reopened["label"] == RELEASE_THE_HOLD and reopened["disabled"] is None
    assert _probes(out) == ["/api/label/state"] * 2


@needs_node
def test_a_closed_refusal_rechecks_after_the_settle_window(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["click", {"cls": "st-hold"}], ["settle", None], ["poll", {}], ["read-hold", None],
        ["answer", _state_reply(True)], ["advance", 120], ["poll", {}], ["read-hold", None],
    ], {**_state_api(False), "/api/label": {"status": 409, "body": {"error": "closed"}}})
    closed, reopened = _reads(out)
    assert _hidden(closed) and closed["status"] == "This pull request is closed. Nothing was changed."
    assert reopened["label"] == RELEASE_THE_HOLD and reopened["disabled"] is None
    assert reopened["status"] is None
    assert _probes(out) == ["/api/label/state", "/api/label", "/api/label/state"]


@needs_node
def test_a_restored_hold_rule_is_rechecked(tmp_path: Path) -> None:
    snapshot = _eligible(tmp_path)
    gone = [{**snapshot["projects"][0], "hold": None}]
    out = _hold_run(tmp_path, snapshot, [
        ["poll", {"projects": gone}], ["read-hold", None], ["answer", _state_reply(True)],
        ["advance", 120], ["poll", {"projects": snapshot["projects"]}], ["read-hold", None],
    ], {"/api/label/state": {"status": 409, "body": {"error": "no-hold-rule"}}})
    gone_step, back = _reads(out)
    assert _hidden(gone_step)
    assert back["label"] == RELEASE_THE_HOLD and back["disabled"] is None
    assert _probes(out) == ["/api/label/state"] * 2


@needs_node
def test_a_hidden_hold_stays_hidden_until_the_recheck_answers_ok(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["defer-state", None], ["reply-state", {"status": 409, "body": {"error": "closed"}}],
        ["advance", 120], ["poll", {}], ["read-hold", None],
        ["reply-state", {"status": 502, "body": {"error": "github", "github_status": 503}}], ["read-hold", None],
        ["advance", 120], ["poll", {}], ["read-hold", None],
        ["reply-state", _state_reply(False)["reply"]], ["read-hold", None],
    ], {})
    checking, failed, again, reopened = _reads(out)
    assert _hidden(checking) and _hidden(failed) and _hidden(again)
    assert reopened["label"] == HOLD_AT_SHIP and reopened["disabled"] is None
    assert _probes(out) == ["/api/label/state"] * 3


CORE_DRAW = r"""
const script = process.argv[2];
const core = new Function('window', require('fs').readFileSync(script, 'utf8') + '\nreturn {SEL: SEL, drawOne: drawOne};');
const {SEL, drawOne} = core({matchMedia: () => ({matches: false})});
SEL.k = {selected: 0, picked: false, tPlay: 0, beatAt: null, beatStart: null, flashAt: null, scale: 'even'};
let asked = 0;
const j = {key: 'k', canvas: {}, flowCanvas: {getContext: () => { asked += 1; return {}; }}, flow: {open: true},
           m: {ended: null, visits: [], state: null}, still: false};
drawOne(j, 1000);
console.log(JSON.stringify({drawn: true, asked: asked}));
"""


@needs_node
def test_story_core_draws_an_open_flow_map_journey_without_the_flowmap_script(tmp_path: Path) -> None:
    (tmp_path / "core.js").write_text(story.SCRIPT_CORE, encoding="utf-8")
    (tmp_path / "draw.js").write_text(CORE_DRAW, encoding="utf-8")
    result = subprocess.run([NODE, str(tmp_path / "draw.js"), str(tmp_path / "core.js")],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"drawn": True, "asked": 0}


BEATS = r"""
const [script, rowsText] = process.argv.slice(2);
let nowMs = 1000;
Date.now = () => nowMs;
const page = new Function('window', require('fs').readFileSync(script, 'utf8') + '\nreturn {selection: selection};');
const {selection} = page({matchMedia: () => ({matches: false})});
const m = {selected: 0, visits: [{}], all_durations_known: false};
console.log(JSON.stringify(JSON.parse(rowsText).map(r => { nowMs += 20000; return selection(r.job, r, m).beatStart; })));
"""


def _beats(tmp_path: Path, rows: list[dict]) -> list:
    """beatStart after each poll's row goes through the page's own selection()."""
    (tmp_path / "core.js").write_text(story.SCRIPT_CORE, encoding="utf-8")
    (tmp_path / "beats.js").write_text(BEATS, encoding="utf-8")
    result = subprocess.run([NODE, str(tmp_path / "beats.js"), str(tmp_path / "core.js"), json.dumps(rows)],
                            capture_output=True, text=True, timeout=30, check=True)
    return json.loads(result.stdout)


@needs_node
def test_the_journey_beats_once_per_real_heartbeat(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        _history(connection)
        add_job(connection, "h-next", action="fix", recipient="claude", state="queued",
                ticket_id="40", created_at=NOW - 10, last_activity_at=NOW - 10)

    def rows(now: float) -> dict:
        snap = collect_snapshot(db, log, now=now)
        return {r["job"]: r for r in snap["running"] + snap["queued"]}

    polls = [rows(NOW + 0.1), rows(NOW + 20.9), rows(NOW + 40.1)]
    assert [p["h-review"]["heartbeat_age_seconds"] for p in polls] == [30, 50, 70]
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE jobs SET last_activity_at = ? WHERE id = 'h-review2'", (NOW + 55,))
        connection.execute("UPDATE jobs SET state = 'running', last_activity_at = ? WHERE id = 'h-next'", (NOW + 55,))
    polls.append(rows(NOW + 60.4))
    assert _beats(tmp_path, [p["h-review"] for p in polls]) == [None, None, None, 81000]
    assert _beats(tmp_path, [p["h-next"] for p in polls]) == [None, None, None, 81000]


CORE_QA = r"""
const [script, runs, rev] = process.argv.slice(2);
const core = new Function('window', require('fs').readFileSync(script, 'utf8') + '\nreturn {qaHistoryRev: qaHistoryRev, qaStale: qaStale};');
const {qaHistoryRev, qaStale} = core({matchMedia: () => ({matches: false})});
const rec = {qa: JSON.parse(runs)};
console.log(JSON.stringify({rev: qaHistoryRev(rec.qa), fresh: qaStale({qa_rev: rev}, rec), moved: qaStale({qa_rev: rev + 'x'}, rec)}));
"""


@needs_node
def test_story_core_qa_history_rev_matches_python_and_marks_stale_qa(tmp_path: Path) -> None:
    from lib.dashboard import _qa_history_rev

    present = {
        "run": ["0123456789abcdef", "fedcba9876543210"], "runner": "claude-cloud", "arm": "primary",
        "state": "reported", "scope": "full", "result": "PASS", "lanes": 2, "passed": 2, "total": 2,
        "evidence": "present", "evidence_label": None, "comment": "7", "pr": "12", "elapsed_seconds": 41,
        "scenarios": [{"id": "qa-1", "result": "verified"}, {"id": "qa-2", "result": "failed"}],
        "media": [{"kind": "image", "lane": 1, "path_parts": ["qa-1/01.png"], "scenario": "qa-1", "result": "verified"}],
    }
    missing = {
        "run": None, "runner": "gemini-bot", "state": "running", "evidence": "none",
        "evidence_label": "no evidence", "elapsed_seconds": 9, "scenarios": [], "media": [],
    }
    pruned = {
        "run": ["fedcba9876543210", "0123456789abcdef"], "runner": "cursor-cloud", "arm": "shootout",
        "state": "reported", "scope": "full", "result": "FAIL", "lanes": 1, "passed": 0, "total": 1,
        "evidence": "pruned", "evidence_label": "evidence pruned", "comment": "8", "pr": None, "elapsed_seconds": 30,
        "scenarios": [{"id": "qa-1", "result": "failed"}], "media": [],
    }
    legacy = {k: v for k, v in pruned.items() if k not in ("scenarios", "media")}
    (tmp_path / "core.js").write_text(story.SCRIPT_CORE, encoding="utf-8")
    (tmp_path / "qa.js").write_text(CORE_QA, encoding="utf-8")
    for runs in (
        [present, missing, pruned],
        [{**present, "scenarios": [{"id": "qa-1", "result": "verified"}, None, ["bad"]]}],
        [legacy],
    ):
        rev = _qa_history_rev(runs)
        result = subprocess.run([NODE, str(tmp_path / "qa.js"), str(tmp_path / "core.js"), json.dumps(runs), rev],
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"rev": rev, "fresh": False, "moved": True}

    changed_media = [{
        **present,
        "media": [{"kind": "video", "lane": 1, "path_parts": ["qa-1/01.webm"], "scenario": "qa-1", "result": "verified"}],
    }]
    stale_check = subprocess.run(
        [NODE, str(tmp_path / "qa.js"), str(tmp_path / "core.js"), json.dumps(changed_media), _qa_history_rev([present])],
        capture_output=True, text=True, timeout=30,
    )
    assert stale_check.returncode == 0, stale_check.stderr
    assert json.loads(stale_check.stdout)["fresh"] is True


CORE_COMPACT = r"""
const [script, numbers] = process.argv.slice(2);
const core = new Function('window', require('fs').readFileSync(script, 'utf8') + '\nreturn {compact: compact};');
const {compact} = core({matchMedia: () => ({matches: false})});
console.log(JSON.stringify(JSON.parse(numbers).map(compact)));
"""


@needs_node
def test_story_core_compact_rounds_half_up(tmp_path: Path) -> None:
    (tmp_path / "core.js").write_text(story.SCRIPT_CORE, encoding="utf-8")
    (tmp_path / "compact.js").write_text(CORE_COMPACT, encoding="utf-8")
    numbers = [0, 999, 1000, 1250, 6890, 9999, 10000, 184321, 999499, 1_250_000]
    result = subprocess.run([NODE, str(tmp_path / "compact.js"), str(tmp_path / "core.js"), json.dumps(numbers)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["0", "999", "1.0k", "1.3k", "6.9k", "10.0k", "10k", "184k", "999k", "1.3M"]


@needs_node
def test_story_article_holds_only_the_band_and_selected_view(tmp_path: Path) -> None:
    out = _run(tmp_path, _fixture(tmp_path), _query(RUNNING))
    markup = out["html"]["storyview"]
    assert '<nav class="jd-crumb"' not in markup
    assert '<section class="jd-hero"' not in markup
    assert 'data-sec="story"' not in markup
    assert '>Story<' not in markup
    match = re.match(
        r'^<article class="jobpage ticketpage st-page"[^>]*>'
        r'(<section class="tb-band"[^>]*>.*</section>)'
        r'(<section class="tk-view" id="tk-view">.*</section>)</article>$',
        markup,
        re.S,
    )
    assert match, markup


@needs_node
def test_a_ticket_with_no_jobs_shows_no_runs_yet_in_the_view(tmp_path: Path) -> None:
    snapshot = _fixture(tmp_path)
    idle = RECORD["idle"]
    for visit in snapshot[RECORDS][idle]["visits"]:
        visit["jobs"] = []
    markup = _story(tmp_path, snapshot, _query(idle))
    view = re.search(r'<section class="tk-view" id="tk-view">(.*?)</section>', markup, re.S)
    assert view, markup
    assert _text(view.group(1)).strip() == "No runs yet"
    assert "No live transcript" not in view.group(1)
