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

STORY_HARNESS = HARNESS.replace("global.location = {hash, ", "global.location = {search: hash, hash: '', ")
STORY_IDS = BAR + ["hud", "storyview"]
RUNNING = "maxharris1/cleffy#40"
QUEUED = "maxharris1/cleffy#12"
TRACKED = {"running": RUNNING, "queued": QUEUED, **RECORD}
SAYS = ("Where it is.", "How it got here.", "What comes next.")


def _fixture(tmp_path: Path) -> dict:
    return _with_shipped(_snapshot(tmp_path))


def _query(address: str) -> str:
    return "?ticket=" + urllib.parse.quote(address, safe="/")


def _story(tmp_path: Path, snapshot: dict, query: str) -> str:
    assert 'data-page="story"' in render_pages(snapshot)["story.html"]
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, STORY_HARNESS, script, snapshot, "story", STORY_IDS, [], query, tickets_json(snapshot))
    assert out["tickets"] >= 1
    return out["html"]["storyview"]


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
    "act(JSON.parse(actionsText));",
    "find(body, n => n.tagName === 'textarea').value = 'looks good';\n  act(JSON.parse(actionsText));",
).replace("process.stdout.write(JSON.stringify({fetches,", "process.stdout.write(JSON.stringify({posts, fetches,")


def _draft_harness(harness: str) -> str:
    return _with_comment_api(harness).replace("setTimeout(() => {\n  act(JSON.parse(actionsText));", r"""setTimeout(async () => {
  act(JSON.parse(actionsText));
  const text = find(body, n => n.tagName === 'textarea');
  const target = find(body, n => n.tagName === 'select');
  if (target) target.value = target.children[target.children.length - 1].value;
  text.value = 'looks good';
  fire(find(body, n => n.tagName === 'button' && n.textContent === 'Post'), 'click');
  text.value = 'unsent follow-up';
  await new Promise(resolve => setTimeout(resolve, 50));
  steps.push({posts, draft: text.value});""")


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
