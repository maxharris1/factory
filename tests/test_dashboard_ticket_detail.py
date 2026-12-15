"""Story journey canvas, ticket resolution and polling, and QA lane links on Floor and tickets.html."""

import copy
import html
import json
import re
import sqlite3
import time
import urllib.parse
from pathlib import Path

import pytest

from lib.dashboard import RECORDS, REPO_LIMIT, _clean, render_pages, render_static_assets, tickets_json
from lib.dashboard_flow import FLOWMAP_TINT, STOP_RED, JobStep, Transition, job_flow, load_chart
from lib.dashboard_pages import slots, story
from lib.dashboard_pages.common import duration, ticket_address, ticket_page_href
from lib.dashboard_pages.journey_canvas import TINT
from lib.max_actions import ACTIONS
from tests.test_dashboard import NOW
from tests.test_dashboard_story import STORY_IDS, _says
from tests.dashboard_test_support import (
    CHROME,
    FLOOR_PAGE,
    POLL_HARNESS as POLLING,
    RECORD,
    SHIPPED,
    _Chrome,
    _open,
    _quote,
    _wait,
    _with_shipped,
    _run_page,
    _snapshot,
    needs_node,
    run_harness,
)
from tests.test_dashboard_mc_browser import _open_story, _story_chrome, _story_rerendered
from tests.test_qa_dashboard_lane import boot, ready_url

WHO = {"script", "claude", "codex", "cursor", "gemini", "grok", "human"}


def _review(snapshot: dict) -> dict:
    return next(row for row in snapshot["running"] if row["job"] == "h-review")


def test_chart_colours_come_from_who_never_from_the_phase() -> None:
    assert set(TINT) == set(FLOWMAP_TINT) == WHO
    assert TINT == FLOWMAP_TINT
    assert STOP_RED == story.STOP_TINT
    css = story.CSS
    assert not re.search(r"\.g-[a-z]+", css)
    assert not re.search(r"--g:var\(--(?:codex|cursor|claude|gemini|grok)\)", css)


def _human_wait(row: dict) -> None:
    row["flow"]["state"] = "waiting-max"
    row["flow"]["visits"][-1]["state"] = "waiting-max"
    row["flow"]["path"][-1] = "waiting-max"


def _set(**fields):
    return lambda row: row.update(fields)


def _hero_case(snapshot: dict, change) -> None:
    change(_review(snapshot))


REVIEW = 'article.st-page[data-ticket="maxharris1/cleffy#40"]'


PAINTED = r"""
(sel => {
  const c = document.querySelector(sel);
  if (!c) return -1;
  const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
  let n = 0;
  for (let i = 3; i < d.length; i += 4) if (d[i]) n++;
  return n;
})"""


def _journey_drawn(article: str) -> str:
    return f"{PAINTED}('{article} canvas.jd-journey') > 0"


STILL_PIXELS = r"""
(async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  await sleep(3300);
  const shot = () => document.querySelector('article.st-page canvas.jd-journey').toDataURL();
  const a = shot();
  await sleep(400);
  return a === shot();
})()"""


@pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")
def test_broken_jobs_and_human_waits_hold_the_journey_still(tmp_path: Path) -> None:
    cases = {"working": _set(), "stale": _set(job_state="stale"), "dead": _set(job_state="dead"), "human": _human_wait}
    still = {}
    for name, change in cases.items():
        (tmp_path / name).mkdir()
        with _story_chrome(tmp_path / name, edit=lambda snapshot: _hero_case(snapshot, change) or snapshot) as (chrome, site):
            _open_story(chrome, site)
            _wait(chrome, _journey_drawn(REVIEW))
            still[name] = chrome.run(STILL_PIXELS)
    assert still == {"working": False, "stale": True, "dead": True, "human": True}


@pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")
def test_a_rebuild_keeps_the_picked_scale_pressed(tmp_path: Path) -> None:
    pressed = "[...document.querySelectorAll('article.st-page [data-scale]')].map(b => b.dataset.scale + '=' + b.getAttribute('aria-pressed'))"
    with _story_chrome(tmp_path, edit=_fully_timed) as (chrome, site):
        _open_story(chrome, site)
        _wait(chrome, _journey_drawn(REVIEW))
        chrome.run("document.querySelector('article.st-page [data-scale=\"scale\"]').click()")
        _story_rerendered(chrome, site)
        _wait(chrome, f"document.querySelector('{REVIEW} [data-scale]')")
        after = chrome.run(pressed)
    assert after == ["even=false", "scale=true"]


def _fully_timed(snapshot: dict) -> dict:
    flow = _review(snapshot)["flow"]
    flow["all_durations_known"] = True
    for i, visit in enumerate(flow["visits"]):
        visit.update(duration_seconds=(i + 1) * 600, time_known=True)
    return snapshot


def _click_canvas(chrome: _Chrome, x: int, y: int) -> None:
    point = chrome.run(
        f"(() => {{const r = document.querySelector('article.st-page .jd-journey').getBoundingClientRect();"
        f"return {{x: r.x + {x}, y: r.y + {y}}}}})()"
    )
    for kind in ("mousePressed", "mouseReleased"):
        chrome.send("Input.dispatchMouseEvent", chrome.session, type=kind, button="left", clickCount=1, **point)


@pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")
def test_under_reduced_motion_a_scale_change_repaints_the_bars_it_hit_tests(tmp_path: Path) -> None:
    canvas = "document.querySelector('article.st-page .jd-journey').toDataURL()"
    with _story_chrome(tmp_path, reduced=True, edit=_fully_timed) as (chrome, site):
        _open_story(chrome, site, band="journey")
        _wait(chrome, _journey_drawn(REVIEW))
        even = chrome.run(canvas)
        chrome.run("document.querySelector('article.st-page [data-scale=scale]').click()")
        time.sleep(0.2)
        clicked = chrome.run(canvas)
        _story_rerendered(chrome, site)
        _wait(chrome, f"document.querySelector('{REVIEW} [data-scale=scale][aria-pressed=true]')")
        time.sleep(0.4)
        rebuilt = chrome.run(canvas)
        _click_canvas(chrome, 336, 140)
        selected = chrome.run("(b => [b.dataset.visit, b.dataset.state])(document.querySelector('article.st-page ol.journey button[aria-pressed=true]'))")
    assert {"scale drawn": clicked != even, "same as a fresh to-scale paint": clicked == rebuilt,
            "review drawn at x=336 to scale": selected} == {
        "scale drawn": True, "same as a fresh to-scale paint": True,
        "review drawn at x=336 to scale": ["2", "review"]}


def test_the_heartbeat_tone_is_the_lanes_heartbeat_rule() -> None:
    lanes = {"live": "ok", "warn": "warn", "bad": "bad", "none": ""}
    assert story.HEARTBEAT_TONE == {name: lanes[spec["hb"]] for name, spec in slots.TILE_STATE.items()}
    assert ".jd-tile b.warn{color:var(--warn)}" in story.CSS
    assert ".jd-tile b.bad{color:var(--bad)}" in story.CSS


LIVE = {"running": ("maxharris1/cleffy#40", "h-review"), "queued": ("maxharris1/cleffy#12", "g-grok-c")}
AWKWARD = ["a/b", "a#b", "50%", "a b", "!*'()", "Ünï-çødé", "~2"]


def _row(snapshot: dict, job: str) -> dict:
    return next(row for row in snapshot["running"] + snapshot["queued"] if row["job"] == job)


def _h1s(markup: str) -> list[str]:
    return [re.sub(r"<[^>]+>", "", h) for h in re.findall(r"<h1\b[^>]*>(.*?)</h1>", markup, re.S)]


@needs_node
def test_the_ticket_page_href_is_the_script_s_and_names_any_ticket(tmp_path: Path) -> None:
    import subprocess
    from tests.dashboard_test_support import NODE
    rows = [{"repo": "maxharris1/cleffy", "ticket_id": tid} for tid in AWKWARD]
    from lib.dashboard_page import page_script
    snap = _snapshot(tmp_path)
    assert '<script src="/app.js" defer></script>' in render_pages(snap)["ticket.html"]
    script = page_script(snap.get("statechart"))
    defs = re.findall(r"^  (function (?:ticketAddress|ticketPageHref)\(.*\}$)", script, re.M)
    assert len(defs) == 2
    (tmp_path / "href.js").write_text("\n".join(defs) + "\nconsole.log(JSON.stringify(JSON.parse(process.argv[2])"
                                      ".map(r => [ticketPageHref(r), ticketAddress(r)])));", encoding="utf-8")
    out = subprocess.run([NODE, str(tmp_path / "href.js"), json.dumps(rows)], capture_output=True, text=True,
                         timeout=30, check=True)
    hrefs = [ticket_page_href(row) for row in rows]
    assert json.loads(out.stdout) == [[href, ticket_address(row)] for href, row in zip(hrefs, rows)]
    assert [urllib.parse.unquote(h.removeprefix("ticket.html#t=")) for h in hrefs] == [
        f"maxharris1/cleffy#{tid}" for tid in AWKWARD]
    assert all(re.fullmatch(r"ticket\.html#t=[A-Za-z0-9%_.!~*'()-]+", h) for h in hrefs)


@needs_node
@pytest.mark.parametrize("tid", AWKWARD)
def test_the_script_opens_the_ticket_its_href_names(tmp_path: Path, tid: str) -> None:
    snapshot = _snapshot(tmp_path)
    _review(snapshot)["ticket_id"] = tid
    href = ticket_page_href(_review(snapshot))
    from tests.test_dashboard_story import _story
    view = _story(tmp_path, snapshot, href.removeprefix("ticket.html"))
    assert f'data-ticket="{html.escape("maxharris1/cleffy#" + tid)}"' in view
    assert 'data-px-key="job-h-review"' in _run_view(view)


DRAWER_JOB = "d4" * 16
OPEN_TRANSCRIPT = re.compile(r'<button class="lr-open"[^>]*\bdata-drawer-job="([0-9a-f]{32})"[^>]*>Open live transcript</button>')
BAD_PARTS = {"null": None, "one": [DRAWER_JOB[:16]], "short": [DRAWER_JOB[:16], DRAWER_JOB[16:30]],
             "upper": [DRAWER_JOB[:16].upper(), DRAWER_JOB[16:]], "numbers": [1, 2]}


def _with_parts(snapshot: dict, job: str = "h-review", parts: object = (DRAWER_JOB[:16], DRAWER_JOB[16:])) -> dict:
    _row(snapshot, job)["job_parts"] = list(parts) if isinstance(parts, tuple) else parts
    return snapshot


def _run_view(markup: str) -> str:
    found = re.findall(r'<section class="tk-view" id="tk-view"><div class="rv">.*?</section>', markup, re.S)
    assert len(found) == 1, markup
    return found[0]


def _story_view(tmp_path: Path, snapshot: dict, address: str) -> str:
    from tests.test_dashboard_story import _query, _story
    return _story(tmp_path, snapshot, _query(address))


@pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")
def test_ended_run_ask_in_signed_in_qa_lane(tmp_path: Path) -> None:
    chrome = _Chrome(tmp_path / "profile")
    process = boot(tmp_path)
    try:
        url = ready_url(process)
        _open(chrome, url + "inbox-acts/", "document.querySelector('#inbox-acts-comments')")
        _open(chrome, url + "inbox.html", "document.querySelector('#in-list [data-key]')")
        chrome.run("document.querySelector('#in-list [data-key]').click()")
        _wait(chrome, "document.querySelector('#in-card .in-auth button')")
        chrome.run("document.querySelector('#in-card .in-auth button').click()")
        _wait(chrome, "document.querySelector('#in-card [data-act]')")
        rows = chrome.run("fetch('/status.json').then(r => r.json()).then(s => s.tickets)")
        records = chrome.run("fetch('/tickets.json').then(r => r.json()).then(s => s.tickets)")
        buttons = "[...document.querySelectorAll('#run-composer button')]"
        replies = {"202": "Use SQLite.", "204": "Cap at 60 seconds."}
        for ticket, reply in replies.items():
            row = next(r for r in rows if r["ticket_id"] == ticket)
            assert row["state"] == "waiting-max" and row["wait"]["comment_id"]
            visits = records[row["record"]]["visits"]
            (build,) = (j for v in visits for j in v["jobs"] if j["handoff"] == row["wait"]["comment_id"])
            assert build["finished"] and build["action"] == "build"
            job_id = "".join(build["job_parts"])
            cell = f"""document.querySelector('.tb-strip a[href$="&job={job_id}"]')"""
            _open(chrome, url + ticket_page_href(row), cell)
            chrome.run(cell + ".click()")
            _wait(chrome, f"location.hash.endsWith('&job={job_id}') && document.querySelector('#run-composer button')")
            assert chrome.run(buttons + ".map(b => b.textContent)") == [ACTIONS[name].label for name in row["actions"]]
            assert chrome.run(buttons + ".every(b => b.checkVisibility())")
            chrome.run(buttons + ".find(b => b.textContent === 'Answer').click()")
            chrome.send("Input.insertText", chrome.session, text=reply)
            chrome.run("document.querySelector('#run-composer .rv-send').click()")
            _wait(chrome, "document.querySelector('#run-composer').innerText === 'Answered by qa-approver'")
            assert chrome.run(buttons + ".length") == 0

        _open(chrome, url + "inbox-acts/", "document.querySelector('#inbox-acts-comments')")
        log = chrome.run("document.querySelector('#inbox-acts-comments').textContent")
        comments = [json.loads(line) for line in log.splitlines()]
        assert [str(c["number"]) for c in comments] == list(replies)
        for comment in comments:
            assert replies[str(comment["number"])] in comment["body"]
    finally:
        chrome.close()
        process.kill()
        process.wait(timeout=10)


@needs_node
def test_a_started_job_s_run_view_offers_no_drawer_button(tmp_path: Path) -> None:
    snapshot = _with_parts(_snapshot(tmp_path))
    markup = _story_view(tmp_path, snapshot, LIVE["running"][0])
    view = _run_view(markup)
    assert 'data-px-key="job-h-review"' in view
    assert not OPEN_TRANSCRIPT.search(markup)
    assert "Open live transcript" not in markup and "rv-bar" not in markup and "data-drawer-job" not in markup


@needs_node
@pytest.mark.parametrize(("kind", "parts"), [("queued", (DRAWER_JOB[:16], DRAWER_JOB[16:]))] +
                         [("running", parts) for parts in BAD_PARTS.values()], ids=["queued", *BAD_PARTS])
def test_a_run_view_without_a_started_full_job_id_offers_no_transcript(tmp_path: Path, kind: str,
                                                                     parts: object) -> None:
    address, job = LIVE[kind]
    snapshot = _with_parts(_snapshot(tmp_path), job, parts)
    view = _run_view(_story_view(tmp_path, snapshot, address))
    assert f'data-px-key="job-{job}"' in view and "data-drawer-job" not in view


