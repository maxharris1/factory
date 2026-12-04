from __future__ import annotations

import html
import re
import urllib.parse
from pathlib import Path

import pytest

from lib.dashboard import RECORDS, render_pages, render_static_assets, tickets_json
from lib.dashboard_pages import story, ticket_detail
from tests.test_dashboard_layout import BAR, HARNESS, _snapshot, needs_node, run_harness
from tests.test_dashboard_ticket_detail import RECORD, SHIPPED, _with_shipped


def _patched(text: str, edits: list[tuple[str, str]]) -> str:
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text


STORY_HARNESS = _patched(HARNESS, [
    ("global.location = {hash, ", "global.location = {search: hash, hash: '', "),
    ("  focus() { global.document.activeElement = this; }",
     "  get open() { return 'open' in this.attrs; }\n"
     "  set open(v) { if (v) this.attrs.open = ''; else delete this.attrs.open; }\n"
     "  focus() { global.document.activeElement = this; }"),
    ("const status = JSON.parse(statusText);", "let status = JSON.parse(statusText);"),
    ("return find(body, n => (spec.href",
     "return find(body, n => (spec.button === undefined || n.tagName === 'button' && n.textContent === spec.button) && (spec.href"),
    ("function act(actions) {", "async function act(actions) {"),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'open') {\n"
     "      const node = pick(arg);\n"
     "      if (!node) throw new Error('nothing to open: ' + JSON.stringify(arg));\n"
     "      node.open = true;\n"
     "      fire(node, 'toggle');\n"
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
SAYS = ("Where it is.", "How it got here.", "What comes next.")


def _fixture(tmp_path: Path) -> dict:
    return _with_shipped(_snapshot(tmp_path))


def _query(address: str) -> str:
    return "?ticket=" + urllib.parse.quote(address, safe="/")


def _run(tmp_path: Path, snapshot: dict, query: str, actions: list | None = None, api: dict | None = None) -> dict:
    assert 'data-page="story"' in render_pages(snapshot)["story.html"]
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, STORY_HARNESS, script, snapshot, "story", STORY_IDS, actions or [], query,
                      tickets_json(snapshot), api)
    assert out["tickets"] >= 1
    return out


def _story(tmp_path: Path, snapshot: dict, query: str) -> str:
    return _run(tmp_path, snapshot, query)["html"]["storyview"]


def _text(markup: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


def _says(markup: str) -> dict[str, str]:
    block = re.search(r'<div class="st-say">(.*?)</div>', markup, re.S)
    assert block, "the hero holds the three sentences"
    lines = [_text(p) for p in re.findall(r"<p>(.*?)</p>", block.group(1), re.S)]
    assert [line.split(".")[0] + "." for line in lines] == list(SAYS)
    return {head: line[len(head) + 1:] for head, line in zip(SAYS, lines)}


def _tiles(markup: str) -> list[str]:
    return re.findall(r'<div class="jd-tile"><b[^>]*>.*?</b><span>([^<]*)</span></div>', markup)


def _listed(sentence: str, lead: str) -> set[str]:
    assert sentence.startswith(lead) and sentence.endswith("."), sentence
    return set(re.split(r", | or ", sentence[len(lead):-1]))


@needs_node
@pytest.mark.parametrize("kind", list(TRACKED))
def test_a_tracked_ticket_opens_with_its_crumb_hero_strip_and_journey(tmp_path: Path, kind: str) -> None:
    address = TRACKED[kind]
    markup = _story(tmp_path, _fixture(tmp_path), _query(address))
    assert markup.startswith(f'<article class="jobpage ticketpage st-page" data-ticket="{html.escape(address)}">')
    crumb = re.search(r'<nav class="jd-crumb" aria-label="Breadcrumb">(.*?)</nav>', markup, re.S)
    assert crumb and '<a href="tickets.html">Tickets</a>' in crumb.group(1)
    assert re.search(r'<section class="jd-hero"><canvas class="px"[^>]*data-px-key="story-hero"', markup)
    _says(markup)
    assert len(_tiles(markup)) == 4, _tiles(markup)
    assert '<canvas class="jd-journey"' in markup
    assert "ticket-hero-" not in markup


@needs_node
def test_a_running_ticket_says_where_it_is_and_what_can_come_next(tmp_path: Path) -> None:
    snapshot = _fixture(tmp_path)
    says = _says(_story(tmp_path, snapshot, _query(RUNNING)))
    assert says["Where it is."] == "codex runs the review job in review, round 2 of 3, on box."
    assert says["How it got here."].startswith("It went from fixing to review")
    assert says["How it got here."].endswith(", 4 hops in all.")
    edges = {edge["to"] for edge in snapshot["statechart"]["edges"] if edge["from"] == "review"}
    assert edges and _listed(says["What comes next."], "It can go to ") == edges


@needs_node
def test_a_queued_and_an_idle_ticket_say_where_they_wait(tmp_path: Path) -> None:
    snapshot = _fixture(tmp_path)
    assert _says(_story(tmp_path / "q", snapshot, _query(QUEUED)))["Where it is."] == \
        "The clarify job waits for grok in building."
    idle = _says(_story(tmp_path / "i", snapshot, _query(RECORD["idle"])))
    assert idle["Where it is."] == "No job runs. It waits in waiting-max."
    assert idle["How it got here."] == "It went from intake to waiting-max, 1 hop in all."


@needs_node
def test_a_shipped_ticket_opens_with_sentences_and_tiles_from_its_record(tmp_path: Path) -> None:
    snapshot = _fixture(tmp_path)
    markup = _story(tmp_path, snapshot, _query(SHIPPED))
    says = _says(markup)
    assert says["Where it is."].startswith("It shipped, merged ")
    assert says["How it got here."] == "It went from building to merged (PR merged), 2 hops in all."
    assert says["What comes next."] == "Nothing. It shipped."
    assert _tiles(markup) == ["total, intake to merge", "revise rounds", "0 off-chart", "cost"]
    assert "1h 30m" in _text(markup) and "no reading" in _text(markup)


@needs_node
def test_a_stopped_ticket_opens_with_sentences_and_tiles_from_its_record(tmp_path: Path) -> None:
    snapshot = _fixture(tmp_path)
    markup = _story(tmp_path, snapshot, _query(RECORD["stopped"]))
    says = _says(markup)
    record = snapshot[RECORDS][RECORD["stopped"]]
    assert says["Where it is."] == "It stopped as stuck in intake."
    ways = {way["to"] for way in record["stopped"]["ways_out"]}
    assert _listed(says["What comes next."], "A person can move it to ") == ways
    assert _tiles(markup) == ["time stopped", "before it stopped", "revise round", "jobs run"]


@needs_node
def test_an_untracked_ticket_shows_a_plain_not_found_message(tmp_path: Path) -> None:
    markup = _story(tmp_path, _fixture(tmp_path), _query("maxharris1/cleffy#999999"))
    assert markup == (
        '<section class="panel"><h1><span>Ticket not found</span></h1><p class="empty">'
        "maxharris1/cleffy#999999 is not a tracked ticket. "
        'Pick a ticket on the <a href="tickets.html">Tickets page</a>.</p></section>'
    )


@needs_node
@pytest.mark.parametrize("query", ["", "?ticket=", "?other=1"])
def test_no_ticket_parameter_says_no_ticket_chosen(tmp_path: Path, query: str) -> None:
    snapshot = _fixture(tmp_path)
    markup = _story(tmp_path, snapshot, query)
    assert markup == (
        '<section class="panel"><h1><span>No ticket chosen</span></h1><p class="empty">'
        'Pick a ticket on the <a href="tickets.html">Tickets page</a>.</p></section>'
    )
    assert f'<div id="storyview">{markup}</div>' in render_pages(snapshot)["story.html"]


def test_the_served_story_page_is_built(tmp_path: Path) -> None:
    page = render_pages(_snapshot(tmp_path))["story.html"]
    assert "This screen is not built yet." not in page
    assert story.story_main({}) in page


@needs_node
def test_the_address_may_encode_the_slash_too(tmp_path: Path) -> None:
    markup = _story(tmp_path, _fixture(tmp_path), "?ticket=" + urllib.parse.quote(RUNNING, safe=""))
    assert markup.startswith(f'<article class="jobpage ticketpage st-page" data-ticket="{RUNNING}">')


def test_every_ticket_kind_has_four_story_tiles() -> None:
    assert story.STORY_TILES.keys() == ticket_detail.TICKET_KINDS.keys()
    assert all(len(tiles) == 4 for tiles in story.STORY_TILES.values())


def _rows(markup: str) -> list[dict]:
    section = re.search(r'<section class="jd-panel st-story" data-sec="story">(.*?)</section>', markup, re.S)
    assert section, "the story section follows the Journey"
    rows = re.findall(r'<li class="st-row([^"]*)" data-visit="(\d+)">(.*?)(?=<li class="st-row|$)',
                      section.group(1), re.S)
    return [{"cls": set(cls.split()), "visit": int(visit), "markup": body,
             "state": _text(re.search(r'<span class="st-state">(.*?)</span>', body, re.S).group(1))}
            for cls, visit, body in rows]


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
    # The queued fixture also has a scripted job for the same ticket.
    snapshot["queued"] = [r for r in snapshot["queued"] if r["action"] != "clarify"]
    row = next(r for r in snapshot[kind] if r.get("record") == TRACKED[kind])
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
    other_rows = [row for row in snapshot[kind] if row.get("record") != address]
    live = next(row for row in snapshot[kind] if row.get("record") == address)
    ticket = next(t for t in snapshot["tickets"] if t["record"] == address)
    parked = {**ticket, "wait": {"detail": "stopped-by-approver"}, "job_stopping": kind == "running"}
    applied = {**AUDIT, "result": "applied", "previous": kind, "new": "cancelled", "error": None}
    newer = {**live, "job_parts": [JOB_PARTS[0], "0123456789abcdef"]}
    actions = [STOP, CONFIRM, SETTLE, READ, ["poll", {"settings": {"results": [
        {**applied, "id": "other"}, {**applied, "target": "restart"}]}}], READ,
        ["poll", {"settings": {"results": [applied]}}], READ,
        ["poll", {kind: other_rows, "tickets": [parked]}], READ,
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
REVIEW_KEY = {"attr": {"data-key": "st-verdict:" + QUEUED + ":2"}}


@needs_node
def test_the_story_has_one_row_per_visit_in_time_order_and_marks_the_last_now(tmp_path: Path) -> None:
    markup = _story(tmp_path, _fixture(tmp_path), _query(RUNNING))
    rows = _rows(markup)
    assert [row["state"] for row in rows] == ["intake", "building", "review", "fixing", "review · now"]
    assert [row["visit"] for row in rows] == [0, 1, 2, 3, 4]
    assert ["now" in row["cls"] for row in rows] == [False] * 4 + [True]
    assert [_text(re.search(r'<span class="st-num">(.*?)</span>', row["markup"]).group(1)) for row in rows] == \
        ["01", "02", "03", "04", "05"]
    assert {row["visit"] for row in rows if "review" in row["cls"]} == {2, 4}
    assert "5 visits · oldest first" in _text(markup)


@needs_node
def test_rows_follow_time_not_the_recorded_order(tmp_path: Path) -> None:
    snapshot = _fixture(tmp_path)
    visits = _running(snapshot)["flow"]["visits"]
    visits[1]["started_at"], visits[3]["started_at"] = visits[3]["started_at"], visits[1]["started_at"]
    rows = _rows(_story(tmp_path, snapshot, _query(RUNNING)))
    assert [row["visit"] for row in rows] == [0, 3, 2, 1, 4]
    assert [row["state"] for row in rows] == ["intake", "fixing", "review", "building", "review · now"]


@needs_node
@pytest.mark.parametrize(("kind", "now"), [("shipped", False), ("stopped", False), ("idle", True)])
def test_only_a_ticket_in_flight_has_a_now_row(tmp_path: Path, kind: str, now: bool) -> None:
    rows = _rows(_story(tmp_path, _fixture(tmp_path), _query(TRACKED[kind])))
    assert rows
    assert ["now" in row["cls"] for row in rows] == [False] * (len(rows) - 1) + [now]
    assert "st-facts" not in "".join(row["markup"] for row in rows)


def _facts(row: dict) -> dict[str, str]:
    block = re.search(r'<dl class="st-facts">(.*?)</dl>', row["markup"], re.S)
    assert block, row["markup"]
    pairs = re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>", block.group(1), re.S)
    return {_text(k): _text(v) for k, v in pairs}


@needs_node
def test_the_now_row_shows_the_live_jobs_model_effort_host_tokens_and_revision(tmp_path: Path) -> None:
    snapshot = _fixture(tmp_path)
    row = _running(snapshot)
    row["exposure"].update(model="gpt-5.5", effort="high", host="box", factory_revision="abc1234")
    row["telemetry"] = {"tokens_in": 12345, "tokens_out": 678, "tokens_known": True}
    rows = _rows(_story(tmp_path, snapshot, _query(RUNNING)))
    assert _facts(rows[-1]) == {"job": "h-review", "model": "gpt-5.5", "effort": "high", "host": "box",
                                "tokens": "12k in · 678 out", "factory revision": "abc1234"}
    assert all("st-facts" not in r["markup"] for r in rows[:-1])


@needs_node
def test_the_now_row_says_unknown_for_each_missing_fact(tmp_path: Path) -> None:
    rows = _rows(_story(tmp_path, _fixture(tmp_path), _query(RUNNING)))
    assert _facts(rows[-1]) == {"job": "h-review", "model": "unknown", "effort": "unknown", "host": "unknown",
                                "tokens": "unknown", "factory revision": "unknown"}


def _review(out: dict, visit: int) -> dict:
    return next(row for row in _rows(out["html"]["storyview"]) if row["visit"] == visit)


@needs_node
def test_opening_a_review_row_reads_its_verdict_once_and_shows_each_blocking_finding(tmp_path: Path) -> None:
    out = _run(tmp_path, _fixture(tmp_path), _query(QUEUED), [["open", REVIEW_KEY], ["settle", None]],
               {"/api/ask": {"status": 200, "body": REVISE}})
    row = _review(out, 2)
    assert "review" in row["cls"]
    assert re.search(r'<details class="st-verdict"[^>]* open="">', row["markup"])
    text = _text(row["markup"])
    assert "Verdict: REVISE" in text
    assert '<pre class="st-text">VERDICT: REVISE\n&lt;b&gt;not markup&lt;/b&gt;</pre>' in row["markup"]
    findings = re.search(r'<ol class="st-findings">(.*?)</ol>', row["markup"], re.S)
    assert findings and re.findall(r"<li><b>(.*?)</b>(.*?)</li>", findings.group(1)) == \
        [("f-1", " the guard is missing"), ("f-2", " no test")]
    assert re.search(r'<a href="https://github.com/maxharris1/cleffy/issues/12#issuecomment-9002"'
                     r' rel="noopener noreferrer" target="_blank">', row["markup"])
    assert out["asks"] == ["/api/ask?repo=maxharris1%2Fcleffy&id=9002"]


@needs_node
def test_a_closed_review_row_is_not_read(tmp_path: Path) -> None:
    out = _run(tmp_path, _fixture(tmp_path), _query(QUEUED), [["settle", None]],
               {"/api/ask": {"status": 200, "body": REVISE}})
    row = _review(out, 2)
    assert re.search(r'<details class="st-verdict"[^>]*>', row["markup"])
    assert 'open=""' not in row["markup"]
    assert out["asks"] == []


@needs_node
@pytest.mark.parametrize(("status", "body", "reason"), [
    (401, {"error": "no-session"}, "you are not signed in to GitHub"),
    (403, {"error": "not-approver"}, "your GitHub account is not an approver"),
    (404, {"error": "not-in-snapshot"}, "the factory no longer lists this comment"),
    (429, {"error": "rate-limited"}, "too many reads, try again shortly"),
    (502, {"error": "github", "github_status": 503}, "GitHub answered 503"),
    (400, {"error": "bad-id"}, "bad-id"),
    (404, None, "this dashboard does not read GitHub"),
])
def test_an_unreadable_verdict_says_why_and_still_links_the_comment(
        tmp_path: Path, status: int, body: dict, reason: str) -> None:
    out = _run(tmp_path, _fixture(tmp_path), _query(QUEUED), [["open", REVIEW_KEY], ["settle", None]],
               {"/api/ask": {"status": status, "body": body}})
    row = _review(out, 2)
    assert f"The verdict could not be read: {reason}." in _text(row["markup"])
    assert '<a href="https://github.com/maxharris1/cleffy/issues/12#issuecomment-9002"' in row["markup"]
    assert len(out["asks"]) == 1


@needs_node
def test_an_open_review_row_stays_open_across_polls_and_is_read_once(tmp_path: Path) -> None:
    out = _run(tmp_path, _fixture(tmp_path), _query(QUEUED),
               [["open", REVIEW_KEY], ["settle", None], ["poll", None], ["poll", None], ["poll", None]],
               {"/api/ask": {"status": 200, "body": REVISE}})
    assert out["fetches"] >= 4, "each poll fetched status.json again"
    row = _review(out, 2)
    assert re.search(r'<details class="st-verdict"[^>]* open="">', row["markup"])
    assert "Verdict: REVISE" in _text(row["markup"])
    assert out["asks"] == ["/api/ask?repo=maxharris1%2Fcleffy&id=9002"]


@needs_node
def test_a_review_round_with_no_verdict_comment_says_so_and_links_the_pr(tmp_path: Path) -> None:
    out = _run(tmp_path, _fixture(tmp_path), _query(RUNNING),
               [["open", {"attr": {"data-key": "st-verdict:" + RUNNING + ":2"}}], ["settle", None]])
    row = _review(out, 2)
    text = _text(row["markup"])
    assert "The verdict could not be read: no verdict comment is recorded for this round." in text
    assert "ready, CI green, round 1" in text
    assert '<a href="https://github.com/maxharris1/cleffy/pull/40" rel="noopener noreferrer" target="_blank">' in \
        row["markup"]
    assert out["asks"] == []


@needs_node
def test_the_now_row_shows_the_whole_factory_revision(tmp_path: Path) -> None:
    from tests.test_dashboard_ticket_detail import EXPOSURE_ADDRESS, REAL, _exposed

    facts = _facts(_rows(_story(tmp_path, _exposed(tmp_path, REAL), _query(EXPOSURE_ADDRESS)))[-1])
    assert (facts["model"], facts["effort"], facts["host"], facts["factory revision"]) == \
        (REAL.model, REAL.effort, REAL.host, REAL.factory_revision)


@needs_node
def test_a_requeued_ticket_s_now_row_does_not_show_the_last_run_s_tokens(tmp_path: Path) -> None:
    from tests.test_dashboard_ticket_detail import _requeued_after_a_run

    rows = _rows(_story(tmp_path, _requeued_after_a_run(tmp_path), _query("maxharris1/cleffy#52")))
    assert "now" in rows[-1]["cls"]
    assert _facts(rows[-1])["tokens"] == "not started"


@needs_node
def test_a_stopped_ticket_with_a_queued_stuck_notice_has_no_now_row(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot
    from lib.queue import JobRequest, SQLiteJobQueue
    from tests.test_dashboard import NOW, seeded

    db, log = seeded(tmp_path)
    SQLiteJobQueue(db, clock=lambda: NOW).enqueue(
        JobRequest(repo="aut0-code/aut0", ticket_id="AUT-7", action="stuck", recipient="grok",
                   source_comment_id="1", timeout_seconds=600), dedupe_key="stuck:AUT-7")
    snapshot = collect_snapshot(db, log, now=NOW)
    assert snapshot[RECORDS][RECORD["stopped"]]["stopped"]["state"] == "stuck"
    assert any(row["ticket_id"] == "AUT-7" and row["action"] == "stuck" for row in snapshot["queued"])
    rows = _rows(_story(tmp_path, snapshot, _query(RECORD["stopped"])))
    assert [row["state"] for row in rows] == ["intake", "stuck"]
    assert not any("now" in row["cls"] for row in rows)
    assert "st-facts" not in "".join(row["markup"] for row in rows)


@needs_node
def test_a_review_visit_with_no_recorded_job_opens_to_say_no_verdict_is_recorded(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot
    from tests.test_dashboard import NOW
    from tests.test_dashboard_ticket_records import _shipped

    db, log = _shipped(tmp_path)
    snapshot = collect_snapshot(db, log, now=NOW)
    address = "maxharris1/cleffy#80"
    visits = snapshot[RECORDS][address]["visits"]
    reviews = [i for i, visit in enumerate(visits) if visit["state"] == "review"]
    assert reviews == [2, 4] and all(not visits[i]["jobs"] for i in reviews)
    actions = [["open", {"attr": {"data-key": f"st-verdict:{address}:{i}"}}] for i in reviews]
    out = _run(tmp_path, snapshot, _query(address), actions + [["settle", None]])
    for i in reviews:
        row = _review(out, i)
        assert "review" in row["cls"]
        assert re.search(r'<details class="st-verdict"[^>]* open="">', row["markup"])
        assert "The verdict could not be read: no verdict comment is recorded for this round." in _text(row["markup"])
        assert '<a href="https://github.com/maxharris1/cleffy/pull/80"' in row["markup"]
    assert out["asks"] == []


@needs_node
def test_a_comment_that_holds_no_verdict_says_so_and_still_links_it(tmp_path: Path) -> None:
    from tests.test_dashboard_http import github_comment, server_module

    body = ("<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\n"
            "## Questions\n1. Which user should own this report?")
    read = server_module.read_ask("9002", github_comment(body))
    assert read.parsed["kind"] == "questions"
    answer = {**read._asdict(), "url": REVISE["url"]}
    out = _run(tmp_path, _fixture(tmp_path), _query(QUEUED), [["open", REVIEW_KEY], ["settle", None]],
               {"/api/ask": {"status": 200, "body": answer}})
    row = _review(out, 2)
    text = _text(row["markup"])
    assert "Which user should own this report?" in text
    assert "No verdict was posted in this comment." in text
    assert "No blocking findings." not in text and "Verdict:" not in text
    assert '<a href="https://github.com/maxharris1/cleffy/issues/12#issuecomment-9002"' in row["markup"]


def _panel(markup: str, sec: str) -> str | None:
    found = re.search(rf'<section class="jd-panel[^"]*"[^>]*data-sec="{sec}">(.*?)</section>', markup, re.S)
    return found.group(1) if found else None


def _successors(snapshot: dict, state: str) -> set[str]:
    return {edge["to"] for edge in snapshot["statechart"]["edges"] if edge["from"] == state}


@needs_node
@pytest.mark.parametrize(("kind", "state"), [("running", "review"), ("idle", "waiting-max")])
def test_what_can_happen_next_lists_the_successors_of_the_current_state(tmp_path: Path, kind: str, state: str) -> None:
    snapshot = _fixture(tmp_path)
    panel = _panel(_story(tmp_path, snapshot, _query(TRACKED[kind])), "next")
    assert panel and "What can happen next" in panel
    listed = re.findall(r'<span class="to">([^<]*)</span>', panel)
    assert listed and set(listed) == _successors(snapshot, state) and len(listed) == len(set(listed))


@needs_node
def test_what_can_happen_next_lists_the_successors_of_a_shipped_ticket_s_state(tmp_path: Path) -> None:
    snapshot = _fixture(tmp_path)
    state = snapshot[RECORDS][SHIPPED]["state"]
    successors = _successors(snapshot, state)
    assert successors, state
    panel = _panel(_story(tmp_path, snapshot, _query(SHIPPED)), "next")
    assert panel and "no way out" not in panel, panel
    assert set(re.findall(r'<span class="to">([^<]*)</span>', panel)) == successors


@needs_node
@pytest.mark.parametrize("kind", list(TRACKED))
def test_live_run_shows_for_a_running_or_queued_ticket_only(tmp_path: Path, kind: str) -> None:
    panel = _panel(_story(tmp_path, _fixture(tmp_path), _query(TRACKED[kind])), "liverun")
    if kind in ("running", "queued"):
        assert panel and "Live run" in panel
    else:
        assert panel is None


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
@pytest.mark.parametrize(("page", "harness", "query"), [
    ("story", STORY_HARNESS, _query(RUNNING)),
    ("ticket", HARNESS, "#t=" + urllib.parse.quote(RUNNING, safe="")),
])
def test_a_posted_comment_keeps_a_draft_typed_while_it_was_sending(
    tmp_path: Path, page: str, harness: str, query: str,
) -> None:
    snapshot = _with_ci(_fixture(tmp_path), "601")
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, _draft_harness(harness), script, snapshot, page, STORY_IDS + ["ticketview"], [],
                      query, tickets_json(snapshot))
    sent = out["steps"][-1]
    assert [post["body"]["body"] for post in sent["posts"]] == ["looks good"]
    assert sent["draft"] == "unsent follow-up"


TICKET_SAMPLES = ("factory#2045", "#2045", "#2129", "3f715b63", "6450e951", "$2.21", "Pool claude-cloud", "14m 59s",
                  "19s ago", "claude-opus-5-5", "3.8M", "Hold at ship", "696eb5ac")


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