@needs_node
def test_the_script_resolves_like_the_server(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    snapshot["running"].insert(0, {**_review(snapshot), "job": "h-old", "elapsed_seconds": 9000})
    loose = _story_view(tmp_path, snapshot, "MaxHarris1/Cleffy#40")
    assert 'data-ticket="maxharris1/cleffy#40"' in loose and 'data-px-key="job-h-review"' in _run_view(loose)
    snapshot["queued"].append({**_row(snapshot, "q-claude"), "job": "q-caps", "repo": "MaxHarris1/Cleffy", "ticket_id": "40"})
    exact = _story_view(tmp_path, snapshot, "MaxHarris1/Cleffy#40")
    assert 'data-ticket="MaxHarris1/Cleffy#40"' in exact and 'data-px-key="job-q-caps"' in _run_view(exact)


STORY_SECTIONS = ["journey", "checks", "next", "context", "story"]
STORY_LOADING = ('<section class="panel"><h1><span>Loading ticket</span></h1><p class="empty">Loading ticket {}… '
                 'Pick a ticket on the <a href="tickets.html">Tickets page</a>.</p></section>')
ELAPSED_TILE = '<div class="jd-tile"><b>{}</b><span>T+ on box</span></div>'
OPENS = {"maxharris1/cleffy#12": STORY_SECTIONS, "maxharris1/cleffy#13": STORY_SECTIONS,
         "maxharris1/cleffy#40": STORY_SECTIONS, **{address: STORY_SECTIONS for address in RECORD.values()}}
POLLED = POLLING.replace(
    "    } else if (kind === 'poll') {",
    "    } else if (kind === 'release') {\n"
    "      heldTickets.splice(0).forEach(release => release());\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'count') {\n"
    "      steps.push({tickets: ticketFetches});\n"
    "    } else if (kind === 'poll') {",
)
SKEWED = (POLLED.replace("JSON.parse(ticketsText)", "JSON.parse(publishedTickets)")
          .replace("let ticketFetches = 0;", "let ticketFetches = 0;\nlet publishedTickets = ticketsText;")
          .replace("    } else if (kind === 'poll') {",
                   "    } else if (kind === 'publish') {\n      publishedTickets = arg;\n    } else if (kind === 'poll') {"))


def _opens_story(markup: str, address: str) -> bool:
    return bool(
        re.match(
            rf'<article class="[^"]*\bst-page\b[^"]*" data-ticket="{re.escape(html.escape(address))}">',
            markup,
        )
    )


def _unloaded(snapshot: dict) -> dict:
    return {key: value for key, value in snapshot.items() if key != RECORDS}


def _story_sections(markup: str) -> list[str]:
    return re.findall(r'data-sec="([^"]+)"', markup)


def _polled(tmp_path: Path, snapshot: dict, address: str, actions: list, harness: str = POLLED,
            tickets: str | None = None) -> dict:
    assert 'data-page="story"' in render_pages(snapshot)["ticket.html"]
    return run_harness(tmp_path, harness, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                       actions, "#t=" + _quote(address), tickets or tickets_json(snapshot))


def test_the_fixture_tracks_the_tickets_these_tests_open(tmp_path: Path) -> None:
    assert set(_with_shipped(_snapshot(tmp_path))[RECORDS]) == set(OPENS)


@needs_node
@pytest.mark.parametrize("address", OPENS)
def test_every_tracked_ticket_opens_on_the_story_page(tmp_path: Path, address: str) -> None:
    view = _story_view(tmp_path, _with_shipped(_snapshot(tmp_path)), address)
    assert _opens_story(view, address)
    assert _story_sections(view) == OPENS[address]


@needs_node
def test_a_record_opens_by_its_own_key_and_a_shared_address_by_the_first_key(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    idle = RECORD["idle"]
    twin = idle + "~2"
    snapshot[RECORDS][twin] = {**copy.deepcopy(snapshot[RECORDS][RECORD["stopped"]]),
                               "repo": "maxharris1/tracy-harris-coaching", "ticket_id": "5"}
    for address, key, where in ((twin, twin, "It stopped as stuck in intake."),
                                (idle, idle, "No job runs. It waits in waiting-max."),
                                ("MaxHarris1/Tracy-Harris-Coaching#5", idle, "No job runs. It waits in waiting-max.")):
        view = _story_view(tmp_path, snapshot, address)
        assert f'data-ticket="{key}"' in view, address
        assert _says(view)["Where it is."] == where, address


@needs_node
def test_a_running_ticket_opened_by_its_record_key_stays_live_when_its_repo_is_cut_short(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot
    from tests.test_dashboard import add_job, add_ticket, seeded
    db, log = seeded(tmp_path / "db")
    repo = "owner/" + "a" * REPO_LIMIT
    with sqlite3.connect(db) as connection:
        add_ticket(connection, repo, "7")
        add_job(connection, "r-long", state="running", repo=repo, ticket_id="7")
    snapshot = collect_snapshot(db, log, now=NOW)
    key = f"{repo}#7"
    assert key in snapshot[RECORDS] and _row(snapshot, "r-long")["repo"] != repo
    view = _story_view(tmp_path, snapshot, key)
    assert _opens_story(view, key)
    assert _story_sections(view) == STORY_SECTIONS


@needs_node
def test_two_live_jobs_whose_shown_ids_collide_open_their_own_records(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot
    from tests.test_dashboard import add_job, add_ticket, seeded
    db, log = seeded(tmp_path / "db")
    repos = ["owner/" + "a" * REPO_LIMIT + suffix for suffix in ("A", "B")]
    assert _clean(repos[0], REPO_LIMIT) == _clean(repos[1], REPO_LIMIT)
    with sqlite3.connect(db) as connection:
        for index, (repo, action, age) in enumerate(zip(repos, ("build", "review"), (600, 20)), 1):
            add_ticket(connection, repo, "7")
            add_job(connection, f"1234567800004000800000000000000{index}", state="running", repo=repo,
                    ticket_id="7", action=action, created_at=NOW - age)
    snapshot = collect_snapshot(db, log, now=NOW)
    for repo, action, elapsed, other in ((repos[0], "build", "10m 03s", "review"), (repos[1], "review", "23s", "build")):
        key = f"{repo}#7"
        view = _story_view(tmp_path, snapshot, key)
        assert f'<span class="phase">{action.upper()}</span>' in view, key
        assert f'<span class="phase">{other.upper()}</span>' not in view, key
        assert ELAPSED_TILE.format(elapsed) in view, key


@needs_node
def test_a_no_job_ticket_shows_a_loading_panel_until_its_record_arrives(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    address = RECORD["idle"]
    out = _polled(tmp_path, snapshot, address, [["hold"], ["snap", ["storyview"]], ["release"]])
    loading = out["steps"][0]["snap"]["storyview"]
    assert loading == STORY_LOADING.format(address)
    assert _h1s(loading) == ["Loading ticket"]
    assert _opens_story(out["html"]["storyview"], address)


@needs_node
def test_a_live_ticket_draws_at_once_while_the_records_load(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    address = LIVE["running"][0]
    out = _polled(tmp_path, snapshot, address, [["hold"], ["count"]])
    assert out["steps"] == [{"tickets": 1}]
    assert _opens_story(out["html"]["storyview"], address)
    assert f'data-px-key="job-{LIVE["running"][1]}"' in _run_view(out["html"]["storyview"])


@needs_node
def test_the_story_page_fetches_tickets_json_once_per_snapshot(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    later = {**snapshot, "generated_at_epoch": snapshot["generated_at_epoch"] + 5}
    polls = [["count"], ["poll", snapshot], ["count"], ["poll", later], ["count"]]
    held = [["hold"], ["poll", later], ["count"], ["release"], ["count"]]
    counts = {name: [step["tickets"] for step in _polled(tmp_path, snapshot, RECORD["idle"], actions)["steps"]]
              for name, actions in (("polls", polls), ("held", held))}
    assert counts == {"polls": [1, 1, 2], "held": [1, 2]}


@needs_node
@pytest.mark.parametrize(("address", "found"), [(RECORD["idle"], True), ("maxharris1/cleffy#404", False)])
def test_records_behind_a_status_only_push_are_fetched_once_per_snapshot(tmp_path: Path, address: str,
                                                                        found: bool) -> None:
    snapshot = _snapshot(tmp_path)
    ahead = {**_unloaded(snapshot), "generated_at_epoch": snapshot["generated_at_epoch"] + 5}
    actions = [["poll", ahead], ["poll", ahead], ["poll", ahead], ["count"]]
    out = _polled(tmp_path, ahead, address, actions, tickets=tickets_json(snapshot))
    assert out["steps"] == [{"tickets": 1}]
    view = out["html"]["storyview"]
    if found:
        assert _opens_story(view, address)
    else:
        assert _h1s(view) == ["Ticket not found"]


@needs_node
def test_records_older_than_the_status_load_again_on_each_poll_until_the_ticket_arrives(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    address = RECORD["idle"]
    status = _unloaded(snapshot)
    older = {**snapshot, "generated_at_epoch": snapshot["generated_at_epoch"] - 5,
             RECORDS: {key: record for key, record in snapshot[RECORDS].items() if key != address}}

    def run(target: str, actions: list) -> dict:
        return _polled(tmp_path / str(len(actions)), status, target, actions, SKEWED, tickets_json(older))

    out = run(address, [["snap", ["storyview"]], ["count"], ["poll", status], ["snap", ["storyview"]], ["count"],
                        ["publish", tickets_json(snapshot)], ["poll", status], ["count"], ["poll", status], ["count"]])
    loading = STORY_LOADING.format(address)
    assert [step["snap"]["storyview"] for step in out["steps"] if "snap" in step] == [loading, loading]
    assert [step["tickets"] for step in out["steps"] if "tickets" in step] == [1, 2, 3, 3]
    assert _opens_story(out["html"]["storyview"], address)

    out = run("owner/nowhere#1", [["poll", status], ["poll", status], ["count"]])
    assert out["steps"] == [{"tickets": 1}]
    assert _h1s(out["html"]["storyview"]) == ["Ticket not found"]


ENDED_STILL = r"""
(async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  await sleep(__WAIT__);
  const shot = () => [...document.querySelectorAll('.jd-hero canvas.px, canvas.jd-journey')].map(c => c.toDataURL());
  const a = shot();
  await sleep(600);
  const strip = document.querySelector('.jd-hero canvas.px');
  return {frames: a, still: a.length === 2 && a.every((x, i) => x === shot()[i]),
          strip: [strip.dataset.px, strip.dataset.tint]};
})()"""


@pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")
def test_ended_journeys_rest_and_reduced_motion_shows_the_rested_frame(tmp_path: Path) -> None:
    found = {}
    with _story_chrome(tmp_path) as (chrome, site):
        for reduced in (False, True):
            chrome.send("Emulation.setEmulatedMedia", chrome.session,
                        features=[{"name": "prefers-reduced-motion", "value": "reduce" if reduced else "no-preference"}])
            for kind, wait in (("stopped", 50), ("shipped", 4800)):
                _open_story(chrome, site, RECORD[kind])
                _wait(chrome, _journey_drawn("article.st-page"))
                found[kind, reduced] = chrome.run(ENDED_STILL.replace("__WAIT__", str(wait)))
    for kind in ("stopped", "shipped"):
        assert found[kind, False]["still"] and found[kind, True]["still"], kind
        assert found[kind, False]["frames"] == found[kind, True]["frames"], kind
    for reduced in (False, True):
        assert found["stopped", reduced]["strip"] == ["static", "#f7768e"], reduced


ADDRESS = {**{k: a for k, (a, _) in LIVE.items()}, **RECORD}
# At phone width the band's sections live in the ticket sheet, outside the article.
STORY = ":is(article.st-page, dialog.rr-sheet)"


def _fit(box_width: int) -> int:
    return min(max(box_width // 4, 56), 250) * 4


TAP_AT = r"""
(i => {
  const b = document.querySelector(`:is(article.st-page, dialog.rr-sheet) ol.journey button[data-visit="${i}"]`);
  b.closest('.jd-box').scrollIntoView({block: 'center'});
  const r = b.getBoundingClientRect();
  return {x: r.x + r.width / 2, y: r.y + r.height / 2, scrollY: window.scrollY};
})"""

TAPPED = r"""
(async () => {
  await new Promise(r => setTimeout(r, 300));
  const sec = document.querySelector(':is(article.st-page, dialog.rr-sheet) [data-sec=journey]');
  const canvas = sec.querySelector('canvas.jd-journey');
  const text = s => (n => n && n.textContent)(sec.querySelector('.jd-cap ' + s));
  return {caption: {st: text('.st'), who: text('.who'), dur: text('.dur')},
          bars: [...sec.querySelectorAll('ol.journey [aria-pressed=true]')].map(b => b.dataset.visit),
          buttons: [...sec.querySelectorAll('.jd-ctl button')].filter(b => b.offsetParent !== null).map(b => b.textContent),
          canvas: [canvas.width, canvas.height], box: canvas.closest('.jd-box').clientWidth, scrollY: window.scrollY};
})()"""

TAPS = {"running": ["1", "2"], "shipped": ["1"], "stopped": ["0"]}


def _tap(chrome: _Chrome, visit: str) -> float:
    at = chrome.run(f"{TAP_AT}({json.dumps(visit)})")
    chrome.send("Input.dispatchTouchEvent", chrome.session, type="touchStart", touchPoints=[{"x": at["x"], "y": at["y"]}])
    chrome.send("Input.dispatchTouchEvent", chrome.session, type="touchEnd", touchPoints=[])
    return at["scrollY"]


def _picked(visit: dict) -> dict:
    took = visit["duration_seconds"]
    return {"st": visit["state"], "who": visit["who"], "dur": "—" if took is None else f"took {duration(took)}"}


@pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")
@pytest.mark.parametrize("kind", TAPS)
def test_on_a_phone_a_tap_picks_a_step_in_place_before_and_after_a_rebuild(tmp_path: Path, kind: str) -> None:
    taps = []
    with _story_chrome(tmp_path, width=375) as (chrome, site):
        visits = (_review(site.snapshot)["flow"] if kind in LIVE else site.snapshot[RECORDS][ADDRESS[kind]])["visits"]
        chrome.send("Emulation.setTouchEmulationEnabled", chrome.session, enabled=True, maxTouchPoints=1)
        _open_story(chrome, site, ADDRESS[kind], band="journey")
        _wait(chrome, _journey_drawn(STORY))
        for n, visit in enumerate(TAPS[kind]):
            if n:
                _story_rerendered(chrome, site)
                _wait(chrome, _journey_drawn(STORY))
            before = _tap(chrome, visit)
            taps.append((visit, before, chrome.run(TAPPED)))
    assert len(taps) == len(TAPS[kind])
    replay = [] if kind == "stopped" else ["replay"]
    for when, (visit, before, tapped) in zip(("first render", "rebuilt"), taps):
        at = (kind, when, visit, tapped)
        assert tapped["caption"] == _picked(visits[int(visit)]), at
        assert tapped["bars"] == [visit], at
        assert tapped["scrollY"] == before, ("the tap leaves the page where it was", at)
        assert tapped["buttons"] == replay, at
        assert tapped["canvas"] == [_fit(tapped["box"]), 240], at


REFIT = r"""
(async phone => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const read = () => {
    const c = document.querySelector(':is(article.st-page, dialog.rr-sheet) canvas.jd-journey');
    const box = c.closest('.jd-box').clientWidth;
    const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
    let drawn = 0;
    for (let i = 0; i < d.length; i += 4) if (d[i + 3] && (d[i] !== 14 || d[i + 1] !== 14 || d[i + 2] !== 20)) drawn++;
    return {canvas: [c.width, c.height], box, drawn, home: c.closest('dialog') ? 'sheet' : 'page'};
  };
  const fits = g => g.drawn > 0 && g.canvas[0] === (phone ? Math.min(Math.max(Math.floor(g.box / 4), 56), 250) * 4 : 1000);
  await sleep(100);
  let got = read();
  for (let t = 0; t < 60 && !fits(got); t++) { await sleep(50); got = read(); }
  return got;
})"""

RESIZES = [(320, 800, True), (667, 375, True), (1280, 800, False)]


@pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")
def test_under_reduced_motion_a_resize_refits_and_repaints_the_journey(tmp_path: Path) -> None:
    found = {}
    with _story_chrome(tmp_path, reduced=True) as (chrome, site):
        for kind in ("running", "shipped", "stopped"):
            for width, height, mobile in [(375, 800, True), *RESIZES]:
                chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=width, height=height,
                            deviceScaleFactor=1, mobile=mobile)
                if width == 375:
                    _open_story(chrome, site, ADDRESS[kind], band="journey")
                    _wait(chrome, _journey_drawn(STORY))
                found[kind, width, height] = chrome.run(f"{REFIT}({json.dumps(width < 700)})")
    for (kind, width, height), got in found.items():
        want = [_fit(got["box"]), 240] if width < 700 else [1000, 336]
        assert got["canvas"] == want, (kind, width, height, got)
        assert got["home"] == ("sheet" if width <= 480 else "page"), ("only a phone keeps the sheet open", kind, width, got)
        assert got["drawn"] > 0, ("the refit canvas is painted", kind, width, height, got)


def _flow_jobs(result: dict) -> dict[str, str]:
    jobs = [(job["job"], visit["state"]) for visit in result["visits"] for job in visit["jobs"]]
    assert len(jobs) == len(dict(jobs)), "a job sits in more than one visit"
    return dict(jobs)


WALKED = [
    JobStep("plan", "claude", 100.0, 101.0, 140.0, job="plan"),
    JobStep("build", "claude", 200.0, 201.0, 280.0, job="build"),
    JobStep("review", "codex", 300.0, 301.0, 380.0, job="review"),
    JobStep("qa", "qa", 410.0, 411.0, None, job="qa"),
    JobStep("not-an-action", "claude", 420.0, None, None, job="other"),
]
RECORDED = [
    Transition(None, "intake", 50.0, "t"),
    Transition("intake", "building", 150.0, "t"),
    Transition("building", "review", 290.0, "t"),
    Transition("review", "fixing", 400.0, "t"),
]


@pytest.mark.parametrize("chart", ["chart", "mini", "none"])
@pytest.mark.parametrize("transitions", [[], RECORDED], ids=["walked", "recorded"])
def test_every_job_sits_in_exactly_one_visit(chart: str, transitions: list[Transition]) -> None:
    from tests.dashboard_test_support import MINI

    loaded = {"chart": load_chart(), "mini": load_chart(MINI), "none": None}[chart]
    result = job_flow(loaded, WALKED, "fixing", 500.0, transitions)
    placed = _flow_jobs(result)
    assert set(placed) == {step.job for step in WALKED}
    assert placed["qa"] == placed["other"] == ("fixing" if transitions else "review")


RECORD_JOB_KEYS = {"action", "device", "elapsed_from", "elapsed_seconds", "exposure", "heartbeat_age_seconds",
                   "heartbeat_at", "job", "job_parts", "job_state", "overdue", "pr", "recipient", "repo", "round",
                   "source", "stale_cause", "steer_reason", "steerable", "stoppable", "stuck", "telemetry",
                   "ticket_id", "timeout_seconds", "tracker"}


def test_each_visit_job_carries_its_id_halves_whether_it_streamed_and_whether_it_finished(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot
    from tests.test_dashboard import add_job, add_ticket, seeded
    from tests.dashboard_test_support import add_telemetry
    done, failed, running = "a1" * 16, "b2" * 16, "c3" * 16
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "60", state="review")
        for job_id, action, state, at in ((done, "build", "done", NOW - 4000), (failed, "fix", "failed", NOW - 3000),
                                          ("short-id", "fix", "done", NOW - 2500),
                                          (running, "review", "running", NOW - 2000)):
            add_job(connection, job_id, action=action, state=state, ticket_id="60", created_at=at)
    add_telemetry(db, done, replay_dir="/srv/replay/done")
    add_telemetry(db, running, replay_dir="/srv/replay/running")
    snapshot = collect_snapshot(db, log, now=NOW)
    (record,) = [r for r in json.loads(tickets_json(snapshot))["tickets"].values() if r["ticket_id"] == "60"]
    (row,) = [r for r in snapshot["running"] if r["ticket_id"] == "60"]
    want = {done[:8]: ([done[:16], done[16:]], True, True), failed[:8]: ([failed[:16], failed[16:]], False, True),
            "short-id": (None, False, True), running[:8]: ([running[:16], running[16:]], True, False)}
    for name, flow in (("tickets.json", record), ("status.json", row["flow"])):
        got = {j["job"]: (j["job_parts"], j["has_stream"], j["finished"]) for v in flow["visits"] for j in v["jobs"]}
        assert got == want, name
    assert set(record["jobs"][0]) == RECORD_JOB_KEYS
    assert set(row) - {"flow", "record"} == RECORD_JOB_KEYS


REPLAY_BUTTON = re.compile(r'<button class="replay"[^>]*\bdata-drawer-job="([0-9a-f]{32})"[^>]*>Replay</button>')


def _replayable(snapshot: dict, finished: object = True, has_stream: object = True,
                parts: object = (DRAWER_JOB[:16], DRAWER_JOB[16:])) -> dict:
    snapshot = _with_shipped(snapshot)
    job = copy.deepcopy(_review(snapshot)["flow"]["visits"][1]["jobs"][0])
    job |= {"job_parts": list(parts) if isinstance(parts, tuple) else parts, "has_stream": has_stream,
            "finished": finished}
    snapshot[RECORDS][SHIPPED]["visits"][1]["jobs"] = [job]
    return snapshot


@needs_node
def test_a_finished_job_with_a_stream_renders_no_replay_button(tmp_path: Path) -> None:
    markup = _story_view(tmp_path, _replayable(_snapshot(tmp_path)), SHIPPED)
    assert not REPLAY_BUTTON.search(markup)
    assert "data-drawer-job" not in markup and ">Replay<" not in markup and "st-replay" not in markup


HIDDEN = {"no-stream": {"has_stream": False}, "unfinished": {"finished": False},
          **{f"parts-{name}": {"parts": parts} for name, parts in BAD_PARTS.items()}}


@needs_node
@pytest.mark.parametrize("case", HIDDEN)
def test_replay_is_hidden_without_a_stream_before_the_job_finishes_or_without_job_parts(tmp_path: Path,
                                                                                         case: str) -> None:
    markup = _story_view(tmp_path, _replayable(_snapshot(tmp_path), **HIDDEN[case]), SHIPPED)
    assert "data-drawer-job" not in markup and ">Replay<" not in markup


QA_LANE_LIVE = "11223344556677889900aabbccddeeff"
QA_LANE_DONE = "ffeeddccbbaa00998877665544332211"
QA_LANE_NO_STREAM = "00112233445566778899aabbccddeeff"
QA_LANE_ORPHAN = "abcdef0123456789abcdef0123456789"
QA_RUN_ID = "0123456789abcdef0123456789abcdef"


def _qa_lane_snapshot(tmp_path: Path) -> dict:
    snapshot = _snapshot(tmp_path)
    repo, ticket_id = "maxharris1/cleffy", "40"
    snapshot["qa"] = {
        "cap": 2,
        "runners": [
            {"runner": "claude-cloud", "open": 0},
            {"runner": "cursor-cloud", "open": 0},
            {"runner": "local-docker", "open": 1},
        ],
        "queued": [],
        "runs": [{
            "repo": repo, "ticket_id": ticket_id, "runner": "local-docker", "arm": "primary",
            "state": "reported", "scope": "full", "result": "PASS", "lanes": 2, "passed": 2, "total": 2,
            "elapsed_seconds": 120, "run": [QA_RUN_ID[:16], QA_RUN_ID[16:]], "evidence": "present",
            "evidence_label": None, "comment": "9012", "pr": 40, "scenarios": [], "media": [],
        }],
        "lanes": [
            {
                "repo": repo.upper(), "ticket_id": ticket_id,
                "run": [QA_RUN_ID[:16], QA_RUN_ID[16:]],
                "lane": [QA_LANE_LIVE[:16], QA_LANE_LIVE[16:]],
                "lane_no": 1, "runner": "local-docker", "state": "running",
                "agent_url": None, "has_stream": True,
            },
            {
                "repo": repo, "ticket_id": ticket_id,
                "run": [QA_RUN_ID[:16], QA_RUN_ID[16:]],
                "lane": [QA_LANE_DONE[:16], QA_LANE_DONE[16:]],
                "lane_no": 2, "runner": "cursor-cloud", "state": "reported",
                "agent_url": None, "has_stream": True,
            },
            {
                "repo": repo, "ticket_id": ticket_id,
                "run": [QA_RUN_ID[:16], QA_RUN_ID[16:]],
                "lane": [QA_LANE_NO_STREAM[:16], QA_LANE_NO_STREAM[16:]],
                "lane_no": 3, "runner": "claude-cloud", "state": "reported",
                "agent_url": None, "has_stream": False,
            },
            {
                "repo": None, "ticket_id": None,
                "run": None,
                "lane": [QA_LANE_ORPHAN[:16], QA_LANE_ORPHAN[16:]],
                "lane_no": 6, "runner": "local-docker", "state": "gap",
                "agent_url": None, "has_stream": False,
            },
            {
                "repo": repo, "ticket_id": ticket_id,
                "run": [QA_RUN_ID[:16], QA_RUN_ID[16:]],
                "lane": None,
                "lane_no": 4, "runner": "local-docker", "state": "running",
                "agent_url": None, "has_stream": True,
            },
            {
                "repo": repo, "ticket_id": ticket_id,
                "run": [QA_RUN_ID[:16], QA_RUN_ID[16:]],
                "lane": ["BADHEX0000000000", "0123456789abcdef"],
                "lane_no": 5, "runner": "local-docker", "state": "running",
                "agent_url": None, "has_stream": True,
            },
        ],
    }
    return snapshot


@needs_node
def test_qa_lane_triggers_on_floor_and_tickets_match_server_and_preserve_links(tmp_path: Path) -> None:
    from tests.test_dashboard_floor import QA_ROW, _block, _work
    from tests.test_dashboard_tickets import _panel_body
    snapshot = _qa_lane_snapshot(tmp_path)
    server_floor = _block(_work(render_pages(snapshot)[FLOOR_PAGE]), QA_ROW)
    script_floor = _block(_run_page(tmp_path / "floor", snapshot, "floor", ["fl-work"])["html"]["fl-work"], QA_ROW)
    server_tickets = _panel_body(render_pages(snapshot)["tickets.html"])
    script_tickets = run_harness(
        tmp_path / "tickets", POLLING, render_static_assets(snapshot)["app.js"],
        snapshot, "tickets", ["mc-tk-body"], [],
    )["html"]["mc-tk-body"]

    assert script_floor == server_floor
    assert script_tickets == server_tickets
    for html_out in (server_floor, server_tickets):
        assert "BADHEX0000000000" not in html_out
        assert "lane 4" not in html_out and "Lane 4" not in html_out
        assert "data-drawer-job" not in html_out
        assert re.findall(r"&amp;qa=([0-9a-f]+)&amp;lane=(\d+)", html_out) == [
            (QA_RUN_ID, "1"), (QA_RUN_ID, "2"), (QA_RUN_ID, "3")]
    assert server_floor.count("<a ") == 3
    assert (
        f'<a class="tile qa" href="ticket.html#t=MAXHARRIS1%2FCLEFFY%2340&amp;qa={QA_RUN_ID}&amp;lane=1">'
        in server_floor
    )
    chips = _block(server_floor, '<div class="fl-chips">')
    assert (
        '<span class="ticket">lane 6</span><span class="muted">local-docker</span><span class="chip warn">gap</span>'
        in chips
    )
    assert QA_LANE_ORPHAN not in server_tickets
    assert 'href="ticket.html#t=maxharris1%2Fcleffy%2340"' in server_tickets
    assert re.search(
        r'<div class="mc-tk-item" data-card="maxharris1/cleffy#40">'
        r'<a [^>]*href="ticket\.html#t=maxharris1%2Fcleffy%2340"[^>]*>(?:(?!<button).)*?</a>'
        r'<div class="mc-tk-qa">(?:<a class="qa-lane-link" href="ticket\.html#t=[^"]*&amp;qa=' + QA_RUN_ID
        + r'&amp;lane=[123]">Lane [123] · [^<]+</a>){3}</div></div>',
        server_tickets,
        flags=re.S,
    )
